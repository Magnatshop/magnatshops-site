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
MAX_BATCHES = int(os.getenv("FUNPAY_MAX_BATCHES", "200"))
REQUEST_DELAY = float(os.getenv("FUNPAY_REQUEST_DELAY", "1.0"))


def http_request(
    url: str,
    golden_key: str,
    method: str = "GET",
    data: bytes | None = None,
    extra_headers: dict | None = None,
) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/json,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
        "Referer": "https://funpay.com/orders/trade",
    }
    if golden_key:
        headers["Cookie"] = f"golden_key={golden_key}"
    if extra_headers:
        headers.update(extra_headers)

    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=25) as resp:
        return resp.read().decode("utf-8", errors="replace")


def clean_text(raw: str) -> str:
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", raw))
    return re.sub(r"\s+", " ", text).strip()


def make_hash(prefix: str, *parts: str) -> str:
    raw = "|".join(p.strip() for p in parts if p)
    return f"{prefix}_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:16]}"


def parse_reviews(page_html: str) -> list[dict]:
    blocks = re.findall(
        r'<div[^>]*class="[^"]*review-item[^"]*"[^>]*>(.*?)(?=<div[^>]*class="[^"]*review-item[^"]*"|$)',
        page_html,
        flags=re.S,
    )
    result = []
    for block in blocks:
        text_m = re.search(r'class="review-item-text[^"]*"[^>]*>(.*?)</div>', block, flags=re.S)
        if not text_m:
            continue
        text = clean_text(text_m.group(1))
        if not text:
            continue

        author_m = re.search(r'class="media-user-name[^"]*"[^>]*>(.*?)</', block, flags=re.S)
        author = clean_text(author_m.group(1)) if author_m else "Покупатель FunPay"

        item_m = re.search(r'class="review-item-detail[^"]*"[^>]*>(.*?)</div>', block, flags=re.S)
        item = clean_text(item_m.group(1)) if item_m else "Заказ FunPay"

        date_m = re.search(r'class="review-item-date[^"]*"[^>]*>(.*?)</div>', block, flags=re.S)
        date = clean_text(date_m.group(1)) if date_m else "недавно"

        stars = 5
        stars_m = re.search(r'rating(\d)', block)
        if stars_m:
            stars = max(1, min(5, int(stars_m.group(1))))

        rid_m = re.search(r'data-id="(\d+)"|id="review-(\d+)"', block)
        rid = (rid_m.group(1) or rid_m.group(2)) if rid_m else make_hash("rev", author, date, text)

        result.append({
            "id": str(rid),
            "author": author,
            "item": item[:160],
            "stars": stars,
            "date": date,
            "text": text[:600],
        })
    return result


def fetch_reviews(profile_id: str, golden_key: str) -> tuple[list[dict], str]:
    base_url = f"https://funpay.com/users/{profile_id}/"
    page_html = http_request(base_url, golden_key)

    rating = "5.0"
    rating_m = re.search(r"(\d\.\d)\s*/\s*5|rating[^>]*>(\d\.\d)", page_html, flags=re.I)
    if rating_m:
        rating = rating_m.group(1) or rating_m.group(2) or "5.0"

    reviews_by_id: dict[str, dict] = {}
    for r in parse_reviews(page_html):
        reviews_by_id[r["id"]] = r

    for page in range(2, MAX_BATCHES + 1):
        time.sleep(REQUEST_DELAY)
        page_reviews = []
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
            break
        before = len(reviews_by_id)
        for r in page_reviews:
            reviews_by_id[r["id"]] = r
        if len(reviews_by_id) == before:
            break

    return list(reviews_by_id.values()), rating


def parse_orders_rows(chunk_html: str) -> list[dict]:
    rows = re.findall(r'<a[^>]*class="[^"]*tc-item[^"]*"[^>]*>(.*?)</a>', chunk_html, flags=re.S)
    orders = []
    for row in rows:
        oid_m = re.search(r'class="tc-order[^"]*"[^>]*>(.*?)</div>', row, flags=re.S)
        desc_m = re.search(r'class="order-desc[^"]*"[^>]*>(.*?)</div>', row, flags=re.S)
        status_m = re.search(r'class="tc-status[^"]*"[^>]*>(.*?)</div>', row, flags=re.S)
        price_m = re.search(r'class="tc-price[^"]*"[^>]*>(.*?)</div>', row, flags=re.S)

        oid = clean_text(oid_m.group(1)) if oid_m else ""
        title = clean_text(desc_m.group(1)) if desc_m else "Заказ FunPay"
        status = clean_text(status_m.group(1)) if status_m else ""
        price = clean_text(price_m.group(1)) if price_m else ""
        key = oid or make_hash("ord", title, status, price)

        orders.append({
            "id": key,
            "title": title[:180],
            "status": status[:40],
            "price": price[:30],
        })
    return orders


