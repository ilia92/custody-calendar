"""Single sign-on tests against a small fake OpenID Connect provider.

Run:  python3 -m unittest discover tests -v
"""

import base64
import hashlib
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

sys.argv = sys.argv[:1]          # server.py reads a port from argv[1] at import time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import server  # noqa: E402


class FakeProvider(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        base = self.server.base
        self._json(200, {"issuer": base, "authorization_endpoint": base + "/authorize",
                         "token_endpoint": base + "/token"})

    def do_POST(self):
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
        auth = self.server.auth
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        basic = "Basic " + base64.b64encode(b"cal:s3cret").decode()
        if (form["code"] != "good" or challenge != auth["code_challenge"]
                or self.headers.get("Authorization") != basic or form["redirect_uri"] != auth["redirect_uri"]):
            self._json(400, {"error": "invalid_grant"}); return
        claims = {"iss": self.server.base, "aud": "cal", "sub": "sub-anna", "nonce": auth["nonce"],
                  "exp": time.time() + 60, **self.server.claims}
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
        self._json(200, {"id_token": f"e30.{payload}.sig"})


class SsoTest(unittest.TestCase):
    def setUp(self):
        self.idp = ThreadingHTTPServer(("127.0.0.1", 0), FakeProvider)
        self.idp.base = f"http://127.0.0.1:{self.idp.server_address[1]}"
        self.idp.claims = {}
        self.tmp = tempfile.mkdtemp()
        server.CONFIG_PATH = os.path.join(self.tmp, "config.json")
        server.DATA_PATH = os.path.join(self.tmp, "data.json")
        server.HOLIDAYS_PATH = os.path.join(self.tmp, "holidays.json")
        server.Handler.log_message = lambda *a: None
        server.load_data()
        self.httpd = server.ThreadedHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.configure()
        for s in (self.idp, self.httpd):
            threading.Thread(target=s.serve_forever, daemon=True).start()

    def tearDown(self):
        for s in (self.idp, self.httpd):
            s.shutdown()
            s.server_close()
        shutil.rmtree(self.tmp)

    def configure(self, sso=True, links=None):
        cfg = {"parents": {"mum": {"username": "anna", "password_hash": server.hash_password("pw")},
                           "dad": {"username": "martin", "password_hash": server.hash_password("pw")}}}
        if sso:
            cfg["oidc"] = {"issuer": self.idp.base, "client_id": "cal", "client_secret": "s3cret",
                           "redirect_uri": "https://cal.test/oidc/callback",
                           "users": {"sub-anna": "mum"} if links is None else links}
        with open(server.CONFIG_PATH, "w") as f:
            json.dump(cfg, f)
        server.CONFIG.clear()
        server.CONFIG.update(server.load_config())
        server._config_mtime = server._config_mtime_now()

    def get(self, path, cookie=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port)
        c.request("GET", path, headers={"Cookie": cookie} if cookie else {})
        r = c.getresponse()
        body = r.read().decode()
        c.close()
        return r, body

    def start(self):
        r, _ = self.get("/oidc/login")
        self.assertEqual(r.status, 303)
        url = urlparse(r.headers["Location"])
        self.idp.auth = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.set_cookie = r.headers["Set-Cookie"]
        return self.idp.auth["state"], self.set_cookie.split(";")[0]

    def callback(self, cookie, **params):
        return self.get("/oidc/callback?" + urlencode(params), cookie)

    def assertRefused(self, r):
        self.assertEqual(r.status, 403)
        for value in r.headers.get_all("Set-Cookie"):
            self.assertTrue(value.startswith(server.OIDC_COOKIE + "="))

    def test_sign_in(self):
        state, cookie = self.start()
        self.assertEqual(self.idp.auth["code_challenge_method"], "S256")
        for flag in ("HttpOnly", "Secure", "SameSite=Lax"):
            self.assertIn(flag, self.set_cookie)
        r, _ = self.callback(cookie, state=state, code="good", iss=self.idp.base)
        self.assertEqual((r.status, r.headers["Location"]), (303, "/"))
        session = next(v for v in r.headers.get_all("Set-Cookie") if v.startswith(server.COOKIE_NAME + "="))
        for flag in ("HttpOnly", "Secure", "SameSite=Strict"):
            self.assertIn(flag, session)
        r, body = self.get("/api/v1/state", session.split(";")[0])
        self.assertEqual(r.status, 200)
        self.assertEqual(json.loads(body)["me"]["role"], "mum")

    def test_state_is_single_use(self):
        state, cookie = self.start()
        self.assertEqual(self.callback(cookie, state=state, code="good")[0].status, 303)
        self.assertRefused(self.callback(cookie, state=state, code="good")[0])

    def test_other_browser_is_refused(self):
        state, _ = self.start()
        self.assertRefused(self.callback(None, state=state, code="good")[0])
        self.assertRefused(self.callback(server.OIDC_COOKIE + "=other", state=state, code="good")[0])

    def test_expired_sign_in(self):
        state, cookie = self.start()
        server._oidc_pending[state]["exp"] = 0
        self.assertRefused(self.callback(cookie, state=state, code="good")[0])

    def test_bad_replies(self):
        for params in ({"code": "bad"}, {"error": "access_denied"}, {"code": "good", "iss": "https://evil.test"}):
            state, cookie = self.start()
            self.assertRefused(self.callback(cookie, state=state, **params)[0])

    def test_bad_claims(self):
        for claims in ({"aud": "other-app"}, {"aud": ["cal", "other"]}, {"iss": "https://evil.test"},
                       {"nonce": "x"}, {"exp": time.time() - 3600}, {"sub": ""}):
            self.idp.claims = claims
            state, cookie = self.start()
            self.assertRefused(self.callback(cookie, state=state, code="good")[0])

    def test_unlinked_account(self):
        # Matching names must not be enough, only a link to the account ID.
        self.idp.claims = {"sub": "<b>stranger</b>", "preferred_username": "anna"}
        state, cookie = self.start()
        r, body = self.callback(cookie, state=state, code="good")
        self.assertRefused(r)
        self.assertIn("&lt;b&gt;stranger&lt;/b&gt;", body)

    def test_link_to_unknown_role(self):
        self.configure(links={"sub-anna": "aunt"})
        state, cookie = self.start()
        self.assertRefused(self.callback(cookie, state=state, code="good")[0])

    def test_login_page_and_off_switch(self):
        self.assertIn("/oidc/login", self.get("/login")[1])
        self.configure(sso=False)
        self.assertNotIn("/oidc/login", self.get("/login")[1])
        self.assertEqual(self.get("/oidc/login")[0].status, 404)
        self.assertEqual(self.get("/oidc/callback")[0].status, 404)

    def test_link_commands_and_file_mode(self):
        server.cmd_link_sso(["sub-2", "--role", "dad"])
        self.assertEqual(server.get_oidc()["users"]["sub-2"], "dad")
        self.assertEqual(os.stat(server.CONFIG_PATH).st_mode & 0o777, 0o600)
        server.cmd_unlink_sso("sub-2")
        self.assertNotIn("sub-2", server.get_oidc()["users"])
        with self.assertRaises(SystemExit):
            server.cmd_link_sso(["sub-2", "--role", "aunt"])


if __name__ == "__main__":
    unittest.main()
