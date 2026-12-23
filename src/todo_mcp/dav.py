"""CardDAV, nur lesend: Das Handy bindet die Kontakte als Adressbuch ein, WhatsApp und Signal lesen sie von dort.

Bewusst klein gehalten: ein Adressbuch, kein Schreiben, kein XML-Parser. Aus den Anfragen wird nur gelesen, welcher
Bericht gewünscht ist und welche Karten – per Mustersuche, damit präpariertes XML nichts anrichten kann. Antworten
entstehen stückweise, sodass auch ein großes Adressbuch nie als Ganzes im Speicher liegt.

Aufs Handy kommen nur die festen Angaben. Die Einträge (das Wissen über einen Menschen), Beziehung und Kennenlernen
bleiben hier: Im Adressbuch des Handys könnte sie jede App mit Kontaktzugriff lesen.

    /.well-known/carddav  →  /dav/                    Einstieg, den die Handys selbst finden
    /dav/                    Nutzer und Sammlung der Adressbücher
    /dav/contacts/           das Adressbuch
    /dav/contacts/<id>.vcf   eine Karte
"""

import hashlib
import re
from collections.abc import Iterator
from html import escape

from . import contacts
from .db import Store

HOME = "/dav/"
BOOK = "/dav/contacts/"
ALLOW = "OPTIONS, GET, HEAD, PROPFIND, REPORT"
HEADERS = {"DAV": "1, 3, addressbook", "Allow": ALLOW}
FORMAT = 1  # hochzählen, wenn sich ändert, was in einer Karte steht – dann holen die Handys alle Karten neu
CHUNK = 100  # Kontakte je Datenbankabfrage

XML = '<?xml version="1.0" encoding="utf-8"?>\n'
OPEN = '<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav" xmlns:cs="http://calendarserver.org/ns/">'
CLOSE = "</d:multistatus>"
READ_ONLY = ("<d:current-user-privilege-set><d:privilege><d:read/></d:privilege>"
             "<d:privilege><d:read-current-user-privilege-set/></d:privilege></d:current-user-privilege-set>")
WHO = f"<d:current-user-principal><d:href>{HOME}</d:href></d:current-user-principal>"
HREF = re.compile(r"<(?:[\w-]+:)?href[^<>]*>\s*([^<\s]+)\s*</", re.IGNORECASE)
CARD = re.compile(r"(\d{1,12})\.vcf")


def etag(contact_id: int, updated_at: str) -> str:
    return '"' + hashlib.sha1(f"{FORMAT}:{contact_id}:{updated_at}".encode()).hexdigest()[:20] + '"'


def ctag(stamps: list[tuple[int, str]]) -> str:
    """Ändert sich, sobald ein Kontakt dazukommt, wegfällt oder sich ändert – daran sieht das Handy, ob es fragen muss."""
    digest = hashlib.sha1(str(FORMAT).encode())
    for contact_id, updated_at in stamps:
        digest.update(f"{contact_id}:{updated_at};".encode())
    return digest.hexdigest()[:20]


def card_id(path: str) -> int | None:
    m = CARD.fullmatch(path.rsplit("/", 1)[-1])
    return int(m[1]) if m else None


def uid(contact_id: int, host: str) -> str:
    return f"kontakt-{contact_id}@{host}"


def _response(href: str, props: str) -> str:
    return f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>{props}</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"


def _missing(href: str) -> str:
    return f"<d:response><d:href>{escape(href)}</d:href><d:status>HTTP/1.1 404 Not Found</d:status></d:response>"


def _home() -> str:
    return _response(HOME, "<d:resourcetype><d:collection/><d:principal/></d:resourcetype><d:displayname>Aufgaben</d:displayname>"
                     f"{WHO}<d:principal-URL><d:href>{HOME}</d:href></d:principal-URL>"
                     f"<c:addressbook-home-set><d:href>{HOME}</d:href></c:addressbook-home-set>{READ_ONLY}")


