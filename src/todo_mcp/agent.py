"""KI-Assistent: macht aus einer Beschreibung in eigenen Worten fertig ausgefüllte Aufgaben und sortiert
Notizen der Ablage in Kategorien ein.

Modellunabhängig über zwei Protokolle:
- Anthropic (Claude) über das offizielle SDK mit Structured Outputs,
- die OpenAI-kompatible Chat-Completions-API für alle anderen (OpenAI, Google Gemini, OpenRouter,
  Mistral oder ein eigener Endpunkt).

Dieselbe Anleitung (GUIDANCE) steckt auch im herunterladbaren Skill für Claude-Apps, damit Aufgaben
überall gleich angelegt werden.
"""

import base64
import hashlib
import io
import json
import re
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import httpx
from cryptography.fernet import Fernet, InvalidToken

from .db import PRIORITIES, Store

if TYPE_CHECKING:
    import anthropic


def _sdk():
    """Das Anthropic-SDK belegt geladen gut 50 MB – das ist ein Fünftel der Fly-Maschine. Deshalb erst
    laden, wenn Claude wirklich gefragt ist; mit anderen Anbietern bleibt es ganz draußen."""
    import anthropic
    return anthropic

PROVIDERS = {
    "anthropic": {"label": "Anthropic (Claude)", "base_url": "https://api.anthropic.com", "model": "claude-opus-5-5"},
    "openai": {"label": "OpenAI", "base_url": "https://api.openai.com/v1", "model": ""},
    "gemini": {"label": "Google Gemini", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "model": ""},
    "openrouter": {"label": "OpenRouter", "base_url": "https://openrouter.ai/api/v1", "model": ""},
    "mistral": {"label": "Mistral", "base_url": "https://api.mistral.ai/v1", "model": ""},
    "custom": {"label": "Eigener Endpunkt (OpenAI-kompatibel)", "base_url": "", "model": ""},
}

# Claude-Modelle mit Structured Outputs; ältere bekommen stattdessen ein erzwungenes Werkzeug
STRUCTURED = re.compile(r"^claude-((opus|sonnet|haiku|fable|mythos)-[5-9]|opus-4-[158]|haiku-4-5)")
EFFORT = re.compile(r"^claude-((opus|sonnet|haiku|fable|mythos)-[5-9]|opus-4-[5-8]|sonnet-4-6)")
# Bei einer Ablehnung durch Sicherheitsfilter beantwortet der Server die Anfrage mit einem passenden Modell
FALLBACKS = re.compile(r"^claude-(fable-5-1|opus-5-5|opus-5|sonnet-5-5)$")

MAX_TASKS = 10
TIMEOUT = 90.0
DROP_TEXT_LIMIT = 1500  # Zeichen je Notiz beim Einsortieren; für die Kategorie reicht der Anfang


class AgentError(Exception):
    """Fehler mit einer Meldung, die so in der Oberfläche erscheinen kann."""


# --- Anleitung (auch Inhalt des Skills) -------------------------------------

GUIDANCE = """## Was eine gute Aufgabe ausmacht

- **Titel:** kurz und konkret, beginnt mit einem Verb („Angebot an Müller GmbH schicken“), höchstens
  etwa 80 Zeichen. Kein Datum, keine Priorität und kein Projektname im Titel.
- **Beschreibung (notes, Markdown):** Ein bis zwei Sätze: worum es geht und warum. Danach, wenn es
  mehrere Schritte sind, eine kurze Checkliste („- [ ] …“, höchstens fünf Punkte). Namen, Beträge,
  Links und Referenzen aus der Beschreibung übernehmen. Nichts erfinden, was der Nutzer nicht gesagt hat.
- **Frist (due_date):** nur bei einer echten Deadline („bis Freitag“, „spätestens“, ein Termin).
  Eine Uhrzeit (due_time, HH:MM) nur, wenn eine genannt ist.
- **Geplanter Tag (plan_date):** wenn der Nutzer sagt, wann er daran arbeiten will („morgen kümmere
  ich mich darum“, „heute noch“). Das ist ein Tag ohne Uhrzeit, keine Frist. „Nächste Woche“ ohne
  Tag → Montag der nächsten Woche als plan_date.
- **Priorität:** high nur bei klarer Dringlichkeit oder Wichtigkeit, low bei „irgendwann“ oder
  „wenn Zeit ist“, sonst keine.
- **Projekt und Tags:** vorhandene in exakt derselben Schreibweise wiederverwenden. Neue nur, wenn
  sie eindeutig passen. Projekte sind verschachtelt: Unterprojekte stehen als Pfad mit „/“ („Gewerbe/new-move“).
  Das genaueste passende Projekt nehmen, also das Unterprojekt, wenn es passt.
- **Quest:** zuordnen, wenn die Aufgabe ein Ziel erkennbar voranbringt (vertikale Kohärenz). Im
  Zweifel keine Quest – Sonstiges ist erlaubt.
- **Aufteilen:** mehrere voneinander unabhängige Dinge → mehrere Aufgaben. Teilschritte einer Sache
  → eine Aufgabe mit Checkliste.
- Relative Angaben („morgen“, „Freitag“, „in zwei Wochen“) in echte Daten umrechnen; Zeitzone
  Europe/Berlin. Ein Wochentag meint den nächsten kommenden."""

