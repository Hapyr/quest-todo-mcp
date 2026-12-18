"""MCP-Server für eine persönliche Aufgabenliste mit Weboberfläche.

Neue Aufgaben entstehen ausschließlich über die MCP-Tools; die Website zeigt sie an und erlaubt
Bearbeiten, Statuswechsel und Löschen. Dazu kommen Quests (übergeordnete Ziele), die Tagesplanung
ohne feste Uhrzeiten, ein Fokus-Timer, der die Arbeitszeit je Aufgabe erfasst, und die Ablage für
Notizen an mich, die die KI in Kategorien einsortiert.
"""

import asyncio
import base64
import contextlib
import functools
import gzip
import hashlib
import hmac
import html
import ipaddress
import logging
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

import uvicorn
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from pydantic import Field
from starlette.datastructures import MutableHeaders, UploadFile
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)

from . import drops, links
from .agent import SKILL_NAME, Agent, AgentError, skill_zip
from .auth import KeyAuth
from .db import (
    OPEN_STATUSES,
    PRIORITIES,
    QUEST_STATUSES,
    SEP,
    STATUSES,
    Store,
    in_subtree,
    split_path,
)
from .live import Live
from .push import Push

ACCESS_KEY = os.environ.get("TODO_ACCESS_KEY", "")
PUBLIC_URL = os.environ.get("TODO_PUBLIC_URL", "http://localhost:8000").rstrip("/")
DB_PATH = os.environ.get("TODO_DB_PATH", "data/todo.db")
TZ = ZoneInfo(os.environ.get("TODO_TIMEZONE", "Europe/Berlin"))
log = logging.getLogger(__name__)
PORT = int(os.environ.get("PORT", "8000"))
STATIC = Path(__file__).parent / "static"
SESSION_COOKIE = "todo_session"
WEEKDAYS = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
QUEST_COLORS = ["#d93025", "#1a73e8", "#1e8e3e", "#9334e6", "#e8710a", "#12b5cb", "#e52592", "#f9ab00"]
DEFAULT_WEEKLY_TARGET = 20  # Stunden Quest-Zeit pro Woche

if len(ACCESS_KEY) < 24:
    raise SystemExit("TODO_ACCESS_KEY fehlt oder ist kürzer als 24 Zeichen (z. B. `openssl rand -hex 32`).")

store = Store(DB_PATH)
auth = KeyAuth(store, ACCESS_KEY, PUBLIC_URL)
live = Live(store, etag=lambda: data_etag(), settings=lambda: settings_payload())
agent = Agent(store, ACCESS_KEY, TZ)
# VAPID verlangt eine https:- oder mailto:-Adresse als Absenderkennung
push = Push(store, TZ, contact=os.environ.get(
    "TODO_PUSH_CONTACT", PUBLIC_URL if PUBLIC_URL.startswith("https://") else "mailto:todo@localhost"))
files = drops.FileStore(Path(os.environ.get("TODO_FILE_DIR", Path(DB_PATH).parent / "files")))
sorter = drops.Sorter(store, agent, files, lambda: now_iso())

INSTRUCTIONS = """Persönliche Aufgabenliste des Nutzers. Neue Aufgaben legst nur du an; der Nutzer kann
Aufgaben zusätzlich in der Weboberfläche bearbeiten. Lies deshalb vor Änderungen den aktuellen Stand.

- "Was steht an?" → `overview` aufrufen; es liefert auch das heutige Datum.
- Relative Angaben ("morgen", "Freitag", "nächste Woche") selbst in YYYY-MM-DD umrechnen,
  Zeitzone Europe/Berlin. Uhrzeit nur setzen, wenn der Nutzer eine nennt.
- Vor dem Ändern oder Löschen die ID per `list_tasks` ermitteln, wenn sie nicht bekannt ist.
  Bei mehreren Treffern nachfragen statt raten.
- Projekte und Tags wiederverwenden (`list_projects`), statt Varianten mit anderer Schreibweise anzulegen.
  Projekte lassen sich verschachteln: Unterprojekte als Pfad mit „/“, z. B. „Gewerbe/new-move“. Das
  genaueste passende Projekt wählen. Der Projektfilter von `list_tasks` schließt Unterprojekte ein.
- plan_order ist die Reihenfolge, die der Nutzer für einen Tag festgelegt hat (kleiner = früher);
  `planned_today` im Überblick ist danach sortiert.
- Status: todo = offen, doing = in Arbeit, deferred = zurückgestellt, done = erledigt.
  Zurückgestellte Aufgaben ruhen: Sie erscheinen nicht im Überblick und lösen keine Erinnerungen aus.
  Wieder aufnehmen = Status auf todo setzen.
- Quests sind übergeordnete Ziele (z. B. „Videos regelmäßig veröffentlichen“). Aufgaben, die ein Ziel
  voranbringen, per quest_id zuordnen (`list_quests`). Erfasste Zeit an Quest-Aufgaben = Quest-Stunden.
- plan_date ist der Tag, an dem der Nutzer eine Aufgabe erledigen will (Tagesplan, ohne Uhrzeit);
  due_date bleibt die Frist. "Plan mir das für Donnerstag ein" → plan_date setzen, nicht due_date.
  Offene Aufgaben mit plan_date in der Vergangenheit rutschen automatisch in den heutigen Plan.
- Zeit wird über den Fokus-Timer erfasst (`start_focus`/`stop_focus`), Auswertung mit `time_report`.
- Beim Anlegen: kurzer Titel mit Verb; in notes eine knappe Beschreibung (worum es geht, bei mehreren
  Schritten eine kurze Checkliste). Nichts erfinden, was der Nutzer nicht gesagt hat.
- Drops können ein Projekt haben und mit Aufgaben verknüpft sein (task_ids, beliebig viele; `link_drops`).
  `get_task` zeigt die Drops einer Aufgabe, `list_drops(task_id=…)` ebenso.
- Ablage: Was sich der Nutzer nur merken will („merk dir“, „leg ab“, ein Link, eine Idee, ein Buchtipp,
  ein Zitat), kommt per `add_drop` in die Ablage – wörtlich, ohne Umformulieren. Die App sortiert es
  selbst in Kategorien ein. Was zu erledigen ist, bleibt eine Aufgabe (`add_task`). Suchen mit `list_drops`."""

mcp = MCPServer(
    name="todo",
    title="Aufgaben",
    instructions=INSTRUCTIONS,
    auth_server_provider=auth,
    auth=AuthSettings(
        issuer_url=PUBLIC_URL,
        resource_server_url=f"{PUBLIC_URL}/mcp",
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=["todo"], default_scopes=["todo"]
        ),
        revocation_options=RevocationOptions(enabled=True),
    ),
)

# --- Hilfsfunktionen -------------------------------------------------------


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def today() -> date:
    return datetime.now(TZ).date()


