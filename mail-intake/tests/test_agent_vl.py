"""cursor_agent provider: schema, durable queue, runner (retries / concurrency / priority), engine + mail gate.

Fully offline: the Cloud Agents API is a fake client / fake HTTP function, never the network.
"""

import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import agent_vl  # noqa: E402
import mail_intake_poller as poller  # noqa: E402
from agent_vl import (  # noqa: E402
    AgentApiError,
    AgentQueue,
    AgentRunner,
    AgentVl,
    CursorAgentsClient,
    SchemaError,
    enqueue_block,
    parse_result_text,
    validate_result,
)
from discord_intake import IntakeEngine, effective_state  # noqa: E402
from intake_helpers import ENV, FakeUnitsApi, make_upload, sharp_jpeg  # noqa: E402
from lot_rules import AttachmentMeta, plan_lots  # noqa: E402

SECRET = "crsr_test_secret_value_123"


def item(**kw):
    base = {
        "label": "DDR4 stick",
        "photo_numbers": [1],
        "crop_box": None,
        "item_type": "ram",
        "is_lot": False,
        "title": "Crucial 16GB DDR4-3200 SODIMM CT16G4SFRA32A",
        "brand": "Crucial",
        "mpn": "CT16G4SFRA32A",
        "upc": None,
        "aspects": {"Type": ["DDR4 SDRAM"], "Capacity": ["16 GB"]},
        "condition_id": "USED_GOOD",
        "condition_description": "Light wear, tested.",
        "description_text": "16GB DDR4 laptop memory module.",
        "package": {"weight": {"value": 1, "unit": "OUNCE"}, "dimensions": {"length": 6, "width": 3, "height": 1, "unit": "INCH"}},
        "confidence": 0.9,
    }
    base.update(kw)
    return base


def result(n=1, items=None, quality="ok", **kw):
    return {
        "version": 1,
        "photos": [{"n": i, "quality": quality if i == 1 else "ok", "note": None} for i in range(1, n + 1)],
        "items": [item()] if items is None else items,
        "notes": None,
        **kw,
    }


class SchemaTests(unittest.TestCase):
    def test_valid_result_normalizes_and_drops_unknown_keys(self):
        r = result()
        r["items"][0]["evil"] = "x"
        r["extra"] = 1
        out = validate_result(r, n_photos=1)
        self.assertNotIn("evil", out["items"][0])
        self.assertNotIn("extra", out)
        self.assertEqual(out["items"][0]["package"]["weight"], {"value": 1.0, "unit": "OUNCE"})

    def test_rejects_wrong_enum_type_and_range(self):
        for mut, needle in (
            (lambda r: r["items"][0].update(item_type="toaster"), "item_type"),
            (lambda r: r["items"][0].update(condition_id="MINT"), "condition_id"),
            (lambda r: r["items"][0].update(is_lot="no"), "is_lot"),
            (lambda r: r["items"][0].update(confidence=3), "confidence"),
            (lambda r: r["items"][0].update(photo_numbers=[2]), "photo_numbers"),
            (lambda r: r["items"][0].update(package={"weight": {"value": -1, "unit": "OUNCE"}}), "package.weight"),
            (lambda r: r.update(version=2), "version"),
            (lambda r: r.update(photos=[]), "photos"),
        ):
            r = result()
            mut(r)
            with self.assertRaises(SchemaError) as cm:
                validate_result(r, n_photos=1)
            self.assertIn(needle, str(cm.exception))

    def test_every_photo_needs_a_quality_entry(self):
        r = result(n=3)
        r["photos"] = r["photos"][:2]
        with self.assertRaises(SchemaError) as cm:
            validate_result(r, n_photos=3)
        self.assertIn("missing entries", str(cm.exception))

    def test_several_items_in_one_photo_need_crop_boxes(self):
        two = [item(label="a"), item(label="b", item_type="ssd")]
        with self.assertRaises(SchemaError) as cm:
            validate_result(result(items=two), n_photos=1)
        self.assertIn("crop_box", str(cm.exception))
        two[0]["crop_box"], two[1]["crop_box"] = [0, 0, 0.5, 1], [0.5, 0, 1, 1]
        self.assertEqual(len(validate_result(result(items=two), n_photos=1)["items"]), 2)

    def test_bad_crop_boxes_are_rejected(self):
        for box in ([0.6, 0, 0.5, 1], [0, 0, 2, 1], [0, 0, 1], "all"):
            with self.assertRaises(SchemaError):
                validate_result(result(items=[item(crop_box=box)]), n_photos=1)

    def test_a_lot_is_exactly_one_item(self):
        two = [item(is_lot=True), item(is_lot=True)]
        with self.assertRaises(SchemaError):
            validate_result(result(n=2, items=two), n_photos=2, is_lot=True)
        self.assertEqual(len(validate_result(result(n=2, items=[item(is_lot=True, photo_numbers=[1, 2])]), n_photos=2, is_lot=True)["items"]), 1)

    def test_no_item_needs_a_flagged_photo(self):
        with self.assertRaises(SchemaError):
            validate_result(result(items=[]), n_photos=1)
        out = validate_result(result(items=[], quality="no_item"), n_photos=1)
        self.assertEqual(out["items"], [])

    def test_parse_accepts_fenced_json_and_rejects_prose(self):
        txt = "Here you go:\n```json\n" + json.dumps(result()) + "\n```"
        self.assertEqual(parse_result_text(txt, n_photos=1)["items"][0]["brand"], "Crucial")
        for bad in ("", "I could not read it", "{not json}"):
            with self.assertRaises(SchemaError):
                parse_result_text(bad, n_photos=1)

    def test_enrichment_shape_matches_describe_item(self):
        enr = agent_vl.item_to_enrichment(validate_result(result(), n_photos=1)["items"][0])
        self.assertEqual(enr["brand"], "Crucial")
        self.assertEqual(enr["aspects"]["Capacity"], ["16 GB"])
        self.assertEqual(enr["package"]["dimensions"]["unit"], "INCH")
        self.assertNotIn("upc", enr)


