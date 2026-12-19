import html
import io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

PROFILE_ID = os.getenv("FUNPAY_PROFILE_ID", "8106160").strip()
GOLDEN_KEY = os.getenv("FUNPAY_GOLDEN_KEY", "").strip()
OUT_PATH = Path(os.getenv("FUNPAY_OUT_PATH", "funpay-stats.json"))
PROXY_URL = os.getenv("FUNPAY_PROXY", "").strip()
REQUEST_DELAY = float(os.getenv("FUNPAY_REQUEST_DELAY", "2.0"))
EXPORT_TIMEOUT = int(os.getenv("FUNPAY_EXPORT_TIMEOUT", "300"))
MAX_BATCHES = int(os.getenv("FUNPAY_MAX_BATCHES", "500"))
NO_EXPORT = os.getenv("FUNPAY_NO_EXPORT", "0").strip().lower() in ("1", "true", "yes")
FUNPAY_START = date(2015, 1, 1)
EXPORT_LIMIT_MARKERS = ("забагато", "слишком много", "too many")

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


class ExportLimitReached(Exception):
    def __init__(self, limit: int | None = None):
        super().__init__(limit)
        self.limit = limit


class TooManyOrders(Exception):
    pass


def http_request(
    url: str,
    method: str = "GET",
    form_data: dict | None = None,
    extra_headers: dict | None = None,
    retries: int = 4,
    binary: bool = False,
) -> tuple[int, bytes | str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": f"{BASE_URL}/orders/trade/",
        "X-Requested-With": "XMLHttpRequest",
    }
    if GOLDEN_KEY:
        headers["Cookie"] = f"golden_key={GOLDEN_KEY}"
    if extra_headers:
        headers.update(extra_headers)

    payload = None
    if form_data is not None:
        payload = urllib.parse.urlencode(form_data).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"

    last_code = 0
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with OPENER.open(req, timeout=45) as resp:
                raw = resp.read()
                code = resp.getcode() or 200
                return code, raw if binary else raw.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            last_code = e.code
            body = e.read()
            if e.code in (428, 429, 500, 502, 503, 504) and attempt < retries:
                sleep_s = min(60.0, REQUEST_DELAY * (2 ** attempt))
                print(f"HTTP_RETRY: {url} status={e.code} sleep={sleep_s:.1f}s")
                time.sleep(sleep_s)
                continue
            return e.code, body if binary else body.decode("utf-8", errors="replace")
        except Exception as e:
            if attempt < retries:
                sleep_s = min(60.0, REQUEST_DELAY * (2 ** attempt))
                print(f"NET_RETRY: {url} err={e} sleep={sleep_s:.1f}s")
                time.sleep(sleep_s)
                continue
            print(f"NET_ERROR: {url} err={e}")
            return last_code, b"" if binary else ""
    return last_code, b"" if binary else ""


