import hashlib
import html as html_lib
import json
import os
import re
import time
from datetime import datetime, timezone
from urllib.request import Request, urlopen

PROFILE_ID = os.getenv("FUNPAY_PROFILE_ID", "8106160")
GOLDEN_KEY = os.getenv("FUNPAY_GOLDEN_KEY", "").strip()
OUT_PATH = os.getenv("FUNPAY_OUT_PATH", "funpay-stats.json")
MAX_PAGES = int(os.getenv("FUNPAY_MAX_PAGES", "100"))
REQUEST_DELAY = float(os.getenv("FUNPAY_REQUEST_DELAY", "1.0"))


def http_get(url: str, golden_key: str) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
        "Referer": f"https://funpay.com/users/{PROFILE_ID}/",
    }
    if golden_key:
        headers["Cookie"] = f"golden_key={golden_key}"
    req = Request(url, headers=headers)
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
    html = http_get(base_url, golden_key)

    rating = "5.0"
    rating_m = re.search(r"(\d\.\d)\s*/\s*5|rating[^>]*>(\d\.\d)", html, flags=re.I)
    if rating_m:
        rating = rating_m.group(1) or rating_m.group(2) or "5.0"

    reviews_by_id: dict[str, dict] = {}
    for r in parse_reviews(html):
        reviews_by_id[r["id"]] = r

    for page in range(2, MAX_PAGES + 1):
        time.sleep(REQUEST_DELAY)
        page_reviews = []
        for url in (f"{base_url}?page={page}", f"https://funpay.com/users/reviews?user_id={profile_id}&page={page}"):
            try:
                raw = http_get(url, golden_key)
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


def fetch_orders(golden_key: str) -> list[dict]:
    if not golden_key:
        print("ORDERS_DEBUG: no golden_key")
        return []

    orders_by_id: dict[str, dict] = {}
    for page in range(1, MAX_PAGES + 1):
        url = "https://funpay.com/orders/trade" if page == 1 else f"https://funpay.com/orders/trade?page={page}"
        try:
            raw = http_get(url, golden_key)
        except Exception as exc:
            print(f"ORDERS_DEBUG: page {page} error: {exc}")
            break

        if page == 1:
            print(f"ORDERS_DEBUG: len={len(raw)}, has_login_form={('auth/login' in raw or 'Вход' in raw[:4000])}")

        rows = re.findall(r'<a[^>]*class="[^"]*tc-item[^"]*"[^>]*>(.*?)</a>', raw, flags=re.S)
        if not rows:
            break

        before = len(orders_by_id)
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

            orders_by_id[key] = {
                "id": key,
                "title": title[:180],
                "status": status[:40],
                "price": price[:30],
            }

        if len(orders_by_id) == before:
            break
        time.sleep(REQUEST_DELAY)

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


def calc_sold_by_item(orders: list[dict], fallback: list[dict]) -> list[dict]:
    if not orders:
        return fallback
    counts = {"Telegram Stars": 0, "Discord Boost": 0, "Прочие товары": 0}
    for o in orders:
        t = (o.get("title") or "").lower()
        if "star" in t or "звёзд" in t or "звезд" in t:
            counts["Telegram Stars"] += 1
        elif "discord" in t or "boost" in t or "буст" in t:
            counts["Discord Boost"] += 1
        else:
            counts["Прочие товары"] += 1
    total = sum(counts.values()) or 1
    return [
        {"title": k, "count": v, "share": f"{round(v * 100 / total)}%"}
        for k, v in counts.items()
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

    new_reviews, rating = fetch_reviews(PROFILE_ID, GOLDEN_KEY)
    reviews = merge_items(old_reviews, new_reviews, ("author", "date", "text"))

    new_orders = fetch_orders(GOLDEN_KEY)
    orders = merge_items(old_orders, new_orders, ("title", "status", "price"))

    orders_count = len(orders) if orders else existing.get("ordersCount", 0)
    reviews_count = len(reviews) if reviews else existing.get("reviewsCount", 0)
    sold_by_item = calc_sold_by_item(orders, existing.get("soldByItem", []))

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


if __name__ == "__main__":
    main()
