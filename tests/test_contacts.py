"""Kontakte: feste Angaben, datierte Einträge, Geburtstage und der vCard-Import.

    uv run python -m unittest discover -s tests

Läuft gegen eine eigene, leere Datenbank in einem Wegwerf-Ordner.
"""

import base64
import os
import tempfile
import unittest
import unittest.mock
from datetime import date

_dir = tempfile.TemporaryDirectory()
os.environ.update(TODO_ACCESS_KEY="k" * 32, TODO_LOGIN_POW_BITS="12", TODO_DB_PATH=os.path.join(_dir.name, "test.db"),
                  TODO_FILE_DIR=os.path.join(_dir.name, "files"))

from xml.etree import ElementTree

from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

from todo_mcp import contacts
from todo_mcp import server as s

VCF = """BEGIN:VCARD\r
VERSION:3.0\r
N:Brandt;Lea;;;\r
FN:Lea Brandt\r
TEL;TYPE=CELL:+49 171 3920014\r
TEL;TYPE=WORK:040 39200 90\r
item1.EMAIL;TYPE=INTERNET:lea@studio.example\r
item1.X-ABLabel:Studio\r
NOTE:Aus dem alten Adressbuch\\nzweite Zeile\r
END:VCARD\r
BEGIN:VCARD\r
VERSION:3.0\r
N:Probe;Ilse;;;\r
FN:Ilse Probe\r
ORG:Verein e. V.;Vorstand\r
TITLE:Kassenwartin\r
BDAY:1970-03-09\r
PHOTO;ENCODING=b;TYPE=JPEG:/9j/4AAQSkZJRgABAQAAAQABAAD\r
 AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\r
CATEGORIES:Verein,myContacts\r
X-SOCIALPROFILE;type=instagram:https://www.instagram.com/ilse.probe\r
END:VCARD\r
BEGIN:VCARD\r
VERSION:2.1\r
N;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:K=C3=B6hler;J=C3=BCrgen;;;\r
TEL;CELL:0152 28817499\r
BDAY;X-APPLE-OMIT-YEAR=1604:1604-07-04\r
END:VCARD\r
BEGIN:VCARD\r
VERSION:3.0\r
FN:Fahrradladen Kette\r
ORG:Fahrradladen Kette\r
TEL:040 39200 77\r
END:VCARD\r
"""


def wipe():
    for c in s.store.all_contacts():
        s.store.delete_contact(c["id"])


class Birthdays(unittest.TestCase):
    def test_accepted_spellings(self):
        for given, stored in [("1990-05-12", "1990-05-12"), ("12.05.1990", "1990-05-12"), ("12.5.1990", "1990-05-12"),
                              ("12.05.", "--05-12"), ("12.05", "--05-12"), ("--05-12", "--05-12"), ("29.02.", "--02-29"), ("  ", None)]:
            self.assertEqual(contacts.check_birthday(given), stored, given)

    def test_rejected(self):
        for given in ["31.02.1991", "1990-13-01", "morgen", "12.05.1700", "29.02.2023"]:
            with self.assertRaises(contacts.ContactError, msg=given):
                contacts.check_birthday(given)

    def test_next_and_age(self):
        today = date(2026, 12, 20)
        self.assertEqual(contacts.next_birthday("1996-12-21", today), date(2026, 12, 21))
        self.assertEqual(contacts.next_birthday("1996-12-20", today), today)
        self.assertEqual(contacts.next_birthday("--03-01", today), date(2027, 3, 1))
        self.assertEqual(contacts.next_birthday("2000-02-29", date(2027, 1, 1)), date(2027, 3, 1))  # kein Schaltjahr
        self.assertEqual(contacts.next_birthday("2000-02-29", date(2028, 1, 1)), date(2028, 2, 29))
        self.assertEqual(contacts.age("1996-12-21", today), 29)
        self.assertEqual(contacts.age("1996-12-20", today), 30)
        self.assertIsNone(contacts.age("--12-21", today))
        self.assertIsNone(contacts.next_birthday(None, today))


class Cleaning(unittest.TestCase):
    def test_text_fields(self):
        self.assertEqual(contacts.clean_text("instagram", " @lea.b "), "lea.b")
        self.assertEqual(contacts.clean_text("instagram", "https://www.instagram.com/lea.b/?hl=de"), "lea.b")
        self.assertIsNone(contacts.clean_text("city", "   "))
        self.assertEqual(contacts.clean_text("first_name", "  "), "")
        with self.assertRaises(contacts.ContactError):
            contacts.clean_text("city", "x" * 500)

    def test_entries(self):
        self.assertEqual(contacts.clean_entries("phones", ["0171 1", {"label": "Arbeit", "value": " 040 2 "}, {"value": ""}]),
                         [{"label": "", "value": "0171 1"}, {"label": "Arbeit", "value": "040 2"}])
        self.assertEqual(len(contacts.clean_entries("phones", ["0171 3920014", "+49 171 3920014", "0049 171 3920014"])), 1)
        with self.assertRaises(contacts.ContactError):
            contacts.clean_entries("emails", ["keine adresse"])
        with self.assertRaises(contacts.ContactError):
            contacts.clean_entries("phones", [str(i) for i in range(40)])

    def test_phone_numbers_compare_equal(self):
        self.assertEqual(contacts.norm_phone("0171 392-0014"), contacts.norm_phone("+49 (171) 3920014"))
        self.assertNotEqual(contacts.norm_phone("0171 3920014"), contacts.norm_phone("0171 3920015"))


