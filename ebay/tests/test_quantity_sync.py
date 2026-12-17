import unittest

from ebay import quantity_sync


class FakeClient:
    def __init__(self, states):
        self.states = states
        self.writes = []

    def fetch_state(self, row):
        return dict(self.states[str(row["id"])])

    def set_quantity(self, state, qty):
        self.writes.append((dict(state), qty))
        return True, "ok"


def row(unit_id=1, qty=3, **kw):
    base = {"id": unit_id, "qty_on_hand": qty, "status": "listed", "title": "RAM", "ebay_item_id": "123"}
    base.update(kw)
    return base


def state(qty=5, channel="trading", active=True, **kw):
    base = {"channel": channel, "active": active, "ebay_qty": qty, "item_id": "123", "sku": "", "offer_id": ""}
    base.update(kw)
    return base


class QuantitySyncTests(unittest.TestCase):
    def test_db_lower_than_ebay_pushes_down_only(self):
        rows = [row(1, 3), row(2, 7)]
        states = {"1": state(5), "2": state(5)}
        client = FakeClient(states)
        rep = quantity_sync.run_quantity_sync(rows, client, apply=True, pause=0)
        self.assertEqual(rep["updated"], 1)
        self.assertEqual(rep["actions"][0]["unit"], "1")
        self.assertEqual(client.writes[0][1], 3)

    def test_db_higher_than_ebay_never_pushes_up(self):
        rows = [row(1, 5)]
        client = FakeClient({"1": state(3)})
        rep = quantity_sync.run_quantity_sync(rows, client, apply=True, pause=0)
        self.assertEqual((rep["updated"], rep["would_update"], client.writes), (0, 0, []))

    def test_dry_run_does_not_write(self):
        client = FakeClient({"1": state(5)})
        rep = quantity_sync.run_quantity_sync([row(1, 2)], client, apply=False, pause=0)
        self.assertEqual((rep["would_update"], rep["updated"], len(client.writes)), (1, 0, 0))

    def test_sold_rows_and_sale_records_are_skipped(self):
        rows = [row(1, 1, status="sold"), row(2, 1, source="ebay_order")]
        client = FakeClient({"1": state(5), "2": state(5)})
        rep = quantity_sync.run_quantity_sync(rows, client, apply=True, pause=0)
        self.assertEqual((rep["updated"], rep["checked"]), (0, 0))

    def test_inactive_or_unknown_quantity_is_skipped(self):
        rows = [row(1, 1), row(2, 1)]
        client = FakeClient({"1": state(5, active=False), "2": state(None)})
        rep = quantity_sync.run_quantity_sync(rows, client, apply=True, pause=0)
        self.assertEqual((rep["updated"], rep["checked"]), (0, 0))


if __name__ == "__main__":
    unittest.main()
