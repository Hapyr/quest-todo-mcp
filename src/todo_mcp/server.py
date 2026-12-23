"""MCP-Server für eine persönliche Aufgabenliste mit Weboberfläche.

Neue Aufgaben entstehen ausschließlich über die MCP-Tools; die Website zeigt sie an und erlaubt
Bearbeiten, Statuswechsel und Löschen. Dazu kommen Quests (übergeordnete Ziele), die Tagesplanung
ohne feste Uhrzeiten, ein Fokus-Timer, der die Arbeitszeit je Aufgabe erfasst, und die Ablage für
Notizen an mich, die die KI in Kategorien einsortiert, und Kontakte: feste Angaben und fortlaufendes Wissen
über Menschen, die ich kenne.
"""

import asyncio
import base64
import collections
import contextlib
import functools
import gzip
import hashlib
import hmac
import html
import ipaddress
import json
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

from . import cal, contacts, dav, drops, habits, journal, links
from . import pow as proof
from .agent import CONTACT_FIELDS, SKILL_NAME, Agent, AgentError, skill_zip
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
# Rechenaufgabe vor Anmeldung und Freigabe: 20 Bit sind am Rechner unter einer Sekunde, am Handy wenige; 0 schaltet sie aus
pow = proof.Pow(int(os.environ.get("TODO_LOGIN_POW_BITS", "20")))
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
  selbst in Kategorien ein. Was zu erledigen ist, bleibt eine Aufgabe (`add_task`). Suchen mit `list_drops`.
- Journal: ein Eintrag je Tag, in den Worten des Nutzers. „Schreib ins Journal …“ → `write_journal` (hängt an
  den Tag an; nichts glätten, nichts dazuerfinden). Erwähnt er dabei Menschen aus seinen Kontakten, deren IDs
  als contact_ids mitgeben (vorher `list_contacts`; bei mehreren Treffern nachfragen). „Was habe ich über …
  geschrieben?“, „Wann war ich zuletzt …?“ → `list_journal`, den ganzen Text mit `get_journal`. Das Journal ist
  privat: nur lesen, wenn der Nutzer danach fragt, und Inhalte nicht ungefragt in andere Antworten tragen.
- Gewohnheiten: was täglich gilt und keine Uhrzeit braucht (früh aufstehen, meditieren, kein Alkohol) – keine
  Aufgaben. „Ich habe heute 40 Minuten meditiert“, „gestern nicht vegan“ → `log_habit` (ID aus `list_habits`).
  „Wie läuft meine Challenge?“ → `list_habits`. Neue Gewohnheit nur anlegen, wenn der Nutzer es so meint.
