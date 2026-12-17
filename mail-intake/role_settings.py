"""Apply the admin Discord role-model choices to a process environment.

The gateway writes ``state/role-models.json`` from the /models panel. Services
read it at startup so a change does not require editing `.env`:

* ``vl``   -> MAIL_INTAKE_VL_PROVIDER + the provider's model variable
* ``cs``   -> BUYER_CS_PROVIDER + the provider's model variable
* ``chat`` -> CHAT_AGENT_PROVIDER + the provider's model variable

Only provider/model names are stored. This module never reads or writes secrets.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

DEFAULT_PATH = "/opt/s-mart-discord-ops/state/role-models.json"
DEFAULT_KEYS_PATH = "/opt/s-mart-discord-ops/state/role-api-keys.json"

_PROVIDER_ENV_KEYS = {
    "anthropic": ("ANTHROPIC_API_KEY", "CLAUDE_API_KEY"),
    "gemini": ("GEMINI_API_KEY",),
    "cline": ("CLINE_API_KEY",),
    "ai_gateway": ("AI_GATEWAY_API_KEY",),
    "openai": ("OPENAI_API_KEY", "MAIL_INTAKE_VL_API_KEY"),
    "cursor_agent": ("CURSOR_API_KEY",),
    "devin": ("DEVIN_API_KEY",),
    "devin_agent": ("DEVIN_API_KEY",),
}


def settings_path(path: Optional[str] = None) -> Path:
    return Path(path or os.environ.get("ROLE_SETTINGS_FILE") or DEFAULT_PATH)


def api_keys_path(path: Optional[str] = None) -> Path:
    return Path(path or os.environ.get("ROLE_API_KEYS_FILE") or DEFAULT_KEYS_PATH)


def load_api_keys(path: Optional[str] = None) -> Dict[str, str]:
    """Saved role-provider API keys (no logging; file is chmod 600 on write)."""
    try:
        raw = json.loads(api_keys_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    providers = (raw or {}).get("providers")
    if not isinstance(providers, dict):
        return {}
    return {str(k): str(v) for k, v in providers.items() if v}


def api_key_for(provider: str, environ: Optional[Mapping[str, str]] = None, path: Optional[str] = None) -> str:
    """Return the key entered in Discord for this provider, else the .env key (never logs it)."""
    provider = str(provider or "").strip().lower()
    stored = load_api_keys(path).get(provider)
    if stored:
        return stored
    env = environ if environ is not None else os.environ
    for name in _PROVIDER_ENV_KEYS.get(provider, ()):
        value = (env.get(name) or "").strip()
        if value:
            return value
    return ""


def load(path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Return the parsed settings, or None when the admin panel has not saved yet."""
    try:
        raw = json.loads(settings_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("roles"), dict):
        return None
    return raw


def _clean_model(value: Any) -> str:
    model = str(value or "").strip()
    return "" if model.lower() == "default" else model[:80]


def apply_to_env(
    role: str,
    environ: Optional[Dict[str, str]] = None,
    path: Optional[str] = None,
) -> Dict[str, str]:
    """Set the role's provider/model variables. Returns what was applied ({} if no file)."""
    data = load(path)
    if not data:
        return {}
    entry = (data.get("roles") or {}).get(role)
    if not isinstance(entry, dict):
        return {}
    provider = str(entry.get("provider") or "").strip().lower()
    model = _clean_model(entry.get("model"))
    if not provider:
        return {}
    env = environ if environ is not None else os.environ

    if role == "vl":
        env["MAIL_INTAKE_VL_PROVIDER"] = provider
        if provider == "devin_agent":
            env["DEVIN_AGENT_MODE"] = model
        elif provider == "cursor_agent":
            env["CURSOR_AGENT_MODEL"] = model
        elif provider == "codex_cli":
            env["CODEX_VISION_MODEL"] = model
        elif provider == "gemini":
            env["GEMINI_MODEL"] = model
        elif provider == "cline":
            env["CLINE_MODEL"] = model
        elif provider == "cline_cli":
            env["CLINE_VISION_MODEL"] = model
        elif provider == "ai_gateway":
            env["AI_GATEWAY_VISION_MODEL"] = model
        elif provider in ("openai", "anthropic"):
            env["MAIL_INTAKE_VL_MODEL"] = model
        return {"provider": provider, "model": model}

    if role == "cs":
        env["BUYER_CS_PROVIDER"] = provider
        if provider == "anthropic":
            env["ANTHROPIC_CS_MODEL"] = model
        elif provider == "gemini":
            env["GEMINI_CS_MODEL"] = model
        elif provider == "cline":
            env["CLINE_CS_MODEL"] = model
        elif provider == "cline_cli":
            env["CLINE_CLI_CS_MODEL"] = model
        elif provider == "ai_gateway":
            env["AI_GATEWAY_CS_MODEL"] = model
        else:
            env["DEVIN_CS_MODE"] = model
        return {"provider": provider, "model": model}

    if role == "chat":
        env["CHAT_AGENT_PROVIDER"] = provider
        if provider == "anthropic":
            env["ANTHROPIC_CHAT_MODEL"] = model
        elif provider == "gemini":
            env["GEMINI_CHAT_MODEL"] = model
        elif provider == "cline":
            env["CLINE_CHAT_MODEL"] = model
        elif provider == "cline_cli":
            env["CLINE_CLI_CHAT_MODEL"] = model
        elif provider == "ai_gateway":
            env["AI_GATEWAY_CHAT_MODEL"] = model
        else:
            env["DEVIN_CHAT_MODE"] = model
        return {"provider": provider, "model": model}

    return {}
