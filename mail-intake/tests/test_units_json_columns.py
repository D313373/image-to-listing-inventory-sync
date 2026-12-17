"""Every units write path keeps the json_valid-constrained columns valid ('' fails the live CHECK).

``StrictUnitsServer`` mimics the live MariaDB table: the 7 JSON columns have CHECK json_valid(col),
two are NOT NULL, and a column the request omits is stored as '' (the worst case that caused HTTP 500
SQLSTATE 4025 on POST /v1/units).
"""

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mail_intake_poller as poller  # noqa: E402
from discord_intake import IntakeEngine  # noqa: E402
from envelope_core import JSON_COLUMNS, JSON_NOT_NULL_COLUMNS, deep_merge, normalize_json_columns  # noqa: E402
from intake_helpers import ENV, FakeVl, make_upload, sharp_jpeg  # noqa: E402
from unit_envelope import build_unit_fields  # noqa: E402
from units_api import UnitsApi  # noqa: E402


class StrictUnitsServer:
    def __init__(self):
        self.rows = {}
        self.next_id = 60
        self.calls = []

    @staticmethod
    def _enc(v):
        if isinstance(v, (dict, list)):
            return json.dumps(v)
        return v

    def _check(self, col, text):
        if text is None:
            if col in JSON_NOT_NULL_COLUMNS:
                raise RuntimeError(f"HTTP 500 SQLSTATE[23000]: Column '{col}' cannot be null")
            return
        try:
            json.loads(text)
        except (TypeError, ValueError):
            raise RuntimeError(
                f"HTTP 500 SQLSTATE[23000]: 4025 CONSTRAINT `inventory_units.{col}` failed for `inventory_units`"
            ) from None

    def http(self, method, url, *, token, body=None, timeout=60):
        self.calls.append((method, url, json.loads(json.dumps(body)) if body is not None else None))
        path = url.split("/v1", 1)[1]
        if method == "POST" and path == "/units":
            row = {"id": str(self.next_id)}
            self.next_id += 1
            for col in JSON_COLUMNS:
                text = self._enc(body[col]) if col in body else ""
                self._check(col, text)
                row[col] = text
            row.update({k: v for k, v in body.items() if k not in JSON_COLUMNS})
            row["unit_id"] = None
            self.rows[row["id"]] = row
            return 201, {"id": row["id"]}
        if method == "PATCH":
            row = self.rows[path.rsplit("/", 1)[1]]
            for k, v in body.items():
                if k in JSON_COLUMNS:
                    if isinstance(v, dict):
                        cur = json.loads(row[k]) if row.get(k) else {}
                        v = deep_merge(cur if isinstance(cur, dict) else {}, v)
                    text = self._enc(v)
                    self._check(k, text)
                    row[k] = text
                else:
                    row[k] = v
            return 200, {"ok": True}
        if method == "GET" and path.startswith("/units/"):
            row = self.rows.get(path.rsplit("/", 1)[1])
            if row is None:
                raise RuntimeError("HTTP 404 not found")
            return 200, dict(row)
        if method == "GET":
            return 200, {"items": [dict(r) for r in self.rows.values()], "total": len(self.rows)}
        raise AssertionError((method, url))

    def stored_json_ok(self):
        for r in self.rows.values():
            for col in JSON_COLUMNS:
                json.loads(r[col])
                if col in JSON_NOT_NULL_COLUMNS:
                    assert r[col] is not None


class NormalizerTests(unittest.TestCase):
    def test_update_drops_blank_and_invalid_keeps_real(self):
        out = normalize_json_columns(
            {"item_specifics": "", "source_payload": None, "ebay_inventory_item": "{bad", "ebay_offer": {},
             "ebay_offer_listing": [], "ebay_product_compatibility": '{"a": 1}', "ebay_sync_meta": {"intake": {"s": 1}}, "title": ""}
        )
        self.assertEqual(set(out), {"ebay_product_compatibility", "ebay_sync_meta", "title"})
        self.assertEqual(out["ebay_product_compatibility"], {"a": 1})
        self.assertEqual(out["title"], "")

    def test_create_fills_every_json_column_with_valid_json(self):
        out = normalize_json_columns({"ebay_inventory_item": "", "ebay_offer": None, "item_specifics": {"Brand": ["x"]}, "ebay_sync_meta": {}}, create=True)
        for col in JSON_COLUMNS:
            self.assertNotIn(out[col], ("", None), col)
            json.loads(out[col] if isinstance(out[col], str) else json.dumps(out[col]))
        self.assertEqual(out["ebay_inventory_item"], "{}")
        self.assertEqual(out["ebay_offer"], "{}")
        self.assertEqual(out["item_specifics"], {"Brand": ["x"]})
        self.assertEqual(out["ebay_sync_meta"], "{}")

    def test_scalars_nan_and_tuples(self):
        out = normalize_json_columns({"source_payload": "5", "item_specifics": float("nan"), "ebay_offer": ("a",)})
        self.assertEqual(out["source_payload"], "5")
        self.assertNotIn("item_specifics", out)
        self.assertEqual(out["ebay_offer"], ["a"])
        self.assertEqual(normalize_json_columns({"source_payload": "NaN"}), {})

    def test_input_is_not_mutated(self):
        body = {"item_specifics": ""}
        normalize_json_columns(body, create=True)
        self.assertEqual(body, {"item_specifics": ""})


