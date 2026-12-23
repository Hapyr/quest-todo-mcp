"""SQLite-Speicher für Aufgaben und OAuth-Zustand."""

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

STATUSES = ("todo", "doing", "deferred", "done")
OPEN_STATUSES = ("todo", "doing")  # zurückgestellte Aufgaben zählen nicht als anstehend
PRIORITIES = ("low", "medium", "high")

QUEST_STATUSES = ("active", "completed")


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso).timestamp()


SEP = "/"  # trennt Ober- und Unterprojekt: "Gewerbe/new-move/Website"


def split_path(raw: str | None) -> list[str]:
    """Bestandteile eines Projektpfads, ohne leere Stücke und Leerraum ("Gewerbe / new-move/" → 2 Teile)."""
    return [part.strip() for part in (raw or "").split(SEP) if part.strip()]


def ancestors(path: str) -> list[str]:
    """Der Pfad und alle Oberprojekte, oberstes zuerst: a/b/c → a, a/b, a/b/c."""
    parts = split_path(path)
    return [SEP.join(parts[: i + 1]) for i in range(len(parts))]


def in_subtree(path: str | None, root: str) -> bool:
    return bool(path) and (path == root or path.startswith(root + SEP))


def contact_name(c: dict) -> str:
    """Anzeigename eines Kontakts: Vor- und Nachname, sonst was eben da ist (Spitzname, Firma, Adresse, Nummer)."""
    full = f"{c.get('first_name') or ''} {c.get('last_name') or ''}".strip()
    if full or c.get("nickname") or c.get("company"):
        return full or c.get("nickname") or c["company"]
    for entries in (c.get("emails"), c.get("phones")):
        if entries:
            return entries[0]["value"]
    return "Ohne Namen"


TASKS_TABLE = """
CREATE TABLE IF NOT EXISTS tasks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    title        TEXT NOT NULL,
    notes        TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'todo' CHECK (status IN ('todo', 'doing', 'deferred', 'done')),
    priority     TEXT CHECK (priority IN ('low', 'medium', 'high')),
    due_date     TEXT,            -- YYYY-MM-DD
    due_time     TEXT,            -- HH:MM
    project      TEXT,
    tags         TEXT NOT NULL DEFAULT '[]',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    completed_at TEXT
);
"""
TASKS_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_due ON tasks(due_date);
"""

SCHEMA = TASKS_TABLE + TASKS_INDEXES + """

CREATE TABLE IF NOT EXISTS quests (       -- übergeordnete Ziele, denen Aufgaben zugeordnet werden
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    title        TEXT NOT NULL,
    notes        TEXT NOT NULL DEFAULT '',
    color        TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'completed')),
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    completed_at TEXT
);
CREATE TABLE IF NOT EXISTS sessions (     -- erfasste Fokuszeit
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    INTEGER NOT NULL,
    started_at TEXT NOT NULL,             -- ISO mit Zeitzone
    ended_at   TEXT                       -- NULL = Timer läuft
);
CREATE INDEX IF NOT EXISTS idx_sessions_task ON sessions(task_id);
CREATE INDEX IF NOT EXISTS idx_sessions_start ON sessions(started_at);

