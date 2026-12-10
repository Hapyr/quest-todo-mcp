"""Ablage: Notizen an mich – erfassen, automatisch einsortieren, importieren.

Ein Drop wird sofort gespeichert; die KI sortiert ihn danach im Hintergrund ein (gesammelt, mehrere pro
Aufruf). So bleibt das Ablegen auch über das Teilen-Menü des Handys ohne Wartezeit, und ein Import mit
Hunderten Notizen läuft einfach nach und nach durch.

Die Kategorien sind eine feste Liste in den Einstellungen. Passt keine, nimmt die KI die nächstliegende
und schlägt zusätzlich eine neue vor; der Nutzer übernimmt oder verwirft den Vorschlag.

Anhänge liegen als Dateien neben der Datenbank (auf Fly im Volume). Fotos werden gedreht, verkleinert und
ohne EXIF-Daten (also ohne Ortsangaben) gespeichert, dazu ein Vorschaubild, das auch die KI zu sehen
bekommt. PDFs bleiben unverändert; ihre erste Seite wird als Vorschaubild gerendert, und ihr Textanfang
hilft beim Einsortieren. Für Links holt der Hintergrund-Durchlauf vor dem Einsortieren eine Vorschau.
"""

import asyncio
import base64
import contextlib
import ctypes
import io
import json
import logging
import re
import secrets
import shutil
import threading
import warnings
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import BinaryIO
from zoneinfo import ZoneInfo

import httpx
from PIL import Image, ImageOps, UnidentifiedImageError

from . import links
from .agent import Agent, AgentError
from .db import Store

log = logging.getLogger("todo.drops")

DEFAULT_CATEGORIES = ["Idee", "Link", "Buch & Film", "Einkauf", "Zitat", "Wissen", "Sonstiges"]
SOURCES = ("app", "share", "claude", "import")
MAX_CATEGORIES = 30
MAX_TEXT = 20_000
MAX_IMPORT = 2000
BATCH = 20  # Notizen je KI-Aufruf
PREVIEWS = 2  # Links gleichzeitig
MAX_FILE = 25 * 1024 * 1024
MAX_FILES = 10  # je Anfrage; mehr lädt die Oberfläche in Portionen nach
MAX_FILES_PER_DROP = 32  # so viele erlaubt Signal je Nachricht
PHOTO_SIDE = 1920  # Fotos: Full HD reicht, und so kann Pillow 12-MP-JPEGs gleich halb so groß entpacken
IMAGE_SIDE = 2560  # Screenshots und andere Bilder: Text soll scharf bleiben
THUMB_SIDE = 640
Image.MAX_IMAGE_PIXELS = 40_000_000


# --- Kategorien ---------------------------------------------------------------


def categories(store: Store) -> list[str]:
    raw = store.get_setting("drop_categories")
    names = json.loads(raw) if raw else []
    return names or list(DEFAULT_CATEGORIES)


def save_categories(store: Store, names: list[str]) -> list[str]:
    store.set_setting("drop_categories", json.dumps(names, ensure_ascii=False))
    store.touch_settings()
    return names


def clean_category(name: str) -> str:
    return re.sub(r"\s+", " ", name).strip()[:40]


def find_category(store: Store, name: str) -> str | None:
    """Vorhandene Kategorie in ihrer Schreibweise, unabhängig von Groß- und Kleinschreibung."""
    return next((c for c in categories(store) if c.lower() == name.strip().lower()), None)


def rejected(store: Store) -> list[str]:
    raw = store.get_setting("drop_rejected")
    return json.loads(raw) if raw else []


def reject(store: Store, name: str) -> None:
    names = [n for n in rejected(store) if n.lower() != name.lower()]
    store.set_setting("drop_rejected", json.dumps([*names, name][-50:], ensure_ascii=False))


# --- Import -------------------------------------------------------------------

# Zeilen wie „[2024-03-12 14:03] Ich: …“ (Signal-Export), „12.03.24, 14:03 - Ich: …“ oder „2024-03-12 Text“
STAMP = re.compile(r"""^\s*\[?
    (?P<date>\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{2,4})
    (?:(?:,\s*|\s+|T)(?P<time>\d{1,2}:\d{2})(?::\d{2})?)?
    \]?\s*(?:[-–:]\s+)?""", re.X)
