import hashlib
import html as html_lib
import json
import os
import re
import time
from datetime import datetime, timezone
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

PROFILE_ID = os.getenv("FUNPAY_PROFILE_ID", "8106160")
GOLDEN_KEY = os.getenv("FUNPAY_GOLDEN_KEY", "").strip()
OUT_PATH = os.getenv("FUNPAY_OUT_PATH", "funpay-stats.json")
MAX_BATCHES = int(os.getenv("FUNPAY_MAX_BATCHES", "500"))
REQUEST_DELAY = float(os.getenv("FUNPAY_REQUEST_DELAY", "2.5"))
ONLY_CLOSED = os.getenv("FUNPAY_ONLY_CLOSED_ORDERS", "1").strip() not in ("0", "false", "False")


def http_request(
    url: str,
    golden_key: str,
    method: str = "GET",
    data: bytes | None = None,
    extra_headers: dict | None = None,
) -> str:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/json,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
        "Referer": "https://funpay.com/orders/trade",
    }
    if golden_key:
        headers["Cookie"] = f"golden_key={golden_key}"
    if extra_headers:
        headers.update(extra_headers)

    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def clean_text(raw: str) -> str:
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", raw))
    return re.sub(r"\s+", " ", text).strip()


def make_hash(prefix: str, *parts: str) -> str:
    raw = "|".join(p.strip() for p in parts if p)
    return f"{prefix}_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:16]}"


def extract_balanced_divs(chunk_html: str, class_substr: str) -> list[str]:
    blocks: list[str] = []
    pattern = re.compile(rf'<div\b(?=[^>]*\bclass=["\'][^"\']*{re.escape(class_substr)}[^"\']*["\'])[^>]*>', re.I)
    tag_re = re.compile(r"</?div\b[^>]*>", re.I)

    pos = 0
    while True:
        m = pattern.search(chunk_html, pos)
        if not m:
            break
        start = m.start()
        depth = 1
        scan = m.end()
        while depth > 0:
            tm = tag_re.search(chunk_html, scan)
            if not tm:
                break
            if tm.group(0).startswith("</"):
                depth -= 1
            else:
                depth += 1
            scan = tm.end()
        blocks.append(chunk_html[start:scan])
        pos = scan
    return blocks


def extract_profile_counters(page_html: str) -> tuple[str, int | None]:
    rating = "5.0"
    rating_m = re.search(
        r"(?:rating\d|review-rating|rating-value)[^>]*>(\d[.,]\d)|(\d[.,]\d)\s*/\s*5",
        page_html,
        flags=re.I,
    )
    if rating_m:
        rating = (rating_m.group(1) or rating_m.group(2) or "5.0").replace(",", ".")

    declared_reviews: int | None = None
    for pat in (
        r'class="[^"]*reviews-count[^"]*"[^>]*>\s*(\d[\d\s]*)',
        r"(\d[\d\s]*)\s*(?:отзыв(?:а|ов)?|reviews?)\b",
    ):
        m = re.search(pat, page_html, flags=re.I)
        if m:
            digits = re.sub(r"\D", "", m.group(1))
            if digits and int(digits) >= 10:
                declared_reviews = int(digits)
                break
    return rating, declared_reviews


def _attr(block: str, name: str) -> str:
    m = re.search(rf'\b{re.escape(name)}=["\']([^"\']*)', block, re.I)
    return html_lib.unescape(m.group(1)).strip() if m else ""


def _class_content(block: str, class_name: str) -> str:
    m = re.search(
        rf'<(?:div|span)[^>]*class=["\'][^"\']*\b{re.escape(class_name)}\b[^"\']*["\'][^>]*>(.*?)</(?:div|span)>',
        block, re.I | re.S
    )
    return clean_text(m.group(1)) if m else ""


