"""Zugriffsschutz: Jede Route verlangt eine Anmeldung, Schreibendes die eigene Herkunft; Anmeldeprotokoll.

    uv run python -m unittest discover -s tests
"""

import asyncio
import os
import re
import tempfile
import unittest
import unittest.mock

if "TODO_DB_PATH" not in os.environ:
    _dir = tempfile.TemporaryDirectory()
    os.environ.update(TODO_ACCESS_KEY="k" * 32, TODO_LOGIN_POW_BITS="12", TODO_DB_PATH=os.path.join(_dir.name, "test.db"),
                      TODO_FILE_DIR=os.path.join(_dir.name, "files"))

from starlette.routing import Route
from starlette.testclient import TestClient

from todo_mcp import server as s
from todo_mcp import totp

BASE = "http://localhost:8000"
# Ohne Anmeldung erreichbar – jede weitere Ausnahme muss hier bewusst eingetragen werden
PUBLIC = {
    "/healthz", "/login", "/logout", "/share", "/manifest.webmanifest", "/sw.js", "/icons/{name:str}", "/oauth/login",
    "/.well-known/carddav",                  # leitet nur weiter
    "/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource/mcp",
    "/authorize", "/token", "/register", "/revoke",  # OAuth des MCP-SDK
}
# Eigene Anmeldung statt Cookie
OWN_AUTH = {"/mcp": 401, "/cal/{name:str}": 404, "/dav/": 401, "/dav/contacts/": 401, "/dav/contacts/{name:str}": 401}


def fill(path: str) -> str:
    return re.sub(r"\{[a-z_]+:int\}", "1", re.sub(r"\{(day|name|action):str\}", "2026-01-01", path))


