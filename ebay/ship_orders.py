#!/usr/bin/env python3
"""Sync eBay orders → Sold + ship-to, purchase Logistics labels, print on Zebra.

Examples:
  py -3.11 tools\\ship_orders.py migrate-schema
  py -3.11 tools\\ship_orders.py sync-orders
  py -3.11 tools\\ship_orders.py purchase --unit-id J42MXQ3
  py -3.11 tools\\ship_orders.py print --unit-id J42MXQ3
  py -3.11 tools\\ship_orders.py run   # sync → purchase pending → print purchased
  py -3.11 tools\\ship_orders.py watch # poll forever (also started by run_intake)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

def tools_dir() -> Path:
    return Path(__file__).resolve().parent


def merchant_root() -> Path:
    return tools_dir().parent


def load_env() -> None:
    load_dotenv(tools_dir() / ".env")
    load_dotenv(merchant_root() / ".env")
    if str(tools_dir()) not in sys.path:
        sys.path.insert(0, str(tools_dir()))


def _env_bool(name: str, default: bool = True) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(15, int(raw))
    except ValueError:
        return default


def cmd_migrate(root: Path) -> dict:
    from ebay.catalog_io import migrate_catalog_headers

    paths = migrate_catalog_headers(root)
    return {"migrated_files": len(paths), "paths": paths}


def cmd_sync(root: Path) -> dict:
    """Sold + fulfillment/tracking sync (Logistics purchase stays separately gated)."""
    from ebay.fulfillment_sync import sync_fulfillment_state

    return sync_fulfillment_state(root)


def cmd_purchase(root: Path, unit_id: str, dry_run: bool) -> dict:
    from ebay.shipping import purchase_and_record

    return purchase_and_record(root, unit_id, dry_run=dry_run)


def cmd_print(root: Path, unit_id: str, dry_run: bool) -> dict:
    from label_print import print_shipping_label

    return print_shipping_label(root, unit_id, dry_run=dry_run)


def _write_ship_alert(root: Path, unit_id: str, detail: dict) -> Path:
    """Drop a human-visible alert when a unit needs shipping attention."""
    from ms_paths import find_unit_folder, need_to_ship

    alerts = need_to_ship(root)
    alerts.mkdir(parents=True, exist_ok=True)
    path = alerts / f"{unit_id}.txt"
    lines = [
        f"unit_id={unit_id}",
        f"at={datetime.now().isoformat(timespec='seconds')}",
        f"status={detail.get('status')}",
        f"shipping_label_status={detail.get('shipping_label_status')}",
        f"ebay_order_id={detail.get('ebay_order_id')}",
        f"ship_to_name={detail.get('ship_to_name')}",
        f"ship_to_city={detail.get('ship_to_city')}",
        f"ship_to_state={detail.get('ship_to_state')}",
        f"error={detail.get('error') or detail.get('shipping_label_error') or ''}",
        "",
        "Auto path: ship_orders watch/run → purchase → Zebra print.",
        "If purchase fails with 403 / invalid_scope: enable Sell Logistics API",
        "on the eBay app, then re-consent OAuth (see EBAY_SHIPPING.txt).",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    # Also stamp the unit folder when we can find it.
    folder = find_unit_folder(root, unit_id)
    if folder is not None:
        (folder / "SHIPPING_NEEDED.txt").write_text(
            path.read_text(encoding="utf-8"), encoding="utf-8"
        )
    return path


def _pending_units(root: Path, statuses: set[str]) -> list[str]:
    from ebay.catalog_io import load_all_rows

    out: list[str] = []
    seen: set[str] = set()
    for _, row in load_all_rows(root):
        st = (row.get("shipping_label_status") or "").strip().lower()
        uid = (row.get("unit_id") or "").strip()
        if not uid or uid in seen:
            continue
        if (row.get("status") or "").lower() != "sold":
            continue
        if st in statuses:
            seen.add(uid)
            out.append(uid)
    return out


# Once-per-process notices for gated Logistics (avoid 60s spam).
_GATE_NOTICES: set[str] = set()


def cmd_run(root: Path, dry_run: bool) -> dict:
    auto_purchase = _env_bool("EBAY_SHIP_AUTO_PURCHASE", True)
    auto_print = _env_bool("EBAY_SHIP_AUTO_PRINT", True)

    # Best Offer haggling (Trading API poll) — before/alongside order sync.
    best_offers: dict = {}
    try:
        from ebay.best_offers import process_best_offers

        best_offers = process_best_offers(root, dry_run=dry_run)
        n = len(best_offers.get("actions") or [])
        if n:
            print(f"[ship] best_offers actions={n}")
        for err in best_offers.get("errors") or []:
            print(f"[ship] best_offer error: {err}", file=sys.stderr)
    except Exception as bo_exc:  # noqa: BLE001
        best_offers = {"ok": False, "error": str(bo_exc)}
        print(f"[ship] best_offers skipped: {bo_exc}", file=sys.stderr)

    sync = cmd_sync(root)
    for hit in sync.get("fulfillment_applied") or []:
        uid = (hit.get("unit_id") or "").strip()
        track = (hit.get("tracking_number") or "").strip()
        if uid and track:
            print(
                f"[ship] tracking {uid} {hit.get('ship_carrier') or ''} "
                f"{track} fulf={hit.get('ebay_order_fulfillment_status') or ''}"
            )
    for hit in sync.get("applied") or []:
        uid = (hit.get("unit_id") or "").strip()
        if not uid:
            continue
        # Skip need-to-ship alert when tracking already on the row / just synced.
        if (hit.get("tracking_number") or "").strip():
            continue
        if (hit.get("shipping_label_status") or "").lower() == "shipped":
            continue
        if hit.get("newly_sold") is False:
            # address-only refresh — still alert if pending and no tracking
            pass
        alert = _write_ship_alert(root, uid, hit)
        order_id = hit.get("ebay_order_id") or hit.get("order_id") or ""
        print(f"[ship] SOLD {uid} order={order_id} → {alert}")

    thank_you: dict = {}
    try:
        from ebay.thank_you import send_thank_yous_for_applied

        thank_you = send_thank_yous_for_applied(
            root, sync.get("applied") or [], dry_run=dry_run
        )
        for item in thank_you.get("sent") or []:
            if item.get("skipped") == "already_sent":
                continue
            if item.get("ok") or item.get("dry_run"):
                print(
                    f"[ship] thank_you order={item.get('order_id')} "
                    f"buyer={item.get('buyer') or item.get('recipient')}"
                )
        for err in thank_you.get("errors") or []:
            print(f"[ship] thank_you error: {err}", file=sys.stderr)
    except Exception as ty_exc:  # noqa: BLE001
        thank_you = {"ok": False, "error": str(ty_exc)}
        print(f"[ship] thank_you skipped: {ty_exc}", file=sys.stderr)

    admin_alert_replies: dict = {}
    try:
        from ebay.buyer_questions import process_admin_alert_replies

        # Run before buyer_questions poll so a saved admin fill-in sends first.
        admin_alert_replies = process_admin_alert_replies(root, dry_run=dry_run)
        for item in admin_alert_replies.get("sent") or []:
            print(
                f"[ship] admin_alert replied item={item.get('item_id')} "
                f"buyer={item.get('buyer')} mid={item.get('message_id')}"
            )
        for item in admin_alert_replies.get("needs_clarify") or []:
            print(
                f"[ship] admin_alert needs_clarify mid={item.get('message_id')} "
                f"reason={item.get('reason')}",
                file=sys.stderr,
            )
        for err in admin_alert_replies.get("errors") or []:
            print(f"[ship] admin_alert error: {err}", file=sys.stderr)
    except Exception as ar_exc:  # noqa: BLE001
        admin_alert_replies = {"ok": False, "error": str(ar_exc)}
        print(f"[ship] admin_alert_replies skipped: {ar_exc}", file=sys.stderr)

    hub_alerts: dict = {}
    try:
        from alerts_hub import process_all_admin_side_alerts

        hub_alerts = process_all_admin_side_alerts(root, dry_run=dry_run)
        inv = hub_alerts.get("inventory") or {}
        for item in inv.get("resolved") or []:
            print(
                f"[ship] inventory_alert resolved unit={item.get('unit_id')} "
                f"kind={item.get('kind')}"
            )
        pr = hub_alerts.get("photo_retakes") or {}
        for item in pr.get("applied") or []:
            print(
                f"[ship] photo_retake unit={item.get('unit_id')} "
                f"moved={len(item.get('moved') or item.get('images') or [])} "
                f"batch={item.get('batch') or ''}"
            )
        for err in (inv.get("errors") or []) + (pr.get("errors") or []):
            print(f"[ship] alerts_hub error: {err}", file=sys.stderr)
    except Exception as hub_exc:  # noqa: BLE001
        hub_alerts = {"ok": False, "error": str(hub_exc)}
        print(f"[ship] alerts_hub skipped: {hub_exc}", file=sys.stderr)

    buyer_questions: dict = {}
    try:
        from ebay.buyer_questions import process_buyer_questions

        buyer_questions = process_buyer_questions(root, dry_run=dry_run)
        for item in buyer_questions.get("replied") or []:
            haggle = item.get("haggle_action")
            extra = f" haggle={haggle}" if haggle else ""
            print(
                f"[ship] buyer_q replied item={item.get('item_id')} "
                f"buyer={item.get('buyer')}{extra}"
            )
        for item in buyer_questions.get("escalated") or []:
            print(
                f"[ship] buyer_q ESCALATED item={item.get('item_id')} "
                f"buyer={item.get('buyer')} → {item.get('alert_path')}"
            )
        for err in buyer_questions.get("errors") or []:
            print(f"[ship] buyer_q error: {err}", file=sys.stderr)
        if buyer_questions.get("error"):
            print(f"[ship] buyer_q failed: {buyer_questions['error']}", file=sys.stderr)
    except Exception as bq_exc:  # noqa: BLE001
        buyer_questions = {"ok": False, "error": str(bq_exc)}
        print(f"[ship] buyer_questions skipped: {bq_exc}", file=sys.stderr)

    feedback: dict = {}
    try:
        from ebay.feedback import process_feedback

        feedback = process_feedback(root, dry_run=dry_run)
        if feedback.get("skipped") and "disabled" in str(feedback.get("skipped")):
            pass  # quiet when gated off
        else:
            for item in feedback.get("left") or []:
                print(
                    f"[ship] feedback left order={item.get('order_id')} "
                    f"buyer={item.get('buyer')}"
                )
            for err in feedback.get("errors") or []:
                print(f"[ship] feedback error: {err}", file=sys.stderr)
    except Exception as fb_exc:  # noqa: BLE001
        feedback = {"ok": False, "error": str(fb_exc)}
        print(f"[ship] feedback skipped: {fb_exc}", file=sys.stderr)

    packing_slips: dict = {}
    try:
        from label_print import packing_slip_printer_name, print_packing_slips_for_applied

        # Silent when disabled or second Zebra not configured (adapter on hold).
        packing_on = _env_bool("EBAY_PACKING_SLIP_ENABLED", False) and bool(
            packing_slip_printer_name()
        )
        if packing_on:
            packing_slips = print_packing_slips_for_applied(
                root, sync.get("applied") or [], dry_run=dry_run
            )
            for item in packing_slips.get("printed") or []:
                if item.get("skipped"):
                    continue
                if item.get("printed") or item.get("dry_run"):
                    print(
                        f"[ship] packing_slip {item.get('unit_id')} "
                        f"→ {item.get('printer')}"
                    )
            for err in packing_slips.get("errors") or []:
                print(f"[ship] packing_slip error: {err}", file=sys.stderr)
        else:
            packing_slips = {"skipped": "packing_slip_disabled_or_no_printer"}
    except Exception as ps_exc:  # noqa: BLE001
        # Quiet — packing slips are optional until second printer is ready.
        packing_slips = {"ok": False, "error": str(ps_exc)}

    purchased = []
    printed = []
    errors = []
    if auto_purchase:
        for uid in _pending_units(root, {"pending", "failed", ""}):
            from ebay.catalog_io import load_all_rows

            row = next((r for _, r in load_all_rows(root) if r.get("unit_id") == uid), {})
            if not (row.get("ship_to_address1") or "").strip():
                continue
            if (row.get("shipping_label_status") or "").lower() in {
                "purchased",
                "printed",
                "purged",
            }:
                continue
            try:
                result = cmd_purchase(root, uid, dry_run=dry_run)
                purchased.append(result)
                print(
                    f"[ship] purchased label {uid} tracking={result.get('tracking')} "
                    f"cost={(result.get('rate_cost') or {}).get('value')}"
                )
            except Exception as exc:
                err = {"unit_id": uid, "stage": "purchase", "error": str(exc)}
                errors.append(err)
                _write_ship_alert(
                    root,
                    uid,
                    {
                        **row,
                        "shipping_label_status": "failed",
                        "error": str(exc),
                    },
                )
                print(f"[ship] purchase FAILED {uid}: {exc}", file=sys.stderr)
    else:
        key = "purchase_false"
        if key not in _GATE_NOTICES:
            _GATE_NOTICES.add(key)
            print("[ship] EBAY_SHIP_AUTO_PURCHASE=false — sync only")

    if auto_print:
        for uid in _pending_units(root, {"purchased"}):
            try:
                result = cmd_print(root, uid, dry_run=dry_run)
                printed.append(result)
                print(f"[ship] printed {uid} mode={result.get('mode')} → {result.get('printer')}")
                from ms_paths import need_to_ship

                alert = need_to_ship(root) / f"{uid}.txt"
                if alert.is_file():
                    alert.unlink(missing_ok=True)
            except Exception as exc:
                errors.append({"unit_id": uid, "stage": "print", "error": str(exc)})
                print(f"[ship] print FAILED {uid}: {exc}", file=sys.stderr)
    else:
        key = "print_false"
        if key not in _GATE_NOTICES:
            _GATE_NOTICES.add(key)
            print("[ship] EBAY_SHIP_AUTO_PRINT=false — skip Zebra")

    return {
        "sync": sync,
        "best_offers": best_offers,
        "thank_you": thank_you,
        "admin_alert_replies": admin_alert_replies,
        "hub_alerts": hub_alerts,
        "buyer_questions": buyer_questions,
        "feedback": feedback,
        "packing_slips": packing_slips,
        "purchased": purchased,
        "printed": printed,
        "errors": errors,
        "dry_run": dry_run,
        "auto_purchase": auto_purchase,
        "auto_print": auto_print,
    }


def cmd_watch(root: Path, *, interval: int | None = None, once: bool = False) -> int:
    """Poll eBay orders and advance label purchase/print."""
    poll = interval if interval is not None else _env_int("EBAY_SHIP_POLL_SECONDS", 60)
    heartbeat_s = _env_int("EBAY_SHIP_HEARTBEAT_SECONDS", 1800)  # default 30 min
    print(f"[ship] watch root={root} poll={poll}s once={once}")
    print(
        f"[ship] auto_purchase={_env_bool('EBAY_SHIP_AUTO_PURCHASE', True)} "
        f"auto_print={_env_bool('EBAY_SHIP_AUTO_PRINT', True)}"
    )
    exit_code = 0
    first_cycle = True
    last_heartbeat = 0.0
    while True:
        result: dict = {}
        try:
            result = cmd_run(root, dry_run=False)
            sync = result.get("sync") or {}
            # Only count *new* work — re-sync of same sold/tracking must stay quiet.
            sold_n = sum(
                1
                for h in (sync.get("applied") or [])
                if h.get("newly_sold") is True
            )
            ful_n = len(sync.get("fulfillment_applied") or [])
            bq = result.get("buyer_questions") or {}
            bq_n = len(bq.get("escalated") or []) + len(bq.get("replied") or [])
            ar = result.get("admin_alert_replies") or {}
            hub = result.get("hub_alerts") or {}
            inv = hub.get("inventory") or {}
            prt = hub.get("photo_retakes") or {}
            ar_n = (
                len(ar.get("sent") or [])
                + len(ar.get("errors") or [])
                + len(ar.get("needs_clarify") or [])
                + len(inv.get("resolved") or [])
                + len(prt.get("applied") or [])
                + len(inv.get("errors") or [])
                + len(prt.get("errors") or [])
            )
            fb = result.get("feedback") or {}
            fb_n = len(fb.get("left") or []) + len(fb.get("errors") or [])
            bought_n = len(result.get("purchased") or [])
            printed_n = len(result.get("printed") or [])
            err_n = len(result.get("errors") or []) + len(sync.get("errors") or [])
            now = time.time()
            activity = (
                sold_n > 0
                or ful_n > 0
                or bq_n > 0
                or ar_n > 0
                or fb_n > 0
                or bought_n > 0
                or printed_n > 0
                or err_n > 0
            )
            due_heartbeat = (now - last_heartbeat) >= heartbeat_s
            if first_cycle or activity or due_heartbeat:
                tag = "cycle" if (first_cycle or activity) else "heartbeat"
                print(
                    f"[ship] {tag} orders={sync.get('orders_seen')} "
                    f"sold={sold_n} tracking={ful_n} bought={bought_n} "
                    f"printed={printed_n} errors={err_n}"
                )
                first_cycle = False
                last_heartbeat = now
            if result.get("errors"):
                exit_code = 2
                print(json.dumps({"errors": result["errors"]}, indent=2, default=str))
        except Exception as exc:
            exit_code = 2
            print(f"[ship] cycle error: {exc}", file=sys.stderr)
        if once:
            return exit_code
        time.sleep(poll)


def main() -> int:
    try:
        from logutil import enable_timestamps

        enable_timestamps()
    except Exception:
        pass

    load_env()
    parser = argparse.ArgumentParser(description="S-Mart eBay shipping / labels")
    parser.add_argument("--root", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("migrate-schema", help="Add shipping columns to all catalog CSVs")
    sub.add_parser("sync-orders", help="Pull unfulfilled eBay orders → Sold + ship-to")

    p_purchase = sub.add_parser("purchase", help="Buy eBay Logistics label for a unit")
    p_purchase.add_argument("--unit-id", required=True)
    p_purchase.add_argument("--dry-run", action="store_true")

    p_print = sub.add_parser("print", help="Print shipping label on Zebra")
    p_print.add_argument("--unit-id", required=True)
    p_print.add_argument("--dry-run", action="store_true")

    p_run = sub.add_parser(
        "run",
        help="best-offers → sync-orders → thank-you → purchase/print (if enabled)",
    )
    p_run.add_argument("--dry-run", action="store_true")

    p_watch = sub.add_parser("watch", help="Poll forever: best-offers + sync + thank-you")
    p_watch.add_argument(
        "--interval",
        type=int,
        default=None,
        help="Seconds between polls (default EBAY_SHIP_POLL_SECONDS or 60)",
    )
    p_watch.add_argument("--once", action="store_true", help="One cycle then exit")

    p_bo = sub.add_parser("best-offers", help="Poll/respond to active Best Offers once")
    p_bo.add_argument("--dry-run", action="store_true")

    p_bq = sub.add_parser(
        "buyer-questions",
        help="Poll Ask-Seller questions; auto-reply or escalate to admin",
    )
    p_bq.add_argument("--dry-run", action="store_true")
    p_bq.add_argument(
        "--retry-message",
        action="append",
        default=[],
        help="Clear one message_id from handled/alerts then process (repeatable)",
    )

    p_ar = sub.add_parser(
        "admin-alert-replies",
        help="Scan escalated alert files for admin fill-in; polish + ASQ reply",
    )
    p_ar.add_argument("--dry-run", action="store_true")

    p_hub = sub.add_parser(
        "alerts-hub",
        help="Inventory/catalog alert resolve + photo-retake drop-dir ingest",
    )
    p_hub.add_argument("--dry-run", action="store_true")

    p_fb = sub.add_parser(
        "feedback",
        help="Leave positive seller feedback on fulfilled sold orders (once each)",
    )
    p_fb.add_argument("--dry-run", action="store_true")

    args = parser.parse_args()
    root = Path(args.root).resolve() if args.root else merchant_root()

    if args.cmd == "migrate-schema":
        result = cmd_migrate(root)
    elif args.cmd == "sync-orders":
        result = cmd_sync(root)
    elif args.cmd == "purchase":
        result = cmd_purchase(root, args.unit_id, args.dry_run)
    elif args.cmd == "print":
        result = cmd_print(root, args.unit_id, args.dry_run)
    elif args.cmd == "run":
        result = cmd_run(root, args.dry_run)
    elif args.cmd == "watch":
        return cmd_watch(root, interval=args.interval, once=args.once)
    elif args.cmd == "best-offers":
        from ebay.best_offers import process_best_offers

        result = process_best_offers(root, dry_run=args.dry_run)
    elif args.cmd == "buyer-questions":
        from ebay.buyer_questions import process_buyer_questions

        result = process_buyer_questions(
            root,
            dry_run=args.dry_run,
            retry_message_ids=list(args.retry_message or []),
        )
    elif args.cmd == "admin-alert-replies":
        from ebay.buyer_questions import process_admin_alert_replies

        result = process_admin_alert_replies(root, dry_run=args.dry_run)
    elif args.cmd == "alerts-hub":
        from alerts_hub import process_all_admin_side_alerts

        result = process_all_admin_side_alerts(root, dry_run=args.dry_run)
    elif args.cmd == "feedback":
        from ebay.feedback import process_feedback

        result = process_feedback(root, dry_run=args.dry_run)
    else:
        parser.error(f"unknown cmd {args.cmd}")
        return 2

    print(json.dumps(result, indent=2, default=str))
    # Non-zero when purchase/print had errors so watchers can notice.
    if args.cmd == "run" and result.get("errors"):
        return 2
    if args.cmd == "best-offers" and not result.get("ok", True):
        return 2
    if args.cmd == "buyer-questions" and not result.get("ok", True):
        return 2
    if args.cmd == "admin-alert-replies" and not result.get("ok", True):
        return 2
    if args.cmd == "alerts-hub" and not result.get("ok", True):
        return 2
    if args.cmd == "feedback" and not result.get("ok", True):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
