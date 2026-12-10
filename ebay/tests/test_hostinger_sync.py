import json
import tempfile
import unittest
from pathlib import Path

from ebay import hostinger_sync


class FakeUnits:
    def __init__(self):
        self.patches = []

    def patch_unit(self, key, body):
        self.patches.append((str(key), json.loads(json.dumps(body))))
        return 200, {"updated": True}


class FakeHostinger:
    store_id = "store_test"

    def __init__(self):
        self.variant_patches = []
        self.images = []
        self.created = []

    def update_variants(self, product_id, variants):
        self.variant_patches.append((product_id, json.loads(json.dumps(variants))))
        return 200, {"data": variants}

    def attach_image_url(self, product_id, image_url, is_thumbnail=False):
        self.images.append((product_id, image_url, is_thumbnail))
        return 200, {"url": image_url, "is_thumbnail": is_thumbnail}

    def create_physical_product(self, **kw):
        self.created.append(kw)
        return {"id": "prod_new", "title": kw["name"]}


def row(**kw):
    base = {
        "id": "17",
        "unit_id": "U17",
        "sku": "RAMSAMSUNG4GBDDR42133SODIMMPC42133P4DDR421FD43EAE1",
        "title": "Samsung 4GB DDR4-2133 SODIMM PC4-2133P M471A5143EB0-CPB",
        "status": "active",
        "qty_on_hand": 2,
        "list_price": "7.99",
        "currency": "USD",
        "source_payload": {},
        "media": [{"url": "https://api.example.com/uploads/inventory/17/a.jpg"}],
    }
    base.update(kw)
    return base


def variant(**kw):
    base = {
        "id": "variant_1",
        "sku": "RAM_SAMSUNG_4GB_2133_FD43EA",
        "inventory_quantity": 0,
        "manage_inventory": False,
        "prices": [{"amount": 100, "currency_code": "usd"}],
    }
    base.update(kw)
    return base


def product(**kw):
    base = {"id": "prod_1", "title": "Samsung 4GB DDR4-2133 SODIMM PC4-2133P", "variants": [variant()], "media": []}
    base.update(kw)
    return base


def order(qty=1, **kw):
    base = {
        "id": "order_1",
        "display_id": 1042,
        "status": "pending",
        "payment_status": "captured",
        "fulfillment_status": "not_fulfilled",
        "currency_code": "usd",
        "created_at": "2026-12-10T06:00:00Z",
        "customer_email": "buyer@example.com",
        "shipping_address": {"name": "Jane Buyer", "address_1": "secret"},
        "items": [{
            "id": "item_1",
            "title": "Samsung 4GB DDR4-2133 SODIMM PC4-2133P",
            "sku": "RAM_SAMSUNG_4GB_2133_FD43EA",
            "variant_id": "variant_1",
            "quantity": qty,
            "unit_price": 799,
            "total": 799 * qty,
        }],
    }
    base.update(kw)
    return base


class HostingerSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_legacy_short_sku_matches_original_unit_not_duplicate_ebay_title(self):
        rows = [
            row(),
            row(id="90", sku="EBAY100000000002", title="Samsung 4GB PC4-2133P-SAO-11 SODIMM RAM M471A5143EB0-CPB 1548"),
        ]
        matched = hostinger_sync.match_variant_row(rows, product(), variant())
        self.assertEqual(matched["id"], "17")

    def test_partial_order_only_decrements_qty_and_stores_no_customer_pii(self):
        units = FakeUnits()
        rep = hostinger_sync.run_order_sync([order(qty=1)], [row()], units, state_path=self.state, apply=True, notify=False)
        self.assertEqual(rep["applied"], 1)
        key, body = units.patches[-1]
        self.assertEqual((key, body["qty_on_hand"]), ("17", 1))
        self.assertNotIn("status", body)
        encoded = json.dumps(body)
        self.assertNotIn("buyer@example.com", encoded)
        self.assertNotIn("Jane Buyer", encoded)
        sale = body["source_payload"]["hostinger_sales"]["order_1:item_1"]
        self.assertEqual(sale["order_fulfillment_status"], "not_fulfilled")

    def test_order_is_idempotent_across_rerun(self):
        units = FakeUnits()
        rows = [row()]
        hostinger_sync.run_order_sync([order(qty=1)], rows, units, state_path=self.state, apply=True, notify=False)
        rows[0]["qty_on_hand"] = 1
        rows[0]["source_payload"] = units.patches[-1][1]["source_payload"]
        rep = hostinger_sync.run_order_sync([order(qty=1)], rows, units, state_path=self.state, apply=True, notify=False)
        self.assertEqual(rep["applied"], 0)
        qty_patches = [body for _, body in units.patches if body.get("qty_on_hand") == 1]
        self.assertEqual(len(qty_patches), 1)

    def test_full_order_sets_sold_fulfillment_status(self):
        units = FakeUnits()
        rep = hostinger_sync.run_order_sync([order(qty=2)], [row()], units, state_path=self.state, apply=True, notify=False)
        self.assertEqual(rep["applied"], 1)
        self.assertEqual(units.patches[-1][1]["status"], "sold:not_fulfilled")

    def test_product_sync_initializes_inventory_price_mapping_and_image(self):
        units = FakeUnits()
        host = FakeHostinger()
        rep = hostinger_sync.run_product_sync([row()], [product()], host, units, state_path=self.state, apply=True)
        self.assertEqual(rep["matched"], 1)
        self.assertEqual(rep["mapping_updated"], 1)
        self.assertEqual(rep["variant_updated"], 1)
        product_id, patches = host.variant_patches[0]
        self.assertEqual(product_id, "prod_1")
        self.assertEqual(patches[0]["inventory_quantity"], 2)
        self.assertTrue(patches[0]["manage_inventory"])
        self.assertEqual(patches[0]["prices"][0]["amount"], 799)
        self.assertEqual(host.images[0][1], "https://api.example.com/uploads/inventory/17/a.jpg")
        mapping_patch = units.patches[0][1]
        self.assertEqual(mapping_patch["source_payload"]["hostinger"]["variant_id"], "variant_1")

    def test_managed_inventory_never_pushes_upward(self):
        host = FakeHostinger()
        units = FakeUnits()
        v = variant(manage_inventory=True, inventory_quantity=1, prices=[{"amount": 799}])
        p = product(variants=[v], media=[{"url": "https://cdn.example/image.jpg"}])
        rep = hostinger_sync.run_product_sync([row(qty_on_hand=2)], [p], host, units, state_path=self.state, apply=True)
        self.assertEqual(rep["variant_updated"], 0)
        self.assertEqual(host.variant_patches, [])
        self.assertIn("hostinger_lower_than_db_possible_unimported_sale", rep["actions"][0]["reasons"])

    def test_managed_inventory_pushes_downward(self):
        host = FakeHostinger()
        units = FakeUnits()
        v = variant(manage_inventory=True, inventory_quantity=2, prices=[{"amount": 799}])
        p = product(variants=[v], media=[{"url": "https://cdn.example/image.jpg"}])
        rep = hostinger_sync.run_product_sync([row(qty_on_hand=1)], [p], host, units, state_path=self.state, apply=True)
        self.assertEqual(rep["variant_updated"], 1)
        self.assertEqual(host.variant_patches[0][1][0]["inventory_quantity"], 1)


if __name__ == "__main__":
    unittest.main()
