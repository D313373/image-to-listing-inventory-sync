"""Devin customer service for eBay buyer messages (Ask Seller a Question), DB-backed.

Each sync run:
1. sends staff-approved replies queued by the Discord agent (outbox JSON files);
2. collects finished Devin sessions and acts on them;
3. opens one Devin session per new unanswered buyer message.

Policy: Devin answers routine questions and price haggles on its own (price decisions are computed here with the
97/90/85 Best Offer rule and handed to Devin; Devin only words them). Requests to ship to a freight forwarder or a
blocked country are declined. Returns, refunds, cancellations, damage claims and anything unclear go to #approvals with
Devin's draft; staff tell the Discord agent to send it (or their own wording), which drops a file into the outbox.

    python3 -m ebay.buyer_cs            # dry run: no eBay replies, no Devin sessions
    python3 -m ebay.buyer_cs --apply    # also needs EBAY_BUYER_CS_APPLY=1
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from . import ops_alerts, units_sync
from .best_offers import decide_action
from .role_settings import api_key_for, apply_to_env

DEFAULT_STATE = "/opt/s-mart-discord-ops/state/buyer-cs.json"
DEFAULT_OUTBOX = "/opt/s-mart-discord-ops/state/buyer-cs-outbox"
DEFAULT_MESSAGE_CENTER = "/opt/s-mart-discord-ops/state/message-center.json"
AUTO_CATEGORIES = {"routine", "haggle", "shipping_restricted"}
CATEGORIES = ["routine", "haggle", "shipping_restricted", "return_refund", "cancellation", "damage_or_missing", "other_needs_human"]
OUTPUT_SCHEMA = {
    "type": "object",
    "required": ["category", "send", "reply", "reason"],
    "properties": {
        "category": {"type": "string", "enum": CATEGORIES},
        "send": {"type": "boolean"},
        "reply": {"type": "string"},
        "reason": {"type": "string"},
    },
}
_SPEC = re.compile(r"\b\d+(?:\.\d+)?\s*(?:gb|tb|mb|ghz|mhz|mm|in|inch|w|v|pin|pcs|x)\b", re.I)
_PRICE = re.compile(r"\$\s*(\d{1,6}(?:\.\d{1,2})?)|\b(\d{1,6}(?:\.\d{1,2})?)\s*(?:dollars|usd|bucks)\b|\b(?:offer|pay|do|take|for|at)\s+\$?(\d{1,6}(?:\.\d{1,2})?)\b", re.I)


def _env(env: Mapping[str, str], name: str, default: str = "") -> str:
    return (env.get(name) or default).strip()


def _truthy(v: str) -> bool:
    return v.strip().lower() in {"1", "true", "yes", "on"}


def offer_amount(text: str) -> Optional[float]:
    """One unambiguous price the buyer proposes, else None ("32GB" is not $32)."""
    scrubbed = _SPEC.sub(" ", html.unescape(text or ""))
    found: List[float] = []
    for m in _PRICE.finditer(scrubbed):
        for g in m.groups():
            if g:
                v = round(float(g), 2)
                if v not in found:
                    found.append(v)
    if len(found) != 1 or not (1 <= found[0] <= 100_000):
        return None
    return found[0]


def plain_text(value: Any, limit: int = 1500) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()[:limit]


def load_state(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {"messages": dict(data.get("messages") or {}), "haggle": dict(data.get("haggle") or {})}
    except (OSError, ValueError):
        return {"messages": {}, "haggle": {}}


def save_state(path: Path, state: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, default=str) + "\n", encoding="utf-8")
    tmp.replace(path)


def unit_for_item(rows: Iterable[Mapping[str, Any]], item_id: str) -> Optional[Mapping[str, Any]]:
    item_id = str(item_id or "").strip()
    if not item_id:
        return None
    hits = [r for r in rows if str(r.get("ebay_item_id") or "").strip() == item_id]
    live = [r for r in hits if int(float(r.get("qty_on_hand") or 0)) > 0]
    return (live or hits or [None])[0]


def price_decision(unit: Optional[Mapping[str, Any]], body: str, rounds: int) -> Optional[Dict[str, Any]]:
    if not unit:
        return None
    offer = offer_amount(body)
    try:
        list_price = round(float(unit.get("list_price") or 0), 2)
    except (TypeError, ValueError):
        list_price = 0.0
    if offer is None or list_price <= 0:
        return None
    action, counter, note = decide_action(list_price=list_price, offer_price=offer, rounds_done=rounds)
    return {"action": action, "counter": counter, "offer": offer, "list_price": list_price, "note": note}


def build_prompt(msg: Mapping[str, Any], unit: Optional[Mapping[str, Any]], decision: Optional[Mapping[str, Any]], env: Mapping[str, str]) -> str:
    excluded = _env(env, "SHIPPING_EXCLUDED_COUNTRIES", "Turkey, Kazakhstan, Kyrgyzstan, Uzbekistan")
    if unit:
        listing = (
            f"Title: {unit.get('title') or msg.get('title') or ''}\nPrice: ${unit.get('list_price') or '?'}\n"
            f"Quantity available: {unit.get('qty_on_hand') or 0}\nCondition: {unit.get('condition_id') or unit.get('condition') or 'unknown'}\n"
            f"Description: {plain_text(unit.get('description_html') or unit.get('description'))}"
        )
    else:
        listing = f"Title: {msg.get('title') or 'unknown'} (no matching unit in our database; do not state stock or price facts)"
    if decision:
        if decision["action"] == "Accept":
            price_rule = f"PRICE DECISION (follow exactly): accept ${decision['offer']:.2f}. Ask them to send a Best Offer for that amount (Make Offer button) or buy at that price, since a sale can't be completed from messages."
        elif decision["action"] == "Counter":
            price_rule = f"PRICE DECISION (follow exactly): counter at ${decision['counter']:.2f}. Invite a Best Offer at that amount. Never mention any other number, floor or percentage."
        else:
            price_rule = f"PRICE DECISION (follow exactly): politely decline ${decision['offer']:.2f}; the listed price of ${decision['list_price']:.2f} is already competitive. Do not counter."
    else:
        price_rule = "No price decision was computed. If the buyer asks for a discount without naming a number, invite them to use the Make Offer button. Never invent a price."
    return f"""You are the customer service agent for S-Mart, a small eBay seller of used computer parts and office equipment. Write the seller's reply to one eBay buyer message and return it ONLY as structured output. Do not browse, use repositories, write files or ask questions. Work only from the information below.

