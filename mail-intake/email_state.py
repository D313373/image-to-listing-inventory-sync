"""Persistent processed message IDs for Mail intake.

Never wipe this store when clearing inventory (project preference).
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class ProcessedEntry:
    status: str  # dry_run_reported | written | skipped | error
    subject: str = ""
    message_id: str = ""
    at: str = ""
    notes: str = ""
    uid: Optional[int] = None


class EmailState:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._data: Dict[str, dict] = {"version": 1, "ids": {}}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(raw, dict) and isinstance(raw.get("ids"), dict):
            self._data = raw
        elif isinstance(raw, dict) and isinstance(raw.get("ids"), list):
            # Legacy list form → migrate
            ids = {}
            for item in raw["ids"]:
                if isinstance(item, str):
                    ids[item] = {"status": "skipped", "at": utc_now()}
                elif isinstance(item, dict) and "key" in item:
                    ids[str(item["key"])] = item
            self._data = {"version": 1, "ids": ids}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._data, indent=2, sort_keys=True) + "\n"
        fd, tmp = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=".processed_ids.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def has(self, key: str) -> bool:
        return key in self._data.get("ids", {})

    def get(self, key: str) -> Optional[dict]:
        return self._data.get("ids", {}).get(key)

    def mark(self, key: str, entry: ProcessedEntry) -> None:
        if not entry.at:
            entry.at = utc_now()
        self._data.setdefault("ids", {})[key] = asdict(entry)
        self.save()

    def unmark(self, key: str) -> bool:
        """Remove one processed key (e.g. reprocess uid after a write fix).

        Does not wipe the whole email_state store.
        """
        ids = self._data.setdefault("ids", {})
        if key not in ids:
            return False
        del ids[key]
        self.save()
        return True

    def unmark_uid(self, uid: int) -> List[str]:
        """Remove keys for this IMAP uid. Returns removed keys.

        Matches ``uid:…:{uid}`` keys and entries that stored ``uid`` on mark
        (msgid:… keys after this fix). Older msgid-only rows without ``uid``
        must be removed by exact key — see APPLY.md.
        """
        ids = self._data.setdefault("ids", {})
        removed: List[str] = []
        for key, entry in list(ids.items()):
            drop = False
            if key.startswith("uid:") and key.endswith(f":{uid}"):
                drop = True
            elif isinstance(entry, dict) and entry.get("uid") == uid:
                drop = True
            if drop:
                del ids[key]
                removed.append(key)
        if removed:
            self.save()
        return removed

    def count(self) -> int:
        return len(self._data.get("ids", {}))


def message_key(mailbox_resource_id: str, folder: str, uid: int, message_id: str = "") -> str:
    """Stable idempotency key. Prefer Message-Id when present."""
    mid = (message_id or "").strip()
    if mid:
        return f"msgid:{mid}"
    return f"uid:{mailbox_resource_id}:{folder}:{uid}"
