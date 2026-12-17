"""The vision agent counts physical units: identical parts bump qty on ONE listing (or split when parts differ). Offline."""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_vl  # noqa: E402
from agent_vl import AgentQueue, AgentRunner, SchemaError, build_prompt, item_to_enrichment, validate_result  # noqa: E402
from discord_intake import IntakeEngine, effective_state  # noqa: E402
from intake_helpers import ENV, FakeUnitsApi, make_upload, sharp_jpeg  # noqa: E402
from intake_shared import agent_qty, build_unit_payload  # noqa: E402
from lot_rules import LotPlan  # noqa: E402
from test_agent_vl import Clock, FakeClient, item, result  # noqa: E402

FIXTURE = json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "intake" / "agent_two_identical_sodimms.json").read_text(encoding="utf-8"))


def lot_plan(**kw):
    base = dict(index=1, label="item", section_text="", attachment_ids=["0", "1"], reason="", is_lot=False, item_type="component", listing_policy="bump_qty")
    base.update(kw)
    return LotPlan(**base)


class CountSchemaTests(unittest.TestCase):
    def test_fixture_is_valid_and_keeps_one_item_with_count_two(self):
        r = validate_result(copy.deepcopy(FIXTURE), n_photos=2)
        self.assertEqual(len(r["items"]), 1)
        self.assertEqual(r["items"][0]["count"], 2)
        self.assertEqual(r["items"][0]["photo_numbers"], [1, 2])
        self.assertIn("same 2 sticks", r["items"][0]["count_note"])

    def test_count_defaults_to_one_and_bad_counts_are_rejected_not_coerced(self):
        self.assertEqual(validate_result(result(), n_photos=1)["items"][0]["count"], 1)
        for bad in (0, -1, "2", 2.5, True, 51):
            with self.assertRaises(SchemaError, msg=repr(bad)) as cm:
                validate_result(result(items=[item(count=bad)]), n_photos=1)
            self.assertTrue(any("count" in p for p in cm.exception.problems), bad)

    def test_lot_and_machines_never_carry_a_count(self):
        lot = validate_result(result(n=2, items=[item(is_lot=True, count=4)]), n_photos=2, is_lot=True)
        self.assertEqual(lot["items"][0]["count"], 1)
        laptop = validate_result(result(items=[item(item_type="laptop", mpn="X1", count=2)]), n_photos=1)
        self.assertEqual(laptop["items"][0]["count"], 1)

    def test_same_part_listed_twice_merges_into_one_item_with_summed_count(self):
        two = [
            item(label="stick a", crop_box=[0, 0, 0.5, 1], mpn="HMA82GS6CJR8N-UH"),
            item(label="stick b", crop_box=[0.5, 0, 1, 1], mpn="hma82gs6cjr8n uh"),
        ]
        r = validate_result(result(items=two), n_photos=1)
        self.assertEqual(len(r["items"]), 1, "single photo: no crop boxes needed once merged")
        self.assertEqual((r["items"][0]["count"], r["items"][0]["crop_box"]), (2, None))

    def test_different_or_unlabelled_parts_are_not_merged(self):
        diff = [item(label="a", crop_box=[0, 0, 0.5, 1], mpn="AAA1"), item(label="b", crop_box=[0.5, 0, 1, 1], mpn="BBB2")]
        self.assertEqual(len(validate_result(result(items=diff), n_photos=1)["items"]), 2)
        nomp = [item(label="a", crop_box=[0, 0, 0.5, 1], mpn=None), item(label="b", crop_box=[0.5, 0, 1, 1], mpn=None)]
        self.assertEqual(len(validate_result(result(items=nomp), n_photos=1)["items"]), 2, "never merge on a guess")

    def test_other_distinct_parts_in_a_multi_photo_block_are_reported_not_dropped_silently(self):
        items = [item(count=2, photo_numbers=[1, 2]), item(label="ssd", item_type="ssd", mpn="MZ-V7E1T0", photo_numbers=[2], count=1)]
        r = validate_result(result(n=2, items=items), n_photos=2)
        enr = item_to_enrichment(r["items"][0])
        self.assertEqual(enr["qty_count"], 2)
        self.assertIn("agent counted 2 x DDR4 stick", enr["qty_note"])
        self.assertIn("NOT drafted", enr["qty_note"])
        self.assertIn("ssd", enr["qty_note"])
        one = item_to_enrichment(validate_result(result(), n_photos=1)["items"][0])
        self.assertEqual(one["qty_count"], 1)
        self.assertNotIn("qty_note", one)

    def test_prompt_tells_the_agent_to_count_without_double_counting_photos(self):
        p = build_prompt({"n_photos": 2, "total_photos": 2, "context_text": "", "item_type": "ram", "is_lot": False, "files": [1, 2]})
        for want in ("COUNT PHYSICAL UNITS", "never add the counts of different photos", "highest number of that item visible in any single photo", "ONE item with count 2", '"count"', "Number of Modules"):
            self.assertIn(want, p)

    def test_prompt_revision_is_part_of_the_job_key(self):
        a = agent_vl.job_key(["x"])
        old = agent_vl.PROMPT_REV
        try:
            agent_vl.PROMPT_REV = old + 1
            self.assertNotEqual(a, agent_vl.job_key(["x"]), "a finished analysis from the old prompt must not be reused")
        finally:
            agent_vl.PROMPT_REV = old