def parse_reviews(page_html: str) -> list[dict]:
    blocks = extract_balanced_divs(page_html, "review-container")
    if not blocks:
        blocks = extract_balanced_divs(page_html, "review-item")
    result = []
    for block in blocks:
        order_id = _attr(block, "data-order")
        if not order_id:
            m = re.search(r'#?(\d+)', _class_content(block, "review-item-order"))
            order_id = m.group(1) if m else ""
        text = _class_content(block, "review-item-text")
        author = _class_content(block, "media-user-name") or "Покупатель FunPay"
        item = _class_content(block, "review-item-detail") or "Заказ FunPay"
        date = _class_content(block, "review-item-date") or "недавно"
        rating_m = re.search(r'\brating([1-5])\b', block, re.I)
        stars = int(rating_m.group(1)) if rating_m else None
        reply = _class_content(block, "review-compiled-reply")
        rid = order_id or _attr(block, "data-review-id") or _attr(block, "data-id")
        if not rid:
            rid = make_hash("rev", author, date, item, text, reply)
        if text or reply or order_id or stars:
            result.append({
                "id": str(rid), "orderId": str(order_id) if order_id else None,
                "author": author, "item": item[:180], "stars": stars,
                "date": date, "text": (text or reply or item)[:600],
                "reply": reply[:600],
            })
    return result


def extract_reviews_cursor(page_html: str) -> tuple[str, str, str]:
    def hidden(name: str) -> str:
        m = re.search(
            rf'<input\b(?=[^>]*\bname=["\']{re.escape(name)}["\'])(?=[^>]*\bvalue=["\']([^"\']*)["\'])[^>]*>',
            page_html, re.I
        )
        return html_lib.unescape(m.group(1)).strip() if m else ""
    return hidden("user_id"), hidden("filter"), hidden("continue")


def fetch_reviews(profile_id: str, golden_key: str) -> tuple[list[dict], str, int | None, bool]:
    profile_url = f"https://funpay.com/users/{profile_id}/"
    page_html = http_request(profile_url, golden_key)
    rating, declared_reviews = extract_profile_counters(page_html)
    reviews_by_id = {r["id"]: r for r in parse_reviews(page_html)}
    user_id, filter_value, cursor = extract_reviews_cursor(page_html)
    user_id = user_id or profile_id
    seen: set[str] = set()
    partial = False
    batch = 1

    while cursor:
        if batch >= MAX_BATCHES or cursor in seen:
            partial = True
            print("REVIEWS_DEBUG: pagination stopped (batch limit/repeated cursor)")
            break
        seen.add(cursor)
        time.sleep(REQUEST_DELAY)
        form = {"user_id": user_id, "continue": cursor}
        if filter_value:
            form["filter"] = filter_value
        try:
            raw = http_request(
                "https://funpay.com/users/reviews", golden_key, method="POST",
                data=urlencode(form).encode("utf-8"),
                extra_headers={
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "X-Requested-With": "XMLHttpRequest", "Referer": profile_url,
                },
            )
            chunk, next_cursor = raw, ""
            if raw.lstrip().startswith("{"):
                data = json.loads(raw)
                chunk = str(data.get("html") or data.get("content") or "")
                next_cursor = str(data.get("continue") or "").strip()
            page_reviews = parse_reviews(chunk)
            for review in page_reviews:
                reviews_by_id[review["id"]] = review
            if not next_cursor:
                _, _, next_cursor = extract_reviews_cursor(chunk)
            print(f"REVIEWS_DEBUG: batch={batch + 1}, parsed={len(page_reviews)}, total={len(reviews_by_id)}")
            if not next_cursor:
                break
            cursor = next_cursor
            batch += 1
        except Exception as exc:
            partial = True
            print(f"REVIEWS_DEBUG: batch error: {exc}")
            break

    if declared_reviews and len(reviews_by_id) < declared_reviews:
        partial = True
    print(f"REVIEWS_DEBUG: collected={len(reviews_by_id)}, declared={declared_reviews}, partial={partial}")
    return list(reviews_by_id.values()), rating, declared_reviews, partial