EXAMPLES = """## Beispiele

Heute ist Mittwoch, der 18. November 2026. Es gibt die Quest „Neue Kunden gewinnen“ und das Projekt „Vertrieb“.

**Nutzer:** „Bis Freitag muss das Angebot für Müller raus, vorher noch mit Lisa die Preise klären. Morgen fang ich an.“

→ eine Aufgabe:
- Titel: „Angebot an Müller GmbH schicken“
- Beschreibung: „Angebot für Müller fertigstellen und verschicken. - [ ] Preise mit Lisa klären - [ ] Angebot schreiben - [ ] An Müller schicken“
- Frist: 2026-11-20 · geplant: 2026-11-19 · Projekt: Vertrieb · Quest: Neue Kunden gewinnen · Priorität: high

**Nutzer:** „Zahnarzt anrufen und irgendwann mal die Steuerunterlagen sortieren“

→ zwei Aufgaben:
- „Zahnarzt anrufen“ – Beschreibung: „Termin beim Zahnarzt vereinbaren.“
- „Steuerunterlagen sortieren“ – Beschreibung: „Belege und Unterlagen für die Steuererklärung ordnen.“ · Priorität: low"""


def system_prompt(store: Store, now: datetime, project: str | None = None) -> str:
    quests = [q for q in store.quests() if q["status"] == "active"]
    quest_lines = "\n".join(
        f"- {q['id']}: {q['title']}" + (f" – {q['notes'][:200]}" if q["notes"] else "") for q in quests
    ) or "- (keine)"
    projects = ", ".join(p["project"] for p in store.projects()) or "(keine)"
    tags = ", ".join(t["tag"] for t in store.tags()) or "(keine)"
    context = (f"\nDer Nutzer schaut gerade auf das Projekt „{project}“: Aufgaben dorthin (oder in ein passendes "
               "Unterprojekt), außer die Beschreibung gehört erkennbar woandershin.") if project else ""
    weekday = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"][now.weekday()]
    return f"""Du legst Aufgaben in der persönlichen Aufgabenliste des Nutzers an. Der Nutzer beschreibt eine oder
mehrere Aufgaben in eigenen Worten; du machst daraus sauber ausgefüllte Aufgaben.

{GUIDANCE}

{EXAMPLES}

## Vorhandene Daten

Projekte: {projects}
Tags: {tags}{context}
Aktive Quests (quest_id: Titel – Beschreibung):
{quest_lines}

## Antwort

Gib die Aufgaben über das Ergebnisformat zurück. "reply" ist ein kurzer Satz auf Deutsch, der sagt,
was du angelegt hast. Felder, die du nicht sicher weißt, bleiben leer (null).

Heute ist {weekday}, der {now.date().isoformat()}, {now.strftime('%H:%M')} Uhr (Europe/Berlin)."""


# --- Ergebnisformat -----------------------------------------------------------

_FIELDS = {
    "title": ({"type": "string"}, "Kurzer Titel mit Verb"),
    "notes": ({"type": "string"}, "Beschreibung in Markdown: Kontext, ggf. Checkliste"),
    "due_date": ({"type": "string"}, "Frist, YYYY-MM-DD"),
    "due_time": ({"type": "string"}, "Uhrzeit der Frist, HH:MM"),
    "plan_date": ({"type": "string"}, "Tag, an dem daran gearbeitet wird, YYYY-MM-DD"),
    "priority": ({"type": "string", "enum": list(PRIORITIES)}, "low, medium oder high"),
    "project": ({"type": "string"}, "Projektpfad (Unterprojekte mit /), vorhandene bevorzugen"),
    "tags": ({"type": "array", "items": {"type": "string"}}, "Tags ohne #"),
    "quest_id": ({"type": "integer"}, "ID einer aktiven Quest"),
}
_REQUIRED = ("title", "notes")


def task_schema(strict: bool) -> dict:
    """strict: alle Felder Pflicht, Unbekanntes als null (Structured Outputs). Sonst nur Titel und
    Beschreibung Pflicht und keine null-Typen – das verstehen auch OpenAI-kompatible Anbieter."""
    props = {}
    for name, (schema, desc) in _FIELDS.items():
        if strict and name not in _REQUIRED:
            props[name] = {"anyOf": [schema, {"type": "null"}], "description": desc}
        else:
            props[name] = {**schema, "description": desc}
    item = {"type": "object", "properties": props, "required": list(props) if strict else list(_REQUIRED),
            "additionalProperties": False}
    return {
        "type": "object",
        "properties": {
            "reply": {"type": "string", "description": "Ein kurzer Satz an den Nutzer"},
            "tasks": {"type": "array", "items": item, "description": "Die anzulegenden Aufgaben"},
        },
        "required": ["reply", "tasks"],
        "additionalProperties": False,
    }


