"""units_sync write paths (fill PATCH, import POST, retire PATCH) never send '' into json_valid columns.

The strict fake mimics the live MariaDB table: CHECK json_valid on 7 columns, 2 NOT NULL, and a column the
request omits on INSERT is stored as '' (the worst case behind HTTP 500 SQLSTATE 4025 on POST /v1/units).
"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path
from urllib.parse import unquote, urlparse

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE.parent))

from ebay import envelope_core as core  # noqa: E402
from ebay import units_sync as us  # noqa: E402
from test_units_sync import FakeEbay, FakeUnitsApi, SKU, make_rows  # noqa: E402


def check(col, value):
    if value is None:
        if col in core.JSON_NOT_NULL_COLUMNS:
            raise ValueError(f"Column '{col}' cannot be null")
        return
    if isinstance(value, (dict, list)):
        return
    try:
        json.loads(value)
    except (TypeError, ValueError):
        raise ValueError(f"4025 CONSTRAINT `inventory_units.{col}` failed") from None


class StrictApi(FakeUnitsApi):
    def __init__(self, rows):
        super().__init__(rows)
        self.next_id = 500
        self.posted = []
        self.deleted = []

    def transport(self, method, url, headers, body):
        path = urlparse(url).path.replace("/v1", "", 1)
        if method == "POST" and path == "/units":
            self.calls.append((method, url))
            data = json.loads(body)
            row = {"id": self.next_id, "unit_id": None}
            self.next_id += 1
            for col in core.JSON_COLUMNS:
                val = data[col] if col in data else ""
                try:
                    check(col, val)
                except ValueError as e:
                    return 500, {"error": f"SQLSTATE[23000] {e}"}
                row[col] = val
            row.update({k: v for k, v in data.items() if k not in core.JSON_COLUMNS})
            self.rows[row["id"]] = row
            self.posted.append(data)
            return 201, {"id": row["id"]}
        if method == "PATCH":
            for k, v in json.loads(body).items():
                if k in core.JSON_COLUMNS:
                    try:
                        check(k, v)
                    except ValueError as e:
                        self.calls.append((method, url))
                        return 500, {"error": f"SQLSTATE[23000] {e}"}
        if method == "DELETE":
            self.calls.append((method, url))
            return 405, {}
        return super().transport(method, url, headers, body)


class UnitsSyncJsonColumnTests(unittest.TestCase):
    def setUp(self):
        self.fake_ebay = FakeEbay()
        self.reader = us.EbayReader(lambda: "t", self.fake_ebay.request, sleep=lambda s: None)

    def units(self, rows):
        self.api = StrictApi(rows)
        return us.UnitsApi("https://api.example/v1", "tok", self.api.transport)

    def test_create_unit_fills_every_json_column(self):
        units = self.units([])
        code, _ = units.create_unit({"source": "ebay", "source_item_id": "S", "ebay_offer": ""})
        self.assertEqual(code, 201)
        for col in core.JSON_COLUMNS:
            self.assertNotEqual(self.api.posted[0][col], "", col)

    def test_patch_unit_drops_blank_json_columns(self):
        units = self.units(make_rows())
        code, _ = units.patch_unit("99", {"item_specifics": "", "ebay_offer": None, "status": "held"})
        self.assertEqual(code, 200)
        self.assertEqual(self.api.rows[99]["status"], "held")

    def test_fill_patch_path(self):
        units = self.units(make_rows())
        rep = us.run_sync(units, self.reader, apply=True, now="2026-12-08T00:00:00Z")
        self.assertNotIn("error", rep["outcomes"])
        self.assertEqual(rep["outcomes"].get("patched"), 1)

    def test_import_and_retire_paths(self):
        draft = {"id": 99, "unit_id": "ITEM_MAIL_AAAAAA_1", "status": "draft", "title": None, "ebay_inventory_item": {}, "ebay_offer": {}}
        units = self.units([draft])
        rep = us.run_sync(
            units, self.reader, apply=True, auto_match=True, import_missing=True, prune_unmatched=True,
            now="2026-12-08T00:00:00Z", snapshot_dir=str(Path(__import__("tempfile").mkdtemp())),
        )
        self.assertEqual(rep["import"]["outcomes"].get("created"), 1, rep["import"])
        self.assertEqual(len(self.api.posted), 1)
        self.assertEqual(rep["prune"]["retired"] + rep["prune"]["deleted"], 1, rep["prune"])
        self.assertNotIn("error", rep["import"]["outcomes"])


if __name__ == "__main__":
    unittest.main()
