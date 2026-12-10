"""Override precedence: an override fully replaces the agent value, for that listing only."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import intake_overrides as ov  # noqa: E402
from discord_intake import IntakeEngine  # noqa: E402
from intake_grammar import parse_edit_text  # noqa: E402
from intake_helpers import ENV, FULL_VL, FakeUnitsApi, FakeVl, make_upload, sharp_jpeg, spool_files  # noqa: E402
from lot_rules import LOT_HAGGLE_FACTOR, lot_list_price  # noqa: E402


class NormalizerTests(unittest.TestCase):
    def test_money(self):
        self.assertEqual(ov.parse_money("$1,440.5"), "1440.50")
        self.assertEqual(ov.parse_money("12"), "12.00")
        with self.assertRaises(ov.OverrideError):
            ov.parse_money("0")

    def test_condition_words_and_enums(self):
        self.assertEqual(ov.parse_condition("like new"), "LIKE_NEW")
        self.assertEqual(ov.parse_condition("USED_GOOD"), "USED_GOOD")
        with self.assertRaises(ov.OverrideError):
            ov.parse_condition("pristine")

    def test_weight_units(self):
        self.assertEqual(ov.parse_weight_oz("1.5lb")[0], 24)
        self.assertAlmostEqual(ov.parse_weight_oz("300g")[0], 10.582, places=3)
        self.assertEqual(ov.parse_weight_oz("8")[0], 8)

    def test_dims(self):
        self.assertEqual(ov.parse_dims("6x3x1 in")["unit"], "INCH")
        self.assertEqual(ov.parse_dims("15x7x2cm")["unit"], "CENTIMETER")

    def test_not_overridable_fields_are_system_owned(self):
        for k in ("status", "ebay_item_id", "unit_id", "source", "ebay_sync_meta", "sold_price"):
            self.assertIn(k, ov.NOT_OVERRIDABLE)

    def test_read_needed_is_false_only_when_every_vl_field_is_overridden(self):
        self.assertTrue(ov.read_needed({}))
        self.assertTrue(ov.read_needed({"title": "x"}))
        full = {
            "title": "t",
            "brand": "b",
            "mpn": "m",
            "upc": "u",
            "item_specifics": {"A": ["b"]},
            "condition_id": "NEW",
            "condition_description": "d",
            "item_type": "ram",
            "package_weight_oz": 1,
            "package_dimensions": {"length": 1, "width": 1, "height": 1, "unit": "INCH"},
        }
        self.assertFalse(ov.read_needed(full))

    def test_merge_enrichment_drops_overridden_keys_and_injects_values(self):
        enr = ov.merge_enrichment(dict(FULL_VL), {"title": "Mine", "brand": "Acme"})
        self.assertEqual(enr["title"], "Mine")
        self.assertEqual(enr["brand"], "Acme")
        self.assertEqual(enr["mpn"], FULL_VL["mpn"])

    def test_describe_hint_names_the_skipped_fields(self):
        hint = ov.describe_hint({"title": "x", "condition_id": "NEW"})
        self.assertIn("title", hint)
        self.assertIn("condition_id", hint)
        self.assertEqual(ov.describe_hint({}), "")

    def test_overrides_meta_records_source_author_and_time(self):
        m = ov.overrides_meta({"qty_on_hand": 3}, by="U1", at="2026-01-01T00:00:00Z")
        self.assertEqual(m["qty_on_hand"], {"value": 3, "source": "discord", "by": "U1", "at": "2026-01-01T00:00:00Z"})
        self.assertEqual(ov.values_from_meta({"intake_overrides": m}), {"qty_on_hand": 3})


class EnginePrecedenceTests(unittest.TestCase):
    def setUp(self):
        self.spool = Path(tempfile.mkdtemp())
        self.api = FakeUnitsApi()
        self.vl = FakeVl()
        self.eng = IntakeEngine(self.api, self.vl, environ=ENV, spool_dir=self.spool)

    def run_upload(self, content, n=1, mid="9001"):
        up = make_upload(self.spool, message_id=mid, content=content, images=[sharp_jpeg(i + 1) for i in range(n)])
        acc = self.eng.accept(up)
        for u in acc["units"]:
            self.eng.process_unit(u["unit_id"])
        return acc

    def row(self, acc, i=0):
        return self.api.rows[acc["units"][i]["unit_id"]]

    def test_override_replaces_the_agent_value_and_is_recorded(self):
        acc = self.run_upload("title:My Own Title 16GB qty:3 price:$55 condition:like new")
        r = self.row(acc)
        self.assertEqual(r["title"], "My Own Title 16GB")
        self.assertEqual(r["ebay_inventory_item"]["product"]["title"], "My Own Title 16GB")
        self.assertEqual(r["qty_on_hand"], 3)
        self.assertEqual(r["list_price"], "55.00")
        self.assertEqual(r["condition_id"], "LIKE_NEW")
        self.assertEqual(r["ebay_inventory_item"]["condition"], "LIKE_NEW")
        recorded = r["ebay_sync_meta"]["intake_overrides"]
        self.assertEqual(set(recorded), {"title", "qty_on_hand", "list_price", "condition_id"})
        self.assertEqual(recorded["title"]["by"], "U1")
        self.assertEqual(recorded["title"]["source"], "discord")

    def test_the_agent_is_told_to_skip_overridden_fields(self):
        self.run_upload("title:Mine condition:new")
        ctx = self.vl.describe_calls[0]["context_text"]
        self.assertIn("do not infer or return", ctx)
        self.assertIn("title", ctx)
        self.assertIn("condition_id", ctx)

    def test_agent_values_for_other_fields_are_kept(self):
        acc = self.run_upload("title:Mine")
        r = self.row(acc)
        self.assertEqual(r["brand"], "Crucial")
        self.assertEqual(r["mpn"], "CT16G4SFRA32A")
        self.assertEqual(r["ebay_sync_meta"]["intake_overrides"].keys(), {"title"})

    def test_override_wins_even_when_the_agent_returns_a_conflicting_value(self):
        acc = self.run_upload("brand:Acme mpn:ZZ1")
        r = self.row(acc)
        self.assertEqual((r["brand"], r["mpn"]), ("Acme", "ZZ1"))
        self.assertEqual(r["ebay_inventory_item"]["product"]["brand"], "Acme")

    def test_agent_read_is_skipped_when_everything_it_fills_is_overridden(self):
        content = (
            "title:Full Override Title brand:Acme mpn:A1 upc:012345678905 specifics:Type=DDR4 "
            "condition:new defects:none type:ram weight:2oz dims:6x3x1in price:$10"
        )
        acc = self.run_upload(content)
        self.assertEqual(self.vl.describe_calls, [])
        r = self.row(acc)
        self.assertEqual(r["title"], "Full Override Title")
        self.assertEqual(r["ebay_inventory_item"]["packageWeightAndSize"]["weight"]["value"], 2)

    def test_overrides_apply_to_that_listing_only(self):
        acc = self.run_upload("ram qty:3 price:$40\n---\nssd", n=2)
        a, b = self.row(acc, 0), self.row(acc, 1)
        self.assertEqual((a["qty_on_hand"], a["list_price"]), (3, "40.00"))
        self.assertEqual(b["qty_on_hand"], 1)
        self.assertNotIn("intake_overrides", b["ebay_sync_meta"])

    def test_lot_price_is_stated_value_times_the_lot_factor(self):
        acc = self.run_upload("lot of 4 ram sticks $100")
        r = self.row(acc)
        self.assertAlmostEqual(LOT_HAGGLE_FACTOR, 0.9696951)
        self.assertEqual(float(r["list_price"]), round(lot_list_price(100.0), 2))
        self.assertEqual(float(r["list_price"]), 96.97)
        self.assertTrue(r["specs_json"]["is_lot"])
        self.assertEqual(r["qty_on_hand"], 1)

    def test_price_override_replaces_the_lot_formula(self):
        acc = self.run_upload("lot of 4 ram sticks $100 price:$88")
        self.assertEqual(self.row(acc)["list_price"], "88.00")
        self.assertIn("list_price", self.row(acc)["ebay_sync_meta"]["intake_overrides"])

    def test_later_edit_replaces_earlier_override_and_records_who(self):
        acc = self.run_upload("price:$55")
        uid = acc["units"][0]["unit_id"]
        self.eng.apply_edit(uid, parse_edit_text("price:$60"), by="U2")
        r = self.api.rows[uid]
        self.assertEqual(r["list_price"], "60.00")
        rec = r["ebay_sync_meta"]["intake_overrides"]["list_price"]
        self.assertEqual((rec["value"], rec["by"]), ("60.00", "U2"))

    def test_re_reading_never_clobbers_an_override(self):
        acc = self.run_upload("title:Mine Mine Mine")
        uid = acc["units"][0]["unit_id"]
        self.vl.describe_result = dict(FULL_VL, title="Totally different agent title")
        self.eng.rerun_read(uid, by="U1")
        self.assertEqual(self.api.rows[uid]["title"], "Mine Mine Mine")
        self.assertEqual(self.api.rows[uid]["brand"], "Crucial")

    def test_cover_photo_replacement_re_reads_but_keeps_overrides(self):
        acc = self.run_upload("qty:7 title:Mine Mine Mine")
        uid = acc["units"][0]["unit_id"]
        self.eng.add_photos(uid, spool_files(self.spool, "n", [sharp_jpeg(50)]), "replace", positions=[1], by="U1")
        r = self.api.rows[uid]
        self.assertEqual((r["title"], r["qty_on_hand"]), ("Mine Mine Mine", 7))

    def test_override_of_a_field_the_agent_never_fills(self):
        acc = self.run_upload("sku:CUSTOM1 category:175673")
        r = self.row(acc)
        self.assertEqual(r["ebay_sku"], "CUSTOM1")
        self.assertEqual(r["category_id"], "175673")


if __name__ == "__main__":
    unittest.main()
