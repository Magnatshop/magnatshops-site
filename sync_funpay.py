import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


PROFILE_ID = os.getenv("FUNPAY_PROFILE_ID", "8106160").strip()
GOLDEN_KEY = os.getenv("FUNPAY_GOLDEN_KEY", "").strip()
OUT_PATH = Path(os.getenv("FUNPAY_OUT_PATH", "funpay-stats.json"))
PROXY_URL = os.getenv("FUNPAY_PROXY", "").strip()
MAX_BATCHES = int(os.getenv("FUNPAY_MAX_BATCHES", "500"))
REQUEST_DELAY = float(os.getenv("FUNPAY_REQUEST_DELAY", "2.5"))
ONLY_CLOSED_ORDERS = os.getenv("FUNPAY_ONLY_CLOSED_ORDERS", "1").strip() in ("1", "true", "yes")
MAX_ORDERS_CAP = int(os.getenv("FUNPAY_MAX_ORDERS_CAP", "0"))  # 0 = без искусственного потолка
MAX_REVIEWS_CAP = int(os.getenv("FUNPAY_MAX_REVIEWS_CAP", "0"))  # 0 = без искусственного потолка

BASE_URL = "https://funpay.com"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def build_opener() -> urllib.request.OpenerDirector:
    handlers = []
    if PROXY_URL:
        handlers.append(urllib.request.ProxyHandler({"http": PROXY_URL, "https": PROXY_URL}))
    return urllib.request.build_opener(*handlers)


OPENER = build_opener()