SENDER = re.compile(r"^([^:\n]{1,40}):\s")
# Anhänge in einem Export als Markdown-Link auf eine Datei daneben: ![name](./media/datei.jpg)
ATTACHMENT = re.compile(r"!?\[([^\]\n]*)\]\((\./[^)\s]+)\)")
EXPORT_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d-]{8}(?:\.\d+)?_\d+_?")  # sigexport: Zeitstempel vor dem Namen


def _attachment_name(name: str, path: str) -> str:
    """„2026-07-17T02-55-06.481_00_None.jpeg“ → „Foto.jpeg“, sonst der Name ohne Zeitstempel."""
    name = EXPORT_PREFIX.sub("", name or path.rsplit("/", 1)[-1])
    stem, _, ext = name.rpartition(".")
    if stem in ("", "None"):
        stem = "Foto" if ext.lower() in ("jpg", "jpeg", "png", "webp", "gif", "heic") else "Datei"
    return f"{stem}.{ext}" if ext else stem


def _take_attachments(drop: dict) -> dict:
    found = ATTACHMENT.findall(drop["text"])
    if found:
        drop["attachments"] = [{"name": _attachment_name(n, p), "path": p.removeprefix("./")} for n, p in found]
        drop["text"] = re.sub(r"[ \t]+\n", "\n", ATTACHMENT.sub("", drop["text"])).strip()
    return drop


def _stamp(date_text: str, time_text: str | None, tz: ZoneInfo) -> str | None:
    try:
        if "-" in date_text:
            day = datetime.strptime(date_text, "%Y-%m-%d")
        else:
            d, m, y = date_text.split(".")
            day = datetime(int(y) + (2000 if len(y) == 2 else 0), int(m), int(d))
        if time_text:
            h, mi = map(int, time_text.split(":"))
            day = day.replace(hour=h, minute=mi)
        return day.replace(tzinfo=tz).isoformat(timespec="seconds")
    except ValueError:
        return None


def split_import(text: str, tz: ZoneInfo) -> list[dict]:
    """Eingefügten Text in einzelne Drops teilen.

    Beginnen mindestens zwei Zeilen mit Datum (z. B. aus einem Export), startet jede davon einen Drop mit
    diesem Datum; folgende Zeilen gehören dazu. Ein Absender wie „Ich:“, der vor fast jeder Nachricht
    steht, wird entfernt. Ohne Datumszeilen trennt eine Leerzeile die Drops. Verweise auf Anhänge
    (Markdown-Links auf ./…) kommen nach attachments: [{name, path}]; die Dateien lädt die Oberfläche
    dann aus dem gewählten Export-Ordner hoch."""
    lines = text.replace("\r\n", "\n").split("\n")
    stamped = [(i, m) for i, line in enumerate(lines) if (m := STAMP.match(line)) and line[m.end():].strip()]
    if len(stamped) < 2:
        blocks = re.split(r"\n\s*\n", text.replace("\r\n", "\n"))
        parts = [_take_attachments({"text": b.strip()[:MAX_TEXT]}) for b in blocks if b.strip()]
        return [d for d in parts if d["text"] or d.get("attachments")][:MAX_IMPORT]

    rests = {i: lines[i][m.end():] for i, m in stamped}
    senders = Counter(s.group(1) for r in rests.values() if (s := SENDER.match(r)))
    sender = next((name for name, n in senders.most_common(1) if n >= 0.8 * len(stamped)), None)

    out: list[dict] = []
    starts = {i: m for i, m in stamped}
    current: dict | None = None
    for i, line in enumerate(lines):
        if i in starts:
            rest = rests[i]
            if sender and rest.startswith(sender + ":"):
                rest = rest[len(sender) + 1:].lstrip()
            current = {"text": rest, "created_at": _stamp(starts[i]["date"], starts[i]["time"], tz)}
            out.append(current)
        elif current is not None:
            current["text"] += "\n" + line
    for d in out:
        d["text"] = d["text"].strip()[:MAX_TEXT]
        if not d["created_at"]:
            del d["created_at"]
        _take_attachments(d)
    return [d for d in out if d["text"] or d.get("attachments")][:MAX_IMPORT]