class Tools(unittest.TestCase):
    def setUp(self):
        wipe()

    def test_add_with_first_note(self):
        c = s.add_contact(first_name="Lea", last_name="Brandt", birthday="12.05.1990", instagram="@lea.b", tags=["studio", " #studio "],
                          phones=[{"label": "Mobil", "value": "0171 3920014"}], note="Trinkt nur grünen Tee.")
        self.assertEqual((c["name"], c["birthday"], c["instagram"], c["source"]), ("Lea Brandt", "1990-05-12", "lea.b", "claude"))
        self.assertEqual([n["text"] for n in c["notes"]], ["Trinkt nur grünen Tee."])
        self.assertEqual(c["tags"], ["studio"])
        self.assertEqual(s.get_contact(c["id"])["age"], contacts.age("1990-05-12", s.today()))

    def test_needs_something_to_recognise(self):
        with self.assertRaises(ToolError):
            s.add_contact(city="Hamburg")
        self.assertEqual(s.add_contact(company="Kette & Co")["name"], "Kette & Co")

    def test_update_only_touches_given_fields(self):
        c = s.add_contact(first_name="Noah", nickname="No", city="Leipzig")
        u = s.update_contact(c["id"], nickname="", birthday="--12-21", favorite=True)
        self.assertEqual((u["nickname"], u["city"], u["birthday"], u["favorite"]), (None, "Leipzig", "--12-21", True))
        with self.assertRaises(ToolError):
            s.update_contact(c["id"], birthday="30.02.")
        with self.assertRaises(ToolError):
            s.update_contact(c["id"], first_name="", nickname="")  # danach wäre niemand mehr zu erkennen
        with self.assertRaises(ToolError):
            s.update_contact(999_999, city="Bonn")

    def test_notes_are_dated_and_ordered(self):
        c = s.add_contact(first_name="Mira")
        a = s.add_contact_note(c["id"], "Älterer Eintrag", noted_at="2026-11-02T09:30")
        b = s.add_contact_note(c["id"], "Neuer Eintrag")
        notes = s.get_contact(c["id"])["notes"]
        self.assertEqual([n["text"] for n in notes], ["Neuer Eintrag", "Älterer Eintrag"])
        self.assertTrue(notes[1]["noted_at"].startswith("2026-11-02T09:30:00+"))  # ohne Zone gilt die eingestellte Zeitzone
        s.update_contact_note(a["note"]["id"], text="Geändert", noted_at="2027-01-01T08:00:00+01:00")
        self.assertEqual(s.get_contact(c["id"])["notes"][0]["text"], "Geändert")
        s.delete_contact_notes([b["note"]["id"]])
        self.assertEqual(len(s.get_contact(c["id"])["notes"]), 1)
        for bad in ["", "   ", "x" * 6000]:
            with self.assertRaises(ToolError):
                s.add_contact_note(c["id"], bad)
        with self.assertRaises(ToolError):
            s.add_contact_note(c["id"], "Text", noted_at="gestern")

    def test_search_filters_and_delete(self):
        lea = s.add_contact(first_name="Lea", last_name="Brandt", city="Hamburg", tags=["studio"], favorite=True, note="Mag Koriander nicht.")
        note_id = lea["notes"][0]["id"]
        s.add_contact(first_name="Carla", last_name="Brandt", city="Würzburg", phones=["0152 28817412"])
        found = lambda **kw: [c["name"] for c in s.list_contacts(**kw)["contacts"]]
        self.assertEqual(found(search="koriander"), ["Lea Brandt"])
        self.assertEqual(found(search="brandt würzburg"), ["Carla Brandt"])
        self.assertEqual(found(search="2881 7412"), ["Carla Brandt"])
        self.assertEqual(found(search="niemand"), [])
        self.assertEqual(found(tag="studio"), ["Lea Brandt"])
        self.assertEqual(found(favorite=True), ["Lea Brandt"])
        self.assertEqual(found(), ["Lea Brandt", "Carla Brandt"])  # Favoriten zuerst
        s.delete_contacts([lea["id"]])
        self.assertEqual(found(), ["Carla Brandt"])
        self.assertIsNone(s.store.get_contact_note(note_id))  # die Einträge gehen mit

    def test_birthdays_ahead(self):
        today = s.today()
        s.add_contact(first_name="Heute", birthday=f"{today.year - 30}-{today.month:02d}-{today.day:02d}")
        s.add_contact(first_name="Ohne")
        days = s.list_birthdays(days=7)["birthdays"]
        self.assertEqual([(d["name"], d["in_days"], d["turns"]) for d in days], [("Heute", 0, 30)])


