"""Alerts + heartbeat on the mail-intake side: pipeline failure line, poller crash/heartbeat, units API hook, board links. Offline."""

import argparse
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mail_intake_poller as poller  # noqa: E402
import ops_alerts  # noqa: E402
from discord_intake import IntakeEngine, Result  # noqa: E402
from intake_helpers import ENV  # noqa: E402


def bare_engine(env=None, alert=None):
    return IntakeEngine(mock.MagicMock(), None, environ={**ENV, **(env or {})}, spool_dir=Path(tempfile.mkdtemp()), alert_fn=alert)


class IntakeFailureAlertTests(unittest.TestCase):
    def test_fail_alerts_once_with_card_state(self):
        seen = []
        eng = bare_engine(alert=lambda *a, **k: seen.append((a, k)))
        eng.mark_error = lambda uid, reason: True
        res = eng._fail("ITEM_1", Result(), ValueError("vision exploded"))
        self.assertFalse(res.ok)
        (args, kw) = seen[0]
        self.assertEqual(args[0], "intake")
        self.assertIn("pipeline error on ITEM_1: ValueError: vision exploded", args[1])
        self.assertNotIn("card NOT updated", args[1])
        self.assertEqual(kw["key"], "intake:fail:ValueError")

    def test_fail_says_when_the_card_could_not_be_updated(self):
        seen = []
        eng = bare_engine(alert=lambda *a, **k: seen.append(a))
        eng.mark_error = lambda uid, reason: False
        eng._fail("ITEM_2", Result(), RuntimeError("x"))
        self.assertIn("(card NOT updated)", seen[0][1])

    def test_default_alert_goes_through_ops_alerts_with_the_engine_environ(self):
        eng = bare_engine(env={"DISCORD_CHANNEL_BEARER": "b", "OPS_ALERTS": "0"})
        eng.mark_error = lambda uid, reason: True
        with mock.patch.object(ops_alerts, "_http") as http:
            eng._fail("ITEM_3", Result(), RuntimeError("x"))
        http.assert_not_called()


class BoardLinkTests(unittest.TestCase):
    def test_links_come_from_ebay_item_id_not_from_ebay_sync_meta(self):
        eng = bare_engine(env={"S_MART_STORE_URL_TEMPLATE": "https://shop.example/p/{item_id}?u={unit_id}"})
        row = {"id": 63, "unit_id": None, "ebay_item_id": "1234", "ebay_sync_meta": {}}
        self.assertEqual(eng._listing_url(row), "https://www.ebay.com/itm/1234")
        self.assertEqual(eng._store_url(row), "https://shop.example/p/1234?u=63")
        sandbox = bare_engine(env={"EBAY_ENV": "sandbox"})
        self.assertEqual(sandbox._listing_url(row), "https://www.sandbox.ebay.com/itm/1234")
        self.assertIsNone(sandbox._store_url(row), "no template, no store link")
        self.assertIsNone(eng._listing_url({"id": 1}))

    def test_legacy_publish_meta_is_still_read_when_no_item_id(self):
        eng = bare_engine()
        row = {"ebay_sync_meta": {"publish": {"listing_url": "https://www.ebay.com/itm/9", "store_url": "https://s/9"}}}
        self.assertEqual((eng._listing_url(row), eng._store_url(row)), ("https://www.ebay.com/itm/9", "https://s/9"))


class PollerHeartbeatTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.hb = self.dir / "hb.json"
        self.env = mock.patch.dict("os.environ", {"MAIL_INTAKE_HEARTBEAT_FILE": str(self.hb)}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        ops_alerts.reset_local_state()

    def args(self, **kw):
        return argparse.Namespace(**{"probe": False, "health_inventory": False, "backfill_media": False, **kw})

    def test_successful_poll_writes_a_fresh_ok_heartbeat(self):
        with mock.patch.object(poller, "_run_once", side_effect=lambda a: (poller._LAST_RUN.update(listed=3, processed=2, errors=0), 0)[1]):
            self.assertEqual(poller.run_once(self.args()), 0)
        hb = json.loads(self.hb.read_text())
        self.assertTrue(hb["ok"])
        self.assertEqual((hb["listed"], hb["processed"]), (3, 2))
        self.assertTrue(hb["at"].endswith("Z") or "+" in hb["at"])

    def test_crash_alerts_once_records_failure_and_still_raises(self):
        with mock.patch.object(poller, "_run_once", side_effect=RuntimeError("imap down")), mock.patch.object(ops_alerts, "alert") as a:
            with self.assertRaises(RuntimeError):
                poller.run_once(self.args())
        self.assertEqual(a.call_args.args[0], "mail-poll")
        self.assertIn("RuntimeError: imap down", a.call_args.args[1])
        hb = json.loads(self.hb.read_text())
        self.assertFalse(hb["ok"])
        self.assertIn("imap down", hb["error"])

    def test_probe_runs_do_not_touch_the_heartbeat(self):
        with mock.patch.object(poller, "_run_once", return_value=0):
            poller.run_once(self.args(probe=True))
        self.assertFalse(self.hb.exists())

    def test_nonzero_exit_is_a_failed_heartbeat(self):
        with mock.patch.object(poller, "_run_once", return_value=2):
            poller.run_once(self.args())
        self.assertEqual(json.loads(self.hb.read_text())["ok"], False)

    def test_default_path_sits_next_to_the_state_file(self):
        with mock.patch.dict("os.environ", {"MAIL_INTAKE_HEARTBEAT_FILE": "", "MAIL_INTAKE_STATE_PATH": "/x/state/processed_ids.json"}):
            self.assertEqual(str(poller.heartbeat_path()), "/x/state/heartbeat.json")


if __name__ == "__main__":
    unittest.main()