Listing:
{listing}

Buyer {msg.get('sender_id') or ''} wrote:
\"\"\"{plain_text(msg.get('body'), 2000)}\"\"\"

{price_rule}

Policy:
- We ship only to the United States, by USPS. We do not ship to {excluded}.
- We never ship to freight forwarders, package forwarding or reshipping services (for example Havvo, MyUS, Shipito, Globalbox, or addresses with forwarder customer/suite codes). If the buyer asks to ship to one or to another country, politely decline and say we can only ship to a direct US delivery address (category shipping_restricted, send true).
- Never offer deals or payment outside eBay, never share contact details, never promise refunds, returns, cancellations, delivery dates or warranty. Do not claim facts not in the listing; if unsure, say you will check and category other_needs_human.
- Returns, refunds, cancellations, damaged/missing/wrong items, or anything that needs a human decision: category return_refund / cancellation / damage_or_missing / other_needs_human, send false, and draft a polite holding reply staff can approve.
- Routine questions (specs, compatibility, condition, availability, combined shipping on multiple items, shipping speed in general terms) are category routine, send true. Price talks follow the PRICE DECISION and are category haggle, send true.
- Reply in plain text, friendly and short (under 600 characters), signed "Thanks, S-Mart". reason: one sentence for staff."""


class DevinClient:
    def __init__(self, api_key: str, org_id: str, base: str = "https://api.devin.ai", http: Optional[Callable[..., Tuple[int, Any]]] = None):
        self.key, self.org, self.base = api_key, org_id, base.rstrip("/")
        self.http = http or self._http

    def _http(self, method: str, url: str, body: Optional[dict]) -> Tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read().decode() or "{}"
                return r.status, json.loads(raw)
        except urllib.error.HTTPError as e:
            return e.code, {"detail": e.read().decode(errors="replace")[:200]}

    def call(self, method: str, path: str, body: Optional[dict] = None) -> Tuple[int, Any]:
        return self.http(method, f"{self.base}/v3/organizations/{self.org}{path}", body)

    def create(self, prompt: str, title: str, env: Mapping[str, str]) -> str:
        body: Dict[str, Any] = {
            "prompt": prompt, "title": title, "tags": ["s-mart-buyer-cs"],
            "structured_output_schema": OUTPUT_SCHEMA, "structured_output_required": True,
            "memory_enabled": False, "knowledge_ids": [], "secret_ids": [], "repos": [], "resumable": False,
        }
        if _env(env, "DEVIN_CS_MAX_ACU"):
            body["max_acu_limit"] = int(_env(env, "DEVIN_CS_MAX_ACU"))
        if _env(env, "DEVIN_CS_MODE"):
            body["devin_mode"] = _env(env, "DEVIN_CS_MODE")
        status, data = self.call("POST", "/sessions", body)
        sid = str((data or {}).get("session_id") or (data or {}).get("devin_id") or "")
        if status >= 300 or not sid:
            raise RuntimeError(f"Devin create session HTTP {status}: {str(data)[:120]}")
        return sid

    def result(self, sid: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """('running'|'done'|'failed', structured_output)."""
        status, data = self.call("GET", f"/sessions/{sid}")
        if status >= 300:
            return "running", None
        out = data.get("structured_output")
        st, detail = str(data.get("status") or "").lower(), str(data.get("status_detail") or "").lower()
        if isinstance(out, dict) and out.get("reply") is not None and (st in ("exit", "suspended") or detail in ("finished", "waiting_for_user")):
            return "done", out
        if st == "error" or (st in ("exit", "suspended") and not isinstance(out, dict)):
            return "failed", None
        return "running", None

    def archive(self, sid: str) -> None:
        try:
            self.call("POST", f"/sessions/{sid}/archive")
        except Exception:  # noqa: BLE001
            pass


ANTHROPIC_DEFAULT_MODEL = "claude-sonnet-4-20250514"
GEMINI_DEFAULT_MODEL = "gemini-2.5-flash"
CLINE_DEFAULT_MODEL = "anthropic/claude-sonnet-4-6"
AI_GATEWAY_DEFAULT_MODEL = "nvidia/nemotron-3.5-lightning-free"
AI_GATEWAY_BASE = "https://ai-gateway.vercel.sh/v1"
ANTHROPIC_RULES = (
    "Return ONLY one JSON object, with no markdown fence, using exactly these keys: "
    '{"category":"routine|haggle|shipping_restricted|return_refund|cancellation|damage_or_missing|other_needs_human",'
    '"send":true|false,"reply":"<plain text under 600 chars>","reason":"<one sentence>"}.'
)


def _extract_json_object(text: str) -> Dict[str, Any]:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```(?:json)?\s*", "", s, flags=re.I)
        s = re.sub(r"\s*```$", "", s)
    start, end = s.find("{"), s.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in model reply")
    out = json.loads(s[start:end + 1])
    if not isinstance(out, dict):
        raise ValueError("model reply is not a JSON object")
    category = str(out.get("category") or "other_needs_human")
    if category not in CATEGORIES:
        category = "other_needs_human"
    return {
        "category": category,
        "send": out.get("send") is True,
        "reply": str(out.get("reply") or "").strip()[:600],
        "reason": str(out.get("reason") or "")[:300],
    }


class AnthropicClient:
    """Direct Claude Messages API client with the same tiny interface as DevinClient."""

    def __init__(
        self,
        api_key: str,
        model: str = ANTHROPIC_DEFAULT_MODEL,
        base: str = "https://api.anthropic.com",
        http: Optional[Callable[..., Tuple[int, Any]]] = None,
    ):
        self.key, self.model, self.base = api_key, model, base.rstrip("/")
        self.http = http or self._http
        self.results: Dict[str, Tuple[str, Optional[Dict[str, Any]]]] = {}

    def _http(self, method: str, url: str, body: Optional[dict]) -> Tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "x-api-key": self.key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read().decode() or "{}"
                return r.status, json.loads(raw)
        except urllib.error.HTTPError as e:
            return e.code, {"detail": e.read().decode(errors="replace")[:300]}

    def call(self, method: str, path: str, body: Optional[dict] = None) -> Tuple[int, Any]:
        return self.http(method, f"{self.base}{path}", body)

    def create(self, prompt: str, title: str, env: Mapping[str, str]) -> str:
        model = _env(env, "ANTHROPIC_CS_MODEL") or _env(env, "ANTHROPIC_MODEL") or self.model
        body: Dict[str, Any] = {
            "model": model,
            "max_tokens": int(_env(env, "ANTHROPIC_CS_MAX_TOKENS") or "1200"),
            "messages": [{"role": "user", "content": prompt + "\n\n" + ANTHROPIC_RULES}],
        }
        status, data = self.call("POST", "/v1/messages", body)
        if status >= 300:
            raise RuntimeError(f"Anthropic messages HTTP {status}: {str(data)[:160]}")
        parts = [str(b.get("text") or "") for b in (data or {}).get("content") or [] if isinstance(b, dict)]
        out = _extract_json_object("".join(parts))
        sid = f"anthropic-{uuid.uuid4().hex}"
        self.results[sid] = ("done", out)
        return sid

    def result(self, sid: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        return self.results.get(sid, ("failed", None))

    def archive(self, sid: str) -> None:
        self.results.pop(sid, None)


class GeminiClient:
    """Direct Gemini generateContent client with the same tiny interface."""

    def __init__(
        self,
        api_key: str,
        model: str = GEMINI_DEFAULT_MODEL,
        base: str = "https://generativelanguage.googleapis.com",
        http: Optional[Callable[..., Tuple[int, Any]]] = None,
    ):
        self.key, self.model, self.base = api_key, model, base.rstrip("/")
        self.http = http or self._http
        self.results: Dict[str, Tuple[str, Optional[Dict[str, Any]]]] = {}

    def _http(self, method: str, url: str, body: Optional[dict]) -> Tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={"x-goog-api-key": self.key, "Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read().decode() or "{}"
                return r.status, json.loads(raw)
        except urllib.error.HTTPError as e:
            return e.code, {"detail": e.read().decode(errors="replace")[:300]}

    def call(self, method: str, path: str, body: Optional[dict] = None) -> Tuple[int, Any]:
        return self.http(method, f"{self.base}{path}", body)

    def create(self, prompt: str, title: str, env: Mapping[str, str]) -> str:
        model = _env(env, "GEMINI_CS_MODEL") or _env(env, "GEMINI_MODEL") or self.model
        body: Dict[str, Any] = {
            "contents": [{"parts": [{"text": prompt + "\n\n" + ANTHROPIC_RULES}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        }
        url = f"/v1beta/models/{urllib.parse.quote(model, safe='')}:generateContent"
        status, data = self.call("POST", url, body)
        if status >= 300:
            raise RuntimeError(f"Gemini generateContent HTTP {status}: {str(data)[:160]}")
        candidates = (data or {}).get("candidates") or []
        parts: List[Any] = []
        if candidates and isinstance(candidates[0], dict):
            parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
        out = _extract_json_object(text)
        sid = f"gemini-{uuid.uuid4().hex}"
        self.results[sid] = ("done", out)
        return sid

    def result(self, sid: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        return self.results.get(sid, ("failed", None))

    def archive(self, sid: str) -> None:
        self.results.pop(sid, None)


class ClineClient:
    """Cline API (OpenAI-compatible chat completions) with the same tiny interface."""

    LABEL = "Cline"
    SID_PREFIX = "cline"
    MODEL_ENVS: Tuple[str, ...] = ("CLINE_CS_MODEL", "CLINE_MODEL")
    EXTRA_HEADERS: Dict[str, str] = {"X-Response-Format": "openai"}

    def __init__(
        self,
        api_key: str,
        model: str = CLINE_DEFAULT_MODEL,
        base: str = "https://api.cline.bot/api/v1",
        http: Optional[Callable[..., Tuple[int, Any]]] = None,
    ):
        self.key, self.model, self.base = api_key, model, base.rstrip("/")
        self.http = http or self._http
        self.results: Dict[str, Tuple[str, Optional[Dict[str, Any]]]] = {}

    def _http(self, method: str, url: str, body: Optional[dict]) -> Tuple[int, Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json", "Accept": "application/json", **self.EXTRA_HEADERS},
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read().decode() or "{}"
                return r.status, json.loads(raw)
        except urllib.error.HTTPError as e:
            return e.code, {"detail": e.read().decode(errors="replace")[:300]}

    def call(self, method: str, path: str, body: Optional[dict] = None) -> Tuple[int, Any]:
        return self.http(method, f"{self.base}{path}", body)

    def create(self, prompt: str, title: str, env: Mapping[str, str]) -> str:
        model = next((_env(env, k) for k in self.MODEL_ENVS if _env(env, k)), "") or self.model
        body: Dict[str, Any] = {
            "model": model,
            "temperature": 0,
            "stream": False,
            "messages": [{"role": "user", "content": prompt + "\n\n" + ANTHROPIC_RULES}],
        }
        status, data = self.call("POST", "/chat/completions", body)
        if status >= 300:
            raise RuntimeError(f"{self.LABEL} chat completions HTTP {status}: {str(data)[:160]}")
        choices = (data or {}).get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            content = str((choices[0].get("message") or {}).get("content") or "")
        out = _extract_json_object(content)
        sid = f"{self.SID_PREFIX}-{uuid.uuid4().hex}"
        self.results[sid] = ("done", out)
        return sid

    def result(self, sid: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        return self.results.get(sid, ("failed", None))

    def archive(self, sid: str) -> None:
        self.results.pop(sid, None)


class AiGatewayClient(ClineClient):
    """Vercel AI Gateway (OpenAI-compatible chat completions)."""

    LABEL = "AI Gateway"
    SID_PREFIX = "ai_gateway"
    MODEL_ENVS = ("AI_GATEWAY_CS_MODEL", "AI_GATEWAY_MODEL")
    EXTRA_HEADERS: Dict[str, str] = {}

    def __init__(
        self,
        api_key: str,
        model: str = AI_GATEWAY_DEFAULT_MODEL,
        base: str = AI_GATEWAY_BASE,
        http: Optional[Callable[..., Tuple[int, Any]]] = None,
        sleep: Callable[[float], None] = time.sleep,
        retries: int = 4,
    ):
        super().__init__(api_key, model, base, http)
        self.sleep, self.retries = sleep, retries

    def call(self, method: str, path: str, body: Optional[dict] = None) -> Tuple[int, Any]:
        """Free gateway models allow ~5 requests/minute; wait out a 429 instead of failing the message."""
        for attempt in range(self.retries + 1):
            status, data = super().call(method, path, body)
            if status != 429 or attempt == self.retries:
                return status, data
            self.sleep(15.0 * (attempt + 1))
        return status, data


def _parse_cline_json_output(text: str) -> str:
    """Pull the final assistant text out of `cline --json` NDJSON (run_result preferred)."""
    final = ""
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        typ = obj.get("type")
        if typ == "run_result":
            reason = str(obj.get("finishReason") or "")
            answer = str(obj.get("text") or "").strip()
            if answer:
                final = answer
                if reason not in ("aborted", "error", "stopped"):
                    break
        elif typ == "agent_event":
            event = obj.get("event")
            if isinstance(event, dict) and event.get("type") == "done":
                answer = str(event.get("text") or "").strip()
                if answer and not final:
                    final = answer
    final = final or (text or "").strip()
    return re.sub(r"^\s*Submission recorded\s*(?:\([^)]*\))?\s*:?\s*", "", final, flags=re.IGNORECASE).strip()


def _cline_cli_child_env() -> Dict[str, str]:
    allow = {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "LOGNAME"}
    child = {k: v for k, v in os.environ.items() if k in allow and v}
    child.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    child["NO_COLOR"] = "1"
    child["CI"] = "1"
    child["TERM"] = "dumb"
    child["CLINE_TRUST_WORKSPACE"] = "1"
    return child


def _kill_cline_process(proc: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass


class ClineCliClient:
    """Local Cline CLI client with the same tiny interface as DevinClient.

    The CLI uses its own login (``cline auth``), so no Cline Cloud credits or
    API key are consumed; the prompt is a single agent turn that must return
    the structured JSON reply.
    """

    def __init__(
        self,
        binary: str = "cline",
        model: str = "",
        timeout_s: float = 300.0,
        run: Optional[Callable[..., str]] = None,
    ):
        self.binary = binary
        self.model = model
        self.timeout_s = timeout_s
        self.run = run or self._run
        self.results: Dict[str, Tuple[str, Optional[Dict[str, Any]]]] = {}

    def _run(self, prompt: str, model: str, timeout_s: float) -> str:
        binary = self.binary
        if not shutil.which(binary):
            raise RuntimeError(f"Cline CLI not found: {binary}")
        tmp = Path(tempfile.mkdtemp(prefix="s-mart-cs-cline-"))
        argv = [binary, "--json", "--auto-approve", "true", "--retries", "1", "-t", str(int(timeout_s))]
        if _env(os.environ, "CLINE_CLI_CONFIG", ""):
            argv += ["--config", _env(os.environ, "CLINE_CLI_CONFIG", "")]
        if _env(os.environ, "CLINE_CLI_PROVIDER", ""):
            argv += ["-P", _env(os.environ, "CLINE_CLI_PROVIDER", "")]
        if model and model.lower() != "default":
            argv += ["-m", model]
        argv += ["--cwd", str(tmp), prompt]
        try:
            try:
                p = subprocess.Popen(
                    argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, cwd=str(tmp), env=_cline_cli_child_env(), start_new_session=True,
                )
            except OSError as e:
                raise RuntimeError(f"could not start Cline CLI: {type(e).__name__}") from e
            try:
                stdout, stderr = p.communicate(timeout=timeout_s + 30)
            except subprocess.TimeoutExpired:
                _kill_cline_process(p)
                raise RuntimeError(f"Cline CLI timed out after {int(timeout_s)}s")
            if p.returncode != 0:
                detail = (stderr or stdout or "").strip().splitlines() or ["no output"]
                raise RuntimeError(f"Cline CLI exit {p.returncode}: {detail[-1][:240]}")
            answer = _parse_cline_json_output(stdout)
            if not answer:
                detail = ((stderr or stdout or "").strip().splitlines() or ["no output"])[-1]
                raise RuntimeError(f"Cline CLI returned no answer: {detail[:240]}")
            return answer
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def create(self, prompt: str, title: str, env: Mapping[str, str]) -> str:
        model = _env(env, "CLINE_CLI_CS_MODEL") or _env(env, "CLINE_CLI_MODEL") or self.model
        text = self.run(prompt + "\n\n" + ANTHROPIC_RULES, model=model, timeout_s=self.timeout_s)
        out = _extract_json_object(text)
        sid = f"cline_cli-{uuid.uuid4().hex}"
        self.results[sid] = ("done", out)
        return sid

    def result(self, sid: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        return self.results.get(sid, ("failed", None))

    def archive(self, sid: str) -> None:
        self.results.pop(sid, None)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _approval_text(mid: str, rec: Mapping[str, Any]) -> str:
    draft = rec.get("draft") or "(no draft; the CS agent could not answer)"
    return (
        f"Buyer message needs a decision ({rec.get('category') or 'needs human'}): eBay message {mid} from {rec.get('buyer')} "
        f"about item {rec.get('item_id')} \"{str(rec.get('title') or '')[:60]}\": \"{plain_text(rec.get('body'), 300)}\" "
        f"Draft: \"{draft[:500]}\" Tell @S-Mart \"send {mid}\" to send the draft, or \"send {mid}: your wording\"."
    )


def process(
    *,
    rows: List[Mapping[str, Any]],
    fetch_messages: Callable[[], List[Dict[str, Any]]],
    reply: Callable[..., Dict[str, Any]],
    devin: Optional[DevinClient],
    state_path: Path,
    outbox: Path,
    apply: bool,
    env: Mapping[str, str],
    post: Callable[..., Any] = ops_alerts.channel_post,
    sleep: Callable[[float], None] = time.sleep,
    wait_sec: float = 0,
    now: Callable[[], datetime] = _now,
) -> Dict[str, Any]:
    state = load_state(state_path)
    msgs: Dict[str, Dict[str, Any]] = state["messages"]
    report: Dict[str, Any] = {"apply": apply, "new": 0, "auto_replied": [], "needs_approval": [], "staff_sent": [], "errors": []}

    def send_reply(mid: str, rec: Dict[str, Any], body: str) -> bool:
        res = reply(parent_message_id=mid, recipient_id=rec.get("buyer") or "", body=body, item_id=rec.get("item_id") or "")
        if not res.get("ok"):
            report["errors"].append(f"{mid}: reply failed {str(res.get('error') or res)[:120]}")
            ops_alerts.alert("buyer-cs", f"could not send reply to eBay message {mid}", key=f"buyer-cs:reply:{mid}", environ=env)
            return False
        return True

    # 1. Staff-approved replies from the Discord agent.
    if outbox.is_dir():
        for f in sorted(outbox.glob("*.json")):
            try:
                job = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                f.unlink(missing_ok=True)
                continue
            mid = str(job.get("messageId") or "")
            rec = msgs.get(mid)
            from_thread = job.get("source") == "thread"
            if rec is None and from_thread and str(job.get("buyer") or "").strip():
                # Older conversation the CS worker never saw; staff reply from its #customer-messages thread.
                rec = {"status": "new", "buyer": str(job["buyer"]), "item_id": str(job.get("itemId") or ""), "body": "", "seen_at": _iso(now())}
                msgs[mid] = rec
            if rec is not None and from_thread and job.get("action") == "resolve":
                rec.update(status="resolved", resolved_by=str(job.get("approvedBy") or ""), resolved_at=_iso(now()))
                f.unlink(missing_ok=True)
                save_state(state_path, state)
                continue
            body = str(job.get("body") or (rec or {}).get("draft") or "").strip()[:2000]
            allowed = rec is not None and (rec.get("status") == "awaiting_approval" or (from_thread and rec.get("status") != "pending_devin"))
            if not allowed or not body:
                f.unlink(missing_ok=True)
                continue
            if not apply:
                continue
            if send_reply(mid, rec, body):
                rec.update(status="sent_by_staff", sent=body, approved_by=str(job.get("approvedBy") or ""), sent_at=_iso(now()))
                report["staff_sent"].append(mid)
                post("approvals", f"Sent reply to eBay message {mid} ({rec.get('buyer')}), approved by {rec.get('approved_by') or 'staff'}.", environ=env)
                f.unlink(missing_ok=True)
                save_state(state_path, state)

    # 2. New buyer messages -> Devin sessions.
    created: List[str] = []
    for m in fetch_messages():
        mid = str(m.get("message_id") or "").strip()
        if not mid or mid in msgs or not str(m.get("sender_id") or "").strip():
            continue
        report["new"] += 1
        unit = unit_for_item(rows, str(m.get("item_id") or ""))
        key = f"{m.get('item_id')}:{m.get('sender_id')}"
        decision = price_decision(unit, str(m.get("body") or ""), int(state["haggle"].get(key) or 0))
        rec: Dict[str, Any] = {
            "status": "new", "buyer": m.get("sender_id"), "item_id": m.get("item_id"), "title": (unit or {}).get("title") or m.get("title"),
            "body": m.get("body"), "unit": (unit or {}).get("id"), "decision": decision, "seen_at": _iso(now()),
        }
        if not apply or devin is None:
            report.setdefault("would_start", []).append(mid)
            continue
        try:
            rec["session"] = devin.create(build_prompt(m, unit, decision, env), f"eBay buyer {m.get('sender_id')} item {m.get('item_id')}", env)
            rec["status"] = "pending_devin"
            created.append(mid)
        except Exception as e:  # noqa: BLE001
            rec.update(status="awaiting_approval", category="other_needs_human", draft="")
            report["errors"].append(f"{mid}: {str(e)[:120]}")
            post("approvals", _approval_text(mid, rec), environ=env)
            report["needs_approval"].append(mid)
        msgs[mid] = rec
        save_state(state_path, state)

    # 3. Finished sessions -> reply or approval card.
    deadline = time.monotonic() + (wait_sec if created else 0)
    while True:
        pending = [mid for mid, r in msgs.items() if r.get("status") == "pending_devin"]
        for mid in pending:
            rec = msgs[mid]
            outcome, out = devin.result(rec["session"]) if devin else ("running", None)
            age = now() - datetime.strptime(rec.get("seen_at") or _iso(now()), "%Y-%m-%dT%H:%M:%S.000Z").replace(tzinfo=timezone.utc)
            if outcome == "running" and age < timedelta(minutes=30):
                continue
            out = out or {}
            rec.update(category=out.get("category") or "other_needs_human", draft=str(out.get("reply") or "").strip(), reason=out.get("reason") or outcome)
            auto = outcome == "done" and out.get("send") is True and rec["category"] in AUTO_CATEGORIES and rec["draft"]
            if auto and send_reply(mid, rec, rec["draft"]):
                rec.update(status="auto_replied", sent=rec["draft"], sent_at=_iso(now()))
                report["auto_replied"].append(mid)
                d = rec.get("decision") or {}
                if rec["category"] == "haggle" and d.get("action") == "Counter":
                    k = f"{rec.get('item_id')}:{rec.get('buyer')}"
                    state["haggle"][k] = int(state["haggle"].get(k) or 0) + 1
                post("orders-cs", f"CS agent answered eBay buyer {rec.get('buyer')} about item {rec.get('item_id')} ({rec['category']}): {rec['draft'][:300]}", environ=env)
            else:
                rec["status"] = "awaiting_approval"
                report["needs_approval"].append(mid)
                post("approvals", _approval_text(mid, rec), environ=env)
            if devin:
                devin.archive(rec["session"])
            save_state(state_path, state)
        if not [m for m, r in msgs.items() if r.get("status") == "pending_devin"] or time.monotonic() >= deadline:
            break
        sleep(10)

    report["pending"] = [m for m, r in msgs.items() if r.get("status") == "pending_devin"]
    report["awaiting_approval"] = [m for m, r in msgs.items() if r.get("status") == "awaiting_approval"]
    save_state(state_path, state)
    return report


def conversation_key(item_id: Any, buyer: Any) -> str:
    return f"{str(item_id or '').strip()}:{str(buyer or '').strip().lower()}"


def build_message_center(
    exchanges: Iterable[Mapping[str, Any]],
    cs_messages: Mapping[str, Mapping[str, Any]],
    now: datetime,
) -> Dict[str, Any]:
    """Group eBay Ask-Seller exchanges into item+buyer conversations for the #customer-messages threads."""
    convs: Dict[str, Dict[str, Any]] = {}

    def conv(item_id: Any, buyer: Any, title: Any) -> Dict[str, Any]:
        key = conversation_key(item_id, buyer)
        c = convs.setdefault(key, {"item_id": str(item_id or ""), "buyer": str(buyer or ""), "title": "", "messages": {}})
        if title and not c["title"]:
            c["title"] = str(title)
        return c

    for ex in exchanges:
        mid = str(ex.get("message_id") or "").strip()
        buyer = str(ex.get("sender_id") or "").strip()
        if not mid or not buyer:
            continue
        c = conv(ex.get("item_id"), buyer, ex.get("item_title"))
        created = str(ex.get("created") or "")
        c["messages"][f"q:{mid}"] = {"id": f"q:{mid}", "message_id": mid, "role": "buyer", "body": plain_text(ex.get("body"), 1800), "created": created}
        resp = plain_text(ex.get("response_body"), 1800)
        if resp:
            c["messages"][f"r:{mid}"] = {"id": f"r:{mid}", "message_id": mid, "role": "seller", "body": resp, "created": created}
    for mid, rec in cs_messages.items():
        sent = plain_text(rec.get("sent"), 1800)
        if not sent or not rec.get("buyer"):
            continue
        c = conv(rec.get("item_id"), rec.get("buyer"), rec.get("title"))
        if f"r:{mid}" not in c["messages"]:
            c["messages"][f"r:{mid}"] = {"id": f"r:{mid}", "message_id": mid, "role": "seller", "body": sent, "created": str(rec.get("sent_at") or rec.get("seen_at") or "")}
    out: Dict[str, Any] = {}
    for key, c in convs.items():
        ordered = sorted(c["messages"].values(), key=lambda m: (m["created"], 0 if m["role"] == "buyer" else 1, m["id"]))
        buyer_msgs = [m for m in ordered if m["role"] == "buyer"]
        out[key] = {**c, "messages": ordered, "latest_message_id": buyer_msgs[-1]["message_id"] if buyer_msgs else "", "updated": ordered[-1]["created"] if ordered else ""}
    return {"generated_at": _iso(now), "conversations": out}