class VCards(unittest.TestCase):
    def setUp(self):
        wipe()

    def test_parse(self):
        cards = {c.get("first_name") or c["company"]: c for c in contacts.parse_vcards(VCF)}
        self.assertEqual(set(cards), {"Lea", "Ilse", "Jürgen", "Fahrradladen Kette"})
        lea = cards["Lea"]
        self.assertEqual(lea["phones"], [{"label": "Mobil", "value": "+49 171 3920014"}, {"label": "Arbeit", "value": "040 39200 90"}])
        self.assertEqual(lea["emails"], [{"label": "Studio", "value": "lea@studio.example"}])
        self.assertEqual(lea["notes"][0]["text"], "Aus dem alten Adressbuch\nzweite Zeile")
        ilse = cards["Ilse"]
        self.assertEqual((ilse["company"], ilse["job_title"], ilse["birthday"], ilse["instagram"]), ("Verein e. V.", "Kassenwartin", "1970-03-09", "ilse.probe"))
        self.assertEqual(ilse["tags"], ["Verein"])
        self.assertNotIn("photo", ilse)
        self.assertEqual((cards["Jürgen"]["last_name"], cards["Jürgen"]["birthday"]), ("Köhler", "--07-04"))
        self.assertEqual(contacts.parse_vcards("kein vcard"), [])

    def test_import_merges_and_repeats_cleanly(self):
        known = s.create_contact({"first_name": "Lea", "last_name": "Brandt", "city": "Hamburg",
                                  "phones": [{"label": "Mobil", "value": "0171 3920014"}]}, "app")
        first = contacts.import_vcards(s.store, VCF, s.now_iso())
        self.assertEqual((first["found"], len(first["created"]), first["updated"], first["unchanged"]), (4, 3, [known["id"]], 0))
        lea = s.store.get_contact(known["id"])
        self.assertEqual([p["value"] for p in lea["phones"]], ["0171 3920014", "040 39200 90"])  # dieselbe Nummer nicht doppelt
        self.assertEqual((lea["city"], lea["source"], len(lea["notes"])), ("Hamburg", "app", 1))
        again = contacts.import_vcards(s.store, VCF, s.now_iso())
        self.assertEqual((again["created"], again["updated"], again["unchanged"]), ([], [], 4))
        self.assertEqual(len(s.store.all_contacts()), 4)

    def test_same_person_with_differently_split_name(self):
        """Android schreibt denselben Menschen je Konto anders: einmal alles im Vornamen, einmal getrennt."""
        card = lambda n, tel: f"BEGIN:VCARD\r\nVERSION:2.1\r\nN:{n}\r\nTEL;CELL:{tel}\r\nEND:VCARD\r\n"
        vcf = (card(";Max Beispiel;;;", "0171 1") + card("Beispiel;Max;;;", "0171 1") + card("Beispiel;Max;;;", "")
               + card(";Lukas;;;", "0171 3") + card("Lukas;;;;", "0171 3"))
        first = contacts.import_vcards(s.store, vcf, s.now_iso())
        self.assertEqual((first["found"], len(first["created"]), first["apart"]), (5, 2, 0))
        people = {c["name"]: c for c in s.store.all_contacts()}
        self.assertEqual(set(people), {"Max Beispiel", "Lukas"})
        self.assertEqual((people["Max Beispiel"]["first_name"], people["Max Beispiel"]["last_name"]), ("Max", "Beispiel"))
        again = contacts.import_vcards(s.store, vcf, s.now_iso())
        self.assertEqual((again["created"], again["updated"], again["unchanged"]), ([], [], 2))

    def test_same_name_with_other_details_stays_apart(self):
        """Zwei Menschen, die gleich heißen: Der Name allein führt nichts zusammen, wenn die Angaben nicht passen."""
        card = lambda tel="", mail="", bday="", note="": ("BEGIN:VCARD\r\nVERSION:3.0\r\nN:Schmidt;Anna;;;\r\n" + (f"TEL;TYPE=CELL:{tel}\r\n" if tel else "")
                                                         + (f"EMAIL:{mail}\r\n" if mail else "") + (f"BDAY:{bday}\r\n" if bday else "")
                                                         + (f"NOTE:{note}\r\n" if note else "") + "END:VCARD\r\n")
        first = contacts.import_vcards(s.store, card("0171 1", bday="1990-05-12") + card("0171 2"), s.now_iso())
        self.assertEqual((len(first["created"]), first["apart"]), (2, 1))
        one, two = first["created"]
        # Erneut einlesen: jede Karte findet ihren Kontakt über die Nummer, nichts entsteht doppelt
        again = contacts.import_vcards(s.store, card("0171 1") + card("0171 2"), s.now_iso())
        self.assertEqual((again["created"], again["updated"], again["unchanged"], again["apart"]), ([], [], 2, 0))
        # Neue Adresse zur zweiten Nummer landet bei der Zweiten, nicht bei der Ersten mit demselben Namen
        more = contacts.import_vcards(s.store, card("+49 171 2", "anna@zwei.example"), s.now_iso())
        self.assertEqual((more["created"], more["updated"]), ([], [two]))
        self.assertEqual([e["value"] for e in s.store.get_contact(two)["emails"]], ["anna@zwei.example"])
        self.assertEqual(s.store.get_contact(one)["emails"], [])
        # Gleicher Geburtstag ohne Jahr widerspricht nicht, ein anderer Tag schon – auch ohne Nummer
        third = contacts.import_vcards(s.store, card(bday="--05-12", note="Notiz"), s.now_iso())
        self.assertEqual((third["created"], third["updated"]), ([], [one]))
        other = contacts.import_vcards(s.store, card(mail="anna@drei.example") + card(bday="--11-30"), s.now_iso())
        self.assertEqual((len(other["created"]), other["apart"]), (1, 1))  # die Adresse passt zu keiner: neu; der Geburtstag widerspricht nur der Ersten
        self.assertEqual(len(s.store.all_contacts()), 3)


