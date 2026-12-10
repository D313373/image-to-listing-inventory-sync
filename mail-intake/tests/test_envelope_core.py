"""Vendored envelope_core: parity with ebay/ copy, shared fixtures, intake finalize."""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import envelope_core as core  # noqa: E402
import mail_intake_poller as poller  # noqa: E402
import vl_crop  # noqa: E402
from unit_envelope import build_unit_fields  # noqa: E402

REPO = ROOT.parent
FIXTURES = REPO / "fixtures" / "envelope"
CANON = REPO / "ebay" / "ebay" / "envelope_core.py"


class VendoredCopy(unittest.TestCase):
    @unittest.skipUnless(CANON.is_file(), "ebay/ not alongside (VPS install)")
    def test_identical_to_canonical(self):
        self.assertEqual(
            (ROOT / "envelope_core.py").read_bytes(), CANON.read_bytes(),
            "mail-intake/envelope_core.py drifted: cp ebay/ebay/envelope_core.py mail-intake/",
        )


@unittest.skipUnless(FIXTURES.is_dir(), "fixtures/ not alongside (VPS install)")
class SharedFixtures(unittest.TestCase):
    def test_core_cases(self):
        cases = json.loads((FIXTURES / "core_cases.json").read_text(encoding="utf-8"))
        fns = {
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
        for case in cases:
            if case["fn"] not in fns:
                continue
            with self.subTest(fn=case["fn"], args=case["args"]):
                self.assertEqual(fns[case["fn"]](*copy.deepcopy(case["args"])), case["expect"])


ENV = {
    "EBAY_FULFILLMENT_POLICY_ID": "F1", "EBAY_PAYMENT_POLICY_ID": "P1",
    "EBAY_RETURN_POLICY_ID": "R1", "EBAY_MERCHANT_LOCATION_KEY": "LOC1",
}
ENRICH = {
    "item_type": "ram", "title": "Crucial 16GB DDR4-3200 SODIMM CT16G4SFRA32A",
    "brand": "Crucial", "mpn": "CT16G4SFRA32A",
    "aspects": {"Type": ["DDR4 SDRAM"], "Capacity": ["16 GB"]},
    "condition_id": "NEW_OTHER", "condition_description": "Pulled from new system; tested.",
    "package": {"weight": {"value": 1, "unit": "OUNCE"},
                "dimensions": {"length": 6, "width": 3, "height": 1, "unit": "INCH"}},
}


class IntakeEnvelopeRoundTrip(unittest.TestCase):
    def fields(self, **kw):
        base = dict(unit_id="ITEM_MAIL_X_1", config_key="component|mail|ITEM_MAIL_X_1",
                    item_type="component", list_price=55.99, qty=1, photo_count=3,
                    enrichment=ENRICH, environ=ENV)
        base.update(kw)
        return build_unit_fields(**base)

    def test_envelopes_promote_back_to_the_same_columns(self):
        f = self.fields()
        promoted = core.promote_from_envelopes(f["ebay_inventory_item"], f["ebay_offer"], None)
        for col in ("title", "description_html", "item_specifics", "condition_id", "condition_description",
                    "category_id", "brand", "mpn", "fulfillment_policy_id", "payment_policy_id",
                    "return_policy_id", "merchant_location_key", "marketplace_id", "qty_on_hand",
                    "list_price", "ebay_sku", "package_weight_oz", "package_length_in",
                    "package_width_in", "package_height_in"):
            with self.subTest(col=col):
                want = {"qty_on_hand": 1, "list_price": "55.99"}.get(col) or f[col]
                self.assertEqual(promoted[col], want)
        self.assertEqual(f["ebay_sync_meta"]["intake_missing"], [])
        self.assertNotIn("condition", f)

    def test_overlay_keeps_envelope_in_step_with_ops_columns(self):
        f = self.fields()
        item, offer = copy.deepcopy(f["ebay_inventory_item"]), copy.deepcopy(f["ebay_offer"])
        core.overlay_ops(item, offer, {"title": "Edited", "qty_on_hand": 3, "list_price": "60"})
        self.assertEqual(item["product"]["title"], "Edited")
        self.assertEqual(item["product"]["aspects"]["Capacity"], ["16 GB"])
        self.assertEqual(offer["availableQuantity"], 3)
        self.assertEqual(offer["pricingSummary"]["price"], {"value": "60.00", "currency": "USD"})

    def test_finalize_fills_what_the_api_dropped_and_projects_media(self):
        desired = self.fields()
        desired.update(unit_id="ITEM_MAIL_X_1", status="draft", qty_on_hand=1, list_price=55.99)
        stored = {"id": 7, "unit_id": "ITEM_MAIL_X_1", "status": "draft", "qty_on_hand": 1,
                  "ebay_inventory_item": {}, "ebay_offer": {}, "ebay_sync_meta": None, "photo_count": 2,
                  "media": [{"url": "https://m/2.jpg", "sort_order": 1}, {"url": "https://m/1.jpg", "sort_order": 0}]}
        sent = []

        def fake_http(method, url, *, token, body=None, timeout=60):
            if method == "GET":
                return 200, copy.deepcopy(stored)
            sent.append((method, url, body))
            return 200, {}

        with mock.patch.object(poller, "http_json", fake_http):
            out = poller.finalize_unit_fields(
                inv_token="t", inv_base="https://api/v1", unit_ref="7", desired=desired, use_media_urls=True
            )
        self.assertTrue(out["ok"])
        (method, url, body), = sent
        self.assertEqual((method, url), ("PATCH", "https://api/v1/units/7"))
        self.assertNotIn("qty_on_hand", body)  # already stored: fill-only
        self.assertEqual(body["category_id"], "170083")
        self.assertEqual(body["ebay_inventory_item"]["product"]["imageUrls"], ["https://m/1.jpg", "https://m/2.jpg"])
        self.assertEqual(body["ebay_offer"]["listingPolicies"]["fulfillmentPolicyId"], "F1")
        self.assertEqual(body["condition_raw"], "Used")
        self.assertEqual(out["coverage_missing"], ["ebay_item_id", "ebay_offer_id", "ebay_offer_listing", "ebay_product_compatibility"])

    def test_finalize_is_noop_when_unit_already_complete(self):
        desired = self.fields()
        complete = copy.deepcopy(desired)
        complete.update(id=1, unit_id="u", status="draft", photo_count=3, qty_on_hand=1, list_price="55.99",
                        media=[{"url": "https://m/1.jpg", "sort_order": 0}])
        complete["ebay_inventory_item"]["product"]["imageUrls"] = ["https://m/1.jpg"]
        complete["ebay_sync_meta"] = dict(desired["ebay_sync_meta"], intake_missing=[])
        sent = []

        def fake_http(method, url, *, token, body=None, timeout=60):
            if method == "GET":
                return 200, copy.deepcopy(complete)
            sent.append(body)
            return 200, {}

        with mock.patch.object(poller, "http_json", fake_http):
            out = poller.finalize_unit_fields(
                inv_token="t", inv_base="https://api/v1", unit_ref="1", desired=desired, use_media_urls=True
            )
        self.assertEqual((out["filled"], sent), ([], []))

    def test_finalize_never_raises(self):
        def boom(*a, **k):
            raise RuntimeError("HTTP 500")

        with mock.patch.object(poller, "http_json", boom):
            out = poller.finalize_unit_fields(
                inv_token="t", inv_base="https://api/v1", unit_ref="1", desired={}, use_media_urls=False
            )
        self.assertFalse(out["ok"])


class NullUnitIdRows(unittest.TestCase):
    """Live rows: numeric id, unit_id / sku NULL, only source_item_id identifies the business key."""

    LIVE = {"id": "24", "unit_id": None, "sku": None, "source_item_id": "LOT_MAIL_0ABFE2_1", "title": "t",
            "ebay_inventory_item": {}, "ebay_offer": {}, "status": "draft"}

    def test_row_match_falls_back_to_source_item_id_and_sku(self):
        m = poller._row_matches_unit
        self.assertTrue(m(self.LIVE, unit_id="LOT_MAIL_0ABFE2_1"))
        self.assertTrue(m(self.LIVE, source_item_id="LOT_MAIL_0ABFE2_1"))
        self.assertTrue(m(dict(self.LIVE, source_item_id=None, sku="SKU1"), unit_id="SKU1"))
        self.assertFalse(m(self.LIVE, unit_id="other"))

    def test_finalize_ref_prefers_numeric_id_then_lookup(self):
        ref = poller._finalize_unit_ref({"id": 24}, None, inv_token="t", inv_base="https://a/v1",
                                        source_item_id="S", unit_id="U")
        self.assertEqual(ref, "24")
        self.assertEqual(poller._finalize_unit_ref({"ok": True}, "31", inv_token="t", inv_base="https://a/v1",
                                                   source_item_id="S", unit_id="U"), "31")

        def fake_http(method, url, *, token, body=None, timeout=60):
            return 200, {"items": [self.LIVE, dict(self.LIVE, id="25", source_item_id="other")]}

        with mock.patch.object(poller, "http_json", fake_http):
            ref = poller._finalize_unit_ref({"ok": True, "written": 1}, None, inv_token="t", inv_base="https://a/v1",
                                            source_item_id="LOT_MAIL_0ABFE2_1", unit_id="LOT_MAIL_0ABFE2_1")
        self.assertEqual(ref, "24")

    def test_finalize_fills_a_row_with_null_unit_id_and_never_patches_unit_id(self):
        desired = IntakeEnvelopeRoundTrip().fields()
        desired.update(unit_id="LOT_MAIL_0ABFE2_1", source_item_id="LOT_MAIL_0ABFE2_1", qty_on_hand=1, list_price=55.99)
        sent = []

        def fake_http(method, url, *, token, body=None, timeout=60):
            if method == "GET":
                return 200, copy.deepcopy(self.LIVE)
            sent.append((url, body))
            return 200, {}

        with mock.patch.object(poller, "http_json", fake_http):
            out = poller.finalize_unit_fields(inv_token="t", inv_base="https://a/v1", unit_ref="24",
                                              desired=desired, use_media_urls=False)
        self.assertTrue(out["ok"])
        (url, body), = sent
        self.assertTrue(url.endswith("/units/24"))
        self.assertNotIn("unit_id", body)
        self.assertEqual(body["category_id"], "170083")


class DescribeItemPrompt(unittest.TestCase):
    def test_prompt_requires_every_listing_field(self):
        p = vl_crop._DESCRIBE_SYSTEM
        for needle in ("title", "aspects", "condition_id", "condition_description", "package", "brand", "mpn", "NEVER guess"):
            self.assertIn(needle, p)

    def test_describe_item_off_without_key(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(vl_crop.describe_item(b"x"), {})

    def test_describe_item_parses_model_json(self):
        reply = {"choices": [{"message": {"content": json.dumps(ENRICH)}}]}
        env = {"MAIL_INTAKE_VL_PROVIDER": "openai", "MAIL_INTAKE_VL_API_KEY": "k"}
        with mock.patch.dict("os.environ", env, clear=True), \
                mock.patch.object(vl_crop, "_http_json", return_value=(200, reply)) as m:
            out = vl_crop.describe_item(b"img", context_text="ram sticks", item_type="component")
        self.assertEqual(out["mpn"], "CT16G4SFRA32A")
        self.assertIn("ram sticks", json.dumps(m.call_args.kwargs["body"]))


if __name__ == "__main__":
    unittest.main()