def clean_text(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def extract_csrf_token(html_text: str) -> str:
    for pat in (
        r'data-app-data="[^"]*?&quot;csrf-token&quot;:&quot;([^&]+)&quot;',
        r'"csrf-token"\s*:\s*"([^"]+)"',
        r'name=["\']csrf_token["\'][^>]*value=["\']([^"\']+)["\']',
    ):
        m = re.search(pat, html_text)
        if m:
            return html.unescape(m.group(1))
    return ""


def create_export(csrf_token: str, start: date | None, end: date | None) -> str:
    period = f"{start or 'начало'} — {end or 'сегодня'}"
    print(f"EXPORT: запрашиваю экспорт продаж ({period})")
    code, raw = http_request(
        f"{BASE_URL}/exports/create",
        method="POST",
        form_data={
            "csrf_token": csrf_token,
            "type": "orders_seller",
            "format": "jsonl",
            "from": start.isoformat() if start else "",
            "to": end.isoformat() if end else "",
        },
        extra_headers={"Accept": "*/*"},
        retries=2,
    )
    if code == 400:
        msg = ""
        try:
            msg = str(json.loads(str(raw)).get("msg") or "")
        except Exception:
            msg = str(raw)[:200]
        print(f"EXPORT_400: {msg}")
        m = re.search(r"\d+", msg)
        raise ExportLimitReached(int(m.group()) if m else None)
    if code != 200:
        raise RuntimeError(f"exports/create failed: HTTP {code}")

    data = json.loads(str(raw))
    parsed = urllib.parse.urlparse(data.get("url", ""))
    new_ids = urllib.parse.parse_qs(parsed.query).get("new") or []
    if not new_ids:
        raise RuntimeError(f"No export id in response: {data}")
    return new_ids[0]


def wait_export(export_id: str) -> str:
    deadline = time.monotonic() + EXPORT_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(2.5)
        code, raw = http_request(f"{BASE_URL}/exports/", retries=2)
        if code != 200:
            continue
        page = str(raw)
        rows = re.findall(r'<tr[^>]*data-export-id=["\']([^"\']+)["\'][^>]*>(.*?)</tr>', page, re.S)
        for row_id, row_html in rows:
            if row_id != export_id:
                continue
            dl = re.search(r'href=["\']([^"\']+)["\'][^>]*class="[^"]*js-export-download', row_html)
            if not dl:
                dl = re.search(r'class="[^"]*js-export-download[^"]*"[^>]*href=["\']([^"\']+)["\']', row_html)
            if dl:
                return html.unescape(dl.group(1))
            row_text = clean_text(row_html).lower()
            if any(marker in row_text for marker in EXPORT_LIMIT_MARKERS):
                raise TooManyOrders()
    raise TimeoutError(f"Экспорт {export_id} не готов за {EXPORT_TIMEOUT} сек.")


def export_sales(csrf_token: str, start: date | None, end: date | None, created: list[str]) -> list[dict]:
    export_id = create_export(csrf_token, start, end)
    created.append(export_id)
    try:
        link = wait_export(export_id)
    except TooManyOrders:
        low = start or FUNPAY_START
        high = end or date.today()
        if low >= high:
            raise RuntimeError(f"Слишком много заказов за один день ({low})")
        mid = low + timedelta(days=(high - low).days // 2)
        print(f"EXPORT_SPLIT: делю период {low}..{high} по {mid}")
        return export_sales(csrf_token, low, mid, created) + export_sales(
            csrf_token, mid + timedelta(days=1), high, created
        )

    url = link if link.startswith("http") else f"{BASE_URL}{link}"
    code, content = http_request(url, binary=True, retries=3)
    if code != 200 or not isinstance(content, bytes) or not content:
        raise RuntimeError(f"Failed to download export zip: HTTP {code}")

    orders: list[dict] = []
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        for name in archive.namelist():
            if name.endswith(".jsonl"):
                text = archive.read(name).decode("utf-8", errors="replace")
                for line in text.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    row = json.loads(line)
                    oid = str(row.get("id") or row.get("order_id") or row.get("number") or len(orders))
                    title = str(row.get("description") or row.get("title") or row.get("offer") or "Заказ FunPay").strip()
                    status = str(row.get("status") or "closed").lower()
                    orders.append({
                        "id": oid,
                        "title": title,
                        "status": status,
                        "closed": status not in ("refunded", "cancelled", "canceled", "open", "paid"),
                        "amount": str(row.get("amount") or row.get("sum") or row.get("price") or "0"),
                        "currency": str(row.get("currency") or "RUB"),
                        "paid_at": str(row.get("paid_at") or row.get("created_at") or ""),
                    })
    return orders


def fetch_orders_paged() -> tuple[list[dict], bool]:
    code, first_html = http_request(f"{BASE_URL}/orders/trade/")
    if code != 200 or not isinstance(first_html, str) or not first_html:
        return [], True

    collected: dict[str, dict] = {}
    partial = False

    def parse_chunk(chunk: str) -> str:
        rows = re.findall(r'<a[^>]*class="[^"]*tc-item[^"]*"[^>]*>.*?</a>', chunk, re.S)
        for idx, row in enumerate(rows):
            oid_m = re.search(r'class="[^"]*tc-order[^"]*"[^>]*>([^<]+)<', row)
            oid = clean_text(oid_m.group(1)) if oid_m else f"row-{len(collected)}-{idx}"
            title_m = re.search(r'class="[^"]*order-desc[^"]*"[^>]*>(.*?)</div>', row, re.S)
            title = clean_text(title_m.group(1)) if title_m else "Заказ FunPay"
            st_m = re.search(r'class="[^"]*tc-status[^"]*"[^>]*>(.*?)</div>', row, re.S)
            st_text = clean_text(st_m.group(1)) if st_m else ""
            is_closed = any(k in st_text.lower() for k in ("закрыт", "выполнен", "closed", "completed"))
            collected[oid] = {
                "id": oid,
                "title": title,
                "status": "closed" if is_closed else st_text.lower(),
                "closed": is_closed,
            }
        m = re.search(r'name=["\']continue["\'][^>]*value=["\']([^"\']*)["\']', chunk)
        return html.unescape(m.group(1)) if m else ""

    cont = parse_chunk(first_html)
    batch = 1
    while cont and batch < MAX_BATCHES:
        batch += 1
        time.sleep(REQUEST_DELAY)
        st, raw = http_request(f"{BASE_URL}/orders/trade/?continue={urllib.parse.quote(cont)}")
        if st != 200 or not raw:
            partial = True
            break
        chunk = str(raw)
        next_cont = ""
        try:
            payload = json.loads(chunk)
            if isinstance(payload, dict):
                chunk = str(payload.get("html") or payload.get("content") or "")
                next_cont = str(payload.get("continuation") or "")
        except json.JSONDecodeError:
            pass
        parsed_cont = parse_chunk(chunk)
        cont = parsed_cont or next_cont
    return list(collected.values()), partial


def fetch_sales_via_export() -> tuple[list[dict], bool]:
    if not GOLDEN_KEY:
        print("WARN: FUNPAY_GOLDEN_KEY is empty, orders export skipped")
        return [], True

    code, trade_html = http_request(f"{BASE_URL}/orders/trade/")
    csrf = extract_csrf_token(str(trade_html)) if code == 200 else ""

    if not NO_EXPORT and csrf:
        created: list[str] = []
        try:
            orders = export_sales(csrf, None, None, created)
            print(f"EXPORT_OK: got {len(orders)} orders")
            return orders, False
        except ExportLimitReached as e:
            print(f"EXPORT_LIMIT: limit={e.limit}, fallback to paged")
        except Exception as e:
            print(f"EXPORT_FAIL: {e}, fallback to paged")

    orders, partial = fetch_orders_paged()
    return orders, partial


def parse_reviews_chunk(chunk_html: str) -> list[dict]:
    items = []
    blocks = re.findall(r'<div[^>]*class="[^"]*review-item[^"]*"[^>]*>.*?</div>\s*</div>', chunk_html, re.S)
    for idx, block in enumerate(blocks):
        author_m = re.search(r'class="[^"]*media-user-name[^"]*"[^>]*>(.*?)</a>', block, re.S)
        text_m = re.search(r'class="[^"]*review-item-text[^"]*"[^>]*>(.*?)</div>', block, re.S)
        item_m = re.search(r'class="[^"]*review-item-detail[^"]*"[^>]*>(.*?)</div>', block, re.S)
        date_m = re.search(r'class="[^"]*review-item-date[^"]*"[^>]*>(.*?)</div>', block, re.S)
        star_m = re.search(r'rating-(\d)', block)
        rid_m = re.search(r'data-id=["\']?(\d+)', block)

        author = clean_text(author_m.group(1)) if author_m else "Покупатель"
        text = clean_text(text_m.group(1)) if text_m else ""
        item = clean_text(item_m.group(1)) if item_m else "Заказ FunPay"
        date_str = clean_text(date_m.group(1)) if date_m else ""
        stars = max(1, min(5, int(star_m.group(1)))) if star_m else 5
        rid = rid_m.group(1) if rid_m else f"{author}|{date_str}|{text[:40]}|{idx}"

        if text or item:
            items.append({"id": rid, "author": author, "item": item, "stars": stars, "date": date_str, "text": text})
    return items


def fetch_profile_and_reviews() -> tuple[str, list[dict], int | None, bool]:
    code, raw = http_request(f"{BASE_URL}/users/{PROFILE_ID}/")
    if code != 200 or not isinstance(raw, str) or not raw:
        raise RuntimeError(f"Failed to load profile #{PROFILE_ID}: HTTP {code}")

    rating_m = re.search(r'class="rating-value[^"]*"[^>]*>([^<]+)<', raw)
    rating = clean_text(rating_m.group(1)) if rating_m else "5.0"

    declared = None
    for pat in (r'reviews-count[^>]*>\s*(\d+)', r'Отзывы\s*<[^>]*>\s*(\d+)'):
        m = re.search(pat, raw, re.IGNORECASE)
        if m:
            declared = int(m.group(1))
            break

    collected: dict[str, dict] = {r["id"]: r for r in parse_reviews_chunk(raw)}
    cont_m = re.search(r'data-continuation=["\']([^"\']+)["\']', raw)
    cont = html.unescape(cont_m.group(1)) if cont_m else ""
    partial = False
    batch = 1

    while cont and batch < MAX_BATCHES:
        batch += 1
        time.sleep(REQUEST_DELAY)
        st, chunk_raw = http_request(f"{BASE_URL}/users/reviews/?user_id={PROFILE_ID}&continue={urllib.parse.quote(cont)}")
        if st != 200 or not chunk_raw:
            partial = True
            break
        chunk = str(chunk_raw)
        next_cont = ""
        try:
            payload = json.loads(chunk)
            if isinstance(payload, dict):
                chunk = str(payload.get("html") or payload.get("content") or "")
                next_cont = str(payload.get("continuation") or "")
        except json.JSONDecodeError:
            pass
        for r in parse_reviews_chunk(chunk):
            collected[r["id"]] = r
        m = re.search(r'data-continuation=["\']([^"\']+)["\']', chunk)
        parsed_cont = html.unescape(m.group(1)) if m else ""
        new_cont = parsed_cont or next_cont
        if not new_cont or new_cont == cont:
            break
        cont = new_cont

    if declared and len(collected) < declared:
        partial = True
    return rating, list(collected.values()), declared, partial


def merge_by_id(old_items: list[dict], new_items: list[dict]) -> list[dict]:
    merged: dict[str, dict] = {}
    for idx, item in enumerate(old_items or []):
        merged[str(item.get("id") or f"old-{idx}")] = item
    for idx, item in enumerate(new_items or []):
        merged[str(item.get("id") or f"new-{idx}")] = item
    return list(merged.values())


def build_sales_stats(orders: list[dict], reviews: list[dict], fallback_sold: list[dict]) -> tuple[list[dict], dict]:
    source = orders or reviews
    if not source:
        return fallback_sold, {"source": "cache", "totalAnalyzed": 0}

    buckets = {"Telegram Stars": 0, "Discord Boost": 0, "Прочие товары": 0}
    for row in source:
        title = str(row.get("title") or row.get("item") or "").lower()
        if any(k in title for k in ("star", "звёзд", "звезд", "tg stars", "telegram")):
            buckets["Telegram Stars"] += 1
        elif any(k in title for k in ("discord", "boost", "буст", "nitro", "нитро")):
            buckets["Discord Boost"] += 1
        else:
            buckets["Прочие товары"] += 1

    total = sum(buckets.values()) or 1
    sold_by_item = [
        {"title": k, "count": v, "share": f"{round(v * 100 / total)}%"}
        for k, v in buckets.items()
    ]
    return sold_by_item, {"source": "orders" if orders else "reviews", "totalAnalyzed": len(source)}


def load_existing(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def main() -> None:
    existing = load_existing(OUT_PATH)
    rating, new_reviews, declared_reviews, reviews_partial = fetch_profile_and_reviews()
    merged_reviews = merge_by_id(existing.get("reviews") or [], new_reviews)

    new_orders, orders_partial = fetch_sales_via_export()
    merged_orders = merge_by_id(existing.get("orders") or [], new_orders)

    closed_orders = [o for o in merged_orders if o.get("closed", True) and o.get("status") != "refunded"]
    closed_count = len(closed_orders)

    reviews_count = max(declared_reviews or 0, len(merged_reviews), int(existing.get("reviewsCount") or 0))
    orders_count = max(
        len(merged_orders),
        closed_count,
        reviews_count,
        int(existing.get("ordersCount") or 0),
    )

    sold_by_item, sales_summary = build_sales_stats(
        orders=closed_orders or merged_orders,
        reviews=merged_reviews,
        fallback_sold=existing.get("soldByItem") or [],
    )

    out = {
        "profileId": PROFILE_ID,
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "rating": rating or existing.get("rating") or "5.0",
        "ordersCount": orders_count,
        "closedOrdersCount": closed_count,
        "ordersCollected": len(merged_orders),
        "reviewsCount": reviews_count,
        "ordersPartial": orders_partial,
        "reviewsPartial": reviews_partial,
        "soldByItem": sold_by_item,
        "salesSummary": sales_summary,
        "orders": merged_orders,
        "reviews": merged_reviews,
    }

    OUT_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"DONE: orders_collected={len(merged_orders)}, closed={closed_count}, "
        f"orders_count={orders_count}, orders_partial={orders_partial}, reviews={len(merged_reviews)}"
    )


if __name__ == "__main__":
    main()