"""Kalender-Abo: die offenen Aufgaben als iCalendar-Datei, nur lesend.

Outlook, Google Kalender und das iPhone abonnieren eine Adresse und holen sie von Zeit zu Zeit neu. Die Adresse
selbst ist das Geheimnis (Kalender können sich nicht anmelden); gespeichert ist nur ihr Hash, jedes Abo lässt sich
einzeln widerrufen und auf Projekte beschränken. Übertragen werden Titel, Projekt und Frist – keine Notizen.

Welcher Tag: der eingeplante (plan_date); liegt er zurück, steht die Aufgabe wie in der App auf heute. Die Frist
(due_date) erscheint zusätzlich als eigener Eintrag „Fällig: …“, außer sie fällt auf denselben Tag. Eine Uhrzeit
gibt es nur an der Frist; dann wird aus dem ganztägigen Eintrag ein Termin. Erledigtes und Zurückgestelltes fehlt.
"""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

MAX_FEEDS = 12
SLOT = timedelta(minutes=30)  # Länge eines Termins mit Uhrzeit


def in_projects(project: str | None, wanted: list[str]) -> bool:
    """Leere Auswahl = alles; sonst das Projekt selbst oder eines seiner Unterprojekte."""
    if not wanted:
        return True
    p = (project or "").casefold()
    return any(p == w.casefold() or p.startswith(w.casefold() + "/") for w in wanted)


def entries(tasks: list[dict], today: date) -> list[dict]:
    """Je Aufgabe ein oder zwei Einträge: {uid, day, time, title, task}."""
    out, now = [], today.isoformat()
    for t in tasks:
        if t["status"] not in ("todo", "doing"):
            continue
        plan = max(t["plan_date"], now) if t.get("plan_date") else None
        due, late = t["due_date"], bool(t["due_date"]) and t["due_date"] < now
        if plan:
            same = due == plan
            out.append({"uid": f"task-{t['id']}-plan", "day": plan, "time": t["due_time"] if same else None,
                        "title": t["title"] + (" (überfällig)" if late else ""), "task": t})
            if same or late or not due:
                continue
        elif not due:
            continue
        out.append({"uid": f"task-{t['id']}-due", "day": now if late else due, "time": None if late else t["due_time"],
                    "title": ("Überfällig: " if late else "Fällig: ") + t["title"], "task": t})
    return out


def _text(value: str) -> str:
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def _fold(line: str) -> str:
    """Zeilen über 75 Bytes werden umbrochen, ohne ein Zeichen zu zerteilen."""
    parts, chunk, size = [], "", 0
    for ch in line:
        n = len(ch.encode())
        if size + n > (75 if not parts else 74):
            parts.append(chunk)
            chunk, size = "", 0
        chunk += ch
        size += n
    return "\r\n ".join([*parts, chunk])


def _stamp(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def ics(name: str, tasks: list[dict], today: date, tz: ZoneInfo, host: str, link: str) -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//todo-mcp//Aufgaben//DE", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
             f"X-WR-CALNAME:{_text(name)}", "REFRESH-INTERVAL;VALUE=DURATION:PT1H", "X-PUBLISHED-TTL:PT1H"]
    for e in entries(tasks, today):
        t, day = e["task"], date.fromisoformat(e["day"])
        lines += ["BEGIN:VEVENT", f"UID:{e['uid']}@{host}", f"DTSTAMP:{_stamp(t['updated_at'])}"]
        if e["time"]:
            start = datetime.fromisoformat(f"{e['day']}T{e['time']}").replace(tzinfo=tz)
            lines += [f"DTSTART:{start.astimezone(UTC):%Y%m%dT%H%M%SZ}", f"DTEND:{(start + SLOT).astimezone(UTC):%Y%m%dT%H%M%SZ}"]
        else:
            lines += [f"DTSTART;VALUE=DATE:{day:%Y%m%d}", f"DTEND;VALUE=DATE:{day + timedelta(days=1):%Y%m%d}"]
        about = [t["project"]] if t["project"] else []
        if t["due_date"]:
            about.append(f"Fällig am {date.fromisoformat(t['due_date']):%d.%m.%Y}" + (f" um {t['due_time']} Uhr" if t["due_time"] else ""))
        lines += [f"SUMMARY:{_text(e['title'])}", "TRANSP:TRANSPARENT", f"URL:{link}/#task-{t['id']}"]  # blockt keine Zeit
        if about:
            lines.append(f"DESCRIPTION:{_text(' · '.join(about))}")
        if t["project"]:
            lines.append(f"CATEGORIES:{_text(t['project'])}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"
