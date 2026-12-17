"""DB-native eBay Best Offer polling and haggling.

Reads live listings from the S-Mart units API, never from the legacy CSV catalog.
Uses Trading API reads/writes only. Writes are gated by both ``--apply`` and
``EBAY_BEST_OFFER_APPLY=1``; state prevents repeating an unchanged counter-offer.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Mapping, Optional

from . import ops_alerts, units_sync
from .best_offers import decide_action
from .trading import get_best_offers_for_item, get_seller_best_offers, respond_to_best_offer

DEFAULT_STATE = "/opt/s-mart-discord-ops/state/customer-events/best-offers.json"
OFF_SHELF_STATUSES = {
    "sold",
    "held",
    "archived",
    "deleted",
    "skipped",
    "retired",
    "returned",
    "inactive",
    "draft",
    "pending_approval",
    "rejected",
}


def _env(env: Mapping[str, str], name: str, default: str = "") -> str:
    return (env.get(name) or default).strip()


def _env_bool(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = _env(env, name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def _ident(value: Any) -> str:
    return str(value or "").strip()


def _money(value: Any) -> Optional[float]:
    try:
        out = round(float(value), 2)
    except (TypeError, ValueError):
        return None
    return out if out > 0 else None


def _is_off_shelf(status: Any) -> bool:
    s = _ident(status).lower()
    return s in OFF_SHELF_STATUSES or any(s.startswith(prefix + ":") for prefix in OFF_SHELF_STATUSES)


def active_offer_targets(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Unique live, positive-qty listing targets keyed by eBay item id."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        item_id = _ident(row.get("ebay_item_id"))
        if not item_id or item_id in seen or _is_off_shelf(row.get("status")):
            continue
        qty_raw = row.get("qty_on_hand")
        try:
            qty = int(float(qty_raw or 0))
        except (TypeError, ValueError):
            qty = 0
        price = _money(row.get("list_price"))
        if qty <= 0 or price is None:
            continue
        seen.add(item_id)
        out.append(
            {
                "unit_ref": _ident(row.get("id")) or _ident(row.get("unit_id")),
                "unit_id": _ident(row.get("unit_id")),
                "item_id": item_id,
                "list_price": price,
                "qty_on_hand": qty,
                "title": _ident(row.get("title"))[:70],
            }
        )
    return out


def load_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {"offers": {}}
    if not isinstance(data.get("offers"), dict):
        data["offers"] = {}
    return data


def save_state(path: Path, state: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def offer_fingerprint(offer: Mapping[str, Any]) -> str:
    return "|".join(
        [
            _ident(offer.get("price")),
            _ident(offer.get("quantity")),
            _ident(offer.get("status")).lower(),
        ]
    )


def process_best_offers(
    rows: Iterable[Mapping[str, Any]],
    *,
    token: str,
    state_path: Path,
    apply: bool = False,
    pause: float = 0.05,
    environ: Optional[Mapping[str, str]] = None,
    post: Optional[Callable[..., Any]] = None,
    offers_for_item: Callable[..., list[dict[str, Any]]] = get_best_offers_for_item,
    seller_offers: Optional[Callable[..., dict[str, list[dict[str, Any]]]]] = None,
    responder: Callable[..., dict[str, Any]] = respond_to_best_offer,
    clock: Callable[[], str] = lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
) -> dict[str, Any]:
    env = environ if environ is not None else os.environ
    post = post or ops_alerts.channel_post
    report: dict[str, Any] = {
        "apply": apply,
        "listings_checked": 0,
        "offers_seen": 0,
        "actions": [],
        "unchanged": 0,
        "terminal_skipped": 0,
        "errors": [],
    }
    if not _env_bool(env, "EBAY_BEST_OFFER_ENABLED", False):
        report["skipped"] = "EBAY_BEST_OFFER_ENABLED disabled"
        return report
    write_enabled = apply and _env_bool(env, "EBAY_BEST_OFFER_APPLY", False)
    if apply and not write_enabled:
        report["skipped"] = "EBAY_BEST_OFFER_APPLY disabled"

    state = load_state(state_path)
    offers_state: dict[str, Any] = state.setdefault("offers", {})
    targets = active_offer_targets(rows)
    report["listings_checked"] = len(targets)

    by_item: Optional[dict[str, list[dict[str, Any]]]] = None
    if seller_offers is not None and targets:
        try:
            by_item = seller_offers(token=token)
        except Exception as exc:  # noqa: BLE001
            report["errors"].append({"item_id": "*", "error": str(exc)[:200]})
            ops_alerts.alert("best-offers", f"GetBestOffers (seller-wide) failed: {str(exc)[:140]}", key="best-offers:get:*", environ=env)
            return report

    for target in targets:
        item_id = target["item_id"]
        try:
            offers = by_item.get(item_id, []) if by_item is not None else offers_for_item(item_id, token=token)
        except Exception as exc:  # noqa: BLE001
            report["errors"].append({"item_id": item_id, "error": str(exc)[:200]})
            ops_alerts.alert("best-offers", f"GetBestOffers failed for item {item_id}: {str(exc)[:140]}", key=f"best-offers:get:{item_id}", environ=env)
            continue
        report["offers_seen"] += len(offers)
        for offer in offers:
            oid = _ident(offer.get("best_offer_id"))
            price = _money(offer.get("price"))
            if not oid or price is None:
                continue
            previous = offers_state.get(oid) if isinstance(offers_state.get(oid), dict) else {}
            if _ident(previous.get("last_action")) in {"Accept", "Decline"}:
                report["terminal_skipped"] += 1
                continue
            fingerprint = offer_fingerprint(offer)
            if _ident(previous.get("fingerprint")) == fingerprint:
                report["unchanged"] += 1
                continue

            rounds_done = int(previous.get("rounds") or 0)
            action, counter, note = decide_action(
                list_price=float(target["list_price"]),
                offer_price=price,
                rounds_done=rounds_done,
            )
            try:
                qty = max(1, int(float(_ident(offer.get("quantity")) or 1)))
            except (TypeError, ValueError):
                qty = 1
            record: dict[str, Any] = {
                "item_id": item_id,
                "unit_ref": target["unit_ref"],
                "title": target["title"],
                "best_offer_id": oid,
                "offer_price": price,
                "list_price": target["list_price"],
                "action": action,
                "counter_price": counter,
                "rounds_done": rounds_done,
            }
            if not write_enabled:
                record["dry_run"] = True
                report["actions"].append(record)
                continue
            try:
                result = responder(
                    item_id=item_id,
                    best_offer_id=oid,
                    action=action,
                    token=token,
                    counter_price=counter,
                    counter_qty=qty,
                    seller_response=note,
                )
            except Exception as exc:  # noqa: BLE001
                result = {"ok": False, "error": str(exc)}
            record["result"] = result
            if result.get("ok"):
                offers_state[oid] = {
                    "fingerprint": fingerprint,
                    "rounds": rounds_done + (1 if action == "Counter" else 0),
                    "last_action": action,
                    "last_price": counter if action == "Counter" else price,
                    "list_price": target["list_price"],
                    "item_id": item_id,
                    "unit_ref": target["unit_ref"],
                    "at": clock(),
                }
                price_text = f"${price:.2f}"
                if action == "Counter" and counter is not None:
                    outcome = f"countered at ${counter:.2f}"
                else:
                    outcome = action.lower() + "ed"
                post(
                    "orders-cs",
                    f"eBay Best Offer item {item_id} ({target['title'] or 'listing'}): {price_text} {outcome} against list ${target['list_price']:.2f}.",
                    environ=env,
                )
            else:
                error = _ident(result.get("error")) or "respond_failed"
                report["errors"].append({"best_offer_id": oid, "item_id": item_id, "error": error[:200]})
                ops_alerts.alert("best-offers", f"RespondToBestOffer {action} failed for item {item_id}: {error[:140]}", key=f"best-offers:respond:{item_id}:{action}", environ=env)
            report["actions"].append(record)
        if pause > 0:
            time.sleep(pause)

    if write_enabled:
        save_state(state_path, state)
    return report


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Poll eBay Best Offers for DB-backed live units")
    p.add_argument("--apply", action="store_true", help="respond to offers (also needs EBAY_BEST_OFFER_APPLY=1)")
    p.add_argument("--pause", type=float, default=0.05)
    p.add_argument("--state", default=os.environ.get("EBAY_BEST_OFFER_STATE") or DEFAULT_STATE)
    p.add_argument("--report")
    p.add_argument("--env-file")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.env_file:
        units_sync._load_env_file(args.env_file)
    token = (os.environ.get("S_MART_API_TOKEN") or os.environ.get("S_MART_MCP_TOKEN") or "").strip()
    if not token:
        print("S_MART_API_TOKEN (or S_MART_MCP_TOKEN) is required", file=sys.stderr)
        return 2
    try:
        from .auth import get_user_access_token

        ebay_token = get_user_access_token()
        api = units_sync.UnitsApi(os.environ.get("S_MART_API_BASE") or units_sync.DEFAULT_UNITS_BASE, token)
        report = process_best_offers(
            list(api.iter_units()),
            token=ebay_token,
            state_path=Path(args.state),
            apply=args.apply,
            pause=args.pause,
            seller_offers=get_seller_best_offers,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"best-offer sync failed: {exc}", file=sys.stderr)
        return 1
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, default=str))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
