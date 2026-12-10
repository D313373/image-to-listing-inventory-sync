"""Windows CSV sync fixes: intake item_type vs category, invented OS aspect."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ebay import sync  # noqa: E402


class LegacySyncTest(unittest.TestCase):
    def test_intake_item_types_never_fall_into_other_category(self):
        for t in ("lot", "component", "machine"):
            with self.assertRaises(sync.CategoryUnresolved):
                sync._category_for({"item_type": t})

    def test_explicit_category_id_wins(self):
        self.assertEqual(sync._category_for({"item_type": "machine", "category_id": "177"}), "177")
        self.assertEqual(sync._category_for({"item_type": "ram"}), "170083")
        self.assertEqual(sync._category_for({"item_type": "ssd"}), "175128")
        self.assertEqual(sync._category_for({"item_type": "laptop"}), "177")
        self.assertEqual(sync._category_for({"item_type": "other"}), "162")

    def test_no_invented_operating_system(self):
        for t in ("laptop", "ram", "ssd"):
            names = {a["name"] for a in sync._aspects({"item_type": t, "brand": "X"})}
            self.assertNotIn("Operating System", names, t)
        aspects = {a["name"]: a["values"] for a in sync._aspects({"item_type": "laptop", "os": "Windows 10 Home"})}
        self.assertEqual(aspects["Operating System"], ["Windows 10 Home"])

    def test_type_aspect_skips_intake_vocabulary(self):
        names = {a["name"] for a in sync._aspects({"item_type": "component", "brand": "X"})}
        self.assertNotIn("Type", names)
        names = {a["name"]: a["values"] for a in sync._aspects({"item_type": "laptop"})}
        self.assertEqual(names["Type"], ["Laptop"])


if __name__ == "__main__":
    unittest.main()