class QtyPolicyTests(unittest.TestCase):
    def test_agent_qty_only_for_bump_qty_components(self):
        self.assertEqual(agent_qty({"qty_count": 2}, lot_plan()), 2)
        self.assertIsNone(agent_qty({"qty_count": 2}, lot_plan(is_lot=True, item_type="lot", listing_policy="lot")))
        self.assertIsNone(agent_qty({"qty_count": 2}, lot_plan(item_type="machine", listing_policy="individual_sku")))
        self.assertIsNone(agent_qty({}, lot_plan()))
        self.assertIsNone(agent_qty({"qty_count": 0}, lot_plan()))

    def test_mail_payload_uses_the_count_and_an_explicit_qty_wins(self):
        kw = dict(lot=lot_plan(), source="mail", source_item_id="m1", unit_id="U1", specs_extra={})
        self.assertEqual(build_unit_payload(**kw, enrichment={"qty_count": 2})["qty_on_hand"], 2)
        self.assertEqual(build_unit_payload(**kw, enrichment={"qty_count": 2}, qty=5)["qty_on_hand"], 5)
        self.assertEqual(build_unit_payload(**kw)["qty_on_hand"], 1)
        env = build_unit_payload(**kw, enrichment={"qty_count": 3})
        self.assertEqual(env["ebay_offer"]["availableQuantity"] if "ebay_offer" in env else 3, 3)