class FakeHttp:
    def __init__(self):
        self.calls = []
        self.status = 200
        self.body = {"agent": {"id": "bc-1"}, "run": {"id": "run-1"}}

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, headers, json.loads(body) if body else None))
        return self.status, json.dumps(self.body).encode()


class ClientTests(unittest.TestCase):
    def test_create_agent_is_repo_less_basic_auth_with_images(self):
        http = FakeHttp()
        c = CursorAgentsClient(SECRET, "https://api.test", http=http)
        c.create_agent(prompt="p", images=[{"data": "QQ==", "mimeType": "image/jpeg"}], agent_id="bc-abc", name="n", model="m1")
        method, url, headers, body = http.calls[0]
        self.assertEqual((method, url), ("POST", "https://api.test/v1/agents"))
        self.assertEqual(headers["Authorization"], "Basic " + base64.b64encode(f"{SECRET}:".encode()).decode())
        self.assertEqual(body["agentId"], "bc-abc")
        self.assertEqual(body["prompt"]["images"], [{"data": "QQ==", "mimeType": "image/jpeg"}])
        self.assertNotIn("repos", body)
        self.assertEqual(body["model"], {"id": "m1"})

    def test_errors_carry_status_and_code_but_never_the_key(self):
        http = FakeHttp()
        http.status, http.body = 401, {"error": {"code": "unauthorized", "message": "bad key"}}
        c = CursorAgentsClient(SECRET, "https://api.test", http=http)
        with self.assertRaises(AgentApiError) as cm:
            c.get_agent("bc-1")
        self.assertEqual((cm.exception.status, cm.exception.code), (401, "unauthorized"))
        self.assertNotIn(SECRET, str(cm.exception))
        self.assertFalse(cm.exception.transient)

    def test_missing_key_is_an_error(self):
        with self.assertRaises(AgentApiError):
            CursorAgentsClient("", "https://api.test", http=FakeHttp())


