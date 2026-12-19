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
MAX_PAGES = int(os.getenv("FUNPAY_MAX_PAGES", "100"))
REQUEST_DELAY = float(os.getenv("FUNPAY_REQUEST_DELAY", "1.2"))


def http_get(url: str, golden_key: str, method: str = "GET", data: bytes | None = None, extra_headers: dict | None = None) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/json,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
        "Referer": f"https://funpay.com/users/{PROFILE_ID}/",
    }
    if golden_key:
        headers["Cookie"] = f"golden_key={golden_key}"
    if extra_headers:
        headers.update(extra_headers)

    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=25) as resp:
        return resp.read().decode("utf-8", errors="replace")


def strip_tags(raw: str) -> str:
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", raw))
    return re.sub(r"\s+", " ", text).strip()


def make_id(prefix: str, *parts: str) -> str:
    payload = "|".join(p.strip() for p in parts if p)
    return f"{prefix}_{hashlib.sha1(payload.encode('utf-8')).hexdigest()[:16]}"


def parse_reviews_from_html(page_html: str) -> list[dict]:
    blocks = re.findall(
        r'<div[^>]*class="[^"]*review-item[^"]*"[^>]*>(.*?)(?=<div[^>]*class="[^"]*review-item[^"]*"|$)',
        page_html,
        flags=re.S,
    )
    items = []
    for block in blocks:
        text_m = re.search(r'class="review-item-text[^"]*"[^>]*>(.*?)</div>', block, flags=re.S)
        if not text_m:
            continue
        text = strip_tags(text_m.group(1))
        if not text:
            continue

        author_m = re.search(r'class="media-user-name[^"]*"[^>]*>(.*?)</', block, flags=re.S)
        author = strip_tags(author_m.group(1)) if author_m else "Покупатель FunPay"

        item_m = re.search(r'class="review-item-detail[^"]*"[^>]*>(.*?)</div>', block, flags=re.S)
        item_title = strip_tags(item_m.group(1)) if item_m else "Заказ FunPay"

        date_m = re.search(r'class="review-item-date[^"]*"[^>]*>(.*?)</div>', block, flags=re.S)
        date_str = strip_tags(date_m.group(1)) if date_m else "недавно"

        stars = 5
        rating_m = re.search(r'rating(\d)', block)
        if rating_m:
            stars = max(1, min(5, int(rating_m.group(1))))

        review_id_m = re.search(r'data-id="(\d+)"|id="review-(\d+)"', block)
        review_id = (review_id_m.group(1) or review_id_m.group(2)) if review_id_m else make_id("rev", author, date_str, text)

        items.append({
            "id": str(review_id),
            "author": author,
            "item": item_title[:160],
            "stars": stars,
            "date": date_str,
            "text": text[:600],
        })
    return items


def fetch_all_reviews(profile_id: str, golden_key: str) -> tuple[list[dict], str]:
    base_url = f"https://funpay.com/users/{profile_id}/"
    first_html = http_get(base_url, golden_key)

    rating_m = re.search(r"(\d\.\d)\s*/\s*5|rating[^>]*>(\d\.\d)", first_html, flags=re.I)
    rating = (rating_m.group(1) or rating_m.group(2) or "5.0") if rating_m else "5.0"

    collected: dict[str, dict] = {}
    for rev in parse_reviews_from_html(first_html):
        collected[rev["id"]] = rev

    # Пробуем добирать следующие страницы отзывов, если FunPay отдаёт пагинацию
    seen_hashes = {hashlib.md5(json.dumps(collected, sort_keys=True).encode()).hexdigest()}
    for page in range(2, MAX_PAGES + 1):
        time.sleep(REQUEST_DELAY)
        candidates = [
            f"{base_url}?page={page}",
            f"https://funpay.com/users/reviews?user_id={profile_id}&page={page}",
        ]
        page_reviews = []
        for url in candidates:
            try:
                raw = http_get(url, golden_key)
                if raw.lstrip().startswith("{"):
                    data = json.loads(raw)
                    html_chunk = data.get("html") or data.get("reviews") or ""
                    page_reviews = parse_reviews_from_html(str(html_chunk))
                else:
                    page_reviews = parse_reviews_from_html(raw)
                if page_reviews:
                    break
            except Exception:
                continue

        if not page_reviews:
            break

        before = len(collected)
        for rev in page_reviews:
            collected[rev["id"]] = rev

        h = hashlib.md5(json.dumps(collected, sort_keys=True).encode()).hexdigest()
        if len(collected) == before or h in seen_hashes:
            break
        seen_hashes.add(h)

    return list(collected.values()), rating


