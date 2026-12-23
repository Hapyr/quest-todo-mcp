"""Kontakte: Wissen über Menschen, die ich kenne.

Ein Kontakt hat feste Angaben (Name, Telefon, E-Mail, Geburtstag, Wohnort, Firma, Beziehung, Profile …)
und beliebig viele Einträge mit Datum und Uhrzeit – alles, was sich nicht in ein Feld pressen lässt.
Hier liegen die Prüfregeln für beide, der Import aus vCard-Dateien (.vcf, Versionen 2.1 bis 4.0) und das
Zusammenführen beim erneuten Import, damit ein aktuelles Adressbuch keine Doppelten erzeugt.
"""

import quopri
import re
import unicodedata
from datetime import date, datetime
from urllib.parse import urlparse

from .db import Store

# Feste Angaben als Text: Feld → Höchstlänge
TEXT_FIELDS = {
    "first_name": 80, "last_name": 80, "nickname": 80, "company": 120, "job_title": 120, "relation": 80,
    "how_met": 300, "city": 80, "address": 400, "website": 300, "linkedin": 300, "instagram": 300,
}
NAME_FIELDS = ("first_name", "last_name")  # NOT NULL in der Datenbank: leer statt NULL
ENTRY_FIELDS = ("phones", "emails", "links")
MAX_ENTRIES = 12
MAX_NOTE = 5000
MAX_IMPORT = 5000  # Kontakte je Datei
IMPORT_PATH = "/api/contacts/import"

LABELS = {"phones": ("Mobil", "Privat", "Arbeit", "Fax", "Sonstige"), "emails": ("Privat", "Arbeit", "Sonstige")}


class ContactError(ValueError):
    """Eingabe passt nicht; der Text geht an den Nutzer bzw. an Claude."""


# --- Prüfregeln -----------------------------------------------------------------


def instagram_name(value: str) -> str:
    """Aus @name oder der Profiladresse wird der bloße Name; alles andere bleibt, wie es ist."""
    m = re.fullmatch(r"(?:https?://)?(?:www\.)?instagram\.com/@?([\w.]+)/?(?:\?.*)?", value, re.IGNORECASE)
    return m[1] if m else value.lstrip("@")


def clean_text(key: str, value: str) -> str | None:
    value = re.sub(r"[ \t]+", " ", value).strip()
    if key != "address":
        value = value.replace("\n", " ")
    if len(value) > TEXT_FIELDS[key]:
        raise ContactError(f"{key} ist zu lang (höchstens {TEXT_FIELDS[key]} Zeichen)")
    if key == "instagram":
        value = instagram_name(value)
    return value or ("" if key in NAME_FIELDS else None)


def clean_entries(key: str, value) -> list[dict]:
    """Telefonnummern, E-Mail-Adressen, weitere Profile: [{"label": …, "value": …}]; ein bloßer Text ist ein Wert."""
    if not isinstance(value, list):
        raise ContactError(f"{key} muss eine Liste sein")
    out: list[dict] = []
    for item in value:
        if isinstance(item, str):
            item = {"value": item}
        if not isinstance(item, dict) or not isinstance(item.get("value"), str) or not isinstance(item.get("label") or "", str):
            raise ContactError(f'{key}: Einträge in der Form {{"label": "…", "value": "…"}}')
        entry = {"label": (item.get("label") or "").strip()[:40], "value": item["value"].strip()[:300]}
        if key == "emails" and entry["value"] and not re.fullmatch(r"[^@\s]+@[^@\s]+", entry["value"]):
            raise ContactError(f"'{entry['value']}' ist keine E-Mail-Adresse")
        if key == "links" and entry["value"] and not entry["label"]:
            entry["label"] = site_label(entry["value"])
        if entry["value"] and not any(same_entry(key, entry["value"], o["value"]) for o in out):
            out.append(entry)
    if len(out) > MAX_ENTRIES:
        raise ContactError(f"{key}: höchstens {MAX_ENTRIES} Einträge")
    return out


def check_birthday(value: str) -> str | None:
    """Geburtstag als YYYY-MM-DD, ohne bekanntes Jahr als --MM-DD. Versteht auch 12.05.1990 und 12.05."""
    value = value.strip()
    if not value:
        return None
    m = (re.fullmatch(r"(?P<y>\d{4})-(?P<m>\d{1,2})-(?P<d>\d{1,2})", value)
         or re.fullmatch(r"(?P<d>\d{1,2})\.\s*(?P<m>\d{1,2})\.?\s*(?P<y>\d{4})?", value)
         or re.fullmatch(r"--(?P<m>\d{2})-?(?P<d>\d{2})", value))
    try:
        if not m:
            raise ValueError
        year = int(m.groupdict().get("y") or 0)
        day = date(year or 2000, int(m["m"]), int(m["d"]))  # 2000 ist ein Schaltjahr: 29.02. ohne Jahr geht
    except ValueError:
        raise ContactError(f"Den Geburtstag '{value}' gibt es nicht. Erwartet wird TT.MM.JJJJ oder YYYY-MM-DD, ohne Jahr TT.MM. oder --MM-DD.") from None
    if year and not 1880 <= year <= date.today().year:
        raise ContactError(f"Ungültiges Geburtsjahr {year}")
    return day.isoformat() if year else f"--{day.month:02d}-{day.day:02d}"


