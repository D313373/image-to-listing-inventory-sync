"""One shared unit resolver on every /v1/units/{key} path, against a fake that mimics the LIVE API
(numeric PK, unit_id NULL, item routes accept only the numeric id, POST returns {ok, written}, capped pages)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ebay"))

import mail_intake_poller as poller  # noqa: E402
from discord_intake import IntakeEngine, ref_of  # noqa: E402
from envelope_core import JSON_COLUMNS, UnitResolver, unit_aliases, with_unit_identity  # noqa: E402
from intake_helpers import ENV, FakeVl, make_upload, sharp_jpeg  # noqa: E402
from live_units_server import LiveUnitsServer  # noqa: E402
from units_api import ApiError, UnitsApi  # noqa: E402

VARIANTS = {
    "unit_id NULL": dict(drop_cols=("unit_id",)),
    "unit_id, sku, config_key dropped": dict(drop_cols=("unit_id", "sku", "config_key")),
    "capped pages + ignored filters": dict(drop_cols=("unit_id", "sku", "config_key"), page_cap=7, ignore_filters=True),
}


def api_for(srv: LiveUnitsServer) -> UnitsApi:
    return UnitsApi("https://api.test/v1", "t", http=srv.http, multipart=srv.multipart, fetch=srv.fetch, sleep=lambda s: None)


def seed_other_units(srv: LiveUnitsServer, n: int = 30) -> None:
    for i in range(n):
        srv.seed(**{"unit_id": f"OLD_{i}", "source": "ebay", "source_item_id": f"old-{i}", "title": f"old {i}"})


class IdentityHelpers(unittest.TestCase):
    def test_with_unit_identity_fills_all_three(self):
        a = with_unit_identity({"unit_id": "A"})
        self.assertEqual((a["unit_id"], a["sku"], a["source_item_id"]), ("A", "A", "A"))
        p = with_unit_identity({"unit_id": "U", "source_item_id": "discord-1-item-1"})
        self.assertEqual((p["unit_id"], p["sku"], p["source_item_id"]), ("U", "U", "discord-1-item-1"))
        self.assertEqual(with_unit_identity({"sku": "S"})["unit_id"], "S")
        self.assertEqual(with_unit_identity({"title": "x"}), {"title": "x"})

    def test_intake_meta_key_is_an_alias(self):
        row = {"id": 5, "ebay_sync_meta": json.dumps({"intake": {"unit_key": "ITEM_DISC_X_1"}})}
        self.assertIn("ITEM_DISC_X_1", unit_aliases(row))


class ResolverTests(unittest.TestCase):
    def test_resolution_survives_every_live_quirk(self):
        for name, kw in VARIANTS.items():
            with self.subTest(name):
                srv = LiveUnitsServer(**kw)
                seed_other_units(srv)
                api = api_for(srv)
                payload = {
                    "unit_id": "ITEM_DISC_52630D_1", "source": "discord", "source_item_id": "discord-9-item-1",
                    "config_key": "component|discord|ITEM_DISC_52630D_1",
                    "ebay_sync_meta": {"intake": {"unit_key": "ITEM_DISC_52630D_1", "state": "received"}},
                }
                resp = api.post_unit(payload)
                self.assertEqual(resp, {"ok": True, "written": 1})
                nid = api.created_key(payload, resp)
                self.assertEqual(srv.rows[int(nid)]["source_item_id"], "discord-9-item-1")
                # a fresh process (empty cache) finds it again by the minted id
                api2 = api_for(srv)
                api2.patch_unit("ITEM_DISC_52630D_1", {"status": "held"})
                self.assertEqual(srv.rows[int(nid)]["status"], "held")
                self.assertEqual(api2.get_unit("ITEM_DISC_52630D_1")["id"], int(nid))

    def test_404_re_resolves_a_stale_cached_key(self):
        srv = LiveUnitsServer()
        api = api_for(srv)
        api.post_unit({"unit_id": "U1", "source": "discord", "source_item_id": "s-1", "ebay_sync_meta": {"intake": {"unit_key": "U1"}}})
        api.patch_unit("U1", {"title": "a"})
        old = next(iter(srv.rows))
        new = srv.mutate_id(old)
        api.patch_unit("U1", {"title": "b"})
        self.assertEqual(srv.rows[new]["title"], "b")

    def test_unresolvable_post_is_an_error_not_a_silent_minted_key(self):
        srv = LiveUnitsServer()
        api = api_for(srv)
        with self.assertRaises(ApiError) as cm:
            api.created_key({"unit_id": "NOPE", "source": "discord"}, {"ok": True, "written": 1})
        self.assertEqual(cm.exception.status, 404)

    def test_list_scan_follows_capped_pages_and_stops_on_repeats(self):
        srv = LiveUnitsServer(page_cap=7)
        seed_other_units(srv, 40)
        r = UnitResolver(lambda m, p, b=None: srv.handle(m, "https://x/v1" + p, b))
        self.assertEqual(len(r.list_rows(limit=200)), 40)
        stuck = LiveUnitsServer(page_cap=7)
        seed_other_units(stuck, 20)
        orig = stuck.handle
        stuck.handle = lambda m, u, b: orig(m, u.replace("offset=7", "offset=0").replace("offset=14", "offset=0"), b)
        r2 = UnitResolver(lambda m, p, b=None: stuck.handle(m, "https://x/v1" + p, b))
        self.assertEqual(len(r2.list_rows(limit=200)), 7)


class IntakeEndToEnd(unittest.TestCase):
    def test_create_process_skip_against_the_live_fake(self):
        for name, kw in VARIANTS.items():
            with self.subTest(name):
                srv = LiveUnitsServer(**kw)
                seed_other_units(srv, 12)
                api = api_for(srv)
                spool = Path(tempfile.mkdtemp())
                eng = IntakeEngine(api, FakeVl(), environ=ENV, spool_dir=spool)
                up = make_upload(spool, message_id="9001", content="qty:2", images=[sharp_jpeg(1)])
                acc = eng.accept(up)
                self.assertFalse([u for u in acc["units"] if u.get("error")], acc)
                key = acc["units"][0]["unit_id"]
                res = eng.process_unit(key)
                self.assertIn("write", res.steps)
                self.assertIn("media", res.steps)
                row = srv.rows[int(api.path_key(key))]
                self.assertEqual(len(row["media"]), 1)
                self.assertEqual(row["qty_on_hand"], 2)
                board = {b["unit_id"]: b for b in eng.board()}
                self.assertIn(key, board)
                self.assertEqual(len(board[key]["photos"]), 1)
                # a restarted worker (empty cache) can still PATCH by the key the gateway holds
                eng2 = IntakeEngine(api_for(srv), FakeVl(), environ=ENV, spool_dir=spool)
                eng2.api.patch_unit(key, {"status": "draft"})
                self.assertEqual(ref_of(eng2.api.get_unit(key)), key)


def poller_http(srv):
    """http_json's sanitizing front half in front of the fake server."""

    def http(method, url, *, token="", body=None, timeout=60):
        return srv.http(method, url, token=token, body=poller.sanitize_units_body(method, url, body), timeout=timeout)

    return http