def fetch_orders_summary(golden_key: str) -> list[dict]:
    """Пытается получить подробный список продаж с аккаунта (требует валидный golden_key)."""
    if not golden_key:
        return []
    try:
        page_html = http_get("https://funpay.com/orders/trade", golden_key)
    except Exception:
        return []

    rows = re.findall(r'<a[^>]*class="[^"]*tc-item[^"]*"[^>]*>(.*?)</a>', page_html, flags=re.S)
    orders = []
    for row in rows:
        order_m = re.search(r'class="tc-order[^"]*"[^>]*>(.*?)</div>', row, flags=re.S)
        desc_m = re.search(r'class="order-desc[^"]*"[^>]*>(.*?)</div>', row, flags=re.S)
        status_m = re.search(r'class="tc-status[^"]*"[^>]*>(.*?)</div>', row, flags=re.S)
        price_m = re.search(r'class="tc-price[^"]*"[^>]*>(.*?)</div>', row, flags=re.S)

        order_id = strip_tags(order_m.group(1)) if order_m else ""
        desc = strip_tags(desc_m.group(1)) if desc_m else "Заказ FunPay"
        status = strip_tags(status_m.group(1)) if status_m else ""
        price = strip_tags(price_m.group(1)) if price_m else ""

        if not order_id and not desc:
            continue

        oid = order_id or make_id("ord", desc, status, price)
        orders.append({
            "id": oid,
            "title": desc[:180],
            "status": status[:40],
            "price": price[:30],
        })
    return orders


def merge_by_id(old_items: list[dict], new_items: list[dict], fallback_key_fields: tuple[str, ...]) -> list[dict]:
    merged: dict[str, dict] = {}
    for item in old_items:
        key = str(item.get("id") or make_id("item", *(str(item.get(f, "")) for f in fallback_key_fields)))
        merged[key] = {**item, "id": key}
    for item in new_items:
        key = str(item.get("id") or make_id("item", *(str(item.get(f, "")) for f in fallback_key_fields)))
        merged[key] = {**merged.get(key, {}), **item, "id": key}
    return list(merged.values())


def build_sold_by_item(orders: list[dict], existing_sold: list[dict]) -> list[dict]:
    if not orders:
        return existing_sold

    buckets = {"Telegram Stars": 0, "Discord Boost": 0, "Прочие товары": 0}
    for o in orders:
        title = (o.get("title") or "").lower()
        if "star" in title or "звёзд" in title or "звезд" in title:
            buckets["Telegram Stars"] += 1
        elif "discord" in title or "boost" in title or "буст" in title:
            buckets["Discord Boost"] += 1
        else:
            buckets["Прочие товары"] += 1

    total = sum(buckets.values()) or 1
    return [
        {"title": k, "count": v, "share": f"{round(v * 100 / total)}%"}
        for k, v in buckets.items()
    ]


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

    try:
        new_reviews, rating = fetch_all_reviews(PROFILE_ID, GOLDEN_KEY)
        reviews = merge_by_id(old_reviews, new_reviews, ("author", "date", "text"))

        new_orders = fetch_orders_summary(GOLDEN_KEY)
        orders = merge_by_id(old_orders, new_orders, ("title", "status", "price"))

        orders_count = max(len(orders), existing.get("ordersCount", 0))
        reviews_count = max(len(reviews), existing.get("reviewsCount", 0))
        sold_by_item = build_sold_by_item(orders, existing.get("soldByItem", []))

        payload = {
            "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "profileId": PROFILE_ID,
            "ordersCount": orders_count,
            "reviewsCount": reviews_count,
            "rating": rating or existing.get("rating", "5.0"),
            "soldByItem": sold_by_item,
            "reviews": reviews,
            "orders": orders,
        }
        with open(OUT_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        print(f"Updated {OUT_PATH}: {len(reviews)} reviews, {len(orders)} orders")
    except Exception as exc:
        print(f"Keep existing cache: {exc}")


if __name__ == "__main__":
    main()
