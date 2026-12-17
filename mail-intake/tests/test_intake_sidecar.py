"""The intake never PATCHes ebay_sync_meta (the live API 4025s on it): bookkeeping lives in a sidecar, scalars land, failures are loud."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_vl  # noqa: E402
import discord_intake_server as srv_mod  # noqa: E402
from agent_vl import AgentQueue, AgentRunner  # noqa: E402
from discord_intake import IntakeEngine, effective_state, intake_meta  # noqa: E402
from intake_helpers import ENV, FakeVl, make_upload, sharp_jpeg  # noqa: E402
from intake_state import MetaStore, SidecarApi, sidecar_key  # noqa: E402
from live_units_server import LiveUnitsServer  # noqa: E402
from mail_intake_poller import load_dotenv  # noqa: E402
from test_agent_vl import Clock, FakeClient  # noqa: E402
from units_api import UnitsApi  # noqa: E402

LIVE = dict(drop_cols=("unit_id", "sku", "config_key"), meta_4025=True, hide_media_in_list=True)


def make(srv, *, agents=None, state=None):
    api = UnitsApi("https://api.test/v1", "t", http=srv.http, multipart=srv.multipart, fetch=srv.fetch, sleep=lambda s: None, log=lambda m: None)
    store = MetaStore(state or Path(tempfile.mkdtemp()))
    side = SidecarApi(api, store, log=lambda m: None)
    spool = Path(tempfile.mkdtemp())
    return IntakeEngine(side, FakeVl() if agents is None else None, environ=ENV, spool_dir=spool, agents=agents), side, spool


def seed(srv, n=5):
    for i in range(n):
        srv.seed(**{"source": "ebay", "source_item_id": f"old-{i}", "title": f"old {i}"})


def meta_patches(srv):
    return [p for p in srv.patches if "ebay_sync_meta" in p]


class SidecarPipeline(unittest.TestCase):
    def test_upload_to_draft_against_a_server_that_4025s_on_meta(self):
        srv = LiveUnitsServer(**LIVE)
        seed(srv)
        eng, api, spool = make(srv)
        acc = eng.accept(make_upload(spool, message_id="9001", content="qty:2 price:$40", images=[sharp_jpeg(1)]))
        self.assertTrue(acc["ok"], acc)
        key = acc["units"][0]["unit_id"]
        res = eng.process_unit(key)
        self.assertTrue(res.ok, (res.error, res.steps))
        self.assertIn("write", res.steps)
        self.assertIn("media", res.steps)
        row = srv.rows[int(api.path_key(key))]
        self.assertEqual((row["qty_on_hand"], len(row["media"])), (2, 1))
        self.assertEqual(meta_patches(srv), [], "no PATCH ever carried ebay_sync_meta")
        board = {b["unit_id"]: b for b in eng.board()}
        self.assertEqual(len(board[key]["photos"]), 1, "photos show although the list API hides nested media")
        self.assertIn(board[key]["state"], ("drafted", "needs_attention"))
        self.assertEqual(board[key]["state"], "drafted")
        self.assertEqual(board[key]["qty_on_hand"], 2)
        self.assertEqual(api.store.read(sidecar_key(row))["intake"]["photos_attached"], 1)

    def test_state_survives_a_worker_restart(self):
        srv = LiveUnitsServer(**LIVE)
        state = Path(tempfile.mkdtemp())
        eng, api, spool = make(srv, state=state)
        acc = eng.accept(make_upload(spool, message_id="9002", content="qty:1 price:$40", images=[sharp_jpeg(2)]))
        key = acc["units"][0]["unit_id"]
        eng.process_unit(key)
        eng2, _, _ = make(srv, state=state)
        board = {b["unit_id"]: b for b in eng2.board()}
        self.assertEqual(board[key]["state"], "drafted")
        self.assertEqual(len(board[key]["photos"]), 1)
        eng2.bind(key, {"thread_id": "T9", "card_message_id": "C9"})
        self.assertEqual({b["unit_id"]: b for b in eng2.board()}[key]["thread_id"], "T9")
        self.assertEqual(meta_patches(srv), [])

    def test_envelope_columns_are_best_effort_and_never_fail_the_unit(self):
        srv = LiveUnitsServer(drop_cols=("unit_id", "sku", "config_key"), json_objects_4025=True)
        eng, api, spool = make(srv)
        acc = eng.accept(make_upload(spool, message_id="9003", content="qty:3 price:$40", images=[sharp_jpeg(3)]))
        key = acc["units"][0]["unit_id"]
        res = eng.process_unit(key)
        self.assertTrue(res.ok, (res.error, res.steps))
        row = srv.rows[int(api.path_key(key))]
        self.assertEqual((row["qty_on_hand"], len(row["media"])), (3, 1))
        self.assertEqual({b["unit_id"]: b for b in eng.board()}[key]["state"], "drafted")

    def test_legacy_unit_with_server_side_meta_is_migrated_not_rewritten(self):
        srv = LiveUnitsServer(**LIVE)
        legacy = srv.seed(source="discord", source_item_id="discord-8000-item-1", title="", qty_on_hand=1,
                          ebay_sync_meta={"intake": {"channel": "discord", "state": "received", "label": "item-1", "upload_message_id": "8000"}})
        legacy["ebay_sync_meta"] = json.dumps({"intake": {"channel": "discord", "state": "received", "label": "item-1", "upload_message_id": "8000"}})
        eng, api, spool = make(srv)
        nid = str(legacy["id"])
        board = {b["unit_id"]: b for b in eng.board()}
        self.assertEqual(board[nid]["state"], "received")
        eng.bind(nid, {"thread_id": "T63", "card_message_id": "C63"})
        eng.bind(nid, {"thread_id": "T63", "card_message_id": "C63"})  # idempotent
        board = {b["unit_id"]: b for b in eng.board()}
        self.assertEqual((board[nid]["thread_id"], board[nid]["state"], board[nid]["label"]), ("T63", "received", "item-1"))
        eng.skip_unit(nid, by="u")
        self.assertEqual({b["unit_id"]: b for b in eng.board()}[nid]["state"], "skipped")
        self.assertEqual(srv.rows[int(nid)]["status"], "held")
        self.assertEqual(meta_patches(srv), [])

    def test_non_discord_rows_are_untouched(self):
        srv = LiveUnitsServer(drop_cols=("unit_id",))
        row = srv.seed(source="mail", source_item_id="mail-1", ebay_sync_meta={"x": 1})
        _, api, _ = make(srv)
        self.assertEqual(sidecar_key(row), "")
        api.patch_unit(str(row["id"]), {"ebay_sync_meta": {"x": 2}})
        self.assertIn("ebay_sync_meta", srv.patches[-1])


class AgentEnqueue(unittest.TestCase):
    def test_job_is_queued_even_though_every_meta_write_would_4025(self):
        srv = LiveUnitsServer(**LIVE)
        q = AgentQueue(Path(tempfile.mkdtemp()))
        eng, api, spool = make(srv, agents=q)
        acc = eng.accept(make_upload(spool, message_id="9100", content="Crucial 16GB price:$55", images=[sharp_jpeg(1)]))
        key = acc["units"][0]["unit_id"]
        res = eng.process_unit(key)
        self.assertEqual(res.needs, "agent")
        self.assertEqual(q.counts()["queued"], 1)
        board = {b["unit_id"]: b for b in eng.board()}
        self.assertEqual(board[key]["agent"]["state"], "queued")
        self.assertIn(board[key]["state"], ("cropping", "reading"))
        resumed = []
        clock = Clock()
        runner = AgentRunner(q, FakeClient(), concurrency=2, timeout_s=100, clock=clock, backoff=lambda a: 5.0,
                             on_event=lambda kind, job: resumed.extend(eng.handle_agent_event(kind, job)))
        runner.tick()
        runner.tick()
        out = [eng.process_unit(u) for u in resumed]
        self.assertEqual(out[0].state, "drafted")
        self.assertEqual(srv.rows[int(api.path_key(key))]["title"], "Crucial 16GB DDR4-3200 SODIMM CT16G4SFRA32A")
        self.assertEqual(meta_patches(srv), [])


class LoudFailures(unittest.TestCase):
    def handlers(self, srv, **kw):
        eng, api, spool = make(srv)
        return srv_mod.Handlers(eng, executor=srv_mod.SyncExecutor(), **kw), eng, api, spool

    def test_a_crashing_pipeline_puts_the_reason_on_the_card(self):
        srv = LiveUnitsServer(**LIVE)
        h, eng, api, spool = self.handlers(srv)
        acc = eng.accept(make_upload(spool, message_id="9200", content="qty:1 price:$40", images=[sharp_jpeg(1)]))
        key = acc["units"][0]["unit_id"]
        err = io.StringIO()
        with mock.patch.object(eng, "process_unit", side_effect=MemoryError("boom")), redirect_stderr(err):
            h.submit_unit(key)
        self.assertIn("process_unit raised", err.getvalue())
        b = {x["unit_id"]: x for x in eng.board()}[key]
        self.assertEqual(b["state"], "needs_attention")
        self.assertTrue(any("worker crashed" in (p["detail"] or "") for p in b["problems"]), b["problems"])
        self.assertEqual(h.pending()["in_flight"], 0)

    def test_failures_inside_the_pipeline_are_marked_and_logged(self):
        srv = LiveUnitsServer(**LIVE)
        h, eng, api, spool = self.handlers(srv)
        acc = eng.accept(make_upload(spool, message_id="9201", content="qty:1 price:$40", images=[sharp_jpeg(1)]))
        key = acc["units"][0]["unit_id"]
        for p in spool.rglob("*.jpg"):
            p.unlink()  # the spooled photo vanished
        err = io.StringIO()
        with redirect_stderr(err):
            h.submit_unit(key)
        self.assertIn("FAILED", err.getvalue())
        b = {x["unit_id"]: x for x in eng.board()}[key]
        self.assertEqual(b["state"], "needs_attention")

    def test_orphan_sweep_requeues_received_units_nothing_is_processing(self):
        srv = LiveUnitsServer(**LIVE)
        t = [1000.0]
        h, eng, api, spool = self.handlers(srv, clock=lambda: t[0])
        acc = eng.accept(make_upload(spool, message_id="9202", content="qty:2 price:$40", images=[sharp_jpeg(2)]))
        key = acc["units"][0]["unit_id"]
        self.assertEqual(h.sweep_orphans(stall_s=120.0), [], "a fresh 'received' unit is not an orphan yet")
        # pretend the unit was accepted long ago and nothing ever processed it
        side = api.store.read("discord-9202-item-1")
        side["intake"]["state_at"] = "2020-01-01T00:00:00Z"
        api.store.write("discord-9202-item-1", side)
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(h.sweep_orphans(stall_s=120.0), [key])
        self.assertIn("nothing processing it", err.getvalue())
        self.assertEqual({x["unit_id"]: x for x in eng.board()}[key]["state"], "drafted")

    def test_pool_saturation_is_reported(self):
        srv = LiveUnitsServer(**LIVE)
        t = [1000.0]
        h, eng, api, spool = self.handlers(srv, clock=lambda: t[0])
        h.jobs["U1"] = {"queued": 1000.0, "started": 0.0, "again": 0.0}
        t[0] = 2000.0
        err = io.StringIO()
        with redirect_stderr(err):
            h.sweep_orphans(stall_s=120.0)
        self.assertIn("waited 1000s for a free worker", err.getvalue())

    def test_event_during_a_run_triggers_one_more_pass(self):
        srv = LiveUnitsServer(**LIVE)
        h, eng, api, spool = self.handlers(srv)
        calls = []

        def fake(uid):
            calls.append(uid)
            if len(calls) == 1:
                h.submit_unit(uid)  # an agent event arrives mid-run
            return mock.Mock(ok=True, state="drafted", steps=[], error="")

        with mock.patch.object(eng, "process_unit", side_effect=fake), redirect_stderr(io.StringIO()):
            h.submit_unit("U9")
        self.assertEqual(calls, ["U9", "U9"])


class WorkerConfig(unittest.TestCase):
    def test_cursor_agent_without_a_key_is_a_loud_error_on_the_card(self):
        env = {"MAIL_INTAKE_VL_PROVIDER": "cursor_agent", "INTAKE_SPOOL_DIR": tempfile.mkdtemp(), "S_MART_API_TOKEN": "t"}
        eng = srv_mod.build_engine(env)
        self.assertIsNone(eng.agents)
        self.assertTrue(any("CURSOR_API_KEY" in e for e in eng.config_errors))
        self.assertTrue(hasattr(eng.api, "store"), "sidecar store is the default")
        cfg = srv_mod.engine_config(eng)
        self.assertEqual((cfg["cursor_api_key"], cfg["agent_queue_active"], cfg["meta_store"]), (False, False, "sidecar"))
        srv = LiveUnitsServer(**LIVE)
        eng2, api, spool = make(srv)
        eng2.config_errors = list(eng.config_errors)
        acc = eng2.accept(make_upload(spool, message_id="9300", content="qty:1 price:$40", images=[sharp_jpeg(1)]))
        key = acc["units"][0]["unit_id"]
        res = eng2.process_unit(key)
        self.assertFalse(res.ok)
        b = {x["unit_id"]: x for x in eng2.board()}[key]
        self.assertEqual(b["state"], "needs_attention")
        self.assertTrue(any("CURSOR_API_KEY" in (p["detail"] or "") for p in b["problems"]))

    def test_config_with_key_builds_the_queue_and_never_exposes_the_value(self):
        d = tempfile.mkdtemp()
        env = {"MAIL_INTAKE_VL_PROVIDER": "cursor_agent", "CURSOR_API_KEY": "crsr_secret_value", "INTAKE_SPOOL_DIR": d + "/spool",
               "INTAKE_AGENT_QUEUE_DIR": d + "/q", "S_MART_API_TOKEN": "t"}
        eng = srv_mod.build_engine(env)
        self.assertIsNotNone(eng.agents)
        self.assertEqual(eng.config_errors, [])
        self.assertNotIn("crsr_secret_value", json.dumps(srv_mod.engine_config(eng)))
        self.assertEqual(Path(srv_mod.engine_config(eng)["state_dir"]), Path(d) / "state")

    def test_dotenv_reads_export_quotes_and_inline_comments(self):
        p = Path(tempfile.mkdtemp()) / ".env"
        p.write_text('export CURSOR_API_KEY_T1=abc\nMAIL_T2="cursor_agent"  \nQ_T3=/x/y # note\n# c\nBAD LINE\n', encoding="utf-8")
        with mock.patch.dict(os.environ, {}, clear=False):
            load_dotenv(p)
            self.assertEqual((os.environ["CURSOR_API_KEY_T1"], os.environ["MAIL_T2"], os.environ["Q_T3"]), ("abc", "cursor_agent", "/x/y"))
            for k in ("CURSOR_API_KEY_T1", "MAIL_T2", "Q_T3"):
                os.environ.pop(k, None)


if __name__ == "__main__":
    unittest.main()
