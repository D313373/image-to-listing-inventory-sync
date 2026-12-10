"""units_sync with an in-memory units API and a fake (GET-only) eBay."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, unquote, urlparse

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))

from ebay import envelope_core as core  # noqa: E402
from ebay import units_sync as us  # noqa: E402

FX = json.loads((HERE.parents[2] / "fixtures" / "envelope" / "ram_listed.json").read_text(encoding="utf-8"))
SKU = FX["ebay"]["item"]["sku"]


class FakeUnitsApi:
    """Mimics the contract: PATCH sets columns and deep-merges envelope objects."""

    def __init__(self, rows):
        self.rows = {r["id"]: copy.deepcopy(r) for r in rows}
        self.calls = []

    def transport(self, method, url, headers, body):
        self.calls.append((method, url))
        assert headers["Authorization"] == "Bearer tok"
        u = urlparse(url)
        path = u.path.replace("/v1", "", 1)
        if method == "GET" and path == "/units":
            q = parse_qs(u.query)
            lim, off = int(q["limit"][0]), int(q["offset"][0])
            rows = sorted(self.rows.values(), key=lambda r: r["id"])[off : off + lim]
            return 200, {"items": copy.deepcopy(rows), "total": len(self.rows)}
        key = unquote(path.split("/")[2])
        row = next((r for r in self.rows.values() if str(r["id"]) == key or r["unit_id"] == key), None)
        if row is None:
            return 404, {}
        if method == "GET":
            return 200, copy.deepcopy(row)
        if method == "PATCH":
            for k, v in json.loads(body).items():
                row[k] = core.deep_merge(row.get(k) or {}, v) if k in core.ENVELOPE_COLUMNS else v
            return 200, copy.deepcopy(row)
        return 405, {}

    @property
    def patches(self):
        return [c for c in self.calls if c[0] == "PATCH"]


class FakeEbay:
    def __init__(self, listed=True):
        self.gets = []
        self.listed = listed
        self.fail_429 = 0

    def request(self, method, path, *, token, body=None, **kw):
        assert method == "GET" and body is None
        self.gets.append(path)
        if self.fail_429:
            self.fail_429 -= 1
            return 429, {}
        if not self.listed:
            return 404, {"errors": [{"errorId": 25702}]}
        e = FX["ebay"]
        if "/inventory_item?limit=" in path:
            return 200, {"inventoryItems": [copy.deepcopy(e["item"])]}
        if path.endswith("/product_compatibility"):
            return 200, copy.deepcopy(e["compat"])
        if "/inventory_item/" in path:
            return 200, copy.deepcopy(e["item"])
        if "/offer/" in path:
            return 200, copy.deepcopy(e["offer"])
        if "/offer?sku=" in path:
            return 200, {"offers": [copy.deepcopy(e["offer"])], "total": 1}
        return 500, {}


def make_rows():
    listed = copy.deepcopy(FX["unit_before"])
    listed["ebay_sku"] = SKU  # identity known (e.g. from earlier migration), rest blank
    draft = {"id": 99, "unit_id": "ITEM_MAIL_AAAAAA_1", "status": "draft", "title": None,
             "ebay_inventory_item": {}, "ebay_offer": {}}
    return [listed, draft]


class UnitsSyncTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeUnitsApi(make_rows())
        self.units = us.UnitsApi("https://api.example/v1", "tok", self.api.transport)
        self.ebay_fake = FakeEbay()
        self.reader = us.EbayReader(lambda: "t", self.ebay_fake.request, sleep=lambda s: None)

    def run_sync(self, **kw):
        return us.run_sync(self.units, self.reader, now="2026-12-08T00:00:00Z", **kw)

    def test_dry_run_writes_nothing_and_reports_coverage(self):
        rep = self.run_sync()
        self.assertEqual(rep["mode"], "dry-run")
        self.assertEqual(self.api.patches, [])
        self.assertEqual(rep["outcomes"], {"would_patch": 1, "skipped": 1})
        skipped = [u for u in rep["units"] if u["outcome"] == "skipped"][0]
        self.assertEqual(skipped["reason"], "no_ebay_identity")
        cov = rep["coverage"]
        for f in ("qty_on_hand", "list_price", "ebay_offer_id", "ebay_item_id", "description_html", "item_specifics", "category_id"):
            self.assertEqual(cov[f]["before"], 0, f)
            self.assertEqual(cov[f]["after_if_applied"], 1, f)
        self.assertTrue(all(g.startswith("/sell/inventory/v1/") for g in self.ebay_fake.gets))

    def test_apply_fills_units_then_second_run_is_noop(self):
        rep = self.run_sync(apply=True)
        self.assertEqual(rep["outcomes"], {"patched": 1, "skipped": 1})
        self.assertEqual(len(self.api.patches), 1)
        stored = self.api.rows[24]
        self.assertTrue(all(core.coverage(stored).values()))
        self.assertEqual(stored["status"], "listed")
        self.assertEqual(stored["ebay_offer"]["someFutureOfferField"], 7)
        self.assertEqual(stored["ebay_inventory_item"]["conditionDescriptors"][0]["name"], "40001")
        n = len(self.api.patches)
        rep2 = self.run_sync(apply=True)
        self.assertEqual(rep2["outcomes"], {"unchanged": 1, "skipped": 1})
        self.assertEqual(len(self.api.patches), n)

    def test_unit_id_filter_and_only_incomplete(self):
        self.run_sync(apply=True)
        self.ebay_fake.gets.clear()
        rep = self.run_sync(only_incomplete=True)
        self.assertEqual(rep["outcomes"].get("unchanged"), 1)
        self.assertEqual([g for g in self.ebay_fake.gets if "RAMCRUCIAL" in g], [])
        rep = self.run_sync(unit_ids=["RAM_CRUCIAL_16GB_3200_7F153E"])
        self.assertEqual(rep["units_seen"], 1)

    def test_not_on_ebay(self):
        self.ebay_fake.listed = False
        rep = self.run_sync()
        u = [x for x in rep["units"] if x["unit_id"] == "RAM_CRUCIAL_16GB_3200_7F153E"][0]
        self.assertEqual((u["outcome"], u["reason"]), ("skipped", "not_on_ebay"))

    def test_retries_429_then_succeeds(self):
        self.ebay_fake.fail_429 = 2
        rep = self.run_sync()
        self.assertEqual(rep["outcomes"]["would_patch"], 1)

    def test_ebay_reader_refuses_writes(self):
        with self.assertRaises(us.ReadOnlyViolation):
            self.reader._call("PUT", "/sell/inventory/v1/inventory_item/X")
        with self.assertRaises(us.ReadOnlyViolation):
            self.reader._call("POST", "/sell/inventory/v1/offer/1/publish")
        self.assertFalse(hasattr(self.reader, "put") or hasattr(self.reader, "post"))

    def test_ops_status_never_patched(self):
        rep = self.run_sync(apply=True, adopt_ebay_ops=True)
        self.assertEqual(self.api.rows[24]["status"], "listed")
        self.assertEqual(rep["outcomes"]["patched"], 1)

    def test_identity_map_seeds_units_without_ebay_identity(self):
        self.api.rows[24].pop("ebay_sku")
        rep = self.run_sync()
        self.assertEqual(rep["outcomes"], {"skipped": 2})
        rep = self.run_sync(identity_map={"RAM_CRUCIAL_16GB_3200_7F153E": SKU})
        self.assertEqual(rep["outcomes"], {"would_patch": 1, "skipped": 1})
        rep = self.run_sync(apply=True, identity_map={"24": f"offer:{FX['ebay']['offer']['offerId']}"})
        self.assertEqual(rep["outcomes"], {"patched": 1, "skipped": 1})
        self.assertEqual(self.api.rows[24]["ebay_sku"], SKU)

    def test_list_skus_is_read_only_paged(self):
        def req(method, path, *, token, body=None, **kw):
            assert method == "GET" and "/inventory_item?limit=2&offset=" in path
            off = int(path.rsplit("=", 1)[1])
            items = [{"sku": f"S{off + i}", "product": {"title": "t"}} for i in range(2 if off < 2 else 1)]
            return 200, {"inventoryItems": items}

        out = us.list_ebay_skus(us.EbayReader(lambda: "t", req), page=2)
        self.assertEqual([o["sku"] for o in out], ["S0", "S1", "S2"])

    def test_cli_defaults_to_dry_run(self):
        args = us.build_parser().parse_args([])
        self.assertFalse(args.apply)
        with self.assertRaises(SystemExit):
            us.build_parser().parse_args(["--apply", "--dry-run"])


def live_rows():
    """Shape seen on the live API: numeric id (string), unit_id / sku / ebay_* all null."""
    base = {"unit_id": None, "sku": None, "ebay_sku": None, "ebay_offer_id": None, "status": "draft",
            "ebay_inventory_item": {}, "ebay_offer": {}}
    r24 = dict(base, id="24", source_item_id="RAM_CRUCIAL_16GB_3200_7F153E", title="Crucial 16GB DDR4-3200",
               qty_on_hand=None, list_price=None, **{k: FX["unit_before"].get(k) for k in ("description_html", "item_specifics", "category_id")})
    r25 = dict(base, id="25", source_item_id="RAM_SAMSUNG_2GB_1600_3DA6E7", title="Samsung 2GB DDR3")
    bare = dict(base, id="26", source_item_id=None, title="Mystery lot")
    return [r24, r25, bare]


class NullUnitIdTest(unittest.TestCase):
    def setUp(self):
        self.api = FakeUnitsApi(live_rows())
        self.units = us.UnitsApi("https://api.example/v1", "tok", self.api.transport)
        self.ebay_fake = FakeEbay()
        self.reader = us.EbayReader(lambda: "t", self.ebay_fake.request, sleep=lambda s: None)

    def run_sync(self, **kw):
        return us.run_sync(self.units, self.reader, now="2026-12-08T00:00:00Z", **kw)

    def test_identifier_precedence(self):
        r = live_rows()[0]
        self.assertEqual(core.unit_ref(r), "RAM_CRUCIAL_16GB_3200_7F153E")
        self.assertEqual(core.unit_ref_field(r), "source_item_id")
        self.assertEqual(core.unit_ref({"id": "7"}), "7")
        self.assertEqual(core.unit_ref({"id": 7, "sku": "S", "source_item_id": "X"}), "S")
        self.assertEqual(core.unit_ref({"id": 7, "unit_id": "U", "sku": "S"}), "U")
        self.assertEqual(core.unit_ref({}), "")
        self.assertTrue(core.unit_matches(r, 24) and core.unit_matches(r, "24"))
        self.assertTrue(core.unit_matches(r, "RAM_CRUCIAL_16GB_3200_7F153E"))
        self.assertFalse(core.unit_matches(r, "") or core.unit_matches(r, "nope"))
        self.assertEqual(core.unit_path_key({"id": "24", "unit_id": "U"}), "24")

    def test_every_row_reported_with_ref_and_title_even_with_no_identity(self):
        rep = self.run_sync()
        self.assertEqual(rep["units_seen"], 3)
        self.assertEqual(rep["outcomes"], {"skipped": 3})
        by_id = {str(u["id"]): u for u in rep["units"]}
        self.assertEqual(by_id["24"]["ref"], "RAM_CRUCIAL_16GB_3200_7F153E")
        self.assertEqual(by_id["24"]["title"], "Crucial 16GB DDR4-3200")
        self.assertEqual(by_id["24"]["reason"], "no_ebay_identity")
        self.assertIn('"RAM_CRUCIAL_16GB_3200_7F153E": "<ebay sku>"', by_id["24"]["hint"])
        self.assertEqual(by_id["26"]["ref"], "26")
        self.assertEqual(by_id["26"]["ref_field"], "id")
        text = us.format_summary(rep)
        self.assertIn("units_seen=3", text)
        self.assertIn("no_ebay_identity", text)
        self.assertIn("Mystery lot", text)
        self.assertEqual(self.api.patches, [])

    def test_unit_id_filter_matches_any_identifier(self):
        for key in ("RAM_CRUCIAL_16GB_3200_7F153E", "24"):
            rep = self.run_sync(unit_ids=[key], identity_map={"24": SKU})
            self.assertEqual(rep["units_seen"], 1, key)
            self.assertEqual(rep["outcomes"], {"would_patch": 1}, key)
            self.assertEqual(rep["unit_id_unmatched"], [])

    def test_unmatched_unit_id_is_loud_not_silent(self):
        rep = self.run_sync(unit_ids=["NOPE"])
        self.assertEqual(rep["units_seen"], 0)
        self.assertEqual(rep["unit_id_unmatched"], ["NOPE"])
        self.assertTrue(any("units_seen=0" in w and "NOPE" in w for w in rep["warnings"]))
        text = us.format_summary(rep)
        self.assertIn("units_seen=0", text)
        self.assertIn("WARNING", text)
        rep = self.run_sync(unit_ids=["24", "NOPE"])
        self.assertEqual(rep["units_seen"], 1)
        self.assertTrue(any("not matched" in w for w in rep["warnings"]))

    def test_sku_map_keyed_by_source_item_id_and_unused_keys_reported(self):
        rep = self.run_sync(identity_map={"RAM_CRUCIAL_16GB_3200_7F153E": SKU, "typo": "X"})
        self.assertEqual(rep["outcomes"], {"would_patch": 1, "skipped": 2})
        u = [x for x in rep["units"] if str(x["id"]) == "24"][0]
        self.assertEqual(u["identity_source"], "sku-map")
        self.assertTrue(any("typo" in w for w in rep["warnings"]))

    def test_apply_patches_by_numeric_id_and_second_run_unchanged(self):
        rep = self.run_sync(apply=True, identity_map={"RAM_CRUCIAL_16GB_3200_7F153E": SKU})
        self.assertEqual(rep["outcomes"], {"patched": 1, "skipped": 2})
        self.assertEqual([u for m, u in self.api.patches], ["https://api.example/v1/units/24"])
        stored = self.api.rows["24"]
        self.assertEqual(stored["ebay_sku"], SKU)
        self.assertIsNone(stored["unit_id"])  # the sync never invents unit_id
        rep2 = self.run_sync(apply=True, identity_map={"RAM_CRUCIAL_16GB_3200_7F153E": SKU})
        self.assertEqual(rep2["outcomes"], {"unchanged": 1, "skipped": 2})

    def test_sku_from_unit_sku(self):
        self.api.rows["25"]["sku"] = SKU
        rep = self.run_sync(sku_from_unit_sku=True)
        u = [x for x in rep["units"] if str(x["id"]) == "25"][0]
        self.assertEqual((u["outcome"], u["identity_source"], u["ref"]), ("would_patch", "unit.sku", SKU))

    def test_list_brief_and_suggestions(self):
        brief = us.list_units_brief(self.api.rows.values())
        self.assertEqual({b["id"] for b in brief}, {"24", "25", "26"})
        self.assertEqual(brief[0].keys() >= {"ref", "id", "unit_id", "sku", "source_item_id", "title"}, True)
        ebay_skus = [{"sku": SKU, "title": "crucial  16GB DDR4-3200", "quantity": 2}, {"sku": "OTHER", "title": "Other"}]
        sug = us.suggest_sku_map(brief, ebay_skus)
        self.assertEqual(sug, {"RAM_CRUCIAL_16GB_3200_7F153E": SKU})  # exact (case/space-insensitive) title match only

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        env = {"S_MART_API_TOKEN": "tok"}
        real = us.UnitsApi
        fake_units = lambda base, token: real(base, token, self.api.transport)  # noqa: E731
        with mock.patch.dict(os.environ, env), mock.patch.object(us, "UnitsApi", fake_units), \
                mock.patch("ebay.auth.get_user_access_token", lambda: "t"), \
                mock.patch("ebay.http_util.request_json", self.ebay_fake.request), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = us.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_main_prints_summary_and_json_and_exit_codes(self):
        rc, out, err = self.run_main(["--dry-run"])
        self.assertEqual(rc, 0)
        self.assertIn("units_seen=3", err)
        self.assertEqual(json.loads(out)["units_seen"], 3)
        rc, out, err = self.run_main(["--dry-run", "--unit-id", "NOPE"])
        self.assertEqual(rc, 4)
        self.assertIn("units_seen=0", err)
        self.assertEqual(json.loads(out)["units_seen"], 0)

    def test_main_list_skus_shows_units_and_ebay(self):
        rc, out, err = self.run_main(["--list-skus"])
        self.assertEqual(rc, 0)
        doc = json.loads(out)
        self.assertEqual({u["id"] for u in doc["units"]}, {"24", "25", "26"})
        self.assertIn("RAM_CRUCIAL_16GB_3200_7F153E", doc["sku_map_template"])
        self.assertIn("source_item_id=RAM_CRUCIAL_16GB_3200_7F153E", err)


if __name__ == "__main__":
    unittest.main()
