"""Kalender-Abo und Gewohnheiten.

    uv run python -m unittest discover -s tests

Läuft gegen eine eigene, leere Datenbank in einem Wegwerf-Ordner (dieselbe wie die anderen Tests im Lauf).
"""

import asyncio
import os
import tempfile
import unittest
import unittest.mock
from datetime import date, datetime, timedelta

if "TODO_DB_PATH" not in os.environ:
    _dir = tempfile.TemporaryDirectory()
    os.environ.update(TODO_ACCESS_KEY="k" * 32, TODO_LOGIN_POW_BITS="12", TODO_DB_PATH=os.path.join(_dir.name, "test.db"),
                      TODO_FILE_DIR=os.path.join(_dir.name, "files"))

from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

from todo_mcp import cal, habits
from todo_mcp import server as s

TODAY = date(2027, 1, 12)


def day(offset: int = 0) -> str:
    return (TODAY + timedelta(days=offset)).isoformat()


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.web = TestClient(s.app, base_url="http://localhost:8000", follow_redirects=False)
        cls.web.post("/login", data={"key": "k" * 32, **s.pow.solve(s.pow.challenge())})
        cls.anon = TestClient(s.app, base_url="http://localhost:8000", follow_redirects=False)

    def setUp(self):
        for table in ("tasks", "quests", "sessions", "feeds", "habits", "habit_log"):
            s.store._x(f"DELETE FROM {table}")
        s._failed_logins.clear()
        patcher = unittest.mock.patch.object(s, "today", lambda: TODAY)
        patcher.start()
        self.addCleanup(patcher.stop)


