#!/usr/bin/env python3
"""Offline tests for unit_envelope (no network)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from unit_envelope import build_unit_fields, ebay_sku_for  # noqa: E402

ENV = {
    "EBAY_FULFILLMENT_POLICY_ID": "F1",
    "EBAY_PAYMENT_POLICY_ID": "P1",
    "EBAY_RETURN_POLICY_ID": "R1",
    "EBAY_MERCHANT_LOCATION_KEY": "LOC1",
}


class UnitEnvelopeTest(unittest.TestCase):
    def test_bare_draft_reports_missing_and_invents_nothing(self):
        f = build_unit_fields(
            unit_id="ITEM_MAIL_X_1", config_key="component|mail|ITEM_MAIL_X_1",
            item_type="component", list_price=12.5, qty=1, photo_count=2, environ={},
        )
        self.assertNotIn("category_id", f)
        self.assertIn("category_id", f["ebay_sync_meta"]["intake_missing"])
        self.assertNotIn("categoryId", f["ebay_offer"])
        self.assertNotIn("title", f)
        self.assertNotIn("condition_id", f)
        self.assertNotIn("listingPolicies", f["ebay_offer"])
        self.assertNotIn("packageWeightAndSize", f["ebay_inventory_item"])
        miss = f["ebay_sync_meta"]["intake_missing"]
        for k in ("title", "condition_id", "fulfillment_policy_id"):
            self.assertIn(k, miss)
        for k in ("item_specifics", "condition_description", "package_weight", "package_dimensions"):
            self.assertNotIn(k, miss)
        self.assertNotIn("photos", miss)
        self.assertNotIn("condition", f)  # legacy key is not in the API allowed() whitelist
        self.assertEqual(f["condition_raw"], "Used")
        self.assertEqual(f["condition_normalized"], "used")

    def test_enrichment_and_env_policies_fill_envelopes(self):
        enr = {
            "item_type": "ram",
            "title": "Crucial 16GB DDR4-3200 SODIMM CT16G4SFRA32A",
            "brand": "Crucial", "mpn": "CT16G4SFRA32A",
            "aspects": {"Type": ["DDR4 SDRAM"], "Capacity": ["16 GB"]},
            "condition_id": "new_other",
            "condition_description": "Pulled from new system; tested.",
            "package": {"weight": {"value": 1, "unit": "OUNCE"},
                        "dimensions": {"length": 6, "width": 3, "height": 1, "unit": "INCH"}},
        }
        f = build_unit_fields(
            unit_id="u", config_key="component|mail|u", item_type="component",
            list_price=55.99, qty=1, photo_count=3, enrichment=enr, environ=ENV,
        )
        self.assertEqual(f["category_id"], "170083")
        self.assertEqual(f["item_type"], "ram")
        self.assertEqual(f["condition_id"], "NEW_OTHER")
        self.assertEqual(f["item_specifics"]["Brand"], ["Crucial"])
        self.assertEqual(f["ebay_inventory_item"]["product"]["aspects"]["Capacity"], ["16 GB"])
        self.assertEqual(f["ebay_inventory_item"]["packageWeightAndSize"]["weight"]["unit"], "OUNCE")
        self.assertEqual(f["ebay_offer"]["listingPolicies"]["returnPolicyId"], "R1")
        self.assertEqual(f["ebay_offer"]["pricingSummary"]["price"]["value"], "55.99")
        self.assertEqual(f["package_weight_oz"], 1.0)
        self.assertEqual(
            (f["package_length_in"], f["package_width_in"], f["package_height_in"]), (6.0, 3.0, 1.0)
        )
        self.assertEqual(f["condition_normalized"], "used")
        self.assertEqual(f["ebay_sync_meta"]["intake_missing"], [])

    def test_bad_condition_enum_dropped(self):
        f = build_unit_fields(
            unit_id="u", config_key="k", item_type="ram", list_price=None, qty=1,
            photo_count=1, enrichment={"condition_id": "USED"}, environ={},
        )
        self.assertNotIn("condition_id", f)

    def test_toner_category_title_compliance_and_disclaimer_are_deterministic(self):
        f = build_unit_fields(
            unit_id="u", config_key="k", item_type="component", list_price=99, qty=1,
            photo_count=1,
            enrichment={
                "title": "Pacific Office Automation POA-CE410X Black High Yield Toner",
                "aspects": {"Type": ["Toner Cartridge"]},
                "condition_id": "NEW_OTHER",
            },
            environ=ENV,
        )
        self.assertEqual(f["category_id"], "16204")
        self.assertEqual(f["title"], "POA-CE410X Black High Yield Toner")
        self.assertNotIn("Pacific Office", f["ebay_inventory_item"]["product"]["title"])
        desc = f["description_html"]
        self.assertIn("<strong>Disclaimer:</strong>", desc)
        self.assertIn("independent resale", desc)
        self.assertEqual(desc.lower().count("independent resale"), 1)

    def test_sku_matches_windows_rule(self):
        self.assertEqual(ebay_sku_for("component|mail|ITEM_MAIL_X_1"), "COMPONENTMAILITEMMAILX1")
        self.assertLessEqual(len(ebay_sku_for("a" * 200)), 50)


if __name__ == "__main__":
    unittest.main()