@dataclass
class Tool:
    """Ergebnisformat eines Aufrufs: als Structured Output (Claude) oder erzwungenes Werkzeug."""
    name: str
    description: str
    schema: Callable[[bool], dict]


TASKS_TOOL = Tool("create_tasks", "Legt die beschriebenen Aufgaben an.", task_schema)


def _valid_date(value) -> str | None:
    try:
        return date.fromisoformat(value).isoformat() if isinstance(value, str) and value else None
    except ValueError:
        return None


def clean_task(raw: dict, quest_ids: set[int]) -> dict | None:
    """Modellausgabe in Felder für add_task übersetzen; Unbrauchbares fällt weg statt zu scheitern."""
    if not isinstance(raw, dict) or not str(raw.get("title") or "").strip():
        return None
    out = {"title": str(raw["title"]).strip()[:200], "notes": str(raw.get("notes") or "").strip()}
    for key in ("due_date", "plan_date"):
        if value := _valid_date(raw.get(key)):
            out[key] = value
    due_time = raw.get("due_time")
    if out.get("due_date") and isinstance(due_time, str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", due_time):
        out["due_time"] = due_time
    if raw.get("priority") in PRIORITIES:
        out["priority"] = raw["priority"]
    if isinstance(raw.get("project"), str) and raw["project"].strip():
        out["project"] = raw["project"].strip()[:200]
    if isinstance(raw.get("tags"), list):
        out["tags"] = [str(t) for t in raw["tags"] if isinstance(t, str)][:8]
    if isinstance(raw.get("quest_id"), int) and raw["quest_id"] in quest_ids:
        out["quest_id"] = raw["quest_id"]
    return out


# --- Ablage: Notizen einsortieren -----------------------------------------------

def classify_prompt(categories: list[str], suggestions: list[str], rejected: list[str], tags: list[str], hints: str = "") -> str:
    hint_block = f"\n\nHinweise des Nutzers zum Einsortieren (gehen vor):\n{hints.strip()}" if hints.strip() else ""
    return f"""Du sortierst Notizen, die sich der Nutzer selbst geschickt hat („Notiz an mich“), in seine Ablage ein.
Du bekommst je Notiz ein JSON-Objekt mit id, text und gegebenenfalls files (Anhänge, bei PDFs mit Textanfang),
link (Vorschau der verlinkten Seite: Seite – Titel – Beschreibung) und page (Textanfang der verlinkten
Seite); ein Bild direkt danach ist das Foto bzw. die erste PDF-Seite dieser Notiz. Gib für jede Notiz
genau einen Eintrag mit derselben id zurück.
Lies den Inhalt wirklich: Worum geht es in dem Buch, dem Artikel, dem Video, auf dem Foto? Was der Nutzer
selbst dazuschreibt, ist der wichtigste Hinweis und geht vor. Fotos, Screenshots und PDFs ohne Text nach
ihrem Inhalt einordnen (Quittung, Rezept, Buchcover, Poster, Ticket …).

- **category:** genau eine der Kategorien unten, in exakt dieser Schreibweise. Entscheide nach dem Inhalt,
  nicht nach der Form: ein Link zu einem Rezept ist ein Rezept, wenn es diese Kategorie gibt.
- **suggestion:** nur wenn keine Kategorie wirklich passt und die Notiz zu einer Art von Inhalt gehört, die
  wiederkommen dürfte – dann ein kurzer neuer Kategoriename im Stil der vorhandenen (ein bis zwei Wörter).
  category ist trotzdem die nächstliegende vorhandene. Offene Vorschläge wiederverwenden statt Varianten
  zu erfinden. Im Zweifel kein Vorschlag (null).
- **title:** eine kurze Überschrift (höchstens 60 Zeichen), wenn die Notiz länger als etwa 100 Zeichen
  ist oder vor allem aus einem Foto, einer Datei oder einem Link ohne Vorschau besteht (dann: worum es auf
  der Seite geht, soweit aus URL und Text erkennbar); sonst null. Links mit Vorschau brauchen keine.
  Nichts erfinden.
- **tags:** ein bis fünf Schlagwörter in Kleinbuchstaben ohne #, die das **Thema** benennen – worum es
  inhaltlich geht (z. B. „psychedelika“, „robotik“, „sydney“, „techno“), dazu gern Personen, Orte, Projekte.
  Keine Tags für die Form oder die Kategorie („link“, „webseite“, „buch“, „foto“, „notiz“): die sind schon
  bekannt. Notizen zum selben Thema sollen denselben Tag tragen – deshalb zuerst prüfen, ob ein
  vorhandener Tag das Thema trifft, und sonst einen allgemeinen, wiederverwendbaren neuen wählen statt
  einer Variante. Lieber ein treffender Tag als drei vage; ist kein Thema erkennbar, eine leere Liste.

Kategorien: {", ".join(categories)}
Offene Vorschläge: {", ".join(suggestions) or "(keine)"}
Nicht mehr vorschlagen: {", ".join(rejected) or "(keine)"}
Vorhandene Tags: {", ".join(tags[:120]) or "(keine)"}{hint_block}"""


def classify_schema(categories: list[str], strict: bool) -> dict:
    """Wie task_schema: strict mit null-Typen für Structured Outputs, sonst nur das Nötigste als Pflicht."""
    optional = {
        "suggestion": ({"type": "string"}, "Neue Kategorie, nur wenn keine passt"),
        "title": ({"type": "string"}, "Kurze Überschrift für lange Notizen und Links"),
    }
    props: dict = {
        "id": {"type": "integer"},
        "category": {"type": "string", "enum": categories},
        "tags": {"type": "array", "items": {"type": "string"}, "description": "Bis zu fünf Schlagwörter zum Thema"},
    }
    for name, (schema, desc) in optional.items():
        props[name] = {"anyOf": [schema, {"type": "null"}], "description": desc} if strict else {**schema, "description": desc}
    item = {"type": "object", "properties": props, "required": list(props) if strict else ["id", "category"],
            "additionalProperties": False}
    return {"type": "object", "properties": {"drops": {"type": "array", "items": item}},
            "required": ["drops"], "additionalProperties": False}


def clean_classification(raw: dict, categories: list[str], ids: set[int]) -> dict | None:
    if not isinstance(raw, dict) or raw.get("id") not in ids:
        return None
    by_lower = {c.lower(): c for c in categories}
    out: dict = {"id": raw["id"], "category": by_lower.get(str(raw.get("category") or "").strip().lower())}
    suggestion = str(raw.get("suggestion") or "").strip()[:40]
    # Ein „Vorschlag“, den es schon gibt, ist keiner
    if suggestion and suggestion.lower() not in by_lower:
        out["suggestion"] = suggestion
    if isinstance(raw.get("title"), str) and raw["title"].strip():
        out["title"] = raw["title"].strip()[:80]
    if isinstance(raw.get("tags"), list):
        out["tags"] = [str(t).strip().lstrip("#").lower() for t in raw["tags"] if isinstance(t, str) and t.strip()][:5]
    return out


# --- Kontakte: Angaben aus dem Wissen vorschlagen, Dubletten erkennen ------------

CONTACT_FIELDS = {  # was sich aus den Einträgen ablesen lässt
    "nickname": "Spitzname", "company": "Firma oder Arbeitgeber", "job_title": "Beruf oder Position",
    "relation": "Beziehung zum Nutzer in einem Wort (Freundin, Kollege, Bruder …)", "how_met": "Woher man sich kennt",
    "city": "Wohnort (nur die Stadt)", "birthday": "Geburtstag als YYYY-MM-DD, ohne bekanntes Jahr als --MM-DD",
}
CONTACT_NOTES_LIMIT = 40  # so viele Einträge gehen höchstens mit, die neuesten zuerst


def contact_suggest_prompt(tags: list[str], relations: list[str]) -> str:
    return f"""Du hilfst dem Nutzer, sein Adressbuch zu pflegen. Du bekommst einen Kontakt als JSON: die festen Angaben
(fields) und alles, was der Nutzer über die Person festgehalten hat (notes, neueste zuerst, mit Datum).
Schlage vor, was sich aus den Einträgen sicher ablesen lässt – nichts raten, nichts aus dem Namen folgern.

- **fields:** Angaben, die in den Einträgen stehen, aber in den festen Angaben fehlen oder überholt sind
  (z. B. „zieht nach Berlin“ → city Berlin, „arbeitet jetzt bei X“ → company X). Je Vorschlag field, value
  und why: die Stelle aus den Einträgen, auf die er sich stützt, kurz und wörtlich. Bei Widersprüchen gilt
  der neuere Eintrag. Was schon so dasteht, nicht noch einmal vorschlagen. Zukunftspläne („will vielleicht …“)
  sind keine Tatsachen.
- **tags:** bis zu vier Schlagwörter in Kleinbuchstaben ohne #, die die Person einordnen: Lebensbereich
  (familie, studium, arbeit, verein …), gemeinsame Themen oder Gruppen. Zuerst vorhandene Tags verwenden;
  neue nur, wenn sie für mehrere Kontakte taugen. Keine Tags, die nur für diese eine Person gelten, und
  keine, die der Kontakt schon hat. Ist nichts erkennbar, eine leere Liste.

Vorhandene Tags: {", ".join(tags[:120]) or "(keine)"}
Bisher verwendete Beziehungen: {", ".join(relations[:40]) or "(keine)"}"""


def contact_suggest_schema(strict: bool) -> dict:
    field = {"type": "object", "additionalProperties": False, "required": ["field", "value", "why"], "properties": {
        "field": {"type": "string", "enum": list(CONTACT_FIELDS), "description": "; ".join(f"{k}: {v}" for k, v in CONTACT_FIELDS.items())},
        "value": {"type": "string"},
        "why": {"type": "string", "description": "Die Stelle aus den Einträgen, kurz und wörtlich"},
    }}
    return {"type": "object", "additionalProperties": False, "required": ["fields", "tags"], "properties": {
        "fields": {"type": "array", "items": field},
        "tags": {"type": "array", "items": {"type": "string"}},
    }}


def same_people_prompt() -> str:
    return """Du räumst das Adressbuch des Nutzers auf. Du bekommst eine Liste von Kontakten als JSON, je Kontakt id, name
und, soweit vorhanden, nickname, company und city. Finde Kontakte, die sehr wahrscheinlich dieselbe Person
oder dieselbe Firma sind, obwohl sie unterschiedlich geschrieben sind: Spitz- und Kurzformen („Basti Meier“ und
„Sebastian Meier“), abgekürzte Nachnamen („Lea B.“ und „Lea Brandt“, wenn es nur eine passende Lea gibt),
Zusätze wie „neu“, „Handy“, „Arbeit“ oder „2“, Titel, vertauschte oder zusammengeschriebene Namensteile,
Firmennamen mit und ohne Rechtsform.

Sei streng: Gleicher Vorname allein reicht nicht, gleicher Nachname allein auch nicht (das sind oft
Verwandte). Wenn zu einer Kurzform mehrere Kontakte passen, ist es keine Gruppe. Im Zweifel weglassen.
Je Gruppe ids (mindestens zwei) und reason: ein kurzer Satz, warum das dieselbe Person sein dürfte."""


def same_people_schema(strict: bool) -> dict:
    group = {"type": "object", "additionalProperties": False, "required": ["ids", "reason"], "properties": {
        "ids": {"type": "array", "items": {"type": "integer"}}, "reason": {"type": "string"}}}
    return {"type": "object", "additionalProperties": False, "required": ["groups"],
            "properties": {"groups": {"type": "array", "items": group}}}


# --- Konfiguration -------------------------------------------------------------


@dataclass
class Config:
    provider: str
    base_url: str
    model: str
    api_key: str | None


def check_base_url(url: str) -> str:
    url = url.strip().rstrip("/")
    parsed = urlparse(url)
    local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
    if parsed.scheme != "https" and not (parsed.scheme == "http" and local) or not parsed.hostname:
        raise AgentError("Der Endpunkt muss eine https://-Adresse sein.")
    return url


class Agent:
    def __init__(self, store: Store, secret: str, tz: ZoneInfo):
        self.store = store
        self.tz = tz
        # Der API-Key liegt verschlüsselt in der Datenbank; der Schlüssel hängt am Zugangs-Key der App
        self.fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"todo-agent-key:" + secret.encode()).digest()))

    def config(self) -> Config:
        provider = self.store.get_setting("agent_provider") or "anthropic"
        provider = provider if provider in PROVIDERS else "anthropic"
        key = None
        if token := self.store.get_setting("agent_key"):
            try:
                key = self.fernet.decrypt(token.encode()).decode()
            except InvalidToken:  # Zugangs-Key wurde geändert
                key = None
        return Config(
            provider=provider,
            base_url=self.store.get_setting("agent_base_url") or PROVIDERS[provider]["base_url"],
            model=self.store.get_setting("agent_model") or PROVIDERS[provider]["model"],
            api_key=key,
        )

    def public_config(self) -> dict:
        """Was die Oberfläche sehen darf – der Key selbst nie, nur seine letzten Zeichen."""
        cfg = self.config()
        return {
            "provider": cfg.provider, "base_url": cfg.base_url, "model": cfg.model,
            "has_key": bool(cfg.api_key), "key_hint": cfg.api_key[-4:] if cfg.api_key else None,
            "ready": bool(cfg.api_key and cfg.model),
            "providers": {k: {"label": v["label"], "base_url": v["base_url"], "model": v["model"]} for k, v in PROVIDERS.items()},
        }

    def save(self, provider: str, base_url: str, model: str, api_key: str | None, clear_key: bool) -> dict:
        if provider not in PROVIDERS:
            raise AgentError("Unbekannter Anbieter.")
        current = self.config()
        base_url = check_base_url(base_url) if provider == "custom" else PROVIDERS[provider]["base_url"]
        self.store.set_setting("agent_provider", provider)
        self.store.set_setting("agent_base_url", base_url)
        self.store.set_setting("agent_model", model.strip())
        moved = provider != current.provider or base_url != current.base_url
        if clear_key or (moved and not api_key):
            # Ein Key gehört zu genau einem Endpunkt – sonst ließe er sich an einen fremden Server schicken
            self.store.set_setting("agent_key", "")
        if api_key:
            self.store.set_setting("agent_key", self.fernet.encrypt(api_key.strip().encode()).decode())
        return self.public_config()

    def draft(self, provider: str, base_url: str | None, api_key: str | None) -> Config:
        """Konfiguration zum Ausprobieren vor dem Speichern; fehlt der Key, gilt der gespeicherte."""
        if provider not in PROVIDERS:
            raise AgentError("Unbekannter Anbieter.")
        current = self.config()
        url = check_base_url(base_url or "") if provider == "custom" else PROVIDERS[provider]["base_url"]
        # Den gespeicherten Key nur an denselben Endpunkt schicken
        key = api_key or (current.api_key if (current.provider, current.base_url) == (provider, url) else None)
        if not key and provider != "custom":
            raise AgentError("Bitte zuerst einen API-Key eintragen.")
        return Config(provider, url, current.model, key)

    # --- Aufrufe --------------------------------------------------------------

    async def models(self, cfg: Config) -> list[str]:
        if cfg.provider == "anthropic":
            client = self._anthropic(cfg)
            try:
                return [m.id async for m in client.models.list()]
            except _sdk().APIError as e:
                raise AgentError(_anthropic_message(e, cfg.model)) from e
        async with httpx.AsyncClient(timeout=20) as http:
            res = await _send(http.get(f"{cfg.base_url}/models", headers=_openai_headers(cfg)))
        _raise_for(res, cfg.model)
        data = res.json().get("data") or res.json().get("models") or []
        return sorted({str(m.get("id") or m.get("name", "")).removeprefix("models/") for m in data if isinstance(m, dict)} - {""})

    def ready(self) -> bool:
        cfg = self.config()
        return bool((cfg.api_key or cfg.provider == "custom") and cfg.model)

    def _ready_config(self) -> Config:
        cfg = self.config()
        if not cfg.api_key and cfg.provider != "custom":
            raise AgentError("Kein API-Key hinterlegt – unter Einstellungen → KI-Assistent einrichten.")
        if not cfg.model:
            raise AgentError("Kein Modell gewählt – unter Einstellungen → KI-Assistent einrichten.")
        return cfg

    async def _call(self, system: str, content: str | list[dict], tool: Tool) -> dict:
        """content: Text oder Bausteine {"type": "text", "text"} bzw. {"type": "image", "data": base64-JPEG}."""
        cfg = self._ready_config()
        return await (self._run_anthropic(cfg, system, content, tool) if cfg.provider == "anthropic"
                      else self._run_openai(cfg, system, content, tool))

    async def run(self, text: str, project: str | None = None) -> tuple[str, list[dict]]:
        """project: Projekt, das gerade in der Oberfläche gewählt ist – Vorgabe für die neuen Aufgaben."""
        result = await self._call(system_prompt(self.store, datetime.now(self.tz), project), text, TASKS_TOOL)
        quest_ids = {q["id"] for q in self.store.quests()}
        tasks = [t for t in (clean_task(raw, quest_ids) for raw in (result.get("tasks") or [])[:MAX_TASKS]) if t]
        if not tasks:
            raise AgentError(str(result.get("reply") or "Das Modell hat keine Aufgabe erkannt. Beschreib sie etwas genauer."))
        for t in tasks:
            if project and not t.get("project"):
                t["project"] = project
        return str(result.get("reply") or ""), tasks

    async def classify(self, drops: list[dict], categories: list[str], rejected: list[str], hints: str = "") -> list[dict]:
        """Ordnet Notizen aus der Ablage Kategorien zu; liefert je Notiz id, category, suggestion, title, tags."""
        system = classify_prompt(categories, self.store.drop_suggestions(), rejected, self.store.drop_tags(), hints)
        tool = Tool("sort_drops", "Ordnet die Notizen Kategorien zu.", lambda strict: classify_schema(categories, strict))
        blocks: list[dict] = []
        for d in drops:
            item = {"id": d["id"], "text": d["text"][:DROP_TEXT_LIMIT], **{k: d[k] for k in ("files", "link", "page") if d.get(k)}}
            blocks.append({"type": "text", "text": json.dumps(item, ensure_ascii=False)})
            if d.get("image"):
                blocks.append({"type": "image", "data": d["image"]})
        try:
            result = await self._call(system, blocks, tool)
        except AgentError:
            if not any(b["type"] == "image" for b in blocks):
                raise
            # Nicht jedes Modell versteht Bilder – dann nach Text und Dateinamen
            result = await self._call(system, [b for b in blocks if b["type"] == "text"], tool)
        ids = {d["id"] for d in drops}
        return [c for c in (clean_classification(raw, categories, ids) for raw in result.get("drops") or []) if c]

    async def suggest_contact(self, contact: dict, tags: list[str], relations: list[str]) -> dict:
        """Liest die Einträge zu einer Person und schlägt feste Angaben und Tags vor – roh, geprüft wird beim Aufrufer."""
        fields = {k: contact[k] for k in ("name", *CONTACT_FIELDS, "tags") if contact.get(k)}
        notes = [{"date": n["noted_at"][:10], "text": n["text"][:DROP_TEXT_LIMIT]} for n in contact["notes"][:CONTACT_NOTES_LIMIT]]
        tool = Tool("suggest_contact", "Schlägt Angaben und Tags für den Kontakt vor.", contact_suggest_schema)
        content = json.dumps({"fields": fields, "notes": notes}, ensure_ascii=False)
        return await self._call(contact_suggest_prompt(tags, relations), content, tool)

    async def same_people(self, rows: list[dict]) -> list[dict]:
        """Sucht unter den Kontakten (nur Name, Spitzname, Firma, Ort – keine Nummern) nach derselben Person."""
        items = [{"id": c["id"], "name": c["name"], **{k: c[k] for k in ("nickname", "company", "city") if c.get(k)}} for c in rows]
        tool = Tool("same_people", "Nennt Kontakte, die dieselbe Person sind.", same_people_schema)
        result = await self._call(same_people_prompt(), json.dumps(items, ensure_ascii=False), tool)
        return [g for g in result.get("groups") or [] if isinstance(g, dict)]

    def _anthropic(self, cfg: Config) -> "anthropic.AsyncAnthropic":
        return _sdk().AsyncAnthropic(api_key=cfg.api_key, base_url=cfg.base_url, timeout=TIMEOUT, max_retries=1)

    async def _run_anthropic(self, cfg: Config, system: str, content: str | list[dict], tool: Tool) -> dict:
        client = self._anthropic(cfg)
        if isinstance(content, list):
            content = [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b["data"]}}
                       if b["type"] == "image" else b for b in content]
        request = {"model": cfg.model, "max_tokens": 16000, "system": system,
                   "messages": [{"role": "user", "content": content}]}
        output_config: dict = {}
        if EFFORT.match(cfg.model):
            output_config["effort"] = "low"  # einfache Extraktion: schnell und günstig
        if STRUCTURED.match(cfg.model):
            output_config["format"] = {"type": "json_schema", "schema": tool.schema(True)}
        else:  # ältere Modelle: ein Werkzeug, dessen Aufruf erzwungen wird
            request["tools"] = [{"name": tool.name, "description": tool.description, "input_schema": tool.schema(False)}]
            request["tool_choice"] = {"type": "tool", "name": tool.name}
        if output_config:
            request["output_config"] = output_config
        try:
            if FALLBACKS.match(cfg.model):
                message = await client.beta.messages.create(
                    **request, betas=["server-side-fallback-2026-07-01"], fallbacks="default")
            else:
                message = await client.messages.create(**request)
        except _sdk().APIError as e:
            raise AgentError(_anthropic_message(e, cfg.model)) from e
        if message.stop_reason == "refusal":
            raise AgentError("Das Modell hat die Anfrage abgelehnt.")
        if message.stop_reason == "max_tokens":
            raise AgentError("Die Antwort war zu lang. Bitte weniger auf einmal.")
        for block in message.content:
            if block.type == "tool_use" and block.name == tool.name:
                return block.input if isinstance(block.input, dict) else {}
            if block.type == "text":
                return _json_object(block.text)
        raise AgentError("Das Modell hat kein Ergebnis geliefert.")

    async def _run_openai(self, cfg: Config, system: str, content: str | list[dict], tool: Tool) -> dict:
        if isinstance(content, list):
            content = [{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b['data']}"}}
                       if b["type"] == "image" else b for b in content]
        body = {
            "model": cfg.model,
            "messages": [{"role": "system", "content": system + f"\n\nRufe dafür das Werkzeug {tool.name} auf."},
                         {"role": "user", "content": content}],
            "tools": [{"type": "function", "function": {
                "name": tool.name, "description": tool.description, "parameters": tool.schema(False)}}],
            "tool_choice": "required",
        }
        async with httpx.AsyncClient(timeout=TIMEOUT) as http:
            res = await _send(http.post(f"{cfg.base_url}/chat/completions", json=body, headers=_openai_headers(cfg)))
            if res.status_code == 400:  # nicht jeder Anbieter kennt "required"
                body["tool_choice"] = "auto"
                res = await _send(http.post(f"{cfg.base_url}/chat/completions", json=body, headers=_openai_headers(cfg)))
        _raise_for(res, cfg.model)
        try:
            message = res.json()["choices"][0]["message"]
        except (KeyError, IndexError, TypeError, ValueError):
            raise AgentError("Unerwartete Antwort vom Anbieter.")
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            if fn.get("name") == tool.name:
                args = fn.get("arguments")
                return args if isinstance(args, dict) else _json_object(args or "")
        return _json_object(message.get("content") or "")