class Feed(Base):
    def events(self, text: str) -> list[dict]:
        out = []
        for block in text.replace("\r\n ", "").split("BEGIN:VEVENT")[1:]:
            out.append(dict(line.split(":", 1) for line in block.split("\r\n") if ":" in line and not line.startswith("END")))
        return out

    def feed(self, **body) -> str:
        r = self.web.post("/api/feeds", json={"name": "Alles", **body})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["url"].removeprefix("http://localhost:8000")

    def test_which_day(self):
        s.add_task("Geplant", plan_date=day(2))
        s.add_task("Liegen geblieben", plan_date=day(-3))
        s.add_task("Frist", due_date=day(5), due_time="14:30")
        s.add_task("Beides gleich", plan_date=day(1), due_date=day(1), due_time="09:00")
        s.add_task("Beides verschieden", plan_date=day(1), due_date=day(4))
        s.add_task("Überfällig", due_date=day(-2))
        s.add_task("Überfällig, neu geplant", plan_date=day(3), due_date=day(-2))
        s.add_task("Ohne Datum")
        done = s.add_task("Erledigt", plan_date=day(0))
        s.complete_tasks([done["id"]])
        s.update_task(s.add_task("Zurückgestellt", plan_date=day(0))["id"], status="deferred")
        r = self.anon.get(self.feed())
        self.assertEqual((r.status_code, r.headers["content-type"]), (200, "text/calendar; charset=utf-8"))
        ev = {e["SUMMARY"]: e for e in self.events(r.text)}
        self.assertEqual(sorted(ev), sorted(["Geplant", "Liegen geblieben", "Fällig: Frist", "Beides gleich", "Beides verschieden",
                                             "Fällig: Beides verschieden", "Überfällig: Überfällig", "Überfällig\\, neu geplant (überfällig)"]))
        compact = lambda d: d.replace("-", "")
        self.assertEqual(ev["Geplant"]["DTSTART;VALUE=DATE"], compact(day(2)))
        self.assertEqual(ev["Geplant"]["DTEND;VALUE=DATE"], compact(day(3)))
        self.assertEqual(ev["Liegen geblieben"]["DTSTART;VALUE=DATE"], compact(day(0)))  # rutscht auf heute
        self.assertEqual(ev["Fällig: Frist"]["DTSTART"], compact(day(5)) + "T133000Z")  # 14:30 in Berlin, Winter
        self.assertEqual(ev["Fällig: Frist"]["DTEND"], compact(day(5)) + "T140000Z")
        self.assertEqual(ev["Beides gleich"]["DTSTART"], compact(day(1)) + "T080000Z")
        self.assertEqual(ev["Fällig: Beides verschieden"]["DTSTART;VALUE=DATE"], compact(day(4)))
        self.assertEqual(ev["Überfällig: Überfällig"]["DTSTART;VALUE=DATE"], compact(day(0)))
        self.assertTrue(all(e["TRANSP"] == "TRANSPARENT" and e["UID"].endswith("@localhost:8000") for e in ev.values()))
        self.assertEqual(len({e["UID"] for e in ev.values()}), len(ev))

    def test_projects_and_privacy(self):
        s.add_task("Angebot schreiben", plan_date=day(0), project="Firma", notes="geheime Notiz")
        s.add_task("Deck bauen", plan_date=day(0), project="Firma/Kunde")
        s.add_task("Zahnarzt", plan_date=day(0), project="Privat")
        s.add_task("Lose", plan_date=day(0))
        work = self.anon.get(self.feed(name="Arbeit", projects=["firma"])).text
        self.assertEqual(sorted(e["SUMMARY"] for e in self.events(work)), ["Angebot schreiben", "Deck bauen"])
        self.assertIn("X-WR-CALNAME:Arbeit", work)
        self.assertNotIn("geheim", work)
        self.assertEqual(len(self.events(self.anon.get(self.feed()).text)), 4)

    def test_long_titles_are_folded(self):
        s.add_task("Ä" * 120 + "; mit, Zeichen", plan_date=day(0))
        text = self.anon.get(self.feed()).text
        self.assertTrue(all(len(line.encode()) <= 75 for line in text.split("\r\n")))
        self.assertEqual(self.events(text)[0]["SUMMARY"], "Ä" * 120 + "\\; mit\\, Zeichen")

    def test_secret_address(self):
        path = self.feed()
        self.assertEqual(self.anon.get(path).status_code, 200)
        self.assertEqual(self.anon.get("/cal/" + "x" * 43 + ".ics").status_code, 404)
        self.assertEqual(self.anon.get("/cal/kurz.ics").status_code, 404)
        self.assertNotIn(path.split("/")[-1].removesuffix(".ics"), str(s.store._q("SELECT token_hash FROM feeds")[0]["token_hash"]))
        self.assertEqual(self.anon.post("/api/feeds", json={"name": "x"}).status_code, 401)
        self.assertEqual(self.web.post("/api/feeds", json={"name": "x"}, headers={"Origin": "https://fremd.example"}).status_code, 403)
        for bad in ({"name": ""}, {"name": "x", "projects": "Privat"}, {"name": "x", "projects": [""]}, {"name": "x" * 61}):
            self.assertEqual(self.web.post("/api/feeds", json=bad).status_code, 400, bad)
        etag = self.anon.get(path).headers["etag"]
        self.assertEqual(self.anon.get(path, headers={"If-None-Match": etag}).status_code, 304)
        listed = s.settings_payload()["feeds"]
        self.assertEqual([(f["name"], f["projects"]) for f in listed], [("Alles", [])])
        self.assertNotIn("token", str(listed))
        self.assertEqual(self.web.delete(f"/api/feeds/{listed[0]['id']}").status_code, 200)
        self.assertEqual(self.anon.get(path).status_code, 404)
        self.assertEqual(self.web.delete(f"/api/feeds/{listed[0]['id']}").status_code, 404)

    def test_guessing_is_slowed_down(self):
        with unittest.mock.patch.object(s.asyncio, "sleep", unittest.mock.AsyncMock()):
            for _ in range(10):
                self.assertEqual(self.anon.get("/cal/" + "y" * 43 + ".ics").status_code, 404)
            path = self.feed()
            self.assertEqual(self.anon.get(path).status_code, 404)  # gesperrt, auch mit richtiger Adresse

    def test_logout_everywhere_revokes(self):
        path = self.feed()
        s.store.delete_feeds()
        self.assertEqual(self.anon.get(path).status_code, 404)

    def test_unit(self):
        self.assertTrue(cal.in_projects("A/B", ["a"]) and cal.in_projects(None, []) and not cal.in_projects("Ab", ["a"]) and not cal.in_projects(None, ["a"]))


