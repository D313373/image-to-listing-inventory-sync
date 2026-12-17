"""Minimal eBay Trading API (XML) helper — Best Offer + member messages.

Uses the user OAuth access token via X-EBAY-API-IAF-TOKEN (no Auth'n'Auth).
Base scope https://api.ebay.com/oauth/api_scope is typically enough for these calls.
"""

from __future__ import annotations

import datetime as _dt
import os
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Callable
from xml.sax.saxutils import escape


NS = {"e": "urn:ebay:apis:eBLBaseComponents"}


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def trading_endpoint() -> str:
    env = _env("EBAY_ENV", "production").lower()
    mock = _env("EBAY_MOCK_URL").rstrip("/")
    if env == "mock":
        return f"{mock or 'http://127.0.0.1:8765'}/ws/api.dll"
    if env == "sandbox":
        return "https://api.sandbox.ebay.com/ws/api.dll"
    return "https://api.ebay.com/ws/api.dll"


def trading_call(
    call_name: str,
    body_xml: str,
    *,
    token: str,
    site_id: str = "0",
    compat: str = "1399",
) -> tuple[int, ET.Element | None, str]:
    """
    POST a Trading API call. Returns (http_status, root_element_or_None, raw_xml).
    """
    xml = (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<{call_name}Request xmlns="urn:ebay:apis:eBLBaseComponents">'
        f"<ErrorLanguage>en_US</ErrorLanguage>"
        f"<WarningLevel>High</WarningLevel>"
        f"{body_xml}"
        f"</{call_name}Request>"
    )
    headers = {
        "Content-Type": "text/xml",
        "X-EBAY-API-COMPATIBILITY-LEVEL": compat,
        "X-EBAY-API-CALL-NAME": call_name,
        "X-EBAY-API-SITEID": site_id,
        "X-EBAY-API-IAF-TOKEN": token,
    }
    # Dev/App/Cert headers help some Trading deployments; optional with IAF.
    if _env("EBAY_DEV_ID"):
        headers["X-EBAY-API-DEV-NAME"] = _env("EBAY_DEV_ID")
    if _env("EBAY_CLIENT_ID"):
        headers["X-EBAY-API-APP-NAME"] = _env("EBAY_CLIENT_ID")
    if _env("EBAY_CLIENT_SECRET"):
        headers["X-EBAY-API-CERT-NAME"] = _env("EBAY_CLIENT_SECRET")

    req = urllib.request.Request(
        trading_endpoint(), data=xml.encode("utf-8"), headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = resp.status
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        status = err.code
    except Exception as exc:
        _alert_trading(call_name, 0, str(exc))
        return 0, None, str(exc)
    if status >= 500 or status in (401, 403, 429):
        _alert_trading(call_name, status, raw[:100])

    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return status, None, raw
    return status, root, raw


def _alert_trading(call_name: str, status: int, detail: str) -> None:
    try:
        from . import ops_alerts

        ops_alerts.alert("ebay", f"Trading {call_name} " + (f"HTTP {status}" if status else "unreachable") + f": {detail}", key=f"ebay:trading:{call_name}:{status}")
    except Exception:  # noqa: BLE001
        pass


def _text(el: ET.Element | None, path: str, default: str = "") -> str:
    if el is None:
        return default
    found = el.find(path, NS)
    if found is None:
        # try without namespace (some responses)
        found = el.find(path.replace("e:", ""))
    if found is None or found.text is None:
        return default
    return found.text.strip()


def trading_ack_ok(root: ET.Element | None) -> bool:
    if root is None:
        return False
    ack = _text(root, "e:Ack") or _text(root, "Ack")
    return ack in {"Success", "Warning"}


def trading_errors(root: ET.Element | None) -> str:
    if root is None:
        return "no_xml"
    parts: list[str] = []
    for err in root.findall(".//e:Errors", NS) or root.findall(".//Errors"):
        code = _text(err, "e:ErrorCode") or _text(err, "ErrorCode")
        short = _text(err, "e:ShortMessage") or _text(err, "ShortMessage")
        long = _text(err, "e:LongMessage") or _text(err, "LongMessage")
        parts.append(f"{code}: {short or long}".strip(": "))
    return "; ".join(parts) or "unknown_trading_error"


def _parse_best_offer(node: ET.Element, item_id: str) -> dict[str, Any] | None:
    oid = _text(node, "e:BestOfferID") or _text(node, "BestOfferID")
    if not oid:
        return None
    # Element truthiness is child count, so a leaf <Price> is falsy; compare to None.
    price_el = node.find("e:Price", NS)
    if price_el is None:
        price_el = node.find("Price")
    price = price_el.text.strip() if price_el is not None and price_el.text else ""
    buyer = node.find("e:Buyer", NS)
    if buyer is None:
        buyer = node.find("Buyer")
    user = (_text(buyer, "e:UserID") or _text(buyer, "UserID")) if buyer is not None else ""
    return {
        "best_offer_id": oid,
        "price": price,
        "quantity": _text(node, "e:Quantity") or _text(node, "Quantity") or "1",
        "buyer": user,
        "status": _text(node, "e:Status") or _text(node, "Status"),
        "buyer_message": _text(node, "e:BuyerMessage") or _text(node, "BuyerMessage"),
        "item_id": item_id,
    }


def _best_offers_failed(status: int, root: ET.Element | None, raw: str) -> RuntimeError | None:
    if status < 300 and trading_ack_ok(root):
        return None
    err = trading_errors(root)
    if "BestOffer" in err or "best offer" in err.lower() or "21916" in err:
        return None
    return RuntimeError(f"GetBestOffers HTTP {status}: {err or raw[:300]}")


def get_best_offers_for_item(item_id: str, *, token: str) -> list[dict[str, Any]]:
    """Return active Best Offers for a listing (empty if none / error)."""
    body = f"<ItemID>{escape(item_id)}</ItemID><BestOfferStatus>Active</BestOfferStatus>"
    status, root, raw = trading_call("GetBestOffers", body, token=token)
    failed = _best_offers_failed(status, root, raw)
    if failed:
        raise failed
    if root is None or not trading_ack_ok(root):
        return []
    nodes = root.findall(".//e:BestOffer", NS) or root.findall(".//BestOffer")
    return [o for o in (_parse_best_offer(n, item_id) for n in nodes) if o]


def get_seller_best_offers(*, token: str, max_pages: int = 20) -> dict[str, list[dict[str, Any]]]:
    """All active Best Offers across the seller's listings, keyed by ItemID.

    One call (per 100 offers) instead of one GetBestOffers call per listing,
    which keeps the recurring sync inside eBay's daily Trading call allowance.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    page = 1
    while page <= max_pages:
        body = (
            "<BestOfferStatus>Active</BestOfferStatus>"
            "<DetailLevel>ReturnAll</DetailLevel>"
            f"<Pagination><EntriesPerPage>100</EntriesPerPage><PageNumber>{page}</PageNumber></Pagination>"
        )
        status, root, raw = trading_call("GetBestOffers", body, token=token)
        failed = _best_offers_failed(status, root, raw)
        if failed:
            raise failed
        if root is None or not trading_ack_ok(root):
            return out
        groups = root.findall(".//e:ItemBestOffers", NS) or root.findall(".//ItemBestOffers")
        for group in groups:
            iid = _text(group, "e:Item/e:ItemID") or _text(group, "Item/ItemID")
            if not iid:
                continue
            nodes = group.findall(".//e:BestOffer", NS) or group.findall(".//BestOffer")
            offers = [o for o in (_parse_best_offer(n, iid) for n in nodes) if o]
            if offers:
                out.setdefault(iid, []).extend(offers)
        total_pages = _int_text(_text(root, ".//e:PaginationResult/e:TotalNumberOfPages"), 1)
        if page >= total_pages:
            break
        page += 1
    return out


def respond_to_best_offer(
    *,
    item_id: str,
    best_offer_id: str,
    action: str,
    token: str,
    counter_price: float | None = None,
    counter_qty: int = 1,
    seller_response: str = "",
) -> dict[str, Any]:
    """
    action: Accept | Decline | Counter
    """
    action = action.strip().capitalize()
    if action not in {"Accept", "Decline", "Counter"}:
        raise ValueError(f"invalid Best Offer action: {action}")
    parts = [
        f"<ItemID>{escape(item_id)}</ItemID>",
        f"<BestOfferID>{escape(best_offer_id)}</BestOfferID>",
        f"<Action>{action}</Action>",
    ]
    if seller_response:
        note = seller_response.strip()[:250]
        parts.append(f"<SellerResponse>{escape(note)}</SellerResponse>")
    if action == "Counter":
        if counter_price is None:
            raise ValueError("counter_price required for Counter")
        parts.append(
            f'<CounterOfferPrice currencyID="USD">{counter_price:.2f}</CounterOfferPrice>'
        )
        parts.append(f"<CounterOfferQuantity>{int(counter_qty)}</CounterOfferQuantity>")
    status, root, raw = trading_call("RespondToBestOffer", "".join(parts), token=token)
    ok = status < 300 and trading_ack_ok(root)
    return {
        "ok": ok,
        "http": status,
        "action": action,
        "best_offer_id": best_offer_id,
        "item_id": item_id,
        "error": None if ok else trading_errors(root) or raw[:400],
    }


def send_member_message_to_partner(
    *,
    item_id: str,
    recipient_id: str,
    subject: str,
    body: str,
    token: str,
    question_type: str = "General",
) -> dict[str, Any]:
    """Post-sale (or order-partner) thank-you / note via AddMemberMessageAAQToPartner."""
    xml_body = (
        f"<ItemID>{escape(item_id)}</ItemID>"
        f"<MemberMessage>"
        f"<Subject>{escape(subject[:100])}</Subject>"
        f"<Body>{escape(body[:2000])}</Body>"
        f"<QuestionType>{escape(question_type)}</QuestionType>"
        f"<RecipientID>{escape(recipient_id)}</RecipientID>"
        f"</MemberMessage>"
    )
    status, root, raw = trading_call(
        "AddMemberMessageAAQToPartner", xml_body, token=token
    )
    ok = status < 300 and trading_ack_ok(root)
    return {
        "ok": ok,
        "http": status,
        "item_id": item_id,
        "recipient": recipient_id,
        "error": None if ok else trading_errors(root) or raw[:400],
    }


def get_member_messages(
    *,
    token: str,
    mail_message_type: str = "AskSellerQuestion",
    message_status: str = "Unanswered",
    start_creation_time: str | None = None,
    end_creation_time: str | None = None,
    item_id: str | None = None,
    entries_per_page: int = 50,
    page_number: int = 1,
) -> list[dict[str, Any]]:
    """
    Trading GetMemberMessages — buyer Ask Seller a Question (and related).

    For ASQ, eBay requires ItemID and/or a StartCreationTime/EndCreationTime range.
    """
    parts: list[str] = [
        f"<MailMessageType>{escape(mail_message_type)}</MailMessageType>",
    ]
    if message_status:
        parts.append(f"<MessageStatus>{escape(message_status)}</MessageStatus>")
    if item_id:
        parts.append(f"<ItemID>{escape(item_id)}</ItemID>")
    if start_creation_time:
        parts.append(f"<StartCreationTime>{escape(start_creation_time)}</StartCreationTime>")
    if end_creation_time:
        parts.append(f"<EndCreationTime>{escape(end_creation_time)}</EndCreationTime>")
    parts.append(
        "<Pagination>"
        f"<EntriesPerPage>{max(1, min(200, int(entries_per_page)))}</EntriesPerPage>"
        f"<PageNumber>{max(1, int(page_number))}</PageNumber>"
        "</Pagination>"
    )
    status, root, raw = trading_call("GetMemberMessages", "".join(parts), token=token)
    if status >= 300 or not trading_ack_ok(root):
        if root is not None and trading_ack_ok(root):
            pass
        else:
            err = trading_errors(root)
            raise RuntimeError(f"GetMemberMessages failed http={status}: {err or raw[:400]}")

    out: list[dict[str, Any]] = []
    if root is None:
        return out
    exchanges = root.findall(".//e:MemberMessageExchange", NS) or root.findall(
        ".//MemberMessageExchange"
    )
    for ex in exchanges:
        question = ex.find("e:Question", NS)
        if question is None:
            question = ex.find("Question")
        item_el = ex.find("e:Item", NS)
        if item_el is None:
            item_el = ex.find("Item")
        response = ex.find("e:Response", NS)
        if response is None:
            response = ex.find("Response")
        msg_id = _text(question, "e:MessageID") or _text(question, "MessageID")
        sender = _text(question, "e:SenderID") or _text(question, "SenderID")
        body = _text(question, "e:Body") or _text(question, "Body")
        qtype = _text(question, "e:QuestionType") or _text(question, "QuestionType")
        subject = _text(question, "e:Subject") or _text(question, "Subject")
        iid = _text(item_el, "e:ItemID") or _text(item_el, "ItemID")
        title = _text(item_el, "e:Title") or _text(item_el, "Title")
        msg_status = (
            _text(ex, "e:MessageStatus")
            or _text(ex, "MessageStatus")
            or message_status
        )
        created = (
            _text(ex, "e:CreationDate")
            or _text(ex, "CreationDate")
            or _text(ex, "e:LastModifiedDate")
            or _text(ex, "LastModifiedDate")
        )
        # Seller reply: eBay often returns a plain <Response>text</Response>
        # string; sometimes a nested MemberMessage with Body.
        response_body = ""
        response_sender = ""
        if response is not None:
            response_body = (
                (response.text or "").strip()
                or _text(response, "e:Body")
                or _text(response, "Body")
            )
            response_sender = _text(response, "e:SenderID") or _text(response, "SenderID")
        if not response_body:
            # Fallback: direct child text via namespaced find already failed
            response_body = _text(ex, "e:Response") or _text(ex, "Response")
        if not msg_id:
            continue
        out.append(
            {
                "message_id": msg_id,
                "sender_id": sender,
                "body": body,
                "subject": subject,
                "question_type": qtype,
                "item_id": iid,
                "item_title": title,
                "message_status": msg_status,
                "created": created,
                "response_body": response_body,
                "response_sender": response_sender,
                "role": "buyer",
            }
        )
    return out


def get_conversation_for_item_buyer(
    *,
    token: str,
    item_id: str,
    buyer_id: str,
    start_creation_time: str | None = None,
    end_creation_time: str | None = None,
    mail_message_type: str = "AskSellerQuestion",
    entries_per_page: int = 50,
) -> list[dict[str, Any]]:
    """
    Load ASQ history for one listing + buyer (Answered and Unanswered).

    Returns chronological turns: buyer Question bodies, plus seller Response
    bodies when eBay includes them on Answered exchanges.
    """
    iid = (item_id or "").strip()
    buyer = (buyer_id or "").strip().lower()
    if not iid:
        return []
    start = start_creation_time
    end = end_creation_time
    seen: set[str] = set()
    turns: list[dict[str, Any]] = []
    for status in ("Answered", "Unanswered"):
        try:
            batch = get_member_messages(
                token=token,
                mail_message_type=mail_message_type,
                message_status=status,
                start_creation_time=start,
                end_creation_time=end,
                item_id=iid,
                entries_per_page=entries_per_page,
            )
        except Exception:
            continue
        for msg in batch:
            sender = (msg.get("sender_id") or "").strip().lower()
            if buyer and sender and sender != buyer:
                continue
            mid = (msg.get("message_id") or "").strip()
            key_q = f"q:{mid}"
            if mid and key_q not in seen:
                seen.add(key_q)
                turns.append(
                    {
                        **msg,
                        "role": "buyer",
                        "turn_body": (msg.get("body") or "").strip(),
                    }
                )
            resp = (msg.get("response_body") or "").strip()
            if resp:
                key_r = f"r:{mid}"
                if key_r not in seen:
                    seen.add(key_r)
                    turns.append(
                        {
                            "message_id": mid,
                            "sender_id": msg.get("response_sender") or "seller",
                            "body": resp,
                            "item_id": iid,
                            "created": msg.get("created") or "",
                            "message_status": msg.get("message_status") or status,
                            "role": "seller",
                            "turn_body": resp,
                        }
                    )
    turns.sort(key=lambda t: (t.get("created") or "", t.get("role") or "", t.get("message_id") or ""))
    return turns


def reply_to_member_message(
    *,
    parent_message_id: str,
    recipient_id: str,
    body: str,
    token: str,
    item_id: str = "",
    display_to_public: bool = False,
    email_copy_to_sender: bool = True,
) -> dict[str, Any]:
    """Reply to an Ask Seller a Question via AddMemberMessageRTQ."""
    parts = [
        f"<MemberMessage>"
        f"<Body>{escape((body or '')[:2000])}</Body>"
        f"<ParentMessageID>{escape(parent_message_id)}</ParentMessageID>"
        f"<RecipientID>{escape(recipient_id)}</RecipientID>"
        f"<DisplayToPublic>{'true' if display_to_public else 'false'}</DisplayToPublic>"
        f"<EmailCopyToSender>{'true' if email_copy_to_sender else 'false'}</EmailCopyToSender>"
        f"</MemberMessage>"
    ]
    if item_id:
        parts.insert(0, f"<ItemID>{escape(item_id)}</ItemID>")
    status, root, raw = trading_call("AddMemberMessageRTQ", "".join(parts), token=token)
    ok = status < 300 and trading_ack_ok(root)
    return {
        "ok": ok,
        "http": status,
        "parent_message_id": parent_message_id,
        "recipient": recipient_id,
        "item_id": item_id,
        "error": None if ok else trading_errors(root) or raw[:400],
    }


def get_item_listing_snapshot(item_id: str, *, token: str) -> dict[str, Any]:
    """Trading GetItem — list price, qty remaining, ListingStatus (no invent)."""
    iid = (item_id or "").strip()
    if not iid:
        return {"ok": False, "error": "missing_item_id"}
    body = (
        f"<ItemID>{escape(iid)}</ItemID>"
        "<DetailLevel>ReturnAll</DetailLevel>"
        "<IncludeItemSpecifics>false</IncludeItemSpecifics>"
    )
    status, root, raw = trading_call("GetItem", body, token=token)
    if status >= 300 or not trading_ack_ok(root) or root is None:
        return {
            "ok": False,
            "item_id": iid,
            "error": trading_errors(root) or raw[:400],
            "http": status,
        }

    def _find_text(*paths: str) -> str:
        for path in paths:
            val = _text(root, path)
            if val:
                return val
        return ""

    price_raw = _find_text(
        ".//e:SellingStatus/e:CurrentPrice",
        ".//SellingStatus/CurrentPrice",
        ".//e:StartPrice",
        ".//StartPrice",
    )
    qty_raw = _find_text(".//e:Quantity", ".//Quantity") or "0"
    sold_raw = _find_text(
        ".//e:SellingStatus/e:QuantitySold",
        ".//SellingStatus/QuantitySold",
        ".//e:QuantitySold",
        ".//QuantitySold",
    ) or "0"
    listing_status = _find_text(".//e:ListingStatus", ".//ListingStatus")
    title = _find_text(".//e:Title", ".//Title")
    description = _find_text(".//e:Description", ".//Description")
    try:
        list_price = float(price_raw) if price_raw else None
    except ValueError:
        list_price = None
    try:
        quantity = int(float(qty_raw))
    except ValueError:
        quantity = 0
    try:
        quantity_sold = int(float(sold_raw))
    except ValueError:
        quantity_sold = 0
    qty_available = max(0, quantity - quantity_sold)
    return {
        "ok": True,
        "item_id": iid,
        "title": title,
        "description": description,
        "list_price": list_price,
        "quantity": quantity,
        "quantity_sold": quantity_sold,
        "qty_available": qty_available,
        "listing_status": listing_status,
        "active": (listing_status or "").strip().lower() == "active" and qty_available > 0,
    }


def _find_text_in(el: ET.Element | None, *paths: str) -> str:
    for path in paths:
        val = _text(el, path)
        if val:
            return val
    return ""


def _money(el: ET.Element | None, *paths: str) -> tuple[float | None, str]:
    for path in paths:
        found = el.find(path, NS) if el is not None else None
        if found is None:
            found = el.find(path.replace("e:", "")) if el is not None else None
        if found is not None and found.text:
            try:
                return float(found.text.strip()), (found.attrib.get("currencyID") or "").strip()
            except ValueError:
                pass
    return None, ""


def _int_text(value: str, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def revise_item_quantity(item_id: str, quantity: int, *, token: str) -> dict[str, Any]:
    """Revise the available quantity of one fixed-price Trading listing.

    This is intentionally narrow: quantity-only, no price/title/buyer or shipping data. It is used for listings created
    directly on eBay that the Sell Inventory API cannot see.
    """
    qty = int(quantity)
    if qty < 0:
        raise ValueError("quantity must be non-negative")
    body = f"<Item><ItemID>{escape(str(item_id))}</ItemID><Quantity>{qty}</Quantity></Item>"
    status, root, raw = trading_call("ReviseItem", body, token=token)
    ok = 200 <= status < 300 and trading_ack_ok(root)
    out = {"ok": ok, "http_status": status, "item_id": str(item_id), "quantity": qty}
    if not ok:
        out["error"] = trading_errors(root) if root is not None else raw[:300]
    return out



def revise_item_details(
    item_id: str,
    *,
    title: str = "",
    description: str = "",
    token: str,
) -> dict[str, Any]:
    """Revise title and/or description on one fixed-price Trading listing."""
    iid = str(item_id or "").strip()
    if not iid:
        raise ValueError("item_id required")
    fields = [f"<ItemID>{escape(iid)}</ItemID>"]
    from .listing_compliance import ensure_resale_disclaimer, sanitize_listing_title

    if title:
        clean = sanitize_listing_title(title)
        if not clean:
            raise ValueError('Listing title needs staff review before revision.')
        fields.append(f"<Title>{escape(clean)}</Title>")
    if description:
        fields.append(f"<Description>{escape(ensure_resale_disclaimer(description))}</Description>")
    if len(fields) == 1:
        return {"ok": True, "http_status": 0, "item_id": iid, "unchanged": True}
    body = "<Item>" + "".join(fields) + "</Item>"
    status, root, raw = trading_call("ReviseItem", body, token=token)
    ok = 200 <= status < 300 and trading_ack_ok(root)
    out = {"ok": ok, "http_status": status, "item_id": iid}
    if not ok:
        out["error"] = trading_errors(root) if root is not None else raw[:300]
    return out



def parse_seller_list_item(item: ET.Element) -> dict[str, Any]:
    """Sanitized listing fields from one Trading ``GetSellerList`` Item node.

    The raw response can contain buyer/high-bidder PII. This parser deliberately extracts
    only listing-owned fields and never returns the raw XML.
    """
    item_id = _find_text_in(item, "e:ItemID", "ItemID")
    quantity = _int_text(_find_text_in(item, "e:Quantity", "Quantity"))
    quantity_sold = _int_text(_find_text_in(item, ".//e:SellingStatus/e:QuantitySold", ".//SellingStatus/QuantitySold", "e:QuantitySold", "QuantitySold"))
    price, price_currency = _money(item, ".//e:SellingStatus/e:CurrentPrice", ".//SellingStatus/CurrentPrice")
    if price is None:
        price, price_currency = _money(item, ".//e:StartPrice", ".//StartPrice")
    currency = price_currency or _find_text_in(item, "e:Currency", "Currency") or "USD"

    specifics: dict[str, list[str]] = {}
    nodes = item.findall(".//e:ItemSpecifics/e:NameValueList", NS) or item.findall(".//ItemSpecifics/NameValueList")
    for node in nodes:
        name = _find_text_in(node, "e:Name", "Name")
        if not name:
            continue
        vals: list[str] = []
        for val_node in (node.findall("e:Value", NS) or node.findall("Value")):
            val = (val_node.text or "").strip()
            if val and val not in vals:
                vals.append(val)
        if vals:
            specifics[name] = vals

    image_urls: list[str] = []
    for path in (".//e:PictureDetails/e:PictureURL", ".//e:PictureDetails/e:GalleryURL"):
        for node in item.findall(path, NS) or item.findall(path.replace("e:", "")):
            url = (node.text or "").strip()
            if url and url not in image_urls:
                image_urls.append(url)

    listing_status = _find_text_in(item, ".//e:SellingStatus/e:ListingStatus", ".//SellingStatus/ListingStatus", "e:ListingStatus", "ListingStatus")
    return {
        "item_id": item_id,
        "sku": _find_text_in(item, "e:SKU", "SKU"),
        "title": _find_text_in(item, "e:Title", "Title"),
        "description": _find_text_in(item, "e:Description", "Description"),
        "quantity": quantity,
        "quantity_sold": quantity_sold,
        "qty_available": max(0, quantity - quantity_sold),
        "price": price,
        "currency": currency,
        "listing_status": listing_status,
        "active": listing_status.strip().lower() == "active" and max(0, quantity - quantity_sold) > 0,
        "category_id": _find_text_in(item, ".//e:PrimaryCategory/e:CategoryID", ".//PrimaryCategory/CategoryID"),
        "category_name": _find_text_in(item, ".//e:PrimaryCategory/e:CategoryName", ".//PrimaryCategory/CategoryName"),
        "condition_id": _find_text_in(item, "e:ConditionID", "ConditionID"),
        "condition_display_name": _find_text_in(item, "e:ConditionDisplayName", "ConditionDisplayName"),
        "item_specifics": specifics,
        "image_urls": image_urls,
        "start_time": _find_text_in(item, ".//e:ListingDetails/e:StartTime", ".//ListingDetails/StartTime"),
        "end_time": _find_text_in(item, ".//e:ListingDetails/e:EndTime", ".//ListingDetails/EndTime"),
        "view_item_url": _find_text_in(item, ".//e:ListingDetails/e:ViewItemURL", ".//ListingDetails/ViewItemURL"),
        "listing_type": _find_text_in(item, "e:ListingType", "ListingType"),
        "listing_duration": _find_text_in(item, "e:ListingDuration", "ListingDuration"),
    }


def get_seller_list_page(
    *,
    token: str,
    start_time_from: str,
    start_time_to: str,
    entries_per_page: int = 200,
    page_number: int = 1,
) -> dict[str, Any]:
    """One read-only Trading GetSellerList page, parsed into sanitized listings."""
    body = (
        f"<StartTimeFrom>{escape(start_time_from)}</StartTimeFrom>"
        f"<StartTimeTo>{escape(start_time_to)}</StartTimeTo>"
        "<Pagination>"
        f"<EntriesPerPage>{max(1, min(200, int(entries_per_page)))}</EntriesPerPage>"
        f"<PageNumber>{max(1, int(page_number))}</PageNumber>"
        "</Pagination>"
        "<DetailLevel>ReturnAll</DetailLevel>"
    )
    status, root, raw = trading_call("GetSellerList", body, token=token)
    if status >= 300 or not trading_ack_ok(root) or root is None:
        raise RuntimeError(f"GetSellerList HTTP {status}: {trading_errors(root) or raw[:400]}")
    nodes = root.findall(".//e:Item", NS) or root.findall(".//Item")
    listings = [parse_seller_list_item(node) for node in nodes if _text(node, "e:ItemID")]
    total_pages = _int_text(_text(root, ".//e:PaginationResult/e:TotalNumberOfPages"), 1)
    total_entries = _int_text(_text(root, ".//e:PaginationResult/e:TotalNumberOfEntries"), len(listings))
    return {"listings": listings, "total_pages": max(1, total_pages), "total_entries": total_entries}


def _trading_time(value: _dt.datetime) -> str:
    return value.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def fetch_seller_listings(
    *,
    token: str,
    since_days: int = 120,
    active_only: bool = True,
    chunk_days: int = 119,
    now: _dt.datetime | None = None,
    sleep: Callable[[float], None] | None = None,
    pause: float = 0.0,
) -> list[dict[str, Any]]:
    """Read active seller listings through Trading across <=119-day StartTime chunks.

    Sell Inventory cannot see listings created directly on eBay; GetSellerList can.
    Chunks are required because eBay rejects StartTime ranges over 121 days.
    """
    end = (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(_dt.timezone.utc)
    start = end - _dt.timedelta(days=max(1, int(since_days)))
    chunk = max(1, min(119, int(chunk_days)))
    out: dict[str, dict[str, Any]] = {}
    cur = start
    while cur < end:
        till = min(cur + _dt.timedelta(days=chunk), end)
        page = 1
        while True:
            got = get_seller_list_page(
                token=token,
                start_time_from=_trading_time(cur),
                start_time_to=_trading_time(till),
                page_number=page,
            )
            for listing in got["listings"]:
                if active_only and not listing.get("active"):
                    continue
                iid = str(listing.get("item_id") or "")
                if iid:
                    out[iid] = listing
            if page >= int(got.get("total_pages") or 1):
                break
            page += 1
            if pause and sleep:
                sleep(pause)
        cur = till + _dt.timedelta(seconds=1)
        if pause and sleep:
            sleep(pause)
    return sorted(out.values(), key=lambda x: str(x.get("item_id") or ""))


def leave_feedback(
    *,
    item_id: str,
    target_user: str,
    comment_text: str,
    token: str,
    transaction_id: str = "",
    comment_type: str = "Positive",
) -> dict[str, Any]:
    """Trading LeaveFeedback — seller → buyer. Uses ItemID + TransactionID when known."""
    iid = (item_id or "").strip()
    buyer = (target_user or "").strip()
    comment = (comment_text or "").strip()[:500]
    ctype = (comment_type or "Positive").strip() or "Positive"
    if not iid or not buyer or not comment:
        return {"ok": False, "error": "missing_item_buyer_or_comment"}
    parts = [
        f"<ItemID>{escape(iid)}</ItemID>",
        f"<CommentText>{escape(comment)}</CommentText>",
        f"<CommentType>{escape(ctype)}</CommentType>",
        f"<TargetUser>{escape(buyer)}</TargetUser>",
    ]
    txn = (transaction_id or "").strip()
    if txn:
        parts.append(f"<TransactionID>{escape(txn)}</TransactionID>")
        # OrderLineItemID is ItemID-TransactionID — helps some account modes.
        parts.append(
            f"<OrderLineItemID>{escape(f'{iid}-{txn}')}</OrderLineItemID>"
        )
    status, root, raw = trading_call("LeaveFeedback", "".join(parts), token=token)
    ok = status < 300 and trading_ack_ok(root)
    feedback_id = ""
    if root is not None:
        feedback_id = _text(root, "e:FeedbackID") or _text(root, "FeedbackID")
    return {
        "ok": ok,
        "http": status,
        "item_id": iid,
        "target_user": buyer,
        "transaction_id": txn,
        "feedback_id": feedback_id,
        "error": None if ok else trading_errors(root) or raw[:400],
    }