class Export(unittest.TestCase):
    def setUp(self):
        wipe()

    def full(self):
        c = s.create_contact({
            "first_name": "Lea", "last_name": "Brandt; Jr.", "nickname": "Lee", "company": "Studio Nordlicht, GmbH", "job_title": "Designerin",
            "relation": "Geschäftspartnerin", "how_met": "Gründerstammtisch 2021", "birthday": "--12-23", "city": "Hamburg",
            "address": "Am Sandtorkai 1\n20457 Hamburg", "website": "studio-nordlicht.example", "linkedin": "linkedin.com/in/lea-example",
            "instagram": "lea.b", "favorite": True, "tags": ["studio", "kunden"],
            "phones": [{"label": "Mobil", "value": "0171 3920014"}, {"label": "Studio", "value": "040 39200 90"}, {"label": "", "value": "040 1"}],
            "emails": [{"label": "Arbeit", "value": "lea@studio.example"}], "links": [{"label": "GitHub", "value": "github.com/lea-example"}],
        }, "app")
        s.create_contact_note(c["id"], "Zieht im Februar um; neue Adresse folgt.\nZweite Zeile, mit Komma", "2026-11-02T09:30:00+01:00", "claude")
        s.create_contact_note(c["id"], "Trinkt nur grünen Tee. " + "Sehr langer Eintrag mit Umlauten äöü. " * 6, "2026-12-01T18:05:00+01:00", "app")
        return s.store.get_contact(c["id"])

    def test_reads_like_a_normal_vcard(self):
        self.full()
        s.create_contact({"company": "Kette & Co"}, "app")
        text = contacts.export_vcards(s.store.all_contacts(), s.TZ)
        lines = text.split("\r\n")
        self.assertTrue(all(len(line.encode()) <= 75 for line in lines))
        self.assertEqual(text.count("BEGIN:VCARD"), 2)
        plain = text.replace("\r\n ", "")
        for expected in ["VERSION:3.0", "N:Brandt\\; Jr.;Lea;;;", "FN:Lea Brandt\\; Jr.", "ORG:Studio Nordlicht\\, GmbH", "TEL;TYPE=CELL:0171 3920014",
                         "item1.TEL:040 39200 90", "item1.X-ABLabel:Studio", "TEL:040 1", "EMAIL;TYPE=INTERNET,WORK:lea@studio.example",
                         "BDAY;X-APPLE-OMIT-YEAR=1604:1604-12-23", "ADR;TYPE=HOME:;;Am Sandtorkai 1;Hamburg;;20457;", "CATEGORIES:studio,kunden",
                         "X-SOCIALPROFILE;TYPE=instagram:https://www.instagram.com/lea.b", "N:;;;;", "FN:Kette & Co"]:
            self.assertIn("\r\n" + expected + "\r\n", plain)
        note = next(line for line in plain.split("\r\n") if line.startswith("NOTE:"))
        self.assertTrue(note.startswith("NOTE:Beziehung: Geschäftspartnerin\\nKennengelernt: Gründerstammtisch 2021\\n\\n01.12.2026\\, 18:05 Uhr\\nTrinkt nur"))
        self.assertIn("02.11.2026\\, 09:30 Uhr\\nZieht im Februar um\\; neue Adresse folgt.\\nZweite Zeile\\, mit Komma", note)

    def test_round_trip_loses_nothing(self):
        before = self.full()
        also = s.store.get_contact(s.create_contact({"nickname": "Mo", "phones": [{"label": "Mobil", "value": "0171 5"}]}, "app")["id"])
        text = contacts.export_vcards(s.store.all_contacts(), s.TZ)
        same = contacts.import_vcards(s.store, text, s.now_iso())  # in dieselbe Datenbank: nichts ändert sich
        self.assertEqual((same["created"], same["updated"], same["unchanged"]), ([], [], 2))
        wipe()
        back = contacts.import_vcards(s.store, text, s.now_iso())
        self.assertEqual(len(back["created"]), 2)
        after = {c["name"]: c for c in s.store.all_contacts()}
        fields = [*contacts.TEXT_FIELDS, "birthday", "phones", "emails", "links", "tags", "favorite", "name"]
        for old in (before, also):
            new = after[old["name"]]
            self.assertEqual({k: new[k] for k in fields}, {k: old[k] for k in fields})
            self.assertEqual([(n["text"], n["noted_at"], n["source"]) for n in new["notes"]], [(n["text"], n["noted_at"], n["source"]) for n in old["notes"]])

    def test_foreign_note_still_becomes_an_entry(self):
        vcf = "BEGIN:VCARD\r\nVERSION:3.0\r\nN:Probe;Ilse;;;\r\nNOTE:Aus einem anderen Adressbuch\r\nEND:VCARD\r\n"
        contacts.import_vcards(s.store, vcf, s.now_iso())
        self.assertEqual([n["text"] for n in s.store.all_contacts()[0]["notes"]], ["Aus einem anderen Adressbuch"])