def check_date(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ToolError(f"Ungültiges Datum '{value}', erwartet YYYY-MM-DD") from None


def check_time(value: str) -> str:
    try:
        return datetime.strptime(value, "%H:%M").strftime("%H:%M")
    except ValueError:
        raise ToolError(f"Ungültige Uhrzeit '{value}', erwartet HH:MM") from None


def clean_tags(tags: list[str]) -> list[str]:
    seen: list[str] = []
    for t in tags:
        t = t.strip().lstrip("#")
        if t and t not in seen:
            seen.append(t)
    return seen


def require(task_id: int) -> dict:
    task = store.get_task(task_id)
    if task is None:
        raise ToolError(f"Aufgabe {task_id} existiert nicht")
    return task


def require_quest(quest_id: int) -> dict:
    quest = store.get_quest(quest_id)
    if quest is None:
        raise ToolError(f"Quest {quest_id} existiert nicht")
    return quest


def check_color(value: str) -> str:
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        raise ToolError(f"Ungültige Farbe '{value}', erwartet #rrggbb") from None
    return value.lower()


def check_stamp(value: str) -> str:
    """Zeitpunkt als ISO; ohne Zeitzone gilt die lokale."""
    try:
        d = datetime.fromisoformat(value)
    except ValueError:
        raise ToolError(f"Ungültiger Zeitpunkt '{value}', erwartet YYYY-MM-DDTHH:MM") from None
    if d.tzinfo is None:
        d = d.replace(tzinfo=TZ)
    return d.astimezone(TZ).isoformat(timespec="seconds")


def seconds(session: dict, now: datetime | None = None) -> int:
    end = datetime.fromisoformat(session["ended_at"]) if session["ended_at"] else (now or datetime.now(TZ))
    return max(0, int((end - datetime.fromisoformat(session["started_at"])).total_seconds()))


def duration(secs: int) -> str:
    h, m = divmod(round(secs / 60), 60)
    return f"{h} h {m} min" if h else f"{m} min"


def week_bounds(day: date) -> tuple[date, date]:
    monday = day - timedelta(days=day.weekday())
    return monday, monday + timedelta(days=6)


def weekly_target() -> float:
    return float(store.get_setting("weekly_target_hours") or DEFAULT_WEEKLY_TARGET)


def settings_payload() -> dict:
    return {
        "weekly_target_hours": weekly_target(),
        "drop_categories": drops.categories(store),
        "drop_hints": drops.hints(store),
        "drop_sorting": {"ready": agent.ready(), "error": sorter.error},
        "drop_token": bool(store.get_setting("drop_token_hash")),
    }


def data_etag() -> str:
    """Ändert sich mit jeder Schreiboperation und um Mitternacht."""
    return f'"{store.version()}-{today().isoformat()}"'


def focus_state() -> dict | None:
    running = store.running_session()
    if running is None:
        return None
    task = store.get_task(running["task_id"])
    return {"task_id": running["task_id"], "task": task["title"] if task else None,
            "since": running["started_at"], "running_for": duration(seconds(running))}


# --- MCP-Tools -------------------------------------------------------------

Status = Literal["todo", "doing", "deferred", "done"]
Priority = Literal["low", "medium", "high"]
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


@mcp.tool(title="Überblick", annotations=READ)
def overview() -> dict:
    """Was steht an: heutiger Tagesplan, überfällige, heutige und in Arbeit befindliche Aufgaben sowie
    die nächsten 7 Tage, dazu ein laufender Fokus-Timer und die Quest-Zeit dieser Woche.
    Zurückgestellte Aufgaben sind nur mitgezählt. Liefert außerdem das heutige Datum."""
    t = today()
    open_tasks = store.query_tasks(["status IN ('todo', 'doing')"], [], 1000)
    t_iso, week_iso = t.isoformat(), (t + timedelta(days=7)).isoformat()
    monday, sunday = week_bounds(t)
    report = time_report(monday.isoformat(), sunday.isoformat())
    return {
        "today": f"{t_iso} ({WEEKDAYS[t.weekday()]})",
        "planned_today": sorted((x for x in open_tasks if x["plan_date"] and x["plan_date"] <= t_iso),
                                key=lambda x: (x["plan_order"] is None, x["plan_order"] or 0)),
        "focus": focus_state(),
        "quest_time_this_week": f"{report['quest_time']} von {report['weekly_target_hours']:g} h Ziel",
        "overdue": [x for x in open_tasks if x["due_date"] and x["due_date"] < t_iso],
        "due_today": [x for x in open_tasks if x["due_date"] == t_iso],
        "in_progress": [x for x in open_tasks if x["status"] == "doing" and (x["due_date"] or "") != t_iso],
        "next_7_days": [x for x in open_tasks if x["due_date"] and t_iso < x["due_date"] <= week_iso],
        "open_without_date": sum(1 for x in open_tasks if not x["due_date"]),
        "open_total": len(open_tasks),
        "deferred_total": len(store.query_tasks(["status = 'deferred'"], [], 1000)),
    }


@mcp.tool(title="Aufgaben suchen", annotations=READ)
def list_tasks(
    status: Annotated[list[Status] | None, Field(description="Standard: offene (todo, doing); zurückgestellte nur mit 'deferred'")] = None,
    project: Annotated[str | None, Field(description="Projektpfad; schließt Unterprojekte ein")] = None,
    tag: str | None = None,
    due_from: Annotated[str | None, Field(description="YYYY-MM-DD, inklusive")] = None,
    due_to: Annotated[str | None, Field(description="YYYY-MM-DD, inklusive")] = None,
    search: Annotated[str | None, Field(description="Teiltext in Titel oder Notizen")] = None,
    quest_id: int | None = None,
    plan_date: Annotated[str | None, Field(description="YYYY-MM-DD, für diesen Tag eingeplant")] = None,
    limit: int = 100,
) -> dict:
    """Aufgaben filtern. Sortiert nach Fälligkeit, dann Priorität."""
    where, params = [], []
    statuses = status or list(OPEN_STATUSES)
    where.append(f"status IN ({', '.join('?' for _ in statuses)})")
    params += statuses
    if root := SEP.join(split_path(project)):
        where.append("(project = ? COLLATE NOCASE OR substr(project, 1, ?) = ? COLLATE NOCASE)")
        params += [root, len(root) + 1, root + SEP]
    if tag:
        where.append("EXISTS (SELECT 1 FROM json_each(tasks.tags) WHERE value = ? COLLATE NOCASE)")
        params.append(tag.lstrip("#"))
    if due_from:
        where.append("due_date >= ?")
        params.append(check_date(due_from))
    if due_to:
        where.append("due_date <= ?")
        params.append(check_date(due_to))
    if search:
        where.append("(title LIKE ? OR notes LIKE ?)")
        params += [f"%{search}%"] * 2
    if quest_id is not None:
        where.append("quest_id = ?")
        params.append(quest_id)
    if plan_date:
        where.append("plan_date = ?")
        params.append(check_date(plan_date))
    tasks = store.query_tasks(where, params, max(1, min(limit, 500)))
    return {"count": len(tasks), "tasks": tasks}


@mcp.tool(title="Aufgabe anzeigen", annotations=READ)
def get_task(task_id: int) -> dict:
    """Eine Aufgabe mit allen Feldern und der insgesamt erfassten Zeit."""
    task = require(task_id)
    tracked = sum(seconds(x) for x in store.sessions() if x["task_id"] == task_id)
    linked = [{"id": d["id"], "title": d["title"] or d["text"][:80]} for d in store.drops_of_task(task_id)]
    return {**task, "tracked": duration(tracked), **({"drops": linked} if linked else {})}


@mcp.tool(title="Projekte und Tags", annotations=READ)
def list_projects() -> dict:
    """Alle Projekte als Pfad (Unterprojekte mit /, z. B. "Gewerbe/new-move") mit Anzahl eigener und
    offener Aufgaben, dazu alle Tags."""
    return {"projects": store.projects(), "tags": store.tags()}


@mcp.tool(title="Aufgabe anlegen", annotations=WRITE)
def add_task(
    title: str,
    notes: Annotated[str, Field(description="Details, Markdown erlaubt")] = "",
    due_date: Annotated[str | None, Field(description="YYYY-MM-DD")] = None,
    due_time: Annotated[str | None, Field(description="HH:MM, nur mit due_date")] = None,
    priority: Priority | None = None,
    project: Annotated[str | None, Field(description="Projektpfad, Unterprojekte mit / (z. B. Gewerbe/new-move)")] = None,
    tags: list[str] | None = None,
    status: Status = "todo",
    quest_id: Annotated[int | None, Field(description="ID aus list_quests")] = None,
    plan_date: Annotated[str | None, Field(description="YYYY-MM-DD, Tag im Tagesplan")] = None,
) -> dict:
    """Neue Aufgabe anlegen."""
    if not title.strip():
        raise ToolError("Titel darf nicht leer sein")
    if due_time and not due_date:
        raise ToolError("due_time braucht ein due_date")
    if quest_id is not None:
        require_quest(quest_id)
    return store.insert_task(
        {
            "title": title.strip(),
            "notes": notes.strip(),
            "status": status,
            "priority": priority,
            "due_date": check_date(due_date) if due_date else None,
            "due_time": check_time(due_time) if due_time else None,
            "project": store.canonical_project(project),
            "tags": clean_tags(tags or []),
            "quest_id": quest_id,
            "plan_date": check_date(plan_date) if plan_date else None,
        },
        now_iso(),
    )


@mcp.tool(title="Aufgabe ändern", annotations=WRITE)
def update_task(
    task_id: int,
    title: str | None = None,
    notes: str | None = None,
    status: Status | None = None,
    due_date: Annotated[str | None, Field(description="YYYY-MM-DD; leerer String entfernt das Datum (und die Uhrzeit)")] = None,
    due_time: Annotated[str | None, Field(description="HH:MM; leerer String entfernt die Uhrzeit")] = None,
    priority: Annotated[Priority | Literal["none"] | None, Field(description="'none' entfernt die Priorität")] = None,
    project: Annotated[str | None, Field(description="Projektpfad, Unterprojekte mit /; leerer String entfernt das Projekt")] = None,
    tags: Annotated[list[str] | None, Field(description="Ersetzt alle Tags; [] entfernt sie")] = None,
    quest_id: Annotated[int | None, Field(description="ID aus list_quests; 0 entfernt die Zuordnung")] = None,
    plan_date: Annotated[str | None, Field(description="YYYY-MM-DD; leerer String nimmt die Aufgabe aus dem Plan")] = None,
) -> dict:
    """Felder einer Aufgabe ändern. Nicht angegebene Felder bleiben unverändert."""
    current = require(task_id)
    fields: dict = {}
    if title is not None:
        if not title.strip():
            raise ToolError("Titel darf nicht leer sein")
        fields["title"] = title.strip()
    if notes is not None:
        fields["notes"] = notes.strip()
    if status is not None:
        fields["status"] = status
    if due_date is not None:
        fields["due_date"] = check_date(due_date) if due_date else None
        if not due_date:
            fields["due_time"] = None
    if due_time is not None:
        if due_time and not (fields.get("due_date") or (current["due_date"] and "due_date" not in fields)):
            raise ToolError("due_time braucht ein due_date")
        fields["due_time"] = check_time(due_time) if due_time else None
    if priority is not None:
        fields["priority"] = None if priority == "none" else priority
    if project is not None:
        fields["project"] = store.canonical_project(project)
    if tags is not None:
        fields["tags"] = clean_tags(tags)
    if quest_id is not None:
        fields["quest_id"] = require_quest(quest_id)["id"] if quest_id else None
    if plan_date is not None:
        fields["plan_date"] = check_date(plan_date) if plan_date else None
        if fields["plan_date"] != current["plan_date"]:
            fields["plan_order"] = None  # am neuen Tag hinten anstellen, bis der Nutzer umsortiert
    if not fields:
        return current
    now = now_iso()
    # Erledigte oder zurückgestellte Aufgaben laufen nicht weiter
    running = store.running_session()
    if fields.get("status") in ("done", "deferred") and running and running["task_id"] == task_id:
        store.stop_session(now)
    return store.update_task(task_id, fields, now)


@mcp.tool(title="Aufgaben erledigen", annotations=WRITE)
def complete_tasks(task_ids: list[int]) -> dict:
    """Eine oder mehrere Aufgaben als erledigt markieren."""
    for task_id in task_ids:
        require(task_id)
    return {"completed": [update_task(i, status="done") for i in task_ids]}


@mcp.tool(
    title="Aufgaben löschen",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
)
def delete_tasks(task_ids: list[int]) -> dict:
    """Aufgaben endgültig löschen. Für Erledigtes lieber complete_tasks verwenden."""
    for task_id in task_ids:
        require(task_id)
    return {"deleted": [i for i in task_ids if store.delete_task(i)]}


@mcp.tool(title="Quests anzeigen", annotations=READ)
def list_quests(include_completed: bool = False) -> dict:
    """Quests (übergeordnete Ziele) mit Anzahl offener Aufgaben und erfasster Zeit diese Woche und gesamt."""
    monday, _ = week_bounds(today())
    sessions = store.sessions()
    quest_of = {t["id"]: t["quest_id"] for t in store.all_tasks()}
    open_count: dict[int, int] = {}
    for t in store.query_tasks(["status IN ('todo', 'doing')", "quest_id IS NOT NULL"], [], 10000):
        open_count[t["quest_id"]] = open_count.get(t["quest_id"], 0) + 1
    out = []
    for q in store.quests():
        if q["status"] == "completed" and not include_completed:
            continue
        mine = [x for x in sessions if quest_of.get(x["task_id"]) == q["id"]]
        week = [x for x in mine if x["started_at"][:10] >= monday.isoformat()]
        out.append({**q, "open_tasks": open_count.get(q["id"], 0),
                    "this_week": duration(sum(map(seconds, week))), "total": duration(sum(map(seconds, mine)))})
    return {"quests": out}


@mcp.tool(title="Quest anlegen", annotations=WRITE)
def add_quest(
    title: str,
    notes: Annotated[str, Field(description="Warum das Ziel wichtig ist, woran man den Erfolg erkennt")] = "",
    color: Annotated[str | None, Field(description="#rrggbb, sonst automatisch")] = None,
) -> dict:
    """Neue Quest (übergeordnetes Ziel) anlegen. Vorher mit list_quests prüfen, ob es sie schon gibt."""
    if not title.strip():
        raise ToolError("Titel darf nicht leer sein")
    color = check_color(color) if color else QUEST_COLORS[len(store.quests()) % len(QUEST_COLORS)]
    return store.insert_quest({"title": title.strip(), "notes": notes.strip(), "color": color}, now_iso())


@mcp.tool(title="Quest ändern", annotations=WRITE)
def update_quest(
    quest_id: int,
    title: str | None = None,
    notes: str | None = None,
    color: Annotated[str | None, Field(description="#rrggbb")] = None,
    status: Annotated[Literal["active", "completed"] | None, Field(description="completed = Ziel erreicht")] = None,
) -> dict:
    """Quest umbenennen, beschreiben, umfärben, abschließen oder wieder aktivieren."""
    current = require_quest(quest_id)
    fields: dict = {}
    if title is not None:
        if not title.strip():
            raise ToolError("Titel darf nicht leer sein")
        fields["title"] = title.strip()
    if notes is not None:
        fields["notes"] = notes.strip()
    if color is not None:
        fields["color"] = check_color(color)
    if status is not None:
        fields["status"] = status
    return store.update_quest(quest_id, fields, now_iso()) if fields else current


@mcp.tool(title="Fokus starten", annotations=WRITE)
def start_focus(task_id: int) -> dict:
    """Startet den Timer für eine Aufgabe. Ein laufender Timer einer anderen Aufgabe wird beendet.
    Eine offene Aufgabe wechselt dabei auf 'doing'."""
    task = require(task_id)
    if task["status"] in ("done", "deferred"):
        raise ToolError("Die Aufgabe ist erledigt oder zurückgestellt")
    now = now_iso()
    store.start_session(task_id, now)
    if task["status"] == "todo":
        store.update_task(task_id, {"status": "doing"}, now)
    return {"focus": focus_state()}


@mcp.tool(title="Fokus beenden", annotations=WRITE)
def stop_focus(complete: Annotated[bool, Field(description="Aufgabe dabei als erledigt markieren")] = False) -> dict:
    """Hält den laufenden Timer an und speichert die Zeit."""
    running = store.running_session()
    if running is None:
        return {"stopped": None}
    stopped = store.stop_session(now_iso())
    task = update_task(running["task_id"], status="done") if complete else store.get_task(running["task_id"])
    return {"stopped": {"task": task, "duration": duration(seconds(stopped)) if stopped else "unter 10 s, verworfen"}}


@mcp.tool(title="Zeitauswertung", annotations=READ)
def time_report(
    date_from: Annotated[str | None, Field(description="YYYY-MM-DD, Standard: Montag dieser Woche")] = None,
    date_to: Annotated[str | None, Field(description="YYYY-MM-DD, inklusive, Standard: Sonntag dieser Woche")] = None,
) -> dict:
    """Erfasste Fokuszeit im Zeitraum: gesamt, Quest-Zeit gegenüber Sonstigem, je Quest, je Tag und je Aufgabe."""
    monday, sunday = week_bounds(today())
    start = check_date(date_from) if date_from else monday.isoformat()
    end = check_date(date_to) if date_to else sunday.isoformat()
    tasks = {t["id"]: t for t in store.all_tasks()}
    quests = {q["id"]: q["title"] for q in store.quests()}
    now = datetime.now(TZ)
    by_quest: dict[str, int] = {}
    by_day: dict[str, int] = {}
    by_task: dict[int, int] = {}
    quest_secs = total = 0
    for x in store.sessions(start, end):
        secs = seconds(x, now)
        total += secs
        quest_id = tasks.get(x["task_id"], {}).get("quest_id")
        if quest_id:
            quest_secs += secs
            by_quest[quests.get(quest_id, "?")] = by_quest.get(quests.get(quest_id, "?"), 0) + secs
        by_day[x["started_at"][:10]] = by_day.get(x["started_at"][:10], 0) + secs
        by_task[x["task_id"]] = by_task.get(x["task_id"], 0) + secs
    return {
        "from": start, "to": end,
        "total": duration(total), "quest_time": duration(quest_secs), "other_time": duration(total - quest_secs),
        "quest_share_percent": round(100 * quest_secs / total) if total else 0,
        "weekly_target_hours": weekly_target(),
        "by_quest": {k: duration(v) for k, v in sorted(by_quest.items(), key=lambda kv: -kv[1])},
        "by_day": {k: duration(v) for k, v in sorted(by_day.items())},
        "by_task": [{"task_id": k, "title": tasks[k]["title"] if k in tasks else "?", "time": duration(v)}
                    for k, v in sorted(by_task.items(), key=lambda kv: -kv[1])[:20]],
    }


# --- Ablage ---------------------------------------------------------------


def require_drop(drop_id: int) -> dict:
    drop = store.get_drop(drop_id)
    if drop is None:
        raise ToolError(f"Drop {drop_id} existiert nicht")
    return drop


def check_category(name: str) -> str:
    found = drops.find_category(store, name)
    if found is None:
        raise ToolError(f"Unbekannte Kategorie '{name}'. Vorhanden: {', '.join(drops.categories(store))}")
    return found


def check_drop_text(text: str, allow_empty: bool = False) -> str:
    """Leer ist nur erlaubt, wenn der Drop Anhänge hat."""
    text = text.strip()
    if not text and not allow_empty:
        raise ToolError("Der Text darf nicht leer sein")
    if len(text) > drops.MAX_TEXT:
        raise ToolError(f"Der Text ist zu lang (höchstens {drops.MAX_TEXT} Zeichen)")
    return text


def create_drop(text: str, source: str, category: str | None = None, tags: list[str] | None = None,
                attachments: list[dict] | None = None, project: str | None = None, task_ids: list[int] | None = None) -> dict:
    """Ohne Kategorie sortiert die KI im Hintergrund ein; das Ergebnis kommt live in der Oberfläche an.
    attachments: schon gespeicherte Dateien (FileStore.save)."""
    fields: dict = {"text": check_drop_text(text, allow_empty=bool(attachments)), "source": source, "tags": clean_tags(tags or []),
                    "project": store.canonical_project(project)}
    for task_id in task_ids or []:
        require(task_id)
    now = now_iso()
    if category:
        fields.update(category=check_category(category), sorted_at=now)
    drop = store.insert_drops([fields], now)[0]
    if attachments:
        store.add_files(drop["id"], attachments, now)
    if task_ids:
        store.link_drops([drop["id"]], list(dict.fromkeys(task_ids)), now)
    if attachments or task_ids:
        drop = store.get_drop(drop["id"])
    sorter.kick()  # Linkvorschau und – ohne Kategorie – Einsortieren im Hintergrund
    return drop


@mcp.tool(title="Tagesreihenfolge festlegen", annotations=WRITE)
def order_day(task_ids: Annotated[list[int], Field(description="Aufgaben eines Tages in der gewünschten Reihenfolge")]) -> dict:
    """Legt fest, in welcher Reihenfolge der Nutzer die Aufgaben eines Tages abarbeitet (unabhängig von der
    Priorität). Nicht genannte Aufgaben des Tages rücken danach ans Ende."""
    if not task_ids or len(task_ids) > 200:
        raise ToolError("1 bis 200 Aufgaben angeben")
    for task_id in task_ids:
        require(task_id)
    ids = list(dict.fromkeys(task_ids))
    store.set_order(ids, now_iso())
    return {"order": [{"id": t["id"], "title": t["title"]} for t in map(store.get_task, ids)]}


@mcp.tool(title="In der Ablage merken", annotations=WRITE)
def add_drop(
    text: Annotated[str, Field(description="Die Notiz wörtlich, Links vollständig")],
    category: Annotated[str | None, Field(description="Nur wenn der Nutzer eine nennt; sonst sortiert die App selbst ein")] = None,
    tags: list[str] | None = None,
    project: Annotated[str | None, Field(description="Projektpfad, Unterprojekte mit /")] = None,
    task_ids: Annotated[list[int] | None, Field(description="Aufgaben, zu denen die Notiz gehört")] = None,
) -> dict:
    """Etwas in der Ablage des Nutzers speichern, das er sich merken will: Idee, Link, Buch- oder Filmtipp,
    Zitat, Wissen. Keine Aufgaben – was zu erledigen ist, gehört per add_task auf die Aufgabenliste.
    Gehört die Notiz zu Aufgaben (Unterlagen, Links, Infos dazu), task_ids setzen."""
    return create_drop(text, "claude", category, tags, project=project, task_ids=task_ids)


@mcp.tool(title="Ablage durchsuchen", annotations=READ)
def list_drops(
    category: str | None = None,
    tag: str | None = None,
    search: Annotated[str | None, Field(description="Teiltext in Text oder Überschrift")] = None,
    project: Annotated[str | None, Field(description="Projektpfad; schließt Unterprojekte ein")] = None,
    task_id: Annotated[int | None, Field(description="Nur Drops zu dieser Aufgabe")] = None,
    include_archived: bool = False,
    limit: int = 50,
) -> dict:
    """Notizen aus der Ablage, neueste zuerst (angeheftete oben), dazu alle Kategorien mit Anzahl.
    Anhänge (Fotos, PDFs) erscheinen mit Namen; ansehen kann sie der Nutzer in der App. Die Suche
    findet auch Dateinamen und Text in PDFs."""
    where, params = ([] if include_archived else ["NOT archived"]), []
    if category:
        where.append("category = ? COLLATE NOCASE")
        params.append(category)
    if tag:
        where.append("EXISTS (SELECT 1 FROM json_each(drops.tags) WHERE value = ? COLLATE NOCASE)")
        params.append(tag.lstrip("#"))
    if search:
        where.append("""(text LIKE ? OR title LIKE ? OR EXISTS (SELECT 1 FROM drop_files f
                         WHERE f.drop_id = drops.id AND (f.name LIKE ? OR f.excerpt LIKE ?)))""")
        params += [f"%{search}%"] * 4
    if root := SEP.join(split_path(project)):
        where.append("(project = ? COLLATE NOCASE OR substr(project, 1, ?) = ? COLLATE NOCASE)")
        params += [root, len(root) + 1, root + SEP]
    if task_id is not None:
        where.append("EXISTS (SELECT 1 FROM drop_tasks l WHERE l.drop_id = drops.id AND l.task_id = ?)")
        params.append(task_id)
    found = store.query_drops(where, params, max(1, min(limit, 500)))
    used = {r["category"]: r["total"] for r in store.drop_categories_used()}
    return {"count": len(found), "drops": found,
            "categories": [{"name": c, "count": used.get(c, 0)} for c in drops.categories(store)]}


@mcp.tool(title="Drop ändern", annotations=WRITE)
def update_drop(
    drop_id: int,
    text: str | None = None,
    title: Annotated[str | None, Field(description="Leerer String entfernt die Überschrift")] = None,
    category: Annotated[str | None, Field(description="Vorhandene Kategorie; leerer String = unsortiert")] = None,
    tags: Annotated[list[str] | None, Field(description="Ersetzt alle Tags; [] entfernt sie")] = None,
    pinned: bool | None = None,
    archived: bool | None = None,
    project: Annotated[str | None, Field(description="Projektpfad; leerer String entfernt das Projekt")] = None,
    task_ids: Annotated[list[int] | None, Field(description="Ersetzt alle verknüpften Aufgaben; [] löst sie")] = None,
) -> dict:
    """Felder eines Drops ändern. Nicht angegebene Felder bleiben unverändert. Zum Hinzufügen einzelner
    Verknüpfungen ohne die übrigen zu ersetzen: link_drops."""
    current = require_drop(drop_id)
    fields: dict = {}
    if text is not None:
        fields["text"] = check_drop_text(text, allow_empty=bool(current["files"]))
        if links.first_url(fields["text"]) != links.first_url(current["text"]):
            fields.update(link=None, link_at=None)  # anderer Link, neue Vorschau
    if title is not None:
        fields["title"] = title.strip()[:120] or None
    if category is not None:
        # Eine Entscheidung des Nutzers: die KI fasst den Drop danach nicht mehr an
        fields.update(category=check_category(category) if category.strip() else None, suggestion=None, sorted_at=now_iso())
    if tags is not None:
        fields["tags"] = clean_tags(tags)
    if pinned is not None:
        fields["pinned"] = int(pinned)
    if archived is not None:
        fields["archived"] = int(archived)
    if project is not None:
        fields["project"] = store.canonical_project(project)
    if task_ids is not None:
        for task_id in task_ids:
            require(task_id)
        store.set_drop_tasks(drop_id, list(dict.fromkeys(task_ids)), now_iso())
    if not fields:
        return store.get_drop(drop_id) if task_ids is not None else current
    if "link_at" in fields:
        forget_link(drop_id)
    updated = store.update_drop(drop_id, fields, now_iso())
    if "link_at" in fields:
        sorter.kick()
    return updated


@mcp.tool(title="Drops mit Aufgaben verknüpfen", annotations=WRITE)
def link_drops(
    drop_ids: list[int],
    task_ids: list[int],
    unlink: Annotated[bool, Field(description="true löst die Verknüpfungen statt sie anzulegen")] = False,
) -> dict:
    """Verknüpft jeden der Drops mit jeder der Aufgaben (vorhandene Verknüpfungen bleiben). Die Aufgabe zeigt
    ihre Drops dann in der App unter „Aus der Ablage“."""
    if not drop_ids or not task_ids or len(drop_ids) * len(task_ids) > 2000:
        raise ToolError("Mindestens ein Drop und eine Aufgabe angeben")
    for drop_id in drop_ids:
        require_drop(drop_id)
    for task_id in task_ids:
        require(task_id)
    changed = store.link_drops(list(dict.fromkeys(drop_ids)), list(dict.fromkeys(task_ids)), now_iso(), unlink)
    return {"drops": [store.get_drop(i) for i in changed]}


def forget_link(drop_id: int) -> None:
    """Vorschaubild eines Links von der Platte nehmen."""
    drop = store.get_drop(drop_id, internal=True)
    if drop and drop["link"] and drop["link"].get("image"):
        files.remove(drop["link"]["image"])


@mcp.tool(
    title="Drops löschen",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
)
def delete_drops(drop_ids: list[int]) -> dict:
    """Drops endgültig löschen. Zum Aufräumen lieber archivieren (update_drop archived=true)."""
    for drop_id in drop_ids:
        require_drop(drop_id)
    for drop_id in drop_ids:
        forget_link(drop_id)
        for stored in store.delete_drop(drop_id):
            files.remove(stored)
    return {"deleted": drop_ids}


# --- Weboberfläche ---------------------------------------------------------

_failed_logins: dict[str, list[float]] = {}
MAX_THROTTLED = 5000  # Adressen, die sich die Bremse merkt
_code_failures: list[float] = []
MAX_CODE_FAILURES = 5  # falsche 2FA-Codes nach richtigem Key in 15 Minuten, über alle Adressen


def client_ip(request: Request) -> str:
    """Adresse für die Bremse. IPv6 zählt als /64-Netz – sonst hätte ein einzelner Anschluss beliebig viele Versuche."""
    ip = request.headers.get("fly-client-ip") or (request.client.host if request.client else "?")
    try:
        parsed = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    return str(ipaddress.ip_network(f"{ip}/64", strict=False).network_address) if parsed.version == 6 else ip


async def throttled(request: Request, check, message: str) -> str | None:
    """Führt eine Prüfung mit Bremse gegen Durchprobieren aus (10 Fehlversuche je IP in 15 Minuten).
    Liefert eine Fehlermeldung oder None."""
    ip, now = client_ip(request), time.time()
    recent = [t for t in _failed_logins.get(ip, []) if t > now - 900]
    if len(recent) >= 10:
        return "Zu viele Fehlversuche. Bitte in 15 Minuten erneut versuchen."
    if check():
        _failed_logins.pop(ip, None)
        return None
    _failed_logins[ip] = [*recent, now]
    if len(_failed_logins) > MAX_THROTTLED:  # Speicher begrenzen, falls viele Adressen probieren
        for stale in [k for k, v in _failed_logins.items() if v[-1] < now - 900]:
            del _failed_logins[stale]
        while len(_failed_logins) > MAX_THROTTLED:  # alle noch frisch: die ältesten Einträge fallen heraus
            del _failed_logins[next(iter(_failed_logins))]
    await asyncio.sleep(1)
    return message


async def verify_login(request: Request, key: str | None, code: str) -> str | None:
    """Key (None = schon angemeldet) und – falls eingeschaltet – den zweiten Faktor prüfen.
    Der Code wird erst geprüft, wenn der Key stimmt, damit Fremde keine Wiederherstellungscodes verbrauchen."""
    two_factor = auth.two_factor_enabled()
    message = ("Der Code ist falsch." if key is None else "Key oder Code ist falsch.") if two_factor else "Der Key ist falsch."

    def check() -> bool:
        if key is not None and not auth.check_key(key):
            return False
        if not two_factor:
            return True
        # Wer den Key hat, könnte die sechs Ziffern von vielen Adressen aus durchprobieren. Deshalb zählen
        # falsche Codes nach richtigem Key für alle gemeinsam.
        now = time.time()
        _code_failures[:] = [t for t in _code_failures if t > now - 900]
        if len(_code_failures) >= MAX_CODE_FAILURES:
            return False
        if auth.check_second_factor(code):
            return True
        _code_failures.append(now)
        return False
    return await throttled(request, check, message)


def logged_in(request: Request) -> bool:
    return auth.check_session(request.cookies.get(SESSION_COOKIE))


def with_session(response: Response) -> Response:
    response.set_cookie(
        SESSION_COOKIE, auth.make_session(), max_age=90 * 24 * 3600, httponly=True,
        secure=PUBLIC_URL.startswith("https://"), samesite="lax",
    )
    return response


def same_origin(request: Request) -> bool:
    """CSRF-Schutz für schreibende Browser-Anfragen: nur von der eigenen Seite."""
    origin = request.headers.get("origin")
    if origin is None:
        return request.headers.get("sec-fetch-site") in (None, "same-origin")
    return origin == f"{request.url.scheme}://{request.url.netloc}" or origin == PUBLIC_URL


def guard(request: Request) -> Response | None:
    """Schreibende Browser-Anfragen: angemeldet und von der eigenen Seite."""
    if not logged_in(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not same_origin(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return None


def tool_error(e: ToolError) -> Response:
    return JSONResponse({"error": str(e)}, status_code=404 if "existiert nicht" in str(e) else 400)


def signed_in(handler):
    """Lesende Route der Oberfläche: nur mit Anmeldung."""
    @functools.wraps(handler)
    async def route(request: Request) -> Response:
        if not logged_in(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await handler(request)
    return route


def writes(handler):
    """Schreibende Route der Oberfläche: angemeldet, von der eigenen Seite, Eingabefehler als JSON-Antwort."""
    @functools.wraps(handler)
    async def route(request: Request) -> Response:
        if denied := guard(request):
            return denied
        try:
            return await handler(request)
        except ToolError as e:
            return tool_error(e)
        except (KeyError, ValueError, TypeError) as e:  # kaputtes JSON, fehlende oder falsch getypte Felder
            log.info("Ungültige Anfrage an %s: %s", request.url.path, type(e).__name__)
            return JSONResponse({"error": "Ungültige Anfrage"}, status_code=400)
    return route


async def json_object(request: Request) -> dict:
    body = await request.json()
    if not isinstance(body, dict):
        raise TypeError("JSON-Objekt erwartet")
    return body


def is_str_list(value) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


# Anhänge und Vorschaubilder ändern sich unter ihrer Adresse nie
PRIVATE_FOREVER = "private, max-age=31536000, immutable"


# Login- und Freigabeseiten kommen ohne Skripte aus. Kein form-action: Nach der OAuth-Freigabe leitet
# der Server zum Client (z. B. claude.ai) weiter, das würde form-action blockieren.
CARD_CSP = ("default-src 'none'; style-src 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
            "img-src 'self' data:; manifest-src 'self'; frame-ancestors 'self'; base-uri 'none'")


def page(title: str, body: str, status_code: int = 200) -> HTMLResponse:
    template = (STATIC / "card.html").read_text()
    return HTMLResponse(template.replace("{{title}}", html.escape(title)).replace("{{body}}", body), status_code,
                        headers={"Content-Security-Policy": CARD_CSP, "Cache-Control": "no-store"})


def key_form(action: str, error: str | None, hidden: str = "", button: str = "Anmelden", ask_key: bool = True) -> str:
    err = f'<p class="error">{html.escape(error)}</p>' if error else ""
    key = """<label class="field"><input type="password" name="key" required autofocus autocomplete="current-password" placeholder=" ">
      <span>Zugangs-Key</span></label>""" if ask_key else ""
    code = f"""<label class="field"><input name="code" required {"" if ask_key else "autofocus"} inputmode="numeric"
      autocomplete="one-time-code" maxlength="20" placeholder=" "><span>Code aus der Authenticator-App</span></label>
      <p class="hint">Handy nicht zur Hand? Ein Wiederherstellungscode funktioniert auch.</p>""" if auth.two_factor_enabled() else ""
    return f"""<form method="post" action="{action}">
      {hidden}
      {key}{code}
      {err}
      <div class="actions"><button class="filled" type="submit">{button}</button></div>
    </form>"""


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> Response:
    return JSONResponse({"ok": True})


def accepts_gzip(request: Request) -> bool:
    return "gzip" in request.headers.get("accept-encoding", "")


def compressed(request: Request, body: bytes, media_type: str, headers: dict[str, str]) -> Response:
    headers = {**headers, "Vary": "Accept-Encoding"}
    if len(body) > 1024 and accepts_gzip(request):
        return Response(gzip.compress(body, 6), media_type=media_type, headers={**headers, "Content-Encoding": "gzip"})
    return Response(body, media_type=media_type, headers=headers)


_page_cache: dict = {}


def index_page() -> tuple[bytes, bytes, str]:
    """index.html roh und gzip-komprimiert, neu eingelesen nur wenn sich die Datei ändert."""
    path = STATIC / "index.html"
    mtime = path.stat().st_mtime_ns
    if _page_cache.get("mtime") != mtime:
        raw = path.read_bytes()
        # Nur das eine eingebettete Skript darf laufen – eingeschleustes HTML kann kein Skript ausführen
        scripts = re.findall(rb"<script>(.*?)</script>", raw, re.DOTALL)
        hashes = " ".join(f"'sha256-{base64.b64encode(hashlib.sha256(x).digest()).decode()}'" for x in scripts)
        csp = (f"default-src 'self'; script-src {hashes}; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
               "font-src https://fonts.gstatic.com; img-src 'self' data: blob:; connect-src 'self'; worker-src 'self'; "
               "manifest-src 'self'; object-src 'none'; frame-ancestors 'self'; base-uri 'none'; form-action 'self'")
        _page_cache.update(mtime=mtime, raw=raw, gz=gzip.compress(raw, 9), etag=f'"{hashlib.sha1(raw).hexdigest()[:16]}"', csp=csp)
    return _page_cache["raw"], _page_cache["gz"], _page_cache["etag"]


@mcp.custom_route("/", methods=["GET"])
async def index(request: Request) -> Response:
    if not logged_in(request):
        return RedirectResponse("/login", status_code=303)
    raw, gz, etag = index_page()
    headers = {"Cache-Control": "no-cache", "ETag": etag, "Vary": "Accept-Encoding", "Content-Security-Policy": _page_cache["csp"]}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    if accepts_gzip(request):
        return Response(gz, media_type="text/html; charset=utf-8", headers={**headers, "Content-Encoding": "gzip"})
    return Response(raw, media_type="text/html; charset=utf-8", headers=headers)


@mcp.custom_route("/login", methods=["GET", "POST"])
async def login(request: Request) -> Response:
    error = None
    if request.method == "POST" and not same_origin(request):
        # Fremde Seiten dürfen keine Fehlversuche auslösen (das würde dich für 15 Minuten aussperren)
        return page("Abgelehnt", '<h1>Anfrage abgelehnt</h1><p class="sub">Das Formular kam nicht von dieser Seite.</p>', 403)
    if request.method == "POST":
        form = await request.form()
        error = await verify_login(request, str(form.get("key", "")), str(form.get("code", "")))
        if error is None:
            return with_session(RedirectResponse("/", status_code=303))
    elif logged_in(request):
        return RedirectResponse("/", status_code=303)
    what = "deinem Zugangs-Key und dem Code aus der Authenticator-App" if auth.two_factor_enabled() else "deinem Zugangs-Key"
    body = f'<h1>Aufgaben</h1><p class="sub">Melde dich mit {what} an.</p>' + key_form("/login", error)
    return page("Anmelden", body, 401 if error else 200)


@mcp.custom_route("/logout", methods=["POST"])
async def logout(request: Request) -> Response:
    if not same_origin(request):
        return Response(status_code=403)
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


@mcp.custom_route("/api/tasks", methods=["GET"])
@signed_in
async def api_tasks(request: Request) -> Response:
    etag = data_etag()
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    body = JSONResponse({
        "today": today().isoformat(), "now": now_iso(), "tasks": store.all_tasks(),
        "quests": store.quests(), "sessions": store.sessions(), "drops": store.all_drops(),
        "projects": store.project_paths(), "settings": settings_payload(),
    }).body
    return compressed(request, body, "application/json", {"ETag": etag, "Cache-Control": "no-cache"})


@mcp.custom_route("/api/events", methods=["GET"])
@signed_in
async def api_events(request: Request) -> Response:
    """Server-Sent Events: jede Änderung (Web, Handy, Claude) kommt sofort bei allen offenen Seiten an."""
    return StreamingResponse(live.stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


EDITABLE = {"title", "notes", "status", "due_date", "due_time", "priority", "project", "tags", "quest_id", "plan_date"}


def invalid_fields(body: dict, statuses: tuple[str, ...] = STATUSES) -> str | None:
    """Typprüfung, die bei MCP-Aufrufen das SDK übernimmt."""
    for key in ("title", "notes", "due_date", "due_time", "project", "plan_date", "color", "started_at", "ended_at"):
        if key in body and not isinstance(body[key], str):
            return f"{key} muss ein Text sein"
    if body.get("quest_id", 0) is None:
        body["quest_id"] = 0  # null aus der Oberfläche = Zuordnung entfernen
    for key in ("quest_id", "task_id"):
        if key in body and (not isinstance(body[key], int) or isinstance(body[key], bool)):
            return f"{key} muss eine Zahl sein"
    if "status" in body and body["status"] not in statuses:
        return f"status muss einer von {', '.join(statuses)} sein"
    if "priority" in body and body["priority"] not in (*PRIORITIES, "none"):
        return "priority muss low, medium, high oder none sein"
    if "tags" in body and not is_str_list(body["tags"]):
        return "tags muss eine Liste von Texten sein"
    return None


def id_list(body: dict, key: str, most: int = 500) -> list[int]:
    ids = body.get(key)
    if not isinstance(ids, list) or not ids or len(ids) > most or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        raise ToolError(f"{key} muss eine Liste von IDs sein")
    return list(dict.fromkeys(ids))


@mcp.custom_route("/api/links", methods=["POST"])
@writes
async def api_links(request: Request) -> Response:
    """{"drop_ids": [...], "task_ids": [...], "unlink": false}: jede Kombination verknüpfen bzw. lösen."""
    body = await json_object(request)
    return JSONResponse(link_drops(id_list(body, "drop_ids"), id_list(body, "task_ids"), body.get("unlink") is True))


@mcp.custom_route("/api/drops/project", methods=["POST"])
@writes
async def api_drops_project(request: Request) -> Response:
    """{"ids": [...], "project": "Pfad" oder ""}: mehrere Drops auf einmal einem Projekt zuordnen."""
    body = await json_object(request)
    ids, raw = id_list(body, "ids"), body.get("project")
    if not isinstance(raw, str):
        raise ToolError("project muss ein Text sein")
    for drop_id in ids:
        require_drop(drop_id)
    project = store.canonical_project(raw)
    if project:
        store.add_project(project, now_iso())
    store.update_drops_where(f"id IN ({', '.join('?' for _ in ids)})", ids, {"project": project}, now_iso())
    return JSONResponse({"project": project, "drops": [store.get_drop(i) for i in ids]})


@mcp.custom_route("/api/tasks/order", methods=["POST"])
@writes
async def api_task_order(request: Request) -> Response:
    """Reihenfolge eines Tages: {"ids": [...]} in der gewünschten Folge, optional "plan_date" für alle."""
    body = await json_object(request)
    ids, moved, day = body.get("ids"), body.get("task_id"), body.get("plan_date")
    if not isinstance(ids, list) or not ids or len(ids) > 200 or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        raise ToolError("ids muss eine Liste von Aufgaben-IDs sein")
    if moved is not None and (moved not in ids or not isinstance(day, str)):
        raise ToolError("task_id muss in ids stehen und plan_date ein Datum sein")
    for task_id in ids:
        require(task_id)
    store.set_order(list(dict.fromkeys(ids)), now_iso(), (moved, check_date(day)) if moved is not None else None)
    return Response(status_code=204)


@mcp.custom_route("/api/tasks/{task_id:int}", methods=["PATCH", "DELETE"])
@writes
async def api_task(request: Request) -> Response:
    task_id = request.path_params["task_id"]
    if request.method == "DELETE":
        delete_tasks([task_id])
        return Response(status_code=204)
    return JSONResponse(update_task(task_id, **await json_body(request, EDITABLE)))  # gleiche Prüfregeln wie das MCP-Tool


async def json_body(request: Request, allowed: set[str], statuses: tuple[str, ...] = STATUSES) -> dict:
    body = await request.json()
    if not isinstance(body, dict) or not set(body) <= allowed:
        raise ToolError(f"Erlaubte Felder: {', '.join(sorted(allowed))}")
    if problem := invalid_fields(body, statuses):
        raise ToolError(problem)
    return body


@mcp.custom_route("/api/quests", methods=["POST"])
@mcp.custom_route("/api/quests/{quest_id:int}", methods=["PATCH", "DELETE"])
@writes
async def api_quest(request: Request) -> Response:
    if request.method == "POST":
        return JSONResponse(add_quest(**await json_body(request, {"title", "notes", "color"})))
    quest_id = request.path_params["quest_id"]
    if request.method == "DELETE":
        require_quest(quest_id)
        store.delete_quest(quest_id)
        return Response(status_code=204)
    return JSONResponse(update_quest(quest_id, **await json_body(request, {"title", "notes", "color", "status"}, QUEST_STATUSES)))


def project_path(body: dict, key: str = "path", canonical: bool = True) -> str:
    """Pfad aus der Anfrage; canonical übernimmt die Schreibweise vorhandener Projekte."""
    value = body.get(key)
    path = (store.canonical_project(value) if canonical else SEP.join(split_path(value))) if isinstance(value, str) else None
    if not path:
        raise ToolError("Projektname fehlt")
    if len(path) > 200:
        raise ToolError("Projektpfad zu lang (höchstens 200 Zeichen)")
    return path


@mcp.custom_route("/api/projects", methods=["POST", "PATCH", "DELETE"])
@writes
async def api_projects(request: Request) -> Response:
    """Anlegen {path}, umbenennen oder verschieben {path, to}, löschen {path} – Pfade mit / für Unterprojekte."""
    body = await json_object(request)
    path, now = project_path(body), now_iso()
    if request.method == "POST":
        store.add_project(path, now)
        return JSONResponse({"path": path})
    if path not in store.project_paths():
        raise ToolError(f"Projekt „{path}“ gibt es nicht")
    if request.method == "DELETE":
        return JSONResponse({"tasks": store.delete_project(path, now)})
    # Oberprojekte in vorhandener Schreibweise; der Name selbst wie eingegeben (auch nur Groß/klein geändert),
    # außer er trifft ein anderes vorhandenes Projekt – dann wird dorthin zusammengeführt
    parts = split_path(project_path(body, "to", canonical=False))
    parent = store.canonical_project(SEP.join(parts[:-1]))
    to = f"{parent}{SEP}{parts[-1]}" if parent else parts[-1]
    others = {p.casefold(): p for p in store.project_paths() if not in_subtree(p, path)}
    to = others.get(to.casefold(), to)
    if in_subtree(to.casefold(), path.casefold()) and to.casefold() != path.casefold():
        raise ToolError("Ein Projekt kann nicht in sein eigenes Unterprojekt wandern")
    if to == path:
        return JSONResponse({"path": to, "merged": False, "tasks": []})
    return JSONResponse({"path": to, "merged": to.casefold() in others, "tasks": store.rename_project(path, to, now)})


@mcp.custom_route("/api/focus", methods=["POST"])
@writes
async def api_focus(request: Request) -> Response:
    """{"task_id": n} startet den Timer, {} hält ihn an."""
    body = await json_body(request, {"task_id"})
    return JSONResponse(start_focus(body["task_id"]) if "task_id" in body else stop_focus())


def checked_span(task_id: int, started_at: str, ended_at: str) -> tuple[int, str, str]:
    require(task_id)
    start, end = check_stamp(started_at), check_stamp(ended_at)
    span = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
    if span <= 0:
        raise ToolError("Das Ende muss nach dem Beginn liegen")
    if span > 24 * 3600:
        raise ToolError("Ein Eintrag darf höchstens 24 Stunden lang sein")
    return task_id, start, end


@mcp.custom_route("/api/sessions", methods=["POST"])
@mcp.custom_route("/api/sessions/{session_id:int}", methods=["PATCH", "DELETE"])
@writes
async def api_session(request: Request) -> Response:
    """Zeit nachtragen, korrigieren oder löschen."""
    fields = {"task_id", "started_at", "ended_at"}
    if request.method == "POST":
        body = await json_body(request, fields)
        return JSONResponse(store.insert_session(*checked_span(body["task_id"], body["started_at"], body["ended_at"])))
    session = store.get_session(request.path_params["session_id"])
    if session is None:
        raise ToolError("Eintrag existiert nicht")
    if request.method == "DELETE":
        store.delete_session(session["id"])
        return Response(status_code=204)
    if session["ended_at"] is None:
        raise ToolError("Der Timer läuft noch")
    body = {**session, **await json_body(request, fields)}
    task_id, start, end = checked_span(body["task_id"], body["started_at"], body["ended_at"])
    return JSONResponse(store.update_session(session["id"], {"task_id": task_id, "started_at": start, "ended_at": end}))


@mcp.custom_route("/api/tasks", methods=["POST"])
@writes
async def api_create_task(request: Request) -> Response:
    """Aufgabe direkt in der Oberfläche anlegen (ohne KI)."""
    body = await json_body(request, {"title", "notes", "plan_date", "due_date", "priority", "project", "quest_id"})
    if body.get("quest_id") == 0:
        body.pop("quest_id")
    if body.get("priority") == "none":
        body.pop("priority")
    return JSONResponse(add_task(**body))


@mcp.custom_route("/api/agent", methods=["POST"])
@writes
async def api_agent(request: Request) -> Response:
    """KI-Assistent: Beschreibung in eigenen Worten → angelegte Aufgaben."""
    body = await json_object(request)
    text = str(body.get("text", "")).strip()
    project = store.canonical_project(body["project"]) if isinstance(body.get("project"), str) else None
    if not text:
        return JSONResponse({"error": "Beschreib zuerst, was zu tun ist."}, status_code=400)
    if len(text) > 4000:
        return JSONResponse({"error": "Die Beschreibung ist zu lang (höchstens 4000 Zeichen)."}, status_code=400)
    try:
        reply, fields = await agent.run(text, project)
    except AgentError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    created = []
    for f in fields:
        try:
            created.append(add_task(**f))
        except ToolError:  # Felder verwerfen, Aufgabe behalten
            created.append(add_task(title=f["title"], notes=f.get("notes", ""), project=f.get("project")))
    return JSONResponse({"reply": reply, "tasks": created, "model": agent.config().model})


@mcp.custom_route("/api/agent/config", methods=["GET"])
@signed_in
async def api_agent_config(request: Request) -> Response:
    return JSONResponse(agent.public_config())


@mcp.custom_route("/api/agent/config", methods=["PUT"])
@writes
async def api_save_agent_config(request: Request) -> Response:
    body = await json_object(request)
    try:
        saved = agent.save(
            str(body.get("provider", "")), str(body.get("base_url") or ""), str(body.get("model") or ""),
            str(body["api_key"]) if body.get("api_key") else None, bool(body.get("clear_key")),
        )
    except AgentError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    store.touch_settings()
    sorter.kick()  # mit neuer KI-Konfiguration liegengebliebene Drops einsortieren
    return JSONResponse(saved)


@mcp.custom_route("/api/agent/models", methods=["POST"])
@writes
async def api_agent_models(request: Request) -> Response:
    """Modelle beim Anbieter abfragen – prüft dabei gleich den Key, auch vor dem Speichern."""
    body = await json_object(request)
    try:
        cfg = agent.draft(str(body.get("provider", "")), body.get("base_url"), body.get("api_key") or None)
        return JSONResponse({"models": await agent.models(cfg)})
    except AgentError as e:
        return JSONResponse({"error": str(e)}, status_code=400)


@mcp.custom_route(f"/skill/{SKILL_NAME}.zip", methods=["GET"])
async def skill_download(request: Request) -> Response:
    """Skill für Claude-Apps: legt Aufgaben über den todo-Connector genauso an wie der Assistent hier."""
    if not logged_in(request):
        return RedirectResponse("/login", status_code=303)
    return Response(skill_zip(), media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{SKILL_NAME}.zip"'})


@mcp.custom_route("/api/settings", methods=["PATCH"])
@writes
async def api_settings(request: Request) -> Response:
    target = (await json_object(request)).get("weekly_target_hours")
    if isinstance(target, bool) or not isinstance(target, (int, float)) or not 0 < target <= 168:
        return JSONResponse({"error": "Wochenziel muss zwischen 0 und 168 Stunden liegen"}, status_code=400)
    store.set_setting("weekly_target_hours", str(target))
    store.touch_settings()
    return JSONResponse(settings_payload())


# --- Ablage: Weboberfläche, Teilen-Menü und Kurzbefehl ------------------------

DROP_EDITABLE = {"text", "title", "category", "tags", "pinned", "archived", "project"}


def drop_body(body, allowed: set[str]) -> dict:
    if not isinstance(body, dict) or not set(body) <= allowed:
        raise ToolError(f"Erlaubte Felder: {', '.join(sorted(allowed))}")
    for key in ("text", "title", "category", "project"):
        if key in body and not isinstance(body[key], str):
            raise ToolError(f"{key} muss ein Text sein")
    for key in ("pinned", "archived"):
        if key in body and not isinstance(body[key], bool):
            raise ToolError(f"{key} muss true oder false sein")
    if "tags" in body and not is_str_list(body["tags"]):
        raise ToolError("tags muss eine Liste von Texten sein")
    return body


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def capture_allowed(request: Request) -> Response | None:
    """Ablegen geht aus der Oberfläche (Cookie) oder per Ablage-Token, z. B. aus einem iPhone-Kurzbefehl.
    Der Token darf nur das: neue Drops anlegen."""
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return guard(request)
    stored = store.get_setting("drop_token_hash") or ""
    candidate = token_hash(header[7:].strip())
    if error := await throttled(request, lambda: bool(stored) and hmac.compare_digest(candidate, stored), "Ungültiger Ablage-Token"):
        return JSONResponse({"error": error}, status_code=401)
    return None


@mcp.custom_route("/api/drops", methods=["POST"])
async def api_create_drop(request: Request) -> Response:
    """JSON {"text": …}, ein Formular (Feld text, beliebig viele Dateien) oder der Text als Body (text/plain)."""
    if denied := await capture_allowed(request):
        return denied
    uploaded: list[dict] = []
    try:
        content_type = request.headers.get("content-type", "")
        source = "app"
        if content_type.startswith("application/json"):
            body = drop_body(await request.json(), {"text", "category", "tags", "project"})
        elif content_type.startswith(("multipart/form-data", "application/x-www-form-urlencoded")):
            form = await request.form()
            text = form.get("text")
            project = form.get("project")
            body = {"text": text if isinstance(text, str) else "", "project": project if isinstance(project, str) else None}
            source = "share" if form.get("source") == "share" else "app"
            uploaded = await save_uploads(form)
        else:
            body = {"text": (await request.body()).decode()}
        return JSONResponse(create_drop(body.get("text", ""), source, body.get("category"), body.get("tags"), uploaded,
                                        project=body.get("project")))
    except ToolError as e:
        discard(uploaded)
        return tool_error(e)
    except (ValueError, TypeError):
        return JSONResponse({"error": "Ungültige Anfrage"}, status_code=400)


def discard(uploaded: list[dict]) -> None:
    """Schon gespeicherte Dateien einer abgelehnten Anfrage wieder von der Platte nehmen."""
    for f in uploaded:
        files.remove(f["stored"])


async def save_uploads(form) -> list[dict]:
    """Alle Dateien eines Formulars prüfen und speichern (Fotos verkleinert, ohne EXIF)."""
    uploads = [v for _, v in form.multi_items() if isinstance(v, UploadFile)]
    if len(uploads) > drops.MAX_FILES:
        raise ToolError(f"Höchstens {drops.MAX_FILES} Dateien je Anfrage")
    saved: list[dict] = []
    try:
        for upload in uploads:
            if upload.size or upload.filename:  # ein leeres Dateifeld ohne Auswahl übergehen
                saved.append(await asyncio.to_thread(files.save, upload.filename or "", upload.file))
    except drops.FileError as e:
        discard(saved)
        raise ToolError(str(e)) from None
    return saved


@mcp.custom_route("/api/drops/{drop_id:int}/files", methods=["POST"])
@writes
async def api_drop_files(request: Request) -> Response:
    """Weitere Anhänge an einen Drop – die Oberfläche lädt große Mengen in Portionen hoch."""
    drop = require_drop(request.path_params["drop_id"])
    uploaded = await save_uploads(await request.form())
    if not uploaded:
        raise ToolError("Keine Datei dabei")
    if len(drop["files"]) + len(uploaded) > drops.MAX_FILES_PER_DROP:
        discard(uploaded)
        raise ToolError(f"Höchstens {drops.MAX_FILES_PER_DROP} Anhänge je Drop")
    store.add_files(drop["id"], uploaded, now_iso())
    return JSONResponse(store.get_drop(drop["id"]))


@mcp.custom_route("/files/{file_id:int}", methods=["GET"])
@mcp.custom_route("/files/{file_id:int}/thumb", methods=["GET"])
@signed_in
async def drop_file(request: Request) -> Response:
    """Anhänge nur mit Anmeldung. Fotos und PDFs werden angezeigt, alles andere nur heruntergeladen."""
    f = store.get_file(request.path_params["file_id"])
    thumb = request.url.path.endswith("/thumb")
    if f is None or (thumb and f["kind"] == "file") or not (path := files.path(f["stored"], thumb)).is_file():
        return Response(status_code=404)
    disposition = "inline" if f["kind"] in ("image", "pdf") else "attachment"
    headers = {"Cache-Control": PRIVATE_FOREVER,
               "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(f['name'])}"}
    if f["kind"] != "pdf":  # der PDF-Betrachter des Browsers verträgt keine Sandbox
        headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return FileResponse(path, media_type="image/jpeg" if thumb else f["mime"], headers=headers)


@mcp.custom_route("/drops/{drop_id:int}/link.jpg", methods=["GET"])
@signed_in
async def link_image(request: Request) -> Response:
    drop = store.get_drop(request.path_params["drop_id"], internal=True)
    stored = ((drop or {}).get("link") or {}).get("image")
    if not stored or not (path := files.path(stored)).is_file():
        return Response(status_code=404)
    # Die Adresse enthält den Zeitpunkt der Vorschau (?v=…), daher darf lange gecacht werden
    return FileResponse(path, media_type="image/jpeg", headers={
        "Cache-Control": PRIVATE_FOREVER, "Content-Security-Policy": "default-src 'none'; sandbox"})


@mcp.custom_route("/api/files/{file_id:int}", methods=["DELETE"])
@writes
async def api_file(request: Request) -> Response:
    f = store.get_file(request.path_params["file_id"])
    if f is None:
        return JSONResponse({"error": "Datei existiert nicht"}, status_code=404)
    drop = store.get_drop(f["drop_id"])
    if drop and not drop["text"].strip() and len(drop["files"]) == 1:
        return JSONResponse({"error": "Das ist der ganze Inhalt – lösch stattdessen den Drop."}, status_code=400)
    store.delete_file(f["id"])
    files.remove(f["stored"])
    return Response(status_code=204)


@mcp.custom_route("/api/drops/{drop_id:int}", methods=["PATCH", "DELETE"])
@writes
async def api_drop(request: Request) -> Response:
    drop_id = request.path_params["drop_id"]
    if request.method == "DELETE":
        delete_drops([drop_id])
        return Response(status_code=204)
    return JSONResponse(update_drop(drop_id, **drop_body(await request.json(), DROP_EDITABLE)))


@mcp.custom_route("/api/drops/sort", methods=["POST"])
@writes
async def api_drops_sort(request: Request) -> Response:
    """Einsortieren erneut anstoßen, z. B. nach einem Fehler beim Anbieter."""
    sorter.kick()
    return JSONResponse({"ok": True})


@mcp.custom_route("/api/drops/hints", methods=["POST"])
@writes
async def api_drop_hints(request: Request) -> Response:
    """{"text": …} – Hinweise des Nutzers, die die KI beim Einsortieren mitbekommt."""
    text = (await json_object(request)).get("text")
    if not isinstance(text, str) or len(text) > drops.MAX_HINTS:
        return JSONResponse({"error": f"Höchstens {drops.MAX_HINTS} Zeichen"}, status_code=400)
    store.set_setting("drop_hints", text.strip())
    store.touch_settings()
    return JSONResponse({"hints": drops.hints(store)})


@mcp.custom_route("/api/drops/resort", methods=["POST"])
@writes
async def api_drops_resort(request: Request) -> Response:
    """Alle nicht archivierten Drops neu einsortieren: Kategorie und Tags werden verworfen, Links neu
    angeschaut (für den Seitentext). Überschriften bleiben."""
    if not agent.ready():
        return JSONResponse({"error": "Der KI-Assistent ist nicht eingerichtet."}, status_code=400)
    for d in store.all_drops():
        if not d["archived"] and d["link"] and d["link"]["image"]:
            forget_link(d["id"])
    count = store.update_drops_where("archived = 0", [], {"category": None, "suggestion": None, "tags": "[]",
                                                          "sorted_at": None, "link": None, "link_at": None}, now_iso())
    sorter.kick()
    return JSONResponse({"count": count})


@mcp.custom_route("/api/drop-categories/{action:str}", methods=["POST"])
@writes
async def api_drop_categories(request: Request) -> Response:
    """add, rename (in eine vorhandene = zusammenführen), delete (Drops werden neu einsortiert),
    accept und reject (Vorschlag der KI)."""
    action = request.path_params["action"]
    body = await json_object(request)
    name, new_name = drops.clean_category(str(body.get("name") or "")), drops.clean_category(str(body.get("new_name") or ""))
    if not name:
        return JSONResponse({"error": "Name fehlt"}, status_code=400)
    names, existing, now = drops.categories(store), drops.find_category(store, name), now_iso()
    if action in ("add", "accept"):
        if not existing:
            if len(names) >= drops.MAX_CATEGORIES:
                return JSONResponse({"error": f"Höchstens {drops.MAX_CATEGORIES} Kategorien"}, status_code=400)
            drops.save_categories(store, [*names, name])
        if action == "accept":
            store.update_drops_where("suggestion = ? COLLATE NOCASE", [name], {"category": existing or name, "suggestion": None}, now)
    elif action == "reject":
        drops.reject(store, name)
        store.update_drops_where("suggestion = ? COLLATE NOCASE", [name], {"suggestion": None}, now)
    elif action in ("rename", "delete"):
        if not existing:
            return JSONResponse({"error": f"Kategorie '{name}' existiert nicht"}, status_code=404)
        if action == "rename":
            if not new_name:
                return JSONResponse({"error": "Der neue Name fehlt"}, status_code=400)
            target = drops.find_category(store, new_name)
            if target and target != existing:  # in eine vorhandene Kategorie zusammenführen
                drops.save_categories(store, [n for n in names if n != existing])
            else:
                target = new_name
                drops.save_categories(store, [target if n == existing else n for n in names])
            store.update_drops_where("category = ?", [existing], {"category": target}, now)
        else:
            if len(names) == 1:
                return JSONResponse({"error": "Mindestens eine Kategorie muss bleiben"}, status_code=400)
            drops.save_categories(store, [n for n in names if n != existing])
            store.update_drops_where("category = ?", [existing], {"category": None, "sorted_at": None}, now)
            sorter.kick()
    else:
        return JSONResponse({"error": "Unbekannte Aktion"}, status_code=404)
    return JSONResponse({"categories": drops.categories(store)})


@mcp.custom_route("/api/drops/token", methods=["POST", "DELETE"])
@writes
async def api_drop_token(request: Request) -> Response:
    """Ablage-Token für Kurzbefehle und Skripte: wird nur einmal angezeigt, gespeichert ist nur sein Hash."""
    token = None if request.method == "DELETE" else "drop_" + secrets.token_urlsafe(24)
    store.set_setting("drop_token_hash", token_hash(token) if token else "")
    store.touch_settings()
    return JSONResponse({"token": token, "url": f"{PUBLIC_URL}/api/drops"})


@mcp.custom_route("/share", methods=["GET", "POST"])
async def share(request: Request) -> Response:
    """Ziel des Teilen-Menüs (Web Share Target). Den POST fängt der Service Worker ab, legt Text und
    Dateien zwischen und die Seite lädt sie mit der normalen Anmeldung hoch. Hier landet nur, wer
    (noch) keinen Service Worker hat."""
    return RedirectResponse("/#drops", status_code=303)


@mcp.custom_route("/oauth/login", methods=["GET", "POST"])
async def oauth_login(request: Request) -> Response:
    """Zustimmungsseite im OAuth-Flow: wer den Key kennt (oder schon eingeloggt ist), erlaubt den Zugriff."""
    if request.method == "POST":
        form = await request.form()
        request_id = str(form.get("req", ""))
    else:
        request_id = request.query_params.get("req", "")
    pending = auth.pending_request(request_id)
    if pending is None:
        return page("Abgelaufen", '<h1>Anfrage abgelaufen</h1><p class="sub">Bitte starte die Verbindung in Claude erneut.</p>', 400)
    client, params = pending
    client_name = html.escape(client.client_name or "Ein MCP-Client")
    target = html.escape(urlparse(str(params.redirect_uri)).hostname or str(params.redirect_uri))
    if request.method == "POST" and not same_origin(request):
        return page("Abgelehnt", '<h1>Anfrage abgelehnt</h1><p class="sub">Das Formular kam nicht von dieser Seite.</p>', 403)

    # Eine Freigabe gilt 90 Tage – deshalb immer Key (und ggf. Code) verlangen, auch wenn schon angemeldet.
    # Ein einzelner Klick auf einen untergeschobenen Link reicht so nicht.
    error = None
    if request.method == "POST":
        if form.get("action") == "deny":
            return RedirectResponse(auth.deny(request_id), status_code=303)
        error = await verify_login(request, str(form.get("key", "")), str(form.get("code", "")))
        if error is None:
            return with_session(RedirectResponse(auth.approve(request_id), status_code=303))

    hidden = f'<input type="hidden" name="req" value="{html.escape(request_id)}">'
    intro = (f'<h1>Zugriff erlauben?</h1><p class="sub"><b>{client_name}</b> möchte deine Aufgaben lesen, '
             f'anlegen und bearbeiten. Danach geht es weiter zu <b>{target}</b>.</p>')
    return page("Zugriff erlauben", intro + key_form("/oauth/login", error, hidden, "Erlauben"), 401 if error else 200)


# --- Sicherheit: Zwei-Faktor-Anmeldung & Abmelden überall --------------------


@mcp.custom_route("/api/security", methods=["GET"])
@signed_in
async def api_security(request: Request) -> Response:
    return JSONResponse({"two_factor": auth.two_factor_enabled(), "recovery_left": auth.recovery_left()})


@mcp.custom_route("/api/security/{action:str}", methods=["POST"])
@writes
async def api_security_action(request: Request) -> Response:
    action = request.path_params["action"]
    try:
        code = str((await request.json()).get("code", ""))
    except (ValueError, AttributeError):
        code = ""
    if action == "2fa-setup":
        if auth.two_factor_enabled():
            return JSONResponse({"error": "Die Zwei-Faktor-Anmeldung ist schon aktiv."}, status_code=400)
        return JSONResponse(auth.begin_two_factor(urlparse(PUBLIC_URL).hostname or "Aufgaben"))
    if action == "2fa-enable":
        result: dict = {}
        def enable() -> bool:
            result["codes"] = auth.enable_two_factor(code)
            return result["codes"] is not None
        if error := await throttled(request, enable, "Der Code passt nicht. Prüfe die Uhrzeit des Handys und versuch es erneut."):
            return JSONResponse({"error": error}, status_code=400)
        live.close_all()  # alte Sitzungen sind ungültig – offene Live-Verbindungen auch
        return with_session(JSONResponse({"recovery_codes": result["codes"]}))
    if action == "2fa-disable":
        if error := await throttled(request, lambda: auth.disable_two_factor(code), "Der Code ist falsch."):
            return JSONResponse({"error": error}, status_code=400)
        return JSONResponse({"ok": True})
    if action == "recovery-codes":
        if error := await throttled(request, lambda: auth.check_second_factor(code), "Der Code ist falsch."):
            return JSONResponse({"error": error}, status_code=400)
        return JSONResponse({"recovery_codes": auth.new_recovery_codes()})
    if action == "logout-all":
        auth.revoke_all()
        store.set_setting("drop_token_hash", "")  # auch Kurzbefehle verlieren den Zugang
        store.touch_settings()
        live.close_all()
        return with_session(JSONResponse({"ok": True}))
    return JSONResponse({"error": "Unbekannte Aktion"}, status_code=404)


# --- PWA & Push ------------------------------------------------------------


@mcp.custom_route("/manifest.webmanifest", methods=["GET"])
async def manifest(request: Request) -> Response:
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


@mcp.custom_route("/sw.js", methods=["GET"])
async def service_worker(request: Request) -> Response:
    return FileResponse(STATIC / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@mcp.custom_route("/icons/{name:str}", methods=["GET"])
async def icons(request: Request) -> Response:
    path = (STATIC / "icons" / request.path_params["name"]).resolve()
    if path.parent != (STATIC / "icons").resolve() or not path.is_file():
        return Response(status_code=404)
    return FileResponse(path, headers={"Cache-Control": "public, max-age=604800"})


@mcp.custom_route("/api/push", methods=["GET"])
@signed_in
async def api_push_key(request: Request) -> Response:
    return JSONResponse({"publicKey": push.public_key})


@mcp.custom_route("/api/push", methods=["POST", "DELETE"])
@writes
async def api_push(request: Request) -> Response:
    """POST: Abo speichern, DELETE: Abo entfernen."""
    body = await json_object(request)
    endpoint = body["endpoint"]
    if request.method == "DELETE":
        store.delete_subscription(endpoint)
        return Response(status_code=204)
    if not str(endpoint).startswith("https://"):
        raise ToolError("Ungültiges Abo")
    store.add_subscription(endpoint, body["keys"]["p256dh"], body["keys"]["auth"], request.headers.get("user-agent"))
    return JSONResponse({"ok": True})


@mcp.custom_route("/api/push/test", methods=["POST"])
@writes
async def api_push_test(request: Request) -> Response:
    sent = await push.send("Benachrichtigungen aktiv", "So sehen deine Erinnerungen aus.", tag="test")
    return JSONResponse({"sent": sent})


def allowed_hosts() -> list[str]:
    host = urlparse(PUBLIC_URL).netloc
    return [host, "localhost:*", "127.0.0.1:*"]


app = mcp.streamable_http_app(
    transport_security=TransportSecuritySettings(
        allowed_hosts=allowed_hosts(),
        allowed_origins=[PUBLIC_URL, "http://localhost:*", "http://127.0.0.1:*", "https://claude.ai"],
    ),
)

MAX_BODY = 1_000_000  # Bytes; die größten echten Anfragen sind Beschreibungen mit wenigen KB
MAX_UPLOAD = 60_000_000  # nur für Anhänge (bis zu 10 Dateien je Anfrage, je 25 MB nach Prüfung)
UPLOAD_PATH = re.compile(r"/api/drops(/\d+/files)?")

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
if PUBLIC_URL.startswith("https://"):
    SECURITY_HEADERS["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"


class TooLarge(Exception):
    """Der Anfragekörper überschreitet das Limit."""


class SecurityHeaders:
    """Reine ASGI-Middleware (bricht Streams wie SSE nicht auf): Sicherheits-Header auf allen Antworten und
    ein Größenlimit für Anfragen."""

    def __init__(self, app_):
        self.app = app_

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        length = dict(scope["headers"]).get(b"content-length", b"0")
        limit = MAX_UPLOAD if UPLOAD_PATH.fullmatch(scope["path"]) else MAX_BODY
        if length.isdigit() and int(length) > limit:
            await Response("Anfrage zu groß", status_code=413)(scope, receive, send)
            return
        received = 0

        async def counted_receive():
            # Ohne Content-Length (chunked, HTTP/2) greift die Prüfung oben nicht – also mitzählen
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise TooLarge
            return message

        started = False

        async def send_with_headers(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                for key, value in SECURITY_HEADERS.items():
                    headers.setdefault(key, value)
            await send(message)

        try:
            await self.app(scope, counted_receive, send_with_headers)
        except TooLarge:
            if not started:
                await Response("Anfrage zu groß", status_code=413)(scope, receive, send)


app.add_middleware(SecurityHeaders)

_mcp_lifespan = app.router.lifespan_context


@contextlib.asynccontextmanager
async def lifespan(app_):
    """MCP-Sessions plus Erinnerungs-Takt und Einsortieren der Ablage im Hintergrund."""
    live.start()
    reminders = asyncio.create_task(push.run())
    sorting = asyncio.create_task(sorter.run())
    try:
        async with _mcp_lifespan(app_):
            yield
    finally:
        reminders.cancel()
        sorting.cancel()


app.router.lifespan_context = lifespan


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    # httpx meldet jede Anfrage samt Adresse – so landeten Links aus der Ablage im Log
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # Offene Event-Streams sollen ein Deployment nicht aufhalten
    uvicorn.run(app, host="0.0.0.0", port=PORT, proxy_headers=True, forwarded_allow_ips="*", timeout_graceful_shutdown=3)


if __name__ == "__main__":
    main()
