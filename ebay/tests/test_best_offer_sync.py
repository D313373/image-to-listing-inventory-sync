import json
import tempfile
import unittest
from pathlib import Path

from ebay.best_offer_sync import active_offer_targets, process_best_offers


class BestOfferSyncTests(unittest.TestCase):
    def row(self, **over):
        row = {
            "id": 17,
            "unit_id": "U17",
            "ebay_item_id": "ITEM1",
            "status": "active",
            "qty_on_hand": 2,
            "list_price": "10.00",
            "title": "RAM stick",
        }
        row.update(over)
        return row

    def test_targets_use_live_db_units_only(self):
        rows = [
            self.row(),
            self.row(id=18, ebay_item_id="ITEM1"),
            self.row(id=19, ebay_item_id="ITEM2", status="sold:NOT_STARTED"),
            self.row(id=20, ebay_item_id="ITEM3", qty_on_hand=0),
            self.row(id=21, ebay_item_id="ITEM4", list_price=""),
        ]
        targets = active_offer_targets(rows)
        self.assertEqual([t["item_id"] for t in targets], ["ITEM1"])
        self.assertEqual(targets[0]["unit_ref"], "17")

    def process(self, price, *, state=None, apply=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "state.json"
        if state is not None:
            path.write_text(json.dumps(state), encoding="utf-8")
        offers = [{
            "best_offer_id": "BO1",
            "price": f"{price:.2f}",
            "quantity": "1",
            "status": "Active",
            "buyer": "buyer1",
        }]
        sent = []
        notices = []

        def responder(**kw):
            sent.append(kw)
            return {"ok": True}

        report = process_best_offers(
            [self.row()],
            token="token",
            state_path=path,
            apply=apply,
            environ={"EBAY_BEST_OFFER_ENABLED": "1", "EBAY_BEST_OFFER_APPLY": "1"},
            post=lambda channel, content, **kw: notices.append((channel, content)),
            offers_for_item=lambda item_id, **kw: offers,
            responder=responder,
            pause=0,
        )
        saved = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {"offers": {}}
        return report, sent, notices, saved

    def test_mid_band_first_offer_counters_once_then_unchanged_skips(self):
        report, sent, notices, saved = self.process(8.95)
        self.assertEqual(sent[0]["action"], "Counter")
        self.assertEqual(sent[0]["counter_price"], 9.00)
        self.assertEqual(saved["offers"]["BO1"]["rounds"], 1)
        self.assertIn("countered at $9.00", notices[0][1])

        report2, sent2, _, saved2 = self.process(8.95, state=saved)
        self.assertEqual(report2["unchanged"], 1)
        self.assertEqual(sent2, [])
        self.assertEqual(saved2["offers"]["BO1"]["rounds"], 1)

    def test_changed_second_offer_gets_final_floor_counter(self):
        first_report, first_sent, _, saved = self.process(8.95)
        self.assertEqual(first_sent[0]["counter_price"], 9.00)
        report, sent, _, saved2 = self.process(8.60, state=saved)
        self.assertEqual(sent[0]["action"], "Counter")
        self.assertEqual(sent[0]["counter_price"], 8.50)
        self.assertEqual(saved2["offers"]["BO1"]["rounds"], 2)

    def test_floor_offer_after_final_counter_accepts_and_never_repeats(self):
        _, first_sent, _, saved = self.process(8.95)
        self.assertEqual(first_sent[0]["counter_price"], 9.00)
        _, second_sent, _, saved = self.process(8.60, state=saved)
        self.assertEqual(second_sent[0]["counter_price"], 8.50)
        report, sent, _, saved = self.process(8.50, state=saved)
        self.assertEqual(sent[0]["action"], "Accept")
        report2, sent2, _, _ = self.process(8.50, state=saved)
        self.assertEqual(report2["terminal_skipped"], 1)
        self.assertEqual(sent2, [])

    def test_below_floor_declines(self):
        _, sent, _, saved = self.process(8.40)
        self.assertEqual(sent[0]["action"], "Decline")
        self.assertEqual(saved["offers"]["BO1"]["last_action"], "Decline")

    def test_apply_gate_blocks_ebay_write(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "state.json"
        called = []
        report = process_best_offers(
            [self.row()],
            token="token",
            state_path=path,
            apply=True,
            environ={"EBAY_BEST_OFFER_ENABLED": "1"},
            offers_for_item=lambda item_id, **kw: [{"best_offer_id": "BO1", "price": "9.00", "quantity": "1", "status": "Active"}],
            responder=lambda **kw: called.append(kw) or {"ok": True},
            pause=0,
        )
        self.assertEqual(report["skipped"], "EBAY_BEST_OFFER_APPLY disabled")
        self.assertEqual(called, [])
        self.assertFalse(path.exists())



    def test_seller_wide_offers_use_one_call_for_all_listings(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        calls = []

        def seller_offers(**kw):
            calls.append(kw)
            return {"ITEM1": [{"best_offer_id": "BO9", "price": "9.80", "quantity": "1", "status": "Active"}]}

        def per_item(item_id, **kw):
            raise AssertionError("per-item GetBestOffers must not be called")

        report = process_best_offers(
            [self.row(), self.row(id=18, unit_id="U18", ebay_item_id="ITEM2")],
            token="token",
            state_path=Path(tmp.name) / "state.json",
            apply=True,
            environ={"EBAY_BEST_OFFER_ENABLED": "1", "EBAY_BEST_OFFER_APPLY": "1"},
            post=lambda *a, **kw: None,
            offers_for_item=per_item,
            seller_offers=seller_offers,
            responder=lambda **kw: {"ok": True},
            pause=0,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(report["listings_checked"], 2)
        self.assertEqual(report["offers_seen"], 1)
        self.assertEqual(report["actions"][0]["action"], "Accept")

    def test_seller_wide_failure_stops_without_per_item_calls(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        def seller_offers(**kw):
            raise RuntimeError("GetBestOffers HTTP 200: 518: Call usage limit has been reached.")

        report = process_best_offers(
            [self.row()],
            token="token",
            state_path=Path(tmp.name) / "state.json",
            environ={"EBAY_BEST_OFFER_ENABLED": "1"},
            post=lambda *a, **kw: None,
            offers_for_item=lambda item_id, **kw: (_ for _ in ()).throw(AssertionError("no per-item call")),
            seller_offers=seller_offers,
            pause=0,
        )
        self.assertEqual(len(report["errors"]), 1)
        self.assertIn("518", report["errors"][0]["error"])


class SellerBestOffersParseTests(unittest.TestCase):
    def test_groups_offers_by_item_id(self):
        from unittest import mock
        import xml.etree.ElementTree as ET
        from ebay import trading

        xml = (
            '<GetBestOffersResponse xmlns="urn:ebay:apis:eBLBaseComponents"><Ack>Success</Ack>'
            '<ItemBestOffersArray><ItemBestOffers><BestOfferArray>'
            '<BestOffer><BestOfferID>B1</BestOfferID><Price currencyID="USD">8.00</Price>'
            '<Buyer><UserID>bob</UserID></Buyer><Quantity>1</Quantity><Status>Pending</Status></BestOffer>'
            '</BestOfferArray><Item><ItemID>111</ItemID></Item></ItemBestOffers>'
            '<ItemBestOffers><BestOfferArray>'
            '<BestOffer><BestOfferID>B2</BestOfferID><Price currencyID="USD">5.00</Price><Status>Pending</Status></BestOffer>'
            '</BestOfferArray><Item><ItemID>222</ItemID></Item></ItemBestOffers></ItemBestOffersArray>'
            '<PaginationResult><TotalNumberOfPages>1</TotalNumberOfPages></PaginationResult>'
            '</GetBestOffersResponse>'
        )
        with mock.patch.object(trading, "trading_call", return_value=(200, ET.fromstring(xml), xml)) as call:
            got = trading.get_seller_best_offers(token="t")
        self.assertEqual(call.call_count, 1)
        self.assertNotIn("<ItemID>", call.call_args[0][1])
        self.assertEqual(sorted(got), ["111", "222"])
        self.assertEqual(got["111"][0]["buyer"], "bob")
        self.assertEqual(got["111"][0]["price"], "8.00")
        self.assertEqual(got["222"][0]["item_id"], "222")

if __name__ == "__main__":
    unittest.main()
