"""Discord #intake message grammar: delimiters, lot detection, overrides, warnings."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from intake_grammar import known_keys_help, parse_edit_text, parse_message  # noqa: E402


def atts(n, extra=()):
    out = [{"id": str(i), "filename": f"{i}.jpg", "content_type": "image/jpeg"} for i in range(n)]
    out.extend(extra)
    return out


def codes(warnings):
    return [w["code"] if isinstance(w, dict) else w.code for w in warnings]


class DelimiterGrammarTests(unittest.TestCase):
    def test_email_delimiter_semantics_are_kept(self):
        p = parse_message("Dell 7490\n~~~~~\nlot of ram $100\n~~~~~\nssd", atts(3)).to_dict()
        self.assertEqual(p["mode"], "delimiter")
        self.assertEqual([b["attachment_idx"] for b in p["blocks"]], [[0], [1], [2]])
        self.assertEqual([b["is_lot"] for b in p["blocks"]], [False, True, False])

    def test_dash_line_separator(self):
        p = parse_message("laptop\n---\nram stick\n----\nssd", atts(3)).to_dict()
        self.assertEqual(p["mode"], "dashes")
        self.assertEqual([b["text"] for b in p["blocks"]], ["laptop", "ram stick", "ssd"])

    def test_blank_line_separator(self):
        p = parse_message("laptop\n\nram stick\n\nssd", atts(3)).to_dict()
        self.assertEqual(p["mode"], "blank")
        self.assertEqual(len(p["blocks"]), 3)
        self.assertEqual(p["notes"], [])

    def test_blank_line_inside_one_items_notes_does_not_make_a_phantom_item(self):
        p = parse_message("Dell Latitude 7490\n\nruns great, minor scuff", atts(1)).to_dict()
        self.assertEqual(len(p["blocks"]), 1)
        self.assertEqual(p["blocks"][0]["attachment_idx"], [0])
        self.assertTrue(p["notes"])

    def test_text_before_first_delimiter_is_block_one(self):
        p = parse_message("~~~~~\nram\n~~~~~\nssd", atts(2)).to_dict()
        self.assertEqual([b["text"] for b in p["blocks"]], ["ram", "ssd"])

    def test_custom_delimiter(self):
        p = parse_message("a ==== b", atts(2), delimiter="====").to_dict()
        self.assertEqual([b["text"] for b in p["blocks"]], ["a", "b"])

    def test_crlf_is_normalised(self):
        p = parse_message("a\r\n---\r\nb", atts(2)).to_dict()
        self.assertEqual(len(p["blocks"]), 2)


class AttachmentMappingTests(unittest.TestCase):
    def test_attachment_order_maps_to_blocks_one_each(self):
        p = parse_message("a\n---\nb\n---\nc", atts(3)).to_dict()
        self.assertEqual([b["attachment_idx"] for b in p["blocks"]], [[0], [1], [2]])
        self.assertEqual(p["warnings"], [])

    def test_one_block_many_photos_is_the_same_item(self):
        p = parse_message("Dell 7490", atts(4)).to_dict()
        self.assertEqual(len(p["blocks"]), 1)
        self.assertEqual(p["blocks"][0]["attachment_idx"], [0, 1, 2, 3])

    def test_photos_directive_claims_n_attachments(self):
        p = parse_message("laptop photos:3\n---\nssd", atts(4)).to_dict()
        self.assertEqual([b["attachment_idx"] for b in p["blocks"]], [[0, 1, 2], [3]])
        self.assertEqual(p["warnings"], [])

    def test_more_images_than_blocks_is_a_visible_warning(self):
        p = parse_message("a\n---\nb", atts(3)).to_dict()
        self.assertEqual(p["unassigned_idx"], [2])
        self.assertIn("photo_count_mismatch", codes(p["warnings"]))

    def test_fewer_images_than_blocks_warns_and_flags_no_photos(self):
        p = parse_message("a\n---\nb\n---\nc", atts(2)).to_dict()
        self.assertIn("photo_count_mismatch", codes(p["warnings"]))
        self.assertIn("no_photos", codes(p["blocks"][2]["warnings"]))

    def test_non_images_are_ignored_with_a_warning(self):
        extra = [{"id": "x", "filename": "invoice.pdf", "content_type": "application/pdf"}]
        p = parse_message("ram", atts(1, extra)).to_dict()
        self.assertEqual(p["image_idx"], [0])
        self.assertEqual(p["ignored_idx"], [1])
        self.assertIn("ignored_attachment", codes(p["warnings"]))

    def test_no_images_warns(self):
        p = parse_message("hello", []).to_dict()
        self.assertIn("no_images", codes(p["warnings"]))

    def test_images_without_text_make_one_item(self):
        p = parse_message("", atts(2)).to_dict()
        self.assertEqual(len(p["blocks"]), 1)
        self.assertEqual(p["blocks"][0]["attachment_idx"], [0, 1])

    def test_empty_block_without_photo_is_flagged(self):
        p = parse_message("ram photos:1\n---\nssd photos:1\n---\n---\nfoo photos:1", atts(3)).to_dict()
        self.assertEqual(len(p["blocks"]), 4)
        self.assertEqual(p["blocks"][2]["attachment_idx"], [])
        self.assertIn("empty_block", codes(p["blocks"][2]["warnings"]))

    def test_photo_only_block_between_delimiters_keeps_its_photo(self):
        p = parse_message("ram\n~~~~~\n~~~~~\nssd", atts(3)).to_dict()
        self.assertEqual([b["attachment_idx"] for b in p["blocks"]], [[0], [1], [2]])


class LotDetectionTests(unittest.TestCase):
    def block(self, text, n=1):
        return parse_message(text, atts(n)).to_dict()["blocks"][0]

    def test_word_lot_means_lot(self):
        b = self.block("lot of 4 ram sticks $100")
        self.assertTrue(b["is_lot"])
        self.assertEqual(b["lot_source"], "keyword")
        self.assertEqual(b["stated_lot_value"], 100.0)

    def test_lot_is_a_whole_word(self):
        for t in ("Dell slot cover", "pilot light", "lots of love", "Dell 7490"):
            self.assertFalse(self.block(t)["is_lot"], t)

    def test_lot_declarations(self):
        self.assertTrue(self.block("lot")["is_lot"])
        b = self.block("lot:$500")
        self.assertEqual((b["is_lot"], b["stated_lot_value"], b["lot_source"]), (True, 500.0, "declared"))
        b = self.block("lot:yes value:$320")
        self.assertEqual((b["is_lot"], b["stated_lot_value"]), (True, 320.0))

    def test_lot_no_wins_over_the_word_and_warns(self):
        p = parse_message("lot:no\nlot of ram", atts(1)).to_dict()
        b = p["blocks"][0]
        self.assertFalse(b["is_lot"])
        self.assertEqual(b["lot_source"], "declared-no")
        self.assertIn("lot_keyword_overridden", codes(p["warnings"]))

    def test_lot_applies_to_its_own_block_only(self):
        p = parse_message("lot of ram $100\n---\nDell 7490\n---\nssd", atts(3)).to_dict()
        self.assertEqual([b["is_lot"] for b in p["blocks"]], [True, False, False])

    def test_value_on_an_individual_item_warns(self):
        p = parse_message("ssd value:$40", atts(1)).to_dict()
        self.assertIn("value_ignored", codes(p["warnings"]))

    def test_lot_with_no_photos_is_allowed_without_no_photos_warning(self):
        p = parse_message("lot of ram $100\n---\nssd", atts(1)).to_dict()
        self.assertNotIn("no_photos", codes(p["blocks"][0]["warnings"]))


class OverrideGrammarTests(unittest.TestCase):
    def ov(self, text):
        return parse_message(text, atts(1)).to_dict()["blocks"][0]["overrides"]

    def test_the_documented_override_keys(self):
        o = self.ov("qty:3\nprice:$440\ntitle:Dell Latitude 7490 i7\ncondition:used good\ncategory:175673\nweight:1.5lb\nsku:DELL7490A")
        self.assertEqual(o["qty_on_hand"], 3)
        self.assertEqual(o["list_price"], "440.00")
        self.assertEqual(o["title"], "Dell Latitude 7490 i7")
        self.assertEqual(o["condition_id"], "USED_GOOD")
        self.assertEqual(o["category_id"], "175673")
        self.assertEqual(o["package_weight_oz"], 24)
        self.assertEqual(o["ebay_sku"], "DELL7490A")

    def test_several_pairs_on_one_line(self):
        o = self.ov("Dell qty:2 price:$440 condition:like new")
        self.assertEqual((o["qty_on_hand"], o["list_price"], o["condition_id"]), (2, "440.00", "LIKE_NEW"))

    def test_aliases_and_case(self):
        o = self.ov("QUANTITY:2\nask:$10\nCOND:new")
        self.assertEqual(o["qty_on_hand"], 2)
        self.assertEqual(o["list_price"], "10.00")
        self.assertEqual(o["condition_id"], "NEW")

    def test_any_promoted_field_is_overridable(self):
        o = self.ov("brand:Crucial\nmpn:CT16G4\nupc:012345678905\nspecifics:Type=DDR4; Capacity=16 GB\ndims:6x3x1in")
        self.assertEqual(o["brand"], "Crucial")
        self.assertEqual(o["mpn"], "CT16G4")
        self.assertEqual(o["item_specifics"], {"Type": ["DDR4"], "Capacity": ["16 GB"]})
        self.assertEqual(o["package_dimensions"]["length"], 6)

    def test_free_text_stays_as_description_text(self):
        b = parse_message("Dell 7490 qty:2\nruns great", atts(1)).to_dict()["blocks"][0]
        self.assertEqual(b["text"], "Dell 7490\nruns great")

    def test_unknown_key_is_a_warning_never_silent(self):
        p = parse_message("colour:red", atts(1)).to_dict()
        self.assertEqual(codes(p["warnings"]), ["unknown_key"])
        self.assertIn("colour", p["warnings"][0]["message"])
        self.assertEqual(p["blocks"][0]["overrides"], {})

    def test_system_owned_keys_are_refused_with_a_warning(self):
        p = parse_message("status:listed\nebay_item_id:5\nunit_id:X", atts(1)).to_dict()
        self.assertEqual(codes(p["warnings"]).count("not_overridable"), 3)
        self.assertEqual(p["blocks"][0]["overrides"], {})

    def test_bad_values_warn_and_are_not_applied(self):
        p = parse_message("qty:abc\nprice:cheap\ncondition:pristine\ncategory:abc", atts(1)).to_dict()
        self.assertEqual(codes(p["warnings"]), ["bad_value"] * 4)
        self.assertEqual(p["blocks"][0]["overrides"], {})

    def test_duplicate_key_last_wins_with_warning(self):
        p = parse_message("qty:2\nqty:5", atts(1)).to_dict()
        self.assertEqual(p["blocks"][0]["overrides"]["qty_on_hand"], 5)
        self.assertIn("duplicate_key", codes(p["warnings"]))

    def test_overrides_belong_to_their_block(self):
        p = parse_message("laptop qty:1 price:$440\n---\nram qty:3", atts(2)).to_dict()
        self.assertEqual(p["blocks"][0]["overrides"], {"qty_on_hand": 1, "list_price": "440.00"})
        self.assertEqual(p["blocks"][1]["overrides"], {"qty_on_hand": 3})

    def test_equals_sign_is_not_a_separator_and_warns(self):
        p = parse_message("qty=3", atts(1)).to_dict()
        self.assertEqual(codes(p["warnings"]), ["bad_separator"])
        self.assertEqual(p["blocks"][0]["overrides"], {})

    def test_sku_with_punctuation_is_rejected_visibly(self):
        p = parse_message("sku:DELL-7490-A", atts(1)).to_dict()
        self.assertEqual(codes(p["warnings"]), ["bad_value"])

    def test_url_like_text_is_not_a_key(self):
        p = parse_message("see https://example.com/x for specs", atts(1)).to_dict()
        self.assertEqual(p["warnings"], [])

    def test_known_keys_help_lists_every_field_and_directive(self):
        keys = " ".join(r["key"] for r in known_keys_help())
        for k in ("price", "qty", "title", "condition", "category", "weight", "sku", "lot", "photos"):
            self.assertIn(k, keys)


class EditGrammarTests(unittest.TestCase):
    def test_field_lines(self):
        e = parse_edit_text("qty:3\nprice:$12").to_dict()
        self.assertEqual(e["overrides"], {"qty_on_hand": 3, "list_price": "12.00"})
        self.assertIsNone(e["photo_mode"])

    def test_photo_mode_words_on_their_own_line(self):
        self.assertEqual(parse_edit_text("add").photo_mode, "add")
        self.assertEqual(parse_edit_text("retake").photo_mode, "retake")
        e = parse_edit_text("replace 2 3")
        self.assertEqual((e.photo_mode, e.positions), ("replace", [2, 3]))

    def test_fields_and_mode_together(self):
        e = parse_edit_text("qty:2\nreplace 1")
        self.assertEqual((e.overrides, e.photo_mode, e.positions), ({"qty_on_hand": 2}, "replace", [1]))

    def test_lot_flip_edits(self):
        e = parse_edit_text("lot:$300")
        self.assertEqual((e.lot, e.stated_lot_value), (True, 300.0))
        self.assertIs(parse_edit_text("lot:no").lot, False)

    def test_free_text_is_reported_not_silently_dropped(self):
        e = parse_edit_text("please fix this one thanks")
        self.assertIn("ignored_text", codes(e.warnings))

    def test_unknown_key_warns(self):
        self.assertIn("unknown_key", codes(parse_edit_text("colour:red").warnings))

    def test_photos_directive_is_ignored_with_warning(self):
        self.assertIn("photos_ignored", codes(parse_edit_text("photos:2").warnings))


if __name__ == "__main__":
    unittest.main()