class FakeClient:
    """In-memory Cloud Agents API: runs finish on the next poll with ``reply(prompt)``."""

    def __init__(self, reply=None):
        self.reply = reply or (lambda prompt, n: json.dumps(result(n)))
        self.created = []
        self.agents = {}
        self.polls = 0
        self.deleted = []
        self.cancelled = []
        self.fail_create = None
        self.run_status = "FINISHED"

    def create_agent(self, *, prompt, images, agent_id, name, model=""):
        if self.fail_create:
            raise self.fail_create
        if agent_id in self.agents:
            raise AgentApiError(409, "agent_id_conflict", "exists")
        self.agents[agent_id] = {"prompt": prompt, "n": len(images)}
        self.created.append({"agent_id": agent_id, "prompt": prompt, "images": images, "name": name, "model": model})
        return {"agent": {"id": agent_id, "latestRunId": f"run-{agent_id}"}, "run": {"id": f"run-{agent_id}"}}

    def get_agent(self, agent_id):
        return {"id": agent_id, "latestRunId": f"run-{agent_id}"}

    def get_run(self, agent_id, run_id):
        self.polls += 1
        a = self.agents[agent_id]
        if self.run_status != "FINISHED":
            return {"status": self.run_status}
        return {"status": "FINISHED", "result": self.reply(a["prompt"], a["n"])}

    def cancel_run(self, agent_id, run_id):
        self.cancelled.append(agent_id)

    def delete_agent(self, agent_id, run_id=""):
        self.deleted.append(agent_id)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def photos(*seeds):
    return [{"name": f"p{s}.jpg", "content_type": "image/jpeg", "data": sharp_jpeg(s)} for s in seeds]


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.clock = Clock()
        self.q = AgentQueue(self.dir, clock=self.clock)

    def enq(self, seeds=(1,), source="discord", owner=None, **kw):
        return enqueue_block(self.q, photos=photos(*seeds), context_text="ram", item_type="", is_lot=False, source=source, owner=owner or {"kind": "discord", "unit": "7"}, **kw)

    def test_enqueue_is_idempotent_and_collects_owners(self):
        a = self.enq()
        b = self.enq(owner={"kind": "discord", "unit": "8"})
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(len(self.q.all()), 1)
        self.assertEqual([o["unit"] for o in self.q.get(a["id"])["owners"]], ["7", "8"])

    def test_nonce_and_skip_fields_make_a_new_job(self):
        a = self.enq()
        self.assertNotEqual(a["id"], self.enq(nonce=1)["id"])
        self.assertNotEqual(a["id"], self.enq(skip_fields="title")["id"])
        self.assertNotEqual(a["id"], self.enq(seeds=(1, 2))["id"])

    def test_survives_restart(self):
        a = self.enq()
        q2 = AgentQueue(self.dir, clock=self.clock)
        self.assertEqual(q2.get(a["id"])["state"], "queued")
        self.assertEqual(q2.counts()["queued"], 1)
        self.assertTrue(all(Path(f["path"]).exists() for f in q2.get(a["id"])["files"]))

    def test_priority_values(self):
        self.assertEqual(self.enq(source="discord")["priority"], 0)
        self.assertEqual(self.enq(seeds=(2,), source="mail", owner={"kind": "mail", "key": "k"})["priority"], 1)

    def test_more_than_five_photos_are_sampled(self):
        j = self.enq(seeds=tuple(range(1, 9)))
        self.assertEqual(j["n_photos"], 5)
        self.assertEqual(j["total_photos"], 8)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.clock = Clock()
        self.q = AgentQueue(self.dir, clock=self.clock)
        self.client = FakeClient()
        self.events = []
        self.runner = AgentRunner(
            self.q, self.client, concurrency=2, timeout_s=100, clock=self.clock, backoff=lambda a: 10.0 * a,
            on_event=lambda k, j: self.events.append((k, j["id"], j.get("state"))),
        )

    def enq(self, seed, source="discord", **kw):
        owner = {"kind": source, "unit": str(seed)}
        return enqueue_block(self.q, photos=photos(seed), context_text="", item_type="", is_lot=False, source=source, owner=owner, **kw)

    def test_happy_path_launch_poll_done(self):
        j = self.enq(1)
        self.runner.tick()
        self.assertEqual(self.q.get(j["id"])["state"], "running")
        self.assertEqual(len(self.client.created[0]["images"]), 1)
        self.assertEqual(self.client.created[0]["images"][0]["mimeType"], "image/jpeg")
        self.runner.tick()
        done = self.q.get(j["id"])
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["result"]["items"][0]["brand"], "Crucial")
        self.assertEqual([e[0] for e in self.events], ["launched", "done"])
        self.assertEqual(self.client.deleted, [done["agent_id"]])

    def test_concurrency_cap_and_discord_first(self):
        mail = [self.enq(i, source="mail") for i in (1, 2, 3)]
        discord = self.enq(9, source="discord")
        self.runner.tick()
        running = {j["id"] for j in self.q.all() if j["state"] == "running"}
        self.assertEqual(len(running), 2)
        self.assertIn(discord["id"], running)
        self.assertEqual(sum(1 for j in self.q.all() if j["state"] == "queued"), 2)
        self.runner.tick()  # both finish, next two start
        self.runner.tick()
        self.runner.tick()
        self.assertTrue(all(self.q.get(m["id"])["state"] == "done" for m in mail))

    def test_invalid_reply_retries_with_feedback_then_succeeds(self):
        replies = ["not json at all", json.dumps(result())]
        self.client.reply = lambda p, n: replies.pop(0)
        j = self.enq(1)
        self.runner.tick()
        self.runner.tick()
        cur = self.q.get(j["id"])
        self.assertEqual(cur["state"], "queued")
        self.assertGreater(cur["next_at"], self.clock())
        self.assertIn("invalid result", cur["error"])
        self.runner.tick()  # backoff not elapsed: nothing launched
        self.assertEqual(len(self.client.created), 1)
        self.clock.t += 11
        self.runner.tick()
        self.assertEqual(len(self.client.created), 2)
        self.assertIn("previous reply was rejected", self.client.created[1]["prompt"])
        self.assertNotEqual(self.client.created[0]["agent_id"], self.client.created[1]["agent_id"])
        self.runner.tick()
        self.assertEqual(self.q.get(j["id"])["state"], "done")
        self.assertIn("retry", [e[0] for e in self.events])

    def test_fails_visibly_after_max_attempts(self):
        self.client.reply = lambda p, n: "nope"
        j = self.enq(1, max_attempts=2)
        for _ in range(8):
            self.runner.tick()
            self.clock.t += 60
        cur = self.q.get(j["id"])
        self.assertEqual(cur["state"], "failed")
        self.assertEqual(cur["attempts"], 2)
        self.assertEqual(self.events[-1][0], "failed")
        self.assertEqual(agent_vl.block_status(self.q, j), "failed")

    def test_requeue_gives_a_failed_job_a_fresh_budget(self):
        self.client.reply = lambda p, n: "nope"
        j = self.enq(1, max_attempts=1)
        self.runner.tick()
        self.runner.tick()
        self.assertEqual(self.q.get(j["id"])["state"], "failed")
        self.client.reply = lambda p, n: json.dumps(result())
        self.runner.requeue(j["id"])
        self.runner.tick()
        self.runner.tick()
        self.assertEqual(self.q.get(j["id"])["state"], "done")

    def test_auth_failure_is_permanent_and_never_leaks_the_key(self):
        self.client.fail_create = AgentApiError(401, "unauthorized", "bad key")
        j = self.enq(1)
        self.runner.tick()
        cur = self.q.get(j["id"])
        self.assertEqual((cur["state"], cur["attempts"]), ("failed", 0))
        blob = "".join(p.read_text(errors="ignore") for p in self.dir.rglob("*.json"))
        self.assertNotIn(SECRET, blob)

    def test_transient_launch_error_retries(self):
        self.client.fail_create = AgentApiError(503, "unavailable", "later")
        j = self.enq(1)
        self.runner.tick()
        self.assertEqual(self.q.get(j["id"])["state"], "queued")
        self.client.fail_create = None
        self.clock.t += 30
        self.runner.tick()
        self.assertEqual(self.q.get(j["id"])["state"], "running")

    def test_relaunch_after_crash_reuses_the_deterministic_agent(self):
        j = self.enq(1)
        self.runner.tick()
        first = self.q.get(j["id"])
        # simulate a crash between create and the queue write: job back to queued, agent exists remotely
        self.q.update(j["id"], state="queued", attempts=0)
        self.runner.tick()
        again = self.q.get(j["id"])
        self.assertEqual(again["agent_id"], first["agent_id"])
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(again["run_id"], first["run_id"])

    def test_stuck_runs_time_out_and_retry(self):
        self.client.run_status = "RUNNING"
        j = self.enq(1)
        self.runner.tick()
        self.clock.t += 500
        self.runner.tick()
        cur = self.q.get(j["id"])
        self.assertEqual(cur["state"], "queued")
        self.assertEqual(len(self.client.cancelled), 1)

    def test_errored_runs_retry(self):
        self.client.run_status = "ERROR"
        j = self.enq(1)
        self.runner.tick()
        self.runner.tick()
        self.assertEqual(self.q.get(j["id"])["state"], "queued")
        self.assertIn("error", self.q.get(j["id"])["error"])

    def test_backoff_is_capped_exponential(self):
        self.assertEqual([agent_vl.backoff_seconds(a) for a in (1, 2, 3)], [15, 30, 60])
        self.assertEqual(agent_vl.backoff_seconds(20), 600)


