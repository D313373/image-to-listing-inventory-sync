#!/usr/bin/env python3
"""Characterization tests: the mail poller's POST /units body and VL expansion.

Pins the behaviour that discord intake shares (``intake_payload``) so refactors
cannot change what mail intake writes. Offline: ``http_json`` is replaced.
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import intake_shared  # noqa: E402
import mail_intake_poller as poller  # noqa: E402
from lot_rules import AttachmentMeta, MediaBlob, plan_lots  # noqa: E402
from vl_crop import CropResult, DetectedComponent, VlDetectResult  # noqa: E402

ENV = {
    "EBAY_FULFILLMENT_POLICY_ID": "F1",
    "EBAY_PAYMENT_POLICY_ID": "P1",
    "EBAY_RETURN_POLICY_ID": "R1",
    "EBAY_MERCHANT_LOCATION_KEY": "LOC1",
}


def _att(i: str) -> AttachmentMeta:
    return AttachmentMeta(id=i, filename=f"{i}.jpg", content_type="image/jpeg", size_bytes=10)


class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, method, url, *, token, body=None, timeout=60):
        self.calls.append((method, url, body))
        return 200, {"ok": True, "written": 1}


class PollerPayloadTest(unittest.TestCase):
    def _write(self, plan, **kw):
        rec = _Recorder()
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("MAIL_INTAKE_", "EBAY_"))}
        clean.update(ENV)
        clean["MAIL_INTAKE_VERIFY_FILL"] = "0"
        with mock.patch.dict(os.environ, clean, clear=True), mock.patch.object(
            poller, "http_json", rec
        ):
            rows = poller.maybe_write_units(
                inv_token="t",
                inv_base="https://api.example/v1",
                plan=plan,
                subject="fuckshit lot",
                key="mb|INBOX|7|<m@x>",
                uid=7,
                message_id="<m@x>",
                **kw,
            )
        return rec, rows

    def test_lot_payload_shape(self):
        plan = plan_lots(
            subject="fuckshit",
            plain="lot of 4 DDR4 sticks asking $100",
            html=None,
            attachments=[_att("a1"), _att("a2")],
        )
        rec, rows = self._write(plan)
        self.assertEqual(len(rec.calls), 1)
        body = rec.calls[0][2]
        self.assertEqual(body["source"], "mail")
        self.assertTrue(body["source_item_id"].startswith("mail-7-lot-1-"))
        self.assertTrue(body["unit_id"].startswith("LOT_MAIL_"))
        self.assertEqual(body["item_type"], "lot")
        self.assertEqual(body["status"], "draft")
        self.assertEqual(body["qty_on_hand"], 1)
        self.assertEqual(body["list_price"], 96.97)
        self.assertEqual(body["photo_count"], 2)
        self.assertEqual(body["specs_json"]["listing_policy"], "lot")
        self.assertTrue(body["specs_json"]["is_lot"])
        self.assertEqual(body["specs_json"]["lot_piece_count"], 2)
        self.assertEqual(body["ebay_offer"]["pricingSummary"]["price"]["value"], "96.97")
        self.assertEqual(body["ebay_offer"]["listingPolicies"]["returnPolicyId"], "R1")
        self.assertIn("title", body["ebay_sync_meta"]["intake_missing"])
        self.assertEqual(rows[0]["kind"], "lot")

    def test_machine_is_individual_sku(self):
        plan = plan_lots(
            subject="fuckshit",
            plain="Dell Latitude 5400 laptop service tag ABC123",
            html=None,
            attachments=[_att("a1")],
        )
        rec, _ = self._write(plan)
        body = rec.calls[0][2]
        self.assertEqual(body["item_type"], "machine")
        self.assertEqual(body["specs_json"]["listing_policy"], "individual_sku")
        self.assertTrue(body["specs_json"]["never_multi_qty"])
        self.assertTrue(body["config_key"].startswith("machine|mail|"))
        self.assertTrue(body["unit_id"].startswith("ITEM_MAIL_"))

    def test_vl_expansion_splits_single_photo(self):
        plan = plan_lots(
            subject="fuckshit",
            plain="ram sticks",
            html=None,
            attachments=[_att("a1")],
        )
        comps = [
            DetectedComponent("ddr4 stick", 0, 0, 0.5, 1),
            DetectedComponent("ssd drive", 0.5, 0, 1, 1),
        ]
        crops = [
            CropResult("crop_01.jpg", "image/jpeg", b"x", "ddr4 stick", (0, 0, 0.5, 1), "a1"),
            CropResult("crop_02.jpg", "image/jpeg", b"y", "ssd drive", (0.5, 0, 1, 1), "a1"),
        ]
        det = VlDetectResult(ok=True, components=comps, provider="t", model="t")
        mail = mock.Mock()
        mail.download_attachment.return_value = b"raw"
        with mock.patch.object(intake_shared, "vl_enabled", return_value=True), mock.patch.object(
            intake_shared, "detect_and_crop_multi", return_value=(det, crops)
        ):
            out = poller.apply_vl_expansion(
                plan,
                mail_client=mail,
                folder="INBOX",
                uid=7,
                attachments_by_id={"a1": _att("a1")},
            )
        self.assertEqual(out.mode, "whole_email+vl")
        self.assertEqual([u.label for u in out.lots], ["item-1-ddr4_stick", "item-2-ssd_drive"])
        self.assertTrue(all(len(u.media_blobs) == 1 for u in out.lots))
        self.assertTrue(all(not u.is_lot for u in out.lots))


if __name__ == "__main__":
    unittest.main()