- Kontakte: Wissen über Menschen, die der Nutzer kennt. Feste Angaben (Name, Telefon, E-Mail, Geburtstag,
  Wohnort, Firma, Beziehung, Profile) stehen am Kontakt (`add_contact`/`update_contact`). Alles andere, was er
  über jemanden erzählt („Lisa zieht im März nach Hamburg“, „Tom verträgt keine Nüsse“), kommt per
  `add_contact_note` als Eintrag mit Datum und Uhrzeit dazu: ein Eintrag je Information, in seinen Worten,
  nichts dazuerfinden. Zuerst die Person mit `list_contacts(search=…)` suchen; bei mehreren Treffern
  nachfragen, ohne Treffer den Kontakt anlegen. Ändert sich eine feste Angabe (neue Nummer, neuer Job,
  Umzug), das Feld am Kontakt aktualisieren und nicht nur einen Eintrag schreiben.
  „Was weiß ich über …?“ → `get_contact`. „Wer hat bald Geburtstag?“ → `list_birthdays`.
  Gleicher Name heißt nicht derselbe Mensch: Sagt der Nutzer, zwei seien verschieden, `keep_contacts_apart`;
  gehört nur ein Teil einer Gruppe zusammen, den zusammenführen und den Rest als `different_ids` mitgeben.
  Doppelte Kontakte: `find_duplicate_contacts` schlägt Gruppen vor, `merge_contacts` führt eine zusammen
  (Einträge, Nummern und Tags wandern zum Kontakt, der bleibt). Nur zusammenführen, was der Nutzer bestätigt
  hat; Gruppen ohne `sure` erst zeigen und fragen."""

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
        "dav_token": bool(store.get_setting("dav_token_hash")),
        "feeds": store.feeds(),
        "habit_reminder": store.get_setting("habit_reminder") or "",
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


# --- Kontakte -------------------------------------------------------------

Entries = list[dict[str, str]]


def require_contact(contact_id: int) -> dict:
    contact = store.get_contact(contact_id)
    if contact is None:
        raise ToolError(f"Kontakt {contact_id} existiert nicht")
    return contact


def require_contact_note(note_id: int) -> dict:
    note = store.get_contact_note(note_id)
    if note is None:
        raise ToolError(f"Eintrag {note_id} existiert nicht")
    return note


def contact_fields(given: dict) -> dict:
    """Angaben prüfen und in die Form der Datenbank bringen. None = nicht angegeben, leer = entfernen."""
    fields: dict = {}
    try:
        for key, value in given.items():
            if value is None:
                continue
            if key in contacts.TEXT_FIELDS:
                fields[key] = contacts.clean_text(key, value)
            elif key in contacts.ENTRY_FIELDS:
                fields[key] = contacts.clean_entries(key, value)
            elif key == "birthday":
                fields[key] = contacts.check_birthday(value)
            elif key == "tags":
                fields[key] = clean_tags(value)
            elif key == "favorite":
                fields[key] = int(value)
    except contacts.ContactError as e:
        raise ToolError(str(e)) from None
    return fields


def with_age(contact: dict) -> dict:
    """Für Claude: Alter und nächster Geburtstag ausgerechnet dazu."""
    if contact.get("birthday"):
        nxt = contacts.next_birthday(contact["birthday"], today())
        contact["age"] = contacts.age(contact["birthday"], today())
        contact["next_birthday"] = nxt.isoformat() if nxt else None
    return contact


def create_contact(given: dict, source: str, note: str | None = None) -> dict:
    fields = contact_fields(given)
    if not contacts.has_identity(fields):
        raise ToolError("Ein Kontakt braucht mindestens einen Namen, eine Firma, eine Nummer oder eine E-Mail-Adresse")
    row = {**{key: "" for key in contacts.NAME_FIELDS}, **fields, "source": source}
    if note is not None and note.strip():
        row["notes"] = [{"text": check_contact_note(note)}]
    return store.get_contact(store.insert_contacts([row], now_iso())[0])


def check_contact_note(text: str) -> str:
    try:
        return contacts.check_note(text)
    except contacts.ContactError as e:
        raise ToolError(str(e)) from None


def create_contact_note(contact_id: int, text: str, noted_at: str | None, source: str) -> dict:
    require_contact(contact_id)
    now = now_iso()
    return store.add_contact_note(contact_id, check_contact_note(text), check_stamp(noted_at) if noted_at else now, source, now)


def contact_summary(c: dict) -> dict:
    """Kurzform für Listen: woran man die Person erkennt, ohne das ganze Wissen."""
    keys = ("id", "name", "nickname", "company", "job_title", "relation", "city", "birthday", "phones", "emails", "tags", "favorite")
    out = {k: c[k] for k in keys if c[k] not in (None, "", [], False)}
    out["notes"] = len(c["notes"])
    if c["notes"]:
        out["latest_note"] = {"noted_at": c["notes"][0]["noted_at"], "text": c["notes"][0]["text"][:200]}
    return out


@mcp.tool(title="Kontakte suchen", annotations=READ)
def list_contacts(
    search: Annotated[str | None, Field(description="Teiltext in Name, Spitzname, Firma, Wohnort, Beziehung, Nummer, E-Mail oder im festgehaltenen Wissen")] = None,
    tag: str | None = None,
    favorite: Annotated[bool | None, Field(description="true = nur Favoriten")] = None,
    limit: int = 50,
) -> dict:
    """Kontakte des Nutzers in Kurzform (Favoriten oben, dann nach Namen), mit der Zahl der Einträge und dem
    neuesten. Alles über eine Person liefert get_contact."""
    where, params = [], []
    for word in (search or "").split():
        where.append("""(first_name LIKE ? OR last_name LIKE ? OR nickname LIKE ? OR company LIKE ? OR job_title LIKE ? OR city LIKE ?
                         OR relation LIKE ? OR how_met LIKE ? OR phones LIKE ? OR emails LIKE ? OR tags LIKE ?
                         OR EXISTS (SELECT 1 FROM contact_notes n WHERE n.contact_id = contacts.id AND n.text LIKE ?))""")
        params += [f"%{word}%"] * 12
    if tag:
        where.append("EXISTS (SELECT 1 FROM json_each(contacts.tags) WHERE value = ? COLLATE NOCASE)")
        params.append(tag.lstrip("#"))
    if favorite:
        where.append("favorite")
    found = store.query_contacts(where, params, max(1, min(limit, 500)))
    return {"count": len(found), "contacts": [contact_summary(c) for c in found]}


@mcp.tool(title="Kontakt anzeigen", annotations=READ)
def get_contact(contact_id: int) -> dict:
    """Alles über eine Person: feste Angaben, Alter und nächster Geburtstag, dazu das festgehaltene Wissen
    (notes, neueste zuerst, jeweils mit Datum und Uhrzeit)."""
    return with_age(require_contact(contact_id))


@mcp.tool(title="Geburtstage", annotations=READ)
def list_birthdays(days: Annotated[int, Field(description="Wie viele Tage voraus")] = 30) -> dict:
    """Wer in den nächsten Tagen Geburtstag hat, der nächste zuerst."""
    day, horizon = today(), max(1, min(days, 366))
    coming = []
    for c in store.all_contacts():
        nxt = contacts.next_birthday(c["birthday"], day)
        if nxt and (nxt - day).days <= horizon:
            turns = contacts.age(c["birthday"], nxt)
            coming.append({"id": c["id"], "name": c["name"], "date": nxt.isoformat(), "weekday": WEEKDAYS[nxt.weekday()],
                           "in_days": (nxt - day).days, **({"turns": turns} if turns is not None else {})})
    return {"today": day.isoformat(), "birthdays": sorted(coming, key=lambda b: b["in_days"])}


@mcp.tool(title="Kontakt anlegen", annotations=WRITE)
def add_contact(
    first_name: str | None = None,
    last_name: str | None = None,
    nickname: str | None = None,
    phones: Annotated[Entries | None, Field(description='[{"label": "Mobil", "value": "+49 171 …"}]; label: Mobil, Privat, Arbeit, Fax oder Sonstige')] = None,
    emails: Annotated[Entries | None, Field(description='[{"label": "Privat", "value": "…"}]; label: Privat, Arbeit oder Sonstige')] = None,
    birthday: Annotated[str | None, Field(description="YYYY-MM-DD, ohne bekanntes Jahr --MM-DD")] = None,
    city: Annotated[str | None, Field(description="Wohnort")] = None,
    address: str | None = None,
    company: str | None = None,
    job_title: Annotated[str | None, Field(description="Beruf oder Position")] = None,
    relation: Annotated[str | None, Field(description="Beziehung zum Nutzer, kurz: Familie, Freundin, Kollege, Kunde …")] = None,
    how_met: Annotated[str | None, Field(description="Woher die beiden sich kennen")] = None,
    website: str | None = None,
    linkedin: Annotated[str | None, Field(description="Profil-Adresse")] = None,
    instagram: Annotated[str | None, Field(description="Benutzername oder Adresse")] = None,
    links: Annotated[Entries | None, Field(description='Weitere Profile: [{"label": "GitHub", "value": "https://…"}]')] = None,
    tags: list[str] | None = None,
    favorite: bool | None = None,
    note: Annotated[str | None, Field(description="Erstes Wissen über die Person, wird mit Datum und Uhrzeit festgehalten")] = None,
) -> dict:
    """Legt einen Kontakt an. Vorher mit list_contacts prüfen, ob es die Person schon gibt. Nur setzen, was der
    Nutzer genannt hat; alles, was in kein Feld passt, als note bzw. später per add_contact_note."""
    given = dict(locals())
    return create_contact(given, "claude", given.pop("note"))


@mcp.tool(title="Kontakt ändern", annotations=WRITE)
def update_contact(
    contact_id: int,
    first_name: str | None = None,
    last_name: str | None = None,
    nickname: Annotated[str | None, Field(description="Leerer String entfernt das Feld – gilt für alle Textfelder")] = None,
    phones: Annotated[Entries | None, Field(description="Ersetzt alle Nummern; vorhandene mitgeben, wenn nur eine dazukommt")] = None,
    emails: Annotated[Entries | None, Field(description="Ersetzt alle Adressen")] = None,
    birthday: Annotated[str | None, Field(description="YYYY-MM-DD, ohne bekanntes Jahr --MM-DD; leerer String entfernt ihn")] = None,
    city: str | None = None,
    address: str | None = None,
    company: str | None = None,
    job_title: str | None = None,
    relation: str | None = None,
    how_met: str | None = None,
    website: str | None = None,
    linkedin: str | None = None,
    instagram: str | None = None,
    links: Annotated[Entries | None, Field(description="Ersetzt alle weiteren Profile")] = None,
    tags: Annotated[list[str] | None, Field(description="Ersetzt alle Tags; [] entfernt sie")] = None,
    favorite: bool | None = None,
) -> dict:
    """Feste Angaben eines Kontakts ändern. Nicht angegebene Felder bleiben unverändert. Neues Wissen über die
    Person gehört nicht hierher, sondern in add_contact_note."""
    given = dict(locals())
    current = require_contact(given.pop("contact_id"))
    fields = contact_fields(given)
    if not fields:
        return current
    if not contacts.has_identity({**current, **fields}):
        raise ToolError("Ein Kontakt braucht mindestens einen Namen, eine Firma, eine Nummer oder eine E-Mail-Adresse")
    return store.update_contact(contact_id, fields, now_iso())


@mcp.tool(title="Wissen über eine Person festhalten", annotations=WRITE)
def add_contact_note(
    contact_id: int,
    text: Annotated[str, Field(description="Eine Information in den Worten des Nutzers")],
    noted_at: Annotated[str | None, Field(description="Nur wenn der Nutzer einen anderen Zeitpunkt nennt: YYYY-MM-DDTHH:MM; sonst jetzt")] = None,
) -> dict:
    """Hält fest, was der Nutzer über eine Person erzählt – mit Datum und Uhrzeit, fortlaufend. Ein Eintrag je
    Information. Feste Angaben (Nummer, Geburtstag, Wohnort, Job) stattdessen per update_contact setzen."""
    note = create_contact_note(contact_id, text, noted_at, "claude")
    return {"note": note, "contact": contact_summary(store.get_contact(contact_id))}


@mcp.tool(title="Eintrag ändern", annotations=WRITE)
def update_contact_note(
    note_id: int,
    text: str | None = None,
    noted_at: Annotated[str | None, Field(description="YYYY-MM-DDTHH:MM")] = None,
) -> dict:
    """Einen Eintrag aus dem Wissen über eine Person korrigieren (Text oder Zeitpunkt)."""
    current = require_contact_note(note_id)
    fields: dict = {}
    if text is not None:
        fields["text"] = check_contact_note(text)
    if noted_at is not None:
        fields["noted_at"] = check_stamp(noted_at)
    return store.update_contact_note(note_id, fields, now_iso()) if fields else current


@mcp.tool(
    title="Einträge löschen",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
)
def delete_contact_notes(note_ids: list[int]) -> dict:
    """Einträge aus dem Wissen über Personen endgültig löschen."""
    for note_id in note_ids:
        require_contact_note(note_id)
    for note_id in note_ids:
        store.delete_contact_note(note_id)
    return {"deleted": note_ids}


@mcp.tool(
    title="Kontakte löschen",
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False),
)
def delete_contacts(contact_ids: list[int]) -> dict:
    """Kontakte endgültig löschen, samt allem, was über sie festgehalten wurde."""
    for contact_id in contact_ids:
        require_contact(contact_id)
    for contact_id in contact_ids:
        store.delete_contact(contact_id)
    return {"deleted": contact_ids}


def distinct_pairs() -> set[frozenset[int]]:
    """Paare, die der Nutzer bei der Dublettensuche als verschiedene Menschen markiert hat."""
    try:
        return {frozenset(p) for p in json.loads(store.get_setting("contact_distinct") or "[]") if len(set(p)) == 2}
    except (ValueError, TypeError):
        return set()


def save_distinct(pairs: set[frozenset[int]]) -> None:
    alive = {c["id"] for c in store.all_contacts()}  # Gelöschte fallen bei der Gelegenheit heraus
    store.set_setting("contact_distinct", json.dumps(sorted(sorted(p) for p in pairs if len(p) == 2 and p <= alive)))


def mark_distinct(contact_ids: list[int], others: list[int] | None = None) -> None:
    """Als verschiedene Menschen merken: alle untereinander – oder, mit others, jeden aus contact_ids gegen jeden
    daraus (wie die beiden Seiten jeweils untereinander stehen, bleibt offen)."""
    new = ({frozenset((a, b)) for a in contact_ids for b in others} if others is not None
           else {frozenset((a, b)) for i, a in enumerate(contact_ids) for b in contact_ids[i + 1:]})
    save_distinct(distinct_pairs() | new)


def duplicate_contacts() -> list[dict]:
    return contacts.duplicate_groups(store.all_contacts(), distinct_pairs())


@mcp.tool(title="Doppelte Kontakte finden", annotations=READ)
def find_duplicate_contacts() -> dict:
    """Kontakte, die vermutlich dieselbe Person sind (gleiche Nummer, E-Mail-Adresse oder gleicher bzw. ähnlicher
    Name). Je Gruppe die Kontakte in Kurzform, der Grund, sure (nichts widerspricht sich), keep: der vollständigste,
    und apart: Paare darin, die der Nutzer schon als verschiedene Menschen markiert hat – die nie zusammenführen.
    Zusammenführen mit merge_contacts – vorher dem Nutzer zeigen, was zusammengelegt würde. Eine Gruppe muss nicht
    als Ganzes zusammen: nur einen Teil zusammenführen und den Rest per different_ids getrennt halten, oder mit
    keep_contacts_apart alle als verschieden merken."""
    by_id = {c["id"]: c for c in store.all_contacts()}
    groups = [{**g, "contacts": [contact_summary(by_id[i]) for i in g["ids"]]} for g in duplicate_contacts()]
    return {"count": len(groups), "groups": groups[:100]}


@mcp.tool(title="Kontakte zusammenführen",
          annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
def merge_contacts(
    keep_id: Annotated[int, Field(description="Dieser Kontakt bleibt; seine Angaben gehen vor")],
    merge_ids: Annotated[list[int], Field(description="Diese gehen in keep_id auf und verschwinden danach")],
    different_ids: Annotated[list[int] | None, Field(
        description="Kontakte aus derselben Dubletten-Gruppe, die andere Menschen sind (z. B. gleicher Name): "
                    "bleiben eigene Kontakte und werden nicht wieder mit diesem vorgeschlagen")] = None,
) -> dict:
    """Mehrere Kontakte derselben Person zu einem machen: Leere Felder werden gefüllt, Nummern, Adressen, Profile
    und Tags ergänzt, alle Einträge ziehen mit um. Lässt sich nicht rückgängig machen."""
    keep = require_contact(keep_id)
    others = [require_contact(i) for i in dict.fromkeys(merge_ids) if i != keep_id]
    if not others:
        raise ToolError("merge_ids braucht mindestens einen anderen Kontakt")
    gone = {c["id"] for c in others}
    different = [require_contact(i)["id"] for i in dict.fromkeys(different_ids or [])]
    if keep_id in different or gone & set(different):
        raise ToolError("different_ids darf keinen der Kontakte enthalten, die zusammengeführt werden")
    merged = store.merge_contacts(keep_id, sorted(gone), contacts.merged_fields(keep, others), now_iso())
    # Von wem die Aufgegangenen verschieden waren, von dem ist es jetzt der, der bleibt
    pairs = {frozenset(keep_id if i in gone else i for i in pair) for pair in distinct_pairs()}
    save_distinct(pairs | {frozenset((keep_id, i)) for i in different})
    return merged


@mcp.tool(title="Kontakte getrennt halten", annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                                                        idempotentHint=True, openWorldHint=False))
def keep_contacts_apart(
    contact_ids: Annotated[list[int], Field(description="Mindestens zwei Kontakte, die verschiedene Menschen sind")],
) -> dict:
    """Merken, dass diese Kontakte verschiedene Menschen sind, auch wenn Name, Nummer oder Adresse gleich sind:
    Die Dublettensuche schlägt sie nicht mehr miteinander vor. Ändert nichts an den Kontakten selbst."""
    ids = [require_contact(i)["id"] for i in dict.fromkeys(contact_ids)]
    if len(ids) < 2:
        raise ToolError("contact_ids braucht mindestens zwei verschiedene Kontakte")
    mark_distinct(ids)
    return {"apart": ids}

# --- Journal ---------------------------------------------------------------------------------

def journal_day_arg(day: str | None) -> str:
    day = check_date(day) if day else today().isoformat()
    if date.fromisoformat(day) > today() + timedelta(days=1):
        raise ToolError("Das Journal reicht nur bis heute")
    return day


def journal_for_claude(entry: dict, full: bool) -> dict:
    names = {c["id"]: c["name"] for c in store.plain_contacts(entry["people"])} if entry["people"] else {}
    out = {"day": entry["day"], "weekday": WEEKDAYS[date.fromisoformat(entry["day"]).weekday()]}
    out["text" if full else "excerpt"] = entry["text"] if full else journal.excerpt(entry["text"])
    if entry["people"]:
        out["people"] = [{"contact_id": i, "name": names.get(i, "")} for i in entry["people"]]
    if entry["photos"]:
        out["photos"] = len(entry["photos"])
    if full:
        out.update(chars=len(entry["text"]), updated_at=entry["updated_at"])
    return out


@mcp.tool(title="Journal durchsuchen", annotations=READ)
def list_journal(
    search: Annotated[str | None, Field(description="Wörter, die alle im Text vorkommen müssen")] = None,
    contact_id: Annotated[int | None, Field(description="Nur Tage, an denen dieser Kontakt verknüpft ist")] = None,
    since: Annotated[str | None, Field(description="Ab diesem Tag, YYYY-MM-DD")] = None,
    until: Annotated[str | None, Field(description="Bis zu diesem Tag, YYYY-MM-DD")] = None,
    limit: int = 30,
) -> dict:
    """Journaleinträge des Nutzers, jüngster Tag zuerst, je mit Textanfang und verknüpften Menschen. Den ganzen
    Text eines Tages liefert get_journal."""
    words = (search or "").casefold().split()[:8]
    match = (lambda text: all(w in text.casefold() for w in words)) if words else None
    found = store.journal_range(check_date(since) if since else None, check_date(until) if until else None,
                                max(1, min(limit, 200)), contact_id, match)
    return {"count": len(found), "entries": [journal_for_claude(e, False) for e in found]}


@mcp.tool(title="Journaleintrag lesen", annotations=READ)
def get_journal(day: Annotated[str | None, Field(description="YYYY-MM-DD; ohne Angabe heute")] = None) -> dict:
    """Der ganze Eintrag eines Tages: Text (Markdown), verknüpfte Menschen, Zahl der Fotos."""
    day = journal_day_arg(day)
    entry = store.journal_day(day)
    if not entry:
        return {"day": day, "exists": False}
    return journal_for_claude(entry, True)


@mcp.tool(title="Ins Journal schreiben", annotations=WRITE)
def write_journal(
    text: Annotated[str, Field(description="In den Worten des Nutzers. Markdown in kleinem Umfang: ## Überschrift, **fett**, *kursiv*, Listen mit - oder 1., Zitat mit >")],
    day: Annotated[str | None, Field(description="YYYY-MM-DD; ohne Angabe heute")] = None,
    mode: Annotated[Literal["append", "replace"], Field(description="append hängt an den Eintrag des Tages an (Normalfall); replace ersetzt ihn ganz")] = "append",
    contact_ids: Annotated[list[int] | None, Field(description="Kontakte, die mit dem Tag verknüpft werden sollen")] = None,
) -> dict:
    """Schreibt in den Journaleintrag eines Tages – es gibt je Tag genau einen. Normalerweise anhängen; replace
    nur, wenn der Nutzer den Eintrag ausdrücklich neu fassen will und der bisherige Text vorher gelesen wurde."""
    day = journal_day_arg(day)
    text = text.strip()
    if not text:
        raise ToolError("Kein Text")
    old = store.journal_day(day)
    if mode == "append" and old and old["text"].strip():
        text = old["text"].rstrip() + "\n\n" + text
    if len(text) > journal.MAX_TEXT:
        raise ToolError("Der Eintrag dieses Tages wird damit zu lang")
    for cid in contact_ids or []:
        require_contact(cid)
    store.save_journal(day, text, now_iso())
    for cid in contact_ids or []:
        store.set_journal_person(day, cid, True, now_iso())
    return journal_for_claude(store.journal_day(day), True)


@mcp.tool(title="Menschen im Journal verknüpfen", annotations=WRITE)
def link_journal_people(
    day: Annotated[str, Field(description="YYYY-MM-DD")],
    add_ids: Annotated[list[int] | None, Field(description="Kontakte verknüpfen")] = None,
    remove_ids: Annotated[list[int] | None, Field(description="Verknüpfung lösen")] = None,
) -> dict:
    """Verknüpft Kontakte mit einem Journaltag oder löst die Verknüpfung. Der Text bleibt, wie er ist."""
    day = journal_day_arg(day)
    if not store.journal_day(day):
        raise ToolError(f"Am {day} gibt es keinen Journaleintrag")
    for cid in add_ids or []:
        require_contact(cid)
    for cid in add_ids or []:
        store.set_journal_person(day, cid, True, now_iso())
    for cid in remove_ids or []:
        store.set_journal_person(day, cid, None, now_iso())
    entry = store.journal_day(day)
    return journal_for_claude(entry, False) if entry else {"day": day, "exists": False}

# --- Gewohnheiten ----------------------------------------------------------------------------

def require_habit(habit_id: int) -> dict:
    habit = store.get_habit(habit_id)
    if habit is None:
        raise ToolError(f"Gewohnheit {habit_id} existiert nicht")
    return habit


def habit_fields(body: dict, old: dict | None = None) -> dict:
    """Prüft die Angaben zu einer Gewohnheit; fehlende Felder bleiben beim Ändern, wie sie sind."""
    allowed = {"name", "kind", "target", "unit", "group", "start_date", "end_date", "quest_id", "archived", "position"}
    if not isinstance(body, dict) or not set(body) <= allowed:
        raise ToolError(f"Erlaubte Felder: {', '.join(sorted(allowed))}")
    out = dict(body)
    for key in ("name", "unit", "group"):
        if key in out:
            if not isinstance(out[key], str) or len(out[key]) > 80:
                raise ToolError(f"{key} muss ein kurzer Text sein")
            out[key] = " ".join(out[key].split())
    if (old is None or "name" in out) and not out.get("name"):
        raise ToolError("Eine Gewohnheit braucht einen Namen")
    kind = out.get("kind", old["kind"] if old else "check")
    if kind not in habits.KINDS:
        raise ToolError("kind ist check oder amount")
    if old and kind != old["kind"]:
        raise ToolError("Die Art einer Gewohnheit lässt sich nachträglich nicht ändern")
    out["kind"] = kind
    target = out.get("target", old["target"] if old else None)
    if kind == "amount":
        if isinstance(target, bool) or not isinstance(target, (int, float)) or not 0 < target <= 100_000:
            raise ToolError("Eine Mengen-Gewohnheit braucht ein Tagesziel größer als 0")
        out["target"] = float(target)
    else:
        out["target"], out["unit"] = None, ""
    for key in ("start_date", "end_date"):
        if out.get(key):
            out[key] = check_date(out[key])
        elif key in out:
            out[key] = None
    start, end = out.get("start_date", old and old["start_date"]), out.get("end_date", old and old["end_date"])
    if start and end and end < start:
        raise ToolError("Das Ende liegt vor dem Beginn")
    if out.get("quest_id") is not None:
        if isinstance(out["quest_id"], bool) or not isinstance(out["quest_id"], int):
            raise ToolError("quest_id muss eine Zahl sein")
        require_quest(out["quest_id"])
    if "archived" in out and not isinstance(out["archived"], bool):
        raise ToolError("archived muss true oder false sein")
    if "position" in out and (isinstance(out["position"], bool) or not isinstance(out["position"], int)):
        raise ToolError("position muss eine Zahl sein")
    return out


def habit_day(day: str | None) -> str:
    day = check_date(day) if day else today().isoformat()
    if date.fromisoformat(day) > today():
        raise ToolError("Gewohnheiten lassen sich nur bis heute eintragen")
    return day


def log_habit_value(habit: dict, day: str, value, skipped: bool) -> None:
    if not habits.active({**habit, "archived": False}, day):
        raise ToolError(f"„{habit['name']}“ läuft am {day} nicht")
    if value is not None:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100_000:
            raise ToolError("Der Wert muss eine Zahl ab 0 sein")
        value = (1.0 if value >= 1 else 0.0) if habit["kind"] == "check" else float(value)
    store.set_habit_log(habit["id"], day, value, bool(skipped))


@mcp.tool(title="Gewohnheiten anzeigen", annotations=READ)
def list_habits(day: Annotated[str | None, Field(description="YYYY-MM-DD; ohne Angabe heute")] = None) -> dict:
    """Die Gewohnheiten des Nutzers mit dem Stand des Tages (state: open, done, partial, missed, skipped), Serie
    (streak), erfüllten Tagen und bei Mengen der Summe. active=false: läuft an dem Tag nicht."""
    day = habit_day(day)
    return {"day": day, "habits": habits.overview(store, today(), day)}


@mcp.tool(title="Gewohnheit eintragen", annotations=WRITE)
def log_habit(
    habit_id: int,
    done: Annotated[bool | None, Field(description="Bei Ja/Nein-Gewohnheiten: erfüllt oder nicht")] = None,
    amount: Annotated[float | None, Field(description="Bei Mengen-Gewohnheiten: die Menge in der Einheit der Gewohnheit, z. B. Minuten")] = None,
    add: Annotated[bool, Field(description="true (Normalfall) zählt amount zum bisher Eingetragenen des Tages dazu; false ersetzt es")] = True,
    skipped: Annotated[bool, Field(description="true = ausgesetzt (krank, auf Reisen); bricht die Serie nicht")] = False,
    clear: Annotated[bool, Field(description="true nimmt den Eintrag des Tages zurück")] = False,
    day: Annotated[str | None, Field(description="YYYY-MM-DD; ohne Angabe heute")] = None,
) -> dict:
    """Trägt für einen Tag ein, ob oder wie viel der Nutzer eine Gewohnheit erfüllt hat („heute 40 Minuten
    meditiert“, „gestern nicht vegan gegessen“). Die ID liefert list_habits. Fokuszeit einer verknüpften Quest
    zählt von selbst mit und wird hier nicht noch einmal eingetragen."""
    habit, day = require_habit(habit_id), habit_day(day)
    if clear or skipped:
        log_habit_value(habit, day, None, skipped and not clear)
    elif habit["kind"] == "check":
        if done is None:
            raise ToolError("Bei dieser Gewohnheit done angeben (true oder false)")
        log_habit_value(habit, day, 1 if done else 0, False)
    else:
        if amount is None:
            raise ToolError(f"Bei dieser Gewohnheit amount angeben (in {habit['unit'] or 'der Einheit der Gewohnheit'})")
        old = next((r for r in store.habit_log(habit_id) if r["day"] == day), None)
        log_habit_value(habit, day, amount + ((old["value"] or 0) if add and old and not old["skipped"] else 0), False)
    return next(h for h in habits.overview(store, today(), day) if h["id"] == habit_id)


@mcp.tool(title="Gewohnheit anlegen", annotations=WRITE)
def add_habit(
    name: Annotated[str, Field(description="Kurz, als das, was erfüllt sein soll: „Um 6 aufgestanden“, „Kein Alkohol“, „Meditieren“")],
    kind: Annotated[Literal["check", "amount"], Field(description="check = ja/nein, amount = Menge mit Tagesziel")] = "check",
    target: Annotated[float | None, Field(description="Tagesziel bei amount, z. B. 60")] = None,
    unit: Annotated[str, Field(description="Einheit bei amount, z. B. min, Seiten, km")] = "",
    group: Annotated[str, Field(description="Gruppe, unter der zusammengehörige Gewohnheiten stehen, z. B. „Januar-Challenge“")] = "",
    start_date: Annotated[str | None, Field(description="YYYY-MM-DD; ohne Angabe ab sofort")] = None,
    end_date: Annotated[str | None, Field(description="YYYY-MM-DD; ohne Angabe unbefristet")] = None,
    quest_id: Annotated[int | None, Field(description="Nur bei Minuten: Fokuszeit dieser Quest zählt von selbst mit")] = None,
) -> dict:
    """Legt eine Gewohnheit an. Für alles, was täglich gilt und keine feste Uhrzeit braucht – was einen Termin
    hat oder einmalig ist, bleibt eine Aufgabe."""
    if len(store.habits()) >= habits.MAX_HABITS:
        raise ToolError(f"Höchstens {habits.MAX_HABITS} Gewohnheiten")
    fields = habit_fields({"name": name, "kind": kind, "target": target, "unit": unit, "group": group,
                           "start_date": start_date, "end_date": end_date, "quest_id": quest_id})
    return store.save_habit(None, fields, now_iso())


async def contact_suggestions(contact_id: int) -> dict:
    """KI-Vorschläge für einen Kontakt, geprüft und auf das reduziert, was wirklich neu ist."""
    contact = require_contact(contact_id)
    if not contact["notes"]:
        raise ToolError("Zu diesem Kontakt ist noch nichts festgehalten, aus dem sich etwas ablesen ließe.")
    everyone = store.all_contacts()
    tags = [t for t, _ in collections.Counter(t for c in everyone for t in c["tags"]).most_common()]
    relations = [r for r, _ in collections.Counter(c["relation"] for c in everyone if c["relation"]).most_common()]
    raw = await agent.suggest_contact(contact, tags, relations)
    fields, seen = [], set()
    for item in raw.get("fields") or []:
        key = item.get("field") if isinstance(item, dict) else None
        if key not in CONTACT_FIELDS or key in seen or not isinstance(item.get("value"), str):
            continue
        try:
            value = contacts.check_birthday(item["value"]) if key == "birthday" else contacts.clean_text(key, item["value"])
        except contacts.ContactError:
            continue
        if value and value != contact[key]:
            seen.add(key)
            fields.append({"field": key, "value": value, "old": contact[key], "why": str(item.get("why") or "").strip()[:200]})
    have = {t.casefold() for t in contact["tags"]}
    known = {t.casefold(): t for t in tags}
    new_tags = []
    for t in clean_tags([t.lower() for t in raw.get("tags") or [] if isinstance(t, str)])[:4]:
        if t.casefold() not in have and len(t) <= 40:
            new_tags.append(known.get(t.casefold(), t))
    return {"fields": fields, "tags": new_tags}


async def ai_duplicates() -> list[dict]:
    """Was die Regeln nicht sehen: Kurzformen, Zusätze, Abkürzungen. Die KI bekommt nur Namen, Firma und Ort."""
    rows = store.all_contacts()
    if len(rows) > 1500:
        raise ToolError("Für die KI-Suche sind es zu viele Kontakte (höchstens 1500).")
    by_id = {c["id"]: c for c in rows}
    known = {frozenset(g["ids"]) for g in duplicate_contacts()}
    skip = distinct_pairs()
    out, used = [], set()
    for g in await agent.same_people(rows):
        if not isinstance(g, dict) or not isinstance(g.get("ids"), list):
            continue
        ids = sorted({i for i in g["ids"] if isinstance(i, int) and i in by_id and i not in used})
        if len(ids) < 2 or len(ids) > 6 or any(frozenset(ids) <= k for k in known):
            continue
        if any(frozenset((a, b)) in skip for i, a in enumerate(ids) for b in ids[i + 1:]):
            continue
        used.update(ids)
        members = [by_id[i] for i in ids]
        out.append({"ids": ids, "reasons": ["KI: " + (str(g.get("reason") or "").strip()[:160] or "vermutlich dieselbe Person")],
                    "sure": False, "keep": max(members, key=lambda c: (contacts.weight(c), -c["id"]))["id"]})
    return out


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


async def throttled(request: Request, check, message: str, scope: str = "") -> str | None:
    """Führt eine Prüfung mit Bremse gegen Durchprobieren aus (10 Fehlversuche je IP in 15 Minuten).
    Liefert eine Fehlermeldung oder None. scope trennt die Zählung: Ein Handy mit veraltetem Passwort, das im
    Hintergrund weiterfragt, sperrt so nicht die Anmeldung im Browser aus demselben WLAN."""
    ip, now = scope + client_ip(request), time.time()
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


def second_factor_ok(code: str) -> bool:
    """Prüft den Code mit einer Bremse über alle Adressen: Wer den Key (oder eine Sitzung) hat, könnte die sechs
    Ziffern sonst von vielen Adressen aus durchprobieren."""
    now = time.time()
    _code_failures[:] = [t for t in _code_failures if t > now - 900]
    if len(_code_failures) >= MAX_CODE_FAILURES:
        return False
    if auth.check_second_factor(code):
        return True
    _code_failures.append(now)
    return False


def device_name(user_agent: str) -> str:
    """Kurzer, lesbarer Name aus dem User-Agent – nur fürs Anmeldeprotokoll, nicht zur Prüfung."""
    ua = user_agent or ""
    system = next((name for mark, name in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Mac OS X", "Mac"),
                                           ("Windows", "Windows"), ("Linux", "Linux")) if mark in ua), "")
    browser = next((name for mark, name in (("Edg/", "Edge"), ("Firefox/", "Firefox"), ("Chrome/", "Chrome"), ("Safari/", "Safari"))
                    if mark in ua), "")
    return " · ".join(x for x in (browser, system) if x) or (ua[:60] or "Unbekanntes Gerät")


_notices: set[asyncio.Task] = set()


def notify(title: str, body: str, tag: str) -> None:
    """Push an alle Geräte, ohne die Antwort aufzuhalten."""
    task = asyncio.get_running_loop().create_task(push.send(title, body, url="/", tag=tag))
    _notices.add(task)
    task.add_done_callback(_notices.discard)


def record_login(request: Request, kind: str, client: str | None = None) -> None:
    """Jede Anmeldung kommt ins Protokoll; von neuer Adresse oder neuem Gerät gibt es eine Benachrichtigung."""
    ip = request.headers.get("fly-client-ip") or (request.client.host if request.client else "?")
    agent_name = (client or device_name(request.headers.get("user-agent", "")))[:80]
    if store.add_login(now_iso(), kind, ip[:45], agent_name):
        what = "Neue Anmeldung" if kind == "web" else "Neue Verbindung freigegeben"
        notify(what, f"{agent_name} · {ip}\nWarst du das nicht: Einstellungen → Sicherheit → Überall abmelden.", "login")


async def verify_login(request: Request, key: str | None, code: str) -> str | None:
    """Key (None = schon angemeldet) und – falls eingeschaltet – den zweiten Faktor prüfen.
    Der Code wird erst geprüft, wenn der Key stimmt, damit Fremde keine Wiederherstellungscodes verbrauchen."""
    two_factor = auth.two_factor_enabled()
    message = ("Der Code ist falsch." if key is None else "Key oder Code ist falsch.") if two_factor else "Der Key ist falsch."

    def check() -> bool:
        if key is not None and not auth.check_key(key):
            return False
        return not two_factor or second_factor_ok(code)
    error = await throttled(request, check, message)
    if error and error.startswith("Zu viele") and store.mark_sent(f"lockout:{today().isoformat()}"):
        notify("Anmeldung gesperrt", "Zu viele Fehlversuche von einer Adresse – sie ist für 15 Minuten gesperrt.", "lockout")
    return error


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
CARD_CSP = (f"default-src 'none'; script-src '{proof.SCRIPT_HASH}'; style-src 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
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
    task = "".join(f'<input type="hidden" name="{name}" value="{value}">' for name, value in {**pow.challenge(), "pow_nonce": ""}.items())
    return f"""<form method="post" action="{action}" data-pow="{pow.bits}">
      {hidden}{task}
      {key}{code}
      {err}
      <noscript><p class="error">Für die Anmeldung muss JavaScript eingeschaltet sein.</p></noscript>
      <div class="actions"><button class="filled" type="submit">{button}</button></div>
    </form><script>{proof.SCRIPT}</script>"""


POW_FAILED = "Die Sicherheitsprüfung ist abgelaufen. Bitte noch einmal versuchen."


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
        # Erst die Rechenaufgabe: Ohne sie wird der Key gar nicht geprüft (und zählt nicht als Fehlversuch)
        error = await verify_login(request, str(form.get("key", "")), str(form.get("code", ""))) if pow.verify(form) else POW_FAILED
        if error is None:
            record_login(request, "web")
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
    # Der Browser soll auch vergessen, was er zwischengespeichert hat: Anhänge und Fotos (ein Jahr haltbar),
    # Entwürfe aus dem Journal, zwischengelagerte geteilte Inhalte
    response = RedirectResponse("/login", status_code=303, headers={"Clear-Site-Data": '"cache", "storage"'})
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
        "quests": store.quests(), "sessions": store.sessions(), "drops": store.all_drops(), "contacts": store.all_contacts(),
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
    """{"weekly_target_hours": Zahl} und/oder {"habit_reminder": "HH:MM" oder "" für aus}."""
    body = await json_object(request)
    if not body or not set(body) <= {"weekly_target_hours", "habit_reminder"}:
        return JSONResponse({"error": "Ungültige Anfrage"}, status_code=400)
    if "weekly_target_hours" in body:
        target = body["weekly_target_hours"]
        if isinstance(target, bool) or not isinstance(target, (int, float)) or not 0 < target <= 168:
            return JSONResponse({"error": "Wochenziel muss zwischen 0 und 168 Stunden liegen"}, status_code=400)
        store.set_setting("weekly_target_hours", str(target))
    if "habit_reminder" in body:
        when = body["habit_reminder"]
        if not isinstance(when, str):
            return JSONResponse({"error": "Ungültige Anfrage"}, status_code=400)
        store.set_setting("habit_reminder", check_time(when) if when else "")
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
    if error := await throttled(request, lambda: bool(stored) and hmac.compare_digest(candidate, stored), "Ungültiger Ablage-Token", scope="drop:"):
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
    except BaseException:  # abgebrochene Anfrage o. Ä.: schon Gespeichertes nicht verwaist liegen lassen
        discard(saved)
        raise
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


# --- Kontakte: Weboberfläche -------------------------------------------------

CONTACT_EDITABLE = {*contacts.TEXT_FIELDS, *contacts.ENTRY_FIELDS, "birthday", "tags", "favorite"}


def contact_body(body, allowed: set[str]) -> dict:
    """Typprüfung, die bei MCP-Aufrufen das SDK übernimmt."""
    if not isinstance(body, dict) or not set(body) <= allowed:
        raise ToolError(f"Erlaubte Felder: {', '.join(sorted(allowed))}")
    for key in (*contacts.TEXT_FIELDS, "birthday", "text", "noted_at", "note"):
        if key in body and not isinstance(body[key], str):
            raise ToolError(f"{key} muss ein Text sein")
    if "favorite" in body and not isinstance(body["favorite"], bool):
        raise ToolError("favorite muss true oder false sein")
    if "tags" in body and not is_str_list(body["tags"]):
        raise ToolError("tags muss eine Liste von Texten sein")
    return body


@mcp.custom_route("/api/contacts", methods=["POST"])
@mcp.custom_route("/api/contacts/{contact_id:int}", methods=["PATCH", "DELETE"])
@writes
async def api_contact(request: Request) -> Response:
    if request.method == "POST":
        body = contact_body(await request.json(), CONTACT_EDITABLE | {"note"})
        return JSONResponse(create_contact({k: v for k, v in body.items() if k != "note"}, "app", body.get("note")))
    contact_id = request.path_params["contact_id"]
    if request.method == "DELETE":
        delete_contacts([contact_id])
        return Response(status_code=204)
    return JSONResponse(update_contact(contact_id, **contact_body(await request.json(), CONTACT_EDITABLE)))  # Regeln wie das MCP-Tool


@mcp.custom_route("/api/contacts/delete", methods=["POST"])
@writes
async def api_contacts_delete(request: Request) -> Response:
    """{"ids": [...]}: mehrere auf einmal, z. B. um einen Import zurückzunehmen."""
    ids = id_list(await json_object(request), "ids", most=contacts.MAX_IMPORT)
    for contact_id in ids:
        store.delete_contact(contact_id)
    return Response(status_code=204)


@mcp.custom_route("/api/contacts/{contact_id:int}/notes", methods=["POST"])
@writes
async def api_contact_notes(request: Request) -> Response:
    """{"text": …, "noted_at": optional}: neuer Eintrag im Wissen über die Person."""
    body = contact_body(await request.json(), {"text", "noted_at"})
    create_contact_note(request.path_params["contact_id"], body.get("text", ""), body.get("noted_at") or None, "app")
    return JSONResponse(store.get_contact(request.path_params["contact_id"]))


@mcp.custom_route("/api/contact-notes/{note_id:int}", methods=["PATCH", "DELETE"])
@writes
async def api_contact_note(request: Request) -> Response:
    note_id = request.path_params["note_id"]
    contact_id = require_contact_note(note_id)["contact_id"]
    if request.method == "DELETE":
        delete_contact_notes([note_id])
    else:
        update_contact_note(note_id, **contact_body(await request.json(), {"text", "noted_at"}))
    return JSONResponse(store.get_contact(contact_id))


@mcp.custom_route("/api/contacts/duplicates", methods=["GET"])
@signed_in
async def api_contact_duplicates(request: Request) -> Response:
    return JSONResponse({"groups": await asyncio.to_thread(duplicate_contacts), "ai": agent.ready()})


@mcp.custom_route("/api/contacts/duplicates/ai", methods=["POST"])
@writes
async def api_contact_duplicates_ai(request: Request) -> Response:
    """Mit dem Sprachmodell weitersuchen: gleiche Person trotz anderer Schreibweise."""
    if not agent.ready():
        raise ToolError("Der KI-Assistent ist nicht eingerichtet.")
    try:
        return JSONResponse({"groups": await ai_duplicates()})
    except AgentError as e:
        raise ToolError(str(e)) from None


@mcp.custom_route("/api/contacts/merge", methods=["POST"])
@writes
async def api_contacts_merge(request: Request) -> Response:
    """{"keep": id, "ids": [...], "apart": [...]}: die anderen gehen im ersten auf; apart sind Kontakte derselben
    Gruppe, die andere Menschen sind und eigene Kontakte bleiben."""
    body = await json_object(request)
    if not isinstance(body.get("keep"), int) or isinstance(body.get("keep"), bool):
        raise ToolError("keep muss eine ID sein")
    apart = id_list(body, "apart", most=50) if body.get("apart") else []
    return JSONResponse(merge_contacts(body["keep"], id_list(body, "ids", most=50), apart))


@mcp.custom_route("/api/contacts/distinct", methods=["POST"])
@writes
async def api_contacts_distinct(request: Request) -> Response:
    """{"ids": [...]}: das sind verschiedene Menschen – nicht wieder als Dublette vorschlagen. Mit "from": [...]
    gilt das nur zwischen den beiden Seiten (jeder aus ids gegen jeden aus from)."""
    body = await json_object(request)
    mark_distinct(id_list(body, "ids", most=50), id_list(body, "from", most=50) if body.get("from") else None)
    return Response(status_code=204)


# --- Kalender-Abo -----------------------------------------------------------------------------

class HideFeedAddress(logging.Filter):
    """Die Adresse eines Abos ist sein Geheimnis und gehört nicht ins Zugriffsprotokoll."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and args[2].startswith("/cal/"):
            record.args = (*args[:2], "/cal/…", *args[3:])
        return True


