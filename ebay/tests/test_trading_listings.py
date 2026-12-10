"""Trading GetSellerList parsing and direct-listing import into units."""

from __future__ import annotations

import datetime as dt
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[1]))
sys.path.insert(0, str(HERE.parent))

from ebay import trading  # noqa: E402
from ebay import units_sync as us  # noqa: E402
from test_unit_matching import FakeEbay, FakeUnits  # noqa: E402

NS = "urn:ebay:apis:eBLBaseComponents"


def item_xml(*, item_id="100000000001", status="Active", qty="2", sold="1", sku="") -> str:
    sku_xml = f"<SKU>{sku}</SKU>" if sku else ""
    return f"""<Item xmlns="{NS}">
      <ItemID>{item_id}</ItemID>{sku_xml}
      <Title>Samsung 16GB DDR5 SODIMM Kit</Title>
      <Description>Plain text description</Description>
      <Currency>USD</Currency>
      <Quantity>{qty}</Quantity>
      <PrimaryCategory><CategoryID>170083</CategoryID><CategoryName>Memory (RAM)</CategoryName></PrimaryCategory>
      <ConditionID>3000</ConditionID><ConditionDisplayName>Pre-Owned</ConditionDisplayName>
      <ListingType>FixedPriceItem</ListingType><ListingDuration>GTC</ListingDuration>
      <ListingDetails><StartTime>2026-08-18T21:38:34.000Z</StartTime><EndTime>2026-09-20T08:38:22.000Z</EndTime><ViewItemURL>https://www.ebay.com/itm/{item_id}</ViewItemURL></ListingDetails>
      <SellingStatus><CurrentPrice currencyID="USD">86.99</CurrentPrice><QuantitySold>{sold}</QuantitySold><ListingStatus>{status}</ListingStatus></SellingStatus>
      <ItemSpecifics><NameValueList><Name>Brand</Name><Value>Samsung</Value></NameValueList><NameValueList><Name>Capacity</Name><Value>16 GB</Value><Value>2 x 8 GB</Value></NameValueList></ItemSpecifics>
      <PictureDetails><PictureURL>https://img.example/1.jpg</PictureURL><GalleryURL>https://img.example/gallery.jpg</GalleryURL></PictureDetails>
      <HighBidder><UserID>buyer-pii-must-not-be-stored</UserID></HighBidder>
    </Item>"""


def listing(item_id="100000000001", sku=""):
    return trading.parse_seller_list_item(ET.fromstring(item_xml(item_id=item_id, sku=sku)))


class TradingParseTest(unittest.TestCase):
    def test_parse_seller_list_item_extracts_sanitized_listing_fields(self):
        got = listing()
        self.assertEqual(got["item_id"], "100000000001")
        self.assertEqual(got["title"], "Samsung 16GB DDR5 SODIMM Kit")
        self.assertEqual((got["price"], got["currency"]), (86.99, "USD"))
        self.assertEqual((got["quantity"], got["quantity_sold"], got["qty_available"]), (2, 1, 1))
        self.assertTrue(got["active"])
        self.assertEqual(got["category_id"], "170083")
        self.assertEqual(got["item_specifics"]["Capacity"], ["16 GB", "2 x 8 GB"])
        self.assertEqual(got["image_urls"], ["https://img.example/1.jpg", "https://img.example/gallery.jpg"])
        self.assertNotIn("buyer-pii", str(got))

    def test_completed_or_sold_out_is_not_active(self):
        got = trading.parse_seller_list_item(ET.fromstring(item_xml(status="Completed", qty="1", sold="1")))
        self.assertFalse(got["active"])
        self.assertEqual(got["qty_available"], 0)


