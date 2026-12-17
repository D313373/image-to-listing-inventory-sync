"""Intake worker HTTP handlers + loopback server auth. Offline (fake units API, sync executor)."""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import discord_intake_server as srv  # noqa: E402
from discord_intake import IntakeEngine  # noqa: E402
from intake_helpers import ENV, FakeUnitsApi, FakeVl, make_upload, sharp_jpeg, spool_files  # noqa: E402


os.environ["INTAKE_WORKER_QUIET"] = "1"


def make_handlers():
    spool = Path(tempfile.mkdtemp())
    api = FakeUnitsApi()
    vl = FakeVl()
    eng = IntakeEngine(api, vl, environ=ENV, spool_dir=spool)
    return srv.Handlers(eng, srv.SyncExecutor()), api, vl, spool


def upload_body(spool, content="Crucial 16GB price:$55", n=2, mid="500"):
    up = make_upload(spool, message_id=mid, content=content, images=[sharp_jpeg(i + 1) for i in range(n)])
    return up


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.h, self.api, self.vl, self.spool = make_handlers()

    def call(self, method, path, body=None):
        return self.h.dispatch(method, path, body or {})

    def test_upload_creates_units_runs_the_pipeline_and_returns_the_understood_text(self):
        st, out = self.call("POST", "/v1/intake/upload", upload_body(self.spool))
        self.assertEqual(st, 200)
        self.assertTrue(out["ok"])
        self.assertIn("Understood", out["understood"])
        _, board = self.call("GET", "/v1/intake/board")
        self.assertEqual(board["units"][0]["state"], "drafted")
        self.assertEqual(board["counts"], {"drafted": 1})

    def test_upload_requires_message_id(self):
        st, out = self.call("POST", "/v1/intake/upload", {"content": "x"})
        self.assertEqual(st, 400)

    def test_thread_message_field_edit(self):
        uid = self.call("POST", "/v1/intake/upload", upload_body(self.spool))[1]["units"][0]["unit_id"]
        st, out = self.call("POST", "/v1/intake/thread-message", {"unit_id": uid, "content": "qty:4\nprice:$60", "by": "U1"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.api.rows[uid]["qty_on_hand"], 4)
        self.assertIn("qty", out["reply"].lower())

    def test_thread_message_photos_without_a_mode_asks_for_a_choice_and_changes_nothing(self):
        uid = self.call("POST", "/v1/intake/upload", upload_body(self.spool))[1]["units"][0]["unit_id"]
        files = spool_files(self.spool, "t1", [sharp_jpeg(30)])
        before = len(self.api.rows[uid]["media"])
        _, out = self.call("POST", "/v1/intake/thread-message", {"unit_id": uid, "content": "qty:9", "attachments": files, "by": "U1"})
        self.assertEqual(out["needs"], "choice")
        self.assertEqual(len(self.api.rows[uid]["media"]), before)
        self.assertEqual(self.api.rows[uid]["qty_on_hand"], 1)

    def test_thread_message_photos_with_explicit_mode_applies_fields_and_photos(self):
        uid = self.call("POST", "/v1/intake/upload", upload_body(self.spool))[1]["units"][0]["unit_id"]
        files = spool_files(self.spool, "t2", [sharp_jpeg(31)])
        _, out = self.call("POST", "/v1/intake/thread-message", {"unit_id": uid, "content": "qty:9\nadd", "attachments": files, "by": "U1"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(self.api.rows[uid]["media"]), 3)
        self.assertEqual(self.api.rows[uid]["qty_on_hand"], 9)

    def test_thread_message_mode_from_the_button_flow(self):
        uid = self.call("POST", "/v1/intake/upload", upload_body(self.spool))[1]["units"][0]["unit_id"]
        files = spool_files(self.spool, "t3", [sharp_jpeg(32)])
        _, out = self.call("POST", "/v1/intake/thread-message", {"unit_id": uid, "content": "", "attachments": files, "mode": "retake", "by": "U1"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(self.api.rows[uid]["media"]), 1)

    def test_thread_message_unknown_key_reports_a_warning(self):
        uid = self.call("POST", "/v1/intake/upload", upload_body(self.spool))[1]["units"][0]["unit_id"]
        _, out = self.call("POST", "/v1/intake/thread-message", {"unit_id": uid, "content": "colour:red", "by": "U1"})
        self.assertIn("colour", out["reply"])

    def test_thread_message_with_nothing_actionable_says_so(self):
        uid = self.call("POST", "/v1/intake/upload", upload_body(self.spool))[1]["units"][0]["unit_id"]
        _, out = self.call("POST", "/v1/intake/thread-message", {"unit_id": uid, "content": "", "by": "U1"})
        self.assertIn("Nothing to apply", out["reply"])

    def test_thread_message_price_question_uses_stored_comp_evidence(self):
        uid = self.call("POST", "/v1/intake/upload", upload_body(self.spool))[1]["units"][0]["unit_id"]
        self.api.rows[uid]["ebay_sync_meta"] = {
            "intake": {
                "price_comps": {
                    "price": 49.0,
                    "n": 1,
                    "n_raw": 4,
                    "ignored": 3,
                    "ignored_reasons": ["part"],
                    "cheapest": 52.0,
                    "undercut": 3.0,
                    "listings": [{"title": "SK Hynix HMA82GS6AFR8N-UH 16GB 2Rx8 DDR4", "price": 52.0}],
                }
            }
        }
        self.api.rows[uid]["list_price"] = 49.0
        _, out = self.call("POST", "/v1/intake/thread-message", {"unit_id": uid, "content": "why is this priced so low?", "by": "U1"})
        self.assertIn("active fixed-price eBay comparable", out["reply"])
        self.assertIn("$52.00", out["reply"])
        self.assertIn("Ignored 3 mismatched", out["reply"])
        self.assertIn("price:$50", out["reply"])

    def test_thread_message_quantity_question_uses_count_evidence(self):
        uid = self.call("POST", "/v1/intake/upload", upload_body(self.spool))[1]["units"][0]["unit_id"]
        self.api.rows[uid]["qty_on_hand"] = 2
        self.api.rows[uid]["ebay_sync_meta"] = {"intake": {"qty_note": "agent counted 2 sticks"}}
        _, out = self.call("POST", "/v1/intake/thread-message", {"unit_id": uid, "content": "how many are in this draft?", "by": "U1"})
        self.assertIn("Quantity is currently `2`", out["reply"])
        self.assertIn("agent counted 2 sticks", out["reply"])

    def test_actions(self):
        uid = self.call("POST", "/v1/intake/upload", upload_body(self.spool, n=3))[1]["units"][0]["unit_id"]
        st, out = self.call("POST", "/v1/intake/action", {"unit_id": uid, "action": "rerun_read", "by": "U1"})
        self.assertTrue(out["ok"])
        st, out = self.call("POST", "/v1/intake/action", {"unit_id": uid, "action": "remove_photos", "positions": "3", "by": "U1"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(len(self.api.rows[uid]["media"]), 2)
        st, out = self.call("POST", "/v1/intake/action", {"unit_id": uid, "action": "split", "positions": "2", "by": "U1"})
        self.assertTrue(out["ok"], out)
        new = out["result"]["new_units"][0]
        st, out = self.call("POST", "/v1/intake/action", {"unit_id": uid, "action": "merge", "other": new, "by": "U1"})
        self.assertTrue(out["ok"], out)
        st, out = self.call("POST", "/v1/intake/action", {"unit_id": uid, "action": "skip", "by": "U1"})
        self.assertEqual(out["result"]["state"], "skipped")
        st, out = self.call("POST", "/v1/intake/action", {"unit_id": uid, "action": "restore", "by": "U1"})
        self.assertTrue(out["ok"])
        st, out = self.call("POST", "/v1/intake/action", {"unit_id": uid, "action": "override", "text": "qty:2", "by": "U1"})
        self.assertTrue(out["ok"], out)
        self.assertEqual(self.api.rows[uid]["qty_on_hand"], 2)

    def test_every_entry_point_refuses_an_approved_unit(self):
        uid = self.call("POST", "/v1/intake/upload", upload_body(self.spool, n=3))[1]["units"][0]["unit_id"]
        self.api.rows[uid]["status"] = "ready_to_list"
        self.api.reset_calls()
        msg = "already approved, edit via #listings"
        st, out = self.call("POST", "/v1/intake/thread-message", {"unit_id": uid, "content": "qty:4", "by": "U1"})
        self.assertFalse(out["ok"])
        self.assertEqual(out["needs"], "locked")
        self.assertIn(msg, out["reply"])
        photo = {"filename": "a.jpg", "content_type": "image/jpeg", "path": str(self.spool / "none.jpg")}
        st, out = self.call("POST", "/v1/intake/thread-message", {"unit_id": uid, "content": "", "attachments": [photo], "mode": "add", "by": "U1"})
        self.assertEqual(out["needs"], "locked")
        st, out = self.call("POST", "/v1/intake/photos", {"unit_id": uid, "files": [photo], "mode": "add", "by": "U1"})
        self.assertFalse(out["ok"])
        for action, extra in (
            ("rerun_read", {}),
            ("remove_photos", {"positions": "1"}),
            ("split", {"positions": "2"}),
            ("merge", {"other": "X"}),
            ("skip", {}),
            ("override", {"text": "qty:2"}),
        ):
            st, out = self.call("POST", "/v1/intake/action", {"unit_id": uid, "action": action, "by": "U1", **extra})
            self.assertFalse(out["ok"], action)
            self.assertIn(msg, out["reply"], action)
        self.assertEqual([c for c in self.api.calls if c[0] in ("PATCH", "POST", "DELETE")], [])
        _, board = self.call("GET", "/v1/intake/board")
        self.assertEqual(board["units"][0]["state"], "approved")

    def test_unknown_action_and_route(self):
        self.assertEqual(self.call("POST", "/v1/intake/action", {"unit_id": "x", "action": "explode"})[0], 400)
        self.assertEqual(self.call("POST", "/v1/intake/nope")[0], 404)
        self.assertEqual(self.call("DELETE", "/v1/intake/board")[0], 405)

    def test_failed_action_is_reported_not_raised(self):
        st, out = self.call("POST", "/v1/intake/action", {"unit_id": "MISSING", "action": "skip", "by": "U1"})
        self.assertEqual(st, 200)
        self.assertFalse(out["ok"])

    def test_bind_and_board_round_trip(self):
        uid = self.call("POST", "/v1/intake/upload", upload_body(self.spool))[1]["units"][0]["unit_id"]
        st, out = self.call("POST", "/v1/intake/bind", {"unit_id": uid, "thread_id": "T9", "card_message_id": "C9"})
        self.assertTrue(out["ok"])
        self.assertEqual(self.call("GET", "/v1/intake/board")[1]["units"][0]["thread_id"], "T9")

    def test_parse_endpoint_is_a_dry_run(self):
        st, out = self.call("POST", "/v1/intake/parse", {"content": "lot $500", "attachments": [{"filename": "a.jpg", "content_type": "image/jpeg"}]})
        self.assertTrue(out["parsed"]["blocks"][0]["is_lot"])
        self.assertEqual(self.api.calls, [])

    def test_healthz_reports_gates_and_never_leaks_the_token(self):
        self.h.engine.api.token = "super-secret-token"
        _, out = self.call("GET", "/healthz")
        self.assertNotIn("super-secret-token", json.dumps(out))
        self.assertTrue(out["api_token"])
        self.assertIs(out["ebay_list"], False)
        self.assertIs(out["ebay_sell_patch"], False)

    def test_sweep_spool_removes_only_old_folders(self):
        old = self.spool / "old"
        old.mkdir()
        new = self.spool / "new"
        new.mkdir()
        import os, time

        os.utime(old, (time.time() - 3 * 86400, time.time() - 3 * 86400))
        self.assertEqual(srv.sweep_spool(self.spool, 24), 1)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())


class HttpAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h, cls.api, cls.vl, cls.spool = make_handlers()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.make_handler(cls.h, "s3cret"))
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def req(self, method, path, body=None, token="s3cret"):
        r = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})},
        )
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_healthz_is_open_but_everything_else_needs_the_bearer(self):
        self.assertEqual(self.req("GET", "/healthz", token=None)[0], 200)
        self.assertEqual(self.req("GET", "/v1/intake/board", token=None)[0], 401)
        self.assertEqual(self.req("GET", "/v1/intake/board", token="wrong")[0], 401)
        self.assertEqual(self.req("GET", "/v1/intake/board")[0], 200)

    def test_upload_over_http(self):
        st, out = self.req("POST", "/v1/intake/upload", upload_body(self.spool, mid="900"))
        self.assertEqual(st, 200)
        self.assertTrue(out["units"])

    def test_invalid_json_is_a_400(self):
        r = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/v1/intake/upload",
            method="POST",
            data=b"{nope",
            headers={"Authorization": "Bearer s3cret"},
        )
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(r, timeout=10)
        self.assertEqual(cm.exception.code, 400)

    def test_no_bearer_configured_rejects_everything_but_healthz(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.make_handler(self.h, ""))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{httpd.server_address[1]}/v1/intake/board"
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": "Bearer "}), timeout=10)
            self.assertEqual(cm.exception.code, 401)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