logging.getLogger("uvicorn.access").addFilter(HideFeedAddress())

def feed_urls(token: str) -> dict:
    url = f"{PUBLIC_URL}/cal/{token}.ics"
    return {"url": url, "webcal": "webcal://" + url.split("://", 1)[1]}


@mcp.custom_route("/api/feeds", methods=["POST"])
@writes
async def api_feed_create(request: Request) -> Response:
    """Neues Abo: Die Adresse wird nur jetzt gezeigt, gespeichert ist ihr Hash."""
    body = await json_object(request)
    name, projects = body.get("name", ""), body.get("projects", [])
    if not isinstance(name, str) or not name.strip() or len(name) > 60:
        raise ToolError("Das Abo braucht einen kurzen Namen")
    if not is_str_list(projects) or len(projects) > 50 or any(not p.strip() or len(p) > 200 for p in projects):
        raise ToolError("projects muss eine Liste von Projektpfaden sein")
    if len(store.feeds()) >= cal.MAX_FEEDS:
        raise ToolError(f"Höchstens {cal.MAX_FEEDS} Abos")
    token = secrets.token_urlsafe(32)
    store.add_feed(" ".join(name.split()), token_hash(token), [p.strip().strip("/") for p in projects], now_iso())
    store.touch_settings()
    return JSONResponse({**feed_urls(token), "settings": settings_payload()})


