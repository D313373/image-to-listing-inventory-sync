#!/usr/bin/env python3
"""Offline tests for mail intake source_item_id (no network)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mail_intake_poller import make_source_item_id, make_unit_id  # noqa: E402


class SourceItemIdTest(unittest.TestCase):
    def test_uid_lot_form(self):
        sid = make_source_item_id(uid=17, message_id="", lot_index=0)
        self.assertEqual(sid, "mail-17-lot-0")
        self.assertFalse(sid.startswith("ebay"))

    def test_message_id_hash_stable(self):
        a = make_source_item_id(
            uid=17, message_id="<abc@mail.example>", lot_index=0
        )
        b = make_source_item_id(
            uid=17, message_id="<abc@mail.example>", lot_index=0
        )
        c = make_source_item_id(
            uid=17, message_id="<abc@mail.example>", lot_index=1
        )
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertTrue(a.startswith("mail-17-lot-0-"))
        self.assertNotIn(a, {"", "ebay", "ebay-"})

    def test_lots_unique_same_message(self):
        ids = {
            make_source_item_id(uid=17, message_id="<x@y>", lot_index=i)
            for i in range(5)
        }
        self.assertEqual(len(ids), 5)

    def test_never_ebay_prefix_only(self):
        for uid in (0, 17, 99):
            sid = make_source_item_id(uid=uid, lot_index=0)
            self.assertNotEqual(sid, "ebay-")
            self.assertNotEqual(sid, "ebay")
            self.assertTrue(sid.startswith("mail-"))

    def test_unit_id_deterministic(self):
        a = make_unit_id(key="msgid:<x@y>", lot_index=0)
        b = make_unit_id(key="msgid:<x@y>", lot_index=0)
        c = make_unit_id(key="msgid:<x@y>", lot_index=1)
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertTrue(a.startswith("LOT_MAIL_"))

    def test_item_kind_ids(self):
        sid = make_source_item_id(uid=18, message_id="", lot_index=1, kind="item")
        self.assertEqual(sid, "mail-18-item-1")
        uid = make_unit_id(key="msgid:<x@y>", lot_index=1, kind="item")
        self.assertTrue(uid.startswith("ITEM_MAIL_"))
        self.assertNotEqual(
            make_unit_id(key="msgid:<x@y>", lot_index=1, kind="lot"),
            uid,
        )


if __name__ == "__main__":
    unittest.main()