class Cleanup(unittest.TestCase):
    def setUp(self):
        wipe()
        s.store.set_setting("contact_distinct", "[]")

    def add(self, first, last="", **kw):
        return s.create_contact({"first_name": first, "last_name": last, **kw}, "app")["id"]

    def test_duplicates_by_number_name_and_typo(self):
        a = self.add("Max", "Beispiel", phones=["0171 1"], city="Köln")
        b = self.add("Beispiel", "Max", emails=["max@beispiel.example"])                # Namen vertauscht
        c = self.add("Maxi", phones=["+49 171 1"])                                      # gleiche Nummer, anderer Name
        d = self.add("Katharina", "Hofmeister")
        e = self.add("Katarina", "Hofmeister")                                          # ein Buchstabe fehlt
        f, g = self.add("Oma", phones=["040 1234567"]), self.add("Opa", phones=["040 1234567"])
        self.add("Anna"), self.add("Anne")                                              # zu kurz für einen Tippfehler-Treffer
        groups = {tuple(x["ids"]): x for x in s.duplicate_contacts()}
        self.assertEqual(set(groups), {(a, b, c), (d, e), (f, g)})
        self.assertEqual(groups[(a, b, c)]["reasons"], ["Gleiche Nummer", "Gleicher Name"])
        self.assertEqual(groups[(d, e)]["reasons"], ["Ähnlicher Name"])
        self.assertEqual((groups[(a, b, c)]["keep"], groups[(a, b, c)]["sure"]), (a, False))
        s.mark_distinct([f, g])  # Großeltern teilen sich den Festnetzanschluss
        self.assertNotIn((f, g), {tuple(x["ids"]) for x in s.duplicate_contacts()})
        self.assertEqual(s.find_duplicate_contacts()["count"], 2)

    def test_same_name_same_number_is_sure(self):
        a = self.add("Lea", "Brandt", phones=["0171 1"])
        b = self.add("Lea", "Brandt", phones=["0171 1", "040 2"])
        c = self.add("Lea", "Brandt")
        (group,) = s.duplicate_contacts()
        self.assertEqual((group["ids"], group["sure"], group["keep"]), ([a, b, c], True, b))

    def test_merge_moves_everything_into_one(self):
        keep = self.add("Lea", "Brandt", phones=[{"label": "Mobil", "value": "0171 1"}], city="Hamburg", tags=["studio"])
        other = self.add("Lea", "B.", phones=["+49 171 1", "040 2"], emails=["lea@studio.example"], city="Berlin", company="Studio",
                         tags=["kunden"], favorite=True)
        s.create_contact_note(keep, "Schon bekannt", "2026-11-01T10:00:00+01:00", "app")
        s.create_contact_note(other, "Schon bekannt", "2026-11-01T10:00:00+01:00", "app")
        s.create_contact_note(other, "Nur beim zweiten", "2026-11-05T10:00:00+01:00", "claude")
        merged = s.merge_contacts(keep, [other, keep])
        self.assertEqual((merged["name"], merged["city"], merged["company"], merged["favorite"]), ("Lea Brandt", "Hamburg", "Studio", True))
        self.assertEqual([p["value"] for p in merged["phones"]], ["0171 1", "040 2"])
        self.assertEqual((merged["tags"], len(merged["emails"])), (["studio", "kunden"], 1))
        self.assertEqual([(n["text"], n["source"]) for n in merged["notes"]], [("Nur beim zweiten", "claude"), ("Schon bekannt", "app")])
        self.assertIsNone(s.store.get_contact(other))
        with self.assertRaises(ToolError):
            s.merge_contacts(keep, [keep])
        with self.assertRaises(ToolError):
            s.merge_contacts(keep, [999_999])

    def test_exact_import_brings_back_what_was_deleted(self):
        a = self.add("Lea", "Brandt", phones=["0171 1"])
        b = self.add("Lea", "Brandt", phones=["0171 2"], favorite=True)
        s.create_contact_note(b, "Eintrag", "2026-11-05T10:00:00+01:00", "claude")
        c = s.add_contact(first_name="Über", last_name="Claude")["id"]
        text = contacts.export_vcards(s.store.all_contacts(), s.TZ)
        s.delete_contacts([a, b, c])
        back = contacts.import_vcards(s.store, text, s.now_iso(), merge=False)
        self.assertEqual(len(back["created"]), 3)  # die beiden Leas bleiben zwei Kontakte
        rows = s.store.all_contacts()
        self.assertEqual(sorted((r["name"], r["source"], len(r["phones"]), r["favorite"], len(r["notes"])) for r in rows),
                         [("Lea Brandt", "app", 1, False, 0), ("Lea Brandt", "app", 1, True, 1), ("Über Claude", "claude", 0, False, 0)])