@mcp.custom_route("/api/feeds/{feed_id:int}", methods=["DELETE"])
@writes
async def api_feed_delete(request: Request) -> Response:
    if not store.delete_feeds(request.path_params["feed_id"]):
        raise ToolError("Dieses Abo existiert nicht")
    store.touch_settings()
    return JSONResponse(settings_payload())


@mcp.custom_route("/cal/{name:str}", methods=["GET"])
async def calendar_feed(request: Request) -> Response:
    """Die Aufgaben als Kalenderdatei. Die Adresse ist das Geheimnis; Fehlversuche werden gebremst."""
    token = request.path_params["name"].removesuffix(".ics")
    found: list[dict] = []

    def check() -> bool:
        feed = store.feed_by_hash(token_hash(token)) if 30 <= len(token) <= 80 else None
        found.extend([feed] if feed else [])
        return bool(feed)

    if await throttled(request, check, "nein", scope="cal:"):
        return Response(status_code=404)
    feed = found[0]
    etag = f'"{store.version()}-{today().isoformat()}-{feed["id"]}"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache", "X-Robots-Tag": "noindex"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    tasks = [t for t in store.query_tasks(["status IN ('todo', 'doing')", "(plan_date IS NOT NULL OR due_date IS NOT NULL)"], [], 5000)
             if cal.in_projects(t["project"], feed["projects"])]
    body = cal.ics(feed["name"], tasks, today(), TZ, urlparse(PUBLIC_URL).netloc, PUBLIC_URL)
    return compressed(request, body.encode(), "text/calendar; charset=utf-8", headers)


