import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dakarmind_dashboard as dash  # noqa: E402
from flask import Flask  # noqa: E402

TOKEN = "tok_0123456789abcdefghij"


def build(meta=None, token=TOKEN):
    app = Flask("t")
    meta = meta if meta is not None else {"providers": {}}
    with mock.patch.dict(os.environ, {"DASHBOARD_TOKEN": token} if token is not None else {}, clear=False):
        dash.install(app, meta, "DakarMind", "test", lambda t: str(t).replace("SECRETKEY123", "[clé masquée]"))
    return app, meta


class DashboardTests(unittest.TestCase):
    def setUp(self):
        dash.FAILS.clear()
        os.environ["DASHBOARD_TOKEN"] = TOKEN

    def tearDown(self):
        os.environ.pop("DASHBOARD_TOKEN", None)

    def test_no_token_or_short_token_is_404(self):
        app, _ = build()
        os.environ.pop("DASHBOARD_TOKEN")
        self.assertEqual(app.test_client().get("/tableau").status_code, 404)
        os.environ["DASHBOARD_TOKEN"] = "court"
        self.assertEqual(app.test_client().get("/tableau", headers={"Authorization": "Bearer court"}).status_code, 404)

    def test_wrong_token_404_then_429(self):
        app, _ = build()
        client = app.test_client()
        for _ in range(10):
            self.assertEqual(client.get("/tableau", headers={"X-Dashboard-Token": "faux"}).status_code, 404)
        self.assertEqual(client.get("/tableau", headers={"X-Dashboard-Token": TOKEN}).status_code, 429)

    def test_token_in_url_is_refused(self):
        app, _ = build()
        reply = app.test_client().get("/tableau?token=" + TOKEN)
        self.assertNotIn("Activité", reply.get_data(as_text=True))      # seulement le formulaire, jamais de données

    def test_good_header_gives_page_without_secrets(self):
        meta = {"providers": {"groq": {"calls": 3, "ok": 2, "fails": 1, "cooldown_until": 0}},
                "published": {"comment": 1.0}, "unverified": [1, 2]}
        app, _ = build(meta)
        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "gsk_SECRETVALUE_99999"}):
            reply = app.test_client().get("/tableau", headers={"Authorization": "Bearer " + TOKEN})
        text = reply.get_data(as_text=True)
        self.assertEqual(reply.status_code, 200)
        self.assertIn("Activité réelle", text)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn("gsk_SECRETVALUE_99999", text)
        self.assertEqual(reply.headers["Cache-Control"], "no-store")
        self.assertEqual(reply.headers["X-Frame-Options"], "DENY")
        self.assertEqual(reply.headers["X-Content-Type-Options"], "nosniff")

    def test_html_is_escaped(self):
        meta = {"providers": {"<script>alert(1)</script>": {"calls": 1}}}
        app, _ = build(meta)
        dash.RING.lines.append("12:00:00 WARNING <img src=x onerror=alert(1)>")
        text = app.test_client().get("/tableau", headers={"X-Dashboard-Token": TOKEN}).get_data(as_text=True)
        self.assertNotIn("<script>alert(1)</script>", text)
        self.assertNotIn("<img src=x", text)
        self.assertIn("&lt;script&gt;", text)

    def test_cookie_login_does_not_store_the_token(self):
        app, _ = build()
        client = app.test_client()
        self.assertEqual(client.post("/tableau", data={"token": "faux"}).status_code, 404)
        reply = client.post("/tableau", data={"token": TOKEN})
        self.assertEqual(reply.status_code, 303)
        cookie = reply.headers["Set-Cookie"]
        self.assertNotIn(TOKEN, cookie)
        for flag in ("HttpOnly", "Secure", "SameSite=Strict"):
            self.assertIn(flag, cookie)
        value = cookie.split("dm_dash=")[1].split(";")[0]
        self.assertEqual(client.get("/tableau", headers={"Cookie": "dm_dash=" + value}).status_code, 200)

    def test_meter_counts_request_bodies_by_host_only(self):
        import requests
        from requests.adapters import BaseAdapter
        dash.install_hooks()
        meta = {}
        dash.METER.attach_meta(meta)

        class Fake(BaseAdapter):
            def send(self, request, **kwargs):
                response = requests.Response()
                response.status_code = 200
                response._content = b"ok"
                response.request = request
                return response

            def close(self):
                pass

        before = dash.METER.snapshot()["month"].get("exemple.test", 0)
        session = requests.Session()
        session.mount("http://", Fake())
        session.post("http://exemple.test/secret/chemin?cle=SECRET", data=b"x" * 1000)
        after = dash.METER.snapshot()["month"]
        self.assertEqual(after.get("exemple.test", 0) - before, 1000)
        self.assertTrue(all("/" not in host and "SECRET" not in host for host in after))
        self.assertNotIn("SECRET", str(meta))

    def test_meter_never_raises(self):
        dash.METER.add(None, "abc")
        dash.METER.add({}, object())
        dash.METER.add("h", -5)

    def test_log_ring_parses_and_scrubs(self):
        import logging
        ring = dash.LogRing(lambda t: str(t).replace("SECRETKEY123", "[clé masquée]"))
        record = logging.LogRecord("x", logging.WARNING, "f", 1,
                                   "LLM groq/openai/gpt-oss-20b [triage] échec (erreur 429 quota du jour SECRETKEY123) | quota restant 1/300", None, None)
        ring.emit(record)
        self.assertIn("429", dash.PROVIDERS_SEEN["groq"]["error"])
        self.assertTrue(ring.lines and "SECRETKEY123" not in ring.lines[-1])
        ring.emit(logging.LogRecord("x", logging.INFO, "f", 1, "Lecture : 65 posts, 122 réponses possibles (sous mes posts 2)", None, None))
        self.assertEqual(dash.STATS["candidates"], 122)
        ring.emit(logging.LogRecord("x", logging.INFO, "f", 1, "État sauvegardé dans Supabase (2219 Ko, empreinte abc)", None, None))
        self.assertEqual(dash.STATS["saved"]["Supabase"]["kb"], 2219)

    def test_note_published(self):
        meta = {}
        dash.note_published(meta, "comment")
        dash.note_published(meta, "autre")
        dash.note_published(None, "post")
        self.assertIn("comment", meta["published"])
        self.assertNotIn("autre", meta["published"])


if __name__ == "__main__":
    unittest.main()
