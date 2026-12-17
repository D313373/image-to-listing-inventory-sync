import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from ebay import buyer_cs

ENV = {"SHIPPING_EXCLUDED_COUNTRIES": "Turkey, Kazakhstan, Kyrgyzstan, Uzbekistan"}
ROWS = [{"id": "61", "ebay_item_id": "111", "title": "SK hynix 16GB DDR4 SODIMM", "list_price": "50.00", "qty_on_hand": 2}]


class FakeDevin:
    def __init__(self, outputs):
        self.outputs = outputs
        self.prompts = []
        self.archived = []

    def create(self, prompt, title, env):
        self.prompts.append(prompt)
        return f"devin-{len(self.prompts)}"

    def result(self, sid):
        out = self.outputs.get(sid)
        return ("done", out) if out else ("running", None)

    def archive(self, sid):
        self.archived.append(sid)


def msg(mid, body, item="111", buyer="buyer1"):
    return {"message_id": mid, "sender_id": buyer, "body": body, "item_id": item, "title": "t"}


class BuyerCsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "cs.json"
        self.outbox = Path(self.tmp.name) / "outbox"
        self.replies = []
        self.posts = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_cs(self, messages, devin, apply=True):
        return buyer_cs.process(
            rows=ROWS, fetch_messages=lambda: messages,
            reply=lambda **kw: (self.replies.append(kw), {"ok": True})[1],
            devin=devin, state_path=self.state, outbox=self.outbox, apply=apply, env=ENV,
            post=lambda ch, text, environ=None: self.posts.append((ch, text)), sleep=lambda s: None, wait_sec=0,
            now=lambda: datetime(2026, 12, 15, tzinfo=timezone.utc),
        )

    def test_offer_amount(self):
        self.assertEqual(buyer_cs.offer_amount("would you take $40 for it?"), 40.0)
        self.assertIsNone(buyer_cs.offer_amount("is this the 16GB or 32GB version?"))
        self.assertIsNone(buyer_cs.offer_amount("$40 or $45?"))

    def test_routine_question_auto_replied_once(self):
        d = FakeDevin({"devin-1": {"category": "routine", "send": True, "reply": "Yes, it's DDR4-2400. Thanks, S-Mart", "reason": "spec"}})
        r = self.run_cs([msg("m1", "Is this DDR4-2400?")], d)
        self.assertEqual(r["auto_replied"], ["m1"])
        self.assertEqual(self.replies[0]["parent_message_id"], "m1")
        self.assertEqual(self.replies[0]["recipient_id"], "buyer1")
        self.assertIn("SK hynix", d.prompts[0])
        self.assertIn("Turkey, Kazakhstan", d.prompts[0])
        self.assertIn("freight forwarders", d.prompts[0])
        self.assertEqual(d.archived, ["devin-1"])
        r = self.run_cs([msg("m1", "Is this DDR4-2400?")], d)
        self.assertEqual(len(self.replies), 1, "never answered twice")
        self.assertEqual(r["new"], 0)

    def test_haggle_decision_computed_and_counter_recorded(self):
        d = FakeDevin({"devin-1": {"category": "haggle", "send": True, "reply": "Could do $45. Thanks, S-Mart", "reason": "counter"}})
        self.run_cs([msg("m2", "Would you take $44?")], d)
        self.assertIn("counter at $45.00", d.prompts[0])
        self.assertEqual(json.loads(self.state.read_text())["haggle"]["111:buyer1"], 1)
        d2 = FakeDevin({"devin-1": {"category": "haggle", "send": True, "reply": "ok", "reason": "x"}})
        self.run_cs([msg("m3", "I can do $49")], d2)
        self.assertIn("accept $49.00", d2.prompts[0])

    def test_refund_goes_to_approvals_then_staff_send(self):
        d = FakeDevin({"devin-1": {"category": "return_refund", "send": False, "reply": "Sorry to hear that; we'll check. Thanks, S-Mart", "reason": "refund"}})
        r = self.run_cs([msg("m4", "It arrived broken, I want a refund")], d)
        self.assertEqual(r["needs_approval"], ["m4"])
        self.assertEqual(self.replies, [])
        self.assertEqual(self.posts[-1][0], "approvals")
        self.assertIn('send m4', self.posts[-1][1])
        self.outbox.mkdir()
        (self.outbox / "a.json").write_text(json.dumps({"messageId": "m4", "approvedBy": "dev"}))
        r = self.run_cs([], d)
        self.assertEqual(r["staff_sent"], ["m4"])
        self.assertIn("we'll check", self.replies[0]["body"])
        self.assertFalse(list(self.outbox.glob("*.json")))
        state = json.loads(self.state.read_text())
        self.assertEqual(state["messages"]["m4"]["status"], "sent_by_staff")

    def test_staff_custom_wording_and_unknown_ids_dropped(self):
        d = FakeDevin({"devin-1": {"category": "cancellation", "send": False, "reply": "draft", "reason": "x"}})
        self.run_cs([msg("m5", "please cancel")], d)
        self.outbox.mkdir()
        (self.outbox / "a.json").write_text(json.dumps({"messageId": "m5", "body": "Cancelled, refund issued by eBay."}))
        (self.outbox / "b.json").write_text(json.dumps({"messageId": "nope", "body": "x"}))
        self.run_cs([], d)
        self.assertEqual([x["body"] for x in self.replies], ["Cancelled, refund issued by eBay."])
        self.assertFalse(list(self.outbox.glob("*.json")))

    def test_send_false_routine_needs_approval(self):
        d = FakeDevin({"devin-1": {"category": "routine", "send": False, "reply": "x", "reason": "unsure"}})
        r = self.run_cs([msg("m6", "q")], d)
        self.assertEqual(r["needs_approval"], ["m6"])

    def test_dry_run_starts_nothing(self):
        d = FakeDevin({})
        r = self.run_cs([msg("m7", "q")], d, apply=False)
        self.assertEqual(r["would_start"], ["m7"])
        self.assertEqual(d.prompts, [])


if __name__ == "__main__":
    unittest.main()