# --- Gewohnheiten -----------------------------------------------------------------------------

def habits_payload() -> dict:
    """Alle Gewohnheiten, alle Einträge und die mitzählende Fokuszeit – klein genug für ein Paket."""
    all_habits = store.habits()
    timer = {h["id"]: m for h in all_habits if (m := habits.timer_minutes(store, h, "0000-00-00", "9999-99-99"))}
    return {"habits": all_habits, "log": [[r["habit_id"], r["day"], r["value"], r["skipped"]] for r in store.habit_log()], "timer": timer}


@mcp.custom_route("/api/habits", methods=["GET"])
@signed_in
async def api_habits(request: Request) -> Response:
    return compressed(request, JSONResponse(habits_payload()).body, "application/json", {"Cache-Control": "no-store"})


@mcp.custom_route("/api/habits", methods=["POST"])
@writes
async def api_habit_create(request: Request) -> Response:
    if len(store.habits()) >= habits.MAX_HABITS:
        raise ToolError(f"Höchstens {habits.MAX_HABITS} Gewohnheiten")
    store.save_habit(None, habit_fields(await json_object(request)), now_iso())
    return JSONResponse(habits_payload())


@mcp.custom_route("/api/habits/{habit_id:int}", methods=["PATCH", "DELETE"])
@writes
async def api_habit(request: Request) -> Response:
    habit = require_habit(request.path_params["habit_id"])
    if request.method == "DELETE":
        store.delete_habit(habit["id"])
    else:
        store.save_habit(habit["id"], habit_fields(await json_object(request), habit), now_iso())
    return JSONResponse(habits_payload())


