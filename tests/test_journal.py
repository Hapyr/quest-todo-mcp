"""Journal: ein Eintrag je Tag mit Text, Fotos und verknüpften Menschen.

    uv run python -m unittest discover -s tests

Läuft gegen eine eigene, leere Datenbank in einem Wegwerf-Ordner (dieselbe wie die anderen Tests im Lauf).
"""

import io
import os
import tempfile
import unittest
import unittest.mock
from datetime import timedelta

if "TODO_DB_PATH" not in os.environ:
    _dir = tempfile.TemporaryDirectory()
    os.environ.update(TODO_ACCESS_KEY="k" * 32, TODO_LOGIN_POW_BITS="12", TODO_DB_PATH=os.path.join(_dir.name, "test.db"),
                      TODO_FILE_DIR=os.path.join(_dir.name, "files"))

from PIL import Image
from starlette.testclient import TestClient

from todo_mcp import journal
from todo_mcp import server as s

DAY = "2026-03-14"


def photo(size=(1200, 800), fmt="JPEG") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (200, 120, 40)).save(out, fmt)
    return out.getvalue()


class Journal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.web = TestClient(s.app, base_url="http://localhost:8000", follow_redirects=False)
        cls.web.post("/login", data={"key": "k" * 32, **s.pow.solve(s.pow.challenge())})

    def setUp(self):
        for table in ("journal", "journal_photos", "journal_people", "contacts", "contact_notes"):
            s.store._x(f"DELETE FROM {table}")
        for leftover in s.files.dir.iterdir():
            leftover.unlink()
        s._failed_logins.clear()

    def put(self, day, text, **more):
        return self.web.put(f"/api/journal/{day}", json={"text": text, **more})

    def upload(self, day, *pictures):
        return self.web.post(f"/api/journal/{day}/photos", files=[("files", (f"bild{i}.jpg", data, "image/jpeg")) for i, data in enumerate(pictures)])

    def test_only_signed_in(self):
        anon = TestClient(s.app, base_url="http://localhost:8000", follow_redirects=False)
        self.put(DAY, "geheim")
        photo_id = self.upload(DAY, photo()).json()["photos"][0]["id"]
        for method, path in (("GET", "/api/journal"), ("GET", f"/api/journal/{DAY}"), ("PUT", f"/api/journal/{DAY}"), ("DELETE", f"/api/journal/{DAY}"),
                             ("POST", f"/api/journal/{DAY}/photos"), ("POST", f"/api/journal/{DAY}/people"),
                             ("GET", f"/journal/photos/{photo_id}"), ("GET", f"/journal/photos/{photo_id}/thumb"), ("DELETE", f"/api/journal/photos/{photo_id}")):
            self.assertEqual(anon.request(method, path).status_code, 401, (method, path))
        # Schreiben nur von der eigenen Seite
        self.assertEqual(self.web.put(f"/api/journal/{DAY}", json={"text": "x"}, headers={"Origin": "https://fremd.example"}).status_code, 403)
        self.assertEqual(self.web.get(f"/api/journal/{DAY}").json()["text"], "geheim")

    def test_write_read_and_empty_days_vanish(self):
        empty = self.web.get(f"/api/journal/{DAY}").json()
        self.assertEqual((empty["text"], empty["updated_at"], empty["photos"], empty["people"]), ("", None, [], []))
        saved = self.put(DAY, "## Samstag\r\n\r\nMit **Lea** am See.\n\n- Boot\n- Eis\n").json()
        self.assertEqual(saved["text"], "## Samstag\n\nMit **Lea** am See.\n\n- Boot\n- Eis")
        listing = self.web.get("/api/journal").json()
        self.assertEqual(listing["days"], [DAY])
        self.assertEqual(listing["entries"][0]["excerpt"], "Samstag Mit Lea am See. Boot Eis")
        self.assertNotIn("text", listing["entries"][0])
        self.put(DAY, "   ")
        self.assertEqual(self.web.get("/api/journal").json()["entries"], [])
        self.assertIsNone(self.web.get(f"/api/journal/{DAY}").json()["updated_at"])

    def test_rejects_bad_input(self):
        tomorrow = (s.today() + timedelta(days=1)).isoformat()
        far = (s.today() + timedelta(days=2)).isoformat()
        self.assertEqual(self.put(tomorrow, "Zeitzonen dürfen einen Tag voraus sein").status_code, 200)
        for day, body in ((far, {"text": "Zukunft"}), ("2026-02-30", {"text": "x"}), ("heute", {"text": "x"}), (DAY, {"text": 5}), (DAY, {}), (DAY, {"text": "x" * (journal.MAX_TEXT + 1)}),
                          (DAY, {"text": "x", "base": 7})):
            self.assertEqual(self.web.put(f"/api/journal/{day}", json=body).status_code, 400, (day, str(body)[:30]))
        self.assertEqual(self.web.put(f"/api/journal/{DAY}", content=b"[1]", headers={"Content-Type": "application/json"}).status_code, 400)
        self.assertEqual(self.web.get("/api/journal?before=quatsch").status_code, 400)
        self.assertEqual(self.web.get("/api/journal?contact=x").status_code, 400)

    def test_edit_from_two_devices_is_not_overwritten(self):
        with unittest.mock.patch.object(s, "now_iso", lambda: "2026-03-14T20:00:00+01:00"):
            first = self.put(DAY, "Am Laptop").json()
        with unittest.mock.patch.object(s, "now_iso", lambda: "2026-03-14T21:00:00+01:00"):
            phone = self.put(DAY, "Am Handy weitergeschrieben", base=first["updated_at"]).json()
        late = self.put(DAY, "Am Laptop, alte Fassung", base=first["updated_at"])  # der Laptop kennt die Änderung nicht
        self.assertEqual((late.status_code, late.json()["current"]["text"]), (409, "Am Handy weitergeschrieben"))
        self.assertEqual(self.web.get(f"/api/journal/{DAY}").json()["text"], "Am Handy weitergeschrieben")
        self.assertEqual(self.put(DAY, "Am Handy weitergeschrieben", base=first["updated_at"]).status_code, 200)  # gleicher Text: kein Streit
        self.assertEqual(self.put(DAY, "Bewusst überschrieben").json()["text"], "Bewusst überschrieben")  # ohne base
        self.assertEqual(self.put(DAY, "Und weiter", base=phone["updated_at"]).status_code, 409)
        # Ein Tag, den es beim Laden noch nicht gab, inzwischen aber schon
        self.assertEqual(self.put("2026-03-15", "Handy").status_code, 200)
        self.assertEqual(self.put("2026-03-15", "Laptop", base=None).status_code, 409)

    def test_photos(self):
        res = self.upload(DAY, photo((4000, 3000)), photo((600, 900), "PNG"))
        self.assertEqual(res.status_code, 200)
        first, second = res.json()["photos"]
        self.assertEqual(((first["width"], first["height"]), (second["width"], second["height"])), ((1920, 1440), (600, 900)))  # große Fotos werden verkleinert
        full, thumb = self.web.get(f"/journal/photos/{first['id']}"), self.web.get(f"/journal/photos/{first['id']}/thumb")
        self.assertEqual((full.status_code, full.headers["content-type"], thumb.headers["content-type"]), (200, "image/jpeg", "image/jpeg"))
        self.assertEqual(Image.open(io.BytesIO(thumb.content)).size, (640, 480))
        self.assertIn("sandbox", full.headers["content-security-policy"])
        # Ein Tag nur mit Fotos ist ein Eintrag
        entry = self.web.get("/api/journal").json()["entries"][0]
        self.assertEqual((entry["day"], entry["excerpt"], len(entry["photos"])), (DAY, "", 2))
        stored = [p["stored"] for p in s.store._q("SELECT stored FROM journal_photos")]
        self.assertTrue(all(s.files.path(x).is_file() and s.files.path(x, thumb=True).is_file() for x in stored))
        # Nur Bilder, und nicht beliebig viele
        self.assertEqual(self.web.post(f"/api/journal/{DAY}/photos", files=[("files", ("a.pdf", b"%PDF-1.4 kein Bild", "application/pdf"))]).status_code, 400)
        self.assertEqual(self.web.post(f"/api/journal/{DAY}/photos", files=[("files", ("a.txt", b"hallo", "text/plain"))]).status_code, 400)
        self.assertEqual(self.web.post(f"/api/journal/{DAY}/photos", data={"x": "1"}).status_code, 400)
        with unittest.mock.patch.object(journal, "MAX_PHOTOS", 3):
            self.assertEqual(self.upload(DAY, photo(), photo()).status_code, 400)
        self.assertEqual(len(list(s.files.dir.iterdir())), 4)  # abgelehnte Dateien bleiben nicht auf der Platte
        # Löschen nimmt die Datei mit; das letzte Foto eines Tages ohne Text nimmt den Tag mit
        left = self.web.delete(f"/api/journal/photos/{first['id']}").json()
        self.assertEqual([p["id"] for p in left["photos"]], [second["id"]])
        self.assertEqual(self.web.get(f"/journal/photos/{first['id']}").status_code, 404)
        self.assertEqual(self.web.delete(f"/api/journal/photos/{first['id']}").status_code, 404)
        self.web.delete(f"/api/journal/photos/{second['id']}")
        self.assertEqual((self.web.get("/api/journal").json()["days"], list(s.files.dir.iterdir())), ([], []))

    def test_people(self):
        lea = s.create_contact({"first_name": "Lea", "last_name": "Brandt"}, "app")["id"]
        tom = s.create_contact({"first_name": "Tom"}, "app")["id"]
        def link(day, contact_id, state):
            return self.web.post(f"/api/journal/{day}/people", json={"contact_id": contact_id, "state": state})

        self.put(DAY, "Mit Lea und Tom am See")
        self.assertEqual(link(DAY, lea, "linked").json()["people"], [lea])
        day = link(DAY, tom, "dismissed").json()  # „nicht gemeint“ wird gemerkt, zählt aber nicht als Verknüpfung
        self.assertEqual((day["people"], day["dismissed"]), ([lea], [tom]))
        self.put("2026-03-10", "Anruf von Lea")
        link("2026-03-10", lea, "linked")
        listing = self.web.get("/api/journal").json()
        self.assertEqual((listing["counts"], listing["entries"][0]["people"]), ({str(lea): 2}, [lea]))
        self.assertEqual([e["day"] for e in self.web.get(f"/api/journal?contact={lea}").json()["entries"]], [DAY, "2026-03-10"])
        self.assertEqual(self.web.get(f"/api/journal?contact={tom}").json()["entries"], [])
        self.assertEqual(link(DAY, tom, "none").json()["dismissed"], [])
        for body in ({"contact_id": 999999, "state": "linked"}, {"contact_id": lea, "state": "vielleicht"}, {"contact_id": "1", "state": "linked"}, {"state": "linked"}):
            self.assertIn(self.web.post(f"/api/journal/{DAY}/people", json=body).status_code, (400, 404), body)
        # Verknüpfen ohne Text legt den Tag an, Entfernen nimmt ihn wieder weg
        link("2026-03-01", tom, "linked")
        self.assertIn("2026-03-01", self.web.get("/api/journal").json()["days"])
        link("2026-03-01", tom, "none")
        self.assertNotIn("2026-03-01", self.web.get("/api/journal").json()["days"])
        self.assertEqual(link("2026-03-02", tom, "dismissed").json()["dismissed"], [])  # an einem leeren Tag gibt es nichts abzulehnen

    def test_merged_and_deleted_contacts(self):
        a = s.create_contact({"first_name": "Lea", "last_name": "Brandt"}, "app")["id"]
        b = s.create_contact({"first_name": "Lea", "last_name": "Brandt", "city": "Kiel"}, "app")["id"]
        for day, text, contact_id in ((DAY, "See", a), ("2026-03-10", "Anruf", b), ("2026-03-11", "", b)):
            if text:
                self.put(day, text)
            self.web.post(f"/api/journal/{day}/people", json={"contact_id": contact_id, "state": "linked"})
        self.web.post(f"/api/journal/{DAY}/people", json={"contact_id": b, "state": "dismissed"})
        s.merge_contacts(a, [b])
        self.assertEqual([e["day"] for e in self.web.get(f"/api/journal?contact={a}").json()["entries"]], [DAY, "2026-03-11", "2026-03-10"])
        self.assertEqual(self.web.get(f"/api/journal/{DAY}").json()["dismissed"], [])
        s.delete_contacts([a])
        listing = self.web.get("/api/journal").json()
        self.assertEqual((listing["days"], listing["counts"]), (["2026-03-10", DAY], {}))  # der Tag nur mit der Verknüpfung ist mit weg

    def test_list_pages_search_and_echo(self):
        with unittest.mock.patch.object(journal, "PAGE", 3):
            for i in range(1, 8):
                self.put(f"2026-01-0{i}", f"Tag {i}" + (" mit Grüßen aus KÖLN" if i in (2, 5) else ""))
            first = self.web.get("/api/journal").json()
            self.assertEqual(([e["day"][-2:] for e in first["entries"]], first["more"], len(first["days"])), (["07", "06", "05"], True, 7))
            second = self.web.get(f"/api/journal?before={first['entries'][-1]['day']}").json()
            self.assertEqual(([e["day"][-2:] for e in second["entries"]], second["more"], "days" in second), (["04", "03", "02"], True, False))
            last = self.web.get("/api/journal?before=2026-01-02").json()
            self.assertEqual(([e["day"][-2:] for e in last["entries"]], last["more"]), (["01"], False))
            found = self.web.get("/api/journal?q=köln hamburg").json()  # alle Wörter müssen vorkommen
            self.assertEqual(found["entries"], [])
            found = self.web.get("/api/journal?q=köln GRÜSSEN").json()  # Groß und klein ist gleich, auch bei Umlauten und ß
            self.assertEqual([e["day"][-2:] for e in found["entries"]], ["05", "02"])
        self.put("2025-01-05", "Vor einem Jahr: Schnee")
        self.put("2023-01-05", "")
        self.put("2027-01-05" if s.today().isoformat() >= "2027-01-04" else "2024-01-05", "Anderes Jahr")
        echo = self.web.get("/api/journal/2026-01-05").json()["echo"]
        self.assertEqual(echo[0], {**echo[0], "day": "2025-01-05", "excerpt": "Vor einem Jahr: Schnee"})
        self.assertTrue(all(e["day"] < "2026-01-05" for e in echo))

    def test_delete_day(self):
        tom = s.create_contact({"first_name": "Tom"}, "app")["id"]
        self.put(DAY, "weg damit")
        self.upload(DAY, photo())
        self.web.post(f"/api/journal/{DAY}/people", json={"contact_id": tom, "state": "linked"})
        gone = self.web.delete(f"/api/journal/{DAY}").json()
        self.assertEqual((gone["text"], gone["photos"], gone["people"], gone["updated_at"]), ("", [], [], None))
        self.assertEqual((self.web.get("/api/journal").json()["days"], list(s.files.dir.iterdir())), ([], []))
        self.assertEqual(s.store._q("SELECT COUNT(*) AS n FROM journal_people")[0]["n"], 0)

    def test_excerpt_drops_the_markup(self):
        self.assertEqual(journal.plain("## Titel\n\n> Zitat *kursiv*\n1. eins\n- **zwei** mal\\* Stern, snake_case bleibt"),
                         "Titel Zitat kursiv eins zwei mal* Stern, snake_case bleibt")
        long = journal.excerpt("Wort " * 200)
        self.assertTrue(len(long) <= journal.EXCERPT + 2 and long.endswith(" …"))

    def test_live_event_names_the_day(self):
        seen = []
        s.store.listeners.append(lambda kind, ident: seen.append((kind, ident)))
        try:
            self.put(DAY, "x")
        finally:
            s.store.listeners.pop()
        self.assertIn(("journal", DAY), seen)
        self.assertEqual(s.live._payload({"journal": {DAY}})["journal"], [DAY])


    def test_claude_reads_and_writes(self):
        from mcp.server.mcpserver.exceptions import ToolError
        lea = s.add_contact(first_name="Lea", last_name="Brandt")["id"]
        first = s.write_journal("Mit Lea am See.", day=DAY, contact_ids=[lea])
        self.assertEqual((first["text"], first["people"], first["weekday"]), ("Mit Lea am See.", [{"contact_id": lea, "name": "Lea Brandt"}], "Samstag"))
        self.assertEqual(s.write_journal("Abends gekocht.", day=DAY)["text"], "Mit Lea am See.\n\nAbends gekocht.")  # hängt an
        self.assertEqual(s.write_journal("## Neu", day=DAY, mode="replace")["text"], "## Neu")
        self.assertEqual(s.get_journal(DAY)["people"][0]["contact_id"], lea)
        self.assertEqual(s.get_journal("2026-03-15"), {"day": "2026-03-15", "exists": False})
        s.write_journal("Früher: Regen in Kiel.", day="2026-03-01")
        self.assertEqual([e["day"] for e in s.list_journal()["entries"]], [DAY, "2026-03-01"])
        self.assertEqual([e["day"] for e in s.list_journal(search="regen KIEL")["entries"]], ["2026-03-01"])
        self.assertEqual([e["day"] for e in s.list_journal(contact_id=lea)["entries"]], [DAY])
        self.assertEqual([e["day"] for e in s.list_journal(until="2026-03-10")["entries"]], ["2026-03-01"])
        self.assertEqual(s.list_journal(since="2026-03-02")["entries"][0]["excerpt"], "Neu")
        self.assertNotIn("people", s.link_journal_people(DAY, remove_ids=[lea]))
        self.assertEqual(len(s.link_journal_people(DAY, add_ids=[lea])["people"]), 1)
        far = (s.today() + timedelta(days=3)).isoformat()
        for bad in (lambda: s.write_journal("x", day=far), lambda: s.write_journal("  ", day=DAY), lambda: s.write_journal("x", day=DAY, contact_ids=[99999]),
                    lambda: s.write_journal("x" * journal.MAX_TEXT, day=DAY), lambda: s.link_journal_people("2026-03-20", add_ids=[lea]), lambda: s.get_journal("gestern")):
            with self.assertRaises(ToolError):
                bad()
        self.assertEqual(s.get_journal(DAY)["text"], "## Neu")

if __name__ == "__main__":
    unittest.main()