class Access(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.anon = TestClient(s.app, base_url=BASE, follow_redirects=False)
        cls.web = TestClient(s.app, base_url=BASE, follow_redirects=False)
        cls.web.post("/login", data={"key": "k" * 32, **s.pow.solve(s.pow.challenge())})

    def setUp(self):
        s._failed_logins.clear()
        s._code_failures.clear()

    def test_every_route_needs_a_login(self):
        seen = 0
        for route in s.app.routes:
            if not isinstance(route, Route):
                continue
            for method in sorted((route.methods or {"GET", "POST"}) - {"HEAD", "OPTIONS"}):
                seen += 1
                if route.path in PUBLIC:
                    continue
                with self.subTest(route=route.path, method=method):
                    r = self.anon.request(method, fill(route.path))
                    if route.path in OWN_AUTH:
                        self.assertEqual(r.status_code, OWN_AUTH[route.path])
                    elif route.path == "/" and method == "PROPFIND":
                        self.assertEqual(r.status_code, 401)
                    elif r.status_code == 303:
                        self.assertEqual(r.headers["location"], "/login")
                    else:
                        self.assertEqual(r.status_code, 401)
        self.assertGreater(seen, 80)

    def test_writes_need_the_own_origin(self):
        for route in s.app.routes:
            if not isinstance(route, Route) or not route.path.startswith("/api/"):
                continue
            for method in sorted((route.methods or {"POST"}) - {"HEAD", "OPTIONS", "GET"}):
                with self.subTest(route=route.path, method=method):
                    r = self.web.request(method, fill(route.path), headers={"Origin": "https://fremd.example"}, json={})
                    self.assertEqual(r.status_code, 403)
                    r = self.web.request(method, fill(route.path), headers={"Sec-Fetch-Site": "cross-site"}, json={})
                    self.assertEqual(r.status_code, 403)

    def test_headers_and_cookie(self):
        r = self.web.get("/")
        self.assertEqual(r.status_code, 200)
        csp = r.headers["content-security-policy"]
        self.assertIn("script-src 'sha256-", csp)
        self.assertNotIn("unsafe-inline", csp.split("script-src")[1].split(";")[0])
        self.assertNotIn("unsafe-eval", csp)
        for part in ("object-src 'none'", "base-uri 'none'", "frame-ancestors 'self'", "form-action 'self'"):
            self.assertIn(part, csp)
        self.assertEqual((r.headers["x-content-type-options"], r.headers["x-frame-options"], r.headers["referrer-policy"]),
                         ("nosniff", "SAMEORIGIN", "same-origin"))
        fresh = TestClient(s.app, base_url=BASE, follow_redirects=False).post("/login", data={"key": "k" * 32, **s.pow.solve(s.pow.challenge())})
        cookie = fresh.headers["set-cookie"].lower()
        self.assertTrue("httponly" in cookie and "samesite=lax" in cookie)
        self.assertEqual(self.anon.get("/", headers={"Cookie": f"{s.SESSION_COOKIE}=9999999999.{'0' * 64}"}).status_code, 303)
        self.assertEqual(self.anon.get("/healthz").json(), {"ok": True})
        out = TestClient(s.app, base_url=BASE, follow_redirects=False).post("/logout")
        self.assertEqual((out.status_code, out.headers["clear-site-data"]), (303, '"cache", "storage"'))
        self.assertEqual(self.anon.post("/api/tasks", content=b"x" * (s.MAX_BODY + 1)).status_code, 413)

    def test_wrong_key_is_slowed_down(self):
        with unittest.mock.patch.object(s.asyncio, "sleep", unittest.mock.AsyncMock()):
            client = TestClient(s.app, base_url=BASE, follow_redirects=False)
            for _ in range(10):
                self.assertEqual(client.post("/login", data={"key": "falsch", **s.pow.solve(s.pow.challenge())}).status_code, 401)
            self.assertIn("Zu viele", client.post("/login", data={"key": "k" * 32, **s.pow.solve(s.pow.challenge())}).text)
            self.assertEqual(client.post("/login", data={"key": "k" * 32, **s.pow.solve(s.pow.challenge())}, headers={"Origin": "https://fremd.example"}).status_code, 403)
            # der Ablage-Token zählt getrennt und sperrt die Anmeldung nicht
            s._failed_logins.clear()
            for _ in range(10):
                self.assertEqual(client.post("/api/drops", json={"text": "x"}, headers={"Authorization": "Bearer falsch"}).status_code, 401)
            self.assertEqual(client.post("/login", data={"key": "k" * 32, **s.pow.solve(s.pow.challenge())}).status_code, 303)

    def test_login_needs_the_proof_of_work(self):
        fresh = lambda: TestClient(s.app, base_url=BASE, follow_redirects=False)
        page = fresh().get("/login")
        self.assertIn(f"script-src '{s.proof.SCRIPT_HASH}'", page.headers["content-security-policy"])
        self.assertIn('name="pow_salt"', page.text)
        self.assertIn(s.proof.SCRIPT, page.text)
        # ohne oder mit falscher Lösung wird der Key gar nicht erst geprüft – und nichts als Fehlversuch gezählt
        task = s.pow.challenge()
        solved = s.pow.solve(task)
        wrong = str(next(n for n in range(10**6) if not s.proof.solved(task["pow_salt"], str(n), s.pow.bits)))
        for fields in ({}, {**task, "pow_nonce": wrong}, {**solved, "pow_sig": "0" * 64}, {**solved, "pow_expires": "1"},
                       {**solved, "pow_expires": str(int(solved["pow_expires"]) + 1)}, {**solved, "pow_salt": "ab" * 16}):
            r = fresh().post("/login", data={"key": "k" * 32, **fields})
            self.assertEqual(r.status_code, 401, fields)
            self.assertIn("Sicherheitsprüfung", r.text)
        self.assertEqual(s._failed_logins, {})
        self.assertEqual(fresh().post("/login", data={"key": "k" * 32, **solved}).status_code, 303)
        again = fresh().post("/login", data={"key": "k" * 32, **solved})  # jede Lösung gilt einmal
        self.assertEqual(again.status_code, 401)
        # eine Aufgabe eines anderen Schwierigkeitsgrads passt nicht
        other = s.proof.Pow(8)
        self.assertFalse(s.pow.verify(other.solve(other.challenge())))
        self.assertTrue(s.proof.Pow(0).verify({}))

    def test_login_log_and_notice(self):
        s.store._x("DELETE FROM logins")
        sent = []

        async def fake(title, body, url="/", tag=None):
            sent.append((title, tag))
            return 1

        with unittest.mock.patch.object(s.push, "send", fake):
            for agent in ("Mozilla/5.0 (iPhone) Safari/605", "Mozilla/5.0 (iPhone) Safari/605", "Mozilla/5.0 (Windows NT 10.0) Chrome/130"):
                r = TestClient(s.app, base_url=BASE, follow_redirects=False).post("/login", data={"key": "k" * 32, **s.pow.solve(s.pow.challenge())}, headers={"User-Agent": agent})
                self.assertEqual(r.status_code, 303)
            TestClient(s.app, base_url=BASE, follow_redirects=False).post("/login", data={"key": "falsch", **s.pow.solve(s.pow.challenge())})
        logins = self.web.get("/api/security").json()["logins"]
        self.assertEqual([entry["agent"] for entry in logins], ["Chrome · Windows", "Safari · iPhone", "Safari · iPhone"])
        self.assertEqual({entry["kind"] for entry in logins}, {"web"})
        self.assertEqual(sent, [("Neue Anmeldung", "login")] * 2)  # dasselbe Gerät meldet sich nur einmal
        for i in range(60):
            s.store.add_login(s.now_iso(), "web", "10.0.0.1", f"Gerät {i}")
        self.assertEqual(s.store._q("SELECT COUNT(*) AS n FROM logins")[0]["n"], 50)

    def test_push_only_to_push_services(self):
        s.store._x("DELETE FROM push_subscriptions")
        keys = {"p256dh": "a" * 87, "auth": "b" * 22}
        for bad in ("https://intern.example/hook", "http://fcm.googleapis.com/x", "https://googleapis.com.fremd.example/x", "https://fcm.googleapis.com/" + "x" * 1000):
            self.assertEqual(self.web.post("/api/push", json={"endpoint": bad, "keys": keys}).status_code, 400, bad)
        self.assertEqual(self.web.post("/api/push", json={"endpoint": "https://fcm.googleapis.com/fcm/send/x", "keys": {**keys, "auth": 5}}).status_code, 400)
        for good in ("https://fcm.googleapis.com/fcm/send/abc", "https://web.push.apple.com/abc", "https://updates.push.services.mozilla.com/wpush/v2/abc"):
            self.assertEqual(self.web.post("/api/push", json={"endpoint": good, "keys": keys}).status_code, 200, good)
        for i in range(30):
            s.store.add_subscription(f"https://fcm.googleapis.com/fcm/send/{i}", "p", "a", None)
        self.assertLessEqual(len(s.store.subscriptions()), 20)
        s.store._x("DELETE FROM push_subscriptions")

    def test_second_factor_brake_is_shared(self):
        secret_before = s.store.get_setting("session_secret")  # Einschalten meldet alle anderen ab
        setup = self.web.post("/api/security/2fa-setup").json()
        code = totp._code(setup["secret"], int(s.time.time() // 30))
        try:
            self.assertEqual(self.web.post("/api/security/2fa-enable", json={"code": code}).status_code, 200)
            with unittest.mock.patch.object(s.asyncio, "sleep", unittest.mock.AsyncMock()):
                for _ in range(s.MAX_CODE_FAILURES):
                    self.assertEqual(self.web.post("/api/security/2fa-disable", json={"code": "000000"}).status_code, 400)
                # gesperrt: auch der richtige nächste Code geht jetzt nicht mehr durch – weder hier noch beim Anmelden
                nxt = totp._code(setup["secret"], int(s.time.time() // 30) + 1)
                self.assertEqual(self.web.post("/api/security/2fa-disable", json={"code": nxt}).status_code, 400)
                self.assertTrue(s.auth.two_factor_enabled())
                # mit 2FA ist der Key allein kein Zugang mehr zum MCP-Endpunkt
                self.assertIsNone(asyncio.run(s.auth.load_access_token("k" * 32)))
        finally:
            s.auth.disable_two_factor()
            s._code_failures.clear()
            s.store.set_setting("session_secret", secret_before)
            self.web.post("/login", data={"key": "k" * 32, **s.pow.solve(s.pow.challenge())})
        self.assertFalse(s.auth.two_factor_enabled())


if __name__ == "__main__":
    unittest.main()