@mcp.custom_route("/api/habits/{habit_id:int}/log/{day:str}", methods=["PUT"])
@writes
async def api_habit_log(request: Request) -> Response:
    """{"value": Zahl oder null, "skipped": bool} – ohne beides ist der Tag wieder offen."""
    habit, body = require_habit(request.path_params["habit_id"]), await json_object(request)
    if not set(body) <= {"value", "skipped"} or not isinstance(body.get("skipped", False), bool):
        raise ToolError("Erlaubte Felder: value, skipped")
    log_habit_value(habit, habit_day(request.path_params["day"]), body.get("value"), body.get("skipped", False))
    return JSONResponse(habits_payload())


# --- Journal --------------------------------------------------------------------------------

def journal_payload(day: str) -> dict:
    """Ein Tag, wie ihn die Oberfläche zeigt – auch wenn es noch keinen Eintrag gibt."""
    entry = store.journal_day(day) or {"day": day, "text": "", "created_at": None, "updated_at": None,
                                       "photos": [], "people": [], "dismissed": []}
    return {**entry, "echo": [journal.summary(e) for e in store.journal_echo(day)]}


def journal_date(request: Request) -> str:
    day = check_date(request.path_params["day"])
    if date.fromisoformat(day) > today() + timedelta(days=1):
        raise ToolError("Das Journal reicht nur bis heute")
    return day