CREATE TABLE IF NOT EXISTS projects (     -- Projekte als Pfad, Unterprojekte mit / getrennt ("Gewerbe/new-move")
    path       TEXT PRIMARY KEY COLLATE NOCASE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drops (        -- Ablage: Notizen an mich, automatisch einsortiert
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    text       TEXT NOT NULL,
    title      TEXT,                      -- kurze Überschrift für lange Notizen und Links
    category   TEXT,                      -- NULL = unsortiert
    suggestion TEXT,                      -- neue Kategorie, die die KI vorschlägt, wenn keine passt
    tags       TEXT NOT NULL DEFAULT '[]',
    source     TEXT NOT NULL DEFAULT 'app' CHECK (source IN ('app', 'share', 'claude', 'import')),
    pinned     INTEGER NOT NULL DEFAULT 0,
    archived   INTEGER NOT NULL DEFAULT 0,
    sorted_at  TEXT,                      -- NULL = wartet auf die KI
    link       TEXT,                      -- Linkvorschau als JSON: url, title, description, site, image, excerpt
    link_at    TEXT,                      -- NULL = Link noch nicht angeschaut
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_drops_created ON drops(created_at);
CREATE TABLE IF NOT EXISTS drop_files (   -- Anhänge: Fotos, PDFs und andere Dateien
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    drop_id    INTEGER NOT NULL,
    name       TEXT NOT NULL,             -- ursprünglicher Dateiname
    kind       TEXT NOT NULL CHECK (kind IN ('image', 'pdf', 'file')),
    mime       TEXT NOT NULL,
    size       INTEGER NOT NULL,
    width      INTEGER,
    height     INTEGER,
    excerpt    TEXT,                      -- Textanfang eines PDFs, für die KI und die Suche
    stored     TEXT NOT NULL,             -- zufälliger Dateiname im Ablageordner
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_drop_files_drop ON drop_files(drop_id);
CREATE TABLE IF NOT EXISTS drop_tasks (   -- Ablage ↔ Aufgaben: ein Drop kann zu mehreren Aufgaben gehören
    drop_id INTEGER NOT NULL,
    task_id INTEGER NOT NULL,
    PRIMARY KEY (drop_id, task_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_drop_tasks_task ON drop_tasks(task_id);

CREATE TABLE IF NOT EXISTS contacts (     -- Kontakte: Menschen, die ich kenne, mit festen Angaben
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    first_name TEXT NOT NULL DEFAULT '',
    last_name  TEXT NOT NULL DEFAULT '',
    nickname   TEXT,
    company    TEXT,
    job_title  TEXT,
    relation   TEXT,                      -- Beziehung in eigenen Worten: Familie, Freundin, Kollege …
    how_met    TEXT,                      -- woher man sich kennt
    birthday   TEXT,                      -- YYYY-MM-DD oder --MM-DD (Jahr unbekannt)
    phones     TEXT NOT NULL DEFAULT '[]', -- [{"label": "Mobil", "value": "+49 …"}]
    emails     TEXT NOT NULL DEFAULT '[]', -- [{"label": "Privat", "value": "…"}]
    city       TEXT,                      -- Wohnort
    address    TEXT,
    website    TEXT,
    linkedin   TEXT,
    instagram  TEXT,
    links      TEXT NOT NULL DEFAULT '[]', -- weitere Profile: [{"label": "GitHub", "value": "…"}]
    tags       TEXT NOT NULL DEFAULT '[]',
    favorite   INTEGER NOT NULL DEFAULT 0,
    source     TEXT NOT NULL DEFAULT 'app' CHECK (source IN ('app', 'claude', 'import')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contact_notes ( -- Wissen über eine Person: fortlaufende Einträge mit Datum und Uhrzeit
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER NOT NULL,
    text       TEXT NOT NULL,
    noted_at   TEXT NOT NULL,             -- ISO mit Zeitzone: wann die Information festgehalten wurde
    source     TEXT NOT NULL DEFAULT 'app' CHECK (source IN ('app', 'claude', 'import')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_contact_notes_contact ON contact_notes(contact_id);

CREATE TABLE IF NOT EXISTS journal (      -- Journal: ein Eintrag je Tag
    day        TEXT PRIMARY KEY,          -- YYYY-MM-DD
    text       TEXT NOT NULL DEFAULT '',  -- Markdown in kleinem Umfang
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS journal_photos ( -- Fotos eines Tages, in der Reihenfolge des Hochladens
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    day        TEXT NOT NULL,
    stored     TEXT NOT NULL,             -- zufälliger Dateiname im Ablageordner
    mime       TEXT NOT NULL,
    width      INTEGER NOT NULL,
    height     INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_journal_photos_day ON journal_photos(day);
CREATE TABLE IF NOT EXISTS journal_people ( -- Journal ↔ Kontakte: wer an dem Tag vorkam
    day        TEXT NOT NULL,
    contact_id INTEGER NOT NULL,
    linked     INTEGER NOT NULL DEFAULT 1, -- 0 = Vorschlag abgelehnt: für diesen Tag nicht wieder vorschlagen
    PRIMARY KEY (day, contact_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_journal_people_contact ON journal_people(contact_id);
CREATE TABLE IF NOT EXISTS logins (       -- Anmeldeprotokoll: wer hat sich wann von wo angemeldet
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    at    TEXT NOT NULL,
    kind  TEXT NOT NULL,                  -- web = Browser, oauth = Freigabe für einen Claude-Client
    ip    TEXT NOT NULL,
    agent TEXT NOT NULL                   -- Gerät/Browser bzw. Name des Clients
);
CREATE TABLE IF NOT EXISTS feeds (        -- Kalender-Abos: die Adresse ist das Geheimnis, gespeichert ist ihr Hash
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    projects   TEXT NOT NULL DEFAULT '[]',   -- leer = alle Projekte
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS habits (       -- Gewohnheiten: ja/nein oder Menge mit Tagesziel
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('check', 'amount')),
    target     REAL,                      -- Tagesziel bei amount
    unit       TEXT NOT NULL DEFAULT '',
    grp        TEXT NOT NULL DEFAULT '',  -- Gruppe, z. B. „Januar-Challenge“
    start_date TEXT,
    end_date   TEXT,
    quest_id   INTEGER,                   -- Fokuszeit dieser Quest zählt mit (Minuten)
    position   INTEGER NOT NULL DEFAULT 0,
    archived   INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS habit_log (    -- höchstens ein Eintrag je Gewohnheit und Tag
    habit_id   INTEGER NOT NULL,
    day        TEXT NOT NULL,
    value      REAL,                      -- check: 1 oder 0; amount: Menge
    skipped    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (habit_id, day)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
INSERT OR IGNORE INTO meta VALUES ('version', 0);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS push_subscriptions (
    endpoint   TEXT PRIMARY KEY,
    p256dh     TEXT NOT NULL,
    auth       TEXT NOT NULL,
    user_agent TEXT,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS sent_notifications (
    key     TEXT PRIMARY KEY,      -- verhindert doppelte Erinnerungen, auch über Neustarts
    sent_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY,
    data      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash TEXT PRIMARY KEY,   -- sha256 des Tokens, Klartext wird nie gespeichert
    kind       TEXT NOT NULL CHECK (kind IN ('access', 'refresh')),
    client_id  TEXT NOT NULL,
    scopes     TEXT NOT NULL,
    expires_at INTEGER,
    resource   TEXT,
    pair_hash  TEXT                -- zugehöriger Refresh- bzw. Access-Token
);
"""


class Store:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._migrate()
        self._lock = threading.Lock()
        # Werden bei jeder Änderung mit (Art, ID) aufgerufen, z. B. für die Echtzeit-Synchronisierung
        self.listeners: list[Callable[[str, int | None], None]] = []

    def _migrate(self) -> None:
        self._migrate_deferred()
        # Quest-Zuordnung und geplanter Tag kamen später dazu
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(tasks)")}
        for col in ("quest_id INTEGER", "plan_date TEXT", "plan_order REAL"):
            if col.split()[0] not in cols:
                self._conn.execute(f"ALTER TABLE tasks ADD COLUMN {col}")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_plan ON tasks(plan_date)")
        # Linkvorschau kam nach der Ablage dazu
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(drops)")}
        # Das Projekt kam mit den verschachtelten Projekten dazu
        for col in ("link TEXT", "link_at TEXT", "project TEXT"):
            if col.split()[0] not in cols:
                self._conn.execute(f"ALTER TABLE drops ADD COLUMN {col}")
        if "task_id" in cols:  # Zwischenstand mit nur einer Aufgabe je Drop: in die Verknüpfungstabelle übernehmen
            self._conn.execute("INSERT OR IGNORE INTO drop_tasks SELECT id, task_id FROM drops WHERE task_id IS NOT NULL")
            self._conn.execute("DROP INDEX IF EXISTS idx_drops_task")
            self._conn.execute("ALTER TABLE drops DROP COLUMN task_id")
        # Projekte standen früher nur an den Aufgaben; jedes (samt Oberprojekten) ins Verzeichnis übernehmen
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        for (project,) in self._conn.execute("""SELECT project FROM tasks WHERE project IS NOT NULL
                                                 UNION SELECT project FROM drops WHERE project IS NOT NULL""").fetchall():
            for path in ancestors(project):
                self._conn.execute("INSERT OR IGNORE INTO projects VALUES (?, ?)", (path, stamp))

    def _migrate_deferred(self) -> None:
        """Ältere Datenbanken kennen den Status 'deferred' nicht. SQLite kann einen CHECK-Constraint
        nicht ändern, deshalb wird die Tabelle neu aufgebaut (IDs und Autoincrement-Zähler bleiben)."""
        sql = self._conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'tasks'").fetchone()[0]
        if "'deferred'" in sql:
            return
        self._conn.executescript(f"""
            BEGIN;
            ALTER TABLE tasks RENAME TO tasks_old;
            {TASKS_TABLE}
            INSERT INTO tasks SELECT * FROM tasks_old;
            DELETE FROM sqlite_sequence WHERE name = 'tasks';
            UPDATE sqlite_sequence SET name = 'tasks' WHERE name = 'tasks_old';
            DROP TABLE tasks_old;
            {TASKS_INDEXES}
            COMMIT;
        """)

    def _q(self, sql: str, params=()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def _x(self, sql: str, params=()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def _bump(self) -> None:
        self._x("UPDATE meta SET value = value + 1 WHERE key = 'version'")

    def _changed(self, kind: str, *ids: int | None) -> None:
        """Version hochzählen und Beobachter informieren. kind: tasks, quests, sessions, drops, contacts, projects
        settings oder journal (dort ist die ID der Tag)."""
        self._bump()
        for listener in self.listeners:
            for ident in ids:
                listener(kind, ident)

    def touch_settings(self) -> None:
        self._changed("settings", None)

    # --- Aufgaben ---------------------------------------------------------

    @staticmethod
    def _row(r: sqlite3.Row) -> dict:
        d = dict(r)
        d["tags"] = json.loads(d["tags"])
        return d

    def get_task(self, task_id: int) -> dict | None:
        rows = self._q("SELECT * FROM tasks WHERE id = ?", (task_id,))
        return self._row(rows[0]) if rows else None

    def all_tasks(self) -> list[dict]:
        return [self._row(r) for r in self._q("SELECT * FROM tasks ORDER BY id")]

    def query_tasks(self, where: list[str], params: list, limit: int) -> list[dict]:
        sql = "SELECT * FROM tasks"
        if where:
            sql += " WHERE " + " AND ".join(where)
        # Fällige zuerst, dann nach Priorität, dann älteste zuerst
        sql += """ ORDER BY due_date IS NULL, due_date, due_time IS NULL, due_time,
                   CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 WHEN 'low' THEN 2 ELSE 3 END,
                   id LIMIT ?"""
        return [self._row(r) for r in self._q(sql, [*params, limit])]

    def insert_task(self, fields: dict, now: str) -> dict:
        fields = {**fields, "tags": json.dumps(fields.get("tags") or []), "created_at": now, "updated_at": now}
        if fields.get("status") == "done":
            fields["completed_at"] = now
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        cur = self._x(f"INSERT INTO tasks ({cols}) VALUES ({marks})", list(fields.values()))
        if fields.get("project"):
            self.add_project(fields["project"], now)
        self._changed("tasks", cur.lastrowid)
        return self.get_task(cur.lastrowid)

    def update_task(self, task_id: int, fields: dict, now: str) -> dict | None:
        current = self.get_task(task_id)
        if current is None:
            return None
        if "tags" in fields:
            fields["tags"] = json.dumps(fields["tags"] or [])
        if "status" in fields and fields["status"] != current["status"]:
            fields["completed_at"] = now if fields["status"] == "done" else None
        fields["updated_at"] = now
        assignments = ", ".join(f"{k} = ?" for k in fields)
        self._x(f"UPDATE tasks SET {assignments} WHERE id = ?", [*fields.values(), task_id])
        if fields.get("project"):
            self.add_project(fields["project"], now)
        self._changed("tasks", task_id)
        return self.get_task(task_id)

    def set_order(self, ids: list[int], now: str, move: tuple[int, str] | None = None) -> None:
        """Reihenfolge eines Tages festlegen: ids in der gewünschten Folge. move=(id, Tag) legt dabei
        eine Aufgabe auf diesen Tag – nur sie, damit Liegengebliebene ihr altes Plandatum behalten."""
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                for i, task_id in enumerate(ids):
                    self._conn.execute("UPDATE tasks SET plan_order = ?, updated_at = ? WHERE id = ?", (i, now, task_id))
                if move:
                    self._conn.execute("UPDATE tasks SET plan_date = ? WHERE id = ?", (move[1], move[0]))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        self._changed("tasks", *ids)

    def drops_of_task(self, task_id: int) -> list[dict]:
        return self._drops(self._q("""SELECT d.* FROM drops d JOIN drop_tasks l ON l.drop_id = d.id
                                      WHERE l.task_id = ? ORDER BY d.id DESC""", (task_id,)))

    def link_drops(self, drop_ids: list[int], task_ids: list[int], now: str, unlink: bool = False) -> list[int]:
        """Jeden Drop mit jeder Aufgabe verknüpfen (oder die Verknüpfungen lösen); liefert die geänderten Drops."""
        sql = ("DELETE FROM drop_tasks WHERE drop_id = ? AND task_id = ?" if unlink
               else "INSERT OR IGNORE INTO drop_tasks VALUES (?, ?)")
        changed: set[int] = set()
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                for drop_id in drop_ids:
                    for task_id in task_ids:
                        if self._conn.execute(sql, (drop_id, task_id)).rowcount:
                            changed.add(drop_id)
                for drop_id in changed:
                    self._conn.execute("UPDATE drops SET updated_at = ? WHERE id = ?", (now, drop_id))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        self._changed("drops", *changed)
        return sorted(changed)

    def set_drop_tasks(self, drop_id: int, task_ids: list[int], now: str) -> None:
        """Verknüpfungen eines Drops ersetzen."""
        current = {r["task_id"] for r in self._q("SELECT task_id FROM drop_tasks WHERE drop_id = ?", (drop_id,))}
        self.link_drops([drop_id], [t for t in task_ids if t not in current], now)
        self.link_drops([drop_id], [t for t in current if t not in task_ids], now, unlink=True)

    def delete_task(self, task_id: int) -> bool:
        sessions = [r["id"] for r in self._q("SELECT id FROM sessions WHERE task_id = ?", (task_id,))]
        linked = [r["drop_id"] for r in self._q("SELECT drop_id FROM drop_tasks WHERE task_id = ?", (task_id,))]
        deleted = self._x("DELETE FROM tasks WHERE id = ?", (task_id,)).rowcount > 0
        self._x("DELETE FROM sessions WHERE task_id = ?", (task_id,))
        self._x("DELETE FROM drop_tasks WHERE task_id = ?", (task_id,))  # Drops bleiben, nur die Verknüpfung geht
        self._changed("drops", *linked)
        self._changed("sessions", *sessions)
        self._changed("tasks", task_id)
        return deleted

    # --- Projekte -----------------------------------------------------------
    # Eine Aufgabe trägt ihr Projekt als Pfad. Das Verzeichnis (Tabelle projects) hält zusätzlich jedes
    # Projekt samt Oberprojekten fest, damit leere Projekte bestehen bleiben, bis man sie löscht.

    def project_paths(self) -> list[str]:
        """Alle Projekte als Pfade, alphabetisch – Unterprojekte direkt unter ihrem Oberprojekt."""
        rows = self._q("""SELECT path FROM projects UNION ALL SELECT DISTINCT project FROM tasks WHERE project IS NOT NULL
                          UNION ALL SELECT DISTINCT project FROM drops WHERE project IS NOT NULL""")
        seen: dict[str, str] = {}
        for r in rows:
            for path in ancestors(r[0]):
                seen.setdefault(path.casefold(), path)
        return sorted(seen.values(), key=lambda p: [part.casefold() for part in split_path(p)])

    def projects(self) -> list[dict]:
        """Projekte mit Anzahl eigener Aufgaben (ohne die der Unterprojekte)."""
        counts = {r["project"]: dict(r) for r in self._q(
            """SELECT project, COUNT(*) AS total, SUM(status IN ('todo', 'doing')) AS open
               FROM tasks WHERE project IS NOT NULL GROUP BY project""")}
        return [counts.get(p, {"project": p, "total": 0, "open": 0}) for p in self.project_paths()]

    def canonical_project(self, raw: str | None) -> str | None:
        """Pfad säubern und die Schreibweise vorhandener Projekte übernehmen ("gewerbe/neu" → "Gewerbe/neu")."""
        known = {p.casefold(): p for p in self.project_paths()}
        path = ""
        for part in split_path(raw):
            path = f"{path}{SEP}{part}" if path else part
            path = known.get(path.casefold(), path)
        return path or None

    def add_project(self, path: str, now: str) -> None:
        """Legt das Projekt und fehlende Oberprojekte an; Vorhandenes bleibt, wie es ist."""
        added = 0
        for p in ancestors(path):
            added += self._x("INSERT OR IGNORE INTO projects VALUES (?, ?)", (p, now)).rowcount
        if added:
            self._changed("projects", None)

    # Teilbaum root: das Projekt selbst und alles darunter. substr statt LIKE, damit % und _ im Namen nichts anrichten.
    SUBTREE = "({col} = ? OR substr({col}, 1, ?) = ?)"

    def _subtree(self, col: str, root: str) -> tuple[str, tuple]:
        return self.SUBTREE.format(col=col), (root, len(root) + 1, root + SEP)

    def _projects_tx(self, root: str, remove: list[str], add: list[str], task_sql: str, task_args: tuple, now: str) -> list[int]:
        """Verzeichnis, Aufgaben und Drops im Teilbaum root in einer Transaktion ändern: ganz oder gar nicht.
        task_sql ist der SET-Teil für das Projekt; liefert die IDs der geänderten Aufgaben."""
        cond, args = self._subtree("project", root)
        with self._lock:  # über die ganze Transaktion, damit nichts anderes dazwischenschreibt
            self._conn.execute("BEGIN")
            try:
                for p in remove:
                    self._conn.execute("DELETE FROM projects WHERE path = ?", (p,))
                for p in add:
                    self._conn.execute("INSERT OR IGNORE INTO projects VALUES (?, ?)", (p, now))
                ids = [r["id"] for r in self._conn.execute(f"SELECT id FROM tasks WHERE {cond}", args)]
                self._conn.execute(f"UPDATE tasks SET {task_sql}, updated_at = ? WHERE {cond}", (*task_args, now, *args))
                drop_ids = [r["id"] for r in self._conn.execute(f"SELECT id FROM drops WHERE {cond}", args)]
                self._conn.execute(f"UPDATE drops SET {task_sql}, updated_at = ? WHERE {cond}", (*task_args, now, *args))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        self._changed("tasks", *ids)
        self._changed("drops", *drop_ids)
        self._changed("projects", None)
        return ids

    def rename_project(self, old: str, new: str, now: str) -> list[int]:
        """Benennt um oder verschiebt (anderer Pfad) samt Unterprojekten und Aufgaben. Gibt es das Ziel
        schon, wird zusammengeführt."""
        paths = [p for p in self.project_paths() if in_subtree(p, old)]
        add = [*ancestors(new), *(new + p[len(old):] for p in paths)]
        return self._projects_tx(old, paths, add, "project = ? || substr(project, ?)", (new, len(old) + 1), now)

    def delete_project(self, path: str, now: str) -> list[int]:
        """Löscht das Projekt samt Unterprojekten. Die Aufgaben bleiben und landen im Oberprojekt
        (bei einem obersten Projekt: ohne Projekt)."""
        paths = [p for p in self.project_paths() if in_subtree(p, path)]
        return self._projects_tx(path, paths, [], "project = ?", (SEP.join(split_path(path)[:-1]) or None,), now)

    def tags(self) -> list[dict]:
        rows = self._q(
            """SELECT j.value AS tag, COUNT(*) AS total FROM tasks, json_each(tasks.tags) AS j
               GROUP BY j.value ORDER BY j.value"""
        )
        return [dict(r) for r in rows]

    # --- Quests -----------------------------------------------------------

    def quests(self) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM quests ORDER BY status = 'completed', id")]

    def get_quest(self, quest_id: int) -> dict | None:
        rows = self._q("SELECT * FROM quests WHERE id = ?", (quest_id,))
        return dict(rows[0]) if rows else None

    def insert_quest(self, fields: dict, now: str) -> dict:
        fields = {**fields, "created_at": now, "updated_at": now}
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        cur = self._x(f"INSERT INTO quests ({cols}) VALUES ({marks})", list(fields.values()))
        self._changed("quests", cur.lastrowid)
        return self.get_quest(cur.lastrowid)

    def update_quest(self, quest_id: int, fields: dict, now: str) -> dict | None:
        current = self.get_quest(quest_id)
        if current is None:
            return None
        if "status" in fields and fields["status"] != current["status"]:
            fields["completed_at"] = now if fields["status"] == "completed" else None
        fields["updated_at"] = now
        assignments = ", ".join(f"{k} = ?" for k in fields)
        self._x(f"UPDATE quests SET {assignments} WHERE id = ?", [*fields.values(), quest_id])
        self._changed("quests", quest_id)
        return self.get_quest(quest_id)

    def delete_quest(self, quest_id: int) -> bool:
        """Aufgaben bleiben erhalten und verlieren nur die Zuordnung."""
        tasks = [r["id"] for r in self._q("SELECT id FROM tasks WHERE quest_id = ?", (quest_id,))]
        self._x("UPDATE tasks SET quest_id = NULL WHERE quest_id = ?", (quest_id,))
        self._x("UPDATE habits SET quest_id = NULL WHERE quest_id = ?", (quest_id,))
        deleted = self._x("DELETE FROM quests WHERE id = ?", (quest_id,)).rowcount > 0
        self._changed("tasks", *tasks)
        self._changed("quests", quest_id)
        return deleted

    # --- Ablage -----------------------------------------------------------

    # Was die Oberfläche von einem Anhang sieht; Speicherort und PDF-Text bleiben auf dem Server
    FILE_FIELDS = ("id", "drop_id", "name", "kind", "mime", "size", "width", "height")

    def _drops(self, rows: list[sqlite3.Row], internal: bool = False) -> list[dict]:
        """Zeilen mit ihren Anhängen; internal liefert auch Speicherort und PDF-Text."""
        out = []
        for r in rows:
            d = dict(r)
            d["tags"] = json.loads(d["tags"])
            d["pinned"], d["archived"] = bool(d["pinned"]), bool(d["archived"])
            d["link"] = json.loads(d["link"]) if d["link"] else None
            if d["link"] and not internal:  # Speichername des Vorschaubilds bleibt auf dem Server
                d["link"]["image"] = bool(d["link"].get("image"))
                d["link"].pop("excerpt", None)
            d["files"], d["task_ids"] = [], []
            out.append(d)
        if out:
            by_id = {d["id"]: d for d in out}
            marks = ", ".join("?" for _ in by_id) if len(by_id) < 500 else None
            sql = "SELECT * FROM drop_files" + (f" WHERE drop_id IN ({marks})" if marks else "") + " ORDER BY id"
            for f in self._q(sql, list(by_id) if marks else []):
                if f["drop_id"] in by_id:
                    by_id[f["drop_id"]]["files"].append(dict(f) if internal else {k: f[k] for k in self.FILE_FIELDS})
            sql = "SELECT * FROM drop_tasks" + (f" WHERE drop_id IN ({marks})" if marks else "") + " ORDER BY task_id"
            for link in self._q(sql, list(by_id) if marks else []):
                if link["drop_id"] in by_id:
                    by_id[link["drop_id"]]["task_ids"].append(link["task_id"])
        return out

    def get_drop(self, drop_id: int, internal: bool = False) -> dict | None:
        rows = self._drops(self._q("SELECT * FROM drops WHERE id = ?", (drop_id,)), internal)
        return rows[0] if rows else None

    def all_drops(self) -> list[dict]:
        return self._drops(self._q("SELECT * FROM drops ORDER BY id"))

    def query_drops(self, where: list[str], params: list, limit: int) -> list[dict]:
        sql = "SELECT * FROM drops" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY pinned DESC, created_at DESC, id DESC LIMIT ?"
        return self._drops(self._q(sql, [*params, limit]))

    def unsorted_drops(self, limit: int) -> list[dict]:
        return self._drops(self._q("SELECT * FROM drops WHERE sorted_at IS NULL ORDER BY id LIMIT ?", (limit,)), internal=True)

    def drops_without_preview(self, limit: int) -> list[dict]:
        return self._drops(self._q("SELECT * FROM drops WHERE link_at IS NULL ORDER BY id LIMIT ?", (limit,)), internal=True)

    def set_link(self, drop_id: int, link: dict | None, now: str) -> None:
        """Ohne updated_at: Die Vorschau ist keine Änderung durch den Nutzer."""
        self._x("UPDATE drops SET link = ?, link_at = ? WHERE id = ?",
                (json.dumps(link, ensure_ascii=False) if link else None, now, drop_id))
        self._changed("drops", drop_id)

    def add_files(self, drop_id: int, files: list[dict], now: str) -> None:
        for f in files:
            fields = {**f, "drop_id": drop_id, "created_at": now}
            self._x(f"INSERT INTO drop_files ({', '.join(fields)}) VALUES ({', '.join('?' for _ in fields)})", list(fields.values()))
        self._changed("drops", drop_id)

    def get_file(self, file_id: int) -> dict | None:
        rows = self._q("SELECT * FROM drop_files WHERE id = ?", (file_id,))
        return dict(rows[0]) if rows else None

    def delete_file(self, file_id: int) -> dict | None:
        """Liefert die gelöschte Zeile, damit die Datei auf der Platte mit weg kann."""
        f = self.get_file(file_id)
        if f:
            self._x("DELETE FROM drop_files WHERE id = ?", (file_id,))
            self._changed("drops", f["drop_id"])
        return f

    def insert_drops(self, rows: list[dict], now: str) -> list[dict]:
        """Mehrere auf einmal (Import); created_at darf vorgegeben sein."""
        ids = []
        for fields in rows:
            fields = {"created_at": now, **fields, "tags": json.dumps(fields.get("tags") or []), "updated_at": now}
            cols = ", ".join(fields)
            marks = ", ".join("?" for _ in fields)
            ids.append(self._x(f"INSERT INTO drops ({cols}) VALUES ({marks})", list(fields.values())).lastrowid)
            if fields.get("project"):
                self.add_project(fields["project"], now)
        self._changed("drops", *ids)
        return [self.get_drop(i) for i in ids]

    def update_drop(self, drop_id: int, fields: dict, now: str) -> dict | None:
        if self.get_drop(drop_id) is None:
            return None
        if "tags" in fields:
            fields["tags"] = json.dumps(fields["tags"] or [])
        fields["updated_at"] = now
        assignments = ", ".join(f"{k} = ?" for k in fields)
        self._x(f"UPDATE drops SET {assignments} WHERE id = ?", [*fields.values(), drop_id])
        if fields.get("project"):
            self.add_project(fields["project"], now)
        self._changed("drops", drop_id)
        return self.get_drop(drop_id)

    def update_drops_where(self, where: str, params: list, fields: dict, now: str) -> int:
        """Sammeländerung, z. B. wenn eine Kategorie umbenannt oder ein Vorschlag übernommen wird."""
        ids = [r["id"] for r in self._q(f"SELECT id FROM drops WHERE {where}", params)]
        if ids:
            assignments = ", ".join(f"{k} = ?" for k in {**fields, "updated_at": now})
            self._x(f"UPDATE drops SET {assignments} WHERE {where}", [*fields.values(), now, *params])
            self._changed("drops", *ids)
        return len(ids)

    def delete_drop(self, drop_id: int) -> list[str]:
        """Löscht Drop samt Anhängen; liefert deren Speichernamen zum Entfernen von der Platte."""
        stored = [r["stored"] for r in self._q("SELECT stored FROM drop_files WHERE drop_id = ?", (drop_id,))]
        self._x("DELETE FROM drop_files WHERE drop_id = ?", (drop_id,))
        self._x("DELETE FROM drop_tasks WHERE drop_id = ?", (drop_id,))
        self._x("DELETE FROM drops WHERE id = ?", (drop_id,))
        self._changed("drops", drop_id)
        return stored

    def drop_categories_used(self) -> list[dict]:
        rows = self._q("""SELECT category, COUNT(*) AS total FROM drops
                          WHERE category IS NOT NULL AND NOT archived GROUP BY category""")
        return [dict(r) for r in rows]

    def drop_suggestions(self) -> list[str]:
        return [r["suggestion"] for r in self._q("SELECT DISTINCT suggestion FROM drops WHERE suggestion IS NOT NULL")]

    def drop_tags(self) -> list[str]:
        rows = self._q("""SELECT j.value AS tag FROM drops, json_each(drops.tags) AS j
                          GROUP BY j.value ORDER BY COUNT(*) DESC LIMIT 200""")
        return [r["tag"] for r in rows]

    # --- Kontakte ---------------------------------------------------------

    CONTACT_LISTS = ("phones", "emails", "links", "tags")

    def _contacts(self, rows: list[sqlite3.Row]) -> list[dict]:
        """Zeilen mit ihren Wissens-Einträgen (neueste zuerst) und dem Anzeigenamen."""
        out = [self._contact(r) for r in rows]
        if out:
            by_id = {c["id"]: c for c in out}
            marks = ", ".join("?" for _ in by_id) if len(by_id) < 500 else None
            sql = ("SELECT * FROM contact_notes" + (f" WHERE contact_id IN ({marks})" if marks else "")
                   + " ORDER BY noted_at DESC, id DESC")
            for n in self._q(sql, list(by_id) if marks else []):
                if n["contact_id"] in by_id:
                    by_id[n["contact_id"]]["notes"].append(dict(n))
        return out

    def _contact(self, row: sqlite3.Row) -> dict:
        c = dict(row)
        for key in self.CONTACT_LISTS:
            c[key] = json.loads(c[key])
        c["favorite"] = bool(c["favorite"])
        c["name"] = contact_name(c)
        c["notes"] = []
        return c

    def plain_contacts(self, ids: list[int]) -> list[dict]:
        """Kontakte ohne ihre Einträge, in der Reihenfolge der IDs – für das Adressbuch auf dem Handy."""
        marks = ", ".join("?" for _ in ids)
        return [self._contact(r) for r in self._q(f"SELECT * FROM contacts WHERE id IN ({marks}) ORDER BY id", ids)] if ids else []

    def contact_stamps(self, ids: list[int] | None = None) -> list[tuple[int, str]]:
        """(ID, letzte Änderung) aller oder der genannten Kontakte: Daran erkennt das Handy, was es neu holen muss."""
        if ids is None:
            return [(r["id"], r["updated_at"]) for r in self._q("SELECT id, updated_at FROM contacts ORDER BY id")]
        out = []
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            out += [(r["id"], r["updated_at"]) for r in
                    self._q(f"SELECT id, updated_at FROM contacts WHERE id IN ({', '.join('?' for _ in part)}) ORDER BY id", part)]
        return out

    def get_contact(self, contact_id: int) -> dict | None:
        rows = self._contacts(self._q("SELECT * FROM contacts WHERE id = ?", (contact_id,)))
        return rows[0] if rows else None

    def all_contacts(self) -> list[dict]:
        return self._contacts(self._q("SELECT * FROM contacts ORDER BY id"))

    def query_contacts(self, where: list[str], params: list, limit: int) -> list[dict]:
        sql = "SELECT * FROM contacts" + (" WHERE " + " AND ".join(where) if where else "")
        sql += """ ORDER BY favorite DESC, coalesce(nullif(first_name, ''), nullif(last_name, ''), nickname, company, '')
                   COLLATE NOCASE, last_name COLLATE NOCASE, id LIMIT ?"""
        return self._contacts(self._q(sql, [*params, limit]))

    def insert_contacts(self, rows: list[dict], now: str) -> list[int]:
        """Mehrere auf einmal (Import) in einer Transaktion. "notes" je Zeile: [{"text", "noted_at"?, "source"?}];
        ohne eigene Quelle bekommen sie die des Kontakts."""
        ids = []
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                for row in rows:
                    fields = {**row, "created_at": now, "updated_at": now}
                    notes = fields.pop("notes", None) or []
                    for key in self.CONTACT_LISTS:
                        fields[key] = json.dumps(fields.get(key) or [], ensure_ascii=False)
                    cols, marks = ", ".join(fields), ", ".join("?" for _ in fields)
                    contact_id = self._conn.execute(f"INSERT INTO contacts ({cols}) VALUES ({marks})", list(fields.values())).lastrowid
                    for note in notes:
                        self._conn.execute(
                            "INSERT INTO contact_notes (contact_id, text, noted_at, source, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                            (contact_id, note["text"], note.get("noted_at") or now, note.get("source") or fields.get("source", "app"), now, now))
                    ids.append(contact_id)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        self._changed("contacts", *ids)
        return ids

    def update_contact(self, contact_id: int, fields: dict, now: str) -> dict | None:
        if not self._q("SELECT 1 FROM contacts WHERE id = ?", (contact_id,)):
            return None
        fields = {**fields, "updated_at": now}
        for key in self.CONTACT_LISTS:
            if key in fields:
                fields[key] = json.dumps(fields[key] or [], ensure_ascii=False)
        assignments = ", ".join(f"{k} = ?" for k in fields)
        self._x(f"UPDATE contacts SET {assignments} WHERE id = ?", [*fields.values(), contact_id])
        self._changed("contacts", contact_id)
        return self.get_contact(contact_id)

    def delete_contact(self, contact_id: int) -> bool:
        """Löscht den Kontakt samt allem, was über ihn festgehalten wurde."""
        self._x("DELETE FROM contact_notes WHERE contact_id = ?", (contact_id,))
        self._x("DELETE FROM journal_people WHERE contact_id = ?", (contact_id,))
        self._x("""DELETE FROM journal WHERE TRIM(text) = '' AND NOT EXISTS (SELECT 1 FROM journal_photos WHERE day = journal.day)
                   AND NOT EXISTS (SELECT 1 FROM journal_people WHERE day = journal.day AND linked = 1)""")
        deleted = self._x("DELETE FROM contacts WHERE id = ?", (contact_id,)).rowcount > 0
        self._changed("contacts", contact_id)
        return deleted

    def merge_contacts(self, keep_id: int, other_ids: list[int], fields: dict, now: str) -> dict | None:
        """Lässt other_ids in keep_id aufgehen: fields kommen an den Kontakt, die Einträge der anderen ziehen um
        (was wortgleich zur selben Zeit schon dasteht, nicht doppelt), dann verschwinden die anderen."""
        fields = {**fields, "updated_at": now}
        for key in self.CONTACT_LISTS:
            if key in fields:
                fields[key] = json.dumps(fields[key] or [], ensure_ascii=False)
        marks = ", ".join("?" for _ in other_ids)
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                self._conn.execute(f"UPDATE contacts SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?", [*fields.values(), keep_id])
                self._conn.execute(
                    f"""UPDATE contact_notes SET contact_id = ? WHERE contact_id IN ({marks}) AND NOT EXISTS (
                        SELECT 1 FROM contact_notes k WHERE k.contact_id = ? AND k.text = contact_notes.text AND k.noted_at = contact_notes.noted_at)""",
                    [keep_id, *other_ids, keep_id])
                self._conn.execute(f"DELETE FROM contact_notes WHERE contact_id IN ({marks})", other_ids)
                # Im Journal steht danach der Kontakt, der bleibt; ein bestätigter Eintrag schlägt einen abgelehnten
                self._conn.execute(
                    f"""INSERT INTO journal_people (day, contact_id, linked)
                        SELECT day, ?, MAX(linked) FROM journal_people WHERE contact_id IN ({marks}) GROUP BY day
                        ON CONFLICT (day, contact_id) DO UPDATE SET linked = MAX(linked, excluded.linked)""", [keep_id, *other_ids])
                self._conn.execute(f"DELETE FROM journal_people WHERE contact_id IN ({marks})", other_ids)
                self._conn.execute(f"DELETE FROM contacts WHERE id IN ({marks})", other_ids)
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        self._changed("contacts", keep_id, *other_ids)
        return self.get_contact(keep_id)

    def get_contact_note(self, note_id: int) -> dict | None:
        rows = self._q("SELECT * FROM contact_notes WHERE id = ?", (note_id,))
        return dict(rows[0]) if rows else None

    def add_contact_note(self, contact_id: int, text: str, noted_at: str, source: str, now: str) -> dict:
        """Ein neuer Eintrag zählt als Änderung am Kontakt (updated_at), damit „zuletzt“ stimmt."""
        cur = self._x("INSERT INTO contact_notes (contact_id, text, noted_at, source, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                      (contact_id, text, noted_at, source, now, now))
        self._x("UPDATE contacts SET updated_at = ? WHERE id = ?", (now, contact_id))
        self._changed("contacts", contact_id)
        return self.get_contact_note(cur.lastrowid)

    def update_contact_note(self, note_id: int, fields: dict, now: str) -> dict | None:
        note = self.get_contact_note(note_id)
        if note is None:
            return None
        fields = {**fields, "updated_at": now}
        assignments = ", ".join(f"{k} = ?" for k in fields)
        self._x(f"UPDATE contact_notes SET {assignments} WHERE id = ?", [*fields.values(), note_id])
        self._changed("contacts", note["contact_id"])
        return self.get_contact_note(note_id)

    def delete_contact_note(self, note_id: int) -> dict | None:
        note = self.get_contact_note(note_id)
        if note:
            self._x("DELETE FROM contact_notes WHERE id = ?", (note_id,))
            self._changed("contacts", note["contact_id"])
        return note

    # --- Journal ----------------------------------------------------------

    def _journal(self, rows: list[sqlite3.Row]) -> list[dict]:
        """Einträge samt Fotos und Menschen; für Tage ohne Zeile in journal gibt es nichts."""
        out = [{**dict(r), "photos": [], "people": [], "dismissed": []} for r in rows]
        by_day = {e["day"]: e for e in out}
        days = list(by_day)
        for i in range(0, len(days), 500):
            part = days[i:i + 500]
            marks = ", ".join("?" for _ in part)
            for p in self._q(f"SELECT id, day, width, height FROM journal_photos WHERE day IN ({marks}) ORDER BY id", part):
                by_day[p["day"]]["photos"].append({"id": p["id"], "width": p["width"], "height": p["height"]})
            for p in self._q(f"SELECT day, contact_id, linked FROM journal_people WHERE day IN ({marks}) ORDER BY contact_id", part):
                by_day[p["day"]]["people" if p["linked"] else "dismissed"].append(p["contact_id"])
        return out

    def journal_day(self, day: str) -> dict | None:
        found = self._journal(self._q("SELECT * FROM journal WHERE day = ?", (day,)))
        return found[0] if found else None

    def journal_page(self, before: str | None, limit: int, contact_id: int | None = None, match=None) -> list[dict]:
        """Einträge absteigend nach Tag, älter als before. match(text) filtert für die Suche – geprüft wird Zeile
        für Zeile, damit nie das ganze Journal im Speicher liegt."""
        where, params = [], []
        if before:
            where.append("day < ?")
            params.append(before)
        if contact_id is not None:
            where.append("day IN (SELECT day FROM journal_people WHERE contact_id = ? AND linked = 1)")
            params.append(contact_id)
        tail = (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY day DESC"
        if match is None:  # für die Liste reicht der Textanfang
            return self._journal(self._q(f"SELECT day, substr(text, 1, 900) AS text, created_at, updated_at FROM journal{tail} LIMIT ?", [*params, limit]))
        sql = "SELECT * FROM journal" + tail
        rows = []
        with self._lock:
            for r in self._conn.execute(sql, params):
                if match(r["text"]):
                    rows.append(r)
                    if len(rows) >= limit:
                        break
        return self._journal(rows)

    def journal_echo(self, day: str) -> list[dict]:
        """Derselbe Kalendertag in anderen Jahren, jüngster zuerst."""
        return self._journal(self._q("""SELECT day, substr(text, 1, 900) AS text, created_at, updated_at FROM journal
                                        WHERE day LIKE ? AND day < ? ORDER BY day DESC LIMIT 5""", ("%" + day[4:], day)))

    def journal_days(self) -> list[str]:
        return [r["day"] for r in self._q("SELECT day FROM journal ORDER BY day")]

    def journal_people_counts(self) -> dict[int, int]:
        """Wie oft jeder Kontakt im Journal verknüpft ist – wer oft vorkommt, wird eher vorgeschlagen."""
        return {r["contact_id"]: r["n"] for r in
                self._q("SELECT contact_id, COUNT(*) AS n FROM journal_people WHERE linked = 1 GROUP BY contact_id")}

    def _journal_touch(self, day: str, now: str) -> None:
        self._x("INSERT INTO journal (day, text, created_at, updated_at) VALUES (?, '', ?, ?) ON CONFLICT (day) DO NOTHING", (day, now, now))

    def _journal_tidy(self, day: str) -> None:
        """Ein Tag ohne Text, Fotos und Menschen ist kein Eintrag."""
        self._x("""DELETE FROM journal WHERE day = ? AND TRIM(text) = ''
                   AND NOT EXISTS (SELECT 1 FROM journal_photos WHERE day = journal.day)
                   AND NOT EXISTS (SELECT 1 FROM journal_people WHERE day = journal.day AND linked = 1)""", (day,))
        self._x("DELETE FROM journal_people WHERE day = ? AND NOT EXISTS (SELECT 1 FROM journal WHERE day = ?)", (day, day))
        self._changed("journal", day)

    def save_journal(self, day: str, text: str, now: str) -> None:
        self._journal_touch(day, now)
        self._x("UPDATE journal SET text = ?, updated_at = ? WHERE day = ?", (text, now, day))
        self._journal_tidy(day)

    def add_journal_photos(self, day: str, photos: list[dict], now: str) -> None:
        self._journal_touch(day, now)
        for p in photos:
            self._x("INSERT INTO journal_photos (day, stored, mime, width, height, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (day, p["stored"], p["mime"], p["width"], p["height"], now))
        self._changed("journal", day)

    def journal_photo(self, photo_id: int) -> dict | None:
        rows = self._q("SELECT * FROM journal_photos WHERE id = ?", (photo_id,))
        return dict(rows[0]) if rows else None

    def journal_photo_count(self, day: str) -> int:
        return self._q("SELECT COUNT(*) AS n FROM journal_photos WHERE day = ?", (day,))[0]["n"]

    def delete_journal_photo(self, photo_id: int) -> dict | None:
        """Liefert die gelöschte Zeile, damit die Datei auf der Platte mit weg kann."""
        photo = self.journal_photo(photo_id)
        if photo:
            self._x("DELETE FROM journal_photos WHERE id = ?", (photo_id,))
            self._journal_tidy(photo["day"])
        return photo

    def set_journal_person(self, day: str, contact_id: int, linked: bool | None, now: str) -> None:
        """linked: True = verknüpft, False = Vorschlag abgelehnt, None = weder noch."""
        if linked is None:
            self._x("DELETE FROM journal_people WHERE day = ? AND contact_id = ?", (day, contact_id))
        else:
            if linked:
                self._journal_touch(day, now)
            elif not self._q("SELECT 1 FROM journal WHERE day = ?", (day,)):
                return  # an einem Tag ohne Eintrag gibt es nichts abzulehnen
            self._x("""INSERT INTO journal_people (day, contact_id, linked) VALUES (?, ?, ?)
                       ON CONFLICT (day, contact_id) DO UPDATE SET linked = excluded.linked""", (day, contact_id, int(linked)))
        self._journal_tidy(day)

    def journal_range(self, since: str | None, until: str | None, limit: int, contact_id: int | None = None, match=None) -> list[dict]:
        """Wie journal_page, aber für einen Zeitraum (beide Tage eingeschlossen) und mit ganzem Text."""
        where, params = [], []
        for op, value in ((">=", since), ("<=", until)):
            if value:
                where.append(f"day {op} ?")
                params.append(value)
        if contact_id is not None:
            where.append("day IN (SELECT day FROM journal_people WHERE contact_id = ? AND linked = 1)")
            params.append(contact_id)
        rows = []
        with self._lock:
            for r in self._conn.execute("SELECT * FROM journal" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY day DESC", params):
                if match is None or match(r["text"]):
                    rows.append(r)
                    if len(rows) >= limit:
                        break
        return self._journal(rows)

    def delete_journal(self, day: str) -> list[dict]:
        """Löscht den Tag; liefert seine Fotos, damit die Dateien mit weg können."""
        photos = [dict(r) for r in self._q("SELECT * FROM journal_photos WHERE day = ?", (day,))]
        for table in ("journal_photos", "journal_people", "journal"):
            self._x(f"DELETE FROM {table} WHERE day = ?", (day,))
        self._changed("journal", day)
        return photos

    # --- Anmeldeprotokoll -------------------------------------------------

    def add_login(self, at: str, kind: str, ip: str, agent: str, keep: int = 50) -> bool:
        """Hält die Anmeldung fest. True, wenn es von dieser Adresse mit diesem Gerät die erste ist."""
        known = bool(self._q("SELECT 1 FROM logins WHERE ip = ? AND agent = ? LIMIT 1", (ip, agent)))
        self._x("INSERT INTO logins (at, kind, ip, agent) VALUES (?, ?, ?, ?)", (at, kind, ip, agent))
        self._x("DELETE FROM logins WHERE id NOT IN (SELECT id FROM logins ORDER BY id DESC LIMIT ?)", (keep,))
        return not known

    def logins(self, limit: int = 10) -> list[dict]:
        return [dict(r) for r in self._q("SELECT at, kind, ip, agent FROM logins ORDER BY id DESC LIMIT ?", (limit,))]

    # --- Kalender-Abos ----------------------------------------------------

    def feeds(self) -> list[dict]:
        return [{"id": r["id"], "name": r["name"], "projects": json.loads(r["projects"]), "created_at": r["created_at"]}
                for r in self._q("SELECT * FROM feeds ORDER BY id")]

    def feed_by_hash(self, token_hash: str) -> dict | None:
        rows = self._q("SELECT * FROM feeds WHERE token_hash = ?", (token_hash,))
        return {"id": rows[0]["id"], "name": rows[0]["name"], "projects": json.loads(rows[0]["projects"])} if rows else None

    def add_feed(self, name: str, token_hash: str, projects: list[str], now: str) -> int:
        return self._x("INSERT INTO feeds (name, token_hash, projects, created_at) VALUES (?, ?, ?, ?)",
                       (name, token_hash, json.dumps(projects, ensure_ascii=False), now)).lastrowid

    def delete_feeds(self, feed_id: int | None = None) -> bool:
        """Ein Abo widerrufen – oder alle (feed_id None)."""
        return self._x("DELETE FROM feeds" + ("" if feed_id is None else " WHERE id = ?"), () if feed_id is None else (feed_id,)).rowcount > 0

    # --- Gewohnheiten -----------------------------------------------------

    @staticmethod
    def _habit(r: sqlite3.Row) -> dict:
        d = dict(r)
        d["group"], d["archived"] = d.pop("grp"), bool(d["archived"])
        return d

    def habits(self) -> list[dict]:
        return [self._habit(r) for r in self._q("SELECT * FROM habits ORDER BY archived, position, id")]

    def get_habit(self, habit_id: int) -> dict | None:
        rows = self._q("SELECT * FROM habits WHERE id = ?", (habit_id,))
        return self._habit(rows[0]) if rows else None

    def save_habit(self, habit_id: int | None, fields: dict, now: str) -> dict | None:
        fields = {("grp" if k == "group" else k): (int(v) if k == "archived" else v) for k, v in fields.items()} | {"updated_at": now}
        if habit_id is None:
            fields["created_at"] = now
            fields.setdefault("position", self._q("SELECT COALESCE(MAX(position), 0) + 1 AS n FROM habits")[0]["n"])
            habit_id = self._x(f"INSERT INTO habits ({', '.join(fields)}) VALUES ({', '.join('?' for _ in fields)})", list(fields.values())).lastrowid
        elif not self._x(f"UPDATE habits SET {', '.join(k + ' = ?' for k in fields)} WHERE id = ?", [*fields.values(), habit_id]).rowcount:
            return None
        self._changed("habits", habit_id)
        return self.get_habit(habit_id)

    def delete_habit(self, habit_id: int) -> bool:
        self._x("DELETE FROM habit_log WHERE habit_id = ?", (habit_id,))
        gone = self._x("DELETE FROM habits WHERE id = ?", (habit_id,)).rowcount > 0
        self._changed("habits", habit_id)
        return gone

    def habit_log(self, habit_id: int | None = None) -> list[dict]:
        sql = "SELECT habit_id, day, value, skipped FROM habit_log" + (" WHERE habit_id = ?" if habit_id else "") + " ORDER BY day"
        return [dict(r) for r in self._q(sql, (habit_id,) if habit_id else ())]

    def set_habit_log(self, habit_id: int, day: str, value: float | None, skipped: bool) -> None:
        """Wert oder „ausgesetzt“ eintragen; ohne beides wird der Tag wieder offen."""
        if value is None and not skipped:
            self._x("DELETE FROM habit_log WHERE habit_id = ? AND day = ?", (habit_id, day))
        else:
            self._x("INSERT OR REPLACE INTO habit_log (habit_id, day, value, skipped) VALUES (?, ?, ?, ?)", (habit_id, day, None if skipped else value, int(skipped)))
        self._changed("habits", habit_id)

    def quest_minutes(self, quest_id: int, since: str, until: str) -> dict[str, float]:
        """Fokusminuten je Tag (Beginn der Sitzung) auf Aufgaben einer Quest; laufende Sitzungen zählen noch nicht."""
        out: dict[str, float] = {}
        for r in self._q("""SELECT s.started_at, s.ended_at FROM sessions s JOIN tasks t ON t.id = s.task_id
                            WHERE t.quest_id = ? AND s.ended_at IS NOT NULL AND substr(s.started_at, 1, 10) BETWEEN ? AND ?""", (quest_id, since, until)):
            secs = (datetime.fromisoformat(r["ended_at"]) - datetime.fromisoformat(r["started_at"])).total_seconds()
            out[r["started_at"][:10]] = out.get(r["started_at"][:10], 0) + secs / 60
        return {day: round(minutes, 1) for day, minutes in out.items()}

    # --- Fokuszeit --------------------------------------------------------

    def sessions(self, date_from: str | None = None, date_to: str | None = None) -> list[dict]:
        """Sitzungen, deren Beginn (lokales Datum) im Zeitraum liegt."""
        where, params = [], []
        if date_from:
            where.append("substr(started_at, 1, 10) >= ?")
            params.append(date_from)
        if date_to:
            where.append("substr(started_at, 1, 10) <= ?")
            params.append(date_to)
        sql = "SELECT * FROM sessions" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY started_at"
        return [dict(r) for r in self._q(sql, params)]

    def get_session(self, session_id: int) -> dict | None:
        rows = self._q("SELECT * FROM sessions WHERE id = ?", (session_id,))
        return dict(rows[0]) if rows else None

    def running_session(self) -> dict | None:
        rows = self._q("SELECT * FROM sessions WHERE ended_at IS NULL ORDER BY started_at DESC LIMIT 1")
        return dict(rows[0]) if rows else None

    def start_session(self, task_id: int, now: str) -> dict:
        """Es läuft immer höchstens ein Timer: ein laufender wird beendet."""
        self.stop_session(now)
        cur = self._x("INSERT INTO sessions (task_id, started_at) VALUES (?, ?)", (task_id, now))
        self._changed("sessions", cur.lastrowid)
        return self.get_session(cur.lastrowid)

    def stop_session(self, now: str, min_seconds: int = 10) -> dict | None:
        """Beendet den laufenden Timer. Versehentliche Klicks (kürzer als min_seconds) werden verworfen."""
        running = self.running_session()
        if running is None:
            return None
        if (_ts(now) - _ts(running["started_at"])) < min_seconds:
            self._x("DELETE FROM sessions WHERE id = ?", (running["id"],))
            self._changed("sessions", running["id"])
            return None
        self._x("UPDATE sessions SET ended_at = ? WHERE id = ?", (now, running["id"]))
        self._changed("sessions", running["id"])
        return self.get_session(running["id"])

    def insert_session(self, task_id: int, started_at: str, ended_at: str) -> dict:
        cur = self._x("INSERT INTO sessions (task_id, started_at, ended_at) VALUES (?, ?, ?)",
                      (task_id, started_at, ended_at))
        self._changed("sessions", cur.lastrowid)
        return self.get_session(cur.lastrowid)

    def update_session(self, session_id: int, fields: dict) -> dict | None:
        assignments = ", ".join(f"{k} = ?" for k in fields)
        self._x(f"UPDATE sessions SET {assignments} WHERE id = ?", [*fields.values(), session_id])
        self._changed("sessions", session_id)
        return self.get_session(session_id)

    def delete_session(self, session_id: int) -> bool:
        deleted = self._x("DELETE FROM sessions WHERE id = ?", (session_id,)).rowcount > 0
        self._changed("sessions", session_id)
        return deleted

    # --- Sonstiges --------------------------------------------------------

    def version(self) -> int:
        """Zählt jede Schreiboperation hoch — dient als ETag für die Oberfläche."""
        return self._q("SELECT value FROM meta WHERE key = 'version'")[0]["value"]

    # --- OAuth ------------------------------------------------------------

    def get_client(self, client_id: str) -> str | None:
        rows = self._q("SELECT data FROM oauth_clients WHERE client_id = ?", (client_id,))
        return rows[0]["data"] if rows else None

    def put_client(self, client_id: str, data: str) -> None:
        self._x("INSERT OR REPLACE INTO oauth_clients (client_id, data) VALUES (?, ?)", (client_id, data))

    def put_token(self, token_hash: str, kind: str, client_id: str, scopes: list[str],
                  expires_at: int | None, resource: str | None, pair_hash: str | None) -> None:
        self._x(
            "INSERT INTO oauth_tokens VALUES (?, ?, ?, ?, ?, ?, ?)",
            (token_hash, kind, client_id, json.dumps(scopes), expires_at, resource, pair_hash),
        )

    def get_token(self, token_hash: str, kind: str) -> dict | None:
        rows = self._q("SELECT * FROM oauth_tokens WHERE token_hash = ? AND kind = ?", (token_hash, kind))
        if not rows:
            return None
        d = dict(rows[0])
        if d["expires_at"] is not None and d["expires_at"] < time.time():
            self.delete_token(token_hash)
            return None
        d["scopes"] = json.loads(d["scopes"])
        return d

    def delete_token(self, token_hash: str) -> None:
        self._x("DELETE FROM oauth_tokens WHERE token_hash = ? OR pair_hash = ?", (token_hash, token_hash))

    def clients(self) -> list[tuple[str, str]]:
        return [(r["client_id"], r["data"]) for r in self._q("SELECT client_id, data FROM oauth_clients")]

    def delete_clients(self, client_ids: list[str] | None = None) -> None:
        """Ohne Liste: alle Clients."""
        if client_ids is None:
            self._x("DELETE FROM oauth_clients")
        for client_id in client_ids or []:
            self._x("DELETE FROM oauth_clients WHERE client_id = ?", (client_id,))

    def clients_with_tokens(self) -> set[str]:
        return {r["client_id"] for r in self._q("SELECT DISTINCT client_id FROM oauth_tokens")}

    def delete_all_tokens(self) -> None:
        self._x("DELETE FROM oauth_tokens")

    def purge_expired_tokens(self) -> None:
        self._x("DELETE FROM oauth_tokens WHERE expires_at IS NOT NULL AND expires_at < ?", (int(time.time()),))

    # --- Einstellungen & Push ---------------------------------------------

    def get_setting(self, key: str) -> str | None:
        rows = self._q("SELECT value FROM settings WHERE key = ?", (key,))
        return rows[0]["value"] if rows else None

    def set_setting(self, key: str, value: str) -> None:
        self._x("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))

    def subscriptions(self) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM push_subscriptions")]

    def add_subscription(self, endpoint: str, p256dh: str, auth: str, user_agent: str | None, keep: int = 20) -> None:
        self._x("DELETE FROM push_subscriptions WHERE endpoint NOT IN (SELECT endpoint FROM push_subscriptions ORDER BY created_at DESC LIMIT ?)", (keep - 1,))
        self._x(
            "INSERT OR REPLACE INTO push_subscriptions VALUES (?, ?, ?, ?, ?)",
            (endpoint, p256dh, auth, user_agent, int(time.time())),
        )

    def delete_subscription(self, endpoint: str) -> None:
        self._x("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))

    def mark_sent(self, key: str) -> bool:
        """True, wenn die Benachrichtigung noch nicht verschickt wurde (und jetzt als verschickt gilt)."""
        self._x("DELETE FROM sent_notifications WHERE sent_at < ?", (int(time.time()) - 30 * 86400,))
        return self._x("INSERT OR IGNORE INTO sent_notifications VALUES (?, ?)", (key, int(time.time()))).rowcount == 1
