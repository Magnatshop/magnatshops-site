import hashlib
import html as html_lib
import json
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen

PROFILE_ID = os.getenv("FUNPAY_PROFILE_ID", "8106160")
GOLDEN_KEY = os.getenv("FUNPAY_GOLDEN_KEY", "").strip()
OUT_PATH = os.getenv("FUNPAY_OUT_PATH", "funpay-stats.json")
MAX_BATCHES = int(os.getenv("FUNPAY_MAX_BATCHES", "300"))
REQUEST_DELAY = float(os.getenv("FUNPAY_REQUEST_DELAY", "1.0"))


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
        "Referer": f"https://funpay.com/users/{PROFILE_ID}/",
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
    """Достаёт блоки <div ... class='...class_substr...'> с учётом вложенных <div>."""
    blocks: list[str] = []
    pattern = re.compile(rf'<div\b[^>]*class="[^"]*{re.escape(class_substr)}[^"]*"[^>]*>', re.I)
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
        raw_r = rating_m.group(1) or rating_m.group(2) or "5.0"
        rating = raw_r.replace(",", ".")

    declared_reviews: int | None = None
    for pat in (
        r'class="[^"]*reviews-count[^"]*"[^>]*>\s*(\d[\d\s]*)',
        r"(\d[\d\s]*)\s*(?:отзыв(?:а|ов)?|reviews?)\b",
    ):
        m = re.search(pat, page_html, flags=re.I)
        if m:
            digits = re.sub(r"\D", "", m.group(1))
            if digits:
                val = int(digits)
                if val >= 10:
                    declared_reviews = val
                    break
    return rating, declared_reviews


def parse_reviews(page_html: str) -> list[dict]:
    blocks = extract_balanced_divs(page_html, "review-item")
    if not blocks:
        blocks = re.findall(
            r'<div[^>]*class="[^"]*review-item[^"]*"[^>]*>(.*?)(?=<div[^>]*class="[^"]*review-item[^"]*"|$)',
            page_html,
            flags=re.S,
        )

    result: list[dict] = []
    for block in blocks:
        text_m = re.search(r'class="[^"]*review-item-text[^"]*"[^>]*>(.*)', block, flags=re.S)
        text = clean_text(text_m.group(1)) if text_m else ""

        author_m = re.search(r'class="[^"]*media-user-name[^"]*"[^>]*>(.*?)</', block, flags=re.S)
        author = clean_text(author_m.group(1)) if author_m else "Покупатель FunPay"

        item_m = re.search(r'class="[^"]*review-item-detail[^"]*"[^>]*>(.*?)</', block, flags=re.S)
        item = clean_text(item_m.group(1)) if item_m else "Заказ FunPay"

        date_m = re.search(r'class="[^"]*review-item-date[^"]*"[^>]*>(.*?)</', block, flags=re.S)
        date = clean_text(date_m.group(1)) if date_m else "недавно"

        if not text and not item:
            continue

        stars = 5
        stars_m = re.search(r"rating(\d)", block)
        if stars_m:
            stars = max(1, min(5, int(stars_m.group(1))))

        rid_m = re.search(r'(?:data-id|data-review-id)="(\d+)"|id="review-(\d+)"', block)
        rid = (
            (rid_m.group(1) or rid_m.group(2))
            if rid_m
            else make_hash("rev", author, date, item, text)
        )

        result.append(
            {
                "id": str(rid),
                "author": author,
                "item": item[:180],
                "stars": stars,
                "date": date,
                "text": (text or item)[:600],
            }
        )
    return result


def extract_reviews_cursor(html_chunk: str) -> str:
    for pat in (
        r'data-next-page="([^"]+)"',
        r'data-offset="([^"]+)"',
        r'name="offset"[^>]*value="([^"]+)"',
        r'"nextPage"\s*:\s*"?([^",}]+)"?',
    ):
        m = re.search(pat, html_chunk, flags=re.I)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return ""