@mcp.custom_route("/api/journal", methods=["GET"])
@signed_in
async def api_journal(request: Request) -> Response:
    """Liste, jüngster Tag zuerst: ?before=YYYY-MM-DD blättert, ?q= sucht im Text, ?contact= zeigt die Tage eines
    Menschen. Dazu alle Tage mit Eintrag (für den Kalender) und wie oft jeder Kontakt vorkommt."""
    params = request.query_params
    try:
        before = check_date(params["before"]) if params.get("before") else None
        contact_id = int(params["contact"]) if params.get("contact") else None
    except (ToolError, ValueError):
        return JSONResponse({"error": "Ungültige Anfrage"}, status_code=400)
    words = params.get("q", "").casefold().split()[:8]
    match = (lambda text: all(w in text.casefold() for w in words)) if words else None
    rows = await asyncio.to_thread(store.journal_page, before, journal.PAGE + 1, contact_id, match)
    body = {"entries": [journal.summary(e) for e in rows[:journal.PAGE]], "more": len(rows) > journal.PAGE}
    if not before:
        body.update(days=store.journal_days(), counts=store.journal_people_counts())
    return compressed(request, JSONResponse(body).body, "application/json", {"Cache-Control": "no-store"})


@mcp.custom_route("/api/journal/{day:str}", methods=["GET"])
@signed_in
async def api_journal_day(request: Request) -> Response:
    try:
        return JSONResponse(journal_payload(journal_date(request)), headers={"Cache-Control": "no-store"})
    except ToolError as e:
        return tool_error(e)


@mcp.custom_route("/api/journal/{day:str}", methods=["PUT", "DELETE"])
@writes
async def api_journal_save(request: Request) -> Response:
    """PUT {"text": …, "base": updated_at beim Laden}: Hat sich der Tag seither woanders geändert, kommt 409 mit
    dem aktuellen Stand statt einer überschriebenen Fassung; ohne base wird immer gespeichert."""
    day = journal_date(request)
    if request.method == "DELETE":
        for photo in store.delete_journal(day):
            files.remove(photo["stored"])
        return JSONResponse(journal_payload(day))
    body = await json_object(request)
    text = body["text"]
    if not isinstance(text, str) or (body.get("base") is not None and not isinstance(body["base"], str)):
        raise TypeError("text")
    text = text.replace("\r\n", "\n").replace("\x00", "").strip()
    if len(text) > journal.MAX_TEXT:
        raise ToolError(f"Der Eintrag ist zu lang (höchstens {journal.MAX_TEXT:,} Zeichen)".replace(",", "."))
    current = store.journal_day(day)
    if "base" in body and current and current["updated_at"] != body["base"] and current["text"] != text:
        return JSONResponse({"error": "Der Tag wurde inzwischen woanders geändert", "current": journal_payload(day)}, status_code=409)
    if not current or current["text"] != text:
        store.save_journal(day, text, now_iso())
    return JSONResponse(journal_payload(day))


@mcp.custom_route("/api/journal/{day:str}/photos", methods=["POST"])
@writes
async def api_journal_photos(request: Request) -> Response:
    day = journal_date(request)
    uploaded = await save_uploads(await request.form())
    try:
        if not uploaded:
            raise ToolError("Kein Foto dabei")
        if any(f["kind"] != "image" for f in uploaded):
            raise ToolError("Ins Journal kommen nur Bilder")
        if store.journal_photo_count(day) + len(uploaded) > journal.MAX_PHOTOS:
            raise ToolError(f"Höchstens {journal.MAX_PHOTOS} Fotos je Tag")
    except ToolError:
        discard(uploaded)
        raise
    store.add_journal_photos(day, uploaded, now_iso())
    return JSONResponse(journal_payload(day))


@mcp.custom_route("/journal/photos/{photo_id:int}", methods=["GET"])
@mcp.custom_route("/journal/photos/{photo_id:int}/thumb", methods=["GET"])
@signed_in
async def journal_photo(request: Request) -> Response:
    photo = store.journal_photo(request.path_params["photo_id"])
    thumb = request.url.path.endswith("/thumb")
    if photo is None or not (path := files.path(photo["stored"], thumb)).is_file():
        return Response(status_code=404)
    return FileResponse(path, media_type="image/jpeg" if thumb else photo["mime"], headers={
        "Cache-Control": PRIVATE_FOREVER, "Content-Security-Policy": "default-src 'none'; sandbox"})


@mcp.custom_route("/api/journal/photos/{photo_id:int}", methods=["DELETE"])
@writes
async def api_journal_photo(request: Request) -> Response:
    photo = store.delete_journal_photo(request.path_params["photo_id"])
    if photo is None:
        return JSONResponse({"error": "Foto existiert nicht"}, status_code=404)
    files.remove(photo["stored"])
    return JSONResponse(journal_payload(photo["day"]))


@mcp.custom_route("/api/journal/{day:str}/people", methods=["POST"])
@writes
async def api_journal_people(request: Request) -> Response:
    """{"contact_id": …, "state": "linked" | "dismissed" | "none"}"""
    day = journal_date(request)
    body = await json_object(request)
    contact_id, state = body["contact_id"], {"linked": True, "dismissed": False, "none": None}[body["state"]]
    if not isinstance(contact_id, int) or isinstance(contact_id, bool):
        raise TypeError("contact_id")
    if state is not None:
        require_contact(contact_id)
    store.set_journal_person(day, contact_id, state, now_iso())
    return JSONResponse(journal_payload(day))


# --- Kontakte auf dem Handy (CardDAV, nur lesend) -------------------------------------------
# Das Handy meldet sich mit einem eigenen Passwort an, das nur die Kontakte lesen kann – ohne Einträge. Der
# Zugangs-Key und die Zwei-Faktor-Anmeldung bleiben davon unberührt; Cookies gelten hier nicht.

DAV_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # ohne l, i, o, 0, 1: lässt sich am Handy abtippen


@mcp.custom_route("/api/contacts/dav", methods=["POST", "DELETE"])
@writes
async def api_dav_token(request: Request) -> Response:
    """Passwort fürs Handy: wird nur einmal angezeigt, gespeichert ist nur sein Hash. Ein neues ersetzt das alte."""
    token = None
    if request.method == "POST":  # 20 Zeichen aus 31: knapp 100 Bit
        token = "-".join("".join(secrets.choice(DAV_ALPHABET) for _ in range(5)) for _ in range(4))
    store.set_setting("dav_token_hash", token_hash(token) if token else "")
    store.touch_settings()
    return JSONResponse({"token": token, "server": urlparse(PUBLIC_URL).netloc, "url": PUBLIC_URL + dav.HOME, "user": "kontakte"})


async def dav_denied(request: Request) -> Response | None:
    """Anmeldung per Benutzername und Passwort (Basic); der Benutzername ist gleichgültig. Eine Anfrage ohne
    Anmeldung ist kein Fehlversuch: So tasten sich die Handys beim Einrichten vor."""
    challenge = Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="Kontakte", charset="UTF-8"', **dav.HEADERS})
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("basic "):
        return challenge
    try:
        password = base64.b64decode(header[6:].strip(), validate=True).decode().partition(":")[2]
    except ValueError:
        password = ""
    stored = store.get_setting("dav_token_hash") or ""
    candidate = token_hash(password.strip().lower())
    refused = await throttled(request, lambda: bool(stored) and hmac.compare_digest(candidate, stored), "abgelehnt", scope="dav:")
    return challenge if refused else None


