"""S-Mart units HTTP API client (the only inventory path intake uses).

``GET/POST/PATCH /v1/units``, ``POST /v1/units/{id}/media``. No raw Postgres, no
eBay. Transport functions are injectable so tests run fully offline.
"""

from __future__ import annotations

import re

import sys
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import ops_alerts
from envelope_core import (
    EMPTY_JSON_TEXT,
    RawBody,
    ResolveError,
    UnitResolver,
    normalize_json_columns,
    numeric_id_in,
    unhealthy_json_columns,
    unit_rows,
    with_unit_identity,
)
from mail_intake_poller import (
    INV_API_DEFAULT,
    extract_numeric_unit_id,
    http_json,
    http_multipart_file,
)


class ApiError(RuntimeError):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def _status_of(exc: Exception) -> int:
    m = re.match(r"HTTP (\d{3})", str(exc))
    return int(m.group(1)) if m else 0


def _default_fetch(url: str, headers: Dict[str, str]) -> bytes:
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


class UnitsApi:
    def __init__(
        self,
        base: str = INV_API_DEFAULT,
        token: str = "",
        *,
        http: Callable[..., Tuple[int, Any]] = http_json,
        multipart: Callable[..., Tuple[int, Any]] = http_multipart_file,
        fetch: Callable[[str, Dict[str, str]], bytes] = _default_fetch,
        sleep: Callable[[float], None] = time.sleep,
        log: Optional[Callable[[str], None]] = None,
    ):
        self.base = base.rstrip("/")
        self.token = token
        self._http = http
        self._multipart = multipart
        self._fetch = fetch
        self.log = log or (lambda m: print(f"[units-api] {m}", file=sys.stderr, flush=True))
        self.resolver = UnitResolver(self._transport, sleep=sleep, log=self.log, on_failure=ops_alerts.units_failure_hook("units-api"))

    def _origin(self) -> str:
        p = urllib.parse.urlparse(self.base)
        return f"{p.scheme}://{p.netloc}"

    def _transport(self, method: str, path: str, body: Optional[Mapping[str, Any]] = None) -> Tuple[int, Any]:
        """Resolver transport: HTTP error statuses are returned, network failures raise."""
        try:
            status, data = self._http(method, f"{self.base}{path}", token=self.token, body=(body if isinstance(body, RawBody) else dict(body)) if body is not None else None, timeout=60)
            return status, data
        except RuntimeError as e:
            st = _status_of(e)
            if st:
                return st, {"error": str(e)[:300]}
            raise

    def _call(self, method: str, path: str, body: Optional[dict] = None) -> Any:
        try:
            _, data = self._http(method, f"{self.base}{path}", token=self.token, body=body, timeout=60)
            return data
        except RuntimeError as e:
            raise ApiError(str(e)[:400], _status_of(e)) from e

    @staticmethod
    def _unwrap(data: Any) -> Optional[Dict[str, Any]]:
        rows = unit_rows(data)
        return rows[0] if rows else None

    def _lookup(self, ref: str, hints: Tuple[str, ...] = ()) -> Optional[Dict[str, Any]]:
        try:
            return self.resolver.lookup(ref, hints)
        except ResolveError as e:
            raise ApiError(str(e)[:400], e.status) from e

    def get_unit(self, ref: str) -> Optional[Dict[str, Any]]:
        return self._lookup(str(ref).strip())

    def path_key(self, ref: str) -> str:
        """Key for /units/{key}: the numeric id (unit_id may be NULL on live rows)."""
        try:
            return self.resolver.key(str(ref).strip())
        except ResolveError as e:
            raise ApiError(str(e)[:400], e.status) from e

    def list_units(self, *, source: str = "", limit: int = 200, max_pages: int = 10) -> List[Dict[str, Any]]:
        try:
            out = self.resolver.list_rows({"source": source} if source else None, limit=limit, max_pages=max_pages)
        except ResolveError as e:
            raise ApiError(str(e)[:400], e.status) from e
        if source:
            out = [r for r in out if str(r.get("source") or "") == source]
        return out

    def post_unit(self, payload: Dict[str, Any]) -> Any:
        body = normalize_json_columns(with_unit_identity(payload), create=True)
        resp = self._call("POST", "/units", body)
        nid = numeric_id_in(resp)
        if nid:
            self.resolver.adopt_created(body, nid)
        return resp

    def created_key(self, payload: Dict[str, Any], resp: Any) -> str:
        """Numeric id of a unit this client just POSTed; raises when the row cannot be addressed afterwards."""
        body = with_unit_identity(payload)
        try:
            nid = self.resolver.resolve_created(body, resp)
        except ResolveError as e:
            raise ApiError(str(e)[:400], e.status) from e
        if not nid:
            raise ApiError(
                f"unit {body.get('unit_id')!r} was created but cannot be found again "
                f"(response had no numeric id; GET /units/<id>, ?source_item_id=, ?unit_id=, ?sku= and a list scan all missed it)",
                404,
            )
        return nid

    def patch_unit(self, ref: str, body: Dict[str, Any]) -> Any:
        try:
            status, data = self.resolver.request("PATCH", str(ref).strip(), normalize_json_columns(body))
        except ResolveError as e:
            raise ApiError(str(e)[:400], e.status) from e
        if status >= 400:
            raise ApiError(f"HTTP {status} PATCH /units/{ref}: {str(data)[:300]}", status)
        return data

    def heal_json(self, ref: str, cols: List[str]) -> Tuple[Optional[Dict[str, Any]], List[str]]:
        """PATCH '{}' into columns whose stored value is not valid JSON; (row after, columns still invalid)."""
        if cols:
            try:
                status, data = self.resolver.request("PATCH", str(ref).strip(), RawBody({c: EMPTY_JSON_TEXT for c in cols}))
                if status >= 400:
                    self.log(f"json heal PATCH {ref} HTTP {status}: {str(data)[:160]}")
            except (ResolveError, RuntimeError) as e:
                self.log(f"json heal PATCH {ref} failed: {str(e)[:160]}")
        row = self.get_unit(str(ref).strip())
        return row, (unhealthy_json_columns(row) if row else list(cols))

    def upload_media(self, numeric_id: str, *, filename: str, content_type: str, data: bytes) -> Dict[str, Any]:
        url = f"{self.base}/units/{urllib.parse.quote(str(numeric_id), safe='')}/media"
        try:
            status, resp = self._multipart(
                url,
                token=self.token,
                field_name="file",
                filename=filename,
                content_type=content_type,
                file_bytes=data,
            )
        except RuntimeError as e:
            raise ApiError(str(e)[:400], _status_of(e)) from e
        out = dict(resp) if isinstance(resp, dict) else {}
        out["status"] = status
        return out

    def delete_media(self, numeric_id: str, media_id: Any) -> bool:
        """True when the API deleted the row. False when the route does not exist (soft-remove)."""
        try:
            self._call(
                "DELETE",
                f"/units/{urllib.parse.quote(str(numeric_id), safe='')}/media/{urllib.parse.quote(str(media_id), safe='')}",
            )
            return True
        except ApiError as e:
            if e.status in (404, 405, 501):
                return False
            raise

    def fetch_media(self, url: str) -> bytes:
        u = url if re.match(r"^https?://", url) else f"{self._origin()}{url if url.startswith('/') else '/' + url}"
        headers = {"User-Agent": "s-mart-discord-intake/1.0"}
        if urllib.parse.urlparse(u).netloc == urllib.parse.urlparse(self.base).netloc:
            headers["Authorization"] = f"Bearer {self.token}"
        return self._fetch(u, headers)

    def absolute_url(self, url: str) -> str:
        if not url:
            return ""
        return url if re.match(r"^https?://", url) else f"{self._origin()}{url if url.startswith('/') else '/' + url}"

    def numeric_id(self, row: Dict[str, Any], create_payload: Any = None) -> str:
        nid = extract_numeric_unit_id(row) or extract_numeric_unit_id(create_payload)
        if not nid:
            raise ApiError("unit row has no numeric id (media path needs it)", 0)
        return nid