def fetch_reviews(profile_id: str, golden_key: str) -> tuple[list[dict], str, int | None]:
    base_url = f"https://funpay.com/users/{profile_id}/"
    page_html = http_request(base_url, golden_key)
    rating, declared_reviews = extract_profile_counters(page_html)

    reviews_by_id: dict[str, dict] = {}
    for r in parse_reviews(page_html):
        reviews_by_id[r["id"]] = r
    print(f"REVIEWS_DEBUG: page 1 parsed={len(reviews_by_id)}, declared={declared_reviews}, rating={rating}")

    seen_cursors: set[str] = set()
    cursor = extract_reviews_cursor(page_html)
    empty_streak = 0

    # 1) Пробуем добирать через курсор/AJAX, если есть
    for batch in range(2, MAX_BATCHES + 1):
        if not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
        time.sleep(REQUEST_DELAY)
        candidates = (
            f"https://funpay.com/users/reviews?user_id={profile_id}&offset={cursor}",
            f"https://funpay.com/users/reviews?user_id={profile_id}&page={cursor}",
        )
        chunk_reviews: list[dict] = []
        next_cursor = ""
        for url in candidates:
            try:
                raw = http_request(url, golden_key, extra_headers={"X-Requested-With": "XMLHttpRequest"})
                if raw.lstrip().startswith("{"):
                    data = json.loads(raw)
                    chunk = str(data.get("html") or data.get("reviews") or "")
                    next_cursor = str(data.get("next") or data.get("offset") or "").strip()
                    chunk_reviews = parse_reviews(chunk)
                else:
                    next_cursor = extract_reviews_cursor(raw)
                    chunk_reviews = parse_reviews(raw)
                if chunk_reviews:
                    break
            except Exception:
                continue
        if not chunk_reviews:
            break
        before = len(reviews_by_id)
        for r in chunk_reviews:
            reviews_by_id[r["id"]] = r
        added = len(reviews_by_id) - before
        print(f"REVIEWS_DEBUG: cursor batch {batch} added={added}, total={len(reviews_by_id)}")
        if added == 0:
            empty_streak += 1
            if empty_streak >= 2:
                break
        else:
            empty_streak = 0
        cursor = next_cursor

    # 2) Запасной проход по ?page=N, если по курсору не добрали до заявленного числа
    if declared_reviews is None or len(reviews_by_id) < declared_reviews:
        empty_streak = 0
        for page in range(2, MAX_BATCHES + 1):
            time.sleep(REQUEST_DELAY)
            page_reviews: list[dict] = []
            for url in (
                f"{base_url}?page={page}",
                f"https://funpay.com/users/reviews?user_id={profile_id}&page={page}",
            ):
                try:
                    raw = http_request(url, golden_key)
                    if raw.lstrip().startswith("{"):
                        data = json.loads(raw)
                        chunk = str(data.get("html") or data.get("reviews") or "")
                        page_reviews = parse_reviews(chunk)
                    else:
                        page_reviews = parse_reviews(raw)
                    if page_reviews:
                        break
                except Exception:
                    continue
            if not page_reviews:
                empty_streak += 1
                if empty_streak >= 2:
                    break
                continue

            before = len(reviews_by_id)
            for r in page_reviews:
                reviews_by_id[r["id"]] = r
            added = len(reviews_by_id) - before
            print(f"REVIEWS_DEBUG: page {page} added={added}, total={len(reviews_by_id)}")
            if added == 0:
                empty_streak += 1
                if empty_streak >= 2:
                    break
            else:
                empty_streak = 0

    return list(reviews_by_id.values()), rating, declared_reviews


def parse_orders_rows(chunk_html: str) -> list[dict]:
    rows = re.findall(r'<a[^>]*class="[^"]*tc-item[^"]*"[^>]*>(.*?)</a>', chunk_html, flags=re.S)
    orders: list[dict] = []
    for row in rows:
        oid_m = re.search(r'class="[^"]*tc-order[^"]*"[^>]*>(.*?)</div>', row, flags=re.S)
        desc_m = re.search(r'class="[^"]*order-desc[^"]*"[^>]*>(.*?)</div>', row, flags=re.S)
        status_m = re.search(r'class="[^"]*tc-status[^"]*"[^>]*>(.*?)</div>', row, flags=re.S)
        price_m = re.search(r'class="[^"]*tc-price[^"]*"[^>]*>(.*?)</div>', row, flags=re.S)

        oid = clean_text(oid_m.group(1)) if oid_m else ""
        title = clean_text(desc_m.group(1)) if desc_m else "Заказ FunPay"
        status = clean_text(status_m.group(1)) if status_m else ""
        price = clean_text(price_m.group(1)) if price_m else ""
        key = oid or make_hash("ord", title, status, price)

        orders.append(
            {
                "id": key,
                "title": title[:180],
                "status": status[:40],
                "price": price[:30],
            }
        )
    return orders


def extract_next_cursor(page_html: str) -> tuple[str, str, str]:
    cursor_key = "continue"
    cursor_val = ""
    for pattern in (
        r'name="continue"[^>]*value="([^"]+)"',
        r'data-continue="([^"]+)"',
        r'"continue"\s*:\s*"([^"]+)"',
    ):
        m = re.search(pattern, page_html)
        if m and m.group(1).strip():
            cursor_val = m.group(1).strip()
            break

    csrf = ""
    csrf_m = re.search(r'data-app-data="([^"]+)"', page_html)
    if csrf_m:
        app_raw = html_lib.unescape(csrf_m.group(1))
        cm = re.search(r'"csrf-token"\s*:\s*"([^"]+)"', app_raw)
        if cm:
            csrf = cm.group(1)
    return cursor_key, cursor_val, csrf