class AdapterTests(unittest.TestCase):
    def test_describe_is_memo_only_and_never_calls_out(self):
        q = AgentQueue(Path(tempfile.mkdtemp()))
        vl = AgentVl(q)
        raw = sharp_jpeg(1)
        self.assertEqual(vl.describe(raw, context_text=""), {})
        det, crops = vl.detect_and_crop(raw, filename="a.jpg", content_type="image/jpeg", source_attachment_id="")
        self.assertTrue(det.skipped)
        j = enqueue_block(q, photos=photos(1), context_text="", item_type="", is_lot=False, source="discord", owner={"kind": "discord", "unit": "1"})
        q.update(j["id"], state="done", result=validate_result(result(), n_photos=1))
        self.assertEqual(vl.describe(raw, context_text="")["brand"], "Crucial")

    def test_multi_item_photo_is_cropped_and_each_crop_resolves_to_its_item(self):
        q = AgentQueue(Path(tempfile.mkdtemp()))
        vl = AgentVl(q)
        two = [item(label="stick", crop_box=[0, 0, 0.5, 1], brand="Crucial"), item(label="ssd", item_type="ssd", crop_box=[0.5, 0, 1, 1], brand="Samsung", title="Samsung 970 EVO 1TB")]
        j = enqueue_block(q, photos=photos(1), context_text="", item_type="", is_lot=False, source="discord", owner={"kind": "discord", "unit": "1"})
        q.update(j["id"], state="done", result=validate_result(result(items=two), n_photos=1))
        det, crops = vl.detect_and_crop(sharp_jpeg(1), filename="a.jpg", content_type="image/jpeg", source_attachment_id="")
        self.assertEqual(len(crops), 2)
        self.assertEqual([vl.describe(c.data)["brand"] for c in crops], ["Crucial", "Samsung"])

    def test_status_never_contains_the_key(self):
        import os

        os.environ["CURSOR_API_KEY"] = SECRET
        try:
            q = AgentQueue(Path(tempfile.mkdtemp()))
            self.assertNotIn(SECRET, json.dumps(AgentVl(q).status()))
        finally:
            del os.environ["CURSOR_API_KEY"]


