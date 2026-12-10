"""UnitsApi over real HTTP against an in-process fake (loopback only; no live API)."""

import json
import re
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from units_api import ApiError, UnitsApi  # noqa: E402


class FakeServer:
    def __init__(self, *, null_unit_id: bool = False):
        self.null_unit_id = null_unit_id
        self.rows = {}
        self.requests = []
        self.media_delete_status = 404
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, obj):
                raw = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _body(self):
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n)

            def _auth(self):
                outer.requests.append((self.command, self.path, self.headers.get("Authorization")))

            def do_GET(self):
                self._auth()
                m = re.match(r"^/v1/units/([^/?]+)$", self.path)
                if m:
                    key = m.group(1)
                    row = outer.rows.get(key)
                    if outer.null_unit_id:
                        row = next((r for r in outer.rows.values() if str(r["id"]) == key), None)
                    return self._send(200, {"item": row}) if row else self._send(404, {"error": "not found"})
                if self.path.startswith("/v1/units?"):
                    q = dict(p.split("=") for p in self.path.split("?")[1].split("&"))
                    off, lim = int(q["offset"]), int(q["limit"])
                    rows = [r for r in outer.rows.values() if not q.get("source") or r["source"] == q["source"]]
                    return self._send(200, {"items": rows[off : off + lim], "total": len(rows)})
                return self._send(404, {})

            def do_POST(self):
                self._auth()
                body = self._body()
                if self.path == "/v1/units":
                    d = json.loads(body)
                    key = d["unit_id"]
                    old = outer.rows.get(key, {})
                    d["id"] = old.get("id") or len(outer.rows) + 1
                    outer.rows[key] = {**old, **d}
                    if outer.null_unit_id:
                        outer.rows[key]["unit_id"] = None
                        return self._send(201, {"id": str(d["id"])})
                    return self._send(200, {"ok": True, "written": 1})
                m = re.match(r"^/v1/units/(\d+)/media$", self.path)
                if m:
                    assert b'name="file"' in body
                    row = next((r for r in outer.rows.values() if str(r["id"]) == m.group(1)), None)
                    mid = len(row.setdefault("media", [])) + 1000
                    row["media"].append({"id": mid, "url": f"/uploads/inventory/{m.group(1)}/{mid}.jpg", "filename": "x.jpg", "sort_order": mid})
                    return self._send(201, {"url": f"/uploads/inventory/{m.group(1)}/x.jpg", "id": mid})
                return self._send(404, {})

            def do_PATCH(self):
                self._auth()
                m = re.match(r"^/v1/units/([^/]+)$", self.path)
                row = None
                if m and outer.null_unit_id:
                    row = next((r for r in outer.rows.values() if str(r["id"]) == m.group(1)), None)
                elif m:
                    row = outer.rows.get(m.group(1))
                if not row:
                    return self._send(404, {})
                row.update(json.loads(self._body()))
                return self._send(200, {"item": row})

            def do_DELETE(self):
                self._auth()
                return self._send(outer.media_delete_status, {})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class UnitsApiHttpTests(unittest.TestCase):
    def setUp(self):
        self.srv = FakeServer()
        self.api = UnitsApi(self.srv.base, "tok123")

    def tearDown(self):
        self.srv.close()

    def test_round_trip_and_bearer(self):
        self.api.post_unit({"unit_id": "ITEM_DISC_A_1", "source": "discord", "title": "x"})
        row = self.api.get_unit("ITEM_DISC_A_1")
        self.assertEqual(row["title"], "x")
        self.api.patch_unit("ITEM_DISC_A_1", {"title": "y"})
        self.assertEqual(self.api.get_unit("ITEM_DISC_A_1")["title"], "y")
        self.assertTrue(all(auth == "Bearer tok123" for _, _, auth in self.srv.requests))

    def test_missing_unit_is_none_and_patch_404_is_an_api_error(self):
        self.assertIsNone(self.api.get_unit("NOPE"))
        with self.assertRaises(ApiError) as cm:
            self.api.patch_unit("NOPE", {"a": 1})
        self.assertEqual(cm.exception.status, 404)

    def test_list_units_paginates_and_filters_by_source(self):
        for i in range(5):
            self.api.post_unit({"unit_id": f"D{i}", "source": "discord"})
        self.api.post_unit({"unit_id": "M1", "source": "mail"})
        rows = self.api.list_units(source="discord", limit=2)
        self.assertEqual(sorted(r["unit_id"] for r in rows), [f"D{i}" for i in range(5)])

    def test_media_upload_is_multipart_file(self):
        self.api.post_unit({"unit_id": "A", "source": "discord"})
        out = self.api.upload_media("1", filename="a.jpg", content_type="image/jpeg", data=b"PNGDATA")
        self.assertEqual(out["status"], 201)
        self.assertEqual(out["id"], 1000)

    def test_media_delete_missing_route_returns_false_and_other_errors_raise(self):
        self.assertFalse(self.api.delete_media("1", 7))
        self.srv.media_delete_status = 500
        with self.assertRaises(ApiError):
            self.api.delete_media("1", 7)
        self.srv.media_delete_status = 200
        self.assertTrue(self.api.delete_media("1", 7))

    def test_absolute_url_and_numeric_id(self):
        self.assertEqual(self.api.absolute_url("/uploads/x.jpg"), self.srv.base.replace("/v1", "") + "/uploads/x.jpg")
        self.assertEqual(self.api.absolute_url("https://cdn/x.jpg"), "https://cdn/x.jpg")
        self.assertEqual(self.api.numeric_id({"id": 42, "unit_id": "A"}), "42")
        with self.assertRaises(ApiError):
            self.api.numeric_id({"unit_id": "A"})


if __name__ == "__main__":
    unittest.main()


class NullUnitIdEngineOverHttpTests(unittest.TestCase):
    """Real UnitsApi + IntakeEngine against a server that stores unit_id NULL and resolves only numeric ids."""

    def test_upload_to_draft_and_edit_use_numeric_ids_only(self):
        import tempfile

        from discord_intake import IntakeEngine
        from intake_grammar import parse_edit_text
        from intake_helpers import ENV, FakeVl, make_upload, sharp_jpeg

        srv = FakeServer(null_unit_id=True)
        try:
            spool = Path(tempfile.mkdtemp())
            api = UnitsApi(srv.base, "tok")
            eng = IntakeEngine(api, FakeVl(), environ=ENV, spool_dir=spool)
            acc = eng.accept(make_upload(spool, message_id="7001", content="Crucial 16GB price:$55", images=[sharp_jpeg(1)]))
            ref = acc["units"][0]["unit_id"]
            self.assertTrue(ref.isdigit(), acc)
            res = eng.process_unit(ref)
            self.assertTrue(res.ok, res.error)
            self.assertEqual(res.state, "drafted")
            r = eng.apply_edit(ref, parse_edit_text("qty:4"), by="U")
            self.assertTrue(r.ok, r.error)
            row = next(iter(srv.rows.values()))
            self.assertIsNone(row["unit_id"])
            self.assertEqual(row["qty_on_hand"], 4)
            self.assertEqual(len(row["media"]), 1)
            writes = [p for m, p, _ in srv.requests if m in ("PATCH",)]
            self.assertTrue(writes and all(re.match(r"^/v1/units/\d+$", p) for p in writes), writes)
            self.assertEqual([b["unit_id"] for b in eng.board()], [ref])
        finally:
            srv.close()