class CleanupNames(unittest.TestCase):
    """Gleiche Nummer und der eine Name steckt im anderen."""

    def rows(self, *people):
        return [{"id": i, "first_name": f, "last_name": l, "phones": [{"value": p, "label": ""}] if p else [], "emails": [], "notes": [], "tags": []}
                for i, (f, l, p) in enumerate(people, 1)]

    def test_full_name_inside_longer_name_is_sure(self):
        groups = contacts.duplicate_groups(self.rows(("Max", "Müller", "0171 5550001"), ("Max", "Müller neu", "+49 171 5550001")), set())
        self.assertEqual([(g["ids"], g["sure"]) for g in groups], [([1, 2], True)])

    def test_single_name_part_is_not_sure(self):
        for first, last in (("Max", ""), ("", "Müller")):
            groups = contacts.duplicate_groups(self.rows(("Max", "Müller", "0171 5550001"), (first, last, "0171 5550001")), set())
            self.assertEqual([(g["ids"], g["sure"]) for g in groups], [([1, 2], False)])

    def test_chain_without_shared_number_is_not_sure(self):
        rows = self.rows(("Max", "Müller", "0171 5550001"), ("Max", "Müller neu", "0171 5550001"), ("Max", "Müller neu alt", ""))
        rows[1]["emails"] = rows[2]["emails"] = [{"value": "max@example.org", "label": ""}]
        self.assertEqual([(g["ids"], g["sure"]) for g in contacts.duplicate_groups(rows, set())], [([1, 2, 3], False)])

    def test_marked_distinct_pairs_split_a_group(self):
        rows = self.rows(("Anna", "Schmidt", "0171 1"), ("Anna", "Schmidt", "0171 2"), ("Anna", "Schmidt", ""))
        both = [(g["ids"], g["sure"], g["apart"]) for g in contacts.duplicate_groups(rows[:2], {frozenset((1, 2))})]
        self.assertEqual(both, [])  # nur die zwei: kein Vorschlag mehr
        # Über die Dritte hängen sie wieder zusammen – aber nie als „eindeutig“, und das Paar ist ausgewiesen
        groups = contacts.duplicate_groups(rows, {frozenset((1, 2))})
        self.assertEqual([(g["ids"], g["sure"], g["apart"]) for g in groups], [([1, 2, 3], False, [[1, 2]])])

    def test_lone_name_takes_the_full_name(self):
        short, full = self.rows(("Max", "", "0171 5550001"), ("Max", "Müller", "0171 5550001"))
        self.assertEqual({k: contacts.merged_fields(short, [full]).get(k) for k in contacts.NAME_FIELDS}, {"first_name": "Max", "last_name": "Müller"})
        self.assertFalse(set(contacts.NAME_FIELDS) & set(contacts.merged_fields(full, [short])))
        longer = dict(full, last_name="Müller neu")
        self.assertFalse(set(contacts.NAME_FIELDS) & set(contacts.merged_fields(full, [longer])))  # ein voller Name bleibt, wie er ist


class Apart(unittest.TestCase):
    """Teil einer Gruppe zusammenführen, den Rest getrennt halten."""

    def setUp(self):
        wipe()
        s.store.set_setting("contact_distinct", "[]")

    def test_partial_merge_keeps_the_rest_apart(self):
        mk = lambda tel: s.create_contact({"first_name": "Anna", "last_name": "Schmidt", "phones": [tel] if tel else []}, "app")["id"]
        a, b, c, d = mk("0171 1"), mk(""), mk("0171 2"), mk("0171 3")
        self.assertEqual([g["ids"] for g in s.duplicate_contacts()], [[a, b, c, d]])
        s.mark_distinct([b], [d])  # b ist nicht d; was a und c dazu sind, bleibt offen
        s.merge_contacts(a, [b], [c])
        self.assertEqual(s.distinct_pairs(), {frozenset((a, c)), frozenset((a, d))})  # b ist in a aufgegangen: a erbt „nicht d“
        self.assertEqual([(g["ids"], g["apart"]) for g in s.duplicate_contacts()], [([c, d], [])])  # die beiden sind noch offen
        s.keep_contacts_apart([c, d])
        self.assertEqual(s.duplicate_contacts(), [])
        self.assertEqual(len(s.store.all_contacts()), 3)
        with self.assertRaises(ToolError):
            s.merge_contacts(a, [c], [c])
        with self.assertRaises(ToolError):
            s.keep_contacts_apart([a, a])
        s.delete_contacts([d])
        s.mark_distinct([a, c])
        self.assertEqual(s.distinct_pairs(), {frozenset((a, c))})  # Gelöschte fallen heraus


