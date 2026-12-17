#!/usr/bin/env python3
"""Offline tests for deterministic live-listing compliance sync."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ebay.listing_compliance import ensure_resale_disclaimer, sanitize_listing_title  # noqa: E402
from ebay.listing_compliance_sync import SellComplianceClient, active_targets, compliance_changes, run_compliance_sync  # noqa: E402


class FakeTrading:
    def __init__(self):
        self.revisions = []

    def get_item_listing_snapshot(self, item_id, *, token):
        return {
            "ok": True,
            "active": True,
            "item_id": item_id,
            "title": "Pacific Office Automation POA-CE410X Black High Yield Toner",
            "description": "<p>Compatible toner.</p>",
        }

    def revise_item_details(self, item_id, *, title="", description="", token):
        self.revisions.append({"item_id": item_id, "title": title, "description": description})
        return {"ok": True}


class FakeUnits:
    def __init__(self):
        self.patches = []

    def patch_unit(self, ref, patch):
        self.patches.append((ref, patch))
        return 200, {"ok": True}


class ListingComplianceSyncTests(unittest.TestCase):
    def test_title_sanitizer_preserves_poa_item_number(self):
        self.assertEqual(
            sanitize_listing_title("Pacific Office Automation POA-CE410X Black Toner"),
            "POA-CE410X Black Toner",
        )
        self.assertEqual(sanitize_listing_title("Pacific Office POA-CE410X"), "POA-CE410X")

    def test_disclaimer_is_idempotent(self):
        once = ensure_resale_disclaimer("<p>x</p>")
        self.assertEqual(ensure_resale_disclaimer(once), once)
        self.assertLess(once.index("do not ship to freight forwarders"), once.index("Disclaimer:"))
        from ebay.listing_compliance import RESALE_DISCLAIMER_HTML
        self.assertEqual(ensure_resale_disclaimer("<p>x</p>\n<hr>\n" + RESALE_DISCLAIMER_HTML), once)
        self.assertIn("independent resale", once)

    def test_changes_and_apply_revise_ebay_then_patch_units(self):
        rows = [{"id": 101, "ebay_item_id": "123", "status": "active", "qty_on_hand": 1, "title": "x"}]
        trading = FakeTrading()
        units = FakeUnits()
        dry = run_compliance_sync(rows, trading_module=trading, token_fn=lambda: "tok", units=units, apply=False)
        self.assertEqual(dry["would_update"], 1)
        self.assertFalse(trading.revisions)
        live = run_compliance_sync(rows, trading_module=trading, token_fn=lambda: "tok", units=units, apply=True)
        self.assertEqual(live["updated"], 1)
        rev = trading.revisions[0]
        self.assertEqual(rev["title"], "POA-CE410X Black High Yield Toner")
        self.assertIn("<strong>Disclaimer:</strong>", rev["description"])
        ref, patch = units.patches[0]
        self.assertEqual(ref, "101")
        self.assertNotIn("title", patch)  # unrelated DB/eBay title drift is not enforced by this job
        self.assertIn("independent resale", patch["description_html"])

    def test_units_patch_sanitizes_only_noncompliant_db_title(self):
        rows = [{"id": 101, "ebay_item_id": "123", "status": "active", "qty_on_hand": 1,
                 "title": "Pacific Office Automation POA-CE410X", "description_html": "<p>db text</p>"}]
        trading = FakeTrading()
        units = FakeUnits()
        run_compliance_sync(rows, trading_module=trading, token_fn=lambda: "tok", units=units, apply=True)
        patch = units.patches[0][1]
        self.assertEqual(patch["title"], "POA-CE410X")
        self.assertTrue(patch["description_html"].startswith("<p>db text</p>"))

    def test_zero_qty_and_sold_rows_are_not_targets(self):
        rows = [
            {"id": 1, "ebay_item_id": "1", "status": "active", "qty_on_hand": 0},
            {"id": 2, "ebay_item_id": "2", "status": "sold:NOT_STARTED", "qty_on_hand": 1},
            {"id": 3, "ebay_item_id": "3", "status": "active", "qty_on_hand": 1},
        ]
        self.assertEqual([x["item_id"] for x in active_targets(rows)], ["3"])

    def test_no_changes_when_already_compliant(self):
        desc = ensure_resale_disclaimer("<p>x</p>")
        changes = compliance_changes({"title": "POA-CE410X", "description": desc})
        self.assertEqual(changes, {})

    def test_offer_backed_rows_use_sell_inventory_writes(self):
        calls = []

        def request(method, path, *, token, body=None, extra_headers=None):
            calls.append((method, path, body, extra_headers))
            if method == "GET" and "inventory_item/" in path:
                return 200, {"sku": "SKU", "locale": "en_US", "product": {"title": "old"}, "availability": {"shipToLocationAvailability": {"quantity": 2}}}
            if method == "GET" and "/offer/" in path:
                return 200, {"offerId": "OFF", "status": "PUBLISHED", "sku": "SKU", "marketplaceId": "EBAY_US", "format": "FIXED_PRICE", "listingDescription": "old", "listingPolicies": {"p": 1}}
            return 204, {}

        client = SellComplianceClient(lambda: "tok", request=request)
        rows = [{"id": 17, "ebay_item_id": "123", "ebay_sku": "SKU", "ebay_offer_id": "OFF", "status": "active", "qty_on_hand": 1, "title": "x",
                 "ebay_inventory_item": {"condition": "USED_GOOD", "product": {"title": "keep"}},
                 "ebay_offer": {"listingPolicies": {"paymentPolicyId": "P1"}}}]
        units = FakeUnits()
        result = run_compliance_sync(rows, trading_module=FakeTrading(), token_fn=lambda: "tok", sell_client=client, units=units, apply=True)
        self.assertEqual(result["updated"], 1)
        put_inv = next(c for c in calls if c[0] == "PUT" and "inventory_item/" in c[1])
        put_offer = next(c for c in calls if c[0] == "PUT" and "/offer/" in c[1])
        self.assertNotIn("sku", put_inv[2])
        self.assertIn("independent resale", put_inv[2]["product"]["description"])
        self.assertIn("independent resale", put_offer[2]["listingDescription"])
        self.assertNotIn("offerId", put_offer[2])
        self.assertEqual(put_inv[3]["Accept-Language"], "en-US")
        units_patch = units.patches[0][1]
        self.assertEqual(units_patch["ebay_inventory_item"]["condition"], "USED_GOOD")
        self.assertEqual(units_patch["ebay_inventory_item"]["product"]["title"], "keep")
        self.assertEqual(units_patch["ebay_offer"]["listingPolicies"]["paymentPolicyId"], "P1")


if __name__ == "__main__":
    unittest.main()