class UnitsApiPathTests(unittest.TestCase):
    def test_post_without_json_columns_would_500_but_client_fills_them(self):
        srv = StrictUnitsServer()
        with self.assertRaises(RuntimeError):
            srv.http("POST", "https://x/v1/units", token="t", body={"source": "discord", "status": "draft"})
        api = UnitsApi("https://x/v1", "t", http=srv.http)
        api.post_unit({"source": "discord", "status": "draft", "item_specifics": ""})
        srv.stored_json_ok()

    def test_patch_blank_values_never_reach_the_server(self):
        srv = StrictUnitsServer()
        api = UnitsApi("https://x/v1", "t", http=srv.http)
        nid = api.post_unit({"source": "discord", "source_item_id": "s1", "ebay_sync_meta": {"a": 1}})["id"]
        api.patch_unit(nid, {"item_specifics": "", "ebay_offer": None, "ebay_sync_meta": {"b": 2}, "status": "draft"})
        self.assertEqual(json.loads(srv.rows[nid]["ebay_sync_meta"]), {"a": 1, "b": 2})
        sent = srv.calls[-1][2]
        self.assertEqual(set(sent), {"ebay_sync_meta", "status"})
        srv.stored_json_ok()


class PollerHttpPathTests(unittest.TestCase):
    """mail_intake_poller.http_json is the choke point for the poller's POST and fill PATCH."""

    def _capture(self, method, url, body):
        sent = {}

        class Resp:
            status = 200

            def read(self):
                return b"{}"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=0):
            sent["data"] = json.loads(req.data.decode()) if req.data else None
            return Resp()

        with mock.patch.object(poller.urllib.request, "urlopen", fake_urlopen):
            poller.http_json(method, url, token="t", body=body)
        return sent["data"]

    def test_post_units_body_is_normalized(self):
        d = self._capture("POST", "https://x/v1/units", {"source": "mail", "item_specifics": "", "ebay_offer": None})
        for col in JSON_COLUMNS:
            self.assertEqual(json.loads(d[col]) if isinstance(d[col], str) else d[col], {}, col)

    def test_patch_unit_body_is_normalized(self):
        d = self._capture("PATCH", "https://x/v1/units/60", {"item_specifics": "", "ebay_sync_meta": {"k": 1}})
        self.assertEqual(d, {"ebay_sync_meta": {"k": 1}})

    def test_other_endpoints_untouched(self):
        body = {"item_specifics": ""}
        self.assertEqual(self._capture("POST", "https://x/v1/units/60/media", body), body)
        self.assertEqual(self._capture("POST", "https://x/v1/agents", body), body)

    def test_poller_fill_patch_path(self):
        srv = StrictUnitsServer()
        srv.rows["60"] = {"id": "60", "unit_id": None, **{c: "{}" for c in JSON_COLUMNS}, "title": None}

        def fake_http(method, url, *, token, body=None, timeout=60):
            body = poller.sanitize_units_body(method, url, body)
            return srv.http(method, url, token=token, body=body, timeout=timeout)

        desired = {"title": "T", "item_specifics": "", "ebay_inventory_item": {"product": {"title": "T"}}}
        with mock.patch.object(poller, "http_json", fake_http):
            out = poller.finalize_unit_fields(
                inv_token="t", inv_base="https://x/v1", unit_ref="60", desired=desired, use_media_urls=False
            )
        self.assertTrue(out.get("ok"), out)
        srv.stored_json_ok()


class IntakeCreatePathTests(unittest.TestCase):
    def test_discord_intake_create_and_pipeline_against_strict_server(self):
        srv = StrictUnitsServer()
        media = []

        def multipart(url, *, token, field_name, filename, content_type, file_bytes):
            row = srv.rows[url.rsplit("/", 2)[-2]]
            media.append(filename)
            return 201, {"id": len(media), "url": f"/uploads/{filename}"}

        api = UnitsApi("https://api.test/v1", "t", http=srv.http, multipart=multipart)
        spool = Path(tempfile.mkdtemp())
        eng = IntakeEngine(api, FakeVl(), environ=ENV, spool_dir=spool)
        up = make_upload(spool, message_id="9001", content="Crucial 16GB qty:2 price:$40", images=[sharp_jpeg(1)])
        acc = eng.accept(up)
        self.assertFalse([u for u in acc["units"] if u.get("error")], acc)
        self.assertEqual([c[0] for c in srv.calls if c[0] == "POST"], ["POST"])
        post_body = next(c[2] for c in srv.calls if c[0] == "POST")
        for col in JSON_COLUMNS:
            self.assertNotEqual(post_body.get(col), "", col)
            self.assertIn(col, post_body)
        srv.stored_json_ok()
        res = eng.process_unit(acc["units"][0]["unit_id"])
        self.assertIn("write", res.steps)
        self.assertTrue(any(c[0] == "PATCH" for c in srv.calls))
        srv.stored_json_ok()

    def test_build_unit_fields_never_emits_blank_json_columns(self):
        f = build_unit_fields(unit_id="U", config_key="component|discord|U", item_type="component", list_price=None, qty=1, photo_count=0, environ={})
        for col in JSON_COLUMNS:
            self.assertNotEqual(f.get(col), "", col)


if __name__ == "__main__":
    unittest.main()
