"""Envelope round-trip tests (stdlib only): python3 -m unittest discover -s tests"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))

from ebay import envelope_core as core  # noqa: E402

FIXTURES = HERE.parents[2] / "fixtures" / "envelope"


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


DISPATCH = {
    "deepMerge": core.deep_merge,
    "normalizeCondition": core.normalize_condition,
    "packageColumns": core.package_columns,
    "promoteFromEnvelopes": core.promote_from_envelopes,
    "patchBodyForField": core.patch_body_for_field,
    "unitRef": core.unit_ref,
    "unitAliases": core.unit_aliases,
    "unitMatches": core.unit_matches,
    "unitPathKey": core.unit_path_key,
}


def run_overlay_ops(item, offer, row):
    item, offer = copy.deepcopy(item), copy.deepcopy(offer)
    core.overlay_ops(item, offer, row)
    return {"item": item, "offer": offer}


DISPATCH["overlayOps"] = run_overlay_ops


class CoreCases(unittest.TestCase):
    def test_shared_fixture_cases(self):
        for i, case in enumerate(load("core_cases.json")):
            with self.subTest(i=i, fn=case["fn"], args=case["args"]):
                got = DISPATCH[case["fn"]](*copy.deepcopy(case["args"]))
                self.assertEqual(got, case["expect"])


class RoundTrip(unittest.TestCase):
    def setUp(self):
        fx = load("ram_listed.json")
        self.ebay = fx["ebay"]
        self.row = fx["unit_before"]
        self.expect = fx["expect_columns"]

    def pull(self, row=None, **kw):
        return core.merge_ebay_pull(
            row or self.row,
            ebay_item=self.ebay["item"],
            ebay_offer=self.ebay["offer"],
            ebay_compat=self.ebay["compat"],
            now="2026-12-08T00:00:00Z",
            **kw,
        )

    def test_backfills_every_target_field(self):
        patch, drift = self.pull()
        self.assertEqual([d["field"] for d in drift], ["title"])  # staff title differs from eBay's
        for col, want in self.expect.items():
            self.assertEqual(patch[col], want, col)
        self.assertEqual(patch["item_specifics"]["Capacity"], ["16 GB"])
        self.assertTrue(patch["description_html"].startswith("<h2>"))
        after = dict(self.row, **patch)
        cov = core.coverage(after)
        self.assertTrue(all(cov.values()), [k for k, v in cov.items() if not v])
        self.assertNotIn("status", patch)
        self.assertNotIn("title", patch)  # ops title already set on the unit

    def test_unknown_keys_survive_in_every_envelope(self):
        patch, _ = self.pull()
        item, offer = patch["ebay_inventory_item"], patch["ebay_offer"]
        self.assertEqual(item["someFutureField"], {"keep": ["me"]})
        self.assertEqual(item["product"]["someFutureProductKey"], {"x": 1})
        self.assertEqual(item["conditionDescriptors"][0]["additionalInfo"], "tested")
        self.assertEqual(offer["someFutureOfferField"], 7)
        self.assertEqual(offer["regulatory"], {"hazmat": {"statementKeys": ["S1"]}})
        self.assertEqual(offer["listingPolicies"]["bestOfferTerms"], {"bestOfferEnabled": True})
        for ro in ("status", "listing", "offerId"):
            self.assertNotIn(ro, offer)
        self.assertEqual(patch["ebay_offer_listing"]["listing"]["listingId"], "100000000008")
        self.assertEqual(patch["ebay_offer_listing"]["status"], "PUBLISHED")
        self.assertEqual(patch["ebay_product_compatibility"], self.ebay["compat"])

    def test_stored_unknown_keys_not_dropped_by_pull(self):
        row = copy.deepcopy(self.row)
        row["ebay_inventory_item"] = {"clientOnly": {"a": 1}, "product": {"title": "x", "customKey": 1}}
        row["ebay_offer"] = {"storedOnly": True, "listingPolicies": {"takeBackPolicyId": "T1"}}
        row["ebay_sync_meta"] = {"intake_missing": ["x"], "intake_package_source": "operator_default"}
        patch, _ = self.pull(row)
        self.assertEqual(patch["ebay_inventory_item"]["clientOnly"], {"a": 1})
        self.assertEqual(patch["ebay_inventory_item"]["product"]["customKey"], 1)
        self.assertTrue(patch["ebay_offer"]["storedOnly"])
        self.assertEqual(patch["ebay_offer"]["listingPolicies"]["takeBackPolicyId"], "T1")
        self.assertEqual(patch["ebay_offer"]["listingPolicies"]["returnPolicyId"], "R1")
        self.assertEqual(patch["ebay_sync_meta"]["intake_package_source"], "operator_default")
        self.assertEqual(patch["ebay_sync_meta"]["intake_missing"], ["x"])
        self.assertIn("last_pull_digest", patch["ebay_sync_meta"])

    def test_idempotent_second_pull_is_empty(self):
        patch, _ = self.pull()
        applied = dict(self.row, **patch)
        again, _ = self.pull(applied)
        self.assertEqual(again, {})

    def test_ops_values_win_and_report_drift(self):
        row = dict(copy.deepcopy(self.row), qty_on_hand=5, list_price="49.00", title="Staff title")
        patch, drift = self.pull(row)
        self.assertEqual({d["field"] for d in drift}, {"qty_on_hand", "list_price", "title"})
        self.assertNotIn("qty_on_hand", patch)
        self.assertNotIn("list_price", patch)
        self.assertEqual(patch["ebay_inventory_item"]["product"]["title"], "Staff title")
        self.assertEqual(patch["ebay_inventory_item"]["availability"]["shipToLocationAvailability"]["quantity"], 5)
        self.assertEqual(patch["ebay_offer"]["pricingSummary"]["price"]["value"], "49.00")
        self.assertEqual(patch["ebay_offer"]["availableQuantity"], 5)
        adopt, _ = self.pull(row, adopt_ebay_ops=True)
        self.assertEqual((adopt["qty_on_hand"], adopt["list_price"]), (2, "55.99"))

    def test_envelope_json_string_columns_accepted(self):
        row = dict(copy.deepcopy(self.row), ebay_inventory_item=json.dumps({"keep": 1}))
        patch, _ = self.pull(row)
        self.assertEqual(patch["ebay_inventory_item"]["keep"], 1)

    def test_item_only_unlisted_unit(self):
        patch, _ = core.merge_ebay_pull(
            self.row, ebay_item=self.ebay["item"], ebay_offer=None, now="t"
        )
        self.assertNotIn("ebay_item_id", patch)
        self.assertNotIn("ebay_offer", patch)
        self.assertEqual(patch["brand"], "Crucial")

    def test_reconcile_patch_fill_only_and_image_projection(self):
        desired = {
            "title": "T", "qty_on_hand": 1, "category_id": "170083",
            "ebay_inventory_item": {"product": {"title": "T"}, "availability": {"shipToLocationAvailability": {"quantity": 1}}},
            "ebay_offer": {"sku": "S", "categoryId": "170083"},
            "ebay_sync_meta": {"intake_missing": ["x"], "intake_enriched": True},
        }
        row = {"unit_id": "u", "title": "Staff", "qty_on_hand": None, "photo_count": 2,
               "ebay_inventory_item": {"product": {"title": "Staff", "imageUrls": ["https://r/remote.jpg"]}},
               "ebay_offer": None, "ebay_sync_meta": {"custom": 1}}
        patch = core.reconcile_patch(row, desired, image_urls=["https://m/1.jpg", "https://m/2.jpg"])
        self.assertNotIn("title", patch)  # fill-only
        self.assertEqual(patch["qty_on_hand"], 1)
        self.assertEqual(patch["category_id"], "170083")
        prod = patch["ebay_inventory_item"]["product"]
        self.assertEqual(prod["title"], "Staff")
        self.assertEqual(prod["imageUrls"], ["https://m/1.jpg", "https://m/2.jpg", "https://r/remote.jpg"])
        self.assertEqual(patch["ebay_offer"]["categoryId"], "170083")
        self.assertEqual(patch["ebay_sync_meta"]["custom"], 1)
        self.assertIn("description_html", patch["ebay_sync_meta"]["intake_missing"])
        self.assertNotIn("photos", patch["ebay_sync_meta"]["intake_missing"])

    def test_unit_missing_for_ready(self):
        self.assertIn("title", core.unit_missing_for_ready({}))
        full = dict(self.row, **self.pull()[0])
        full["condition_description"] = "x"
        self.assertEqual(core.unit_missing_for_ready(dict(full, media=[{"url": "u"}])), [])


if __name__ == "__main__":
    unittest.main()
