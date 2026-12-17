#!/usr/bin/env python3
"""Loopback HTTP worker for the Discord #intake channel.

The Node gateway owns Discord (events, threads, embeds, buttons) and calls this
worker for everything inventory-shaped. The worker owns the pipeline
(``discord_intake.IntakeEngine``) and talks only to the S-Mart units HTTP
API. It never calls Discord and never calls eBay.

    POST /v1/intake/upload          upload message -> parse, create units, queue pipeline
    POST /v1/intake/thread-message  reply in a unit thread (field:value text, photos)
    POST /v1/intake/photos          add | replace | retake photos (after the user chose)
    POST /v1/intake/action          rerun_read | remove_photos | split | merge | skip | restore | ack
    POST /v1/intake/bind            gateway bookkeeping (thread id, card id, draft state)
    POST /v1/intake/parse           dry-run grammar parse (no writes)
    GET  /v1/intake/board           all discord units with state / missing / problems
    GET  /healthz

Auth: ``Authorization: Bearer $INTAKE_WORKER_BEARER`` (falls back to
DISCORD_CHANNEL_BEARER). Binds 127.0.0.1 only.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import re
import shutil
import sys
import threading
import time
from concurrent.futures import Executor, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

import agent_vl
import role_settings
from discord_intake import IntakeEngine, intake_meta
from intake_grammar import known_keys_help, parse_edit_text, parse_message
from intake_questions import answer_draft_question
from intake_render import render_edit_reply
from mail_intake_poller import INV_API_DEFAULT, env, load_dotenv
from intake_state import MetaStore, SidecarApi
from units_api import UnitsApi

DEFAULT_SPOOL = "/opt/s-mart-discord-ops/intake/spool"
DEFAULT_PORT = 8788


class SyncExecutor(Executor):
    """Runs jobs inline (tests)."""

    def submit(self, fn, /, *args, **kwargs):  # type: ignore[override]
        from concurrent.futures import Future

        fut: Future = Future()
        try:
            fut.set_result(fn(*args, **kwargs))
        except Exception as e:  # noqa: BLE001
            fut.set_exception(e)
        return fut


def _is_image(a: Dict[str, Any]) -> bool:
    ct = str(a.get("content_type") or "").lower()
    name = str(a.get("filename") or "").lower()
    return ct.startswith("image/") or name.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".tif", ".tiff"))


class Handlers:
    def __init__(self, engine: IntakeEngine, executor: Optional[Executor] = None, *, clock: Callable[[], float] = time.time):
        self.engine = engine
        self.executor = executor or ThreadPoolExecutor(max_workers=int(os.environ.get("INTAKE_WORKERS") or 2))
        self.clock = clock
        self._jobs_lock = threading.Lock()
        self.jobs: Dict[str, Dict[str, float]] = {}  # unit -> {queued, started}

    def submit_unit(self, unit_id: str) -> None:
        """Queue ``process_unit`` with a visible life cycle: a log line per start/finish, and a failure lands on the card."""
        with self._jobs_lock:
            if unit_id in self.jobs:
                self.jobs[unit_id]["again"] = 1.0  # an event arrived mid-run: run once more when this pass ends
                return
            self.jobs[unit_id] = {"queued": self.clock(), "started": 0.0, "again": 0.0}
        print(f"[intake-worker] queued {unit_id} (in flight: {len(self.jobs)})", file=sys.stderr, flush=True)
        self.executor.submit(self._run_unit, unit_id)

    def _run_unit(self, unit_id: str) -> None:
        try:
            while True:
                with self._jobs_lock:
                    job = self.jobs.get(unit_id)
                    if job:
                        job["started"] = self.clock()
                        job["again"] = 0.0
                t0 = self.clock()
                try:
                    res = self.engine.process_unit(unit_id)
                    print(
                        f"[intake-worker] {unit_id}: {'ok' if res.ok else 'FAILED'} state={res.state or '-'} steps={','.join(res.steps) or '-'} "
                        f"{int((self.clock() - t0) * 1000)}ms" + (f" error={res.error}" if res.error else ""),
                        file=sys.stderr,
                        flush=True,
                    )
                except Exception as e:  # noqa: BLE001
                    print(f"[intake-worker] {unit_id}: process_unit raised {type(e).__name__}: {str(e)[:200]}", file=sys.stderr, flush=True)
                    self.engine.mark_error(unit_id, f"worker crashed: {type(e).__name__}: {str(e)[:160]}")
                    self.engine.alert("intake", f"worker crashed on {unit_id}: {type(e).__name__}: {str(e)[:120]}", key="intake:crash")
                with self._jobs_lock:
                    if not (self.jobs.get(unit_id) or {}).get("again"):
                        return
        finally:
            with self._jobs_lock:
                self.jobs.pop(unit_id, None)

    def pending(self) -> Dict[str, int]:
        with self._jobs_lock:
            running = sum(1 for j in self.jobs.values() if j["started"])
            return {"in_flight": len(self.jobs), "running": running, "waiting": len(self.jobs) - running}

    def sweep_orphans(self, *, stall_s: float = 120.0) -> List[str]:
        """Units still 'received' that nothing is processing (lost submit, crash, stalled pool): re-queue; say so when the pool is stuck."""
        out: List[str] = []
        now = self.clock()
        with self._jobs_lock:
            stuck = [u for u, j in self.jobs.items() if not j["started"] and now - j["queued"] > stall_s]
        for u in stuck:
            print(f"[intake-worker] {u} waited {int(now - self.jobs[u]['queued'])}s for a free worker: pool saturated {self.pending()}", file=sys.stderr, flush=True)
            self.engine.alert("intake", f"worker pool saturated: {u} waited {int(now - self.jobs[u]['queued'])}s ({self.pending()['waiting']} waiting)", key="intake:pool-saturated")
        for uid in self.engine.stalled_received(stall_s=stall_s):
            with self._jobs_lock:
                if uid in self.jobs:
                    continue
            print(f"[intake-worker] {uid} is 'received' with nothing processing it: re-queued", file=sys.stderr, flush=True)
            self.submit_unit(uid)
            out.append(uid)
        return out

    def dispatch(self, method: str, path: str, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        route = path.split("?")[0].rstrip("/")
        try:
            if method == "GET" and route == "/healthz":
                return 200, self.health()
            if method == "GET" and route == "/v1/intake/board":
                return 200, self.board()
            if method == "GET" and route == "/v1/intake/grammar":
                return 200, {"ok": True, "keys": known_keys_help()}
            if method != "POST":
                return 405, {"ok": False, "error": "method not allowed"}
            fn = {
                "/v1/intake/upload": self.upload,
                "/v1/intake/thread-message": self.thread_message,
                "/v1/intake/photos": self.photos,
                "/v1/intake/action": self.action,
                "/v1/intake/bind": self.bind,
                "/v1/intake/parse": self.parse,
            }.get(route)
            if fn is None:
                return 404, {"ok": False, "error": "not found"}
            return fn(body)
        except Exception as e:  # noqa: BLE001
            self.engine.alert("intake", f"worker route {route} crashed: {type(e).__name__}: {str(e)[:120]}", key=f"intake:route:{route}")
            return 500, {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}

    def health(self) -> Dict[str, Any]:
        e = self.engine
        return {
            "ok": True,
            "vl": e.vl.status() if hasattr(e.vl, "status") else {},
            "enrich": e.enrich,
            "api_base": e.api.base,
            "api_token": bool(e.api.token),
            "ebay_sell_patch": (e.environ.get("EBAY_SELL_PATCH_ENABLED") or "0") == "1",
            "ebay_list": (e.environ.get("EBAY_LIST_ENABLED") or "0") == "1",
            "agent_queue": e.agents.counts() if getattr(e, "agents", None) is not None else None,
            "agents": getattr(e, "agents", None) is not None,
            "pipeline": self.pending(),
            "config": engine_config(e),
            "config_errors": list(getattr(e, "config_errors", []) or []),
            "note": "intake never calls eBay; the gates above are the gateway's",
        }

    def board(self) -> Dict[str, Any]:
        rows = self.engine.board(keep_hours=float(self.engine.environ.get("INTAKE_BOARD_KEEP_HOURS") or 24))
        counts: Dict[str, int] = {}
        for r in rows:
            counts[str(r["state"])] = counts.get(str(r["state"]), 0) + 1
        return {"ok": True, "units": rows, "counts": counts, "total": len(rows)}

    def parse(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        parsed = parse_message(str(body.get("content") or ""), body.get("attachments") or [], delimiter=self.engine.delimiter)
        return 200, {"ok": True, "parsed": parsed.to_dict()}

    def upload(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        if not body.get("message_id"):
            return 400, {"ok": False, "error": "message_id required"}
        out = self.engine.accept(body)
        for u in out["units"]:
            if u.get("state") == "received" and not u.get("error"):
                self.submit_unit(u["unit_id"])
        return 200, out

    def thread_message(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        unit_id = str(body.get("unit_id") or "")
        if not unit_id:
            return 400, {"ok": False, "error": "unit_id required"}
        locked = self.engine.locked_reason(unit_id)
        if locked:
            return 200, {"ok": False, "needs": "locked", "reply": f"Could not apply: {locked}", "result": {}}
        edit = parse_edit_text(str(body.get("content") or ""))
        files = [a for a in (body.get("attachments") or []) if _is_image(a)]
        mode = edit.photo_mode or (str(body.get("mode") or "") or None)
        by = str(body.get("by") or "")
        reply_parts = []
        result: Dict[str, Any] = {}
        mention_ids = [str(x) for x in body.get("mentions") or [] if str(x)]
        role_ids = [str(x) for x in body.get("mention_roles") or [] if str(x)]
        bot_id = str(body.get("bot_id") or "")
        directed_elsewhere = bool((mention_ids or role_ids) and any(x != bot_id for x in mention_ids + role_ids)) if bot_id else False
        question_answer = None
        if not files and not edit.overrides and edit.lot is None and not directed_elsewhere:
            try:
                row = self.engine._row(unit_id)
                question_answer = answer_draft_question(str(body.get("content") or ""), row, intake_meta(row))
            except Exception as e:  # noqa: BLE001
                print(f"[intake-worker] question lookup failed for {unit_id}: {type(e).__name__}: {str(e)[:120]}", file=sys.stderr, flush=True)
        if files and not mode:
            return 200, {
                "ok": True,
                "needs": "choice",
                "files": len(files),
                "edit": edit.to_dict(),
                "reply": f"Got {len(files)} photo(s). Add them, replace existing ones, or retake all?",
            }
        if edit.overrides or edit.lot is not None:
            r = self.engine.apply_edit(unit_id, edit, by=by)
            result["edit"] = r.to_dict()
            reply_parts.append(render_edit_reply(r.to_dict()) if r.ok else f"Could not apply: {r.error}")
            if r.needs == "busy":
                return 200, {"ok": False, "needs": "busy", "reply": reply_parts[0], "result": result}
        elif files:
            pass
        elif directed_elsewhere:
            return 200, {"ok": True, "needs": "mentions_other", "reply": "", "result": result}
        else:
            # Free-form thread text is an agent prompt (field:value is handled above).
            return 200, {
                "ok": True,
                "needs": "agent",
                "reply": "",
                "hint": question_answer or "\n".join(f"• {w.message}" for w in edit.warnings) or "",
                "content": str(body.get("content") or ""),
                "result": result,
            }
        if files:
            r = self.engine.add_photos(unit_id, files, str(mode), positions=edit.positions or None, by=by)
            result["photos"] = r.to_dict()
            reply_parts.append(
                render_edit_reply({**r.to_dict(), "messages": [f"photos: {mode} ({len(files)} file(s))"] + r.messages})
                if r.ok
                else f"Could not {mode} photos: {r.error}"
            )
        elif edit.warnings and (edit.overrides or edit.lot is not None):
            reply_parts.append("\n".join(f"• {w.message}" for w in edit.warnings))
        ok = all(v.get("ok", True) for v in result.values())
        return 200, {"ok": ok, "reply": "\n".join(p for p in reply_parts if p), "result": result}

    def photos(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        r = self.engine.add_photos(
            str(body.get("unit_id") or ""),
            list(body.get("files") or []),
            str(body.get("mode") or ""),
            positions=[int(x) for x in body.get("positions") or []] or None,
            by=str(body.get("by") or ""),
        )
        d = r.to_dict()
        return 200, {
            "ok": r.ok,
            "result": d,
            "reply": render_edit_reply({**d, "messages": [f"photos: {body.get('mode')}"] + r.messages}) if r.ok else f"Could not update photos: {r.error}",
        }

    def action(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        unit_id = str(body.get("unit_id") or "")
        action = str(body.get("action") or "")
        by = str(body.get("by") or "")
        positions = [int(x) for x in re.findall(r"\d+", str(body.get("positions") or ""))]
        if action == "rerun_read":
            r = self.engine.rerun_read(unit_id, by=by)
        elif action == "remove_photos":
            r = self.engine.remove_photos(unit_id, positions, by=by)
        elif action == "split":
            r = self.engine.split_unit(unit_id, positions, by=by)
        elif action == "merge":
            r = self.engine.merge_units(unit_id, str(body.get("other") or ""), by=by)
        elif action == "skip":
            r = self.engine.skip_unit(unit_id, by=by)
        elif action == "restore":
            r = self.engine.restore_unit(unit_id, by=by)
        elif action == "ack":
            r = self.engine.ack_problems(unit_id, by=by)
        elif action == "override":
            edit = parse_edit_text(str(body.get("text") or ""))
            r = self.engine.apply_edit(unit_id, edit, by=by)
            d = r.to_dict()
            extra = "\n".join(f"• {w.message}" for w in edit.warnings)
            return 200, {"ok": r.ok, "result": d, "reply": (render_edit_reply(d) if r.ok else f"Could not apply: {r.error}") + (f"\n{extra}" if extra else "")}
        else:
            return 400, {"ok": False, "error": f"unknown action {action!r}"}
        d = r.to_dict()
        reply = render_edit_reply(d) if r.ok else f"Could not {action.replace('_', ' ')}: {r.error}"
        return 200, {"ok": r.ok, "result": d, "reply": reply}

    def bind(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        unit_id = str(body.get("unit_id") or "")
        if not unit_id:
            return 400, {"ok": False, "error": "unit_id required"}
        return 200, self.engine.bind(unit_id, body)


def make_handler(handlers: Handlers, bearer: str) -> type:
    class H(BaseHTTPRequestHandler):
        server_version = "s-mart-intake/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # no URLs with query strings / bodies
            if os.environ.get("INTAKE_WORKER_QUIET") == "1":
                return
            sys.stderr.write("[intake-worker] " + (fmt % args).split("?")[0] + "\n")

        def _send(self, status: int, obj: Dict[str, Any]) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self) -> bool:
            if not bearer:
                return False
            m = re.match(r"^Bearer\s+(.+)$", self.headers.get("Authorization", "").strip(), re.I)
            return bool(m) and hmac.compare_digest(m.group(1).strip().encode(), bearer.encode())

        def _run(self, method: str) -> None:
            if self.client_address[0] not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                return self._send(403, {"ok": False, "error": "loopback only"})
            path = self.path.split("?")[0]
            if not (method == "GET" and path == "/healthz") and not self._authorized():
                return self._send(401, {"ok": False, "error": "unauthorized"})
            body: Dict[str, Any] = {}
            if method == "POST":
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
                except (ValueError, UnicodeDecodeError):
                    return self._send(400, {"ok": False, "error": "invalid json"})
            status, obj = handlers.dispatch(method, self.path, body)
            self._send(status, obj)

        def do_GET(self) -> None:  # noqa: N802
            self._run("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._run("POST")

    return H


def sweep_spool(spool: Path, ttl_hours: float) -> int:
    if not spool.is_dir():
        return 0
    cutoff = time.time() - ttl_hours * 3600
    n = 0
    for d in spool.iterdir():
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d)
                n += 1
        except OSError:
            continue
    return n


def start_recovery(engine: IntakeEngine, handlers: "Handlers", *, retry_s: float = 30.0, sleep: Callable[[float], None] = time.sleep) -> threading.Thread:
    """Re-queue units a restart interrupted. Retries until the units API answers (never blocks startup)."""

    def _run() -> None:
        while True:
            try:
                for uid in engine.recover():
                    handlers.submit_unit(uid)
                return
            except Exception as e:  # noqa: BLE001
                print(f"[intake-worker] recovery failed ({type(e).__name__}); retrying in {retry_s:.0f}s", file=sys.stderr, flush=True)
                sleep(retry_s)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t


def engine_config(engine: IntakeEngine) -> Dict[str, Any]:
    """What the worker actually sees (names and booleans only, never values)."""
    env_ = engine.environ
    return {
        "vl_provider": (env_.get("MAIL_INTAKE_VL_PROVIDER") or "").strip() or None,
        "cursor_api_key": bool(env_.get("CURSOR_API_KEY")),
        "devin_api_key": bool(env_.get("DEVIN_API_KEY")) and bool(env_.get("DEVIN_ORG_ID")),
        "codex_cli": (env_.get("CODEX_CLI_BIN") or "codex"),
        "codex_available": bool(shutil.which((env_.get("CODEX_CLI_BIN") or "codex").strip())),
        "codex_model": (env_.get("CODEX_VISION_MODEL") or "default"),
        "agent_queue_dir": str(env_.get("INTAKE_AGENT_QUEUE_DIR") or "") or None,
        "agent_queue_active": getattr(engine, "agents", None) is not None,
        "enrich": engine.enrich,
        "price_comps": getattr(engine, "price_comps", None) is not None,
        "spool_dir": str(engine.spool_dir) if engine.spool_dir else None,
        "state_dir": str(getattr(getattr(engine.api, "store", None), "root", "")) or None,
        "meta_store": "sidecar" if hasattr(engine.api, "store") else "api",
        "workers": int(env_.get("INTAKE_WORKERS") or 2),
    }


def build_engine(environ: Optional[Dict[str, str]] = None) -> IntakeEngine:
    environ = environ if environ is not None else dict(os.environ)
    token = environ.get("S_MART_API_TOKEN") or environ.get("S_MART_MCP_TOKEN") or ""
    base = environ.get("S_MART_API_BASE") or INV_API_DEFAULT
    spool = Path(environ.get("INTAKE_SPOOL_DIR") or DEFAULT_SPOOL)
    spool.mkdir(parents=True, exist_ok=True)
    errors: list = []
    agents = None
    provider = (environ.get("MAIL_INTAKE_VL_PROVIDER") or "").strip().lower()
    if provider in agent_vl.AGENT_PROVIDERS:
        missing = agent_vl.provider_key_missing(provider, environ)
        if not missing:
            agents = agent_vl.AgentQueue(Path(environ.get("INTAKE_AGENT_QUEUE_DIR") or spool.parent / "agent-queue"))
            agent_vl.set_default_queue(agents)
        else:
            errors.append(f"MAIL_INTAKE_VL_PROVIDER={provider} but {' and '.join(missing)} is not in the worker environment (check EnvironmentFile / .env)")
    api: Any = UnitsApi(base, token)
    if (environ.get("INTAKE_META_STORE") or "sidecar").strip().lower() != "api":
        api = SidecarApi(api, MetaStore(Path(environ.get("INTAKE_STATE_DIR") or spool.parent / "state")))
    engine = IntakeEngine(api, environ=environ, spool_dir=spool, agents=agents)
    engine.config_errors = errors
    return engine


def start_agent_runner(engine: IntakeEngine, handlers: "Handlers") -> Optional[agent_vl.AgentRunner]:
    """Drain the durable agent queue (Discord first, then mail); finished jobs resume their units."""
    if engine.agents is None:
        return None

    def _on_event(kind: str, job: Dict[str, Any]) -> None:
        for ref in engine.handle_agent_event(kind, job):
            handlers.submit_unit(ref)

    runner = None
    if (engine.agents is not None) and (engine.environ.get("MAIL_INTAKE_VL_PROVIDER") or "").strip().lower() == agent_vl.CODEX_PROVIDER:
        try:
            from codex_cli import CodexCliRunner

            runner = CodexCliRunner.from_env(engine.agents, on_event=_on_event)
        except Exception as e:  # noqa: BLE001
            print(f"[intake-worker] codex runner not started: {type(e).__name__}: {str(e)[:160]}", file=sys.stderr, flush=True)
            engine.alert("intake", f"codex runner not started: {str(e)[:120]}", key="intake:codex-config")
            return None
    else:
        runner = agent_vl.AgentRunner.from_env(engine.agents, on_event=_on_event)
    runner.start()
    return runner


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="S-Mart discord intake worker")
    ap.add_argument("--env-file")
    ap.add_argument("--port", type=int)
    args = ap.parse_args(argv)
    for cand in (
        Path(args.env_file) if args.env_file else None,
        Path("/opt/s-mart-discord-ops/.env"),
        Path(__file__).resolve().parent.parent / ".env",
    ):
        if cand:
            load_dotenv(cand)
    applied_role = role_settings.apply_to_env("vl", os.environ)
    if applied_role:
        print(f"[intake-worker] role models: vl provider={applied_role['provider']} model={applied_role['model'] or 'default'}", flush=True)
    bearer = env("INTAKE_WORKER_BEARER") or env("DISCORD_CHANNEL_BEARER") or ""
    if not bearer:
        print("INTAKE_WORKER_BEARER (or DISCORD_CHANNEL_BEARER) unset", file=sys.stderr)
        return 2
    if not (env("S_MART_API_TOKEN") or env("S_MART_MCP_TOKEN")):
        print("S_MART_API_TOKEN unset", file=sys.stderr)
        return 2
    engine = build_engine()
    handlers = Handlers(engine)
    cfg = engine_config(engine)
    print(f"[intake-worker] config {json.dumps(cfg)}", flush=True)
    for msg in engine.config_errors:
        print(f"[intake-worker] CONFIG ERROR: {msg}", file=sys.stderr, flush=True)
        engine.alert("intake", f"worker misconfigured: {msg}", key="intake:config")
    if cfg["vl_provider"] not in agent_vl.AGENT_PROVIDERS:
        print("[intake-worker] note: MAIL_INTAKE_VL_PROVIDER is not devin_agent/cursor_agent/codex_cli, so no vision-agent jobs are queued (fields come from the message text only)", flush=True)
    start_agent_runner(engine, handlers)
    start_recovery(engine, handlers)
    ttl = float(env("INTAKE_SPOOL_TTL_HOURS", "24") or 24)

    def _sweeper() -> None:
        while True:
            time.sleep(3600)
            sweep_spool(engine.spool_dir, ttl)

    threading.Thread(target=_sweeper, daemon=True).start()

    def _orphans() -> None:
        stall = float(env("INTAKE_STALL_SECONDS", "120") or 120)
        while True:
            time.sleep(30)
            try:
                handlers.sweep_orphans(stall_s=stall)
            except Exception as e:  # noqa: BLE001
                print(f"[intake-worker] orphan sweep failed ({type(e).__name__}: {str(e)[:120]})", file=sys.stderr, flush=True)
                engine.alert("intake", f"orphan sweep failing: {type(e).__name__}: {str(e)[:100]}", key="intake:sweep")

    threading.Thread(target=_orphans, daemon=True).start()
    port = args.port or int(env("INTAKE_WORKER_PORT", str(DEFAULT_PORT)) or DEFAULT_PORT)
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(handlers, bearer))
    print(f"[intake-worker] listening 127.0.0.1:{port} api={engine.api.base} spool={engine.spool_dir}", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
