#!/usr/bin/env python3
"""Offline tests for strict mail intake filter."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from intake_filter import (  # noqa: E402
    DEFAULT_SUBJECT_SHA256_REGEX,
    IntakeFilterConfig,
    evaluate_intake,
    extract_subject_sha256,
)
from lot_rules import AttachmentMeta  # noqa: E402

SHA = "a" * 64
SHA2 = "b" * 64


def img(n: int = 1) -> AttachmentMeta:
    return AttachmentMeta(
        id=f"att-{n}",
        filename=f"p{n}.jpg",
        content_type="image/jpeg",
        size_bytes=100,
    )


def pdf() -> AttachmentMeta:
    return AttachmentMeta(
        id="pdf",
        filename="note.pdf",
        content_type="application/pdf",
        size_bytes=9,
    )


class IntakeFilterTest(unittest.TestCase):
    def setUp(self):
        for k in list(os.environ):
            if k.startswith("MAIL_INTAKE_") and any(
                x in k
                for x in (
                    "STRICT",
                    "REQUIRE_IMAGES",
                    "MIN_IMAGES",
                    "FROM_ALLOW",
                    "SUBJECT_",
                    "MARK_NON",
                    "REQUIRE_SUBJECT",
                    "ACCEPT_SUBJECT",
                )
            ):
                os.environ.pop(k, None)

    def test_extract_sha256(self):
        self.assertEqual(extract_subject_sha256(f"lot pics {SHA} please"), SHA)
        self.assertIsNone(extract_subject_sha256("Stripe verify your email"))
        self.assertEqual(
            extract_subject_sha256(f"[{SHA2}] intake", DEFAULT_SUBJECT_SHA256_REGEX),
            SHA2,
        )

    def test_default_accepts_intake_plus_image(self):
        r = evaluate_intake(
            subject="inventory RAM sticks",
            from_addr="a@b.com",
            attachments=[img()],
            config=IntakeFilterConfig.from_env(),
        )
        self.assertTrue(r.ok)
        self.assertEqual(r.subject_marker_hit, "marker:inventory")

    def test_intake_marker_is_case_insensitive(self):
        """SUBJECT_MARKERS match is case-insensitive for inventory and all markers."""
        cfg = IntakeFilterConfig.from_env()
        for subj in (
            "INVENTORY sticks",
            "Inventory sticks",
            "prefix InVeNtOrY suffix",
        ):
            r = evaluate_intake(
                subject=subj,
                from_addr="a@b.com",
                attachments=[img()],
                config=cfg,
            )
            self.assertTrue(r.ok, msg=subj)
            self.assertEqual(r.subject_marker_hit, "marker:inventory")

        # Custom marker list also case-insensitive (env values lowercased on load;
        # subject compared via .lower()).
        cfg2 = IntakeFilterConfig(
            strict=True,
            require_images=True,
            min_images=1,
            require_subject_marker=True,
            subject_markers=["LoTBaTcH"],  # will be matched via m.lower() in subject
            accept_subject_hex=False,
        )
        # from_env lowercases; direct construct may not — match path uses m.lower()
        r2 = evaluate_intake(
            subject="please LOTBATCH photos",
            from_addr="a@b.com",
            attachments=[img()],
            config=cfg2,
        )
        self.assertTrue(r2.ok)
        self.assertEqual(r2.subject_marker_hit, "marker:lotbatch")

    def test_default_accepts_sha256_plus_image(self):
        r = evaluate_intake(
            subject=f"RAM lot {SHA}",
            from_addr="seller@x.com",
            attachments=[img()],
            config=IntakeFilterConfig.from_env(),
        )
        self.assertTrue(r.ok)
        self.assertEqual(r.subject_sha256, SHA)
        self.assertEqual(r.subject_marker_hit, "sha256")

    def test_default_accepts_keyword_plus_image(self):
        cfg = IntakeFilterConfig.from_env()
        cfg.subject_keywords = ["intake"]
        r = evaluate_intake(
            subject="intake batch please",
            from_addr="a@b.com",
            attachments=[img()],
            config=cfg,
        )
        self.assertTrue(r.ok)
        self.assertEqual(r.subject_marker_hit, "keyword:intake")

    def test_rejects_image_without_marker(self):
        r = evaluate_intake(
            subject="PayPal: confirm your email",
            from_addr="service@paypal.com",
            attachments=[img()],
            config=IntakeFilterConfig.from_env(),
        )
        self.assertFalse(r.ok)
        self.assertIn("marker", r.skip_reason.lower())

    def test_rejects_inventory_without_image(self):
        r = evaluate_intake(
            subject="inventory",
            from_addr="a@b.com",
            attachments=[pdf()],
            config=IntakeFilterConfig.from_env(),
        )
        self.assertFalse(r.ok)
        self.assertIn("image", r.skip_reason.lower())

    def test_rejects_stripe_no_images_no_marker(self):
        r = evaluate_intake(
            subject="Verify your email for Stripe",
            from_addr="noreply@stripe.com",
            attachments=[],
            config=IntakeFilterConfig.from_env(),
        )
        self.assertFalse(r.ok)
        self.assertEqual(r.image_count, 0)

    def test_from_allowlist(self):
        cfg = IntakeFilterConfig(
            strict=True,
            require_images=True,
            min_images=1,
            require_subject_marker=True,
            subject_markers=["intake"],
            accept_subject_hex=True,
            from_allowlist=["@example.com"],
        )
        self.assertTrue(
            evaluate_intake(
                subject="intake",
                from_addr="intake@example.com",
                attachments=[img()],
                config=cfg,
            ).ok
        )
        self.assertFalse(
            evaluate_intake(
                subject="intake",
                from_addr="random@gmail.com",
                attachments=[img()],
                config=cfg,
            ).ok
        )

    def test_strict_off_allows_text_only_when_gates_off(self):
        cfg = IntakeFilterConfig(
            strict=False,
            require_images=False,
            require_subject_marker=False,
            accept_subject_hex=False,
        )
        self.assertTrue(
            evaluate_intake(
                subject="hi",
                from_addr="a@b.com",
                attachments=[],
                config=cfg,
            ).ok
        )


if __name__ == "__main__":
    unittest.main()