def multistatus(pieces) -> Response:
    if pieces is None:
        return Response(status_code=404, headers=dav.HEADERS)
    return StreamingResponse((p.encode() for p in pieces), status_code=207, media_type="application/xml; charset=utf-8", headers=dav.HEADERS)


@mcp.custom_route("/.well-known/carddav", methods=["GET", "PROPFIND", "OPTIONS"])
async def dav_well_known(request: Request) -> Response:
    return RedirectResponse(dav.HOME, status_code=301)


@mcp.custom_route("/", methods=["PROPFIND", "OPTIONS"])
@mcp.custom_route("/dav/", methods=["OPTIONS", "GET", "HEAD", "PROPFIND", "REPORT", "PROPPATCH", "MKCOL", "PUT", "DELETE", "POST"])
@mcp.custom_route("/dav/contacts/", methods=["OPTIONS", "GET", "HEAD", "PROPFIND", "REPORT", "PROPPATCH", "MKCOL", "PUT", "DELETE", "POST"])
@mcp.custom_route("/dav/contacts/{name:str}", methods=["OPTIONS", "GET", "HEAD", "PROPFIND", "REPORT", "PROPPATCH", "PUT", "DELETE", "MOVE", "COPY"])
async def dav_route(request: Request) -> Response:
    """Das Adressbuch fürs Handy. Lesen mit Passwort; alles Schreibende wird abgelehnt."""
    if request.method == "OPTIONS":
        return Response(status_code=200, headers=dav.HEADERS)
    if denied := await dav_denied(request):
        return denied
    path, host = request.url.path, urlparse(PUBLIC_URL).hostname or "localhost"
    if request.method == "PROPFIND":
        return multistatus(dav.propfind(store, path, request.headers.get("depth", "1")))
    if request.method == "REPORT" and path == dav.BOOK:
        body = await request.body()
        if len(body) > 256 * 1024:  # eine Abfrage nennt höchstens ein paar hundert Karten
            return Response(status_code=413, headers=dav.HEADERS)
        pieces = dav.report(store, body.decode(errors="replace"), host)
        return multistatus(pieces) if pieces else Response(status_code=403, headers=dav.HEADERS)
    if request.method in ("GET", "HEAD"):
        card = dav.vcard(store, contact_id, host) if (contact_id := dav.card_id(path)) is not None else None
        if card is None:
            return Response(status_code=404, headers=dav.HEADERS)
        headers = {"ETag": card[1], "Cache-Control": "private, no-cache"}
        if request.headers.get("if-none-match") == card[1]:
            return Response(status_code=304, headers=headers)
        return Response(card[0], media_type="text/vcard; charset=utf-8", headers=headers)
    return Response("Dieses Adressbuch ist nur lesbar.", status_code=403, headers=dav.HEADERS)


@mcp.custom_route("/api/contacts/{contact_id:int}/suggest", methods=["POST"])
@writes
async def api_contact_suggest(request: Request) -> Response:
    """Die KI liest die Einträge zu einer Person und schlägt feste Angaben und Tags vor. Übernommen wird nichts."""
    if not agent.ready():
        raise ToolError("Der KI-Assistent ist nicht eingerichtet.")
    try:
        return JSONResponse(await contact_suggestions(request.path_params["contact_id"]))
    except AgentError as e:
        raise ToolError(str(e)) from None


@mcp.custom_route(contacts.IMPORT_PATH, methods=["POST"])
@writes
async def api_contacts_import(request: Request) -> Response:
    """Eine vCard-Datei (.vcf) als Body. Wer schon da ist, wird ergänzt statt doppelt angelegt.
    Mit ?exact=1 wird jede Karte ein eigener Kontakt – so nimmt die Oberfläche ein Löschen zurück."""
    text = contacts.decode_bytes(await request.body())
    merge = request.query_params.get("exact") != "1"
    try:
        result = await asyncio.to_thread(contacts.import_vcards, store, text, now_iso(), merge)
    except contacts.ContactError as e:
        raise ToolError(str(e)) from None
    if not result["found"]:
        raise ToolError("In der Datei steht kein Kontakt. Erwartet wird eine vCard-Datei (.vcf).")
    return JSONResponse(result)


def vcard_file(rows: list[dict]) -> Response:
    rows.sort(key=lambda c: (contacts.name_key(c), c["id"]))
    return Response(contacts.export_vcards(rows, TZ), media_type="text/vcard; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="kontakte-{today().isoformat()}.vcf"', "Cache-Control": "no-store"})


@mcp.custom_route("/api/contacts/export", methods=["GET"])
@signed_in
async def api_contacts_export(request: Request) -> Response:
    """Alle Kontakte als vCard-Datei. Sie geht in jedem Adressbuch auf; hier wieder eingelesen,
    kommt alles samt Einträgen zurück."""
    return vcard_file(store.all_contacts())


@mcp.custom_route("/api/contacts/export", methods=["POST"])
@writes
async def api_contacts_export_some(request: Request) -> Response:
    """{"ids": [...]}: nur eine Auswahl – das, was in der Übersicht gerade gefiltert ist."""
    wanted = set(id_list(await json_object(request), "ids", most=contacts.MAX_IMPORT))
    return vcard_file([c for c in store.all_contacts() if c["id"] in wanted])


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
        error = await verify_login(request, str(form.get("key", "")), str(form.get("code", ""))) if pow.verify(form) else POW_FAILED
        if error is None:
            record_login(request, "oauth", f"{client.client_name or 'MCP-Client'} → {urlparse(str(params.redirect_uri)).hostname or '?'}")
            return with_session(RedirectResponse(auth.approve(request_id), status_code=303))

    hidden = f'<input type="hidden" name="req" value="{html.escape(request_id)}">'
    intro = (f'<h1>Zugriff erlauben?</h1><p class="sub"><b>{client_name}</b> möchte deine Aufgaben lesen, '
             f'anlegen und bearbeiten. Danach geht es weiter zu <b>{target}</b>.</p>')
    return page("Zugriff erlauben", intro + key_form("/oauth/login", error, hidden, "Erlauben"), 401 if error else 200)


# --- Sicherheit: Zwei-Faktor-Anmeldung & Abmelden überall --------------------


@mcp.custom_route("/api/security", methods=["GET"])
@signed_in
async def api_security(request: Request) -> Response:
    return JSONResponse({"two_factor": auth.two_factor_enabled(), "recovery_left": auth.recovery_left(), "logins": store.logins()},
                        headers={"Cache-Control": "no-store"})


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
        if error := await throttled(request, lambda: second_factor_ok(code), "Der Code ist falsch."):
            return JSONResponse({"error": error}, status_code=400)
        auth.disable_two_factor()
        return JSONResponse({"ok": True})
    if action == "recovery-codes":
        if error := await throttled(request, lambda: second_factor_ok(code), "Der Code ist falsch."):
            return JSONResponse({"error": error}, status_code=400)
        return JSONResponse({"recovery_codes": auth.new_recovery_codes()})
    if action == "logout-all":
        auth.revoke_all()
        store.set_setting("drop_token_hash", "")  # auch Kurzbefehle verlieren den Zugang
        store.set_setting("dav_token_hash", "")  # und das Adressbuch auf dem Handy
        store.delete_feeds()  # und die Kalender-Abos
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


PUSH_HOSTS = ("googleapis.com", "push.apple.com", "mozilla.com", "mozaws.net", "windows.com", "microsoft.com")


@mcp.custom_route("/api/push", methods=["POST", "DELETE"])
@writes
async def api_push(request: Request) -> Response:
    """POST: Abo speichern, DELETE: Abo entfernen."""
    body = await json_object(request)
    endpoint = body["endpoint"]
    if request.method == "DELETE":
        store.delete_subscription(endpoint)
        return Response(status_code=204)
    keys = body["keys"]
    host = urlparse(endpoint).hostname or "" if isinstance(endpoint, str) else ""
    # Der Server schickt später Anfragen an diese Adresse – also nur an die Push-Dienste der Browser
    if (not endpoint.startswith("https://") or len(endpoint) > 1000 or not any(host == h or host.endswith("." + h) for h in PUSH_HOSTS)
            or not all(isinstance(keys[k], str) and len(keys[k]) <= 200 for k in ("p256dh", "auth"))):
        raise ToolError("Ungültiges Abo")
    store.add_subscription(endpoint, keys["p256dh"], keys["auth"], (request.headers.get("user-agent") or "")[:300])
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
UPLOAD_PATH = re.compile(r"/api/drops(/\d+/files)?|/api/journal/[\d-]{10}/photos")
MAX_IMPORT = 8_000_000  # ein Adressbuch als vCard; Fotos nimmt die Oberfläche vor dem Hochladen heraus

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
        path = scope["path"]
        limit = MAX_UPLOAD if UPLOAD_PATH.fullmatch(path) else MAX_IMPORT if path == contacts.IMPORT_PATH else MAX_BODY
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