# --- Anhänge --------------------------------------------------------------------


class FileError(ValueError):
    """Meldung, die so in der Oberfläche erscheinen kann."""


def _open_image(src: bytes | BinaryIO, side: int) -> Image.Image | None:
    """JPEGs gleich verkleinert dekodieren (mindestens side Pixel): Ein 12-MP-Handyfoto bräuchte
    entpackt sonst rund 36 MB Speicher, und die Maschine hat nicht viel davon."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(src) if isinstance(src, bytes) else src)
            if img.format == "JPEG":
                # draft verkleinert in Zweierschritten schon beim Entpacken, solange das Ziel noch hineinpasst
                ratio = side / max(img.size)
                img.draft("RGB", (round(img.width * ratio), round(img.height * ratio)))
            img.load()
        return img
    except (UnidentifiedImageError, Image.DecompressionBombError, Image.DecompressionBombWarning, OSError):
        return None


def _flatten(img: Image.Image) -> Image.Image:
    """Transparenz auf Weiß legen – für JPEG."""
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        background = Image.new("RGB", img.size, (255, 255, 255))
        background.paste(img, mask=img.getchannel("A"))
        return background
    return img if img.mode == "RGB" else img.convert("RGB")


def _pdf_excerpt(path: Path) -> str | None:
    # erst beim ersten PDF laden (spart Speicher im Leerlauf)
    from pypdf import PdfReader

    try:
        reader = PdfReader(path)
        text = "\n".join((page.extract_text() or "") for page in reader.pages[:2])
    except Exception:  # noqa: BLE001 – fremde PDFs: kaputte oder verschlüsselte sind trotzdem willkommen, nur ohne Text
        return None
    return re.sub(r"\s+", " ", text).strip()[:4000] or None


# Bilder dekodieren und PDFs rendern braucht viel Speicher – immer nur eins zur Zeit. Das schützt auch
# pdfium, das keine parallelen Aufrufe aus mehreren Threads verträgt.
_heavy = threading.Lock()

try:  # Linux/glibc: freien Speicher nach dem Bildverarbeiten wirklich ans System zurückgeben
    _malloc_trim = ctypes.CDLL("libc.so.6").malloc_trim
except (OSError, AttributeError):  # macOS & Co. beim lokalen Entwickeln
    _malloc_trim = None


@contextlib.contextmanager
def _heavy_work():
    """Immer nur eine schwere Verarbeitung; danach den Speicher zurückgeben."""
    with _heavy:
        try:
            yield
        finally:
            if _malloc_trim:
                _malloc_trim(0)


def _pdf_thumb(path: Path) -> Image.Image | None:
    """Erste Seite als Bild, lange Seite THUMB_SIDE Pixel. Nur unter _heavy aufrufen."""
    import pypdfium2 as pdfium  # erst beim ersten PDF laden

    try:
        pdf = pdfium.PdfDocument(path)
        try:
            page = pdf[0]
            scale = min(3.0, THUMB_SIDE / max(*page.get_size(), 1))  # Maßstab 1 = 72 dpi
            return _flatten(page.render(scale=scale).to_pil())
        finally:
            pdf.close()
    except Exception:  # noqa: BLE001 – fremde PDFs: verschlüsselt oder kaputt, dann eben ohne Vorschau
        return None


class FileStore:
    def __init__(self, directory: Path):
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)

    def path(self, stored: str, thumb: bool = False) -> Path:
        return self.dir / (f"{stored}.thumb.jpg" if thumb else stored)

    def save(self, name: str, src: BinaryIO) -> dict:
        """Prüft und speichert eine hochgeladene Datei; liefert die Felder für drop_files. src ist die
        Datei des Uploads (Starlette legt größere auf die Platte) – sie wird nie ganz in den Speicher
        gelesen, außer als Bild zum Verkleinern. Läuft im Worker-Thread."""
        with _heavy_work():
            return self._save(name, src)

    def _save(self, name: str, src: BinaryIO) -> dict:
        name = re.sub(r"[\x00-\x1f/\\]", "_", name or "").strip()[:120] or "Datei"
        size = src.seek(0, io.SEEK_END)
        if size > MAX_FILE:
            raise FileError(f"„{name}“ ist größer als {MAX_FILE // 1024 // 1024} MB")
        if not size:
            raise FileError(f"„{name}“ ist leer")
        src.seek(0)
        head = src.read(5)
        src.seek(0)
        stem = secrets.token_hex(12)
        if head != b"%PDF-" and (img := _open_image(src, PHOTO_SIDE)):
            png = img.format == "PNG"  # Screenshots bleiben verlustfrei und scharf
            side = IMAGE_SIDE if png else PHOTO_SIDE
            img.thumbnail((side, side), Image.Resampling.LANCZOS)  # erst verkleinern: Drehen kopiert
            img = ImageOps.exif_transpose(img)
            stored = f"{stem}.png" if png else f"{stem}.jpg"
            if png:
                img.save(self.path(stored), "PNG", optimize=True)  # ohne exif= → Metadaten entfernt
            else:
                img = _flatten(img)
                img.save(self.path(stored), "JPEG", quality=85, optimize=True)
            # Vorschau direkt in klein rechnen statt erst das ganze Bild zu kopieren
            small = max(img.size) <= THUMB_SIDE
            thumb = _flatten(img if small else ImageOps.contain(img, (THUMB_SIDE, THUMB_SIDE), Image.Resampling.LANCZOS))
            thumb.save(self.path(stored, thumb=True), "JPEG", quality=80, optimize=True)
            base = name.rsplit(".", 1)[0] if "." in name else name
            return {"name": f"{base}.{'png' if png else 'jpg'}", "kind": "image", "mime": "image/png" if png else "image/jpeg",
                    "size": self.path(stored).stat().st_size, "width": img.width, "height": img.height, "stored": stored}
        src.seek(0)
        if head == b"%PDF-":
            stored = f"{stem}.pdf"
            with self.path(stored).open("wb") as out:
                shutil.copyfileobj(src, out)
            fields = {"name": name, "kind": "pdf", "mime": "application/pdf", "size": size,
                      "excerpt": _pdf_excerpt(self.path(stored)), "stored": stored}
            if thumb := _pdf_thumb(self.path(stored)):  # width/height nur, wenn es ein Vorschaubild gibt
                thumb.save(self.path(stored, thumb=True), "JPEG", quality=80, optimize=True)
                fields.update(width=thumb.width, height=thumb.height)
            return fields
        # Alles andere wird nur zum Herunterladen ausgeliefert, nie im Browser angezeigt
        stored = f"{stem}.bin"
        with self.path(stored).open("wb") as out:
            shutil.copyfileobj(src, out)
        return {"name": name, "kind": "file", "mime": "application/octet-stream", "size": size, "stored": stored}

    def save_preview(self, data: bytes) -> str | None:
        """Bild einer Linkvorschau, nur als kleines JPEG."""
        with _heavy_work():
            img = _open_image(data, THUMB_SIDE)
            if img is None:
                return None
            img = _flatten(ImageOps.exif_transpose(img))
            img.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.Resampling.LANCZOS)
            stored = f"{secrets.token_hex(12)}.link.jpg"
            img.save(self.path(stored), "JPEG", quality=80, optimize=True)
            return stored

    def remove(self, stored: str) -> None:
        for p in (self.path(stored), self.path(stored, thumb=True)):
            p.unlink(missing_ok=True)

    def thumb_b64(self, stored: str) -> str | None:
        p = self.path(stored, thumb=True)
        return base64.b64encode(p.read_bytes()).decode() if p.is_file() else None


# --- Einsortieren im Hintergrund ----------------------------------------------


class Sorter:
    """Arbeitet unsortierte Drops ab, sobald etwas Neues da ist (kick) und die KI eingerichtet ist."""

    def __init__(self, store: Store, agent: Agent, files: FileStore, now_iso):
        self.store = store
        self.agent = agent
        self.files = files
        self.now_iso = now_iso
        self.error: str | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.wake = asyncio.Event()

    def kick(self) -> None:
        """Aus beliebigen Threads aufrufbar (MCP-Tools laufen teils in Worker-Threads)."""
        if self.loop and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.wake.set)

    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.wake.set()  # Liegengebliebenes vom letzten Lauf
        while True:
            await self.wake.wait()
            self.wake.clear()
            await self.sort_pending()

    def _set_error(self, error: str | None) -> None:
        if error != self.error:
            self.error = error
            self.store.touch_settings()

    async def sort_pending(self) -> None:
        while self.agent.ready() and (batch := self.store.unsorted_drops(BATCH)):
            # Erst die Linkvorschauen dieser Gruppe, damit die KI den Seitentitel kennt
            if missing := [d for d in batch if not d["link_at"]]:
                await self._previews(missing)
                batch = [d for d in (self.store.get_drop(d["id"], internal=True) for d in batch) if d]
            if not await self._classify(batch):
                break  # bis zum nächsten Anstoß warten statt den Anbieter zu bestürmen
        # Vorschauen auch ohne KI und für Drops, die schon eine Kategorie haben
        while batch := self.store.drops_without_preview(BATCH):
            await self._previews(batch)

    async def _classify(self, batch: list[dict]) -> bool:
        names = categories(self.store)
        try:
            results = {r["id"]: r for r in await self.agent.classify([self._item(d) for d in batch], names, rejected(self.store))}
        except AgentError as e:
            self._set_error(str(e))
            return False
        except Exception:
            log.exception("Einsortieren fehlgeschlagen")
            self._set_error("Unerwarteter Fehler beim Einsortieren.")
            return False
        now = self.now_iso()
        for drop in batch:
            # Auch ohne Ergebnis als bearbeitet markieren – sonst käme dieselbe Notiz immer wieder
            fields: dict = {"sorted_at": now}
            if r := results.get(drop["id"]):
                fields["category"] = r["category"]
                if r.get("suggestion") and r["suggestion"].lower() not in {n.lower() for n in rejected(self.store)}:
                    fields["suggestion"] = r["suggestion"]
                if r.get("title") and not drop["title"] and not (drop["link"] or {}).get("title"):
                    fields["title"] = r["title"]
                fields["tags"] = list(dict.fromkeys([*drop["tags"], *r.get("tags", [])]))
            self.store.update_drop(drop["id"], fields, now)
        self._set_error(None)
        return True

    async def _previews(self, batch: list[dict]) -> None:
        limit = asyncio.Semaphore(PREVIEWS)

        async def one(drop: dict) -> None:
            async with limit:
                await self._preview(drop)
        await asyncio.gather(*(one(d) for d in batch))

    async def _preview(self, drop: dict) -> None:
        link = None
        if url := links.first_url(drop["text"]):
            try:
                link = await links.fetch_preview(url)
            except (httpx.HTTPError, ValueError, OSError) as e:  # Zeitüberschreitung, kaputte Seite …: ohne Vorschau
                log.info("Keine Linkvorschau für %s: %s", url, e)
            image = link.pop("image_bytes") if link else None
            if image and (stored := await asyncio.to_thread(self.files.save_preview, image)):
                link["image"] = stored
        self.store.set_link(drop["id"], link, self.now_iso())

    def _item(self, drop: dict) -> dict:
        """Was die KI von einem Drop sieht: Text, Dateinamen, PDF-Anfang und das erste Foto als Vorschau."""
        item: dict = {"id": drop["id"], "text": drop["text"]}
        if drop["files"]:
            item["files"] = [f"{f['name']} ({ {'image': 'Foto', 'pdf': 'PDF'}.get(f['kind'], 'Datei') })"
                             + (f": {f['excerpt'][:600]}" if f.get("excerpt") else "") for f in drop["files"]]
            # Erstes Foto, sonst die erste Seite eines PDFs (hilft bei Scans ohne Text)
            for f in sorted(drop["files"], key=lambda f: f["kind"] != "image"):
                if f["kind"] in ("image", "pdf") and (data := self.files.thumb_b64(f["stored"])):
                    item["image"] = data
                    break
        if link := drop.get("link"):
            item["link"] = " – ".join(x for x in (link.get("site"), link.get("title"), link.get("description")) if x)
        return item
