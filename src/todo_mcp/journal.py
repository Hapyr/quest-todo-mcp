"""Journal: ein Eintrag je Tag – Text, ein paar Fotos und die Menschen, um die es ging.

Der Text ist Markdown in kleinem Umfang (Überschrift, fett, kursiv, Listen, Zitat); geschrieben wird er in der
Oberfläche in einem Editor, der die Formatierung zeigt statt der Zeichen. Fotos hängen am Tag, nicht im Text.
Menschen stehen ebenfalls nicht im Text: Die Oberfläche erkennt Namen und schlägt die Kontakte vor, verknüpft
wird nur, was bestätigt ist. Ein abgelehnter Vorschlag wird gemerkt, damit er für den Tag nicht wiederkommt.

Das Journal ist nicht Teil des großen Datenpakets der Oberfläche: Die Liste kommt in Seiten und nur mit
Textanfängen, den ganzen Text gibt es je Tag.
"""

import re

MAX_TEXT = 100_000  # Zeichen je Tag
MAX_PHOTOS = 24  # je Tag
PAGE = 60  # Einträge je Seite der Liste
EXCERPT = 220

_MARKS = re.compile(r"^\s*(?:#{1,6}\s+|>\s?|[-*+]\s+|\d{1,3}[.)]\s+)", re.MULTILINE)
_INLINE = re.compile(r"\\([\\*_#>\-+.)\d])|\*\*|__|(?<![\w\\])[*_]|[*_](?!\w)")


def plain(text: str) -> str:
    """Der Text ohne Formatierungszeichen, in einer Zeile."""
    text = _MARKS.sub("", text)
    text = _INLINE.sub(lambda m: m[1] or "", text)
    return " ".join(text.split())


def excerpt(text: str) -> str:
    flat = plain(text[:880])  # die Liste bekommt aus der Datenbank nur den Textanfang
    return flat if len(flat) <= EXCERPT else flat[:EXCERPT].rsplit(" ", 1)[0] + " …"


def summary(row: dict) -> dict:
    """Zeile der Liste: Tag und Textanfang – ohne den ganzen Text."""
    return {"day": row["day"], "excerpt": excerpt(row["text"]), "photos": row["photos"], "people": row["people"]}

