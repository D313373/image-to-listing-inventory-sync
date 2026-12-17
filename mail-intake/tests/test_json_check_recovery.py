"""json_valid 4025 on a PATCH (live: PATCH /units/63) is recovered by the shared resolver, intake create verifies JSON columns."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ebay"))

from discord_intake import IntakeEngine  # noqa: E402
from envelope_core import JSON_COLUMNS, normalize_json_columns, is_json_check_error, json_fill_from_row, unhealthy_json_columns  # noqa: E402
from intake_helpers import ENV, FakeVl, make_upload, sharp_jpeg  # noqa: E402
from live_units_server import LiveUnitsServer  # noqa: E402
from units_api import ApiError, UnitsApi  # noqa: E402

LOG: list = []


def api_for(srv):
    LOG.clear()
    return UnitsApi("https://api.test/v1", "t", http=srv.http, multipart=srv.multipart, fetch=srv.fetch, sleep=lambda s: None, log=LOG.append)


def made(srv, api):
    body = {"unit_id": "ITEM_DISC_52630D_1", "source": "discord", "source_item_id": "discord-9-item-1", "title": "RAM",
            "ebay_sync_meta": {"intake": {"state": "received"}}, "extra_json": {"is_lot": False}}
    resp = api.post_unit(body)
    return api.created_key(body, resp)


class Detection(unittest.TestCase):
    def test_is_json_check_error(self):
        self.assertTrue(is_json_check_error(500, {"error": "HTTP 500 SQLSTATE[23000]: 4025 CONSTRAINT `inventory_unit"}))
        self.assertTrue(is_json_check_error(500, "CONSTRAINT json_valid(`x`) failed"))
        self.assertFalse(is_json_check_error(500, {"error": "boom"}))
        self.assertFalse(is_json_check_error(200, {"ok": True}))

    def test_fill_and_health_helpers(self):
        row = {"ebay_offer": "", "extra_json": {"a": 1}, "ebay_sync_meta": '{"x": 1}', "item_specifics": None, "ebay_inventory_item": None, "x_json": ""}
        fill = json_fill_from_row(row)
        self.assertEqual(fill["extra_json"], {"a": 1})
        self.assertEqual(fill["ebay_sync_meta"], {"x": 1})
        self.assertEqual((fill["ebay_offer"], fill["item_specifics"], fill["x_json"]), ("{}", "{}", "{}"))
        self.assertEqual(sorted(unhealthy_json_columns(row)), ["ebay_inventory_item", "ebay_offer", "x_json"])


class NeverSendUnknownColumns(unittest.TestCase):
    """The live table has no specs_json (#1054): JSON handling only ever names columns that exist / that the GET row returned."""

    def test_json_columns_are_the_seven_live_ones(self):
        self.assertNotIn("specs_json", JSON_COLUMNS)
        self.assertEqual(len(JSON_COLUMNS), 7)
        self.assertEqual(sorted(normalize_json_columns({}, create=True)), sorted(JSON_COLUMNS))

    def test_ladder_fill_only_uses_columns_of_the_row(self):
        srv = LiveUnitsServer(patch_binds_omitted=True)
        api = api_for(srv)
        body = {"unit_id": "ITEM_DISC_52630D_1", "source": "discord", "source_item_id": "discord-9-item-1", "title": "RAM"}
        nid = api.created_key(body, api.post_unit(body))
        self.assertNotIn("specs_json", srv.rows[int(nid)])
        api.patch_unit(nid, {"status": "held"})
        sent = {c for p in srv.patches for c in p}
        self.assertNotIn("specs_json", sent)
        self.assertLessEqual({c for c in sent if c.endswith("_json") or c in JSON_COLUMNS}, set(JSON_COLUMNS))

    def test_row_without_extra_json_columns_gets_no_extra_fill(self):
        row = {c: "{}" for c in JSON_COLUMNS}
        self.assertEqual(sorted(json_fill_from_row(row)), sorted(JSON_COLUMNS))


class PatchLadder(unittest.TestCase):
    def test_server_binding_omitted_columns_as_blank_is_fixed_by_the_fill_rung(self):
        srv = LiveUnitsServer(patch_binds_omitted=True)
        api = api_for(srv)
        nid = made(srv, api)
        api.patch_unit(nid, {"status": "held", "ebay_sync_meta": {"intake": {"state": "drafted"}}})
        row = srv.rows[int(nid)]
        self.assertEqual(row["status"], "held")
        self.assertIn('"drafted"', row["ebay_sync_meta"])
        self.assertEqual(row["extra_json"], {"is_lot": False})  # stored data survived the fill
        self.assertTrue(any("'fill'" in n for n in api.resolver.degraded), api.resolver.degraded)
        self.assertTrue(LOG)

    def test_stored_blank_in_another_column_is_healed_by_the_fill_rung(self):
        srv = LiveUnitsServer()
        api = api_for(srv)
        nid = made(srv, api)
        srv.corrupt(int(nid), "ebay_offer")
        api.patch_unit(nid, {"status": "held"})
        row = srv.rows[int(nid)]
        self.assertEqual((row["status"], row["ebay_offer"]), ("held", "{}"))

    def test_server_that_rejects_any_json_in_a_patch_still_lands_scalars(self):
        srv = LiveUnitsServer(json_patch_breaks=True)
        api = api_for(srv)
        nid = made(srv, api)
        api.patch_unit(nid, {"status": "held", "title": "T", "ebay_sync_meta": {"intake": {"state": "drafted"}}})
        row = srv.rows[int(nid)]
        self.assertEqual((row["status"], row["title"]), ("held", "T"))
        self.assertIn("received", row["ebay_sync_meta"])  # JSON part did not land ...
        note = " ".join(api.resolver.degraded)
        self.assertIn("no-ebay_sync_meta", note)  # ... and it is said so (intake drops the meta first)
        self.assertIn("ebay_sync_meta", note)

    def test_json_text_variant_lands_the_data_before_anything_is_dropped(self):
        srv = LiveUnitsServer(json_objects_4025=True)
        api = api_for(srv)
        nid = made(srv, api)
        api.patch_unit(nid, {"status": "held", "ebay_offer": {"price": {"value": "5"}}})
        row = srv.rows[int(nid)]
        self.assertEqual(row["status"], "held")
        self.assertIn('"price"', row["ebay_offer"], "the offer was written as JSON text, not dropped")
        self.assertTrue(any("'string'" in n for n in api.resolver.degraded), api.resolver.degraded)

    def test_meta_is_dropped_first_and_the_rest_of_the_patch_lands(self):
        srv = LiveUnitsServer(meta_4025=True)
        api = api_for(srv)
        nid = made(srv, api)
        api.patch_unit(nid, {"status": "held", "title": "T", "ebay_sync_meta": {"intake": {"state": "drafted"}}})
        row = srv.rows[int(nid)]
        self.assertEqual((row["status"], row["title"]), ("held", "T"))
        self.assertTrue(any("no-ebay_sync_meta" in n for n in api.resolver.degraded), api.resolver.degraded)

    def test_by_minted_key_goes_through_the_same_ladder(self):
        srv = LiveUnitsServer(patch_binds_omitted=True)
        api = api_for(srv)
        nid = made(srv, api)
        api.patch_unit("ITEM_DISC_52630D_1", {"status": "draft"})
        self.assertEqual(srv.rows[int(nid)]["status"], "draft")

    def test_unrecoverable_4025_raises_with_the_original_error(self):
        srv = LiveUnitsServer(json_patch_breaks=True)
        api = api_for(srv)
        nid = made(srv, api)
        with self.assertRaises(ApiError) as cm:
            api.patch_unit(nid, {"ebay_sync_meta": {"intake": {"state": "drafted"}}})
        self.assertEqual(cm.exception.status, 500)
        self.assertIn("4025", str(cm.exception))
        self.assertTrue(any("not recoverable" in m for m in LOG))

    def test_non_json_errors_are_not_retried(self):
        srv = LiveUnitsServer()
        api = api_for(srv)
        nid = made(srv, api)
        orig = srv.handle

        calls = []

        def boom(method, url, body):
            if method == "PATCH":
                calls.append(url)
                return 500, {"error": "deadlock"}
            return orig(method, url, body)

        srv.handle = boom
        with self.assertRaises(ApiError):
            api.patch_unit(nid, {"status": "held"})
        self.assertEqual(len(calls), 1)

    def test_clean_patch_is_one_call(self):
        srv = LiveUnitsServer()
        api = api_for(srv)
        nid = made(srv, api)
        api.patch_unit(nid, {"status": "held"})
        self.assertEqual(srv.patches[-1], ["status"])
        self.assertEqual(api.resolver.degraded, [])


class OtherClients(unittest.TestCase):
    """The ladder lives in the resolver, so the other Python clients get it too (and their JSON normalizers keep the '{}' fills)."""

    def test_units_sync_patch(self):
        from ebay import units_sync as us

        srv = LiveUnitsServer(patch_binds_omitted=True, drop_cols=("unit_id", "sku", "config_key"))
        units = us.UnitsApi("https://api.test/v1", "t", srv.transport)
        units.create_unit({"unit_id": "IMPORTED_1", "source": "ebay", "source_item_id": "IMPORTED_1"})
        srv.corrupt(next(iter(srv.rows)), "ebay_offer")
        code, _ = units.patch_unit("IMPORTED_1", {"title": "x"})
        self.assertEqual(code, 200)
        row = next(iter(srv.rows.values()))
        self.assertEqual((row["title"], row["ebay_offer"]), ("x", "{}"))

    def test_poller_finalize_path_through_http_json_sanitizer(self):
        import mail_intake_poller as poller

        srv = LiveUnitsServer(patch_binds_omitted=True)
        api = api_for(srv)
        nid = made(srv, api)
        srv.corrupt(int(nid), "ebay_offer")

        def http(method, url, *, token="", body=None, timeout=60):
            return srv.http(method, url, token=token, body=poller.sanitize_units_body(method, url, body), timeout=timeout)

        from unittest import mock

        with mock.patch.object(poller, "http_json", http):
            res = poller.units_resolver("https://api.test/v1", "t")
            st, _ = res.request("PATCH", nid, {"title": "viaPoller"})
        self.assertEqual(st, 200)
        self.assertEqual((srv.rows[int(nid)]["title"], srv.rows[int(nid)]["ebay_offer"]), ("viaPoller", "{}"))


class CreateVerify(unittest.TestCase):
    def accept(self, srv):
        api = api_for(srv)
        spool = Path(tempfile.mkdtemp())
        eng = IntakeEngine(api, FakeVl(), environ=ENV, spool_dir=spool)
        up = make_upload(spool, message_id="9001", content="qty:2", images=[sharp_jpeg(1)])
        return eng, api, eng.accept(up)

    def test_blank_column_after_create_is_healed(self):
        srv = LiveUnitsServer(blank_on_create=("item_specifics", "ebay_offer"))
        eng, api, acc = self.accept(srv)
        self.assertTrue(acc["ok"], acc)
        row = srv.rows[max(srv.rows)]
        self.assertEqual((row["item_specifics"], row["ebay_offer"]), ("{}", "{}"))
        self.assertFalse(acc["units"][0].get("json_warning"))
        self.assertEqual(acc["warnings"], [])
        eng.process_unit(acc["units"][0]["unit_id"])  # the PATCHes that used to 4025 now land

    def test_unhealable_blank_is_reported_loudly_and_later_patches_still_land(self):
        srv = LiveUnitsServer(blank_on_create=("item_specifics",), json_patch_breaks=True)
        eng, api, acc = self.accept(srv)
        u = acc["units"][0]
        self.assertIn("item_specifics", u["json_warning"])
        self.assertTrue(any("item_specifics" in w for w in acc["warnings"]), acc["warnings"])
        self.assertTrue(acc["ok"])

    def test_healthy_create_makes_no_extra_patch(self):
        srv = LiveUnitsServer()
        eng, api, acc = self.accept(srv)
        self.assertEqual(srv.patches, [])
        self.assertEqual(acc["warnings"], [])


if __name__ == "__main__":
    unittest.main()
