"""IntakeEngine: pipeline stages, photo problems, step-minimal edits, board. Fully offline."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import mail_intake_poller as poller  # noqa: E402
from discord_intake import IntakeEngine, effective_state, intake_meta, open_problems  # noqa: E402
from intake_grammar import parse_edit_text  # noqa: E402
from intake_helpers import (  # noqa: E402
    ENV,
    FULL_VL,
    FakeUnitsApi,
    FakeVl,
    blurry_jpeg,
    make_upload,
    sharp_jpeg,
    spool_files,
    two_crop_result,
)
from lot_rules import AttachmentMeta, plan_lots  # noqa: E402
from vl_crop import VlDetectResult  # noqa: E402


class Base(unittest.TestCase):
    api_kw: dict = {}

    def build(self, vl=None, **api_kw):
        self.spool = Path(tempfile.mkdtemp())
        self.api = FakeUnitsApi(**{**self.api_kw, **api_kw})
        self.vl = vl or FakeVl()
        self.eng = IntakeEngine(self.api, self.vl, environ=ENV, spool_dir=self.spool)

    def setUp(self):
        self.build(**self.api_kw)

    def upload(self, content="", n=1, mid="9001", images=None):
        up = make_upload(self.spool, message_id=mid, content=content, images=images or [sharp_jpeg(i + 1) for i in range(n)])
        acc = self.eng.accept(up)
        results = [self.eng.process_unit(u["unit_id"]) for u in acc["units"] if not u.get("error")]
        return acc, results

    def row(self, uid):
        return self.api._find(uid)

    def state(self, uid):
        return effective_state(self.api._find(uid))

    def quiet(self):
        self.vl.describe_calls.clear()
        self.vl.detect_calls = 0
        self.api.reset_calls()


class AcceptAndPipelineTests(Base):
    def test_accept_creates_received_units_through_the_units_api_only(self):
        up = make_upload(self.spool, content="ram\n---\nssd", images=[sharp_jpeg(1), sharp_jpeg(2)])
        acc = self.eng.accept(up)
        self.assertEqual([u["state"] for u in acc["units"]], ["received", "received"])
        self.assertEqual([c[0] for c in self.api.calls if c[0] != "GET"], ["POST", "POST"])
        for uid in (u["unit_id"] for u in acc["units"]):
            self.assertEqual(self.row(uid)["source"], "discord")
            self.assertEqual(self.row(uid)["status"], "draft")
        self.assertIn("{{thread:", acc["understood"])

    def test_pipeline_walks_to_drafted(self):
        acc, res = self.upload("Crucial 16GB price:$55")
        uid = acc["units"][0]["unit_id"]
        self.assertEqual(res[0].state, "drafted")
        self.assertEqual(res[0].steps, ["crop", "read", "envelope", "write", "media", "verify"])
        self.assertEqual(self.state(uid), "drafted")
        self.assertEqual(self.row(uid)["title"], FULL_VL["title"])
        self.assertEqual(len(self.row(uid)["media"]), 1)
        self.assertEqual(self.row(uid)["status"], "draft")

    def test_a_draft_without_a_price_needs_attention_and_says_so(self):
        acc, res = self.upload("Crucial 16GB")
        uid = acc["units"][0]["unit_id"]
        self.assertEqual(self.state(uid), "needs_attention")
        self.assertTrue(any("draft needs a price" in m for m in res[0].messages))
        board = {b["unit_id"]: b for b in self.eng.board()}
        self.assertEqual(board[uid]["missing"], ["list_price"])
        self.assertEqual(board[uid]["problems"], [])

    def test_condition_defaults_and_package_is_never_invented(self):
        self.build(FakeVl(describe={"item_type": "ram", "title": "Crucial 16GB DDR4 SODIMM", "brand": "Crucial"}))
        acc, _ = self.upload("Crucial 16GB price:$55")
        uid = acc["units"][0]["unit_id"]
        row = self.row(uid)
        self.assertEqual(row["condition_id"], "USED_GOOD")
        self.assertTrue(row["condition_description"])
        self.assertFalse(row.get("package_weight"))
        self.assertFalse(row.get("package_dimensions"))
        self.assertEqual(self.state(uid), "drafted")
        board = {b["unit_id"]: b for b in self.eng.board()}
        self.assertFalse({"package_weight", "package_dimensions"} & set(board[uid]["missing"]))
        self.assertEqual(self.eng.environ.get("INTAKE_DEFAULT_CONDITION_ID"), None)

    def test_never_calls_ebay_or_lists(self):
        acc, _ = self.upload("Crucial 16GB price:$55")
        uid = acc["units"][0]["unit_id"]
        self.assertNotIn(self.row(uid)["status"], ("ready_to_list", "listed"))
        self.assertFalse(self.row(uid).get("ebay_item_id"))
        self.assertTrue(all(c[0] in ("GET", "POST", "PATCH", "MEDIA", "FETCH", "LIST", "DELETE_MEDIA") for c in self.api.calls))

    def test_sell_and_list_gates_are_not_touched(self):
        before = dict(os.environ)
        self.upload("Crucial 16GB price:$55")
        self.assertEqual(dict(os.environ), before)

    def test_complete_machines_are_individual_skus(self):
        acc, _ = self.upload("Dell Latitude 5400 laptop service tag ABC123 qty:1")
        r = self.row(acc["units"][0]["unit_id"])
        self.assertEqual(r["specs_json"]["listing_policy"], "individual_sku")
        self.assertTrue(r["specs_json"]["never_multi_qty"])
        self.assertEqual(r["item_type"], "machine")

    def test_identical_components_bump_qty_on_one_listing(self):
        acc, _ = self.upload("Crucial 16GB DDR4 sticks qty:3")
        r = self.row(acc["units"][0]["unit_id"])
        self.assertEqual(len(acc["units"]), 1)
        self.assertEqual(r["qty_on_hand"], 3)
        self.assertEqual(r["specs_json"]["listing_policy"], "bump_qty")

    def test_lot_is_one_unit_priced_at_the_lot_factor(self):
        acc, _ = self.upload("lot of 4 ram sticks $100", n=2)
        self.assertEqual(len(acc["units"]), 1)
        r = self.row(acc["units"][0]["unit_id"])
        self.assertTrue(acc["units"][0]["minted_id"].startswith("LOT_DISC_"))
        self.assertEqual(float(r["list_price"]), 96.97)
        self.assertEqual(len(r["media"]), 2)

    def test_multiple_photos_in_one_non_lot_block_are_the_same_item(self):
        acc, _ = self.upload("Dell Latitude 5400", n=4)
        self.assertEqual(len(acc["units"]), 1)
        self.assertEqual(len(self.row(acc["units"][0]["unit_id"])["media"]), 4)
        self.assertEqual(self.vl.detect_calls, 0)

    def test_multiple_components_in_one_photo_are_sold_individually(self):
        self.build(FakeVl(detect=[two_crop_result()]))
        acc, res = self.upload("ram and ssd")
        self.assertEqual(len(res[0].new_units), 1)
        units = [b for b in self.eng.board()]
        self.assertEqual(len(units), 2)
        self.assertEqual(len(self.vl.describe_calls), 2)
        for u in units:
            self.assertEqual(len(u["photos"]), 1)
            self.assertEqual(u["crop_parent"] or u["unit_id"], acc["units"][0]["unit_id"])
        self.assertEqual(sum(1 for u in units if u["crop_parent"]), 1)

    def test_idempotent_re_accept_of_the_same_message_does_not_duplicate_units(self):
        up = make_upload(self.spool, content="ram", images=[sharp_jpeg(1)])
        a = self.eng.accept(up)
        b = self.eng.accept(up)
        self.assertEqual(a["units"][0]["unit_id"], b["units"][0]["unit_id"])
        self.assertEqual(len(self.api.rows), 1)

    def test_vl_disabled_still_creates_a_draft(self):
        self.build(FakeVl(enabled=False))
        acc, res = self.upload("Crucial 16GB price:$55")
        self.assertEqual(self.vl.describe_calls, [])
        uid = acc["units"][0]["unit_id"]
        self.assertTrue(self.row(uid))
        self.assertEqual(self.state(uid), "needs_attention")
        self.assertTrue(any("draft needs a name" in m for m in res[0].messages))
        board = {b["unit_id"]: b for b in self.eng.board()}
        self.assertIn("title", board[uid]["missing"])

    def test_no_photos_block_is_needs_attention_with_a_problem(self):
        acc, res = self.upload("ram qty:2\n---\nssd", n=1)
        ids = [u["unit_id"] for u in acc["units"]]
        board = {b["unit_id"]: b for b in self.eng.board()}
        codes = [p["code"] for b in board.values() for p in b["problems"]]
        self.assertIn("no_photos", codes)
        self.assertEqual(len(ids), 2)

    def test_spool_path_traversal_is_refused(self):
        up = make_upload(self.spool, content="ram", images=[sharp_jpeg(1)])
        up["attachments"][0]["path"] = "/etc/passwd"
        acc = self.eng.accept(up)
        res = self.eng.process_unit(acc["units"][0]["unit_id"])
        self.assertFalse(res.ok)
        self.assertIn("outside spool", res.error)


class SharedPipelineParityTests(Base):
    """Discord units carry the same listing policy / pricing / offer shape as mail units."""

    def mail_body(self, plan):
        calls = []

        def rec(method, url, *, token, body=None, timeout=60):
            calls.append(body)
            return 200, {"ok": True, "written": 1}

        env = {k: v for k, v in os.environ.items() if not k.startswith(("MAIL_INTAKE_", "EBAY_"))}
        env.update(ENV)
        env["MAIL_INTAKE_VERIFY_FILL"] = "0"
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(poller, "http_json", rec):
            poller.maybe_write_units(
                inv_token="t", inv_base="https://api.example/v1", plan=plan, subject="s", key="k", uid=1, message_id="<m>"
            )
        return calls[0]

    def att(self, i):
        return AttachmentMeta(id=i, filename=f"{i}.jpg", content_type="image/jpeg", size_bytes=10)

    def keyset(self, body):
        return {
            "item_type": body["item_type"],
            "status": body["status"],
            "qty_on_hand": body["qty_on_hand"],
            "list_price": float(body["list_price"]) if body.get("list_price") is not None else None,
            "listing_policy": body["specs_json"]["listing_policy"],
            "is_lot": body["specs_json"]["is_lot"],
            "never_multi_qty": body["specs_json"].get("never_multi_qty"),
            "policies": body["ebay_offer"]["listingPolicies"],
            "config_prefix": body["config_key"].split("|")[0],
        }

    def test_lot_parity_with_mail(self):
        plan = plan_lots(subject="s", plain="lot of 4 DDR4 sticks asking $100", html=None, attachments=[self.att("a"), self.att("b")])
        mail = self.keyset(self.mail_body(plan))
        acc, _ = self.upload("lot of 4 DDR4 sticks asking $100", n=2)
        row = self.row(acc["units"][0]["unit_id"])
        disc = self.keyset(row)
        self.assertEqual(disc, mail)

    def test_machine_parity_with_mail(self):
        text = "Dell Latitude 5400 laptop service tag ABC123"
        plan = plan_lots(subject="s", plain=text, html=None, attachments=[self.att("a")])
        mail = self.keyset(self.mail_body(plan))
        acc, _ = self.upload(text)
        disc = self.keyset(self.row(acc["units"][0]["unit_id"]))
        self.assertEqual(disc, mail)


class PhotoProblemTests(Base):
    def problems(self, uid=None):
        """Every open recorded problem (blocking or not); the board lists only the blocking ones."""
        out = {}
        for b in self.eng.board():
            row = self.api.get_unit(b["unit_id"])
            out[b["unit_id"]] = [p["code"] for p in open_problems(intake_meta(row))]
        return out if uid is None else out[uid]

    def blocking(self, uid):
        return [p["code"] for b in self.eng.board() if b["unit_id"] == uid for p in b["problems"]]

    def test_blurry_photo_is_reported_and_names_the_photo(self):
        acc, _ = self.upload("price:$20", images=[blurry_jpeg()])
        uid = acc["units"][0]["unit_id"]
        self.assertEqual(self.problems(uid), ["blurry"])
        detail = [p for p in intake_meta(self.api.get_unit(uid))["problems"]][0]["detail"]
        self.assertIn("photo 1", detail)
        self.assertEqual(self.state(uid), "drafted")
        self.assertEqual(self.blocking(uid), [])

    def test_low_resolution_photo_is_not_a_problem_at_all(self):
        acc, _ = self.upload("price:$20", images=[sharp_jpeg(1, size=100)])
        uid = acc["units"][0]["unit_id"]
        self.assertEqual(self.problems(uid), [])
        self.assertEqual(self.state(uid), "drafted")

    def test_undecodable_photo(self):
        acc, _ = self.upload(images=[b"not an image at all"])
        uid = acc["units"][0]["unit_id"]
        self.assertEqual(self.problems(uid), ["unreadable"])
        self.assertEqual(self.blocking(uid), ["unreadable"])
        self.assertEqual(self.state(uid), "needs_attention")

    def test_no_item_found(self):
        self.build(FakeVl(detect=[(VlDetectResult(ok=True, components=[], provider="f", model="f"), [])]))
        acc, _ = self.upload("price:$20")
        uid = acc["units"][0]["unit_id"]
        self.assertEqual(self.problems(uid), ["no_item"])
        self.assertEqual((self.blocking(uid), self.state(uid)), ([], "drafted"))

    def test_crop_failed(self):
        self.build(FakeVl(detect=[(VlDetectResult(ok=False, components=[], provider="f", model="f", notes=["boom"]), [])]))
        acc, _ = self.upload("price:$20")
        uid = acc["units"][0]["unit_id"]
        self.assertEqual(self.problems(uid), ["crop_failed"])
        self.assertEqual(self.state(uid), "drafted")

    def test_problem_does_not_block_a_complete_draft_from_being_visible(self):
        acc, _ = self.upload("price:$55", images=[blurry_jpeg()])
        uid = acc["units"][0]["unit_id"]
        self.assertEqual(self.state(uid), "drafted")

    def test_a_manual_field_edit_acks_the_problem(self):
        acc, _ = self.upload(images=[blurry_jpeg()])
        uid = acc["units"][0]["unit_id"]
        self.eng.apply_edit(uid, parse_edit_text("price:$20"), by="U1")
        self.assertEqual(self.problems(uid), [])

    def test_retake_clears_the_problem_when_new_photos_are_good(self):
        acc, _ = self.upload("price:$20", images=[blurry_jpeg()])
        uid = acc["units"][0]["unit_id"]
        self.eng.add_photos(uid, spool_files(self.spool, "r", [sharp_jpeg(5)]), "retake", by="U1")
        self.assertEqual(self.problems(uid), [])
        self.assertEqual(self.state(uid), "drafted")

    def test_problem_seq_increases_so_the_gateway_posts_each_once(self):
        acc, _ = self.upload(images=[blurry_jpeg()])
        uid = acc["units"][0]["unit_id"]
        seq1 = [b for b in self.eng.board() if b["unit_id"] == uid][0]["problem_seq"]
        self.eng.add_photos(uid, spool_files(self.spool, "r", [blurry_jpeg()]), "retake", by="U1")
        seq2 = [b for b in self.eng.board() if b["unit_id"] == uid][0]["problem_seq"]
        self.assertGreater(seq2, seq1)


class StepMinimalEditTests(Base):
    def setUp(self):
        super().setUp()
        acc, _ = self.upload("Crucial 16GB price:$55", n=2)
        self.uid = acc["units"][0]["unit_id"]
        self.quiet()

    def test_field_edit_runs_only_the_overrides_step_and_no_vl(self):
        r = self.eng.apply_edit(self.uid, parse_edit_text("qty:4 title:Hello Crucial"), by="U1")
        self.assertTrue(r.ok)
        self.assertEqual(r.steps, ["overrides"])
        self.assertEqual((self.vl.detect_calls, len(self.vl.describe_calls)), (0, 0))
        self.assertEqual(self.api.methods("MEDIA"), [])
        self.assertEqual(self.row(self.uid)["qty_on_hand"], 4)
        self.assertEqual(self.row(self.uid)["title"], "Hello Crucial")
        self.assertEqual(self.state(self.uid), "drafted")

    def test_add_photos_uploads_only_the_new_ones(self):
        r = self.eng.add_photos(self.uid, spool_files(self.spool, "a", [sharp_jpeg(7)]), "add", by="U1")
        self.assertEqual(r.steps, ["media", "images"])
        self.assertEqual(len(self.api.methods("MEDIA")), 1)
        self.assertEqual((self.vl.detect_calls, len(self.vl.describe_calls)), (0, 0))
        self.assertEqual(len(self.row(self.uid)["media"]), 3)

    def test_replace_non_cover_photo_does_not_re_read(self):
        r = self.eng.add_photos(self.uid, spool_files(self.spool, "b", [sharp_jpeg(8)]), "replace", positions=[2], by="U1")
        self.assertEqual(r.steps, ["media", "images"])
        self.assertEqual(len(self.vl.describe_calls), 0)
        self.assertEqual(len(self.row(self.uid)["media"]), 2)

    def test_replace_cover_photo_re_reads_but_does_not_re_crop(self):
        r = self.eng.add_photos(self.uid, spool_files(self.spool, "c", [sharp_jpeg(9)]), "replace", positions=[1], by="U1")
        self.assertIn("read", r.steps)
        self.assertNotIn("crop", r.steps)
        self.assertEqual((self.vl.detect_calls, len(self.vl.describe_calls)), (0, 1))

    def test_retake_all_re_crops_and_re_reads(self):
        r = self.eng.add_photos(self.uid, spool_files(self.spool, "d", [sharp_jpeg(10)]), "retake", by="U1")
        self.assertEqual(r.steps[:2], ["crop", "media"])
        self.assertIn("read", r.steps)
        self.assertEqual(len(self.row(self.uid)["media"]), 1)
        self.assertEqual(self.vl.detect_calls, 1)

    def test_retake_removes_the_old_media(self):
        old = [m["id"] for m in self.row(self.uid)["media"]]
        self.eng.add_photos(self.uid, spool_files(self.spool, "d", [sharp_jpeg(10)]), "retake", by="U1")
        self.assertEqual(sorted(i for _, i in self.api.media_deleted), sorted(old))

    def test_rerun_read_runs_read_only(self):
        r = self.eng.rerun_read(self.uid, by="U1")
        self.assertEqual(r.steps, ["read", "envelope", "write", "verify"])
        self.assertEqual((self.vl.detect_calls, len(self.vl.describe_calls)), (0, 1))
        self.assertEqual(self.api.methods("MEDIA"), [])

    def test_remove_non_cover_photo_does_not_re_read(self):
        r = self.eng.remove_photos(self.uid, [2], by="U1")
        self.assertTrue(r.ok)
        self.assertNotIn("read", r.steps)
        self.assertEqual(len(self.vl.describe_calls), 0)
        self.assertEqual(len(self.row(self.uid)["media"]), 1)

    def test_remove_cover_photo_re_reads_from_the_next_one(self):
        self.eng.remove_photos(self.uid, [1], by="U1")
        self.assertEqual(len(self.vl.describe_calls), 1)

    def test_remove_the_last_photo_leaves_a_needs_attention_unit(self):
        self.eng.remove_photos(self.uid, [1, 2], by="U1")
        self.assertEqual(self.state(self.uid), "needs_attention", "no photo at all stays fatal")

    def test_remove_photo_without_media_delete_route_soft_removes(self):
        self.build(supports_media_delete=False)
        acc, _ = self.upload("Crucial 16GB price:$55", n=2)
        uid = acc["units"][0]["unit_id"]
        r = self.eng.remove_photos(uid, [2], by="U1")
        self.assertTrue(r.ok)
        row = self.eng.board()
        self.assertEqual(len([b for b in row if b["unit_id"] == uid][0]["photos"]), 1)
        self.assertEqual(len(self.row(uid)["ebay_sync_meta"]["intake"]["removed_media"]), 1)

    def test_edits_are_refused_while_the_unit_is_being_processed(self):
        self.eng._set_state(self.uid, "reading")
        r = self.eng.apply_edit(self.uid, parse_edit_text("qty:9"), by="U1")
        self.assertFalse(r.ok)
        self.assertEqual(r.needs, "busy")
        self.assertEqual(self.row(self.uid)["qty_on_hand"], 1)

    def test_edits_to_a_listed_unit_are_refused(self):
        self.row(self.uid)["status"] = "listed"
        self.row(self.uid)["ebay_item_id"] = "123"
        r = self.eng.apply_edit(self.uid, parse_edit_text("qty:9"), by="U1")
        self.assertFalse(r.ok)
        self.assertIn("listed", r.error)

    def test_an_approved_unit_is_locked_for_every_intake_change(self):
        self.row(self.uid)["status"] = "ready_to_list"
        self.assertEqual(self.state(self.uid), "approved")
        before = {k: self.row(self.uid).get(k) for k in ("qty_on_hand", "status", "list_price")}
        n_media = len(self.row(self.uid)["media"])
        self.api.reset_calls()
        results = {
            "edit": self.eng.apply_edit(self.uid, parse_edit_text("qty:9"), by="U1"),
            "rerun": self.eng.rerun_read(self.uid, by="U1"),
            "remove": self.eng.remove_photos(self.uid, [1], by="U1"),
            "split": self.eng.split_unit(self.uid, [1], by="U1"),
            "merge": self.eng.merge_units(self.uid, "OTHER", by="U1"),
            "skip": self.eng.skip_unit(self.uid, by="U1"),
        }
        for name, r in results.items():
            self.assertFalse(r.ok, name)
            self.assertEqual(r.error, "already approved, edit via #listings", name)
            self.assertEqual(r.needs, "locked", name)
        self.assertEqual(self.eng.locked_reason(self.uid), "already approved, edit via #listings")
        self.assertEqual([c for c in self.api.calls if c[0] in ("PATCH", "POST", "DELETE")], [])
        self.assertEqual({k: self.row(self.uid).get(k) for k in before}, before)
        self.assertEqual(len(self.row(self.uid)["media"]), n_media)
        self.assertEqual(self.state(self.uid), "approved")

    def test_an_approved_unit_cannot_be_merged_into_another_item(self):
        acc, _ = self.upload("Kingston 8GB", mid="9100")
        other = acc["units"][0]["unit_id"]
        self.row(other)["status"] = "ready_to_list"
        self.api.reset_calls()
        r = self.eng.merge_units(self.uid, other, by="U1")
        self.assertFalse(r.ok)
        self.assertEqual(r.needs, "locked")
        self.assertIn("already approved", r.error)
        self.assertEqual([c for c in self.api.calls if c[0] in ("PATCH", "POST", "DELETE")], [])

    def test_a_held_unit_can_still_be_edited_and_goes_back_for_review(self):
        self.row(self.uid)["status"] = "held"
        self.assertEqual(self.eng.locked_reason(self.uid), "")
        r = self.eng.apply_edit(self.uid, parse_edit_text("qty:9"), by="U1")
        self.assertTrue(r.ok, r.error)
        self.assertEqual(self.row(self.uid)["status"], "draft")
        self.assertEqual(self.state(self.uid), "drafted")

    def test_pending_approval_status_is_editable_and_shows_as_awaiting(self):
        self.row(self.uid)["status"] = "pending_approval"
        self.assertEqual(self.state(self.uid), "awaiting_thumbs_up")
        self.assertEqual(self.eng.locked_reason(self.uid), "")
        r = self.eng.apply_edit(self.uid, parse_edit_text("qty:7"), by="U1")
        self.assertTrue(r.ok, r.error)
        self.assertEqual(self.row(self.uid)["qty_on_hand"], 7)
        self.assertEqual(self.row(self.uid)["status"], "pending_approval")

    def test_pending_approval_does_not_mask_real_problems(self):
        self.row(self.uid)["status"] = "pending_approval"
        meta = self.row(self.uid)["ebay_sync_meta"]
        meta = meta if isinstance(meta, dict) else {}
        meta.setdefault("intake", {})["state"] = "needs_attention"
        self.row(self.uid)["ebay_sync_meta"] = meta
        self.assertEqual(self.state(self.uid), "needs_attention")

    def test_lot_flip_changes_pricing_without_vl(self):
        r = self.eng.apply_edit(self.uid, parse_edit_text("lot:$200"), by="U1")
        self.assertTrue(r.ok, r.error)
        row = self.row(self.uid)
        self.assertTrue(row["specs_json"]["is_lot"])
        self.assertEqual(len(self.vl.describe_calls), 0)

    def test_bad_values_do_not_change_the_unit(self):
        before = self.row(self.uid)["qty_on_hand"]
        r = self.eng.apply_edit(self.uid, parse_edit_text("qty:abc"), by="U1")
        self.assertEqual(self.row(self.uid)["qty_on_hand"], before)
        self.assertTrue(r.warnings or not r.changed)


class SplitMergeSkipTests(Base):
    def setUp(self):
        super().setUp()
        acc, _ = self.upload("Crucial 16GB price:$55", n=3)
        self.uid = acc["units"][0]["unit_id"]
        self.quiet()

    def test_split_moves_photos_to_a_new_unit_and_reads_only_the_new_one(self):
        r = self.eng.split_unit(self.uid, [3], by="U1")
        self.assertTrue(r.ok, r.error)
        self.assertEqual(len(r.new_units), 1)
        new = r.new_units[0]
        self.assertEqual(len(self.row(self.uid)["media"]), 2)
        self.assertEqual(len(self.row(new)["media"]), 1)
        self.assertEqual(len(self.vl.describe_calls), 1)
        self.assertEqual(self.row(new)["ebay_sync_meta"]["intake"]["split_from"], self.uid)
        self.assertEqual(self.row(new)["source"], "discord")

    def test_split_new_unit_does_not_inherit_overrides(self):
        self.eng.apply_edit(self.uid, parse_edit_text("price:$99 qty:5"), by="U1")
        r = self.eng.split_unit(self.uid, [3], by="U1")
        new = self.row(r.new_units[0])
        self.assertNotIn("intake_overrides", new["ebay_sync_meta"])
        self.assertEqual(new["qty_on_hand"], 1)

    def test_split_needs_photos_left_on_both_sides(self):
        r = self.eng.split_unit(self.uid, [1, 2, 3], by="U1")
        self.assertFalse(r.ok)
        r = self.eng.split_unit(self.uid, [9], by="U1")
        self.assertFalse(r.ok)

    def test_merge_folds_the_other_units_photos_in_and_skips_it(self):
        sp = self.eng.split_unit(self.uid, [3], by="U1")
        new = sp.new_units[0]
        self.quiet()
        r = self.eng.merge_units(self.uid, new, by="U1")
        self.assertTrue(r.ok, r.error)
        self.assertEqual(len(self.row(self.uid)["media"]), 3)
        self.assertEqual(self.state(new), "skipped")
        self.assertEqual(self.row(new)["ebay_sync_meta"]["intake"]["merged_into"], self.uid)
        self.assertEqual(len(self.vl.describe_calls), 0)

    def test_merge_refuses_itself_and_unknown_units(self):
        self.assertFalse(self.eng.merge_units(self.uid, self.uid, by="U1").ok)
        self.assertFalse(self.eng.merge_units(self.uid, "NOPE", by="U1").ok)

    def test_skip_and_restore(self):
        r = self.eng.skip_unit(self.uid, by="U1")
        self.assertEqual(r.state, "skipped")
        self.assertEqual(self.state(self.uid), "skipped")
        self.assertNotEqual(self.row(self.uid)["status"], "listed")
        r = self.eng.restore_unit(self.uid, by="U1")
        self.assertTrue(r.ok)
        self.assertEqual(self.state(self.uid), "drafted")

    def test_skip_during_processing_aborts_the_pipeline(self):
        up = make_upload(self.spool, message_id="77", content="ram", images=[sharp_jpeg(1)])
        acc = self.eng.accept(up)
        uid = acc["units"][0]["unit_id"]
        self.eng.skip_unit(uid, by="U1")
        res = self.eng.process_unit(uid)
        self.assertEqual(self.state(uid), "skipped")
        self.assertEqual(self.vl.describe_calls, [])
        self.assertTrue(res.ok)


class RecoveryTests(Base):
    def test_recover_marks_units_whose_spooled_photos_are_gone_as_needs_attention(self):
        up = make_upload(self.spool, content="ram", images=[sharp_jpeg(1)])
        acc = self.eng.accept(up)
        uid = acc["units"][0]["unit_id"]
        self.eng._set_state(uid, "cropping")
        for p in self.spool.rglob("*.jpg"):
            p.unlink()
        self.assertEqual(self.eng.recover(), [])
        self.assertEqual(self.state(uid), "needs_attention")
        codes = [p["code"] for b in self.eng.board() for p in b["problems"]]
        self.assertEqual(codes, ["error"])

    def test_server_recovery_retries_until_the_units_api_answers(self):
        import discord_intake_server as srv

        calls = {"n": 0}
        real = self.api.list_units

        def flaky(**kw):
            calls["n"] += 1
            if calls["n"] < 3:
                raise OSError("api down")
            return real(**kw)

        self.api.list_units = flaky
        up = make_upload(self.spool, content="ram price:$5", images=[sharp_jpeg(1)])
        acc = self.eng.accept(up)
        self.eng._set_state(acc["units"][0]["unit_id"], "reading")
        h = srv.Handlers(self.eng, srv.SyncExecutor())
        t = srv.start_recovery(self.eng, h, retry_s=0, sleep=lambda s: None)
        t.join(5)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(self.state(acc["units"][0]["unit_id"]), "drafted")


class BoardTests(Base):
    def test_board_lists_units_with_state_missing_and_thread(self):
        self.build(FakeVl(detect=[two_crop_result()]))
        acc, _ = self.upload("ram price:$5")
        first = acc["units"][0]["unit_id"]
        self.eng.bind(first, {"thread_id": "T1", "card_message_id": "M1"})
        board = {b["unit_id"]: b for b in self.eng.board()}
        self.assertEqual(len(board), 2)
        self.assertEqual(board[first]["thread_id"], "T1")
        self.assertEqual(board[first]["card_message_id"], "M1")
        for b in board.values():
            self.assertIn(b["state"], ("drafted", "needs_attention"))
            self.assertIsInstance(b["missing"], list)

    def test_board_uses_the_units_api_list_only(self):
        self.upload("ram price:$5")
        self.api.reset_calls()
        self.eng.board()
        self.assertEqual([c[0] for c in self.api.calls], ["LIST"])
        self.assertEqual(self.api.calls[0][1], "discord")

    def test_board_ignores_other_sources(self):
        self.api.rows["MAIL_1"] = {"id": 1, "unit_id": "MAIL_1", "source": "mail", "ebay_sync_meta": {}, "media": []}
        self.assertEqual(self.eng.board(), [])

    def test_effective_state_is_derived_from_the_units_status(self):
        acc, _ = self.upload("Crucial 16GB price:$55")
        uid = acc["units"][0]["unit_id"]
        self.row(uid)["status"] = "ready_to_list"
        self.assertEqual(self.state(uid), "approved")
        self.row(uid)["status"] = "held"
        self.assertEqual(self.state(uid), "held")
        self.row(uid)["status"] = "listed"
        self.assertEqual(self.state(uid), "listed")

    def test_bind_only_accepts_gateway_bookkeeping_keys_and_states(self):
        acc, _ = self.upload("Crucial 16GB price:$55")
        uid = acc["units"][0]["unit_id"]
        self.assertTrue(self.eng.bind(uid, {"state": "awaiting_thumbs_up", "draft_message_id": "D1", "title": "pwn"})["ok"])
        self.assertEqual(self.state(uid), "awaiting_thumbs_up")
        self.assertNotEqual(self.row(uid)["title"], "pwn")
        self.assertFalse(self.eng.bind(uid, {"state": "listed"})["ok"])

    def test_recover_requeues_units_stuck_mid_pipeline(self):
        up = make_upload(self.spool, content="ram", images=[sharp_jpeg(1)])
        acc = self.eng.accept(up)
        uid = acc["units"][0]["unit_id"]
        self.eng._set_state(uid, "reading")
        self.assertEqual(self.eng.recover(), [uid])
        self.eng.process_unit(uid)
        self.assertEqual(self.eng.recover(), [])


class DuplicatePhotoGuardTests(Base):
    def enable_guard(self):
        self.eng.environ = {**ENV, "INTAKE_DUPLICATE_GUARD_ENABLED": "1"}

    def test_same_cover_photo_in_a_later_message_is_not_created_again(self):
        self.enable_guard()
        first = self.eng.accept(make_upload(self.spool, message_id="9101", content="ram", images=[sharp_jpeg(1)]))
        self.assertFalse(first["units"][0].get("error"))
        second = self.eng.accept(make_upload(self.spool, message_id="9102", content="ram", images=[sharp_jpeg(1)]))
        self.assertIn("duplicate photos", second["units"][0]["error"])
        self.assertIn(first["units"][0]["unit_id"], second["units"][0]["error"])
        self.assertEqual(len(self.api.rows), 1)
        self.assertFalse(second["ok"])

    def test_rejected_or_sold_units_do_not_block_a_restock_repost(self):
        self.enable_guard()
        first = self.eng.accept(make_upload(self.spool, message_id="9101", content="ram", images=[sharp_jpeg(1)]))
        uid = first["units"][0]["unit_id"]
        self.api._find(uid)["status"] = "held"
        second = self.eng.accept(make_upload(self.spool, message_id="9102", content="ram", images=[sharp_jpeg(1)]))
        self.assertFalse(second["units"][0].get("error"))
        self.assertEqual(len(self.api.rows), 2)


if __name__ == "__main__":
    unittest.main()


NULL_ID = {"null_unit_id": True}


class NullUnitIdAcceptTests(Base):
    """Live units have unit_id NULL: the numeric id returned by POST is the working key everywhere."""

    api_kw = NULL_ID

    def test_accept_returns_the_numeric_id_as_the_unit_key(self):
        up = make_upload(self.spool, message_id="9100", content="Crucial 16GB price:$55", images=[sharp_jpeg(1)])
        acc = self.eng.accept(up)
        u = acc["units"][0]
        self.assertTrue(u["unit_id"].isdigit(), u)
        self.assertTrue(u["minted_id"].startswith("ITEM_DISC_"))
        self.assertIsNone(self.api._find(u["unit_id"])["unit_id"])

    def test_no_request_after_post_uses_the_minted_unit_id(self):
        acc, _ = self.upload("Crucial 16GB price:$55", n=2)
        minted = acc["units"][0]["minted_id"]
        later = [c for c in self.api.calls if c[0] in ("PATCH", "MEDIA", "DELETE_MEDIA")]
        self.assertTrue(later)
        self.assertTrue(all(c[1].isdigit() for c in later), later)
        self.assertEqual([c for c in self.api.methods("PATCH") if c[1] == minted], [])

    def test_board_and_recover_report_numeric_refs(self):
        acc, _ = self.upload("Crucial 16GB price:$55")
        ref = acc["units"][0]["unit_id"]
        board = self.eng.board()
        self.assertEqual([b["unit_id"] for b in board], [ref])
        self.assertIsNone(board[0]["minted_id"])
        self.assertEqual(board[0]["id"], int(ref))
        self.eng._set_state(ref, "reading")
        self.assertEqual(self.eng.recover(), [ref])

    def test_pipeline_reaches_drafted_and_overrides_are_recorded(self):
        acc, results = self.upload("Crucial 16GB price:$55 qty:3")
        ref = acc["units"][0]["unit_id"]
        self.assertTrue(results[0].ok, results[0].error)
        self.assertEqual(self.state(ref), "drafted")
        self.assertEqual(self.row(ref)["qty_on_hand"], 3)
        self.assertIn("qty_on_hand", self.row(ref)["ebay_sync_meta"]["intake_overrides"])

    def test_vl_crops_create_sibling_units_keyed_by_numeric_id(self):
        self.build(FakeVl(detect=[two_crop_result()]))
        acc, results = self.upload("ram and ssd price:$5", n=1)
        ref = acc["units"][0]["unit_id"]
        sib = results[0].new_units
        self.assertEqual(len(sib), 1)
        self.assertTrue(sib[0].isdigit())
        self.assertEqual(self.row(sib[0])["ebay_sync_meta"]["intake"]["crop_parent"], ref)
        self.assertEqual(self.row(sib[0])["ebay_sync_meta"]["intake"]["parent_unit"], ref)


class AcceptAndPipelineNullIdTests(AcceptAndPipelineTests):
    api_kw = NULL_ID


class PhotoProblemNullIdTests(PhotoProblemTests):
    api_kw = NULL_ID


class StepMinimalEditNullIdTests(StepMinimalEditTests):
    api_kw = NULL_ID


class SplitMergeSkipNullIdTests(SplitMergeSkipTests):
    api_kw = NULL_ID


class RecoveryNullIdTests(RecoveryTests):
    api_kw = NULL_ID


class BoardNullIdTests(BoardTests):
    api_kw = NULL_ID