class VlCropProviderTests(unittest.TestCase):
    def setUp(self):
        import os

        self.saved = {k: os.environ.get(k) for k in ("MAIL_INTAKE_VL_PROVIDER", "CURSOR_API_KEY", "OPENAI_API_KEY", "MAIL_INTAKE_VL_ENABLED")}
        os.environ["MAIL_INTAKE_VL_PROVIDER"] = "cursor_agent"
        os.environ["CURSOR_API_KEY"] = SECRET
        os.environ.pop("OPENAI_API_KEY", None)
        os.environ.pop("MAIL_INTAKE_VL_ENABLED", None)
        self.q = AgentQueue(Path(tempfile.mkdtemp()))
        agent_vl.set_default_queue(self.q)
        agent_vl._shared_vl = None

    def tearDown(self):
        import os

        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        agent_vl.set_default_queue(None)
        agent_vl._shared_vl = None

    def test_provider_is_keyed_by_cursor_api_key_and_status_has_no_secret(self):
        import vl_crop

        self.assertTrue(vl_crop.vl_enabled())
        self.assertNotIn(SECRET, json.dumps(vl_crop.vl_status()))
        import os

        del os.environ["CURSOR_API_KEY"]
        self.assertFalse(vl_crop.vl_enabled())

    def test_mail_path_reads_finished_jobs_only(self):
        import vl_crop

        raw = sharp_jpeg(1)
        self.assertEqual(vl_crop.describe_item(raw, context_text="ram"), {})
        det, crops = vl_crop.detect_and_crop_multi(raw, filename="a.jpg", content_type="image/jpeg")
        self.assertTrue(det.skipped)
        j = enqueue_block(self.q, photos=photos(1), context_text="", item_type="", is_lot=False, source="mail", owner={"kind": "mail", "key": "k"})
        two = [item(label="stick", crop_box=[0, 0, 0.5, 1]), item(label="ssd", item_type="ssd", crop_box=[0.5, 0, 1, 1], brand="Samsung", title="Samsung 970 EVO 1TB")]
        self.q.update(j["id"], state="done", result=validate_result(result(items=two), n_photos=1))
        det, crops = vl_crop.detect_and_crop_multi(raw, filename="a.jpg", content_type="image/jpeg", source_attachment_id="a1")
        self.assertEqual(len(crops), 2)
        self.assertEqual(vl_crop.describe_item(crops[1].data)["brand"], "Samsung")