def is_closed_status(status: str) -> bool:
    s = status.lower()
    return any(k in s for k in ("закрыт", "closed", "выполнен", "completed", "подтвержд"))


def parse_orders_rows(chunk_html: str) -> list[dict]:
    """
    FunPay marks order state primarily with CSS classes on the outer
    <a class="tc-item ..."> element:
      warning -> refunded, info -> paid, otherwise -> closed.
    Do not infer the state from the visible label alone.
    """
    rows = re.findall(
        r'(<a\b(?=[^>]*\bclass=["\'][^"\']*\btc-item\b[^"\']*["\'])[^>]*>)(.*?)</a\s*>',
        chunk_html,
        flags=re.I | re.S,
    )
    orders: list[dict] = []
    for outer_tag, row in rows:
        # FunPay encodes state in CSS classes on the outer order link.
        class_m = re.search(r'class=["\']([^"\']*)["\']', outer_tag, flags=re.I)
        outer_classes = class_m.group(1).lower() if class_m else ""

        oid_m = re.search(r'class=["\'][^"\']*\btc-order\b[^"\']*["\'][^>]*>(.*?)</div>', row, flags=re.I | re.S)
        desc_m = re.search(r'class=["\'][^"\']*\border-desc\b[^"\']*["\'][^>]*>(.*?)</div>', row, flags=re.I | re.S)
        status_m = re.search(r'class=["\'][^"\']*\btc-status\b[^"\']*["\'][^>]*>(.*?)</div>', row, flags=re.I | re.S)
        price_m = re.search(r'class=["\'][^"\']*\btc-price\b[^"\']*["\'][^>]*>(.*?)</div>', row, flags=re.I | re.S)

        oid = clean_text(oid_m.group(1)) if oid_m else ""
        oid = oid.lstrip("#").strip()
        title = clean_text(desc_m.group(1)) if desc_m else "Заказ FunPay"
        status = clean_text(status_m.group(1)) if status_m else ""
        price = clean_text(price_m.group(1)) if price_m else ""

        if "warning" in outer_classes:
            state = "refunded"
            is_closed = False
        elif "info" in outer_classes:
            state = "paid"
            is_closed = False
        else:
            state = "closed"
            is_closed = True

        # A real order ID is the only safe deduplication key. Hashing title,
        # status and price can collapse distinct purchases into one order.
        if not oid:
            print("ORDERS_DEBUG: skipped row without order ID")
            continue

        orders.append({
            "id": oid,
            "title": title[:180],
            "status": status[:40] or state,
            "price": price[:30],
            "state": state,
            "isClosed": is_closed,
        })
    return orders


def extract_next_cursor(page_html: str) -> tuple[str, str, str]:
    cursor_val = ""
    for pattern in (
        r'name=["\']continue["\'][^>]*value=["\']([^"\']+)',
        r'value=["\']([^"\']+)["\'][^>]*name=["\']continue["\']',
        r'data-continue=["\']([^"\']+)',
        r'"continue"\s*:\s*"([^"]+)"',
    ):
        m = re.search(pattern, page_html, flags=re.I)
        if m and m.group(1).strip():
            cursor_val = html_lib.unescape(m.group(1)).strip()
            break

    csrf = ""
    csrf_m = re.search(r'data-app-data=["\']([^"\']+)["\']', page_html, flags=re.I)
    if csrf_m:
        app_raw = html_lib.unescape(csrf_m.group(1))
        cm = re.search(r'"csrf-token"\s*:\s*"([^"]+)"', app_raw)
        if cm:
            csrf = cm.group(1)
    return "continue", cursor_val, csrf


