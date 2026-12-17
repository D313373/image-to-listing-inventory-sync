import tempfile
import unittest
from pathlib import Path

from ebay.order_screening import hold_message, normalize_street, screen_order
from ebay.sold_sync import run_sold_sync

ENV = {"SHIPPING_BLOCKED_COUNTRIES": "TR,KZ,KG,UZ", "FREIGHT_FORWARDER_ADDRESSES_FILE": "/nonexistent"}


def order(name, line1, city, state, zip_, country="US", reg_country="US", line2=None, oid="01-1", status="NOT_STARTED"):
    return {
        "orderId": oid,
        "orderFulfillmentStatus": status,
        "buyer": {"username": "b1", "buyerRegistrationAddress": {"contactAddress": {"city": "X", "countryCode": reg_country}}},
        "fulfillmentStartInstructions": [{"shippingStep": {"shipTo": {"fullName": name, "contactAddress": {
            "addressLine1": line1, "addressLine2": line2, "city": city, "stateOrProvince": state, "postalCode": zip_, "countryCode": country}}}}],
        "lineItems": [{"lineItemId": "L1", "quantity": 7, "title": "RAM", "sku": "S1", "legacyItemId": "111"}],
    }


class ScreeningTests(unittest.TestCase):
    def check(self, o, hold):
        r = screen_order(o, env=ENV)
        self.assertEqual(r["hold"], hold, r["reasons"])
        return r

    def test_havvo_forwarder_held(self):
        r = self.check(order("Havvo Express A-4373", "705 Carson Dr", "Bear", "DE", "19701-1454"), True)
        self.assertTrue(any("Havvo" in x for x in r["reasons"]))
        self.assertTrue(any("A-4373" in x for x in r["reasons"]))
        self.assertTrue(any("Havvo Express, Bear DE" in x for x in r["reasons"]))

    def test_customer_codes_held(self):
        self.check(order("EDWIN CAMACHO VE-7764004", "8952 Nw 24th Ter", "Doral", "FL", "33172"), True)
        self.check(order("Melanie Hernandez/ITB3547", "123 Main St", "Miami", "FL", "33100"), True)
        self.check(order("Mohib Khan (1000049738)", "100 Elm St", "Chicago", "IL", "60601"), True)
        self.check(order("Musavir Ahmed", "4285 EXPRESS LANE, SUITE # 2660-6926", "SARASOTA", "FL", "34249"), True)

    def test_known_warehouse_without_code_held(self):
        self.check(order("Jane Doe", "8578 NW 70th Street", "Miami", "FL", "33195-2671"), True)

    def test_foreign_registered_buyer_held(self):
        r = self.check(order("Tue Nguyen", "5050 NE 112th Ave", "Portland", "OR", "97220", reg_country="VN"), True)
        self.assertIn("VN", r["reasons"][0])

    def test_blocked_countries_held(self):
        r = self.check(order("A B", "1 Ataturk Cd", "Istanbul", "", "34000", country="TR", reg_country="TR"), True)
        self.assertTrue(any("Turkey" in x for x in r["reasons"]))
        self.check(order("A B", "1 Main", "Almaty", "", "050000", country="KZ", reg_country="KZ"), True)
        self.check(order("A B", "1 Main St", "Austin", "TX", "78701", reg_country="UZ"), True)

    def test_normal_residential_and_apartments_pass(self):
        self.check(order("Leandro Fernandez", "8135 N 35th Ave, Apt 1032", "Phoenix", "AZ", "85051"), False)
        self.check(order("John Boyd", "3603 Fredericksburg Rd, Ste 134", "San Antonio", "TX", "78201"), False)
        self.check(order("Derek Hewitt", "5601 Foxwood Dr", "Oak Park", "CA", "91377", line2="Apt D"), False)
        self.check(order("Jessica Feliciano", "Urbanizacion Parville", "Guaynabo", "", "00969", country="PR", reg_country="US", line2="Calle Arizona X20"), False)
        self.check(order("Simmtec Inc", "1200 Fulton Pl", "Fremont", "CA", "94539"), False)

    def test_normalize_street(self):
        self.assertEqual(normalize_street("8952 NW 24th Terrace, VE-1"), "8952 NW 24TH TER")
        self.assertEqual(normalize_street("4285 Express Lane Suite # 2660"), "4285 EXPRESS LN")

    def test_hold_message(self):
        r = screen_order(order("Havvo Express A-4373", "705 Carson Dr", "Bear", "DE", "19701", oid="08-1"), env=ENV)
        msg = hold_message(r, "buyer7")
        self.assertIn("HOLD - do not ship eBay order 08-1 from buyer7", msg)
        self.assertIn("freight forwarders", msg)


class FakeUnits:
    def __init__(self):
        self.rows = [{"id": "61", "unit_id": "U61", "sku": "S1", "ebay_item_id": "111", "qty_on_hand": 10, "status": "live"}]
        self.patches = []

    def iter_units(self):
        return list(self.rows)

    def patch_unit(self, ref, body):
        self.patches.append((ref, body))
        return 200, {}

    def create_unit(self, body):
        return 201, {}


class SoldSyncHoldTests(unittest.TestCase):
    def run_sync(self, orders, state):
        posts = []
        env = dict(ENV, EBAY_THANK_YOU_ENABLED="1")
        report = run_sold_sync(orders, FakeUnits(), state_path=state, apply=True, environ=env,
                               post=lambda ch, msg, environ=None: posts.append((ch, msg)), clock=lambda: "t")
        return report, posts

    def test_new_forwarder_order_posts_hold_once_and_skips_thank_you(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "s.json"
            o = order("Havvo Express A-4373", "705 Carson Dr", "Bear", "DE", "19701", oid="08-9")
            report, posts = self.run_sync([o], state)
            self.assertEqual(len(report["holds"]), 1)
            self.assertEqual([c for c, m in posts if m.startswith("HOLD")], ["approvals", "orders-cs"])
            self.assertEqual(report["thank_you"], [])
            report, posts = self.run_sync([o], state)
            self.assertEqual(report["holds"], [])
            self.assertFalse([m for _, m in posts if m.startswith("HOLD")])

    def test_already_fulfilled_order_not_held(self):
        with tempfile.TemporaryDirectory() as d:
            o = order("Havvo Express A-4373", "705 Carson Dr", "Bear", "DE", "19701", oid="08-8", status="FULFILLED")
            report, posts = self.run_sync([o], Path(d) / "s.json")
            self.assertEqual(report["holds"], [])


if __name__ == "__main__":
    unittest.main()
