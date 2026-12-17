"""UnitsApi against a server that never stores unit_id (live rows have unit_id NULL)."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from units_api import UnitsApi  # noqa: E402

ROWS = [
    {"id": "60", "unit_id": None, "sku": None, "source_item_id": "discord-1-lot-1", "config_key": "lot|discord|DISCORD_LOT_AB12_1", "title": "Lot"},
    {"id": "61", "unit_id": None, "sku": None, "source_item_id": "discord-1-item-2", "config_key": "component|discord|DISCORD_ITEM_CD34_2", "title": "RAM"},
]


def make():
    calls = []

    def http(method, url, *, token, body=None, timeout=60):
        calls.append((method, url))
        path = url.split("/v1", 1)[1]
        if method == "GET" and path.startswith("/units/"):
            key = path.rsplit("/", 1)[1]
            row = next((r for r in ROWS if r["id"] == key), None)  # the API only resolves numeric ids
            if row is None:
                raise RuntimeError("HTTP 404 not found")
            return 200, row
        if method == "GET":
            return 200, {"items": ROWS, "total": len(ROWS), "limit": 200, "offset": 0}
        if method == "PATCH":
            return 200, {"ok": True}
        if method == "POST":
            return 201, {"id": "62"}
        raise AssertionError(method)

    return UnitsApi("https://x/v1", "t", http=http), calls


class NullUnitIdTests(unittest.TestCase):
    def test_get_unit_resolves_minted_unit_id_via_config_key_tail(self):
        api, _ = make()
        self.assertEqual(api.get_unit("DISCORD_ITEM_CD34_2")["id"], "61")
        self.assertEqual(api.get_unit("discord-1-lot-1")["id"], "60")
        self.assertEqual(api.get_unit("60")["id"], "60")
        self.assertIsNone(api.get_unit("NOPE"))

    def test_patch_goes_to_numeric_id(self):
        api, calls = make()
        api.patch_unit("DISCORD_LOT_AB12_1", {"status": "draft"})
        self.assertEqual(calls[-1], ("PATCH", "https://x/v1/units/60"))
        n = len(calls)
        api.patch_unit("DISCORD_LOT_AB12_1", {"status": "held"})  # cached: no more lookups
        self.assertEqual(calls[n:], [("PATCH", "https://x/v1/units/60")])

    def test_populated_unit_id_rows_are_still_addressed_by_numeric_id_first(self):
        api, _ = make()
        api.resolver.remember({"id": "70", "unit_id": "DISCORD_X_1", "config_key": "lot|discord|DISCORD_X_1"})
        self.assertEqual(api.path_key("DISCORD_X_1"), "70")

    def test_post_remembers_the_numeric_id_so_later_writes_skip_lookups(self):
        api, calls = make()
        api.post_unit({"unit_id": "DISCORD_ITEM_ZZ99_3", "source": "discord", "source_item_id": "discord-9-item-3", "config_key": "component|discord|DISCORD_ITEM_ZZ99_3"})
        n = len(calls)
        api.patch_unit("DISCORD_ITEM_ZZ99_3", {"status": "draft"})
        api.patch_unit("discord-9-item-3", {"status": "draft"})
        self.assertEqual(calls[n:], [("PATCH", "https://x/v1/units/62"), ("PATCH", "https://x/v1/units/62")])


if __name__ == "__main__":
    unittest.main()