def http_request(
    url: str,
    method: str = "GET",
    data: dict | None = None,
    extra_headers: dict | None = None,
    retries: int = 4,
) -> tuple[int, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": f"{BASE_URL}/users/{PROFILE_ID}/",
        "X-Requested-With": "XMLHttpRequest",
    }
    if GOLDEN_KEY:
        headers["Cookie"] = f"golden_key={GOLDEN_KEY}"
    if extra_headers:
        headers.update(extra_headers)

    payload = None
    if data is not None:
        payload = urllib.parse.urlencode(data).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"

    last_status = 0
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with OPENER.open(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.getcode() or 200, raw
        except urllib.error.HTTPError as e:
            last_status = e.code
            body = e.read().decode("utf-8", errors="replace")
            if e.code in (428, 429, 500, 502, 503, 504) and attempt < retries:
                sleep_s = min(60.0, REQUEST_DELAY * (2 ** attempt))
                print(f"HTTP_RETRY: url={url} attempt={attempt} status={e.code} sleep={sleep_s:.1f}s")
                time.sleep(sleep_s)
                continue
            return e.code, body
        except Exception as e:
            last_status = 0
            if attempt < retries:
                sleep_s = min(60.0, REQUEST_DELAY * (2 ** attempt))
                print(f"NET_RETRY: url={url} attempt={attempt} err={e} sleep={sleep_s:.1f}s")
                time.sleep(sleep_s)
                continue
            print(f"NET_ERROR: url={url} err={e}")
            return last_status, ""
    return last_status, ""


def clean_text(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def load_existing_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"WARN: failed to read existing {path}: {e}")
        return {}


def parse_profile_page(page_html: str) -> dict:
    rating_match = re.search(r'class="rating-value[^"]*"[^>]*>([^<]+)<', page_html)
    rating = clean_text(rating_match.group(1)) if rating_match else "5.0"

    # Пытаемся вытащить счётчик отзывов/заказов из шапки профиля, если есть
    declared_reviews = None
    for pat in (
        r'reviews-count[^>]*>\s*(\d+)',
        r'Отзывы\s*<[^>]*>\s*(\d+)',
        r'data-total["\']?\s*[:=]\s*["\']?(\d+)',
    ):
        m = re.search(pat, page_html, re.IGNORECASE)
        if m:
            declared_reviews = int(m.group(1))
            break

    reviews = parse_reviews_chunk(page_html)
    cont_match = re.search(r'data-continuation=["\']([^"\']+)["\']', page_html)
    continuation = html.unescape(cont_match.group(1)) if cont_match else ""
    return {
        "rating": rating or "5.0",
        "declaredReviews": declared_reviews,
        "reviews": reviews,
        "continuation": continuation,
    }


def parse_reviews_chunk(chunk_html: str) -> list[dict]:
    items = []
    blocks = re.findall(r'<div[^>]*class="[^"]*review-item[^"]*"[^>]*>.*?</div>\s*</div>', chunk_html, re.S)
    if not blocks:
        blocks = re.findall(r'<div[^>]*class="[^"]*media-body[^"]*"[^>]*>.*?(?=<div[^>]*class="[^"]*media-body|$)', chunk_html, re.S)

    for idx, block in enumerate(blocks):
        author_m = re.search(r'class="[^"]*media-user-name[^"]*"[^>]*>(.*?)</a>', block, re.S)
        author = clean_text(author_m.group(1)) if author_m else "Покупатель"

        text_m = re.search(r'class="[^"]*review-item-text[^"]*"[^>]*>(.*?)</div>', block, re.S)
        if not text_m:
            text_m = re.search(r'<p[^>]*>(.*?)</p>', block, re.S)
        text = clean_text(text_m.group(1)) if text_m else ""

        item_m = re.search(r'class="[^"]*review-item-detail[^"]*"[^>]*>(.*?)</div>', block, re.S)
        item = clean_text(item_m.group(1)) if item_m else "Заказ FunPay"

        date_m = re.search(r'class="[^"]*review-item-date[^"]*"[^>]*>(.*?)</div>', block, re.S)
        date_str = clean_text(date_m.group(1)) if date_m else ""

        stars = 5
        star_m = re.search(r'rating-(\d)', block)
        if star_m:
            stars = max(1, min(5, int(star_m.group(1))))

        rid_m = re.search(r'data-id=["\']?(\d+)', block)
        rid = rid_m.group(1) if rid_m else f"{author}|{date_str}|{text[:40]}|{idx}"

        if text or item:
            items.append({
                "id": rid,
                "author": author or "Покупатель",
                "item": item or "Заказ FunPay",
                "stars": stars,
                "date": date_str,
                "text": text,
            })
    return items


def fetch_all_reviews(profile_html: str) -> tuple[list[dict], int | None, bool]:
    parsed = parse_profile_page(profile_html)
    declared = parsed["declaredReviews"]
    collected: dict[str, dict] = {}
    for r in parsed["reviews"]:
        collected[r["id"]] = r

    continuation = parsed["continuation"]
    partial = False
    batch = 1

    while continuation and batch < MAX_BATCHES:
        if MAX_REVIEWS_CAP and len(collected) >= MAX_REVIEWS_CAP:
            break
        batch += 1
        time.sleep(REQUEST_DELAY)
        url = f"{BASE_URL}/users/reviews/?user_id={PROFILE_ID}&continue={urllib.parse.quote(continuation)}"
        status, raw = http_request(url)
        if status != 200 or not raw.strip():
            print(f"REVIEWS_DEBUG: batch={batch} HTTP {status}")
            partial = True
            break

        chunk_html = raw
        next_cont = ""
        try:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                chunk_html = payload.get("html") or payload.get("content") or ""
                next_cont = str(payload.get("continuation") or payload.get("next") or "")
        except json.JSONDecodeError:
            m = re.search(r'data-continuation=["\']([^"\']+)["\']', raw)
            next_cont = html.unescape(m.group(1)) if m else ""

        rows = parse_reviews_chunk(chunk_html)
        before = len(collected)
        for r in rows:
            collected[r["id"]] = r
        added = len(collected) - before
        print(f"REVIEWS_DEBUG: batch={batch}, parsed={len(rows)}, added={added}, total={len(collected)}")

        if not next_cont or next_cont == continuation or (added == 0 and batch > 3):
            break
        continuation = next_cont

    if declared and len(collected) < declared:
        partial = True

    reviews_list = list(collected.values())
    if MAX_REVIEWS_CAP:
        reviews_list = reviews_list[:MAX_REVIEWS_CAP]
    return reviews_list, declared, partial


def parse_orders_html(page_html: str) -> tuple[list[dict], str, int | None]:
    total_found = None
    m_total = re.search(r'(?:Всего|Найдено)[^0-9]{0,20}(\d[\d\s]{1,8})', page_html, re.IGNORECASE)
    if m_total:
        digits = re.sub(r"\s+", "", m_total.group(1))
        if digits.isdigit():
            total_found = int(digits)

    orders = []
    rows = re.findall(r'<a[^>]*class="[^"]*tc-item[^"]*"[^>]*>.*?</a>', page_html, re.S)
    if not rows:
        rows = re.findall(r'<tr[^>]*class="[^"]*order-row[^"]*"[^>]*>.*?</tr>', page_html, re.S)

    for idx, row in enumerate(rows):
        oid_m = re.search(r'class="[^"]*tc-order[^"]*"[^>]*>([^<]+)<', row)
        oid = clean_text(oid_m.group(1)) if oid_m else f"row-{idx}"

        title_m = re.search(r'class="[^"]*order-desc[^"]*"[^>]*>(.*?)</div>', row, re.S)
        if not title_m:
            title_m = re.search(r'class="[^"]*tc-desc[^"]*"[^>]*>(.*?)</div>', row, re.S)
        title = clean_text(title_m.group(1)) if title_m else "Заказ FunPay"

        status_m = re.search(r'class="[^"]*tc-status[^"]*"[^>]*>(.*?)</div>', row, re.S)
        status_text = clean_text(status_m.group(1)) if status_m else ""
        is_closed = any(k in status_text.lower() for k in ("закрыт", "выполнен", "closed", "completed"))

        orders.append({
            "id": oid,
            "title": title,
            "status": status_text,
            "closed": is_closed,
        })

    cont_m = re.search(r'name=["\']continue["\'][^>]*value=["\']([^"\']*)["\']', page_html)
    if not cont_m:
        cont_m = re.search(r'data-continuation=["\']([^"\']*)["\']', page_html)
    continuation = html.unescape(cont_m.group(1)) if cont_m else ""
    return orders, continuation, total_found


def fetch_all_orders() -> tuple[list[dict], int, int | None, bool]:
    if not GOLDEN_KEY:
        print("ORDERS_DEBUG: no FUNPAY_GOLDEN_KEY, skipping trade history")
        return [], 0, None, True

    status, first_html = http_request(f"{BASE_URL}/orders/trade/")
    logged_in = ("golden_key" not in first_html.lower()) and ("orders" in first_html.lower() or "tc-item" in first_html.lower())
    print(f"ORDERS_DEBUG: first page status={status} len={len(first_html)}, login={logged_in}")
    if status != 200 or not first_html:
        return [], 0, None, True

    collected: dict[str, dict] = {}
    orders, continuation, declared_total = parse_orders_html(first_html)
    for o in orders:
        collected[o["id"]] = o

    partial = False
    batch = 1

    while continuation and batch < MAX_BATCHES:
        if MAX_ORDERS_CAP and len(collected) >= MAX_ORDERS_CAP:
            break
        batch += 1
        time.sleep(REQUEST_DELAY)
        url = f"{BASE_URL}/orders/trade/?continue={urllib.parse.quote(continuation)}"
        st, raw = http_request(url)
        if st != 200 or not raw.strip():
            print(f"ORDERS_DEBUG: batch {batch} HTTP {st}")
            partial = True
            break

        chunk_html = raw
        next_cont = ""
        try:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                chunk_html = payload.get("html") or payload.get("content") or ""
                next_cont = str(payload.get("continuation") or "")
        except json.JSONDecodeError:
            pass

        chunk_orders, parsed_cont, _ = parse_orders_html(chunk_html)
        if parsed_cont:
            next_cont = parsed_cont

        before = len(collected)
        for o in chunk_orders:
            collected[o["id"]] = o
        added = len(collected) - before
        print(f"ORDERS_DEBUG: batch={batch}, parsed={len(chunk_orders)}, added={added}, unique={len(collected)}")

        if not next_cont or next_cont == continuation or (added == 0 and batch > 3):
            break
        continuation = next_cont

    all_orders = list(collected.values())
    if ONLY_CLOSED_ORDERS:
        closed_orders = [o for o in all_orders if o.get("closed")]
        orders_for_stats = closed_orders if closed_orders else all_orders
    else:
        orders_for_stats = all_orders

    closed_count = sum(1 for o in all_orders if o.get("closed"))
    if declared_total and len(all_orders) < declared_total:
        partial = True

    print(f"ORDERS_DEBUG: finished unique={len(all_orders)}, closed={closed_count}, partial={partial}")
    return orders_for_stats, closed_count, declared_total, partial


def merge_by_id(old_items: list[dict], new_items: list[dict]) -> list[dict]:
    merged: dict[str, dict] = {}
    for idx, item in enumerate(old_items or []):
        key = str(item.get("id") or f"old-{idx}")
        merged[key] = item
    for idx, item in enumerate(new_items or []):
        key = str(item.get("id") or f"new-{idx}")
        merged[key] = item
    return list(merged.values())


def build_sales_stats(
    orders: list[dict],
    reviews: list[dict],
    fallback_sold: list[dict],
    orders_partial: bool,
) -> tuple[list[dict], dict]:
    source = orders if (orders and not orders_partial) else (reviews or orders)
    if not source:
        return fallback_sold, {"source": "cache", "totalAnalyzed": 0, "topItems": []}

    buckets = {"Telegram Stars": 0, "Discord Boost": 0, "Прочие товары": 0}
    by_title: dict[str, int] = {}

    for row in source:
        title = (row.get("title") or row.get("item") or "Заказ FunPay").strip()
        by_title[title] = by_title.get(title, 0) + 1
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
    summary = {
        "source": "orders" if (orders and not orders_partial) else "reviews_fallback",
        "totalAnalyzed": len(source),
        "topItems": [
            {"title": k, "count": v}
            for k, v in sorted(by_title.items(), key=lambda x: x[1], reverse=True)[:40]
        ],
    }
    return sold_by_item, summary


def main() -> None:
    existing = load_existing_json(OUT_PATH)

    status, profile_html = http_request(f"{BASE_URL}/users/{PROFILE_ID}/")
    if status != 200 or not profile_html:
        raise RuntimeError(f"Failed to fetch profile #{PROFILE_ID}: HTTP {status}")

    new_reviews, declared_reviews, reviews_partial = fetch_all_reviews(profile_html)
    merged_reviews = merge_by_id(existing.get("reviews") or [], new_reviews)

    new_orders, closed_orders_count, declared_orders, orders_partial = fetch_all_orders()
    merged_orders = merge_by_id(existing.get("orders") or [], new_orders)

    profile_parsed = parse_profile_page(profile_html)
    rating = profile_parsed["rating"] or existing.get("rating") or "5.0"

    prev_reviews_count = int(existing.get("reviewsCount") or 0)
    reviews_count = max(
        declared_reviews or 0,
        len(merged_reviews),
        prev_reviews_count,
    )

    prev_orders_count = int(existing.get("ordersCount") or 0)
    orders_count = max(
        declared_orders or 0,
        len(merged_orders),
        reviews_count,
        prev_orders_count,
    )

    effective_closed = max(closed_orders_count, int(existing.get("closedOrdersCount") or 0))
    effective_orders_partial = bool(orders_partial and len(merged_orders) < (declared_orders or orders_count))
    effective_reviews_partial = bool(reviews_partial and len(merged_reviews) < (declared_reviews or reviews_count))

    sold_by_item, sales_summary = build_sales_stats(
        orders=merged_orders,
        reviews=merged_reviews,
        fallback_sold=existing.get("soldByItem") or [],
        orders_partial=effective_orders_partial,
    )

    out_data = {
        "profileId": PROFILE_ID,
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "rating": rating,
        "ordersCount": orders_count,
        "closedOrdersCount": effective_closed,
        "ordersCollected": len(merged_orders),
        "reviewsCount": reviews_count,
        "ordersPartial": effective_orders_partial,
        "reviewsPartial": effective_reviews_partial,
        "soldByItem": sold_by_item,
        "salesSummary": sales_summary,
        "orders": merged_orders,
        "reviews": merged_reviews,
    }

    OUT_PATH.write_text(json.dumps(out_data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"Updated {OUT_PATH}: reviews={len(merged_reviews)} (count={reviews_count}, partial={effective_reviews_partial}), "
        f"closed_orders={effective_closed}, orders_collected={len(merged_orders)}, orders_count={orders_count}, "
        f"partial={effective_orders_partial}"
    )


if __name__ == "__main__":
    main()
