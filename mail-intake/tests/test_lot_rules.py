#!/usr/bin/env python3
"""Offline unit tests for lot_rules (no network)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lot_rules import (  # noqa: E402
    LOT_HAGGLE_FACTOR,
    AttachmentMeta,
    MediaBlob,
    classify_sellable,
    expand_unit_with_vl_crops,
    extract_stated_price,
    lot_list_price,
    plan_lots,
)


def img(n: int, cid: Optional[str] = None) -> AttachmentMeta:
    return AttachmentMeta(
        id=f"att-{n}",
        filename=f"photo{n}.jpg",
        content_type="image/jpeg",
        size_bytes=1000 + n,
        inline=bool(cid),
        content_id=cid,
    )


class LotRulesTest(unittest.TestCase):
    def test_whole_email_no_lot_keyword_is_same_item(self):
        """Multiple photos without 'lot' → one non-lot unit (same item)."""
        plan = plan_lots(
            subject="RAM photos",
            plain="here are pics",
            html=None,
            attachments=[img(1), img(2), img(3)],
        )
        self.assertEqual(plan.mode, "whole_email")
        self.assertEqual(len(plan.lots), 1)
        u = plan.lots[0]
        self.assertFalse(u.is_lot)
        self.assertEqual(u.kind, "item")
        self.assertEqual(u.item_type, "component")
        self.assertEqual(u.listing_policy, "bump_qty")
        self.assertEqual(u.attachment_ids, ["att-1", "att-2", "att-3"])
        self.assertIn("same item", u.reason)

    def test_whole_email_lot_keyword_with_price(self):
        plan = plan_lots(
            subject="DDR4 lot asking $99",
            plain="this is a lot of sticks",
            html=None,
            attachments=[img(1), img(2)],
        )
        self.assertEqual(len(plan.lots), 1)
        u = plan.lots[0]
        self.assertTrue(u.is_lot)
        self.assertEqual(u.kind, "lot")
        self.assertEqual(u.listing_policy, "lot")
        self.assertEqual(u.stated_lot_value, 99.0)
        self.assertEqual(u.list_price, lot_list_price(99.0))
        self.assertAlmostEqual(u.list_price or 0, 99.0 * LOT_HAGGLE_FACTOR, places=2)

    def test_delimiter_lot_sole_section(self):
        body = "intro\n~~~~~\nthis is a LOT of DDR4 sticks for $120\n~~~~~\nfooter"
        plan = plan_lots(
            subject="intake",
            plain=body,
            html=None,
            attachments=[img(1), img(2)],
        )
        self.assertEqual(plan.mode, "delimiter_blocks")
        self.assertEqual(len(plan.lots), 1)
        self.assertTrue(plan.lots[0].is_lot)
        self.assertEqual(plan.lots[0].attachment_ids, ["att-1", "att-2"])
        self.assertEqual(plan.lots[0].stated_lot_value, 120.0)
        self.assertEqual(plan.lots[0].list_price, round(120.0 * LOT_HAGGLE_FACTOR, 2))

    def test_delimiter_lots_html_cid_map(self):
        html = (
            "~~~~~\nlot A $40<br><img src='cid:a@x'>\n"
            "~~~~~\nlot B asking $55<br><img src=\"cid:b@x\">\n~~~~~"
        )
        plan = plan_lots(
            subject="multi",
            plain=None,
            html=html,
            attachments=[
                img(1, cid="<a@x>"),
                img(2, cid="<b@x>"),
            ],
        )
        self.assertEqual(plan.mode, "delimiter_blocks")
        self.assertEqual(len(plan.lots), 2)
        self.assertTrue(all(u.is_lot for u in plan.lots))
        self.assertEqual(plan.lots[0].attachment_ids, ["att-1"])
        self.assertEqual(plan.lots[1].attachment_ids, ["att-2"])
        self.assertEqual(plan.lots[0].list_price, lot_list_price(40.0))
        self.assertEqual(plan.lots[1].list_price, lot_list_price(55.0))

    def test_delimiter_non_lot_multi_photo_same_item(self):
        html = (
            "~~~~~\nSamsung stick front<br><img src='cid:a@x'>"
            "<img src='cid:b@x'>\n~~~~~"
        )
        plan = plan_lots(
            subject="one stick",
            plain=None,
            html=html,
            attachments=[img(1, cid="<a@x>"), img(2, cid="<b@x>")],
        )
        self.assertEqual(len(plan.lots), 1)
        self.assertFalse(plan.lots[0].is_lot)
        self.assertEqual(plan.lots[0].attachment_ids, ["att-1", "att-2"])
        self.assertIn("same item", plan.lots[0].reason)

    def test_no_images(self):
        plan = plan_lots(
            subject="x",
            plain="lot",
            html=None,
            attachments=[
                AttachmentMeta(
                    id="pdf",
                    filename="a.pdf",
                    content_type="application/pdf",
                    size_bytes=9,
                )
            ],
        )
        self.assertEqual(plan.mode, "empty")

    def test_extract_stated_price(self):
        self.assertEqual(extract_stated_price("asking $88.50 for the lot"), 88.5)
        self.assertEqual(extract_stated_price("price: 40 USD"), 40.0)
        self.assertIsNone(extract_stated_price("no money here"))

    def test_haggle_factor(self):
        self.assertEqual(lot_list_price(100.0), 96.97)
        self.assertIsNone(lot_list_price(None))

    def test_vl_expand_replaces_single_photo(self):
        plan = plan_lots(
            subject="pile",
            plain="components on desk",
            html=None,
            attachments=[img(1)],
        )
        self.assertEqual(len(plan.lots), 1)
        unit = plan.lots[0]
        crops = [
            MediaBlob(
                filename="crop_01.jpg",
                content_type="image/jpeg",
                data=b"aaa",
                label="ram",
                source_attachment_id="att-1",
            ),
            MediaBlob(
                filename="crop_02.jpg",
                content_type="image/jpeg",
                data=b"bbb",
                label="ssd",
                source_attachment_id="att-1",
            ),
        ]
        expanded = expand_unit_with_vl_crops(unit, crops)
        self.assertEqual(len(expanded), 2)
        self.assertTrue(all(not u.is_lot for u in expanded))
        self.assertEqual(expanded[0].media_blobs[0].filename, "crop_01.jpg")
        self.assertEqual(expanded[1].vl_label, "ssd")
        self.assertEqual(expanded[0].item_type, "component")
        self.assertEqual(expanded[0].listing_policy, "bump_qty")
        # Lot units must not expand
        lot_plan = plan_lots(
            subject="lot $10",
            plain="this lot",
            html=None,
            attachments=[img(9)],
        )
        self.assertEqual(
            expand_unit_with_vl_crops(lot_plan.lots[0], crops),
            [lot_plan.lots[0]],
        )

    def test_classify_machine_vs_component(self):
        self.assertEqual(
            classify_sellable("Dell Latitude laptop service tag ABC"),
            ("machine", "individual_sku"),
        )
        self.assertEqual(
            classify_sellable("DDR4 SODIMM sticks"),
            ("component", "bump_qty"),
        )
        self.assertEqual(
            classify_sellable("laptop battery 6-cell"),
            ("component", "bump_qty"),
        )
        self.assertEqual(
            classify_sellable("", vl_label="laptop"),
            ("machine", "individual_sku"),
        )

    def test_machine_block_gets_individual_sku_policy(self):
        plan = plan_lots(
            subject="fuckshit intake",
            plain="two photos of the same laptop, service tag XYZ",
            html=None,
            attachments=[img(1), img(2)],
        )
        self.assertEqual(len(plan.lots), 1)
        u = plan.lots[0]
        self.assertFalse(u.is_lot)
        self.assertEqual(u.item_type, "machine")
        self.assertEqual(u.listing_policy, "individual_sku")
        self.assertIn("individual SKU", u.reason)
        self.assertEqual(u.attachment_ids, ["att-1", "att-2"])

    def test_vl_crop_machines_stay_individual(self):
        plan = plan_lots(
            subject="pile",
            plain="two systems on the desk",
            html=None,
            attachments=[img(1)],
        )
        crops = [
            MediaBlob(
                filename="crop_01.jpg",
                content_type="image/jpeg",
                data=b"aaa",
                label="laptop",
                source_attachment_id="att-1",
            ),
            MediaBlob(
                filename="crop_02.jpg",
                content_type="image/jpeg",
                data=b"bbb",
                label="desktop",
                source_attachment_id="att-1",
            ),
        ]
        expanded = expand_unit_with_vl_crops(plan.lots[0], crops)
        self.assertEqual(len(expanded), 2)
        self.assertTrue(all(u.item_type == "machine" for u in expanded))
        self.assertTrue(all(u.listing_policy == "individual_sku" for u in expanded))


if __name__ == "__main__":
    unittest.main()
