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
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; Ablage-Linkvorschau)", "Accept-Language": "de,en;q=0.8"}
URL = re.compile(r"https?://[^\s<>\"']+")


def first_url(text: str) -> str | None:
    m = URL.search(text or "")
    return m.group(0).rstrip(".,;:!?)]}»“”'") if m else None


async def _public(host: str) -> bool:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
        return bool(infos) and all(ipaddress.ip_address(info[4][0].split("%")[0]).is_global for info in infos)
    except (socket.gaierror, ValueError):
        return False


async def _get(client: httpx.AsyncClient, url: str, limit: int, partial: bool = False) -> tuple[httpx.Headers, bytes, str] | None:
    """GET mit selbst verfolgten Weiterleitungen. partial: zu große Antworten abschneiden statt verwerfen."""
    for _ in range(4):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.port not in (None, 80, 443):
            return None
        if not await _public(parsed.hostname):
            return None
        async with client.stream("GET", url) as res:
            if res.is_redirect:
                url = urljoin(url, res.headers.get("location", ""))
                continue
            if res.status_code != 200:
                return None
            body = b""
            async for chunk in res.aiter_bytes():
                body += chunk
                if len(body) > limit:
                    if not partial:
                        return None
                    break
            return res.headers, body[:limit], url
    return None


class _Meta(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key and a.get("content") and key not in self.meta:
                self.meta[key] = a["content"]
        self._in_title = tag == "title"

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title and len(self.title) < 300:
            self.title += data


def _clean(text: str | None, limit: int) -> str | None:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text[:limit] or None


async def fetch_preview(url: str) -> dict | None:
    """{url, title, description, site, image_bytes} oder None, wenn die Seite nichts hergibt."""
    host = (urlparse(url).hostname or "").removeprefix("www.").removeprefix("m.")
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False, headers=HEADERS) as client:
        title = description = site = image_url = None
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
                charset = re.search(r"charset=([\w-]+)", content_type)
                try:
                    text = body.decode(charset.group(1) if charset else "utf-8", errors="replace")
                except LookupError:
                    text = body.decode("utf-8", errors="replace")
                parser = _Meta()
                parser.feed(text)  # HTMLParser ist nachsichtig: kaputtes HTML liefert eben weniger
                m = parser.meta
                title = m.get("og:title") or m.get("twitter:title") or parser.title
                description = m.get("og:description") or m.get("twitter:description") or m.get("description")
                site = m.get("og:site_name")
                image_url = m.get("og:image") or m.get("og:image:url") or m.get("twitter:image")
                image_url = urljoin(final, image_url) if image_url else None
        image = None
        if image_url:
            got = await _get(client, image_url, MAX_IMAGE)
            if got and got[0].get("content-type", "").startswith("image/"):
                image = got[1]
    if not title and not image:
        return None
    return {"url": url, "title": _clean(title, 200), "description": _clean(description, 300),
            "site": _clean(site, 80) or host, "image_bytes": image}