def check_note(text: str) -> str:
    text = text.strip()
    if not text:
        raise ContactError("Der Eintrag darf nicht leer sein")
    if len(text) > MAX_NOTE:
        raise ContactError(f"Der Eintrag ist zu lang (höchstens {MAX_NOTE} Zeichen)")
    return text


def has_identity(c: dict) -> bool:
    """Ein Kontakt braucht etwas, woran man ihn erkennt."""
    return bool(c.get("first_name") or c.get("last_name") or c.get("nickname") or c.get("company") or c.get("emails") or c.get("phones"))


# --- Geburtstage ------------------------------------------------------------------


def birthday_parts(birthday: str | None) -> tuple[int | None, int, int] | None:
    if not birthday:
        return None
    if birthday.startswith("--"):
        return None, int(birthday[2:4]), int(birthday[5:7])
    y, m, d = birthday.split("-")
    return int(y), int(m), int(d)


def next_birthday(birthday: str | None, today: date) -> date | None:
    parts = birthday_parts(birthday)
    if parts is None:
        return None
    _, month, day = parts
    for year in (today.year, today.year + 1):
        try:
            nxt = date(year, month, day)
        except ValueError:  # 29. Februar in einem Jahr ohne Schalttag
            nxt = date(year, 3, 1)
        if nxt >= today:
            return nxt
    return None


def age(birthday: str | None, today: date) -> int | None:
    parts = birthday_parts(birthday)
    if parts is None or parts[0] is None:
        return None
    year, month, day = parts
    return today.year - year - ((today.month, today.day) < (month, day))


# --- Gleichheit: woran man dieselbe Person bzw. denselben Eintrag erkennt -------------


def norm_phone(value: str) -> str:
    """Nur Ziffern, deutsche Schreibweisen vereinheitlicht: 0171…, +49 171… und 0049171… sind dieselbe Nummer."""
    digits = re.sub(r"\D", "", value)
    if value.strip().startswith("+"):
        return digits
    if digits.startswith("00"):
        return digits[2:]
    return "49" + digits[1:] if digits.startswith("0") else digits


def norm_url(value: str) -> str:
    return re.sub(r"^(https?://)?(www\.)?", "", value.strip().lower()).rstrip("/")


def same_entry(key: str, a: str, b: str) -> bool:
    if key == "phones":
        return norm_phone(a) == norm_phone(b)
    return norm_url(a) == norm_url(b) if key == "links" else a.strip().lower() == b.strip().lower()


def name_key(c: dict) -> str:
    """Schlüssel für „dieselbe Person“: Vor- und Nachname, sonst Spitzname oder Firma – ohne Groß/Klein und Leerraum."""
    full = f"{c.get('first_name') or ''} {c.get('last_name') or ''}".strip() or c.get("nickname") or c.get("company") or ""
    return " ".join(full.casefold().split())


def site_label(url: str) -> str:
    """Bezeichnung eines Profils aus seiner Adresse: github.com/… → Github."""
    host = urlparse(url if "//" in url else "//" + url).hostname or ""
    parts = host.removeprefix("www.").split(".")
    return parts[-2].capitalize() if len(parts) >= 2 else ""


# --- vCard lesen -----------------------------------------------------------------

TEL_LABELS = {"cell": "Mobil", "iphone": "Mobil", "mobile": "Mobil", "home": "Privat", "work": "Arbeit", "fax": "Fax", "main": "Arbeit"}
MAIL_LABELS = {"home": "Privat", "work": "Arbeit"}
# Apple schreibt eingebaute Bezeichnungen als _$!<Mobile>!$_
APPLE_LABELS = {"mobile": "Mobil", "home": "Privat", "work": "Arbeit", "other": "Sonstige", "homepage": "Website", "main": "Arbeit",
                "homefax": "Fax", "workfax": "Fax", "school": "Schule"}
# Eigene Felder im Export: Was vCard nicht kennt, steht als X-TODO-… dabei. Andere Programme überlesen das.
SOURCES = ("app", "claude", "import")
OWN_FIELDS = {"X-TODO-RELATION": "relation", "X-TODO-HOW-MET": "how_met", "X-TODO-CITY": "city", "X-TODO-ADDRESS": "address"}
SYSTEM_GROUPS = {"mycontacts", "starred", "my contacts", "imported"}  # Gruppen, die das Adressbuch selbst vergibt
SOCIAL_HOSTS = {"linkedin": "linkedin.com/in/", "instagram": "instagram.com/"}