class Habits(Base):
    def test_check_and_amount(self):
        up = s.add_habit("Um 6 aufgestanden", start_date=day(-11), end_date=day(19), group="Januar-Challenge")
        med = s.add_habit("Meditieren", kind="amount", target=60, unit="min", start_date=day(-11))
        for i in range(-11, 0):
            s.log_habit(up["id"], done=i != -4, day=day(i))
        s.log_habit(up["id"], skipped=True, day=day(-2))
        first = s.log_habit(med["id"], amount=30)
        self.assertEqual((first["state"], first["value"], first["ratio"]), ("partial", 30, 0.5))
        second = s.log_habit(med["id"], amount=45)  # zählt dazu
        self.assertEqual((second["state"], second["value"], second["ratio"], second["streak"]), ("done", 75, 1, 1))
        self.assertEqual(s.log_habit(med["id"], amount=20, add=False)["value"], 20)
        self.assertEqual(s.log_habit(med["id"], amount=0, add=False)["state"], "missed")
        self.assertEqual(s.log_habit(med["id"], clear=True)["state"], "open")
        got = {h["name"]: h for h in s.list_habits()["habits"]}
        a = got["Um 6 aufgestanden"]
        # heute offen zählt nicht mit; der ausgesetzte Tag bricht die Serie nicht und zählt auch nicht
        self.assertEqual((a["state"], a["streak"], a["done_days"], a["counted_days"], a["group"]), ("open", 2, 9, 10, "Januar-Challenge"))
        self.assertEqual(s.log_habit(up["id"], done=True)["streak"], 3)
        self.assertEqual(s.list_habits(day(-4))["habits"][0]["state"], "missed")
        self.assertEqual(s.list_habits(day(-2))["habits"][0]["state"], "skipped")

    def test_focus_time_counts(self):
        quest = s.add_quest("Januar-Challenge")
        task = s.add_task("Meditieren", quest_id=quest["id"])
        other = s.add_task("Etwas anderes")
        med = s.add_habit("Meditieren", kind="amount", target=60, unit="min", quest_id=quest["id"])
        at = lambda h, m: datetime(2027, 1, 12, h, m, tzinfo=s.TZ).isoformat()
        s.store.insert_session(task["id"], at(6, 30), at(7, 0))
        s.store.insert_session(other["id"], at(8, 0), at(9, 0))
        now = s.list_habits()["habits"][0]
        self.assertEqual((now["state"], now["value"]), ("partial", 30))
        self.assertEqual(s.log_habit(med["id"], amount=30)["state"], "done")
        payload = self.web.get("/api/habits").json()
        self.assertEqual(payload["timer"], {str(med["id"]): {day(0): 30.0}})
        s.store.delete_quest(quest["id"])
        self.assertIsNone(s.store.get_habit(med["id"])["quest_id"])

    def test_bad_input(self):
        up = s.add_habit("Kein Alkohol", start_date=day(-2), end_date=day(5))
        med = s.add_habit("Lesen", kind="amount", target=20, unit="Seiten")
        for bad in (lambda: s.add_habit(" "), lambda: s.add_habit("x", kind="amount"), lambda: s.add_habit("x", kind="amount", target=0),
                    lambda: s.add_habit("x", start_date=day(3), end_date=day(1)), lambda: s.add_habit("x", quest_id=999),
                    lambda: s.log_habit(up["id"]), lambda: s.log_habit(med["id"], done=True), lambda: s.log_habit(up["id"], done=True, day=day(1)),
                    lambda: s.log_habit(up["id"], done=True, day=day(-5)), lambda: s.log_habit(999, done=True), lambda: s.log_habit(med["id"], amount=-1)):
            with self.assertRaises(ToolError):
                bad()

    def test_web(self):
        for method, path in (("GET", "/api/habits"), ("POST", "/api/habits"), ("PATCH", "/api/habits/1"), ("DELETE", "/api/habits/1"), ("PUT", f"/api/habits/1/log/{day()}")):
            self.assertEqual(self.anon.request(method, path).status_code, 401, path)
        made = self.web.post("/api/habits", json={"name": "  Vegan   gegessen ", "group": "Januar"}).json()["habits"]
        hid = made[0]["id"]
        self.assertEqual((made[0]["name"], made[0]["kind"], made[0]["group"]), ("Vegan gegessen", "check", "Januar"))
        self.assertEqual(self.web.post("/api/habits", json={"name": "x"}, headers={"Origin": "https://fremd.example"}).status_code, 403)
        def log(body, d=None):
            return self.web.put(f"/api/habits/{hid}/log/{d or day()}", json=body)

        self.assertEqual(log({"value": 1}).json()["log"], [[hid, day(), 1.0, 0]])
        self.assertEqual(log({"skipped": True}).json()["log"], [[hid, day(), None, 1]])
        self.assertEqual(log({"value": None}).json()["log"], [])
        for bad in ({"value": "ja"}, {"value": True}, {"wert": 1}, {"skipped": "ja"}):
            self.assertEqual(log(bad).status_code, 400, bad)
        self.assertEqual(log({"value": 1}, day(1)).status_code, 400)  # Zukunft
        self.assertEqual(log({"value": 1}, "heute").status_code, 400)
        self.assertEqual(self.web.patch(f"/api/habits/{hid}", json={"kind": "amount", "target": 5}).status_code, 400)
        self.assertEqual(self.web.patch(f"/api/habits/{hid}", json={"name": "Vegan", "archived": True}).json()["habits"][0]["archived"], True)
        self.assertEqual(s.list_habits()["habits"], [])
        log({"value": 1}, day(-1))
        self.assertEqual(self.web.delete(f"/api/habits/{hid}").json(), {"habits": [], "log": [], "timer": {}})
        self.assertEqual(self.web.delete(f"/api/habits/{hid}").status_code, 404)

    def test_live_and_reminder(self):
        seen = []
        s.store.listeners.append(lambda kind, ident: seen.append(kind))
        self.addCleanup(s.store.listeners.pop)
        h = s.add_habit("Kein Zucker")
        s.log_habit(h["id"], done=True)
        self.assertEqual(set(seen), {"habits"})
        self.assertEqual(s.live._payload({"habits": {h["id"]}})["habits"], True)

        self.assertEqual(self.web.patch("/api/settings", json={"habit_reminder": "21:30"}).json()["habit_reminder"], "21:30")
        for bad in ({"habit_reminder": "25:00"}, {"habit_reminder": 21}, {}, {"anderes": 1}):
            self.assertEqual(self.web.patch("/api/settings", json=bad).status_code, 400, bad)
        sent = []

        async def fake(title, body, url="/", tag=None):
            sent.append((title, body, url))
            return 1

        at = lambda hh, mm: datetime(2027, 1, 12, hh, mm, tzinfo=s.TZ)
        with unittest.mock.patch.object(s.push, "send", fake):
            asyncio.run(s.push._habit_reminder(at(21, 0)))   # zu früh
            asyncio.run(s.push._habit_reminder(at(21, 40)))  # nichts offen
            self.assertEqual(sent, [])
            s.add_habit("Meditieren", kind="amount", target=60, unit="min")
            asyncio.run(s.push._habit_reminder(at(21, 45)))
            asyncio.run(s.push._habit_reminder(at(21, 50)))  # nur einmal am Tag
        self.assertEqual(sent, [("Tagesabschluss: 1 Gewohnheit offen", "Meditieren", "/#habits")])
        self.assertEqual(self.web.patch("/api/settings", json={"habit_reminder": ""}).json()["habit_reminder"], "")
        s.store._x("DELETE FROM sent_notifications WHERE key LIKE 'habits:%'")

    def test_unit(self):
        h = {"kind": "amount", "target": 60, "unit": "min", "quest_id": 1, "archived": False, "start_date": None, "end_date": "2027-01-31"}
        self.assertEqual(habits.state(h, None, 0)["state"], "open")
        self.assertEqual(habits.state(h, None, 90), {"state": "done", "value": 90, "ratio": 1})
        self.assertTrue(habits.timed(h) and not habits.timed({**h, "unit": "Seiten"}) and not habits.timed({**h, "quest_id": None}))
        self.assertTrue(habits.active(h, "2027-01-31") and not habits.active(h, "2027-02-01") and not habits.active({**h, "archived": True}, "2027-01-01"))


if __name__ == "__main__":
    unittest.main()