def fetch_all_orders(golden_key: str) -> tuple[list[dict], bool]:
    """Return all orders and a flag indicating that pagination was incomplete."""
    if not golden_key:
        print("ORDERS_DEBUG: no golden_key")
        return [], True

    orders_by_id: dict[str, dict] = {}
    first_html = http_request("https://funpay.com/orders/trade", golden_key)
    has_login = "auth/login" in first_html or (
        "Вход" in first_html[:4000] and "tc-item" not in first_html[:4000]
    )
    print(f"ORDERS_DEBUG: first page len={len(first_html)}, login={has_login}")
    if has_login:
        return [], True

    first_batch = parse_orders_rows(first_html)
    for order in first_batch:
        orders_by_id[order["id"]] = order

    _, cursor_val, csrf = extract_next_cursor(first_html)
    seen_cursors: set[str] = set()
    partial = False
    batch = 2

    while cursor_val:
        if batch > MAX_BATCHES or cursor_val in seen_cursors:
            partial = True
            print("ORDERS_DEBUG: pagination stopped (batch limit or repeated cursor)")
            break

        seen_cursors.add(cursor_val)
        wait = REQUEST_DELAY
        raw = ""
        success = False

        for attempt in range(4):
            time.sleep(wait)
            form = {"continue": cursor_val}
            if csrf:
                form["csrf_token"] = csrf
            try:
                raw = http_request(
                    "https://funpay.com/orders/trade",
                    golden_key,
                    method="POST",
                    data=urlencode(form).encode("utf-8"),
                    extra_headers={
                        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                        "X-Requested-With": "XMLHttpRequest",
                    },
                )
                success = True
                break
            except HTTPError as exc:
                print(f"ORDERS_DEBUG: batch {batch} attempt {attempt + 1}: HTTP {exc.code}")
                if exc.code in (428, 429):
                    wait = min(wait * 2.5, 90.0)
                    continue
                break
            except Exception as exc:
                print(f"ORDERS_DEBUG: batch {batch} error: {exc}")
                break

        if not success:
            partial = True
            break

        chunk_html = raw
        next_cursor = ""
        if raw.lstrip().startswith("{"):
            try:
                data = json.loads(raw)
                chunk_html = str(data.get("html") or data.get("content") or "")
                next_cursor = str(data.get("continue") or data.get("next") or "").strip()
                csrf = str(data.get("csrf-token") or csrf)
            except (TypeError, ValueError):
                partial = True
                break

        batch_orders = parse_orders_rows(chunk_html)
        if not batch_orders:
            # Empty response with no next cursor means normal end of history.
            if next_cursor:
                partial = True
            break

        before = len(orders_by_id)
        for order in batch_orders:
            orders_by_id[order["id"]] = order
        print(
            f"ORDERS_DEBUG: batch {batch} parsed={len(batch_orders)}, "
            f"added={len(orders_by_id) - before}, unique={len(orders_by_id)}"
        )

        if not next_cursor:
            _, next_cursor, next_csrf = extract_next_cursor(chunk_html)
            if next_csrf:
                csrf = next_csrf
        cursor_val = next_cursor
        batch += 1

    print(
        f"ORDERS_DEBUG: finished unique={len(orders_by_id)}, "
        f"closed={sum(1 for x in orders_by_id.values() if x['isClosed'])}, partial={partial}"
    )
    return list(orders_by_id.values()), partial


def merge_items(old_list: list[dict], new_list: list[dict], keys: tuple[str, ...]) -> list[dict]:
    merged: dict[str, dict] = {}
    for item in old_list:
        k = str(item.get("id") or make_hash("it", *(str(item.get(x, "")) for x in keys)))
        merged[k] = {**item, "id": k}
    for item in new_list:
        k = str(item.get("id") or make_hash("it", *(str(item.get(x, "")) for x in keys)))
        merged[k] = {**merged.get(k, {}), **item, "id": k}
    return list(merged.values())


