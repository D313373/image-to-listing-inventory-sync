"""#agent-alerts plumbing (ops_alerts), eBay failure alerts, #orders-cs notices, and the sold sync. Offline."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ebay import envelope_core as core  # noqa: E402
from ebay import http_util, ops_alerts, sold_sync  # noqa: E402

ENV = {"DISCORD_CHANNEL_BEARER": "bearer-secret-value"}


class Recorder:
    def __init__(self, status=200, body="{}", statuses=None):
        self.calls = []
        self.status, self.body, self.statuses = status, body, list(statuses or [])

    def __call__(self, url, headers, body, timeout):
        self.calls.append((url, headers, json.loads(body)))
        return (self.statuses.pop(0) if self.statuses else self.status), self.body


class OpsAlertsTests(unittest.TestCase):
    def setUp(self):
        ops_alerts.reset_local_state()

    def test_posts_one_redacted_line_with_bearer(self):
        t = Recorder()
        out = ops_alerts.alert("Intake", "boom\nBearer abcdefghijklmnop token=zzz999 " + "a" * 40, environ=ENV, transport=t)
        self.assertTrue(out["sent"])
        url, headers, body = t.calls[0]
        self.assertEqual(url, "http://127.0.0.1:8787/v1/alert")
        self.assertEqual(headers["Authorization"], "Bearer bearer-secret-value")
        self.assertEqual(body["source"], "intake")
        for leak in ("abcdefghijklmnop", "zzz999", "a" * 40, "\n"):
            self.assertNotIn(leak, body["text"])

    def test_url_derived_from_notify_url_and_disabled_switch(self):
        t = Recorder()
        env = {**ENV, "DISCORD_GATEWAY_NOTIFY_URL": "http://10.0.0.5:9/v1/notify"}
        ops_alerts.alert("x", "a", environ=env, transport=t)
        self.assertEqual(t.calls[0][0], "http://10.0.0.5:9/v1/alert")
        self.assertEqual(ops_alerts.alert("x", "b", environ={**ENV, "OPS_ALERTS": "0"}, transport=t)["why"], "disabled")
        self.assertEqual(ops_alerts.alert("x", "c", environ={}, transport=t)["why"], "DISCORD_CHANNEL_BEARER unset")
        self.assertEqual(len(t.calls), 1)

    def test_local_dedupe_and_distinct_keys(self):
        t, clock = Recorder(), [0.0]
        now = lambda: clock[0]  # noqa: E731
        self.assertTrue(ops_alerts.alert("x", "same", key="k", environ=ENV, transport=t, now=now)["sent"])
        self.assertEqual(ops_alerts.alert("x", "same", key="k", environ=ENV, transport=t, now=now)["why"], "local_dedupe")
        self.assertTrue(ops_alerts.alert("x", "other", key="k2", environ=ENV, transport=t, now=now)["sent"])
        clock[0] = 500
        self.assertTrue(ops_alerts.alert("x", "same", key="k", environ=ENV, transport=t, now=now)["sent"])

    def test_old_gateway_404_falls_back_to_notify_channel(self):
        t = Recorder(statuses=[404, 200])
        out = ops_alerts.alert("units", "down", environ=ENV, transport=t)
        self.assertTrue(out["sent"])
        self.assertTrue(t.calls[1][0].endswith("/v1/notify"))
        self.assertEqual(t.calls[1][2]["channel_id"], "1000000000000000005")
        self.assertEqual(t.calls[1][2]["content"], "[units] down")

    def test_never_raises(self):
        def boom(*a):
            raise RuntimeError("socket exploded")

        out = ops_alerts.alert("x", "y", environ=ENV, transport=boom)
        self.assertFalse(out["sent"])
        self.assertIn("RuntimeError", out["why"])
        self.assertFalse(ops_alerts.alert("x", "z", environ=ENV, transport=Recorder(status=500))["sent"])

    def test_channel_post_routes_by_name_and_env_override(self):
        t = Recorder()
        ops_alerts.channel_post("orders-cs", "new order", environ=ENV, transport=t)
        self.assertEqual(t.calls[0][0], "http://127.0.0.1:8787/v1/notify")
        self.assertEqual(t.calls[0][2], {"channel_id": "1000000000000000004", "content": "new order"})
        ops_alerts.channel_post("orders-cs", "x2", environ={**ENV, "DISCORD_CHANNEL_ORDERS_CS": "777"}, transport=t)
        self.assertEqual(t.calls[1][2]["channel_id"], "777")
        self.assertEqual(ops_alerts.channel_post("orders-cs", "new order", environ=ENV, transport=t)["why"], "local_dedupe")

    def test_units_failure_hook_maps_kinds(self):
        t = Recorder()
        hook = ops_alerts.units_failure_hook("units-sync", environ=ENV, transport=t)
        hook("5xx", "PATCH", "/units/63", 503, "gone")
        hook("4025", "PATCH", "/units/64", 500, "json_valid")
        hook("network", "GET", "/units", 0, "refused")
        texts = [c[2]["text"] for c in t.calls]
        self.assertEqual(texts[0], "PATCH /units/{id} HTTP 503: gone")
        self.assertIn("json_valid 4025 not recoverable", texts[1])
        self.assertIn("unreachable", texts[2])

    def test_resolver_reports_5xx_unrecoverable_4025_and_network_but_not_recovered_4025(self):
        seen = []
        hook = lambda *a: seen.append(a[:4])  # noqa: E731

        def make(responses):
            it = iter(responses)

            def transport(method, path, body):
                r = next(it)
                if isinstance(r, Exception):
                    raise r
                return r

            return core.UnitResolver(transport, on_failure=hook)

        j4025 = (500, {"error": "SQLSTATE 4025 CONSTRAINT json_valid"})
        row = (200, {"id": 63, "title": "t", "specs": '{"a":1}'})
        r = make([(503, "down")])
        self.assertEqual(r.request("PATCH", "63", {"title": "x"})[0], 503)
        self.assertEqual(seen[-1], ("5xx", "PATCH", "/units/63", 503))
        seen.clear()
        r = make([j4025, row, (200, {"ok": True})])
        self.assertEqual(r.request("PATCH", "63", {"title": "x", "ebay_sync_meta": {"a": 1}})[0], 200)
        self.assertEqual(seen, [], "a json_valid 4025 that a rung recovers is not an outage")
        r = make([j4025, row, j4025, j4025, j4025, j4025, j4025, j4025])
        r.request("PATCH", "63", {"title": "x"})
        self.assertEqual(seen[-1][0], "4025")
        seen.clear()
        with self.assertRaises(OSError):
            make([OSError("refused")]).request("GET", "63")
        self.assertEqual(seen[0][0], "network")
        r = core.UnitResolver(lambda m, p, b: (503, "x"), on_failure=lambda *a: 1 / 0)
        self.assertEqual(r.request("GET", "63")[0], 503, "a broken hook never breaks the call")


class EbayFailureAlertTests(unittest.TestCase):
    def setUp(self):
        ops_alerts.reset_local_state()

    def run_alert(self, method, url, status, payload):
        with mock.patch.object(ops_alerts, "alert") as a:
            http_util.alert_failure(method, url, status, payload)
        return a.call_args

    def test_518_and_5xx_and_429_and_network_alert(self):
        c = self.run_alert("get", "https://api.ebay.com/sell/inventory/v1/offer?sku=1", 518, {"errors": [{"errorId": 2004, "message": "Internal error"}]})
        self.assertIn("HTTP 518 errorId 2004", c.args[1])
        self.assertIn("GET /sell/inventory/v1/offer", c.args[1])
        self.assertNotIn("sku=1", c.args[1])
        self.assertIn("HTTP 429", self.run_alert("post", "https://api.ebay.com/x/y", 429, {}).args[1])
        self.assertIn("unreachable", self.run_alert("get", "https://api.ebay.com/x/y", 0, {"raw": "timeout"}).args[1])

    def test_ordinary_client_errors_stay_quiet(self):
        for st in (200, 201, 204, 400, 404, 409):
            self.assertIsNone(self.run_alert("get", "https://api.ebay.com/x", st, {}), st)

    def test_buyer_question_notice_goes_to_orders_cs(self):
        from ebay import buyer_questions

        with mock.patch.object(ops_alerts, "channel_post") as p:
            buyer_questions._notify_orders_cs({"sender_id": "bob", "item_id": "123", "item_title": "Corsair RAM"}, "needs price check")
        ch, text = p.call_args.args
        self.assertEqual(ch, "orders-cs")
        self.assertIn("Buyer question needs you: bob on item 123 (Corsair RAM)", text)
        with mock.patch.object(ops_alerts, "channel_post", side_effect=RuntimeError("x")):
            buyer_questions._notify_orders_cs({}, "r")


class FakeUnits:
    def __init__(self, rows, fail=False):
        self.rows = [dict(r) for r in rows]
        self.patches = []
        self.creates = []
        self.fail = fail

    def iter_units(self):
        return iter(self.rows)

    def patch_unit(self, ref, body):
        self.patches.append((ref, dict(body)))
        if not self.fail:
            for row in self.rows:
                if str(row.get("id")) == str(ref) or str(row.get("unit_id")) == str(ref):
                    row.update(body)
                    break
        return (500, "boom") if self.fail else (200, {})

    def create_unit(self, body):
        self.creates.append(dict(body))
        if not self.fail:
            row = dict(body)
            row.setdefault("id", 900 + len(self.creates))
            self.rows.append(row)
        return (500, "boom") if self.fail else (200, {"ok": True})


def order(oid="O1", item="111", sku="SKU-1", qty=1, lid="L1", price="25.00"):
    return {"orderId": oid, "creationDate": "2026-12-09T10:00:00Z", "buyer": {"username": "bob"},
            "lineItems": [{"lineItemId": lid, "legacyItemId": item, "sku": sku, "title": "RAM kit", "quantity": qty, "lineItemCost": {"value": price}}]}


class SoldSyncTests(unittest.TestCase):
    def setUp(self):
        ops_alerts.reset_local_state()
        self.dir = Path(tempfile.mkdtemp())
        self.state = self.dir / "s.json"
        self.posts = []
        self.post = lambda ch, msg, **kw: self.posts.append((ch, msg))

    def run_sync(self, orders, units, **kw):
        return sold_sync.run_sold_sync(orders, units, state_path=self.state, environ={}, post=self.post, clock=lambda: "T", **kw)

    def test_dry_run_notifies_once_and_never_writes(self):
        units = FakeUnits([{"id": 63, "ebay_item_id": "111", "sku": "SKU-1", "qty_on_hand": 2, "status": "live"}])
        r = self.run_sync([order()], units)
        self.assertEqual((r["new_lines"], r["applied"], units.patches), (1, 0, []))
        self.assertEqual(self.posts[0][0], "orders-cs")
        self.assertIn("unit 63 (qty 2 -> 1) dry run", self.posts[0][1])
        self.run_sync([order()], units)
        self.assertEqual(len(self.posts), 1, "the same order line is announced once")

    def test_apply_decrements_marks_sold_at_zero_and_is_idempotent(self):
        units = FakeUnits([{"id": 63, "ebay_item_id": "111", "qty_on_hand": 1, "status": "live", "sold_price": ""}])
        r = self.run_sync([order()], units, apply=True)
        self.assertEqual(r["applied"], 1)
        ref, body = units.patches[0]
        self.assertEqual(ref, "63")
        self.assertEqual(body["qty_on_hand"], 0)
        self.assertEqual(body["status"], "sold")
        self.assertEqual(body["sold_price"], "25.00", "optional columns are written only when the row has them")
        self.assertNotIn("ebay_order_id", body)
        self.assertNotIn("ebay_sync_meta", body)
        self.run_sync([order()], units, apply=True)
        self.assertEqual(len(units.patches), 1, "a re-run never double counts")

    def test_dry_run_then_apply_applies_once(self):
        units = FakeUnits([{"id": 63, "ebay_item_id": "111", "qty_on_hand": 3, "status": "live"}])
        self.run_sync([order()], units)
        r = self.run_sync([order()], units, apply=True)
        self.assertEqual((r["applied"], units.patches[0][1]), (1, {"qty_on_hand": 2}))
        self.assertEqual(len(self.posts), 1)

    def test_sku_fallback_never_crosses_item_ids(self):
        units = FakeUnits([{"id": 63, "ebay_item_id": "999", "sku": "SKU-1", "qty_on_hand": 1}])
        r = self.run_sync([order(item="111", sku="SKU-1")], units, apply=True)
        self.assertEqual((r["unmatched"], units.patches), (1, []))
        self.assertIn("matches NO unit", self.posts[0][1])
        units2 = FakeUnits([{"id": 64, "ebay_item_id": "", "sku": "SKU-2", "qty_on_hand": 2}])
        r2 = self.run_sync([order(oid="O2", item="222", sku="SKU-2", lid="L2")], units2, apply=True)
        self.assertEqual(r2["applied"], 1)

    def test_partial_sale_creates_sold_child_and_decrements_parent_once(self):
        units = FakeUnits([{"id": 63, "ebay_item_id": "111", "sku": "SKU-1", "qty_on_hand": 5, "status": "live", "title": "RAM kit", "list_price": "25.00"}])
        partial_order = order(qty=2)
        partial_order["orderFulfillmentStatus"] = "NOT_STARTED"
        partial_order["orderPaymentStatus"] = "PAID"
        r = self.run_sync([partial_order], units, apply=True)
        self.assertEqual(r["applied"], 1)
        self.assertEqual(units.patches[0][1]["qty_on_hand"], 3)
        self.assertNotIn("status", units.patches[0][1])
        self.assertEqual(len(units.creates), 1)
        child = units.creates[0]
        self.assertEqual(child["qty_on_hand"], 2)
        self.assertEqual(child["status"], "sold:NOT_STARTED")
        self.assertEqual(child["source"], "ebay_order")
        self.assertEqual(child["source_item_id"], "O1:L1")
        self.assertNotIn("ebay_item_id", child)
        sale = child["source_payload"]["sale"]
        self.assertEqual(sale["buyer_username"], "bob")
        self.assertEqual(sale["order_fulfillment_status"], "NOT_STARTED")
        self.assertEqual(sale["order_payment_status"], "PAID")
        self.assertEqual(sale["parent_unit_id"], "63")
        r = self.run_sync([partial_order], units, apply=True)
        self.assertEqual((len(units.creates), len(units.patches)), (1, 1), "re-run does not split or decrement twice")

    def test_full_sale_marks_parent_sold_without_child(self):
        units = FakeUnits([{"id": 63, "ebay_item_id": "111", "qty_on_hand": 1, "status": "live", "source_payload": {"origin": "x"}}])
        o = order()
        o["orderFulfillmentStatus"] = "NOT_STARTED"
        r = self.run_sync([o], units, apply=True)
        self.assertEqual(r["applied"], 1)
        self.assertEqual(len(units.creates), 0)
        body = units.patches[0][1]
        self.assertEqual(body["qty_on_hand"], 0)
        self.assertEqual(body["status"], "sold:NOT_STARTED")
        self.assertEqual(body["source_payload"]["origin"], "x")
        self.assertEqual(body["source_payload"]["sale"]["order_fulfillment_status"], "NOT_STARTED")

    def test_applied_sale_refreshes_ebay_fulfillment_status(self):
        units = FakeUnits([{"id": 63, "ebay_item_id": "111", "sku": "SKU-1", "qty_on_hand": 5, "status": "live", "title": "RAM kit"}])
        first = order(qty=2)
        first["orderFulfillmentStatus"] = "NOT_STARTED"
        first["orderPaymentStatus"] = "PAID"
        r = self.run_sync([first], units, apply=True)
        self.assertEqual(r["applied"], 1)
        self.assertEqual(len(units.patches), 1)
        later = order(qty=2)
        later["orderFulfillmentStatus"] = "FULFILLED"
        later["orderPaymentStatus"] = "PAID"
        r = self.run_sync([later], units, apply=True)
        self.assertEqual((r["applied"], r["status_updates"]), (0, 1))
        self.assertEqual(len(units.patches), 2)
        payload = units.patches[1][1]["source_payload"]
        self.assertEqual(payload["sale"]["order_fulfillment_status"], "FULFILLED")
        self.assertEqual(units.patches[1][1]["status"], "sold:FULFILLED")
        r = self.run_sync([later], units, apply=True)
        self.assertEqual((r["status_updates"], len(units.patches)), (0, 2), "unchanged eBay status is idempotent")

    def test_patch_failure_alerts_and_retries_next_run(self):
        units = FakeUnits([{"id": 63, "ebay_item_id": "111", "qty_on_hand": 1}], fail=True)
        with mock.patch.object(ops_alerts, "alert") as a:
            r = self.run_sync([order()], units, apply=True)
        self.assertEqual((r["applied"], len(r["errors"])), (0, 1))
        self.assertEqual(a.call_args.args[0], "sold-sync")
        units.fail = False
        r = self.run_sync([order()], units, apply=True)
        self.assertEqual(r["applied"], 1)
        self.assertEqual(len(self.posts), 1, "notice is not repeated on the retry")


if __name__ == "__main__":
    unittest.main()
