"""Golden fixtures for #intake: message text -> understood reply + resulting units.

Cases live in fixtures/intake/cases.json. After an intentional behaviour change run

    INTAKE_GOLDEN_REGEN=1 python3 -m unittest tests.test_intake_golden

review the fixture diff, and commit it.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from discord_intake import IntakeEngine  # noqa: E402
from intake_helpers import ENV, FakeUnitsApi, FakeVl, make_upload, sharp_jpeg, two_crop_result  # noqa: E402

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "intake" / "cases.json"


def run_case(case):
    spool = Path(tempfile.mkdtemp())
    api = FakeUnitsApi()
    vl = FakeVl(detect=[two_crop_result()] if case.get("vl") == "two_crops" else None)
    eng = IntakeEngine(api, vl, environ=ENV, spool_dir=spool)
    up = make_upload(
        spool,
        message_id="1234567890",
        content=case["content"],
        images=[sharp_jpeg(i + 1) for i in range(case["images"])],
    )
    acc = eng.accept(up)
    for u in acc["units"]:
        if not u.get("error"):
            eng.process_unit(u["unit_id"])
    units = []
    for b in eng.board():
        row = api.rows[b["unit_id"]]
        price = row.get("list_price")
        units.append(
            {
                "unit_id": b["unit_id"],
                "label": b["label"],
                "state": b["state"],
                "is_lot": b["is_lot"],
                "item_type": row.get("item_type"),
                "listing_policy": row["specs_json"]["listing_policy"],
                "qty": row.get("qty_on_hand"),
                "list_price": float(price) if price is not None else None,
                "title": row.get("title"),
                "overrides": b["overrides"],
                "photos": len(b["photos"]),
                "missing": b["missing"],
            }
        )
    units.sort(key=lambda u: u["unit_id"])
    return {
        "understood": acc["understood"],
        "warning_codes": [w["code"] for w in acc["warnings"]],
        "units": units,
    }


class GoldenTests(unittest.TestCase):
    def test_cases(self):
        data = json.loads(FIXTURES.read_text())
        regen = os.environ.get("INTAKE_GOLDEN_REGEN") == "1"
        for case in data["cases"]:
            got = run_case(case)
            if regen:
                case["expect"] = got
                continue
            with self.subTest(case=case["name"]):
                self.assertEqual(got["understood"], case["expect"]["understood"])
                self.assertEqual(got["warning_codes"], case["expect"]["warning_codes"])
                self.assertEqual(got["units"], case["expect"]["units"])
        if regen:
            FIXTURES.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    def test_every_documented_rule_has_a_case(self):
        names = {c["name"] for c in json.loads(FIXTURES.read_text())["cases"]}
        for needed in (
            "complete_machine_individual_sku",
            "identical_components_bump_qty",
            "lot_keyword_stated_value",
            "lot_price_override_replaces_formula",
            "multi_component_one_photo_sold_individually",
            "multi_photo_non_lot_same_item",
            "friendly_dashes_mixed_message",
            "email_delimiter_semantics",
            "warnings_never_silent",
            "lot_no_declaration",
            "all_vl_fields_overridden",
        ):
            self.assertIn(needed, names)


if __name__ == "__main__":
    unittest.main()