class EngineAgentTests(unittest.TestCase):
    def setUp(self):
        self.spool = Path(tempfile.mkdtemp())
        self.q = AgentQueue(Path(tempfile.mkdtemp()))
        self.api = FakeUnitsApi()
        self.eng = IntakeEngine(self.api, environ=ENV, spool_dir=self.spool, agents=self.q)
        self.client = FakeClient()
        self.clock = Clock()
        self.resumed = []
        self.runner = AgentRunner(self.q, self.client, concurrency=3, timeout_s=100, clock=self.clock, backoff=lambda a: 5.0, on_event=self._on_event)

    def _on_event(self, kind, job):
        self.resumed += self.eng.handle_agent_event(kind, job)

    def drive(self, rounds=2):
        for _ in range(rounds):
            self.runner.tick()
        todo, self.resumed = self.resumed, []
        return [self.eng.process_unit(u) for u in todo]

    def upload(self, content="Crucial 16GB price:$55", n=1, mid="9001", images=None):
        up = make_upload(self.spool, message_id=mid, content=content, images=images or [sharp_jpeg(i + 1) for i in range(n)])
        acc = self.eng.accept(up)
        res = [self.eng.process_unit(u["unit_id"]) for u in acc["units"] if not u.get("error")]
        return acc, res

    def state(self, uid):
        return effective_state(self.api._find(uid))

    def test_unit_waits_in_the_queue_then_resumes_to_a_full_draft(self):
        acc, res = self.upload()
        uid = acc["units"][0]["unit_id"]
        self.assertEqual(res[0].needs, "agent")
        self.assertIn(self.state(uid), ("cropping", "reading"))
        self.assertEqual(self.q.counts()["queued"], 1)
        board = {b["unit_id"]: b for b in self.eng.board()}
        self.assertEqual(board[uid]["agent"]["state"], "queued")
        final = self.drive()
        self.assertEqual(len(final), 1)
        self.assertEqual(final[0].state, "drafted")
        row = self.api._find(uid)
        self.assertEqual(row["title"], "Crucial 16GB DDR4-3200 SODIMM CT16G4SFRA32A")
        self.assertEqual(self.q.counts()["done"], 1)
        self.assertEqual(len(self.q.all()), 1, "resume must reuse the finished job, not enqueue another")
        self.assertEqual(len(self.client.created), 1)
        self.assertEqual(self.api._find(uid)["status"], "draft")

    def test_waiting_twice_does_not_duplicate_jobs_or_agents(self):
        acc, _ = self.upload()
        uid = acc["units"][0]["unit_id"]
        self.eng.process_unit(uid)
        self.eng.process_unit(uid)
        self.assertEqual(len(self.q.all()), 1)

    def test_two_items_in_one_photo_are_cropped_from_the_agent_result(self):
        two = [item(label="stick", crop_box=[0, 0, 0.5, 1]), item(label="ssd", item_type="ssd", crop_box=[0.5, 0, 1, 1], brand="Samsung", title="Samsung 970 EVO 1TB NVMe SSD", mpn="MZ-V7E1T0")]
        self.client.reply = lambda p, n: json.dumps(result(n, items=two))
        acc, _ = self.upload(content="parts price:$40")
        self.drive()
        titles = sorted(r["title"] for r in self.api.rows.values() if r.get("source") == "discord" and r.get("title"))
        self.assertTrue(any("Samsung" in t for t in titles), titles)
        self.assertTrue(any("Crucial" in t for t in titles), titles)

    def test_failed_job_is_marked_on_the_board_and_rerun_gets_a_new_job(self):
        self.client.reply = lambda p, n: "garbage"
        acc, _ = self.upload()
        uid = acc["units"][0]["unit_id"]
        for _ in range(12):
            self.runner.tick()
            self.clock.t += 60
        self.assertEqual(self.q.counts()["failed"], 1)
        self.assertEqual(self.state(uid), "needs_attention")
        probs = self.api._find(uid)["ebay_sync_meta"]["intake"]["problems"]
        self.assertEqual([p["code"] for p in probs], ["agent_failed"])
        board = {b["unit_id"]: b for b in self.eng.board()}
        self.assertEqual(board[uid]["agent"]["state"], "failed")
        self.assertTrue(any(p["code"] == "agent_failed" for p in board[uid]["problems"]))
        self.client.reply = lambda p, n: json.dumps(result(n))
        self.eng.rerun_read(uid)
        self.assertEqual(len(self.q.all()), 2, "Re-run read must enqueue a fresh job (nonce bump)")
        self.drive()
        self.assertEqual(self.state(uid), "drafted")

    def test_photo_quality_from_the_agent_becomes_a_problem_once(self):
        self.client.reply = lambda p, n: json.dumps(result(n, quality="blurry"))
        acc, _ = self.upload()
        uid = acc["units"][0]["unit_id"]
        self.drive()
        self.eng.process_unit(uid)
        probs = self.api._find(uid)["ebay_sync_meta"]["intake"]["problems"]
        self.assertEqual([p["code"] for p in probs].count("blurry"), 1)

    def test_lot_with_every_readable_field_overridden_needs_no_agent(self):
        from intake_overrides import VL_ALL_KEYS

        self.assertTrue(VL_ALL_KEYS)
        acc, _ = self.upload(content="lot $100\ntitle:Custom RAM lot\nbrand:Crucial\nmpn:X1\nupc:123456789012\nspecifics:Type=DDR4\ncondition:USED_GOOD\ncondition_description:tested\ntype:ram\nweight:4oz\ndims:6x3x1 in", n=2)
        uid = acc["units"][0]["unit_id"]
        self.assertEqual(self.q.counts(), {"queued": 0, "running": 0, "done": 0, "failed": 0}, self.state(uid))

    def test_recover_skips_units_whose_job_is_in_flight_and_resumes_finished_ones(self):
        acc, _ = self.upload()
        uid = acc["units"][0]["unit_id"]
        self.assertEqual(self.eng.recover(), [])
        for _ in range(2):
            self.runner.tick()
        self.resumed.clear()
        self.assertEqual(self.eng.recover(), [uid])

    def test_agent_provider_never_sends_the_key_to_the_units_api(self):
        self.upload()
        self.assertNotIn(SECRET, json.dumps(self.api.rows, default=str))


