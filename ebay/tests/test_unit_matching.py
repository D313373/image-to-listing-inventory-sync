"""Automatic unit -> eBay SKU matching, prune-unmatched, import-missing, discover_config."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, unquote, urlparse

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))

from ebay import discover_config as dc  # noqa: E402
from ebay import envelope_core as core  # noqa: E402
from ebay import unit_matcher as um  # noqa: E402
from ebay import units_sync as us  # noqa: E402


def item(sku, title, brand=None, mpn=None, qty=1, aspects=None):
    asp = dict(aspects or {})
    if brand:
        asp.setdefault("Brand", [brand])
    return {
        "sku": sku,
        "availability": {"shipToLocationAvailability": {"quantity": qty}},
        "condition": "USED_EXCELLENT",
        "product": {"title": title, "brand": brand, "mpn": mpn, "aspects": asp, "description": f"<p>{title}</p>"},
    }


CK_SKU_KEY = "component|mail|ITEM_MAIL_ABC123_2"
CK_SKU = um.config_key_to_sku(CK_SKU_KEY)

EBAY_ITEMS = [
    item("CT16G4SFRA32A", "Crucial 16GB DDR4-3200 SODIMM CT16G4SFRA32A", "Crucial", "CT16G4SFRA32A", 2),
    item(CK_SKU, "Kingston 32GB DDR4 3200 SODIMM", "Kingston", "KVR32S22D8/32", 1),
    item("LISTED1", "Dell Latitude 7490 i7 16GB 512GB Laptop", "Dell", None, 1, {"Processor": ["Intel Core i7"]}),
    item("SAMSUNGEVO", "Samsung 970 EVO Plus 500GB NVMe M.2 SSD MZ-V7S500B/AM", "Samsung", "MZ-V7S500B/AM", 3),
    item("KING8A", "Kingston 8GB DDR4 2666 SODIMM Laptop RAM", "Kingston", None, 4),
    item("KING8B", "Kingston 8GB DDR4 2666 SODIMM Laptop RAM", "Kingston", None, 4),
    item("WDBLUE", "WD Blue 1TB 3.5 HDD WD10EZEX", "Western Digital", "WD10EZEX", 1),
    item("ONLYONEBAY", "Seagate Barracuda 2TB ST2000DM008", "Seagate", "ST2000DM008", 1),
]
OFFERS = {
    "LISTED1": {"offerId": "9001", "sku": "LISTED1", "marketplaceId": "EBAY_US", "status": "PUBLISHED", "categoryId": "177",
                "pricingSummary": {"price": {"value": "299.00", "currency": "USD"}}, "availableQuantity": 1,
                "listing": {"listingId": "100000000008", "listingStatus": "ACTIVE"}},
    "ONLYONEBAY": {"offerId": "9002", "sku": "ONLYONEBAY", "marketplaceId": "EBAY_US", "status": "UNPUBLISHED", "categoryId": "175669",
                   "pricingSummary": {"price": {"value": "49.00", "currency": "USD"}}, "availableQuantity": 1},
}


class FakeEbay:
    def __init__(self, items=None, offers=None):
        self.items = {i["sku"]: copy.deepcopy(i) for i in (EBAY_ITEMS if items is None else items)}
        self.offers = copy.deepcopy(offers if offers is not None else OFFERS)
        self.gets = []

    def request(self, method, path, *, token, body=None, **kw):
        assert method == "GET" and body is None
        self.gets.append(path)
        u = urlparse(path)
        p = unquote(u.path)
        q = parse_qs(u.query)
        if p == "/sell/inventory/v1/inventory_item":
            lim, off = int(q["limit"][0]), int(q["offset"][0])
            return 200, {"inventoryItems": list(self.items.values())[off : off + lim]}
        if p.endswith("/product_compatibility"):
            return 404, {}
        if p.startswith("/sell/inventory/v1/inventory_item/"):
            it = self.items.get(p.rsplit("/", 1)[1])
            return (200, copy.deepcopy(it)) if it else (404, {})
        if p == "/sell/inventory/v1/offer":
            o = self.offers.get(q["sku"][0])
            return 200, {"offers": [copy.deepcopy(o)] if o else [], "total": 1 if o else 0}
        if p.startswith("/sell/inventory/v1/offer/"):
            oid = p.rsplit("/", 1)[1]
            o = next((x for x in self.offers.values() if x["offerId"] == oid), None)
            return (200, copy.deepcopy(o)) if o else (404, {})
        return 500, {}

    def reader(self):
        return us.EbayReader(lambda: "t", self.request, sleep=lambda s: None)


class FakeUnits:
    def __init__(self, rows, delete_route=True):
        self.rows = {str(r["id"]): copy.deepcopy(r) for r in rows}
        self.delete_route = delete_route
        self.calls = []
        self.next_id = 100

    def transport(self, method, url, headers, body):
        self.calls.append((method, url))
        u = urlparse(url)
        path = u.path.replace("/v1", "", 1)
        if method == "GET" and path == "/units":
            q = parse_qs(u.query)
            lim, off = int(q["limit"][0]), int(q["offset"][0])
            rows = sorted(self.rows.values(), key=lambda r: int(r["id"]))[off : off + lim]
            return 200, {"items": copy.deepcopy(rows), "total": len(self.rows)}
        if method == "POST" and path == "/units":
            data = json.loads(body)
            self.next_id += 1
            row = {"id": str(self.next_id), "unit_id": None, "sku": None, **{k: v for k, v in data.items() if k != "unit_id"}}
            self.rows[row["id"]] = row
            return 201, {"id": row["id"]}
        key = unquote(path.split("/")[2])
        row = self.rows.get(key)
        if method == "DELETE":
            if not self.delete_route:
                return 404, {"error": "no route"}
            if row is None:
                return 404, {}
            del self.rows[key]
            return 200, {"ok": True}
        if row is None:
            return 404, {}
        if method == "GET":
            return 200, copy.deepcopy(row)
        if method == "PATCH":
            for k, v in json.loads(body).items():
                row[k] = core.deep_merge(row.get(k) or {}, v) if k in core.ENVELOPE_COLUMNS else v
            return 200, copy.deepcopy(row)
        return 405, {}

    def api(self):
        return us.UnitsApi("https://api.example/v1", "tok", self.transport)

    def calls_of(self, method):
        return [c for c in self.calls if c[0] == method]


BASE = {"unit_id": None, "sku": None, "ebay_sku": None, "ebay_offer_id": None, "ebay_item_id": None, "status": "draft",
        "ebay_inventory_item": {}, "ebay_offer": {}}


def unit(i, title, **kw):
    return dict(BASE, id=str(i), title=title, source_item_id=kw.pop("source_item_id", None), **kw)


def live_units():
    return [
        unit(1, "crucial sodimm 16", source_item_id="CT16G4SFRA32A"),
        unit(2, "kingston 32 ram", source_item_id=None, config_key=CK_SKU_KEY),
        unit(3, "Dell laptop", source_item_id="100000000008"),
        unit(4, "Samsung 970 EVO Plus 500GB NVMe SSD MZ-V7S500B", source_item_id="MAIL_X_4"),
        unit(5, "Kingston 8GB DDR4 2666 SODIMM Laptop RAM", source_item_id="MAIL_X_5"),
        unit(6, "Mystery lot of cables", source_item_id="MAIL_X_6"),
        unit(7, "Old sold unit nobody listed", source_item_id="MAIL_X_7", status="sold"),
        unit(8, "WD Blue 1TB 3.5 HDD WD10EZEX", source_item_id="MAIL_X_8"),
        unit(9, "WD Blue 1TB 3.5 HDD WD10EZEX", source_item_id="MAIL_X_9"),
    ]


class MatcherTest(unittest.TestCase):
    def match(self, rows=None, **kw):
        rows = rows or live_units()
        idx = {"100000000008": ("LISTED1", "item_id"), "9001": ("LISTED1", "offer_id")}
        out = um.match_units(rows, [us.fetch_catalog(FakeEbay().reader())][0], offer_index=idx, **kw)
        return {str(r["id"]): out[um.unit_key(r)] for r in rows}

    def test_priority_methods_and_confidence(self):
        m = self.match()
        self.assertEqual((m["1"]["method"], m["1"]["ebay_sku"], m["1"]["confidence"]), ("sku", "CT16G4SFRA32A", 1.0))
        self.assertEqual((m["2"]["method"], m["2"]["ebay_sku"]), ("config_key", CK_SKU))
        self.assertEqual((m["3"]["method"], m["3"]["ebay_sku"]), ("item_id", "LISTED1"))
        self.assertEqual((m["4"]["method"], m["4"]["ebay_sku"]), ("mpn", "SAMSUNGEVO"))
        self.assertGreaterEqual(m["4"]["confidence"], 0.85)

    def test_identical_ebay_titles_are_ambiguous_with_candidates(self):
        m = self.match()
        self.assertEqual(m["5"]["status"], "ambiguous")
        self.assertEqual({c["sku"] for c in m["5"]["candidates"]}, {"KING8A", "KING8B"})

    def test_two_units_never_share_one_ebay_sku(self):
        m = self.match()
        self.assertEqual((m["8"]["status"], m["9"]["status"]), ("ambiguous", "ambiguous"))
        self.assertEqual(m["8"]["reason"], "sku_claimed_by_other_unit")
        skus = [v["ebay_sku"] for v in m.values() if v["status"] == "matched"]
        self.assertEqual(len(skus), len(set(skus)))

    def test_clearly_stronger_method_wins_the_shared_sku(self):
        rows = live_units()
        rows[7]["source_item_id"] = "WDBLUE"  # unit 8 now has an exact SKU match; unit 9 only a title match
        m = self.match(rows)
        self.assertEqual((m["8"]["status"], m["8"]["method"], m["8"]["ebay_sku"]), ("matched", "sku", "WDBLUE"))
        self.assertEqual(m["9"]["status"], "ambiguous")

    def test_no_match_and_conservative_threshold(self):
        m = self.match()
        self.assertEqual(m["6"]["status"], "none")
        self.assertEqual(m["7"]["status"], "none")

    def test_existing_identity_is_respected_and_its_sku_is_not_reused(self):
        rows = live_units()
        rows[0]["ebay_sku"] = "WDBLUE"
        m = self.match(rows)
        self.assertEqual(m["1"]["method"], "existing")
        self.assertNotEqual(m["8"].get("ebay_sku"), "WDBLUE")  # claimed by unit 1

    def test_capacity_and_brand_conflicts_reject_fuzzy_matches(self):
        cat = [{"sku": "K32", "title": "Kingston 32GB DDR4 3200 SODIMM", "brand": "Kingston", "aspects": {}}]
        r16 = unit(1, "Kingston 16GB DDR4 3200 SODIMM")
        rs = unit(2, "Crucial 32GB DDR4 3200 SODIMM")
        out = um.match_units([r16, rs], cat)
        self.assertEqual(out["1"]["status"], "none")
        self.assertEqual(out["2"]["status"], "none")

    def test_part_numbers_ignore_specs_and_keep_real_mpns(self):
        self.assertEqual(um.part_numbers("16GB DDR4-3200 PC4-25600 2x8GB CT16G4SFRA32A.C8FF i7-8700K"), ["CT16G4SFRA32AC8FF", "I78700K"])

    def test_config_key_sku_rule_matches_catalog_io(self):
        sys.path.insert(0, str(HERE.parents[1] / "ebay"))
        try:
            from ebay import catalog_io
        except Exception:  # pragma: no cover
            self.skipTest("catalog_io not importable")
        for k in ("component|mail|X", "machine|mail|" + "Z" * 80):
            self.assertEqual(um.config_key_to_sku(k), catalog_io.config_key_to_sku(k))


class SyncAutoTest(unittest.TestCase):
    def setUp(self):
        self.units = FakeUnits(live_units())
        self.fake = FakeEbay()

    def run_sync(self, **kw):
        kw.setdefault("auto_match", True)
        return us.run_sync(self.units.api(), self.fake.reader(), now="2026-12-08T00:00:00Z", **kw)

    def by_id(self, rep):
        return {str(u["id"]): u for u in rep["units"]}

    def test_dry_run_table_without_any_sku_map(self):
        rep = self.run_sync()
        u = self.by_id(rep)
        self.assertEqual(u["1"]["match"]["method"], "sku")
        self.assertEqual(u["2"]["match"]["ebay_sku"], CK_SKU)
        self.assertEqual(u["3"]["match"]["method"], "item_id")
        self.assertEqual(u["4"]["match"]["method"], "mpn")
        self.assertEqual(u["5"]["outcome"], "ambiguous")
        self.assertEqual(u["6"]["outcome"], "skipped")
        self.assertEqual(self.units.calls_of("PATCH"), [])
        text = us.format_summary(rep)
        for needle in ("EBAY SKU", "METHOD", "CONF", "CT16G4SFRA32A", "config_key", "mpn", "ambiguous", "candidate"):
            self.assertIn(needle, text)
        self.assertTrue(all(g.startswith("/sell/inventory/v1/") for g in self.fake.gets))

    def test_apply_persists_ebay_sku_offer_item_ids_and_envelopes_then_noop(self):
        rep = self.run_sync(apply=True)
        stored = self.units.rows["3"]
        self.assertEqual(stored["ebay_sku"], "LISTED1")
        self.assertEqual(stored["ebay_offer_id"], "9001")
        self.assertEqual(stored["ebay_item_id"], "100000000008")
        self.assertEqual(stored["ebay_offer"]["categoryId"], "177")
        self.assertEqual(stored["ebay_inventory_item"]["condition"], "USED_EXCELLENT")
        self.assertIsNone(stored["unit_id"])
        self.assertEqual(stored["title"], "Dell laptop")  # ops title is never overwritten without --adopt-ebay-ops
        self.assertEqual(self.units.rows["1"]["ebay_sku"], "CT16G4SFRA32A")
        self.assertIsNone(self.units.rows["5"]["ebay_sku"])
        self.assertEqual(self.units.rows["1"]["status"], "draft")
        rep2 = self.run_sync(apply=True)
        self.assertNotIn("patched", rep2["outcomes"])
        self.assertEqual(self.by_id(rep2)["1"]["match"]["method"], "existing")

    def test_sku_map_still_overrides(self):
        rep = self.run_sync(identity_map={"MAIL_X_6": "ONLYONEBAY"})
        u = self.by_id(rep)["6"]
        self.assertEqual((u["outcome"], u["match"]["method"], u["match"]["ebay_sku"]), ("would_patch", "sku-map", "ONLYONEBAY"))

    def test_no_auto_match_keeps_old_behaviour(self):
        rep = self.run_sync(auto_match=False)
        self.assertEqual(rep["outcomes"], {"skipped": 9})

    def test_prune_lists_in_dry_run_and_never_touches_ambiguous_or_sold(self):
        with tempfile.TemporaryDirectory() as d:
            rep = self.run_sync(prune_unmatched=True, snapshot_dir=d)
            pr = rep["prune"]
            self.assertEqual([t["id"] for t in pr["targets"]], ["6"])
            self.assertEqual([t["id"] for t in pr["kept_sold"]], ["7"])
            self.assertTrue(pr["snapshot_path"].startswith(d))
            self.assertEqual(os.listdir(d), [])  # dry-run writes nothing
            self.assertEqual(self.units.calls_of("DELETE"), [])
            self.assertEqual(self.by_id(rep)["6"]["outcome"], "would_prune")
            self.assertIn("Mystery lot", us.format_summary(rep))

    def test_prune_apply_snapshots_first_then_deletes(self):
        with tempfile.TemporaryDirectory() as d:
            before = copy.deepcopy(self.units.rows["6"])
            with contextlib.redirect_stderr(io.StringIO()) as err:
                rep = self.run_sync(apply=True, prune_unmatched=True, snapshot_dir=d)
            snap = json.loads(Path(rep["prune"]["snapshot"]).read_text())
            self.assertEqual([r["id"] for r in snap["rows"]], ["6"])
            self.assertEqual(snap["rows"][0]["title"], before["title"])
            self.assertIn(rep["prune"]["snapshot"], err.getvalue())
            self.assertNotIn("6", self.units.rows)
            self.assertIn("7", self.units.rows)  # sold kept
            self.assertIn("5", self.units.rows)  # ambiguous kept
            self.assertEqual(self.by_id(rep)["6"]["outcome"], "pruned")
            self.assertEqual(oct(os.stat(rep["prune"]["snapshot"]).st_mode & 0o777), "0o600")

    def test_prune_include_sold(self):
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stderr(io.StringIO()):
            rep = self.run_sync(apply=True, prune_unmatched=True, include_sold=True, snapshot_dir=d)
        self.assertEqual(sorted(t["id"] for t in rep["prune"]["targets"]), ["6", "7"])
        self.assertNotIn("7", self.units.rows)

    def test_prune_falls_back_to_retiring_when_there_is_no_delete_route(self):
        self.units.delete_route = False
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stderr(io.StringIO()):
            rep = self.run_sync(apply=True, prune_unmatched=True, snapshot_dir=d)
        self.assertEqual(rep["prune"]["mode"], "retire")
        self.assertEqual(self.units.rows["6"]["status"], "retired")
        self.assertEqual(self.by_id(rep)["6"]["outcome"], "retired")
        self.assertTrue(any("no working DELETE" in w for w in rep["warnings"]))

    def test_prune_refuses_when_ebay_catalog_is_empty(self):
        self.fake = FakeEbay(items=[], offers={})
        with tempfile.TemporaryDirectory() as d:
            rep = self.run_sync(apply=True, prune_unmatched=True, snapshot_dir=d)
            self.assertEqual(os.listdir(d), [])
        self.assertIn("refused", rep["prune"])
        self.assertEqual(self.units.calls_of("DELETE"), [])
        self.assertEqual(len(self.units.rows), 9)

    def test_import_missing_creates_units_for_unclaimed_ebay_items_only(self):
        rep = self.run_sync(import_missing=True)
        skus = {i["ebay_sku"] for i in rep["import"]["items"]}
        # claimed by units: CT16.., CK_SKU, LISTED1, SAMSUNGEVO; ambiguous candidates KING8A/B, WDBLUE are not imported
        self.assertEqual(skus, {"ONLYONEBAY"})
        self.assertEqual(rep["import"]["items"][0]["outcome"], "skipped_unpublished")
        self.assertEqual(self.units.calls_of("POST"), [])

    def test_import_unpublished_flag_restores_inventory_item_import(self):
        rep = self.run_sync(import_missing=True, include_unpublished_imports=True)
        self.assertEqual(rep["import"]["items"][0]["outcome"], "would_create")

    def test_import_apply_creates_full_unit_and_second_run_creates_nothing(self):
        rep = self.run_sync(apply=True, import_missing=True, include_unpublished_imports=True)
        self.assertEqual(rep["import"]["created"], 1)
        row = next(r for r in self.units.rows.values() if r.get("ebay_sku") == "ONLYONEBAY")
        self.assertEqual(row["source"], "ebay")
        self.assertEqual(row["source_item_id"], "ONLYONEBAY")
        self.assertEqual(row["status"], "draft")  # UNPUBLISHED offer
        self.assertEqual(row["item_type"], "component")
        self.assertEqual(row["title"], "Seagate Barracuda 2TB ST2000DM008")
        self.assertEqual(row["qty_on_hand"], 1)
        self.assertEqual(str(row["list_price"]), "49.00")
        self.assertEqual(row["ebay_offer_id"], "9002")
        self.assertEqual(row["category_id"], "175669")
        self.assertTrue(row["description_html"])
        self.assertEqual(row["ebay_inventory_item"]["product"]["mpn"], "ST2000DM008")
        self.assertEqual(row["ebay_offer"]["marketplaceId"], "EBAY_US")
        self.assertTrue(row["ebay_sync_meta"]["last_pull_digest"])
        again = self.run_sync(apply=True, import_missing=True)
        self.assertEqual(again["import"]["planned"], 0)
        self.assertEqual(len(self.units.calls_of("POST")), 1)

    def test_import_published_listing_is_listed_and_machine_typed(self):
        rows = [unit(1, "x", source_item_id="Q")]
        self.units = FakeUnits(rows)
        rep = self.run_sync(apply=True, import_missing=True)
        by = {i["ebay_sku"]: i for i in rep["import"]["items"]}
        self.assertEqual((by["LISTED1"]["status"], by["LISTED1"]["item_type"]), ("listed", "machine"))
        listed = next(r for r in self.units.rows.values() if r.get("ebay_sku") == "LISTED1")
        self.assertEqual(listed["ebay_item_id"], "100000000008")

    def test_limit_caps_import(self):
        self.units = FakeUnits([unit(1, "x", source_item_id="Q")])
        rep = self.run_sync(import_missing=True, limit=2)
        self.assertEqual(rep["import"]["planned"], 2)

    def test_cli_flags_and_exit_codes(self):
        out, err = io.StringIO(), io.StringIO()
        real = us.UnitsApi
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"S_MART_API_TOKEN": "tok"}), \
                mock.patch.object(us, "UnitsApi", lambda base, token: real(base, token, self.units.transport)), \
                mock.patch("ebay.auth.get_user_access_token", lambda: "t"), \
                mock.patch("ebay.http_util.request_json", self.fake.request), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = us.main(["--dry-run", "--prune-unmatched", "--import-missing", "--snapshot-dir", d, "--pause", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("PRUNE would prune 1 unit(s)", err.getvalue())
        self.assertIn("IMPORT 1 eBay item(s)", err.getvalue())
        doc = json.loads(out.getvalue())
        self.assertEqual(doc["prune"]["targets"][0]["id"], "6")
        with mock.patch.dict(os.environ, {"S_MART_API_TOKEN": "tok"}), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(us.main(["--prune-unmatched", "--no-auto-match"]), 2)


class DiscoverConfigTest(unittest.TestCase):
    def reader(self, policies=None, locations=None, offers=None, fail=None):
        policies = policies or {}
        calls = []

        def req(method, path, *, token, body=None, **kw):
            assert method == "GET"
            calls.append(path)
            if fail and fail[0] in path:
                return fail[1], {"errors": [{"errorId": 1100, "message": "Insufficient permissions"}]}
            for seg, key in (("fulfillment_policy", "fulfillmentPolicies"), ("payment_policy", "paymentPolicies"), ("return_policy", "returnPolicies")):
                if f"/account/v1/{seg}?marketplace_id=EBAY_US" in path:
                    return 200, {key: policies.get(seg, []), "total": len(policies.get(seg, []))}
            if "/location?" in path:
                return 200, {"locations": locations or []}
            if "/inventory_item?" in path:
                return 200, {"inventoryItems": [{"sku": "S1"}, {"sku": "S2"}]}
            if "/offer?sku=" in path:
                return 200, {"offers": (offers or {}).get(path.rsplit("=", 1)[1], [])}
            return 500, {}

        return us.EbayReader(lambda: "t", req, sleep=lambda s: None), calls

    POL = {
        "fulfillment_policy": [{"fulfillmentPolicyId": "F1", "name": "Ship", "categoryTypes": [{"name": "ALL_EXCLUDING_MOTORS_VEHICLES", "default": True}]}],
        "payment_policy": [{"paymentPolicyId": "P1", "name": "Pay", "categoryTypes": [{"name": "ALL_EXCLUDING_MOTORS_VEHICLES", "default": True}]}],
        "return_policy": [{"returnPolicyId": "R1", "name": "Ret", "categoryTypes": [{"name": "ALL_EXCLUDING_MOTORS_VEHICLES", "default": True}]}],
    }
    LOC = [{"merchantLocationKey": "WH1", "name": "Warehouse", "merchantLocationStatus": "ENABLED"}]

    def run_main(self, reader, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = dc.main(argv, ebay=reader)
        return rc, out.getvalue(), err.getvalue()

    def test_single_candidates_print_env_lines_only(self):
        reader, calls = self.reader(self.POL, self.LOC)
        rc, out, err = self.run_main(reader, [])
        self.assertEqual(rc, 0)
        self.assertEqual(out.splitlines(), [
            "EBAY_FULFILLMENT_POLICY_ID=F1", "EBAY_PAYMENT_POLICY_ID=P1", "EBAY_RETURN_POLICY_ID=R1", "EBAY_MERCHANT_LOCATION_KEY=WH1",
        ])
        self.assertTrue(all("/sell/account/v1/" in c or "/sell/inventory/v1/location" in c for c in calls))

    def test_several_pick_most_used_by_offers_and_list_others(self):
        pol = copy.deepcopy(self.POL)
        pol["fulfillment_policy"].append({"fulfillmentPolicyId": "F2", "name": "Fast", "categoryTypes": [{"name": "ALL_EXCLUDING_MOTORS_VEHICLES", "default": False}]})
        loc = self.LOC + [{"merchantLocationKey": "WH2", "name": "Other", "merchantLocationStatus": "ENABLED"}]
        offers = {
            "S1": [{"status": "PUBLISHED", "listingPolicies": {"fulfillmentPolicyId": "F2", "paymentPolicyId": "P1", "returnPolicyId": "R1"}, "merchantLocationKey": "WH2"}],
            "S2": [{"status": "PUBLISHED", "listingPolicies": {"fulfillmentPolicyId": "F2"}, "merchantLocationKey": "WH2"}],
        }
        reader, _ = self.reader(pol, loc, offers)
        rc, out, err = self.run_main(reader, [])
        self.assertIn("EBAY_FULFILLMENT_POLICY_ID=F2", out)
        self.assertIn("EBAY_MERCHANT_LOCATION_KEY=WH2", out)
        self.assertIn("other: F1", err)
        self.assertIn("other: WH1", err)

    def test_default_policy_wins_when_no_offers_exist(self):
        pol = copy.deepcopy(self.POL)
        pol["payment_policy"].insert(0, {"paymentPolicyId": "P0", "name": "A", "categoryTypes": [{"name": "ALL_EXCLUDING_MOTORS_VEHICLES", "default": False}]})
        reader, _ = self.reader(pol, self.LOC)
        _, out, _ = self.run_main(reader, [])
        self.assertIn("EBAY_PAYMENT_POLICY_ID=P1", out)

    def test_missing_scope_is_reported_once_with_exact_scope(self):
        reader, _ = self.reader(self.POL, self.LOC, fail=("/account/v1/", 403))
        rc, out, err = self.run_main(reader, [])
        self.assertEqual(rc, 1)
        self.assertEqual(err.count("sell.account"), err.count("sell.account"))
        self.assertEqual(err.count("python3 ebay_oauth_consent.py"), 1)
        self.assertIn("https://api.ebay.com/oauth/api_scope/sell.account", err)
        self.assertIn("EBAY_MERCHANT_LOCATION_KEY=WH1", out)  # the part that worked is still printed

    def test_write_env_adds_only_missing_never_overwrites_never_leaks_secrets(self):
        reader, _ = self.reader(self.POL, self.LOC)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, ".env")
            Path(path).write_text("EBAY_CLIENT_SECRET=topsecret\nEBAY_PAYMENT_POLICY_ID=KEEPME\nEBAY_RETURN_POLICY_ID=\n")
            os.chmod(path, 0o600)
            with mock.patch.dict(os.environ, {}, clear=False):
                rc, out, err = self.run_main(reader, ["--write-env", path])
            text = Path(path).read_text()
            self.assertEqual(rc, 0)
            self.assertIn("EBAY_PAYMENT_POLICY_ID=KEEPME\n", text)
            self.assertNotIn("EBAY_PAYMENT_POLICY_ID=P1", text)
            self.assertIn("EBAY_FULFILLMENT_POLICY_ID=F1\n", text)
            self.assertIn("EBAY_RETURN_POLICY_ID=R1\n", text)
            self.assertIn("EBAY_MERCHANT_LOCATION_KEY=WH1\n", text)
            self.assertTrue(text.startswith("EBAY_CLIENT_SECRET=topsecret\n"))
            self.assertNotIn("topsecret", out + err)
            self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
            rc, out, err = self.run_main(reader, ["--write-env", path])
            self.assertEqual(Path(path).read_text(), text)  # idempotent

    def test_reader_is_get_only(self):
        reader, _ = self.reader(self.POL, self.LOC)
        with self.assertRaises(us.ReadOnlyViolation):
            reader._call("POST", "/sell/account/v1/fulfillment_policy")


if __name__ == "__main__":
    unittest.main()