def _json_object(text: str) -> dict:
    """JSON aus einer Textantwort holen, auch wenn das Modell es in Fließtext oder ```json verpackt."""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise AgentError("Das Modell hat kein Ergebnis geliefert.")
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        raise AgentError("Die Antwort des Modells war kein gültiges JSON.")
    return data if isinstance(data, dict) else {}


def _openai_headers(cfg: Config) -> dict:
    headers = {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
    if cfg.provider == "openrouter":
        headers["X-Title"] = "Aufgaben"
    return headers


async def _send(request) -> httpx.Response:
    try:
        return await request
    except httpx.TimeoutException:
        raise AgentError("Der Anbieter hat nicht rechtzeitig geantwortet.")
    except httpx.HTTPError:
        raise AgentError("Keine Verbindung zum Anbieter.")


def _raise_for(res: httpx.Response, model: str) -> None:
    if res.is_success:
        return
    try:
        err = res.json()
        err = err[0] if isinstance(err, list) and err else err  # Gemini antwortet mit einer Liste
        inner = err.get("error") if isinstance(err, dict) else None
        detail = inner.get("message") if isinstance(inner, dict) else inner
    except ValueError:
        detail = None
    messages = {401: "Der API-Key ist ungültig.", 403: "Der API-Key hat keine Berechtigung dafür.",
                404: f"Modell oder Endpunkt nicht gefunden ({model or 'kein Modell'}).",
                429: "Rate-Limit oder Guthaben erreicht – kurz warten oder Guthaben prüfen."}
    if res.status_code in messages:
        raise AgentError(messages[res.status_code])
    if res.status_code >= 500:
        raise AgentError("Der Anbieter hat gerade Probleme. Bitte gleich noch einmal versuchen.")
    raise AgentError(f"Anfrage abgelehnt: {detail or res.status_code}")


def _anthropic_message(e: "anthropic.APIError", model: str) -> str:
    anthropic = _sdk()
    # Vom Spezifischen zum Allgemeinen
    if isinstance(e, anthropic.AuthenticationError):
        return "Der API-Key ist ungültig."
    if isinstance(e, anthropic.PermissionDeniedError):
        return "Der API-Key hat keine Berechtigung dafür."
    if isinstance(e, anthropic.NotFoundError):
        return f"Modell nicht gefunden ({model})."
    if isinstance(e, anthropic.RateLimitError):
        return "Rate-Limit oder Guthaben erreicht – kurz warten oder Guthaben prüfen."
    if isinstance(e, anthropic.APIStatusError):
        return "Der Anbieter hat gerade Probleme." if e.status_code >= 500 else f"Anfrage abgelehnt: {e.message}"
    if isinstance(e, anthropic.APITimeoutError):
        return "Der Anbieter hat nicht rechtzeitig geantwortet."
    return "Keine Verbindung zum Anbieter."


# --- Skill für Claude-Apps --------------------------------------------------------

SKILL_NAME = "aufgaben-anlegen"


def skill_markdown() -> str:
    return f"""---
name: {SKILL_NAME}
description: Legt Aufgaben in der persönlichen Aufgabenliste an (todo-Connector), wenn der Nutzer etwas beschreibt, das erledigt werden soll – z. B. „schreib auf“, „erinnere mich“, „pack das auf meine Liste“, „plan mir … ein“, „ich muss noch …“. Füllt Titel, Beschreibung, Frist, geplanten Tag, Priorität, Projekt, Tags und Quest sinnvoll aus.
---

# Aufgaben anlegen

Voraussetzung ist der todo-Connector (MCP) mit den Tools `overview`, `list_projects`, `list_quests`
und `add_task`.

## Ablauf

1. Datum klären: `overview` aufrufen, falls das heutige Datum nicht bekannt ist.
2. Kontext holen: `list_projects` (Projekte und Tags) und `list_quests` (aktive Ziele), damit
   vorhandene Namen wiederverwendet und Aufgaben passenden Quests zugeordnet werden.
3. Je Aufgabe einmal `add_task` aufrufen.
4. Kurz bestätigen: ein Satz mit Titel und den wichtigsten Feldern (Frist, Tag, Quest). Nicht die
   ganze Beschreibung wiederholen.

Ist eine Beschreibung so unklar, dass kein sinnvoller Titel möglich ist, kurz nachfragen statt raten.

{GUIDANCE}

{EXAMPLES}
"""


def skill_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{SKILL_NAME}/SKILL.md", skill_markdown())
    return buf.getvalue()