def fetch_all_orders(golden_key: str) -> list[dict]:
    if not golden_key:
        print("ORDERS_DEBUG: no golden_key")
        return []

    orders_by_id: dict[str, dict] = {}
    first_html = http_request("https://funpay.com/orders/trade", golden_key)
    has_login = "auth/login" in first_html or "Вход" in first_html[:4000]
    print(f"ORDERS_DEBUG: batch 1 len={len(first_html)}, has_login_form={has_login}")
    if has_login:
        return []

    first_batch = parse_orders_rows(first_html)
    for o in first_batch:
        orders_by_id[o["id"]] = o
    print(f"ORDERS_DEBUG: batch 1 parsed={len(first_batch)}, total_unique={len(orders_by_id)}")

    cursor_key, cursor_val, csrf = extract_next_cursor(first_html)
    seen_cursors: set[str] = set()
    used_post = False
    empty_streak = 0

    batch = 2
    while batch <= MAX_BATCHES and cursor_val and cursor_val not in seen_cursors:
        seen_cursors.add(cursor_val)
        used_post = True
        time.sleep(REQUEST_DELAY)
        form = {cursor_key or "continue": cursor_val}
        if csrf:
            form["csrf_token"] = csrf
        payload = urlencode(form).encode("utf-8")
        try:
            raw = http_request(
                "https://funpay.com/orders/trade",
                golden_key,
                method="POST",
                data=payload,
                extra_headers={
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "X-Requested-With": "XMLHttpRequest",
                },
            )
        except Exception as exc:
            print(f"ORDERS_DEBUG: post batch {batch} error: {exc}")
            break

        chunk_html = raw
        next_cursor = ""
        if raw.lstrip().startswith("{"):
            try:
                data = json.loads(raw)
                chunk_html = str(data.get("html") or data.get("content") or "")
                next_cursor = str(data.get("continue") or data.get("next") or "").strip()
            except Exception:
                chunk_html = raw

        batch_orders = parse_orders_rows(chunk_html)
        if not batch_orders:
            break

        before = len(orders_by_id)
        for o in batch_orders:
            orders_by_id[o["id"]] = o
        added = len(orders_by_id) - before
        print(f"ORDERS_DEBUG: batch {batch} parsed={len(batch_orders)}, added={added}, total_unique={len(orders_by_id)}")

        if added == 0:
            empty_streak += 1
            if empty_streak >= 2:
                break
        else:
            empty_streak = 0

        if not next_cursor:
            _, next_cursor, next_csrf = extract_next_cursor(chunk_html)
            if next_csrf:
                csrf = next_csrf
        cursor_val = next_cursor
        batch += 1

    if not used_post and len(orders_by_id) >= 50:
        empty_streak = 0
        for page in range(2, MAX_BATCHES + 1):
            time.sleep(REQUEST_DELAY)
            try:
                raw = http_request(f"https://funpay.com/orders/trade?page={page}", golden_key)
            except Exception:
                break
            batch_orders = parse_orders_rows(raw)
            if not batch_orders:
                break
            before = len(orders_by_id)
            for o in batch_orders:
                orders_by_id[o["id"]] = o
            added = len(orders_by_id) - before
            print(f"ORDERS_DEBUG: page {page} parsed={len(batch_orders)}, added={added}, total_unique={len(orders_by_id)}")
            if added == 0:
                empty_streak += 1
                if empty_streak >= 2:
                    break
            else:
                empty_streak = 0

    return list(orders_by_id.values())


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

    new_reviews, rating, declared_reviews = fetch_reviews(PROFILE_ID, GOLDEN_KEY)
    reviews = merge_items(old_reviews, new_reviews, ("author", "date", "text"))

    new_orders = fetch_all_orders(GOLDEN_KEY)
    orders = merge_items(old_orders, new_orders, ("title", "status", "price"))

    # Не затираем историю, если FunPay отдал пустой ответ из-за антибота/куки
    if not reviews and old_reviews:
        reviews = old_reviews
    if not orders and old_orders:
        orders = old_orders

    sold_by_item, sales_summary = build_sales_stats(orders, existing.get("soldByItem", []))

    reviews_count = max(
        len(reviews),
        declared_reviews or 0,
        int(existing.get("reviewsCount") or 0) if not new_reviews else len(reviews),
    )
    orders_count = max(
        len(orders),
        int(existing.get("ordersCount") or 0) if not new_orders else len(orders),
    )

    payload = {
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "profileId": PROFILE_ID,
        "ordersCount": orders_count,
        "reviewsCount": reviews_count,
        "declaredReviewsCount": declared_reviews,
        "rating": rating or existing.get("rating", "5.0"),
        "soldByItem": sold_by_item,
        "salesSummary": sales_summary or existing.get("salesSummary", {}),
        "reviews": reviews,
        "orders": orders,
    }

    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(f"Updated {OUT_PATH}: {len(reviews)} reviews (count={reviews_count}), {len(orders)} orders (count={orders_count})")


if __name__ == "__main__":
    main()