class Phone(unittest.TestCase):
    """CardDAV: das Adressbuch fürs Handy – nur lesend, eigenes Passwort, ohne die Einträge."""

    @classmethod
    def setUpClass(cls):
        cls.web = TestClient(s.app, base_url="http://localhost:8000", follow_redirects=False)
        cls.web.post("/login", data={"key": "k" * 32, **s.pow.solve(s.pow.challenge())})

    def setUp(self):
        wipe()
        s._failed_logins.clear()
        self.token = self.web.post("/api/contacts/dav").json()["token"]
        self.phone = TestClient(s.app, base_url="http://localhost:8000", follow_redirects=False)
        self.auth = {"Authorization": "Basic " + base64.b64encode(f"kontakte:{self.token}".encode()).decode()}

    def dav(self, method, path, body="", depth=None, auth=True):
        headers = {**(self.auth if auth else {}), **({"Depth": depth} if depth else {})}
        return self.phone.request(method, path, content=body, headers=headers)

    def test_needs_its_own_password(self):
        anon = self.dav("PROPFIND", "/dav/", auth=False)
        self.assertEqual((anon.status_code, anon.headers["www-authenticate"][:5]), (401, "Basic"))
        self.assertEqual(self.dav("OPTIONS", "/dav/", auth=False).headers["dav"], "1, 3, addressbook")
        self.assertEqual(self.phone.request("PROPFIND", "/.well-known/carddav").headers["location"], "/dav/")
        for bad in ("kontakte:falsch", "kontakte:" + "k" * 32, "kaputt"):  # auch der Zugangs-Key öffnet hier nichts
            r = self.phone.request("PROPFIND", "/dav/", headers={"Authorization": "Basic " + base64.b64encode(bad.encode()).decode()})
            self.assertEqual(r.status_code, 401)
        self.assertEqual(self.phone.request("PROPFIND", "/dav/", headers={"Authorization": "Basic %%%"}).status_code, 401)
        self.assertEqual(self.phone.request("PROPFIND", "/dav/", cookies=dict(self.web.cookies)).status_code, 401)  # das Cookie zählt nicht
        self.assertEqual(self.dav("PROPFIND", "/dav/").status_code, 207)
        # Das Passwort öffnet nur das Adressbuch, sonst nichts
        self.assertEqual(self.phone.get("/api/tasks", headers=self.auth).status_code, 401)
        # Ein neues Passwort ersetzt das alte, Entfernen sperrt ganz
        fresh = self.web.post("/api/contacts/dav").json()["token"]
        self.assertEqual(self.dav("PROPFIND", "/dav/").status_code, 401)
        self.auth = {"Authorization": "Basic " + base64.b64encode(f"egal:{fresh.upper()}".encode()).decode()}  # Benutzername und Großschreibung sind gleichgültig
        self.assertEqual(self.dav("PROPFIND", "/dav/").status_code, 207)
        self.assertIsNone(self.web.delete("/api/contacts/dav").json()["token"])
        self.assertEqual(self.dav("PROPFIND", "/dav/").status_code, 401)

    def test_wrong_passwords_are_slowed_without_locking_the_browser(self):
        with unittest.mock.patch.object(s.asyncio, "sleep", unittest.mock.AsyncMock()):
            for _ in range(10):
                self.assertEqual(self.phone.request("PROPFIND", "/dav/", headers={"Authorization": "Basic a2s6eA=="}).status_code, 401)
        self.assertEqual(self.dav("PROPFIND", "/dav/").status_code, 401)  # jetzt hilft auch das richtige Passwort nicht
        self.assertEqual(TestClient(s.app, base_url="http://localhost:8000", follow_redirects=False).post("/login", data={"key": "k" * 32, **s.pow.solve(s.pow.challenge())}).status_code, 303)

    def test_discovery_listing_and_cards(self):
        lea = s.create_contact({"first_name": "Lea", "last_name": "Brandt & Söhne", "relation": "Freundin", "how_met": "Studium", "tags": ["studio"],
                                "birthday": "1990-05-12", "phones": [{"label": "Mobil", "value": "0171 3920014"}], "emails": ["lea@studio.example"]}, "app")
        s.create_contact_note(lea["id"], "Verträgt keine Nüsse", None, "app")
        tom = s.create_contact({"first_name": "Tom"}, "app")
        home = self.dav("PROPFIND", "/dav/", depth="0").text
        self.assertIn("<c:addressbook-home-set><d:href>/dav/</d:href>", home)
        self.assertIn("<d:current-user-principal><d:href>/dav/</d:href>", self.dav("PROPFIND", "/", depth="0").text)
        self.assertIn("<c:addressbook/>", self.dav("PROPFIND", "/dav/", depth="1").text)
        book = self.dav("PROPFIND", "/dav/contacts/", depth="1")
        ElementTree.fromstring(book.text)  # gültiges XML
        self.assertEqual(book.text.count("<d:response>"), 3)
        self.assertNotIn(".vcf", self.dav("PROPFIND", "/dav/contacts/", depth="0").text)
        ctag = lambda: self.dav("PROPFIND", "/dav/contacts/", depth="0").text.split("<cs:getctag>")[1].split("<")[0]
        before = ctag()

        got = self.dav("REPORT", "/dav/contacts/", f"""<c:addressbook-multiget xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav"><d:prop><d:getetag/><c:address-data/></d:prop>
            <d:href>/dav/contacts/{lea['id']}.vcf</d:href><d:href>/dav/contacts/999999.vcf</d:href><d:href>/api/tasks</d:href></c:addressbook-multiget>""")
        self.assertEqual(got.status_code, 207)
        tree = ElementTree.fromstring(got.text)
        data = tree.find(".//{urn:ietf:params:xml:ns:carddav}address-data").text  # XML liest Zeilenenden als \n
        self.assertIn("FN:Lea Brandt & Söhne\n", data)
        self.assertIn(f"UID:kontakt-{lea['id']}@localhost", data)
        for line in ("TEL;TYPE=CELL:0171 3920014", "EMAIL;TYPE=INTERNET:lea@studio.example", "BDAY:1990-05-12", "CATEGORIES:studio"):
            self.assertIn(line, data)
        for private in ("Nüsse", "Freundin", "Studium", "NOTE", "X-TODO"):  # das Wissen bleibt in der App
            self.assertNotIn(private, data)
        self.assertEqual(got.text.count("404 Not Found"), 2)
        self.assertNotIn("Tom", got.text)
        everyone = self.dav("REPORT", "/dav/contacts/", '<c:addressbook-query xmlns:c="urn:ietf:params:xml:ns:carddav"><d:prop xmlns:d="DAV:"><d:getetag/></d:prop></c:addressbook-query>')
        self.assertEqual((everyone.text.count("<d:getetag>"), "BEGIN:VCARD" in everyone.text), (2, False))
        self.assertEqual(self.dav("REPORT", "/dav/contacts/", '<d:sync-collection xmlns:d="DAV:"/>').status_code, 403)

        card = self.dav("GET", f"/dav/contacts/{lea['id']}.vcf")
        self.assertEqual((card.status_code, card.headers["content-type"], card.text), (200, "text/vcard; charset=utf-8", data.replace("\n", "\r\n")))
        self.assertEqual(self.phone.get(f"/dav/contacts/{lea['id']}.vcf", headers={**self.auth, "If-None-Match": card.headers["etag"]}).status_code, 304)
        self.assertEqual(self.dav("GET", "/dav/contacts/999999.vcf").status_code, 404)
        self.assertEqual(self.dav("GET", "/dav/contacts/..%2f..%2fserver.py").status_code, 404)
        # Änderungen sieht das Handy am ctag und am ETag; ein neuer Eintrag ist keine Änderung der Karte
        s.create_contact_note(lea["id"], "Zieht um", None, "app")
        self.assertEqual((self.dav("GET", f"/dav/contacts/{lea['id']}.vcf").headers["etag"], ctag()), (card.headers["etag"], before))
        with unittest.mock.patch.object(s, "now_iso", lambda: "2031-01-01T10:00:00+01:00"):  # Änderungszeiten sind sekundengenau
            s.update_contact(lea["id"], city="Hamburg")
        self.assertNotEqual(self.dav("GET", f"/dav/contacts/{lea['id']}.vcf").headers["etag"], card.headers["etag"])
        changed = ctag()
        self.assertNotEqual(changed, before)
        s.delete_contacts([tom["id"]])
        self.assertNotEqual(ctag(), changed)

    def test_read_only(self):
        c = s.create_contact({"first_name": "Lea"}, "app")
        for method, path in (("PUT", f"/dav/contacts/{c['id']}.vcf"), ("PUT", "/dav/contacts/neu.vcf"), ("DELETE", f"/dav/contacts/{c['id']}.vcf"),
                             ("DELETE", "/dav/contacts/"), ("PROPPATCH", "/dav/contacts/"), ("MKCOL", "/dav/contacts/"), ("POST", "/dav/contacts/")):
            self.assertEqual(self.dav(method, path, "BEGIN:VCARD\r\nFN:Fremd\r\nEND:VCARD\r\n").status_code, 403, (method, path))
            self.assertEqual(self.dav(method, path, auth=False).status_code, 401)
        self.assertEqual([x["name"] for x in s.store.all_contacts()], ["Lea"])


