"""Native Codex CLI provider for intake vision.

The CLI is invoked through an argument array (never a shell), with:
  codex exec --ephemeral --sandbox read-only --skip-git-repo-check
             --output-schema <v2 schema> --output-last-message <file>
             --image <photo>... -
The prompt arrives on stdin. No production tokens, database settings or Discord secrets are
passed to the child process. The child runs in a temporary workspace; its auth comes from the
normal Codex login (CODEX_HOME/auth.json) under the service account.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from agent_vl import AgentQueue, AgentRunner, DONE, RUNNING

from codex_vision import CodexSchemaError, build_codex_prompt, parse_codex_result_text


class CodexCliError(RuntimeError):
    """The Codex CLI is unavailable, timed out or returned an unusable response."""


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _bool(name: str, default: bool = False) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def _child_env() -> Dict[str, str]:
    """Minimal environment: no S-Mart/eBay/Discord/Cursor/database secrets."""
    allow = {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "CODEX_HOME", "USER", "LOGNAME"}
    env = {k: v for k, v in os.environ.items() if k in allow}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["NO_COLOR"] = "1"
    env["CI"] = "1"
    env["TERM"] = "dumb"
    return env


@dataclass(frozen=True)
class CodexCliConfig:
    binary: str = "codex"
    model: str = ""
    timeout_s: float = 300.0
    sandbox: str = "read-only"
    ephemeral: bool = True
    skip_git_repo_check: bool = True
    ignore_user_config: bool = False
    keep_temp: bool = False
    schema_file: Optional[str] = None

    @classmethod
    def from_env(cls) -> "CodexCliConfig":
        return cls(
            binary=_env("CODEX_CLI_BIN", "codex"),
            model=_env("CODEX_VISION_MODEL"),
            timeout_s=float(_env("CODEX_VISION_TIMEOUT_SECONDS", "300") or 300),
            sandbox=_env("CODEX_VISION_SANDBOX", "read-only") or "read-only",
            ephemeral=_bool("CODEX_VISION_EPHEMERAL", True),
            skip_git_repo_check=_bool("CODEX_VISION_SKIP_GIT_REPO_CHECK", True),
            ignore_user_config=_bool("CODEX_VISION_IGNORE_USER_CONFIG", False),
            keep_temp=_bool("CODEX_VISION_KEEP_TEMP", False),
            schema_file=_env("CODEX_VISION_SCHEMA_FILE") or None,
        )

    @property
    def available(self) -> bool:
        return bool(shutil.which(self.binary))

    def probe(self) -> Dict[str, Any]:
        """Report CLI version and required flags without running a model turn."""
        if not self.available:
            raise CodexCliError(f"Codex CLI not found: {self.binary}")
        try:
            version = subprocess.run(
                [self.binary, "--version"], capture_output=True, text=True, timeout=15,
                env=_child_env(), check=False,
            ).stdout.strip()
            help_text = subprocess.run(
                [self.binary, "exec", "--help"], capture_output=True, text=True, timeout=15,
                env=_child_env(), check=False,
            ).stdout
        except (OSError, subprocess.TimeoutExpired) as e:
            raise CodexCliError(f"Codex CLI probe failed: {type(e).__name__}") from e
        missing = [flag for flag in ("--image", "--output-schema", "--output-last-message", "--ephemeral") if flag not in help_text]
        if missing:
            raise CodexCliError("Codex CLI lacks required flags: " + ", ".join(missing))
        return {"version": version or "unknown", "binary": shutil.which(self.binary) or self.binary}


def _default_schema_path() -> Path:
    return Path(__file__).resolve().with_name("codex_vision.schema.json")


class CodexCliClient:
    def __init__(self, config: Optional[CodexCliConfig] = None):
        self.config = config or CodexCliConfig.from_env()

    def analyze(self, job: Mapping[str, Any]) -> str:
        """Run one vision turn; return the raw final message text."""
        if not self.config.available:
            raise CodexCliError(f"Codex CLI not found: {self.config.binary}")
        files = [Path(str(f.get("path") or "")) for f in job.get("files") or [] if f.get("path")]
        if not files or any(not p.is_file() for p in files):
            raise CodexCliError("queued photos are missing on disk")
        prompt = build_codex_prompt(job, photo_ids=[f"photo_{i + 1:03d}" for i in range(len(files))])
        schema = Path(self.config.schema_file) if self.config.schema_file else _default_schema_path()
        if not schema.is_file():
            raise CodexCliError(f"vision schema file missing: {schema}")
        tmp = Path(tempfile.mkdtemp(prefix="s-mart-codex-"))
        out = tmp / "last-message.json"
        try:
            argv = [self.config.binary, "exec"]
            if self.config.ephemeral:
                argv.append("--ephemeral")
            argv += ["--sandbox", self.config.sandbox]
            if self.config.skip_git_repo_check:
                argv.append("--skip-git-repo-check")
            if self.config.ignore_user_config:
                argv.append("--ignore-user-config")
            argv += ["--color", "never", "--cd", str(tmp), "--output-schema", str(schema), "--output-last-message", str(out)]
            if self.config.model:
                argv += ["--model", self.config.model]
            for image in files:
                argv += ["--image", str(image)]
            argv.append("-")
            try:
                p = subprocess.Popen(
                    argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, cwd=str(tmp), env=_child_env(), start_new_session=True,
                )
            except OSError as e:
                raise CodexCliError(f"could not start Codex CLI: {type(e).__name__}") from e
            try:
                stdout, stderr = p.communicate(prompt, timeout=self.config.timeout_s)
            except subprocess.TimeoutExpired as e:
                _kill_group(p)
                raise CodexCliError(f"Codex CLI timed out after {int(self.config.timeout_s)}s") from e
            if p.returncode != 0:
                detail = (stderr or stdout or "").strip().splitlines() or ["no output"]
                raise CodexCliError(f"Codex CLI exit {p.returncode}: {detail[-1][:240]}")
            text = out.read_text(encoding="utf-8", errors="replace").strip() if out.is_file() else ""
            return text or (stdout or "").strip()
        finally:
            if not self.config.keep_temp:
                shutil.rmtree(tmp, ignore_errors=True)


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        pass
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        try:
            if stream is not None:
                stream.close()
        except OSError:
            pass



class CodexCliRunner(AgentRunner):
    """Drain the shared durable AgentQueue with local Codex CLI turns.

    Uses the same queue states/events/backoff as the Cursor runner, so intake code and
    `AgentVl` do not need a second execution path. Concurrency defaults to 1 because the
    production VPS is small; the model is called outside the intake request path.
    """

    def __init__(self, queue: AgentQueue, codex: CodexCliClient, *, concurrency: int = 1,
                 timeout_s: float = 300.0, on_event=None, backoff=None):
        kwargs = {"concurrency": concurrency, "timeout_s": timeout_s, "on_event": on_event}
        if backoff is not None:
            kwargs["backoff"] = backoff
        super().__init__(queue, None, **kwargs)  # type: ignore[arg-type]
        self.codex = codex

    @classmethod
    def from_env(cls, queue: Optional[AgentQueue] = None, **kw: Any) -> "CodexCliRunner":
        config = CodexCliConfig.from_env()
        if not config.available:
            raise CodexCliError(f"Codex CLI not found: {config.binary}")
        conc = int(_env("CODEX_VISION_CONCURRENCY", "1") or 1)
        return cls(
            queue or AgentQueue.from_env(), CodexCliClient(config),
            concurrency=max(1, min(4, conc)), timeout_s=config.timeout_s, **kw,
        )

    def _launch(self, job: Dict[str, Any], now: float) -> None:
        attempt = int(job.get("attempts") or 0) + 1
        job = self.queue.update(
            job["id"], state=RUNNING, attempts=attempt, started_at=now, error=None,
            provider="codex_cli", codex_model=self.codex.config.model or "default",
        )
        self._emit("launched", job)
        try:
            text = self.codex.analyze(job)
        except CodexCliError as e:
            self._attempt_failed(job, attempt, f"codex failed: {e}"[:300], now)
            return
        try:
            parsed = parse_codex_result_text(text, n_photos=int(job.get("n_photos") or 1), is_lot=bool(job.get("is_lot")))
        except CodexSchemaError as e:
            self.queue.update(job["id"], feedback=str(e)[:600])
            self._attempt_failed(job, attempt, f"invalid result: {e}"[:300], now)
            return
        job = self.queue.update(job["id"], state=DONE, result=parsed, finished_at=now, error=None, feedback="")
        self._emit("done", job)

    def _poll(self, job: Dict[str, Any], now: float) -> None:
        # Turns are synchronous in _launch; no remote run to poll.
        return

    def tick(self) -> None:
        # A crash can leave a Codex job RUNNING with no process. Recover it before draining.
        for job in self.queue.all():
            if job.get("state") == RUNNING:
                self.queue.update(job["id"], state="queued", error="requeued after runner restart", next_at=0)
        super().tick()

    def start(self, interval: float = 5.0):
        import threading

        t = threading.Thread(target=self.run_forever, args=(interval,), daemon=True, name="codex-cli-runner")
        t.start()
        return t


def main(argv: Optional[list] = None) -> int:
    """Standalone queue drain for staging/tests: python3 -m codex_cli --once --status."""
    import argparse
    import json

    ap = argparse.ArgumentParser(description="drain the codex_cli vision queue")
    ap.add_argument("--once", action="store_true", help="one launch pass, then exit")
    ap.add_argument("--status", action="store_true", help="print queue counts and exit")
    ap.add_argument("--requeue-failed", action="store_true")
    args = ap.parse_args(argv)
    q = AgentQueue.from_env()
    if args.status:
        print(json.dumps({"queue": q.counts(), "dir": str(q.root), "codex": CodexCliConfig.from_env().available}))
        return 0
    try:
        runner = CodexCliRunner.from_env(q)
    except CodexCliError as e:
        print(f"codex runner unavailable: {e}")
        return 2
    if args.requeue_failed:
        for job in q.all():
            if job.get("state") == "failed":
                runner.requeue(job["id"])
    if args.once:
        runner.tick()
        print(json.dumps({"queue": q.counts()}))
        return 0
    runner.run_forever()
    return 0