def _book(stamps: list[tuple[int, str]]) -> str:
    return _response(BOOK, "<d:resourcetype><d:collection/><c:addressbook/></d:resourcetype><d:displayname>Kontakte</d:displayname>"
                     f"<cs:getctag>{ctag(stamps)}</cs:getctag>{WHO}<d:owner><d:href>{HOME}</d:href></d:owner>{READ_ONLY}"
                     "<d:supported-report-set><d:supported-report><d:report><c:addressbook-multiget/></d:report></d:supported-report>"
                     "<d:supported-report><d:report><c:addressbook-query/></d:report></d:supported-report></d:supported-report-set>"
                     '<c:supported-address-data><c:address-data-type content-type="text/vcard" version="3.0"/></c:supported-address-data>')


def _entry(contact_id: int, updated_at: str, data: str = "") -> str:
    return _response(f"{BOOK}{contact_id}.vcf", f"<d:getetag>{etag(contact_id, updated_at)}</d:getetag>"
                     '<d:getcontenttype>text/vcard; charset=utf-8</d:getcontenttype><d:resourcetype/>' + data)


def propfind(store: Store, path: str, depth: str) -> Iterator[str] | None:
    """Antwort auf PROPFIND als Stücke, None bei unbekanntem Pfad. Es kommen immer alle Eigenschaften, die es gibt –
    wonach genau gefragt war, spielt keine Rolle."""
    deep = depth != "0"
    if path in ("/", HOME):
        def home() -> Iterator[str]:
            yield XML + OPEN + _home()
            if deep and path == HOME:
                yield _book(store.contact_stamps())
            yield CLOSE
        return home()
    if path == BOOK:
        def book() -> Iterator[str]:
            stamps = store.contact_stamps()
            yield XML + OPEN + _book(stamps)
            if deep:
                for i in range(0, len(stamps), 500):
                    yield "".join(_entry(*s) for s in stamps[i:i + 500])
            yield CLOSE
        return book()
    if path.startswith(BOOK) and (contact_id := card_id(path)) is not None:
        stamp = store.contact_stamps([contact_id])
        return iter([XML + OPEN + _entry(*stamp[0]) + CLOSE]) if stamp else None
    return None


def vcard(store: Store, contact_id: int, host: str) -> tuple[str, str] | None:
    """(Karte, ETag) eines Kontakts."""
    rows = store.plain_contacts([contact_id])
    return (contacts.phone_vcard(rows[0], uid(contact_id, host)), etag(contact_id, rows[0]["updated_at"])) if rows else None


def report(store: Store, body: str, host: str) -> Iterator[str] | None:
    """Antwort auf REPORT am Adressbuch: die genannten Karten (multiget) oder alle (query). None bei anderen
    Berichten – etwa sync-collection, das hier niemand braucht: Über das ctag und die ETags gleicht jedes Handy ab."""
    if not (kind := re.search(r"<(?:[\w-]+:)?(addressbook-multiget|addressbook-query)[\s>/]", body)):
        return None
    with_data = "address-data" in body
    if kind[1] == "addressbook-query":
        wanted, missing = [s[0] for s in store.contact_stamps()], []
    else:
        hrefs = HREF.findall(body)
        wanted = list(dict.fromkeys(i for h in hrefs if BOOK in h and (i := card_id(h)) is not None))
        known = {s[0] for s in store.contact_stamps(wanted)}
        missing = [h for h in hrefs if card_id(h) not in known]
        wanted = [i for i in wanted if i in known]

    def pieces() -> Iterator[str]:
        yield XML + OPEN
        for i in range(0, len(wanted), CHUNK):
            rows = store.plain_contacts(wanted[i:i + CHUNK])
            yield "".join(_entry(c["id"], c["updated_at"],
                                 f"<c:address-data>{escape(contacts.phone_vcard(c, uid(c['id'], host)), quote=False)}</c:address-data>" if with_data else "")
                          for c in rows)
        yield "".join(map(_missing, missing)) + CLOSE
    return pieces()