def build_sales_stats(orders: list[dict], fallback_sold: list[dict]) -> tuple[list[dict], dict]:
    if not orders:
        return fallback_sold, {}

    by_title: dict[str, int] = {}
    by_status: dict[str, int] = {}
    buckets = {"Telegram Stars": 0, "Discord Boost": 0, "Прочие товары": 0}

    for o in orders:
        title = (o.get("title") or "Заказ FunPay").strip()
        status = (o.get("status") or "unknown").strip()
        by_title[title] = by_title.get(title, 0) + 1
        by_status[status] = by_status.get(status, 0) + 1

        low = title.lower()
        if any(k in low for k in ("star", "звёзд", "звезд", "tg stars", "telegram")):
            buckets["Telegram Stars"] += 1
        elif any(k in low for k in ("discord", "boost", "буст", "nitro", "нитро")):
            buckets["Discord Boost"] += 1
        else:
            buckets["Прочие товары"] += 1

    total = sum(buckets.values()) or 1
    sold_by_item = [
        {"title": k, "count": v, "share": f"{round(v * 100 / total)}%"}
        for k, v in buckets.items()
    ]
    top_items = [
        {"title": k, "count": v}
        for k, v in sorted(by_title.items(), key=lambda x: x[1], reverse=True)[:30]
    ]
    summary = {
        "totalCollectedOrders": len(orders),
        "byStatus": by_status,
        "topItems": top_items,
    }
    return sold_by_item, summary


def main() -> None:
    existing: dict = {}
    if os.path.exists(OUT_PATH):
        try:
            with open(OUT_PATH, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = {}

    old_reviews = existing.get("reviews", []) if isinstance(existing.get("reviews"), list) else []
    old_orders = existing.get("orders", []) if isinstance(existing.get("orders"), list) else []

    new_reviews, rating, declared_reviews, reviews_partial = fetch_reviews(PROFILE_ID, GOLDEN_KEY)
    reviews = merge_items(old_reviews, new_reviews, ("author", "date", "text")) if reviews_partial else new_reviews
    if reviews_partial and not reviews:
        reviews = old_reviews

    new_orders, orders_partial = fetch_all_orders(GOLDEN_KEY)
    orders = merge_items(old_orders, new_orders, ("title", "status", "price")) or old_orders

    # Counts and sales breakdown are calculated from this complete fresh scan,
    # never from accumulated old JSON data (which can preserve stale/duplicate rows).
    fresh_closed_orders = [o for o in new_orders if o.get("isClosed")]
    fresh_scoped_orders = fresh_closed_orders if ONLY_CLOSED else new_orders
    closed_orders = [o for o in orders if o.get("isClosed")]

    sold_by_item, sales_summary = build_sales_stats(
        fresh_scoped_orders if not orders_partial else [],
        existing.get("soldByItem", []),
    )

    reviews_count = len(reviews) if not reviews_partial else max(
        len(reviews), declared_reviews or 0, int(existing.get("reviewsCount") or 0)
    )

    # Only publish a new total when the entire order history was fetched.
    # Otherwise keep the previous verified total and mark the result partial.
    prev_orders_count = int(existing.get("ordersCount") or 0)
    orders_count = None if orders_partial else len(fresh_scoped_orders)

    payload = {
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "profileId": PROFILE_ID,
        "ordersCount": orders_count,
        "closedOrdersCount": len(closed_orders),
        "ordersCollected": len(orders),
        "ordersPartial": bool(orders_partial),
        "reviewsCount": reviews_count,
        "declaredReviewsCount": declared_reviews,
        "reviewsPartial": bool(reviews_partial),
        "rating": rating or existing.get("rating", "5.0"),
        "soldByItem": sold_by_item,
        "salesSummary": sales_summary or existing.get("salesSummary", {}),
        "reviews": reviews,
        "orders": orders,
    }

    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(
        f"Updated {OUT_PATH}: reviews={len(reviews)} (count={reviews_count}, partial={reviews_partial}), "
        f"closed_orders={len(closed_orders)}, orders_collected={len(orders)}, "
        f"orders_count={orders_count}, partial={orders_partial}"
    )


if __name__ == "__main__":
    main()