def extract_next_cursor(page_html: str) -> tuple[str, str]:
    """Ищет курсор следующей пачки заказов (например data-continue / continue / offset)."""
    for pattern in (
        r'name="continue"[^>]*value="([^"]+)"',
        r'data-continue="([^"]+)"',
        r'"continue"\s*:\s*"([^"]+)"',
    ):
        m = re.search(pattern, page_html)
        if m and m.group(1).strip():
            return "continue", m.group(1).strip()

    csrf_m = re.search(r'data-app-data="([^"]+)"', page_html)
    csrf = ""
    if csrf_m:
        app_raw = html_lib.unescape(csrf_m.group(1))
        cm = re.search(r'"csrf-token"\s*:\s*"([^"]+)"', app_raw)
        if cm:
            csrf = cm.group(1)
    return "", csrf


def fetch_all_orders(golden_key: str) -> list[dict]:
    if not golden_key:
        print("ORDERS_DEBUG: no golden_key")
        return []

    orders_by_id: dict[str, dict] = {}
    first_html = http_request("https://funpay.com/orders/trade", golden_key)
    has_login = "auth/login" in first_html or "Вход" in first_html[:4000]
    print(f"ORDERS_DEBUG: batch 1 len={len(first_html)}, has_login_form={has_login}")

    first_batch = parse_orders_rows(first_html)
    for o in first_batch:
        orders_by_id[o["id"]] = o
    print(f"ORDERS_DEBUG: batch 1 parsed={len(first_batch)}, total_unique={len(orders_by_id)}")

    cursor_key, cursor_val = extract_next_cursor(first_html)
    seen_cursors = set()

    # Пробуем добирать пачки по курсору через POST /orders/trade (если FunPay отдаёт следующую пачку)
    batch = 2
    while batch <= MAX_BATCHES and cursor_val and cursor_val not in seen_cursors:
        seen_cursors.add(cursor_val)
        time.sleep(REQUEST_DELAY)
        payload = urlencode({cursor_key or "continue": cursor_val}).encode("utf-8")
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
        print(f"ORDERS_DEBUG: batch {batch} parsed={len(batch_orders)}, total_unique={len(orders_by_id)}")

        if len(orders_by_id) == before:
            break
        if not next_cursor:
            _, next_cursor = extract_next_cursor(chunk_html)
        cursor_val = next_cursor
        batch += 1

    # Запасной проход по ?page=N, если курсор не использовался и первая пачка была полной (100 штук)
    if len(orders_by_id) >= 100 and batch == 2:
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
            print(f"ORDERS_DEBUG: page {page} parsed={len(batch_orders)}, total_unique={len(orders_by_id)}")
            if len(orders_by_id) == before:
                break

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
        if "star" in low or "звёзд" in low or "звезд" in low:
            buckets["Telegram Stars"] += 1
        elif "discord" in low or "boost" in low or "буст" in low:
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
    existing = {}
    if os.path.exists(OUT_PATH):
        try:
            with open(OUT_PATH, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = {}

    old_reviews = existing.get("reviews", []) if isinstance(existing.get("reviews"), list) else []
    old_orders = existing.get("orders", []) if isinstance(existing.get("orders"), list) else []

    new_reviews, rating = fetch_reviews(PROFILE_ID, GOLDEN_KEY)
    reviews = merge_items(old_reviews, new_reviews, ("author", "date", "text"))

    new_orders = fetch_all_orders(GOLDEN_KEY)
    orders = merge_items(old_orders, new_orders, ("title", "status", "price"))

    sold_by_item, sales_summary = build_sales_stats(orders, existing.get("soldByItem", []))

    payload = {
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "profileId": PROFILE_ID,
        "ordersCount": len(orders) if orders else existing.get("ordersCount", 0),
        "reviewsCount": len(reviews) if reviews else existing.get("reviewsCount", 0),
        "rating": rating or existing.get("rating", "5.0"),
        "soldByItem": sold_by_item,
        "salesSummary": sales_summary or existing.get("salesSummary", {}),
        "reviews": reviews,
        "orders": orders,
    }

    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(f"Updated {OUT_PATH}: {len(reviews)} reviews, {len(orders)} orders")


if __name__ == "__main__":
    main()