class ServerWiringTests(unittest.TestCase):
    def test_engine_gets_a_queue_only_for_cursor_agent_and_health_has_counts_not_keys(self):
        import discord_intake_server as srv

        tmp = Path(tempfile.mkdtemp())
        base = {"INTAKE_SPOOL_DIR": str(tmp / "spool"), "S_MART_API_TOKEN": "t"}
        plain = srv.build_engine({**base, "MAIL_INTAKE_VL_PROVIDER": "openai"})
        self.assertIsNone(plain.agents)
        keyless = srv.build_engine({**base, "MAIL_INTAKE_VL_PROVIDER": "cursor_agent"})
        self.assertIsNone(keyless.agents)
        eng = srv.build_engine({**base, "MAIL_INTAKE_VL_PROVIDER": "cursor_agent", "CURSOR_API_KEY": SECRET})
        agent_vl.set_default_queue(None)
        self.assertIsNotNone(eng.agents)
        self.assertEqual(eng.agents.root, tmp / "agent-queue")
        health = srv.Handlers(eng).health()
        self.assertEqual(health["agent_queue"], {"queued": 0, "running": 0, "done": 0, "failed": 0})
        self.assertNotIn(SECRET, json.dumps(health, default=str))


    def test_runner_events_resume_the_waiting_unit(self):
        import os
        from concurrent.futures import ThreadPoolExecutor
        from unittest import mock

        import discord_intake_server as srv

        class Inline(ThreadPoolExecutor):
            def submit(self, fn, *a, **k):
                fn(*a, **k)

        spool = Path(tempfile.mkdtemp())
        q = AgentQueue(Path(tempfile.mkdtemp()))
        api = FakeUnitsApi()
        eng = IntakeEngine(api, environ=ENV, spool_dir=spool, agents=q)
        handlers = srv.Handlers(eng, executor=Inline(max_workers=1))
        acc = eng.accept(make_upload(spool, message_id="9100", content="Crucial 16GB price:$55", images=[sharp_jpeg(1)]))
        uid = acc["units"][0]["unit_id"]
        eng.process_unit(uid)
        self.assertNotEqual(effective_state(api._find(uid)), "drafted")
        with mock.patch.dict(os.environ, {"CURSOR_API_KEY": SECRET}), mock.patch.object(AgentRunner, "start"):
            runner = srv.start_agent_runner(eng, handlers)
        runner.client = FakeClient()
        runner.tick()
        runner.tick()
        self.assertEqual(effective_state(api._find(uid)), "drafted")
        self.assertIsNone(srv.start_agent_runner(IntakeEngine(FakeUnitsApi(), environ=ENV, spool_dir=spool), handlers))


class MailGateTests(unittest.TestCase):
    class Client:
        def __init__(self, blobs):
            self.blobs = blobs

        def download_attachment(self, folder, uid, att_id):
            return self.blobs[att_id]

    def atts(self, n):
        return [AttachmentMeta(id=f"a{i}", filename=f"p{i}.jpg", content_type="image/jpeg", size_bytes=1000) for i in range(1, n + 1)]

    def test_gate_enqueues_once_per_lot_and_reports_status(self):
        q = AgentQueue(Path(tempfile.mkdtemp()))
        atts = self.atts(2)
        plan = plan_lots(subject="RAM photos", plain="here are pics", html=None, attachments=atts)
        self.assertEqual(len(plan.lots), 1)
        client = self.Client({"a1": sharp_jpeg(1), "a2": sharp_jpeg(2)})
        by_id = {a.id: a for a in atts}
        gate = lambda: poller.agent_gate_for_plan(client, "INBOX", 5, plan, by_id, queue=q, owner={"kind": "mail", "key": "k"})
        self.assertEqual(gate(), "pending")
        n = len(q.all())
        self.assertGreaterEqual(n, 1)
        self.assertEqual(gate(), "pending")
        self.assertEqual(len(q.all()), n, "re-polling must not enqueue duplicates")
        self.assertTrue(all(j["priority"] == 1 for j in q.all()))
        for j in q.all():
            q.update(j["id"], state="done", result={"photos": [], "items": []})
        self.assertEqual(gate(), "ready")
        q.update(q.all()[0]["id"], state="failed", error="x")
        self.assertEqual(gate(), "failed")


if __name__ == "__main__":
    unittest.main()


