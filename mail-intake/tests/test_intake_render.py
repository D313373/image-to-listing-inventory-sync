"""Render + photo-quality helpers for #intake."""

import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from intake_helpers import ENV, blurry_jpeg, sharp_jpeg  # noqa: E402
from intake_photo import check_photo  # noqa: E402
from intake_render import render_edit_reply, render_understood, unit_line  # noqa: E402


class RenderTests(unittest.TestCase):
    def test_lot_line_shows_the_maths(self):
        line = unit_line({"is_lot": True, "lot_source": "keyword", "photos": 2, "stated_lot_value": 100.0, "lot_price": 96.97})
        self.assertIn("96.96951%", line)
        self.assertIn("$96.97", line)
        self.assertIn('the word "lot"', line)

    def test_lot_without_a_value_says_the_price_stays_empty(self):
        line = unit_line({"is_lot": True, "lot_source": "keyword", "photos": 1})
        self.assertIn("price stays empty", line)

    def test_override_is_called_out_as_replacing_the_agent(self):
        line = unit_line({"is_lot": False, "photos": 1, "overrides": {"list_price": "440.00", "qty_on_hand": 3}})
        self.assertIn("overrides:", line)
        self.assertIn("replace the agent", line)

    def test_understood_lists_every_warning_and_thread_tokens(self):
        text = render_understood(
            parsed={"mode": "dashes", "warnings": [{"code": "unknown_key", "message": "unknown key `x`", "block": 2}], "notes": ["n1"]},
            units=[{"unit_id": "U1", "photos": 1}, {"unit_id": "U2", "photos": 1, "error": "boom"}],
            image_count=2,
        )
        self.assertIn("{{thread:U1}}", text)
        self.assertNotIn("{{thread:U2}}", text)
        self.assertIn("ERROR: boom", text)
        self.assertIn("item 2: unknown key `x`", text)
        self.assertIn("note: n1", text)

    def test_edit_reply_says_what_re_ran(self):
        out = render_edit_reply({"changed": {"qty_on_hand": 3}, "steps": ["overrides"], "state": "drafted", "missing": []})
        self.assertIn("qty_on_hand", out)
        self.assertIn("Re-ran: overrides", out)
        out = render_edit_reply({"steps": [], "state": "needs_attention", "missing": ["list_price"]})
        self.assertIn("nothing", out)
        self.assertIn("still missing: list_price", out)


class PhotoCheckTests(unittest.TestCase):
    def test_sharp_photo_passes(self):
        self.assertTrue(check_photo(sharp_jpeg(1), environ=ENV)["ok"])

    def test_flat_photo_is_blurry(self):
        r = check_photo(blurry_jpeg(), environ=ENV)
        self.assertEqual(r["problem"], "blurry")

    def test_blurred_real_scene_is_blurry_but_sharp_scene_is_not(self):
        from PIL import Image, ImageDraw, ImageFilter
        import random

        rnd = random.Random(3)
        im = Image.new("RGB", (1600, 1200), (200, 200, 200))
        d = ImageDraw.Draw(im)
        for _ in range(60):
            x, y = rnd.randrange(1600), rnd.randrange(1200)
            d.rectangle([x, y, x + rnd.randrange(20, 200), y + rnd.randrange(20, 200)], fill=tuple(rnd.randrange(256) for _ in range(3)), outline=(0, 0, 0), width=3)

        def enc(i):
            b = io.BytesIO()
            i.save(b, "JPEG", quality=90)
            return b.getvalue()

        self.assertTrue(check_photo(enc(im), environ={})["ok"])
        self.assertEqual(check_photo(enc(im.filter(ImageFilter.GaussianBlur(10))), environ={})["problem"], "blurry")

    def test_threshold_is_configurable(self):
        self.assertEqual(check_photo(sharp_jpeg(1), environ={"INTAKE_BLUR_MIN": "1e9"})["problem"], "blurry")

    def test_small_and_undecodable(self):
        self.assertEqual(check_photo(sharp_jpeg(1, size=100), environ=ENV)["problem"], "too_small")
        self.assertEqual(check_photo(b"nope", environ=ENV)["problem"], "unreadable")


if __name__ == "__main__":
    unittest.main()
