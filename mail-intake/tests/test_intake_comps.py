"""Intake never invents package data; the price comes from eBay comps (noted on the draft) or stays empty with ONE missing line."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_vl  # noqa: E402
import intake_comps  # noqa: E402
import vl_crop  # noqa: E402
from discord_intake import FLAG_FIELDS, IntakeEngine, effective_state, intake_meta  # noqa: E402
from intake_helpers import ENV, FakeUnitsApi, FakeVl, make_upload, sharp_jpeg  # noqa: E402
from intake_state import MetaStore, SidecarApi  # noqa: E402
from live_units_server import LiveUnitsServer  # noqa: E402
from test_agent_vl import item, result  # noqa: E402
from units_api import UnitsApi  # noqa: E402

LISTINGS = [
    {"title": "Crucial 16GB DDR4 SODIMM", "price": 31.0, "url": "https://ebay.test/1"},
    {"title": "Crucial 16GB DDR4-3200 laptop RAM", "price": 24.5, "url": "https://ebay.test/2"},
    {"title": "16GB DDR4 SODIMM Crucial", "price": 40.0, "url": "https://ebay.test/3"},
]


class CompsUnit(unittest.TestCase):
    def test_price_is_cheapest_minus_undercut_with_the_comps_kept(self):
        got, why = intake_comps.comps_price("Crucial 16GB DDR4", item_type="ram", environ={}, search=lambda q, e: LISTINGS)
        self.assertEqual(why, "ok")
        self.assertEqual((got["price"], got["n"], got["cheapest"]), (21.5, 3, 24.5))
        self.assertEqual([x["price"] for x in got["listings"]], [24.5, 31.0, 40.0])
        note = intake_comps.note_for(got)
        self.assertIn("3 listings", note)
        self.assertIn("$21.50", note)

    def test_every_failure_is_a_clean_none(self):
        boom = lambda q, e: (_ for _ in ()).throw(RuntimeError("HTTP 500"))
        for search, needle in ((boom, "comps failed"), (lambda q, e: [], "no comparable"), (lambda q, e: [{"price": 0}], "no comparable")):
            got, why = intake_comps.comps_price("x y", environ={}, search=search)
            self.assertIsNone(got)
            self.assertIn(needle, why)
        self.assertIsNone(intake_comps.comps_price("", environ={}, search=lambda q, e: LISTINGS)[0])

    def test_ram_comps_reject_wrong_capacity_rank_part_and_kits(self):
        query = "SK hynix 16GB DDR4-2400 SODIMM 2Rx8 HMA82GS6AFR8N-UH"
        listings = [
            {"title": "SK Hynix 8Gb DDR4 1Rx8 PC4-2400T Laptop SODIMM Memory RAM HMA81GS6AFR8N-UH", "price": 22.99},
            {"title": "SK Hynix 8GB (1x8GB) 1Rx8 2666MHz PC4-2666V Laptop Memory RAM HMA81GS6JJR8N-VK", "price": 25.0},
            {"title": "SK Hynix 16GB (2x8GB) DDR4 2400MHz HMA81GS6AFR8N-UH 1Rx8 Laptop RAM Tested", "price": 49.98},
            {"title": "SK Hynix HMA82GS6AFR8N-UH 16GB 2Rx8 DDR4 PC4-2400T-SE1-11 Laptop RAM SODIMM", "price": 52.0},
        ]
        got, why = intake_comps.comps_price(query, item_type="component", environ={}, search=lambda q, e: listings)
        self.assertEqual(why, "ok")
        self.assertEqual(got["price"], 49.0)
        self.assertEqual(got["n"], 1)
        self.assertEqual(got["ignored"], 3)
        self.assertIn("spec mismatch", intake_comps.note_for(got))

    def test_enabled_needs_credentials_and_can_be_switched_off(self):
        self.assertFalse(intake_comps.enabled({}))
        creds = {"EBAY_CLIENT_ID": "i", "EBAY_CLIENT_SECRET": "s"}
        self.assertTrue(intake_comps.enabled(creds))
        self.assertFalse(intake_comps.enabled({**creds, "INTAKE_PRICE_COMPS": "0"}))


class Calls:
    def __init__(self, result=None, why="ok"):
        self.result, self.why, self.calls = result, why, []

    def __call__(self, query, **kw):
        self.calls.append((query, kw))
        return (dict(self.result, query=query) if self.result else None), self.why


def ok_comps():
    return intake_comps.comps_price("t", item_type="ram", environ={}, search=lambda q, e: LISTINGS)[0]


class EnginePricing(unittest.TestCase):
    def build(self, comps):
        self.spool = Path(tempfile.mkdtemp())
        self.api = FakeUnitsApi()
        self.eng = IntakeEngine(self.api, FakeVl(), environ=ENV, spool_dir=self.spool, comps_fn=comps)

    def upload(self, content):
        acc = self.eng.accept(make_upload(self.spool, message_id="9500", content=content, images=[sharp_jpeg(1)]))
        uid = acc["units"][0]["unit_id"]
        return uid, self.eng.process_unit(uid)

    def board(self, uid):
        return {b["unit_id"]: b for b in self.eng.board()}[uid]

    def test_no_user_price_uses_comps_and_notes_them(self):
        c = Calls(ok_comps())
        self.build(c)
        uid, res = self.upload("Crucial 16GB")
        row = self.api._find(uid)
        self.assertEqual(float(row["list_price"]), 21.5)
        self.assertEqual(c.calls[0][0], "Crucial 16GB DDR4-3200 SODIMM CT16G4SFRA32A")
        self.assertEqual(c.calls[0][1]["condition"], "NEW_OTHER")
        b = self.board(uid)
        self.assertIn("eBay active comps", b["price_note"])
        self.assertNotIn("list_price", b["missing"])
        self.assertEqual(effective_state(row), "drafted")
        self.assertEqual(intake_meta(row)["price_comps"]["n"], 3)
        self.assertIn("comps", res.steps)

    def test_user_price_wins_and_comps_are_not_called(self):
        c = Calls(ok_comps())
        self.build(c)
        uid, _ = self.upload("Crucial 16GB price:$55")
        self.assertEqual(float(self.api._find(uid)["list_price"]), 55.0)
        self.assertEqual(c.calls, [])
        self.assertIsNone(self.board(uid)["price_note"])

    def test_comps_failure_leaves_price_empty_and_the_draft_asks_for_a_price(self):
        c = Calls(None, "eBay comps failed: RuntimeError: HTTP 500")
        self.build(c)
        uid, res = self.upload("Crucial 16GB")
        row = self.api._find(uid)
        self.assertFalse(row.get("list_price"))
        self.assertEqual(effective_state(row), "needs_attention")
        self.assertTrue(any("draft needs a price" in m for m in res.messages))
        b = self.board(uid)
        self.assertEqual(b["missing"], ["list_price"])
        self.assertIsNone(b["price_note"])
        self.assertTrue(any("no eBay comps price" in m for m in res.messages))

    def test_reprocessing_reuses_the_stored_comps(self):
        c = Calls(ok_comps())
        self.build(c)
        uid, _ = self.upload("Crucial 16GB")
        self.eng.process_unit(uid)
        self.assertEqual(len(c.calls), 1)
        self.assertEqual(float(self.api._find(uid)["list_price"]), 21.5)

    def test_a_later_manual_price_replaces_the_comps_note(self):
        from intake_grammar import parse_edit_text

        self.build(Calls(ok_comps()))
        uid, _ = self.upload("Crucial 16GB")
        self.eng.apply_edit(uid, parse_edit_text("price:$30"), by="U1")
        self.assertEqual(float(self.api._find(uid)["list_price"]), 30.0)

    def test_engine_defaults_to_no_comps_without_ebay_credentials(self):
        self.assertIsNone(IntakeEngine(FakeUnitsApi(), FakeVl(), environ=ENV).price_comps)
        creds = {**ENV, "EBAY_CLIENT_ID": "i", "EBAY_CLIENT_SECRET": "s"}
        self.assertIsNotNone(IntakeEngine(FakeUnitsApi(), FakeVl(), environ=creds).price_comps)

    def test_flagged_fields_exclude_package_and_policies(self):
        self.assertEqual(set(FLAG_FIELDS), {"title", "list_price", "category_id", "condition_id"})


class AgentContract(unittest.TestCase):
    def prompt(self):
        return agent_vl.build_prompt({"n_photos": 1, "files": [1], "context_text": "", "item_type": "ram"})

    def test_prompt_requires_condition_and_forbids_estimating_package_or_price(self):
        p = self.prompt()
        self.assertIn("condition_id and condition_description are REQUIRED", p)
        self.assertIn("NEVER estimate package weight or dimensions", p)
        self.assertIn("Do not suggest a price", p)
        self.assertNotIn("suggested_price", p)

    def test_describe_prompt_keeps_the_same_rules(self):
        self.assertIn("never estimate it", vl_crop._DESCRIBE_SYSTEM)
        self.assertIn("never null", vl_crop._DESCRIBE_SYSTEM)

    def test_agent_result_must_judge_condition_but_package_may_be_null(self):
        out = agent_vl.validate_result(result(items=[item(package=None)]), n_photos=1)
        self.assertIsNone(out["items"][0]["package"])
        with self.assertRaises(agent_vl.SchemaError) as cm:
            agent_vl.validate_result(result(items=[item(condition_id=None, condition_description=None)]), n_photos=1)
        self.assertIn("condition_id", str(cm.exception))


class NoEditableFields(unittest.TestCase):
    def test_400_no_editable_fields_is_a_successful_no_op(self):
        srv = LiveUnitsServer(no_editable_fields=True)
        api = UnitsApi("https://api.test/v1", "t", http=srv.http, multipart=srv.multipart, fetch=srv.fetch, sleep=lambda s: None, log=lambda m: None)
        row = srv.seed(source="discord", source_item_id="discord-1-item-1", title="t")
        out = api.patch_unit(str(row["id"]), {"photo_count": 1})
        self.assertTrue(out["ok"])
        self.assertEqual(out["noop"], "no_editable_fields")
        out = api.patch_unit("discord-1-item-1", {"photo_count": 1})
        self.assertTrue(out["ok"])

    def test_other_400s_still_raise(self):
        from units_api import ApiError

        srv = LiveUnitsServer()
        api = UnitsApi("https://api.test/v1", "t", http=srv.http, multipart=srv.multipart, fetch=srv.fetch, sleep=lambda s: None, log=lambda m: None)
        with self.assertRaises(ApiError):
            api.patch_unit("999999", {"title": "x"})

    def test_pipeline_does_not_fail_when_every_patch_is_a_no_op(self):
        srv = LiveUnitsServer(drop_cols=("unit_id", "sku", "config_key"))
        api = UnitsApi("https://api.test/v1", "t", http=srv.http, multipart=srv.multipart, fetch=srv.fetch, sleep=lambda s: None, log=lambda m: None)
        spool = Path(tempfile.mkdtemp())
        eng = IntakeEngine(SidecarApi(api, MetaStore(Path(tempfile.mkdtemp())), log=lambda m: None), FakeVl(), environ=ENV, spool_dir=spool)
        acc = eng.accept(make_upload(spool, message_id="9600", content="price:$20", images=[sharp_jpeg(1)]))
        srv.no_editable_fields = True
        res = eng.process_unit(acc["units"][0]["unit_id"])
        self.assertTrue(res.ok, (res.error, res.steps))
        # No-op patches mean no title was stored, so the only open item is the required name.
        self.assertTrue(res.state == "drafted" or res.messages == ["draft needs a name"], (res.state, res.messages))


if __name__ == "__main__":
    unittest.main()