class PollerPaths(unittest.TestCase):
    def test_post_identity_lookup_and_finalize(self):
        srv = LiveUnitsServer(drop_cols=("unit_id", "sku", "config_key"))
        seed_other_units(srv, 5)
        with mock.patch.object(poller, "http_json", poller_http(srv)):
            body = {"unit_id": "LOT_MAIL_AB12CD_1", "source": "mail", "source_item_id": "mail-18-lot-1", "item_type": "lot"}
            poller.http_json("POST", "https://api.test/v1/units", token="t", body=body)
        with mock.patch.object(poller, "http_json", poller_http(srv)):
            nid = poller.lookup_numeric_unit_id(inv_token="t", inv_base="https://api.test/v1", source_item_id="mail-18-lot-1", unit_id="LOT_MAIL_AB12CD_1")
            self.assertTrue(nid)
            out = poller.finalize_unit_fields(
                inv_token="t", inv_base="https://api.test/v1", unit_ref=nid,
                desired={"title": "Lot of RAM", "ebay_inventory_item": {"product": {"title": "Lot of RAM"}}}, use_media_urls=False,
            )
        self.assertTrue(out["ok"], out)
        self.assertEqual(srv.rows[int(nid)]["title"], "Lot of RAM")

    def test_finalize_by_minted_id_when_the_api_keeps_config_key(self):
        srv = LiveUnitsServer(drop_cols=("unit_id",))
        seed_other_units(srv, 5)
        with mock.patch.object(poller, "http_json", poller_http(srv)):
            poller.http_json("POST", "https://api.test/v1/units", token="t", body={
                "unit_id": "LOT_MAIL_ZZ_1", "source": "mail", "source_item_id": "mail-1-lot-1", "config_key": "lot|mail|LOT_MAIL_ZZ_1"})
            out = poller.finalize_unit_fields(
                inv_token="t", inv_base="https://api.test/v1", unit_ref="LOT_MAIL_ZZ_1", desired={"title": "T"}, use_media_urls=False)
        self.assertTrue(out["ok"], out)
        self.assertEqual([r for r in srv.rows.values() if r.get("source") == "mail"][0]["title"], "T")

    def test_sanitize_adds_identity_on_post_only(self):
        sent = poller.sanitize_units_body("POST", "https://x/v1/units", {"unit_id": "U"})
        self.assertEqual((sent["sku"], sent["source_item_id"]), ("U", "U"))
        patch = poller.sanitize_units_body("PATCH", "https://x/v1/units/5", {"title": "t"})
        self.assertNotIn("sku", patch)


class UnitsSyncPaths(unittest.TestCase):
    def test_get_patch_delete_create_by_minted_key(self):
        from ebay import units_sync as us

        srv = LiveUnitsServer(drop_cols=("unit_id", "sku", "config_key"))
        units = us.UnitsApi("https://api.test/v1", "t", srv.transport)
        code, _ = units.create_unit({"unit_id": "IMPORTED_1", "source": "ebay", "source_item_id": "IMPORTED_1"})
        self.assertEqual(code, 201)
        self.assertEqual(units.get_unit("IMPORTED_1")["source_item_id"], "IMPORTED_1")
        code, _ = units.patch_unit("IMPORTED_1", {"title": "x", "item_specifics": ""})
        self.assertEqual(code, 200)
        nid = next(iter(srv.rows))
        self.assertEqual(srv.rows[nid]["title"], "x")
        code, _ = units.delete_unit("IMPORTED_1")
        self.assertEqual(code, 200)
        self.assertEqual(srv.rows, {})


if __name__ == "__main__":
    unittest.main()