def write_message_center(path: Path, exchanges: Iterable[Mapping[str, Any]], state_path: Path, now: datetime) -> int:
    data = build_message_center(exchanges, load_state(state_path)["messages"], now)
    save_state(path, data)
    return len(data["conversations"])


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Devin customer service for eBay buyer messages")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--wait", type=float, default=float(os.environ.get("BUYER_CS_WAIT_SEC") or 240))
    p.add_argument("--report")
    args = p.parse_args(argv)
    env = dict(os.environ)
    applied_role = apply_to_env("cs", env)
    provider = (applied_role.get("provider") if applied_role else _env(env, "BUYER_CS_PROVIDER")) or "devin"
    provider = provider.strip().lower()
    if provider not in ("devin", "anthropic", "gemini", "cline", "cline_cli", "ai_gateway"):
        print(f"BUYER_CS_PROVIDER={provider} is not supported by this worker (expected devin, anthropic, gemini, cline, cline_cli or ai_gateway)", file=sys.stderr)
        return 2
    apply = args.apply and _truthy(_env(env, "EBAY_BUYER_CS_APPLY"))
    token = _env(env, "S_MART_API_TOKEN") or _env(env, "S_MART_MCP_TOKEN")
    if not token:
        print("S_MART_API_TOKEN is required", file=sys.stderr)
        return 2
    from .auth import get_user_access_token
    from .trading import get_member_messages, reply_to_member_message

    try:
        ebay_token = get_user_access_token()
        api = units_sync.UnitsApi(_env(env, "S_MART_API_BASE") or units_sync.DEFAULT_UNITS_BASE, token)
        days = int(_env(env, "BUYER_CS_LOOKBACK_DAYS", "7"))
        client: Any = None
        if provider == "anthropic":
            key = api_key_for("anthropic", env)
            if key:
                model = _env(env, "ANTHROPIC_CS_MODEL") or _env(env, "ANTHROPIC_MODEL") or ANTHROPIC_DEFAULT_MODEL
                client = AnthropicClient(key, model, _env(env, "ANTHROPIC_API_BASE") or "https://api.anthropic.com")
            else:
                print("BUYER_CS_PROVIDER=anthropic requires ANTHROPIC_API_KEY", file=sys.stderr)
                return 2
        elif provider == "gemini":
            key = api_key_for("gemini", env)
            if key:
                model = _env(env, "GEMINI_CS_MODEL") or _env(env, "GEMINI_MODEL") or GEMINI_DEFAULT_MODEL
                client = GeminiClient(key, model, _env(env, "GEMINI_API_BASE") or "https://generativelanguage.googleapis.com")
            else:
                print("BUYER_CS_PROVIDER=gemini requires GEMINI_API_KEY", file=sys.stderr)
                return 2
        elif provider == "cline":
            key = api_key_for("cline", env)
            if key:
                model = _env(env, "CLINE_CS_MODEL") or _env(env, "CLINE_MODEL") or CLINE_DEFAULT_MODEL
                client = ClineClient(key, model, _env(env, "CLINE_API_BASE") or "https://api.cline.bot/api/v1")
            else:
                print("BUYER_CS_PROVIDER=cline requires CLINE_API_KEY", file=sys.stderr)
                return 2
        elif provider == "ai_gateway":
            key = api_key_for("ai_gateway", env)
            if key:
                model = _env(env, "AI_GATEWAY_CS_MODEL") or _env(env, "AI_GATEWAY_MODEL") or AI_GATEWAY_DEFAULT_MODEL
                client = AiGatewayClient(key, model, _env(env, "AI_GATEWAY_BASE_URL") or AI_GATEWAY_BASE)
            else:
                print("BUYER_CS_PROVIDER=ai_gateway requires AI_GATEWAY_API_KEY", file=sys.stderr)
                return 2
        elif provider == "cline_cli":
            client = ClineCliClient(
                binary=_env(env, "CLINE_CLI_BIN", "cline") or "cline",
                timeout_s=float(_env(env, "CLINE_CLI_TIMEOUT_SECONDS", "300") or 300),
            )
        elif _env(env, "DEVIN_API_KEY") and _env(env, "DEVIN_ORG_ID"):
            client = DevinClient(_env(env, "DEVIN_API_KEY"), _env(env, "DEVIN_ORG_ID"))
        since, until = _iso(_now() - timedelta(days=days)), _iso(_now())

        def fetch(status: str) -> List[Dict[str, Any]]:
            return get_member_messages(token=ebay_token, mail_message_type="AskSellerQuestion", message_status=status, start_creation_time=since, end_creation_time=until)

        unanswered = fetch("Unanswered")
        state_path = Path(_env(env, "BUYER_CS_STATE", DEFAULT_STATE))
        report = process(
            rows=list(api.iter_units()),
            fetch_messages=lambda: unanswered,
            reply=lambda **kw: reply_to_member_message(token=ebay_token, **kw),
            devin=client,
            state_path=state_path,
            outbox=Path(_env(env, "BUYER_CS_OUTBOX", DEFAULT_OUTBOX)),
            apply=apply,
            env=env,
            wait_sec=args.wait,
        )
        if _truthy(_env(env, "MESSAGE_CENTER_ENABLED", "1")):
            try:
                mc_days = int(_env(env, "MESSAGE_CENTER_LOOKBACK_DAYS", str(days)))
                since = _iso(_now() - timedelta(days=mc_days))
                report["message_center"] = write_message_center(
                    Path(_env(env, "MESSAGE_CENTER_STATE", DEFAULT_MESSAGE_CENTER)), unanswered + fetch("Answered"), state_path, _now()
                )
            except Exception as exc:  # noqa: BLE001
                report["errors"].append(f"message center: {str(exc)[:120]}")
    except Exception as exc:  # noqa: BLE001
        print(f"buyer-cs failed: {exc}", file=sys.stderr)
        return 1
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps(report, default=str))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
