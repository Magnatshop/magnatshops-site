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
REQUEST_DELAY = float(os.getenv("FUNPAY_REQUEST_DELAY", "1.5"))
EXPORT_TIMEOUT = int(os.getenv("FUNPAY_EXPORT_TIMEOUT", "300"))
MAX_BATCHES = int(os.getenv("FUNPAY_MAX_BATCHES", "500"))
NO_EXPORT = os.getenv("FUNPAY_NO_EXPORT", "0").strip().lower() in ("1", "true", "yes")

BASE_URL = "https://funpay.com"
FUNPAY_START = date(2015, 1, 1)
EXPORT_LIMIT_MARKERS = ("забагато", "слишком много", "too many")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class ExportLimitReached(Exception):
    def __init__(self, limit: int | None = None):
        super().__init__(limit)
        self.limit = limit


class TooManyOrders(Exception):
    pass


def build_opener() -> urllib.request.OpenerDirector:
    handlers = []
    if PROXY_URL:
        handlers.append(urllib.request.ProxyHandler({"http": PROXY_URL, "https": PROXY_URL}))
    return urllib.request.build_opener(*handlers)


OPENER = build_opener()


def req(
    url: str,
    method: str = "GET",
    form: dict | None = None,
    extra_headers: dict | None = None,
    binary: bool = False,
    retries: int = 3,
) -> tuple[int, bytes | str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        "Referer": f"{BASE_URL}/orders/trade/",
        "X-Requested-With": "XMLHttpRequest",
    }
    if GOLDEN_KEY:
        headers["Cookie"] = f"golden_key={GOLDEN_KEY}"
    if extra_headers:
        headers.update(extra_headers)

    payload = urllib.parse.urlencode(form).encode("utf-8") if form is not None else None
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"

    last_code = 0
    for attempt in range(1, retries + 1):
        request = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with OPENER.open(request, timeout=60) as resp:
                data = resp.read()
                code = resp.getcode() or 200
                return code, data if binary else data.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            last_code = exc.code
            body = exc.read()
            if exc.code in (428, 429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(min(30.0, REQUEST_DELAY * (2 ** attempt)))
                continue
            return exc.code, body if binary else body.decode("utf-8", errors="replace")
        except Exception:
            if attempt < retries:
                time.sleep(min(30.0, REQUEST_DELAY * (2 ** attempt)))
                continue
            return last_code, b"" if binary else ""
    return last_code, b"" if binary else ""


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def get_csrf_token(html_text: str) -> str:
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
    code, raw = req(
        f"{BASE_URL}/exports/create",
        method="POST",
        form={
            "csrf_token": csrf_token,
            "type": "orders_seller",
            "format": "jsonl",
            "from": start.isoformat() if start else "",
            "to": end.isoformat() if end else "",
        },
        retries=2,
    )
    if code == 400:
        msg = ""
        try:
            msg = str(json.loads(str(raw)).get("msg") or "")
        except Exception:
            msg = str(raw)[:200]
        m = re.search(r"\d+", msg)
        raise ExportLimitReached(int(m.group()) if m else None)
    if code != 200:
        raise RuntimeError(f"exports/create HTTP {code}")
    url = json.loads(str(raw)).get("url", "")
    ids = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("new") or []
    if not ids:
        raise RuntimeError(f"No export id: {url}")
    return ids[0]


def wait_export(export_id: str) -> str:
    deadline = time.monotonic() + EXPORT_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(2)
        code, raw = req(f"{BASE_URL}/exports/", retries=2)
        if code != 200:
            continue
        page = str(raw)
        for row_id, row_html in re.findall(r'<tr[^>]*data-export-id=["\']([^"\']+)["\'][^>]*>(.*?)</tr>', page, re.S):
            if row_id != export_id:
                continue
            dl = re.search(r'class="[^"]*js-export-download[^"]*"[^>]*href=["\']([^"\']+)["\']', row_html)
            if not dl:
                dl = re.search(r'href=["\']([^"\']+)["\'][^>]*class="[^"]*js-export-download', row_html)
            if dl:
                return html.unescape(dl.group(1))
            if any(m in clean(row_html).lower() for m in EXPORT_LIMIT_MARKERS):
                raise TooManyOrders()
    raise TimeoutError(f"Export {export_id} timeout")


def export_sales(csrf_token: str, start: date | None, end: date | None, created: list[str]) -> list[dict]:
    export_id = create_export(csrf_token, start, end)
    created.append(export_id)
    try:
        link = wait_export(export_id)
    except TooManyOrders:
        low = start or FUNPAY_START
        high = end or date.today()
        if low >= high:
            raise RuntimeError(f"Too many orders for single day {low}")
        mid = low + timedelta(days=(high - low).days // 2)
        return export_sales(csrf_token, low, mid, created) + export_sales(
            csrf_token, mid + timedelta(days=1), high, created
        )

    url = link if link.startswith("http") else f"{BASE_URL}{link}"
    code, content = req(url, binary=True, retries=3)
    if code != 200 or not isinstance(content, bytes) or not content:
        raise RuntimeError(f"Export download HTTP {code}")

    rows = []
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        for name in zf.namelist():
            if name.endswith(".jsonl"):
                for line in zf.read(name).decode("utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if line:
                        rows.append(json.loads(line))
    return rows


def fetch_orders_paged() -> list[dict]:
    code, first_html = req(f"{BASE_URL}/orders/trade/")
    if code != 200 or not isinstance(first_html, str):
        return []

    orders_by_id: dict[str, dict] = {}

    def parse_page(chunk: str) -> str:
        for idx, row in enumerate(re.findall(r'<a[^>]*class="[^"]*tc-item[^"]*"[^>]*>.*?</a>', chunk, re.S)):
            oid_m = re.search(r'class="[^"]*tc-order[^"]*"[^>]*>([^<]+)<', row)
            oid = clean(oid_m.group(1)) if oid_m else f"paged-{len(orders_by_id)}-{idx}"
            title_m = re.search(r'class="[^"]*order-desc[^"]*"[^>]*>(.*?)</div>', row, re.S)
            st_m = re.search(r'class="[^"]*tc-status[^"]*"[^>]*>(.*?)</div>', row, re.S)
            st_text = clean(st_m.group(1)).lower() if st_m else ""
            status = "refunded" if "возврат" in st_text or "refund" in st_text else (
                "paid" if "оплач" in st_text or "paid" in st_text else "closed"
            )
            orders_by_id[oid] = {
                "id": oid,
                "title": clean(title_m.group(1)) if title_m else "Заказ FunPay",
                "status": status,
                "amount": "0",
                "currency": "RUB",
            }
        m = re.search(r'name=["\']continue["\'][^>]*value=["\']([^"\']*)["\']', chunk)
        return html.unescape(m.group(1)) if m else ""

    cont = parse_page(first_html)
    batch = 1
    while cont and batch < MAX_BATCHES:
        batch += 1
        time.sleep(REQUEST_DELAY)
        st, raw = req(f"{BASE_URL}/orders/trade/?continue={urllib.parse.quote(cont)}")
        if st != 200 or not raw:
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
        cont = parse_page(chunk) or next_cont
    return list(orders_by_id.values())


def normalize_export_orders(raw_rows: list[dict]) -> list[dict]:
    normalized = []
    for idx, row in enumerate(raw_rows):
        oid = str(row.get("id") or row.get("order_id") or row.get("number") or f"exp-{idx}")
        title = str(
            row.get("description")
            or row.get("title")
            or row.get("offer")
            or row.get("subcategory")
            or "Заказ FunPay"
        ).strip()
        status = str(row.get("status") or "closed").lower()
        normalized.append({
            "id": oid,
            "title": title,
            "status": status,
            "amount": str(row.get("amount") or row.get("sum") or row.get("price") or "0"),
            "currency": str(row.get("currency") or "RUB"),
            "paid_at": str(row.get("paid_at") or row.get("created_at") or ""),
        })
    return normalized


def parse_reviews_chunk(chunk_html: str) -> list[dict]:
    reviews = []
    for idx, block in enumerate(re.findall(r'<div[^>]*class="[^"]*review-item[^"]*"[^>]*>.*?</div>\s*</div>', chunk_html, re.S)):
        author_m = re.search(r'class="[^"]*media-user-name[^"]*"[^>]*>(.*?)</a>', block, re.S)
        text_m = re.search(r'class="[^"]*review-item-text[^"]*"[^>]*>(.*?)</div>', block, re.S)
        item_m = re.search(r'class="[^"]*review-item-detail[^"]*"[^>]*>(.*?)</div>', block, re.S)
        date_m = re.search(r'class="[^"]*review-item-date[^"]*"[^>]*>(.*?)</div>', block, re.S)
        star_m = re.search(r'rating-(\d)', block)
        rid_m = re.search(r'data-id=["\']?(\d+)', block)

        author = clean(author_m.group(1)) if author_m else "Покупатель"
        text = clean(text_m.group(1)) if text_m else ""
        item = clean(item_m.group(1)) if item_m else "Заказ FunPay"
        date_str = clean(date_m.group(1)) if date_m else ""
        stars = max(1, min(5, int(star_m.group(1)))) if star_m else 5
        rid = rid_m.group(1) if rid_m else f"{author}|{date_str}|{text[:40]}|{idx}"
        if text or item:
            reviews.append({"id": rid, "author": author, "item": item, "stars": stars, "date": date_str, "text": text})
    return reviews


def fetch_profile_and_reviews() -> tuple[str, list[dict], int]:
    code, raw = req(f"{BASE_URL}/users/{PROFILE_ID}/")
    if code != 200 or not isinstance(raw, str):
        raise RuntimeError(f"Profile HTTP {code}")

    rating_m = re.search(r'class="rating-value[^"]*"[^>]*>([^<]+)<', raw)
    rating = clean(rating_m.group(1)) if rating_m else "5.0"

    declared = 0
    for pat in (r'reviews-count[^>]*>\s*(\d+)', r'Отзывы\s*<[^>]*>\s*(\d+)'):
        m = re.search(pat, raw, re.IGNORECASE)
        if m:
            declared = int(m.group(1))
            break

    reviews_by_id = {r["id"]: r for r in parse_reviews_chunk(raw)}
    cont_m = re.search(r'data-continuation=["\']([^"\']+)["\']', raw)
    cont = html.unescape(cont_m.group(1)) if cont_m else ""
    batch = 1
    while cont and batch < MAX_BATCHES:
        batch += 1
        time.sleep(REQUEST_DELAY)
        st, chunk_raw = req(f"{BASE_URL}/users/reviews/?user_id={PROFILE_ID}&continue={urllib.parse.quote(cont)}")
        if st != 200 or not chunk_raw:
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
            reviews_by_id[r["id"]] = r
        m = re.search(r'data-continuation=["\']([^"\']+)["\']', chunk)
        cont = (html.unescape(m.group(1)) if m else "") or next_cont
    return rating, list(reviews_by_id.values()), max(declared, len(reviews_by_id))


def build_sold_by_item(rows: list[dict]) -> list[dict]:
    buckets = {"Telegram Stars": 0, "Discord Boost": 0, "Прочие товары": 0}
    for row in rows:
        title = str(row.get("title") or row.get("item") or "").lower()
        if any(k in title for k in ("star", "звёзд", "звезд", "tg stars", "telegram")):
            buckets["Telegram Stars"] += 1
        elif any(k in title for k in ("discord", "boost", "буст", "nitro", "нитро")):
            buckets["Discord Boost"] += 1
        else:
            buckets["Прочие товары"] += 1
    total = sum(buckets.values()) or 1
    return [
        {"title": k, "count": v, "share": f"{round(v * 100 / total)}%"}
        for k, v in buckets.items()
    ]


def main() -> None:
    if not GOLDEN_KEY:
        raise RuntimeError("FUNPAY_GOLDEN_KEY is required")

    rating, reviews, reviews_count = fetch_profile_and_reviews()

    code, trade_html = req(f"{BASE_URL}/orders/trade/")
    csrf = get_csrf_token(str(trade_html)) if code == 200 else ""

    orders: list[dict] = []
    export_used = False
    if not NO_EXPORT and csrf:
        created: list[str] = []
        try:
            raw_orders = export_sales(csrf, None, None, created)
            orders = normalize_export_orders(raw_orders)
            export_used = True
        except Exception as exc:
            print(f"EXPORT_FALLBACK: {exc}")

    if not export_used:
        orders = fetch_orders_paged()

    valid_sales = [o for o in orders if o.get("status") != "refunded"]
    refunds_count = sum(1 for o in orders if o.get("status") == "refunded")
    orders_count = len(valid_sales) if export_used else max(len(valid_sales), reviews_count)

    out = {
        "profileId": PROFILE_ID,
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "rating": rating,
        "ordersCount": orders_count,
        "closedOrdersCount": len(valid_sales),
        "refundsCount": refunds_count,
        "ordersCollected": len(orders),
        "reviewsCount": reviews_count,
        "ordersPartial": not export_used,
        "reviewsPartial": len(reviews) < reviews_count,
        "soldByItem": build_sold_by_item(valid_sales or reviews),
        "orders": valid_sales,
        "reviews": reviews,
    }
    OUT_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"OK: export_used={export_used}, orders={orders_count}, refunds={refunds_count}, reviews={len(reviews)}")


if __name__ == "__main__":
    main()