class Suggestions(unittest.IsolatedAsyncioTestCase):
    """Die KI ist hier ein Platzhalter: Geprüft wird, was mit ihrer Antwort geschieht."""

    def setUp(self):
        wipe()
        s.store.set_setting("contact_distinct", "[]")

    async def test_suggestions_are_checked_and_reduced(self):
        s.create_contact({"first_name": "Mira", "tags": ["Kunden"]}, "app")
        c = s.create_contact({"first_name": "Lea", "city": "Hamburg", "company": "Studio", "tags": ["studio"]}, "app")
        with self.assertRaises(ToolError):
            await s.contact_suggestions(c["id"])  # ohne Einträge gibt es nichts abzulesen
        s.create_contact_note(c["id"], "Zieht nach Berlin, hat am 12.5. Geburtstag", None, "app")
        seen = {}

        async def fake(contact, tags, relations):
            seen.update(contact=contact, tags=tags)
            return {"fields": [{"field": "city", "value": " Berlin ", "why": "Zieht nach Berlin"}, {"field": "company", "value": "Studio", "why": "x"},
                               {"field": "birthday", "value": "12.05.", "why": "hat am 12.5. Geburtstag"}, {"field": "birthday", "value": "1990-01-01", "why": "x"},
                               {"field": "favorite", "value": "1", "why": "x"}, {"field": "nickname", "value": "", "why": "x"}, "Unsinn"],
                    "tags": ["#Studio", "kunden", "berlin", 7]}

        with unittest.mock.patch.object(s.agent, "suggest_contact", fake):
            out = await s.contact_suggestions(c["id"])
        self.assertEqual([(f["field"], f["value"], f["old"]) for f in out["fields"]], [("city", "Berlin", "Hamburg"), ("birthday", "--05-12", None)])
        self.assertEqual(out["tags"], ["Kunden", "berlin"])  # vorhandene Schreibweise, eigene Tags nicht noch einmal
        self.assertEqual(seen["contact"]["id"], c["id"])

    async def test_ai_duplicates_keep_only_new_plausible_groups(self):
        mk = lambda first, last="", **kw: s.create_contact({"first_name": first, "last_name": last, **kw}, "app")["id"]
        a, b = mk("Basti", "Meier"), mk("Sebastian", "Meier", city="Köln")
        c, d = mk("Lea", "Brandt", phones=["0171 1"]), mk("Lea neu", phones=["0171 1"])  # finden schon die Regeln
        e, f = mk("Oma"), mk("Helga")
        s.mark_distinct([e, f])

        async def fake(rows):
            return [{"ids": [a, b], "reason": "Basti ist die Kurzform von Sebastian"}, {"ids": [c, d], "reason": "x"},
                    {"ids": [e, f], "reason": "x"}, {"ids": [a, 999_999], "reason": "x"}, {"ids": [b], "reason": "x"}, "Unsinn"]

        with unittest.mock.patch.object(s.agent, "same_people", fake):
            out = await s.ai_duplicates()
        self.assertEqual([(g["ids"], g["keep"], g["reasons"]) for g in out], [([a, b], b, ["KI: Basti ist die Kurzform von Sebastian"])])


if __name__ == "__main__":
    unittest.main()