class EngineCountTests(unittest.TestCase):
    def setUp(self):
        self.spool = Path(tempfile.mkdtemp())
        self.q = AgentQueue(Path(tempfile.mkdtemp()))
        self.api = FakeUnitsApi()
        self.eng = IntakeEngine(self.api, environ=ENV, spool_dir=self.spool, agents=self.q)
        self.client = FakeClient(lambda prompt, n: json.dumps(FIXTURE))
        self.runner = AgentRunner(self.q, self.client, concurrency=3, timeout_s=100, clock=Clock(), backoff=lambda a: 5.0, on_event=self._on_event)
        self.resumed = []

    def _on_event(self, kind, job):
        self.resumed += self.eng.handle_agent_event(kind, job)

    def drive(self):
        for _ in range(2):
            self.runner.tick()
        todo, self.resumed = self.resumed, []
        return [self.eng.process_unit(u) for u in todo]

    def upload(self, content="SK hynix 16GB DDR4-2400 SODIMM price:$30", n=2, mid="9100"):
        up = make_upload(self.spool, message_id=mid, content=content, images=[sharp_jpeg(i + 1) for i in range(n)])
        acc = self.eng.accept(up)
        for u in acc["units"]:
            self.eng.process_unit(u["unit_id"])
        return acc

    def board(self, uid):
        return {b["unit_id"]: b for b in self.eng.board()}[uid]

    def test_two_photos_of_two_identical_sticks_make_one_listing_with_qty_two(self):
        acc = self.upload()
        self.assertEqual(len(acc["units"]), 1, "no 'lot' word and two photos of one block: one unit")
        uid = acc["units"][0]["unit_id"]
        self.drive()
        row = self.api._find(uid)
        self.assertEqual(int(row["qty_on_hand"]), 2)
        self.assertEqual(effective_state(row), "drafted")
        self.assertEqual(len([r for r in self.api.rows.values() if r.get("source") == "discord"]), 1)
        b = self.board(uid)
        self.assertEqual(int(b["qty_on_hand"]), 2)
        self.assertIn("agent counted 2 x DDR4 SODIMM", b["qty_note"])
        self.assertFalse(row["specs_json"]["is_lot"] if isinstance(row.get("specs_json"), dict) else False)

    def test_operator_qty_override_beats_the_agent_count(self):
        acc = self.upload(content="SK hynix 16GB DDR4-2400 SODIMM price:$30 qty:3", mid="9101")
        self.drive()
        row = self.api._find(acc["units"][0]["unit_id"])
        self.assertEqual(int(row["qty_on_hand"]), 3)
        self.assertIsNone(self.board(acc["units"][0]["unit_id"])["qty_note"])

    def test_machine_is_never_multi_qty_even_if_the_agent_reports_a_count(self):
        reply = copy.deepcopy(FIXTURE)
        reply["items"][0].update(item_type="laptop", count=2, mpn="X1")
        self.client.reply = lambda p, n: json.dumps(reply)
        acc = self.upload(content="Dell Latitude laptop price:$200", mid="9102")
        self.drive()
        self.assertEqual(int(self.api._find(acc["units"][0]["unit_id"])["qty_on_hand"]), 1)

    def test_two_identical_sticks_in_one_photo_listed_twice_by_the_agent_become_one_unit_qty_two(self):
        a, b = copy.deepcopy(FIXTURE["items"][0]), copy.deepcopy(FIXTURE["items"][0])
        for it, box in ((a, [0, 0, 0.5, 1]), (b, [0.5, 0, 1, 1])):
            it.update(count=1, crop_box=box, photo_numbers=[1], count_note=None)
        reply = {**copy.deepcopy(FIXTURE), "photos": FIXTURE["photos"][:1], "items": [a, b]}
        self.client.reply = lambda p, n: json.dumps(reply)
        acc = self.upload(n=1, mid="9103")
        self.drive()
        rows = [r for r in self.api.rows.values() if r.get("source") == "discord"]
        self.assertEqual(len(rows), 1, [r.get("title") for r in rows])
        self.assertEqual(int(rows[0]["qty_on_hand"]), 2)

    def test_different_parts_in_one_photo_still_split_into_individual_listings(self):
        ssd = copy.deepcopy(FIXTURE["items"][0])
        ssd.update(label="ssd", item_type="ssd", mpn="MZ-V7E1T0", brand="Samsung", title="Samsung 970 EVO 1TB NVMe SSD", count=1, crop_box=[0.5, 0, 1, 1], photo_numbers=[1])
        ram = copy.deepcopy(FIXTURE["items"][0])
        ram.update(count=2, crop_box=[0, 0, 0.5, 1], photo_numbers=[1])
        reply = {**copy.deepcopy(FIXTURE), "photos": FIXTURE["photos"][:1], "items": [ram, ssd]}
        self.client.reply = lambda p, n: json.dumps(reply)
        self.upload(n=1, mid="9104")
        self.drive()
        rows = {r["title"]: int(r["qty_on_hand"]) for r in self.api.rows.values() if r.get("source") == "discord" and r.get("title")}
        self.assertEqual(rows.get("SK hynix 16GB DDR4-2400 SODIMM HMA82GS6CJR8N-UH"), 2, rows)
        self.assertEqual(rows.get("Samsung 970 EVO 1TB NVMe SSD"), 1, rows)


if __name__ == "__main__":
    unittest.main()
