#!/usr/bin/env python3
"""Offline tests for VL crop helpers (no live vision API)."""

from __future__ import annotations

import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vl_crop import (  # noqa: E402
    DetectedComponent,
    crop_components,
    detect_and_crop_multi,
    detect_components,
    parse_components_payload,
    vl_enabled,
    vl_explicitly_disabled,
    vl_status,
)


def _tiny_jpeg(w: int = 200, h: int = 100) -> bytes:
    from PIL import Image

    im = Image.new("RGB", (w, h), color=(40, 80, 120))
    # Two colored blobs so crops are visually distinct
    for x in range(10, 60):
        for y in range(10, 60):
            im.putpixel((x, y), (200, 40, 40))
    for x in range(120, 180):
        for y in range(20, 80):
            im.putpixel((x, y), (40, 200, 40))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class VlCropTest(unittest.TestCase):
    def setUp(self):
        # Ensure clean gate between tests
        for k in (
            "MAIL_INTAKE_VL_ENABLED",
            "MAIL_INTAKE_VL_PROVIDER",
            "MAIL_INTAKE_VL_API_KEY",
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "MAIL_INTAKE_VL_MODEL",
        ):
            os.environ.pop(k, None)

    def test_default_on_when_keyed_no_flag(self):
        """Prod: unset ENABLED + API key → VL active (no ENABLED=1 busywork)."""
        self.assertFalse(vl_explicitly_disabled())
        self.assertFalse(vl_enabled())  # no key yet
        st = vl_status()
        self.assertTrue(st["enabled_flag"])  # unset ≠ forced off
        self.assertFalse(st["active"])
        os.environ["MAIL_INTAKE_VL_API_KEY"] = "sk-test-not-real"
        self.assertTrue(vl_enabled())
        self.assertTrue(vl_status()["active"])

    def test_explicit_off_beats_key(self):
        os.environ["MAIL_INTAKE_VL_ENABLED"] = "0"
        os.environ["MAIL_INTAKE_VL_API_KEY"] = "sk-test-not-real"
        self.assertTrue(vl_explicitly_disabled())
        self.assertFalse(vl_enabled())
        self.assertFalse(vl_status()["enabled_flag"])

    def test_parse_components_payload(self):
        comps = parse_components_payload(
            {
                "components": [
                    {"label": "RAM", "bbox_norm": [0.1, 0.1, 0.4, 0.5], "confidence": 0.9},
                    {"label": "SSD", "bbox_norm": [0.5, 0.2, 0.9, 0.8]},
                ]
            }
        )
        self.assertEqual(len(comps), 2)
        self.assertEqual(comps[0].label, "RAM")
        self.assertAlmostEqual(comps[1].x0, 0.5)

    def test_crop_two_components(self):
        raw = _tiny_jpeg()
        comps = [
            DetectedComponent("left", 0.05, 0.05, 0.35, 0.7),
            DetectedComponent("right", 0.55, 0.1, 0.95, 0.9),
        ]
        crops = crop_components(raw, comps, source_attachment_id="att-1")
        self.assertEqual(len(crops), 2)
        self.assertEqual(crops[0].filename, "crop_01.jpg")
        self.assertEqual(crops[1].filename, "crop_02.jpg")
        self.assertTrue(crops[0].data.startswith(b"\xff\xd8"))
        self.assertGreater(len(crops[0].data), 100)

    def test_detect_skipped_when_explicitly_off(self):
        os.environ["MAIL_INTAKE_VL_ENABLED"] = "0"
        r = detect_components(b"not-an-image")
        self.assertTrue(r.skipped)
        self.assertIn("MAIL_INTAKE_VL_ENABLED", r.skip_reason)

    def test_detect_skipped_when_unkeyed(self):
        r = detect_components(b"not-an-image")
        self.assertTrue(r.skipped)
        self.assertIn("MAIL_INTAKE_VL_API_KEY", r.skip_reason)

    def test_stub_provider_no_multi_crop(self):
        # stub is active without ENABLED=1 (default-on) and needs no API key
        os.environ["MAIL_INTAKE_VL_PROVIDER"] = "stub"
        self.assertTrue(vl_enabled())
        raw = _tiny_jpeg()
        detected, crops = detect_and_crop_multi(raw, source_attachment_id="a1")
        self.assertTrue(detected.ok)
        self.assertEqual(detected.provider, "stub")
        # stub returns 1 component → no multi crop
        self.assertEqual(crops, [])

    def test_detect_and_crop_multi_with_mock(self):
        # default-on: key alone is enough (no ENABLED=1)
        os.environ["MAIL_INTAKE_VL_API_KEY"] = "sk-test"
        os.environ["MAIL_INTAKE_VL_PROVIDER"] = "openai"
        raw = _tiny_jpeg()
        fake = mock.Mock(
            ok=True,
            skipped=False,
            components=[
                DetectedComponent("ram", 0.05, 0.05, 0.4, 0.7),
                DetectedComponent("ssd", 0.5, 0.1, 0.95, 0.9),
            ],
            notes=["detected=2"],
            provider="openai",
            model="gpt-4o-mini",
            skip_reason="",
            raw_preview="",
        )
        with mock.patch("vl_crop.detect_components", return_value=fake):
            detected, crops = detect_and_crop_multi(
                raw, filename="pile.jpg", source_attachment_id="att-9"
            )
        self.assertEqual(len(crops), 2)
        self.assertEqual(crops[0].source_attachment_id, "att-9")
        self.assertIn("cropped=2", detected.notes)


if __name__ == "__main__":
    unittest.main()