def decode_bytes(raw: bytes) -> str:
    """Datei als Text: UTF-8 (mit oder ohne BOM), UTF-16 mit BOM, sonst Latin-1."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _unfold(text: str) -> list[str]:
    """Umbrochene Zeilen zusammensetzen: Fortsetzungen beginnen mit Leerzeichen oder Tab; Quoted-Printable
    (vCard 2.1) bricht mit „=“ am Zeilenende um."""
    lines: list[list[str]] = []  # je Zeile ihre Teile; erst am Ende verbunden, sonst kostet ein langes Foto quadratisch Zeit
    soft = False
    head = ""
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if soft and lines:
            lines[-1][-1] = lines[-1][-1][:-1]
            lines[-1].append(line)
        elif line[:1] in (" ", "\t") and lines:
            lines[-1].append(line[1:])
        else:
            lines.append([line])
            head = ""
        if ":" not in head:  # der Kopf (Name und Parameter) steht fast immer im ersten Teil
            head = "".join(lines[-1])
            head = head.split(":", 1)[0].upper() + (":" if ":" in head else "")
        last = next((part for part in reversed(lines[-1]) if part), "")
        soft = "QUOTED-PRINTABLE" in head and last.endswith("=")
        if soft and not lines[-1][-1]:  # das „=“ steht in einem früheren Teil: zusammenziehen, damit es abgeschnitten wird
            lines[-1] = ["".join(lines[-1])]
    return ["".join(parts) for parts in lines]


def _split(value: str, sep: str, most: int = 0) -> list[str]:
    """An sep trennen, sofern kein Backslash davor steht; die Teile bleiben maskiert."""
    return re.split(rf"(?<!\\){re.escape(sep)}", value, maxsplit=most)


def _unescape(value: str) -> str:
    return re.sub(r"\\([nN,;:\\])", lambda m: "\n" if m[1] in "nN" else m[1], value).strip()


def _property(line: str) -> tuple[str, str, dict[str, list[str]], str] | None:
    """Zeile zerlegen in (Gruppe, NAME, Parameter, Wert). Parameter ohne Namen (2.1: TEL;CELL) zählen als TYPE."""
    head, sep, value = line.partition(":")
    if not sep:
        return None
    name, *raw_params = head.split(";")
    group, _, name = name.rpartition(".")
    params: dict[str, list[str]] = {}
    for p in raw_params:
        key, eq, val = p.partition("=")
        key, val = (key, val) if eq else ("TYPE", key)
        params.setdefault(key.upper(), []).extend(v.strip('"').lower() for v in val.split(","))
    if "quoted-printable" in params.get("ENCODING", []):
        charset = (params.get("CHARSET") or ["utf-8"])[0]
        data = quopri.decodestring(value.encode("latin-1", errors="replace"))
        try:
            value = data.decode(charset)
        except (UnicodeDecodeError, LookupError):
            value = data.decode("latin-1")
    return group.lower(), name.upper(), params, value


def _label(params: dict, group_label: str, known: dict[str, str]) -> str:
    for t in params.get("TYPE", []):
        if t in known:
            return known[t]
    return group_label


def _birthday(value: str, params: dict) -> str | None:
    value = value.strip().split("T")[0]
    m = re.fullmatch(r"(\d{4})-?(\d{2})-?(\d{2})", value)
    try:
        if m:
            year = int(m[1])
            if year in (1604, 1900, 1) or "X-APPLE-OMIT-YEAR" in params:  # Platzhalter für „Jahr unbekannt“
                return check_birthday(f"--{m[2]}-{m[3]}")
            return check_birthday(f"{m[1]}-{m[2]}-{m[3]}")
        return check_birthday(value)
    except ContactError:
        return None


def _social(c: dict, kind: str, value: str, label: str = "") -> None:
    """Profil einsortieren: LinkedIn und Instagram in ihre Felder, der Rest zu den weiteren Profilen."""
    value = value.strip()
    if not value:
        return
    low = value.lower()
    for field in ("linkedin", "instagram"):
        if kind == field or f"{field}.com" in low:
            if not value.startswith("http") and "/" not in value and field == "linkedin":
                value = "https://www." + SOCIAL_HOSTS[field] + value
            c.setdefault(field, instagram_name(value) if field == "instagram" else value)
            return
    c["links"].append({"label": label or (kind.capitalize() if kind else site_label(value)), "value": value})


def _card(lines: list[str]) -> dict | None:
    props = [p for p in map(_property, lines) if p]
    # Apple hängt eigene Bezeichnungen als itemN.X-ABLabel an die Gruppe des Eintrags
    group_labels = {}
    for group, name, _, value in props:
        if name == "X-ABLABEL" and group:
            label = _unescape(value)
            m = re.fullmatch(r"_\$!<(.+)>!\$_", label)
            group_labels[group] = APPLE_LABELS.get(m[1].lower(), m[1]) if m else label
    c: dict = {"phones": [], "emails": [], "links": [], "tags": [], "notes": []}
    fn, addresses, urls = "", [], []
    own = any(name.startswith("X-TODO-") for _, name, _, _ in props)  # aus dem eigenen Export
    exact: dict = {}  # was der eigene Export wörtlich mitgibt, gilt vor dem, was sich aus ADR ableiten lässt
    for group, name, params, value in props:
        label = group_labels.get(group, "")
        if name == "FN":
            fn = _unescape(value)
        elif name == "N":
            family, given, additional, *_ = [*map(_unescape, _split(value, ";")), "", "", ""]
            c["last_name"], c["first_name"] = family, " ".join(x for x in (given, additional) if x)
        elif name == "NICKNAME":
            c.setdefault("nickname", _unescape(value))
        elif name == "ORG":
            c.setdefault("company", _unescape(_split(value, ";")[0]))
        elif name in ("TITLE", "ROLE"):
            c.setdefault("job_title", _unescape(value))
        elif name == "TEL":
            number = re.sub(r"^tel:", "", _unescape(value), flags=re.IGNORECASE)
            c["phones"].append({"label": _label(params, label, TEL_LABELS), "value": number})
        elif name == "EMAIL":
            c["emails"].append({"label": _label(params, label, MAIL_LABELS), "value": re.sub(r"^mailto:", "", _unescape(value), flags=re.IGNORECASE)})
        elif name == "BDAY":
            if day := _birthday(value, params):
                c.setdefault("birthday", day)
        elif name == "ADR":
            parts = [*map(_unescape, _split(value, ";")), "", "", "", "", "", "", ""]
            _, extended, street, city, region, postal, country = parts[:7]
            text = "\n".join(x for x in (street, extended, f"{postal} {city}".strip(), region, country) if x)
            if text:
                addresses.append(text)
                if city:
                    c.setdefault("city", city)
        elif name == "URL":
            urls.append(_unescape(value))
        elif name == "X-SOCIALPROFILE":
            kind = (params.get("TYPE") or [""])[0]
            user = (params.get("X-USER") or [""])[0]
            url = _unescape(value)
            _social(c, kind, user if url.startswith("x-apple:") or not url else url, label)
        elif name == "NOTE":
            if (text := _unescape(value)) and not own:  # im eigenen Export ist NOTE nur die lesbare Fassung der Einträge
                c["notes"].append({"text": text[:MAX_NOTE]})
        elif name == "X-TODO-NOTE":
            when, source, text = [*_split(value, ";", 2), "", ""][:3]
            if text := _unescape(text):
                note = {"text": text[:MAX_NOTE]}
                try:
                    if datetime.fromisoformat(when).tzinfo:
                        note["noted_at"] = when
                except ValueError:
                    pass
                if source in SOURCES:
                    note["source"] = source
                c["notes"].append(note)
        elif name in OWN_FIELDS:
            exact[OWN_FIELDS[name]] = _unescape(value)
        elif name == "X-TODO-FAVORITE":
            c["favorite"] = int(value.strip() == "1")
        elif name == "X-TODO-SOURCE" and value.strip() in SOURCES:
            c["source"] = value.strip()
        elif name == "CATEGORIES":
            for tag in map(_unescape, _split(value, ",")):
                if tag.lower() == "starred":
                    c["favorite"] = 1
                elif tag and tag.lower() not in SYSTEM_GROUPS and tag not in c["tags"]:
                    c["tags"].append(tag)
    for url in urls:
        if any(f"{field}.com" in url.lower() for field in ("linkedin", "instagram")):
            _social(c, "", url)
        elif "website" not in c:
            c["website"] = url
        else:
            c["links"].append({"label": site_label(url), "value": url})
    if addresses:
        c["address"] = "\n\n".join(dict.fromkeys(addresses))
    if own:
        c.pop("city", None)
        c.pop("address", None)
        c.update({k: v for k, v in exact.items() if v})
    if not (c.get("first_name") or c.get("last_name")) and fn and fn != c.get("company") and not own:
        # Ohne strukturierten Namen: das letzte Wort ist der Nachname
        first, _, last = fn.rpartition(" ")
        c["first_name"], c["last_name"] = (first, last) if first else (fn, "")
    return _tidy(c)


def _tidy(c: dict) -> dict | None:
    """Werte auf die Regeln der App bringen; was nicht passt, wird gekürzt oder ausgelassen statt den Import zu stoppen."""
    out: dict = {}
    for key in TEXT_FIELDS:
        if c.get(key):
            out[key] = clean_text(key, c[key][: TEXT_FIELDS[key]])
    for key in ENTRY_FIELDS:
        entries = []
        for e in c[key]:
            try:
                entries += clean_entries(key, [e])
            except ContactError:
                continue
        merged = []
        for e in entries:
            if not any(same_entry(key, e["value"], o["value"]) for o in merged):
                merged.append(e)
        out[key] = merged[:MAX_ENTRIES]
    out["tags"] = c["tags"][:20]
    out["notes"] = c["notes"]
    for key in ("birthday", "favorite", "source"):
        if c.get(key):
            out[key] = c[key]
    for key in NAME_FIELDS:
        out.setdefault(key, "")
    return out if has_identity(out) else None


def parse_vcards(text: str) -> list[dict]:
    """Alle Karten einer .vcf-Datei als Kontakte. Fotos und unbekannte Felder werden übergangen."""
    cards, current = [], None
    for line in _unfold(text):
        upper = line.strip().upper()
        if upper == "BEGIN:VCARD":
            current = []
        elif upper == "END:VCARD":
            if current is not None and (card := _card(current)):
                cards.append(card)
            current = None
        elif current is not None and line.strip():
            current.append(line)
    return cards


# --- Import: neu anlegen oder zusammenführen ------------------------------------------


def _merge(target: dict, extra: dict) -> dict:
    """Was extra mehr weiß als target: leere Felder füllen, Nummern, Adressen, Profile und Tags ergänzen.
    Vorhandene Angaben bleiben – was in der App steht, gewinnt gegen den Import."""
    changes: dict = {}
    for key in (*TEXT_FIELDS, "birthday"):
        if key not in NAME_FIELDS and extra.get(key) and not target.get(key):
            changes[key] = extra[key]
    # Vor- und Nachname nur zusammen übernehmen. Stückweise aufgefüllt würde aus „Max Müller“ (alles im Vornamen)
    # und „Max“ + „Müller“ der Name „Max Müller Müller“ – und beim nächsten Einlesen ein zweiter Kontakt.
    if not any(target.get(k) for k in NAME_FIELDS) and any(extra.get(k) for k in NAME_FIELDS):
        changes.update({k: extra.get(k) or "" for k in NAME_FIELDS})
    for key in ENTRY_FIELDS:
        merged = list(target.get(key) or [])
        for e in extra.get(key) or []:
            if not any(same_entry(key, e["value"], o["value"]) for o in merged):
                merged.append(e)
        if len(merged) > len(target.get(key) or []):
            changes[key] = merged[:MAX_ENTRIES]
    tags = list(target.get("tags") or [])
    tags += [t for t in extra.get("tags") or [] if t.casefold() not in {x.casefold() for x in tags}]
    if len(tags) > len(target.get("tags") or []):
        changes["tags"] = tags
    return changes


def reach(c: dict) -> set[str]:
    """Worüber jemand erreichbar ist: Nummern und E-Mail-Adressen in vergleichbarer Form."""
    return ({"t:" + norm_phone(e["value"]) for e in c.get("phones") or []}
            | {"m:" + e["value"].strip().lower() for e in c.get("emails") or []})


def contradict(a: dict, b: dict) -> bool:
    """Gleicher Name, aber vermutlich zwei Menschen: Beide haben Nummern oder Adressen und teilen keine, oder
    die Geburtstage fallen auf verschiedene Tage. Eine gemeinsame Nummer oder Adresse wiegt schwerer als beides."""
    ra, rb = reach(a), reach(b)
    if ra & rb:
        return False
    days = [c["birthday"][-5:] for c in (a, b) if c.get("birthday")]
    return bool(ra and rb) or len(set(days)) == 2


def import_vcards(store: Store, text: str, now: str, merge: bool = True) -> dict:
    """Kontakte aus einer vCard-Datei übernehmen. Wer schon da ist, wird ergänzt statt doppelt angelegt – so lässt
    sich ein aktuelles Adressbuch jederzeit erneut einlesen. Als derselbe Mensch gilt: gleicher Name, und nichts
    spricht dagegen (siehe contradict); ohne Namen gleiche Nummer oder Adresse. Gleichnamige, bei denen die Angaben
    nicht zusammenpassen, bleiben getrennt (apart zählt sie) – ob sie doch zusammengehören, klärt die Dublettensuche.
    merge=False legt jede Karte als eigenen Kontakt an: So kommt Gelöschtes genau so zurück, wie es war."""
    cards = parse_vcards(text)
    if len(cards) > MAX_IMPORT:
        raise ContactError(f"Zu viele Kontakte in der Datei (höchstens {MAX_IMPORT})")
    if not merge:
        for card in cards:
            card.setdefault("source", "import")
        return {"found": len(cards), "created": store.insert_contacts(cards, now) if cards else [], "updated": [],
                "unchanged": 0, "apart": 0}
    existing = store.all_contacts()
    by_name: dict[str, list[dict]] = {}  # mehrere je Name: Gleichnamige, die verschiedene Menschen sind
    by_entry: dict[str, dict] = {}
    updates: dict[int, dict] = {}       # vorhandene Kontakte: ID → Änderungen
    apart = 0

    def current(c: dict) -> dict:
        """Ein vorhandener Kontakt samt dem, was dieser Import ihm schon gebracht hat."""
        return {**c, **updates.get(c.get("id"), {})}

    def index(c: dict) -> None:
        if key := name_key(c):
            by_name.setdefault(key, []).append(c)
        else:
            for e in c.get("phones") or []:
                by_entry.setdefault("t:" + norm_phone(e["value"]), c)
            for e in c.get("emails") or []:
                by_entry.setdefault("m:" + e["value"].lower(), c)

    def find(c: dict) -> dict | None:
        nonlocal apart
        if key := name_key(c):
            same, mine = by_name.get(key, []), reach(c)
            match = (next((o for o in same if mine & reach(current(o))), None)
                     or next((o for o in same if not contradict(current(o), c)), None))
            apart += bool(same) and match is None
            return match
        keys = ["t:" + norm_phone(e["value"]) for e in c["phones"]] + ["m:" + e["value"].lower() for e in c["emails"]]
        return next((by_entry[k] for k in keys if k in by_entry), None)

    for c in existing:
        index(c)
    new: list[dict] = []
    new_notes: dict[int, list[dict]] = {}
    untouched: set[int] = set()
    for card in cards:
        match = find(card)
        if match is None:
            card.setdefault("source", "import")
            new.append(card)
            index(card)
            continue
        if "id" not in match:  # dieselbe Person steht zweimal in der Datei: zu einer Karte zusammenführen
            if all(card.get(k) for k in NAME_FIELDS) and not all(match.get(k) for k in NAME_FIELDS):
                match.update({k: card[k] for k in NAME_FIELDS})  # die Karte mit getrenntem Vor- und Nachnamen ist die bessere
            match.update(_merge(match, card))
            match["notes"] += [n for n in card["notes"] if n["text"] not in {x["text"] for x in match["notes"]}]
            continue
        changes = _merge(current(match), card)
        known = {n["text"] for n in match["notes"]} | {n["text"] for n in new_notes.get(match["id"], [])}
        notes = [n for n in card["notes"] if n["text"] not in known]
        if changes:
            updates.setdefault(match["id"], {}).update(changes)
        if notes:
            new_notes.setdefault(match["id"], []).extend(notes)
        if not changes and not notes:
            untouched.add(match["id"])
    created = store.insert_contacts(new, now) if new else []
    for contact_id, changes in updates.items():
        store.update_contact(contact_id, changes, now)
    for contact_id, notes in new_notes.items():
        for note in notes:
            store.add_contact_note(contact_id, note["text"], note.get("noted_at") or now, note.get("source") or "import", now)
    changed = set(updates) | set(new_notes)
    return {"found": len(cards), "created": created, "updated": sorted(changed), "unchanged": len(untouched - changed),
            "apart": apart}



# --- Aufräumen: Dubletten finden und zusammenführen ----------------------------------------

MAX_FUZZY = 2000  # darüber wäre der paarweise Namensvergleich zu langsam


def _plain(text: str) -> str:
    """Ohne Groß/Klein, Akzente und Satzzeichen: „Müller-Lüdenscheidt“ → „muller ludenscheidt“."""
    text = unicodedata.normalize("NFKD", text.casefold().replace("ß", "ss"))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", "".join(ch for ch in text if not unicodedata.combining(ch))).split())


def name_words(c: dict) -> frozenset[str]:
    """Die Wörter des Namens ohne Reihenfolge – „Max Müller“ und „Müller, Max“ sind dasselbe."""
    return frozenset(_plain(f"{c.get('first_name') or ''} {c.get('last_name') or ''}").split())


def _near(a: str, b: str, limit: int) -> bool:
    """Höchstens limit Tippfehler (einfügen, löschen, ersetzen) auseinander."""
    if abs(len(a) - len(b)) > limit:
        return False
    row = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        prev, row[0] = row[0], i
        for j, cb in enumerate(b, 1):
            prev, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, prev + (ca != cb))
        if min(row) > limit:
            return False
    return row[-1] <= limit


def weight(c: dict) -> int:
    """Wie viel über einen Kontakt bekannt ist – der vollständigste bleibt beim Zusammenführen stehen."""
    return (sum(bool(c.get(k)) for k in (*TEXT_FIELDS, "birthday")) + sum(len(c.get(k) or []) for k in (*ENTRY_FIELDS, "tags"))
            + 2 * len(c.get("notes") or []) + 2 * bool(c.get("favorite")))


SAME_REACH = {"Gleiche Nummer", "Gleiche E-Mail-Adresse"}


def duplicate_groups(rows: list[dict], distinct: set[frozenset[int]]) -> list[dict]:
    """Kontakte, die vermutlich dieselbe Person sind: gleiche Nummer, gleiche E-Mail-Adresse, gleicher Name
    (auch umgestellt) oder ein Name mit Tippfehler. distinct: Paare, die der Nutzer als verschieden markiert hat –
    sie verbinden nichts mehr. Über einen Dritten können zwei davon trotzdem in derselben Gruppe landen; dann stehen
    sie in apart, und die Gruppe ist nie sure.
    Je Gruppe: ids, reasons, keep (der vollständigste), apart und sure: gleicher Name, oder Vor- und Nachname stecken
    bei gleicher Nummer im längeren Namen („Max Müller“ und „Max Müller neu“) – und keine Nummern widersprechen sich."""
    by_id = {c["id"]: c for c in rows}
    pairs: dict[frozenset[int], set[str]] = {}

    def link(ids: list[int], reason: str) -> None:
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                if (pair := frozenset((a, b))) not in distinct:
                    pairs.setdefault(pair, set()).add(reason)

    def buckets(reason: str, keys) -> None:
        found: dict[str, list[int]] = {}
        for c in rows:
            for key in set(keys(c)):
                found.setdefault(key, []).append(c["id"])
        for ids in found.values():
            if 1 < len(ids) <= 12:  # eine Nummer bei Dutzenden Kontakten ist eine Zentrale, keine Dublette
                link(ids, reason)

    buckets("Gleiche Nummer", lambda c: [n for p in c["phones"] if len(n := norm_phone(p["value"])) >= 6])
    buckets("Gleiche E-Mail-Adresse", lambda c: [e["value"].strip().lower() for e in c["emails"]])
    buckets("Gleicher Name", lambda c: [" ".join(sorted(w))] if (w := name_words(c)) else [])
    if len(rows) <= MAX_FUZZY:
        named = sorted((" ".join(sorted(w)), c["id"]) for c in rows if len(w := name_words(c)) > 1)
        for i, (a, a_id) in enumerate(named):
            for b, b_id in named[i + 1:]:
                if a != b and len(a) >= 8 and _near(a, b, 1 if len(a) < 14 else 2):
                    link([a_id, b_id], "Ähnlicher Name")

    # Zusammenhängende Paare bilden eine Gruppe
    parent = {i: i for pair in pairs for i in pair}

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for pair in pairs:
        a, b = map(root, pair)
        parent[a] = b
    groups: dict[int, list[int]] = {}
    for i in parent:
        groups.setdefault(root(i), []).append(i)
    out = []
    for ids in groups.values():
        ids.sort()
        members = [by_id[i] for i in ids]
        reasons = sorted({r for pair, rs in pairs.items() if pair <= set(ids) for r in rs})
        names = [name_words(c) for c in members]
        phones = [{norm_phone(p["value"]) for p in c["phones"]} for c in members]
        agree = all(not a or not b or a & b for i, a in enumerate(phones) for b in phones[i + 1:])
        same = len(set(names)) == 1 and bool(names[0])
        # Ein einzelner Vor- oder Nachname reicht dafür nicht: „Müller“ mit der Festnetznummer ist oft die Familie
        within = (min(map(len, names)) > 1 and all(a <= b or b <= a for i, a in enumerate(names) for b in names[i + 1:])
                  and all(pairs.get(frozenset((a, b)), set()) & SAME_REACH for i, a in enumerate(ids) for b in ids[i + 1:]))
        apart = sorted(sorted(pair) for pair in distinct if pair <= set(ids))
        out.append({"ids": ids, "reasons": reasons, "sure": (same or within) and agree and not apart, "apart": apart,
                    "keep": max(members, key=lambda c: (weight(c), -c["id"]))["id"]})
    return sorted(out, key=lambda g: (not g["sure"], g["ids"]))


def merged_fields(keep: dict, others: list[dict]) -> dict:
    """Was sich an keep ändert, wenn die anderen darin aufgehen: Leeres wird gefüllt, Nummern, Adressen, Profile
    und Tags kommen dazu, ein Favorit bleibt Favorit. Was keep schon weiß, bleibt stehen. Einzige Ausnahme: Wer nur
    einen Namensteil hat („Max“), bekommt den vollen Namen dessen, der ihn enthält („Max Müller“) – als Ganzes."""
    target, changes = dict(keep), {}
    for other in others:
        step = _merge(target, other)
        if not all(target.get(k) for k in NAME_FIELDS) and name_words(target) < name_words(other):
            step.update({k: other.get(k) or "" for k in NAME_FIELDS})
        if other.get("favorite") and not target.get("favorite"):
            step["favorite"] = 1
        target.update(step)
        changes.update(step)
    return changes


# --- Export ------------------------------------------------------------------------------
# vCard 3.0: Das lesen Apple, Google, Android und Outlook. Die Einträge stehen lesbar im Notizfeld;
# was vCard nicht kennt, zusätzlich in X-TODO-Feldern, damit beim Wiedereinlesen hier nichts verloren geht.

TEL_TYPES = {"Mobil": "CELL", "Privat": "HOME", "Arbeit": "WORK", "Fax": "FAX"}
MAIL_TYPES = {"Privat": "HOME", "Arbeit": "WORK"}


def _escape(value: str) -> str:
    return re.sub(r"([\\;,])", r"\\\1", value).replace("\r\n", "\n").replace("\n", "\\n")


def _fold(line: str) -> str:
    """Zeilen nach 75 Bytes umbrechen; die Fortsetzung beginnt mit einem Leerzeichen."""
    out, part, size = [], "", 0
    for ch in line:
        width = len(ch.encode())
        if size + width > (75 if not out else 74):
            out.append(part)
            part, size = "", 0
        part += ch
        size += width
    return "\r\n ".join([*out, part])


def _adr(address: str | None, city: str | None) -> str | None:
    """Freitext in die Fächer von ADR: „PLZ Ort“ in der letzten Zeile wird erkannt, der Rest ist die Straße."""
    lines = [x.strip() for x in (address or "").split("\n") if x.strip()]
    postal = ""
    if lines and (m := re.fullmatch(r"(\d{4,5})\s+(.+)", lines[-1])):
        postal, city = m[1], m[2]
        lines.pop()
    elif city and lines and lines[-1].casefold() == city.casefold():
        lines.pop()
    if not lines and not city:
        return None
    return ";".join(["", "", _escape(", ".join(lines)), _escape(city or ""), "", postal, ""])


def _vcard(c: dict, tz, uid: str | None = None) -> list[str]:
    """Mit uid entsteht die Karte fürs Handy: nur feste Angaben, ohne Einträge, Beziehung und eigene Felder."""
    out = ["BEGIN:VCARD", "VERSION:3.0",
           "N:" + ";".join([_escape(c["last_name"]), _escape(c["first_name"]), "", "", ""]), "FN:" + _escape(c["name"])]
    if uid:
        out.append("UID:" + _escape(uid))
    items = 0

    def entry(prop: str, types: dict[str, str], base: list[str], e: dict) -> None:
        nonlocal items
        value = _escape(e["value"])
        if e["label"] in types or not e["label"]:
            kinds = [*base, *([types[e["label"]]] if e["label"] else [])]
            out.append(prop + (";TYPE=" + ",".join(kinds) if kinds else "") + ":" + value)
        else:  # eigene Bezeichnung, wie Apple sie schreibt
            items += 1
            out.extend([f"item{items}.{prop}{';TYPE=' + ','.join(base) if base else ''}:{value}", f"item{items}.X-ABLabel:{_escape(e['label'])}"])

    for prop, key in (("NICKNAME", "nickname"), ("ORG", "company"), ("TITLE", "job_title")):
        if c.get(key):
            out.append(f"{prop}:{_escape(c[key])}")
    if parts := birthday_parts(c.get("birthday")):
        year, month, day = parts
        out.append(f"BDAY:{year:04d}-{month:02d}-{day:02d}" if year else f"BDAY;X-APPLE-OMIT-YEAR=1604:1604-{month:02d}-{day:02d}")
    for e in c["phones"]:
        entry("TEL", TEL_TYPES, [], e)
    for e in c["emails"]:
        entry("EMAIL", MAIL_TYPES, ["INTERNET"], e)
    if adr := _adr(c.get("address"), c.get("city")):
        out.append("ADR;TYPE=HOME:" + adr)
    if c.get("website"):
        out.append("URL:" + _escape(c["website"]))
    if c.get("linkedin"):
        url = c["linkedin"] if "linkedin." in c["linkedin"].lower() else "https://www.linkedin.com/in/" + c["linkedin"]
        out.append("X-SOCIALPROFILE;TYPE=linkedin:" + _escape(url))
    if c.get("instagram"):
        out.append("X-SOCIALPROFILE;TYPE=instagram:" + _escape("https://www.instagram.com/" + c["instagram"]))
    for e in c["links"]:
        kind = re.sub(r"[^A-Za-z0-9-]", "", e["label"]).lower()
        items += 1
        out.append(f"item{items}.X-SOCIALPROFILE{';TYPE=' + kind if kind else ''}:{_escape(e['value'])}")
        if e["label"]:
            out.append(f"item{items}.X-ABLabel:{_escape(e['label'])}")
    if c["tags"]:
        out.append("CATEGORIES:" + ",".join(map(_escape, c["tags"])))
    if uid:
        out.append("END:VCARD")
        return out

    # Lesbar für jedes Adressbuch: Beziehung, Kennenlernen und die Einträge mit Datum, neueste zuerst
    facts = [f"{label}: {c[key]}" for label, key in (("Beziehung", "relation"), ("Kennengelernt", "how_met")) if c.get(key)]
    entries = [f"{datetime.fromisoformat(n['noted_at']).astimezone(tz):%d.%m.%Y, %H:%M} Uhr\n{n['text']}" for n in c["notes"]]
    if text := "\n\n".join(x for x in ("\n".join(facts), *entries) if x):
        out.append("NOTE:" + _escape(text))

    out.append(f"X-TODO-FAVORITE:{int(bool(c['favorite']))}")
    out.append(f"X-TODO-SOURCE:{c['source']}")
    for prop, key in OWN_FIELDS.items():
        if c.get(key):
            out.append(f"{prop}:{_escape(c[key])}")
    for n in reversed(c["notes"]):  # älteste zuerst, so entstehen sie beim Einlesen in der ursprünglichen Reihenfolge
        out.append(f"X-TODO-NOTE:{n['noted_at']};{n['source']};{_escape(n['text'])}")
    out.append("END:VCARD")
    return out


def phone_vcard(c: dict, uid: str) -> str:
    """Eine Karte für das Adressbuch des Handys (CardDAV)."""
    return "".join(_fold(line) + "\r\n" for line in _vcard(c, None, uid))


def export_vcards(rows: list[dict], tz) -> str:
    """Kontakte (wie Store.all_contacts sie liefert) als .vcf-Text."""
    return "".join(_fold(line) + "\r\n" for c in rows for line in _vcard(c, tz))
