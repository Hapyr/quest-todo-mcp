"""Linkvorschau wie in Messengern: Titel, Beschreibung und Bild der verlinkten Seite.

Abgerufen wird nur von öffentlichen Adressen (kein localhost, kein internes Netz – jede Weiterleitung
wird neu geprüft), ohne Cookies, mit Zeit- und Größenlimit. Die Seite sieht dabei den Server, nicht den
Nutzer. YouTube zeigt Servern in der EU statt der Seite oft nur die Cookie-Abfrage; dafür gibt es oEmbed.
"""

import asyncio
import ipaddress
import json
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urlencode, urljoin, urlparse

import httpx

TIMEOUT = 8.0
MAX_HTML = 768 * 1024  # die Meta-Tags stehen im <head>, der Rest interessiert nicht
MAX_IMAGE = 8 * 1024 * 1024
EXCERPT = 1500  # Zeichen Seitentext für die KI
# identity: Eine komprimierte Antwort ließe sich erst nach dem Entpacken messen – wenige Bytes können sich zu
# Gigabytes entfalten und die Maschine mitreißen.
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; Ablage-Linkvorschau)", "Accept-Language": "de,en;q=0.8",
           "Accept-Encoding": "identity"}
NAT64 = ipaddress.ip_network("64:ff9b::/96")  # zeigt auf IPv4-Adressen, auch auf interne
URL = re.compile(r"https?://[^\s<>\"']+")


def first_url(text: str) -> str | None:
    m = URL.search(text or "")
    return m.group(0).rstrip(".,;:!?)]}»“”'") if m else None


async def _public_address(host: str) -> str | None:
    """Löst den Namen einmal auf und liefert eine Adresse, wenn alle öffentlich sind. Verbunden wird genau mit
    dieser Adresse – sonst könnte der Name bei der zweiten Auflösung auf ein internes Ziel zeigen."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
        addresses = [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]
    except (socket.gaierror, ValueError):
        return None
    if not addresses or not all(a.is_global and a not in NAT64 for a in addresses):
        return None
    return str(addresses[0])


async def _get(client: httpx.AsyncClient, url: str, limit: int, partial: bool = False) -> tuple[httpx.Headers, bytes, str] | None:
    """GET mit selbst verfolgten Weiterleitungen. partial: zu große Antworten abschneiden statt verwerfen."""
    for _ in range(4):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.port not in (None, 80, 443):
            return None
        address = await _public_address(parsed.hostname)
        if address is None:
            return None
        # Verbindung zur geprüften Adresse; Host-Header und Zertifikatsprüfung gelten weiter dem Namen
        target = parsed._replace(netloc=(f"[{address}]" if ":" in address else address) + (f":{parsed.port}" if parsed.port else "")).geturl()
        async with client.stream("GET", target, headers={"Host": parsed.netloc}, extensions={"sni_hostname": parsed.hostname}) as res:
            if res.is_redirect:
                url = urljoin(url, res.headers.get("location", ""))
                continue
            if res.status_code != 200 or res.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
                return None
            body = bytearray()
            async for chunk in res.aiter_raw():
                body += chunk
                if len(body) > limit:
                    if not partial:
                        return None
                    break
            return res.headers, bytes(body[:limit]), url
    return None


class _Meta(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title = ""
        self._in_title = False
        self.text: list[str] = []  # sichtbarer Text der Seite, für das Einsortieren
        self.main: list[str] = []  # nur der Hauptteil (<main>/<article>), ohne Menüs und Warenkorb
        self._text_len = self._main_len = 0
        self._skip = self._main = 0

    SKIP = frozenset({"script", "style", "noscript", "svg", "nav", "header", "footer", "form", "button", "select",
                      "template", "aside", "dialog"})
    MAIN = frozenset({"main", "article"})

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in self.SKIP:
            self._skip += 1
        if tag in self.MAIN:
            self._main += 1
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and a.get("content") and key not in self.meta:
                self.meta[key] = a["content"]
        self._in_title = tag == "title"

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        if tag in self.MAIN and self._main:
            self._main -= 1

    def handle_data(self, data):
        if self._in_title and len(self.title) < 300:
            self.title += data
        elif not self._skip and len(piece := data.strip()) > 1:
            if self._main and self._main_len < 6000:
                self.main.append(piece)
                self._main_len += len(piece)
            if self._text_len < 6000:
                self.text.append(piece)
                self._text_len += len(piece)


def _clean(text: str | None, limit: int) -> str | None:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text[:limit] or None


def _read_html(headers: httpx.Headers, body: bytes, base: str) -> tuple[str | None, str | None, str | None, str | None, str]:
    """(Titel, Beschreibung, Seitenname, Bildadresse, Textanfang) einer HTML-Seite."""
    charset = re.search(r"charset=([\w-]+)", headers.get("content-type", ""))
    try:
        text = body.decode(charset.group(1) if charset else "utf-8", errors="replace")
    except LookupError:
        text = body.decode("utf-8", errors="replace")
    parser = _Meta()
    parser.feed(text)  # HTMLParser ist nachsichtig: kaputtes HTML liefert eben weniger
    m = parser.meta
    image = m.get("og:image") or m.get("og:image:url") or m.get("twitter:image")
    return (m.get("og:title") or m.get("twitter:title") or parser.title,
            m.get("og:description") or m.get("twitter:description") or m.get("description"),
            m.get("og:site_name"), urljoin(base, image) if image else None,
            " ".join(parser.main if parser._main_len >= 200 else parser.text))


async def fetch_preview(url: str) -> dict | None:
    """{url, title, description, site, excerpt, image_bytes} oder None, wenn die Seite nichts hergibt.
    excerpt ist der Textanfang der Seite – nur für die KI beim Einsortieren."""
    host = (urlparse(url).hostname or "").removeprefix("www.").removeprefix("m.")
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False, headers=HEADERS) as client:
        title = description = site = image_url = excerpt = None
        if host in ("youtube.com", "youtu.be", "music.youtube.com"):
            got = await _get(client, "https://www.youtube.com/oembed?" + urlencode({"url": url, "format": "json"}), 64 * 1024)
            if got:
                data = json.loads(got[1])
                title, description, site, image_url = data.get("title"), data.get("author_name"), "YouTube", data.get("thumbnail_url")
        else:
            got = await _get(client, url, MAX_HTML, partial=True)
            if not got:
                return None
            headers, body, final = got
            content_type = headers.get("content-type", "")
            if content_type.startswith("image/"):  # Link direkt auf ein Bild
                image_url = final
            elif "html" in content_type:
                title, description, site, image_url, excerpt = _read_html(headers, body, final)
            del got, body  # bis zu 768 KB, die beim Bildabruf nicht mehr gebraucht werden
        image = None
        if image_url:
            got = await _get(client, image_url, MAX_IMAGE)
            if got and got[0].get("content-type", "").startswith("image/"):
                image = got[1]
    if not title and not image:
        return None
    return {"url": url, "title": _clean(title, 200), "description": _clean(description, 300),
            "site": _clean(site, 80) or host, "excerpt": _clean(excerpt, EXCERPT), "image_bytes": image}
