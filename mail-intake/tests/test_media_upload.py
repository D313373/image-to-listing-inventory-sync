#!/usr/bin/env python3
"""Offline tests for mail intake media upload helpers (no network)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mail_intake_poller import (  # noqa: E402
    _safe_upload_filename,
    build_multipart_file_body,
    extract_media_unit_ref,
    extract_numeric_unit_id,
    lookup_numeric_unit_id,
    resolve_media_unit_id,
)


class MediaUploadHelpersTest(unittest.TestCase):
    def test_extract_numeric_from_create_with_id(self):
        self.assertEqual(extract_numeric_unit_id({"id": 42, "unit_id": "LOT_MAIL_X_0"}), "42")

    def test_extract_numeric_wrapped_data(self):
        self.assertEqual(
            extract_numeric_unit_id({"data": {"id": 19, "unit_id": "BW284N3"}}),
            "19",
        )

    def test_extract_numeric_ignores_ok_written(self):
        self.assertIsNone(extract_numeric_unit_id({"ok": True, "written": 1}))

    def test_extract_numeric_ignores_string_unit_id_only(self):
        self.assertIsNone(extract_numeric_unit_id({"unit_id": "LOT_MAIL_0ABFE2_1"}))

    def test_extract_media_ref_prefers_numeric(self):
        self.assertEqual(
            extract_media_unit_ref({"id": 42, "unit_id": "LOT_MAIL_ABC_0"}),
            "42",
        )

    def test_extract_media_ref_refuses_string_unit_id(self):
        with self.assertRaises(RuntimeError):
            extract_media_unit_ref(
                {"ok": True, "written": 1},
                fallback_unit_id="LOT_MAIL_0ABFE2_1",
            )

    def test_extract_media_ref_accepts_numeric_fallback(self):
        self.assertEqual(
            extract_media_unit_ref({"ok": True, "written": 1}, fallback_unit_id="19"),
            "19",
        )

    def test_safe_filename_strips_path(self):
        name = _safe_upload_filename(
            "../../evil/photo.jpg",
            attachment_id="att-1",
            content_type="image/jpeg",
        )
        self.assertEqual(name, "photo.jpg")

    def test_safe_filename_from_content_type(self):
        name = _safe_upload_filename(
            None,
            attachment_id="att/weird id",
            content_type="image/png",
        )
        self.assertTrue(name.endswith(".png"))
        self.assertNotIn("/", name)

    def test_multipart_body_has_file_field(self):
        body, boundary = build_multipart_file_body(
            field_name="file",
            filename="listing_01.jpg",
            content_type="image/jpeg",
            file_bytes=b"\xff\xd8fakejpeg",
            boundary="----TestBoundary",
        )
        self.assertIn(b'name="file"', body)
        self.assertIn(b'filename="listing_01.jpg"', body)
        self.assertIn(b"Content-Type: image/jpeg", body)
        self.assertIn(b"\xff\xd8fakejpeg", body)
        self.assertTrue(body.startswith(b"------TestBoundary\r\n"))
        self.assertTrue(body.endswith(b"\r\n------TestBoundary--\r\n"))
        self.assertEqual(boundary, "----TestBoundary")

    def test_lookup_by_source_item_id(self):
        def fake_http(method, url, token="", body=None, timeout=60):
            self.assertEqual(method, "GET")
            if "source_item_id=" in url:
                return 200, {
                    "items": [
                        {
                            "id": 55,
                            "unit_id": "LOT_MAIL_0ABFE2_1",
                            "source_item_id": "mail-18-lot-1",
                        }
                    ]
                }
            return 200, {"items": []}

        with mock.patch("mail_intake_poller.http_json", side_effect=fake_http):
            nid = lookup_numeric_unit_id(
                inv_token="t",
                inv_base="https://api.example/v1",
                source_item_id="mail-18-lot-1",
                unit_id="LOT_MAIL_0ABFE2_1",
            )
        self.assertEqual(nid, "55")

    def test_lookup_by_unit_id_detail(self):
        def fake_http(method, url, token="", body=None, timeout=60):
            if url.endswith("/units/LOT_MAIL_0ABFE2_1"):
                return 200, {"id": 55, "unit_id": "LOT_MAIL_0ABFE2_1"}
            if "source_item_id=" in url:
                return 200, {"items": []}
            return 200, {"items": []}

        with mock.patch("mail_intake_poller.http_json", side_effect=fake_http):
            nid = lookup_numeric_unit_id(
                inv_token="t",
                inv_base="https://api.example/v1",
                source_item_id="mail-18-lot-1",
                unit_id="LOT_MAIL_0ABFE2_1",
            )
        self.assertEqual(nid, "55")

    def test_resolve_after_ok_written_uses_lookup(self):
        def fake_http(method, url, token="", body=None, timeout=60):
            if "source_item_id=" in url:
                return 200, {
                    "items": [
                        {
                            "id": 55,
                            "unit_id": "LOT_MAIL_0ABFE2_1",
                            "source_item_id": "mail-18-lot-1",
                        }
                    ]
                }
            return 200, {"items": []}

        with mock.patch("mail_intake_poller.http_json", side_effect=fake_http):
            nid = resolve_media_unit_id(
                create_payload={"ok": True, "written": 1},
                inv_token="t",
                inv_base="https://api.example/v1",
                source_item_id="mail-18-lot-1",
                unit_id="LOT_MAIL_0ABFE2_1",
            )
        self.assertEqual(nid, "55")

    def test_resolve_raises_when_unresolved(self):
        with mock.patch(
            "mail_intake_poller.http_json",
            return_value=(200, {"items": []}),
        ):
            with self.assertRaises(RuntimeError):
                resolve_media_unit_id(
                    create_payload={"ok": True, "written": 1},
                    inv_token="t",
                    inv_base="https://api.example/v1",
                    source_item_id="mail-18-lot-1",
                    unit_id="LOT_MAIL_0ABFE2_1",
                )


if __name__ == "__main__":
    unittest.main()
