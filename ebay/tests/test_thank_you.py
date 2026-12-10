import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ebay.sold_sync import run_sold_sync
from ebay.thank_you import send_thank_you_for_order


class FakeUnits:
    def __init__(self, rows):
        self.rows = rows
        self.patches = []

    def iter_units(self):
        return list(self.rows)

    def patch_unit(self, ref, body):
        self.patches.append((ref, body))
        for row in self.rows:
            if str(row.get("id")) == str(ref) or row.get("unit_id") == ref:
                row.update(body)
        return 200, {"ok": True}

    def create_unit(self, body):
        body = dict(body)
        body["id"] = 999
        self.rows.append(body)
        return 200, body


class ThankYouTests(unittest.TestCase):
    def temp_path(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name) / "thank-you.json"

    def test_paid_order_sends_once(self):
        path = self.temp_path()
        sent = []
        result = send_thank_you_for_order(
            order_id="O1",
            item_id="I1",
            buyer_username="buyer1",
            unit_id="U1",
            payment_status="PAID",
            state_path=path,
            environ={"EBAY_THANK_YOU_ENABLED": "1"},
            sender=lambda **kw: sent.append(kw) or {"ok": True},
            token_fn=lambda: "token",
            clock=lambda: "2026-12-10T00:00:00Z",
        )
        self.assertTrue(result["ok"])
        self.assertEqual(sent[0]["recipient_id"], "buyer1")
        self.assertIn("Thank you for buying from S-Mart", sent[0]["body"])
        self.assertIn("O1", json.loads(path.read_text(encoding="utf-8"))["orders"])

        again = send_thank_you_for_order(
            order_id="O1",
            item_id="I1",
            buyer_username="buyer1",
            payment_status="PAID",
            state_path=path,
            environ={"EBAY_THANK_YOU_ENABLED": "1"},
            sender=lambda **kw: sent.append(kw) or {"ok": True},
            token_fn=lambda: "token",
        )
        self.assertEqual(again["skipped"], "already_sent")
        self.assertEqual(len(sent), 1)

    def test_pending_payment_and_failed_send_do_not_mark_state(self):
        path = self.temp_path()
        pending = send_thank_you_for_order(
            order_id="O1",
            item_id="I1",
            buyer_username="buyer1",
            payment_status="PENDING",
            state_path=path,
            environ={"EBAY_THANK_YOU_ENABLED": "1"},
            sender=lambda **kw: {"ok": True},
            token_fn=lambda: "token",
        )
        self.assertEqual(pending["skipped"], "payment_not_complete")
        self.assertFalse(path.exists())

        failed = send_thank_you_for_order(
            order_id="O1",
            item_id="I1",
            buyer_username="buyer1",
            payment_status="PAID",
            state_path=path,
            environ={"EBAY_THANK_YOU_ENABLED": "1"},
            sender=lambda **kw: {"ok": False, "error": "ebay down"},
            token_fn=lambda: "token",
        )
        self.assertFalse(failed["ok"])
        self.assertFalse(path.exists())

    def test_sold_sync_hooks_paid_applied_order(self):
        state_path = self.temp_path().with_name("sold-state.json")
        ty_path = self.temp_path().with_name("thank-you-state.json")
        units = FakeUnits([{
            "id": 17,
            "unit_id": "U17",
            "sku": "SKU17",
            "ebay_item_id": "ITEM1",
            "status": "active",
            "qty_on_hand": 1,
            "list_price": "10.00",
            "source_payload": {},
        }])
        order = {
            "orderId": "O1",
            "creationDate": "2026-12-10T00:00:00Z",
            "orderPaymentStatus": "PAID",
            "orderFulfillmentStatus": "NOT_STARTED",
            "buyer": {"username": "buyer1"},
            "lineItems": [{
                "lineItemId": "L1",
                "legacyItemId": "ITEM1",
                "sku": "SKU17",
                "quantity": 1,
                "title": "RAM stick",
                "lineItemCost": {"value": "9.50", "currency": "USD"},
            }],
        }
        notices = []
        with patch("ebay.thank_you.send_thank_you_for_order", return_value={"ok": True, "order_id": "O1"}) as send:
            report = run_sold_sync(
                [order],
                units,
                state_path=state_path,
                apply=True,
                notify=False,
                environ={
                    "EBAY_THANK_YOU_ENABLED": "1",
                    "EBAY_THANK_YOU_STATE": str(ty_path),
                },
                post=lambda channel, content, **kw: notices.append((channel, content)),
            )
        self.assertEqual(report["applied"], 1)
        self.assertEqual(report["thank_you"], [{"order_id": "O1", "item_id": "ITEM1"}])
        self.assertEqual(send.call_count, 1)
        self.assertIn("Thank-you message sent", notices[0][1])


if __name__ == "__main__":
    unittest.main()