class DevinSessionsClientTests(unittest.TestCase):
    """devin_agent provider: photos uploaded as attachments, one session per job, structured output = reply."""

    def setUp(self):
        from agent_vl import DevinSessionsClient

        self.calls = []
        self.session = {"status": "running", "status_detail": "working", "structured_output": None}

        def http(method, url, headers, body, timeout):
            self.calls.append((method, url, headers, body))
            if url.endswith("/attachments"):
                return 200, json.dumps({"attachment_id": "a", "name": "p", "url": f"https://att/{len(self.calls)}"}).encode()
            if url.endswith("/sessions") and method == "POST":
                return 200, json.dumps({"session_id": "devin-abc", "url": "https://app.devin.ai/sessions/abc", "status": "new"}).encode()
            if "/sessions/devin-abc" in url and method == "GET":
                return 200, json.dumps(self.session).encode()
            if method in ("DELETE", "POST"):
                return 200, b"{}"
            return 404, json.dumps({"status": 404, "title": "Not Found", "detail": "nope"}).encode()

        self.client = DevinSessionsClient(SECRET, "org-1", "https://api.example", http=http, max_acu=2)

    def test_create_uploads_each_photo_and_starts_a_locked_down_structured_session(self):
        imgs = [{"data": base64.b64encode(b"jpg1").decode(), "mimeType": "image/jpeg"},
                {"data": base64.b64encode(b"png2").decode(), "mimeType": "image/png"}]
        resp = self.client.create_agent(prompt="PROMPT", images=imgs, agent_id="bc-1", name="intake discord x")
        self.assertEqual(resp["run"]["id"], "devin-abc")
        uploads = [c for c in self.calls if c[1].endswith("/attachments")]
        self.assertEqual(len(uploads), 2)
        self.assertIn(b"jpg1", uploads[0][3])
        self.assertIn(b'filename="photo2.png"', uploads[1][3])
        self.assertEqual(uploads[0][1], "https://api.example/v3/organizations/org-1/attachments")
        create = [c for c in self.calls if c[1].endswith("/sessions")][0]
        body = json.loads(create[3])
        self.assertTrue(body["prompt"].startswith("PROMPT"))
        self.assertEqual(body["attachment_urls"], ["https://att/1", "https://att/2"])
        self.assertTrue(body["structured_output_required"])
        self.assertEqual(body["structured_output_schema"]["required"], ["version", "photos", "items"])
        self.assertEqual((body["secret_ids"], body["knowledge_ids"], body["repos"]), ([], [], []))
        self.assertFalse(body["memory_enabled"])
        self.assertEqual(body["max_acu_limit"], 2)
        self.assertEqual(create[2]["Authorization"], f"Bearer {SECRET}")
        self.assertNotIn(SECRET, create[3].decode())

    def test_run_states_map_onto_the_runner_vocabulary(self):
        self.assertEqual(self.client.get_run("bc-1", "devin-abc")["status"], "RUNNING")
        self.session = {"status": "running", "status_detail": "finished", "structured_output": result(1)}
        run = self.client.get_run("bc-1", "devin-abc")
        self.assertEqual(run["status"], "FINISHED")
        self.assertEqual(json.loads(run["result"])["items"], result(1)["items"])
        self.session = {"status": "running", "status_detail": "waiting_for_user", "structured_output": None}
        self.assertEqual(self.client.get_run("bc-1", "devin-abc")["status"], "ERROR")
        self.session = {"status": "suspended", "status_detail": "out_of_credits", "structured_output": None}
        self.assertIn("out_of_credits", self.client.get_run("bc-1", "devin-abc")["detail"])
        self.session = {"status": "error", "status_detail": None, "structured_output": None}
        self.assertEqual(self.client.get_run("bc-1", "devin-abc")["status"], "ERROR")

    def test_errors_carry_status_for_retry_decisions(self):
        with self.assertRaises(AgentApiError) as cm:
            self.client.get_run("bc-1", "devin-missing")
        self.assertEqual(cm.exception.status, 404)
        self.assertFalse(cm.exception.transient)

    def test_runner_drives_a_devin_job_end_to_end_and_archives_the_session(self):
        q = AgentQueue(Path(tempfile.mkdtemp()))
        job = q.enqueue(key="k-devin", priority=0, source="discord", owner={"unit": "U1"}, files=photos(1))
        clock = Clock()
        runner = AgentRunner(q, self.client, clock=clock)
        runner.tick()
        j = q.get(job["id"])
        self.assertEqual((j["state"], j["run_id"]), ("running", "devin-abc"))
        self.assertEqual(j["agent_url"], "https://app.devin.ai/sessions/abc")
        self.session = {"status": "running", "status_detail": "finished", "structured_output": result(1)}
        clock.t += 60
        runner.tick()
        self.assertEqual(q.get(job["id"])["state"], "done")
        self.assertTrue(any(c[0] == "POST" and c[1].endswith("/sessions/devin-abc/archive") for c in self.calls))

    def test_engine_requires_devin_key_and_org(self):
        import discord_intake_server as srv

        base = {"INTAKE_SPOOL_DIR": tempfile.mkdtemp(), "S_MART_API_TOKEN": "t", "MAIL_INTAKE_VL_PROVIDER": "devin_agent"}
        eng = srv.build_engine({**base, "DEVIN_API_KEY": SECRET})
        self.assertIsNone(eng.agents)
        self.assertTrue(any("DEVIN_ORG_ID" in e for e in eng.config_errors))
        self.assertFalse(any(SECRET in e for e in eng.config_errors))
        eng = srv.build_engine({**base, "DEVIN_API_KEY": SECRET, "DEVIN_ORG_ID": "org-1"})
        self.assertIsNotNone(eng.agents)
        self.assertTrue(srv.engine_config(eng)["devin_api_key"])