class TradingImportTest(unittest.TestCase):
    def run_sync(self, rows, listings, **kw):
        self.units = FakeUnits(rows)
        self.fake = FakeEbay(items=[], offers={})
        kw.setdefault("import_trading", True)
        kw.setdefault("trading_listings", listings)
        return us.run_sync(self.units.api(), self.fake.reader(), now="2026-12-10T00:00:00Z", **kw)

    def test_unit_body_uses_item_id_identity_and_listing_fields(self):
        body = us.trading_unit_body(listing(), now="2026-12-10T00:00:00Z")
        self.assertEqual(body["unit_id"], "EBAY100000000001")
        self.assertEqual(body["source_item_id"], "100000000001")
        self.assertEqual(body["ebay_item_id"], "100000000001")
        self.assertEqual(body["status"], "active")
        self.assertEqual((body["qty_on_hand"], body["list_price"], body["price_minor"]), (1, "86.99", 8699))
        self.assertEqual(body["condition_normalized"], "used")
        self.assertEqual(body["description_html"], "<p>Plain text description</p>")
        self.assertEqual(body["ebay_offer_listing"]["trading_listing"]["item_id"], "100000000001")
        self.assertNotIn("buyer-pii", str(body))

    def test_dry_run_then_apply_creates_once_and_second_run_is_unchanged(self):
        rep = self.run_sync([], [listing()])
        self.assertEqual(rep["trading_import"]["outcomes"], {"would_create": 1})
        self.assertEqual(self.units.calls_of("POST"), [])

        rep = self.run_sync([], [listing()], apply=True)
        self.assertEqual(rep["trading_import"]["created"], 1)
        self.assertEqual(len(self.units.calls_of("POST")), 1)
        row = next(iter(self.units.rows.values()))
        self.assertEqual(row["ebay_item_id"], "100000000001")
        self.assertEqual(row["source"], "ebay")
        self.assertEqual(row["title"], "Samsung 16GB DDR5 SODIMM Kit")

        created_rows = list(self.units.rows.values())
        again = self.run_sync(created_rows, [listing()], apply=True)
        self.assertEqual(again["trading_import"]["outcomes"], {"unchanged": 1})
        self.assertEqual(self.units.calls_of("POST"), [])

    def test_existing_row_gets_only_mirror_metadata_and_ops_fields_stay_authoritative(self):
        row = {
            "id": "7", "unit_id": "U7", "sku": "U7", "source_item_id": "100000000001",
            "ebay_item_id": "100000000001", "title": "DB title", "qty_on_hand": 9,
            "list_price": "1.00", "status": "listed", "ebay_offer_listing": {}, "ebay_sync_meta": {},
        }
        rep = self.run_sync([row], [listing()], apply=True)
        stored = self.units.rows["7"]
        self.assertEqual(rep["trading_import"]["outcomes"], {"patched": 1})
        self.assertEqual(stored["title"], "DB title")
        self.assertEqual(stored["qty_on_hand"], 9)
        self.assertEqual(stored["list_price"], "1.00")
        self.assertEqual(stored["ebay_offer_listing"]["trading_listing"]["item_id"], "100000000001")
        drift = rep["trading_import"]["items"][0]["drift"]
        self.assertEqual(sorted(drift), ["list_price", "qty_on_hand", "title"])


    def test_blank_status_is_filled_active_without_touching_ops_fields(self):
        row = {
            "id": "11", "unit_id": "U11", "sku": "U11", "source_item_id": "100000000001",
            "ebay_item_id": "100000000001", "title": "DB title", "qty_on_hand": 9,
            "list_price": "1.00", "status": "", "ebay_offer_listing": {}, "ebay_sync_meta": {},
        }
        rep = self.run_sync([row], [listing()], apply=True)
        stored = self.units.rows["11"]
        self.assertEqual(stored["status"], "active")
        self.assertEqual(stored["title"], "DB title")
        self.assertEqual(stored["qty_on_hand"], 9)

    def test_matching_by_trading_sku_links_existing_unit(self):
        row = {"id": "8", "unit_id": None, "sku": "CUSTOMSKU", "source_item_id": "MAIL1", "title": "x", "ebay_offer_listing": {}, "ebay_sync_meta": {}}
        rep = self.run_sync([row], [listing(sku="CUSTOMSKU")])
        self.assertEqual(rep["trading_import"]["linked"], 1)
        self.assertEqual(rep["trading_import"]["planned"], 0)

    def test_sold_row_with_same_sku_does_not_hide_active_relisting(self):
        row = {"id": "9", "unit_id": "U9", "sku": "CUSTOMSKU", "source_item_id": "old-item", "ebay_item_id": "old-item", "status": "sold:FULFILLED", "title": "old", "ebay_offer_listing": {}, "ebay_sync_meta": {}}
        rep = self.run_sync([row], [listing(item_id="new-item", sku="CUSTOMSKU")])
        self.assertEqual(rep["trading_import"]["outcomes"], {"would_create": 1})

    def test_exact_item_id_still_links_off_shelf_row(self):
        row = {"id": "10", "unit_id": "U10", "sku": "CUSTOMSKU", "source_item_id": "100000000001", "ebay_item_id": "100000000001", "status": "sold:FULFILLED", "title": "old", "ebay_offer_listing": {}, "ebay_sync_meta": {}}
        rep = self.run_sync([row], [listing()])
        self.assertEqual(rep["trading_import"]["linked"], 1)
        self.assertEqual(rep["trading_import"]["planned"], 0)


class TradingFetchTest(unittest.TestCase):
    def test_fetch_seller_listings_paginates_and_filters_active(self):
        def response(items, pages=1):
            return ET.fromstring(
                f'<GetSellerListResponse xmlns="{NS}"><Ack>Success</Ack>'
                f"<PaginationResult><TotalNumberOfPages>{pages}</TotalNumberOfPages><TotalNumberOfEntries>{len(items)}</TotalNumberOfEntries></PaginationResult>"
                f"<ItemArray>{''.join(items)}</ItemArray></GetSellerListResponse>"
            )

        calls = []

        def fake_call(call_name, body, *, token, site_id="0", compat="1399"):
            calls.append(body)
            if len(calls) == 1:
                root = response([item_xml(item_id="1", status="Active"), item_xml(item_id="2", status="Completed")], pages=2)
            else:
                root = response([item_xml(item_id="3", status="Active")], pages=2)
            return 200, root, ""

        with mock.patch.object(trading, "trading_call", fake_call):
            got = trading.fetch_seller_listings(
                token="t", since_days=1, now=dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc), pause=0
            )
        self.assertEqual([x["item_id"] for x in got], ["1", "3"])
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
