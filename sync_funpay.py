import hashlib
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
from http.cookiejar import CookieJar
from pathlib import Path

PROFILE_ID = os.getenv("FUNPAY_PROFILE_ID", "8106160").strip()
GOLDEN_KEY = os.getenv("FUNPAY_GOLDEN_KEY", "").strip()
OUT_PATH = Path(os.getenv("FUNPAY_OUT_PATH", "funpay-stats.json"))
EXPORTS_DIR = Path(os.getenv("FUNPAY_EXPORTS_DIR", "exports"))
EXPORT_FILE_OVERRIDE = os.getenv("FUNPAY_EXPORT_FILE", "").strip()
SAVE_DATED_EXPORTS = os.getenv("FUNPAY_SAVE_DATED_EXPORTS", "1").strip().lower() in ("1", "true", "yes")
PROXY_URL = os.getenv("FUNPAY_PROXY", "").strip()
REQUEST_DELAY = float(os.getenv("FUNPAY_REQUEST_DELAY", "2.0"))
EXPORT_TIMEOUT = int(os.getenv("FUNPAY_EXPORT_TIMEOUT", "300"))
MAX_BATCHES = int(os.getenv("FUNPAY_MAX_BATCHES", "500"))
NO_EXPORT = os.getenv("FUNPAY_NO_EXPORT", "0").strip().lower() in ("1", "true", "yes")
ONLY_LOCAL_EXPORT = os.getenv("FUNPAY_ONLY_LOCAL_EXPORT", "0").strip().lower() in ("1", "true", "yes")

BASE_URL = "https://funpay.com"
FUNPAY_START = date(2015, 1, 1)
EXPORT_LIMIT_MARKERS = ("забагато", "слишком много", "too many")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

COOKIE_JAR = CookieJar()
INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u2060-\u2064\ufeff]")


def build_opener() -> urllib.request.OpenerDirector:
    handlers = [urllib.request.HTTPCookieProcessor(COOKIE_JAR)]
    if PROXY_URL:
        handlers.append(urllib.request.ProxyHandler({"http": PROXY_URL, "https": PROXY_URL}))
    return urllib.request.build_opener(*handlers)


OPENER = build_opener()


def req(
    url: str,
    method: str = "GET",
    form: dict | None = None,
    referer: str = f"{BASE_URL}/exports/",
    binary: bool = False,
    retries: int = 3,
) -> tuple[int, bytes | str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
        "Referer": referer,
        "Origin": BASE_URL,
        "X-Requested-With": "XMLHttpRequest",
    }
    if GOLDEN_KEY:
        headers["Cookie"] = f"golden_key={GOLDEN_KEY}"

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


def sanitize_author(value: str | None) -> str:
    s = INVISIBLE_RE.sub("", str(value or "")).strip()
    if not s or re.fullmatch(r"[?\ufffd\s]+", s):
        return "Покупатель"
    return s


def sanitize_item(value: str | None) -> str:
    s = INVISIBLE_RE.sub("", str(value or "")).strip()
    if not s or re.fullmatch(r"[?\ufffd\s]+", s) or ("?" in s and "FunPay" in s):
        return "Товар FunPay"
    return s


def normalize_review_record(review: dict) -> dict:
    item = dict(review)
    item["author"] = sanitize_author(item.get("author"))
    item["item"] = sanitize_item(item.get("item"))
    item["text"] = INVISIBLE_RE.sub("", str(item.get("text") or "")).strip()
    item["reply"] = INVISIBLE_RE.sub("", str(item.get("reply") or "")).strip()
    item["date"] = INVISIBLE_RE.sub("", str(item.get("date") or "")).strip()
    item["stars"] = max(1, min(5, int(item.get("stars") or 5)))
    return item


def load_existing(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def get_csrf_token(html_text: str) -> str:
    raw = html_text or ""
    unescaped = html.unescape(raw)
    for text in (raw, unescaped):
        for pat in (
            r'data-app-data="[^"]*?csrf-token[^"]*"?[:=]&quot;([a-zA-Z0-9_-]+)&quot;',
            r'"csrf-token"\s*:\s*"([a-zA-Z0-9_-]+)"',
            r"'csrf-token'\s*:\s*'([a-zA-Z0-9_-]+)'",
            r'name=["\']csrf_token["\'][^>]*value=["\']([^"\']+)["\']',
            r'data-csrf=["\']([^"\']+)["\']',
            r'csrfToken\s*[:=]\s*["\']([a-zA-Z0-9_-]+)["\']',
        ):
            m = re.search(pat, text)
            if m:
                return m.group(1).strip()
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
        referer=f"{BASE_URL}/exports/",
        retries=2,
    )
    if code != 200:
        raise RuntimeError(f"exports/create HTTP {code}: {str(raw)[:200]}")
    payload = json.loads(str(raw))
    if payload.get("error"):
        raise RuntimeError(f"exports/create err: {payload.get('msg')}")
    url = payload.get("url", "")
    ids = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("new") or []
    if not ids:
        raise RuntimeError(f"No export id: {payload}")
    return ids[0]


def wait_export(export_id: str) -> str:
    deadline = time.monotonic() + EXPORT_TIMEOUT
    while time.monotonic() < deadline:
        time.sleep(2.5)
        code, raw = req(f"{BASE_URL}/exports/", referer=f"{BASE_URL}/exports/", retries=2)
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
                raise RuntimeError("TOO_MANY_ORDERS")
    raise TimeoutError(f"Export {export_id} timeout")


def save_export_archive(zip_bytes: bytes) -> Path:
    EXPORTS_DIR.mkdir(parents=True, exist_ok=True)
    latest_zip = EXPORTS_DIR / "orders_seller_latest.zip"
    latest_jsonl = EXPORTS_DIR / "orders_seller_latest.jsonl"
    latest_zip.write_bytes(zip_bytes)

    jsonl_chunks: list[str] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for name in zf.namelist():
            if name.endswith(".jsonl"):
                jsonl_chunks.append(zf.read(name).decode("utf-8", errors="replace"))

    merged_jsonl = "\n".join(line.strip() for chunk in jsonl_chunks for line in chunk.splitlines() if line.strip())
    latest_jsonl.write_text(merged_jsonl + ("\n" if merged_jsonl else ""), encoding="utf-8")

    if SAVE_DATED_EXPORTS:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        (EXPORTS_DIR / f"orders_seller_{stamp}.zip").write_bytes(zip_bytes)
        (EXPORTS_DIR / f"orders_seller_{stamp}.jsonl").write_text(
            merged_jsonl + ("\n" if merged_jsonl else ""), encoding="utf-8"
        )
    return latest_jsonl


def export_sales_to_file(csrf_token: str, start: date | None, end: date | None, created: list[str]) -> list[dict]:
    export_id = create_export(csrf_token, start, end)
    created.append(export_id)
    try:
        link = wait_export(export_id)
    except RuntimeError as exc:
        if str(exc) != "TOO_MANY_ORDERS":
            raise
        low = start or FUNPAY_START
        high = end or date.today()
        if low >= high:
            raise RuntimeError(f"Too many orders for single day {low}")
        mid = low + timedelta(days=(high - low).days // 2)
        return export_sales_to_file(csrf_token, low, mid, created) + export_sales_to_file(
            csrf_token, mid + timedelta(days=1), high, created
        )

    url = link if link.startswith("http") else f"{BASE_URL}{link}"
    code, content = req(url, referer=f"{BASE_URL}/exports/", binary=True, retries=3)
    if code != 200 or not isinstance(content, bytes) or not content:
        raise RuntimeError(f"Export download HTTP {code}")

    rows: list[dict] = []
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        for name in zf.namelist():
            if name.endswith(".jsonl"):
                for line in zf.read(name).decode("utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if line:
                        rows.append(json.loads(line))

    if start is None and end is None:
        saved_path = save_export_archive(content)
        print(f"EXPORT_SAVED: {saved_path} ({len(rows)} rows)")
    return rows


def find_saved_export_file() -> Path | None:
    if EXPORT_FILE_OVERRIDE:
        p = Path(EXPORT_FILE_OVERRIDE)
        return p if p.exists() else None
    for name in ("orders_seller_latest.jsonl", "orders_seller_latest.zip"):
        p = EXPORTS_DIR / name
        if p.exists():
            return p
    if EXPORTS_DIR.exists():
        files = sorted(
            list(EXPORTS_DIR.glob("orders_seller_*.jsonl")) + list(EXPORTS_DIR.glob("orders_seller_*.zip")),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        return files[0] if files else None
    return None


def parse_export_file(path: Path) -> list[dict]:
    rows: list[dict] = []
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                if name.endswith(".jsonl"):
                    for line in zf.read(name).decode("utf-8", errors="replace").splitlines():
                        if line.strip():
                            rows.append(json.loads(line))
    else:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def normalize_export_orders(raw_rows: list[dict]) -> list[dict]:
    out = []
    for idx, row in enumerate(raw_rows):
        oid = str(row.get("id") or row.get("order_id") or row.get("number") or f"exp-{idx}")
        title = str(
            row.get("description") or row.get("title") or row.get("offer") or row.get("subcategory") or "Заказ FunPay"
        ).strip()
        status = str(row.get("status") or "closed").strip().lower()
        out.append({
            "id": oid,
            "title": title,
            "status": status,
            "amount": str(row.get("amount") or row.get("sum") or row.get("price") or "0"),
            "currency": str(row.get("currency") or "RUB"),
            "paid_at": str(row.get("paid_at") or row.get("created_at") or ""),
        })
    return out


def is_closed_order(status: str) -> bool:
    s = (status or "").strip().lower()
    if not s:
        return True
    if any(k in s for k in ("refund", "возврат", "cancel", "отмен", "open", "paid", "оплач")):
        return False
    return any(k in s for k in ("closed", "complete", "completed", "done", "закрыт", "выполнен")) or s == "closed"


def parse_reviews_chunk(chunk_html: str, chunk_tag: str = "") -> list[dict]:
    reviews = []
    matches = list(re.finditer(r"<div[^>]*class=[\"\'][^\"\']*review-item[^\"\']*[\"\'][^>]*>", chunk_html))
    for idx, item_match in enumerate(matches):
        block_end = matches[idx + 1].start() if idx + 1 < len(matches) else min(len(chunk_html), item_match.start() + 5000)
        block = chunk_html[item_match.start():block_end]

        author_m = (
            re.search(r'class="[^"]*media-user-name[^"]*"[^>]*>(.*?)</(?:a|span|div)>', block, re.S)
            or re.search(r'href="https?://funpay\.com/users/\d+/"[^>]*>(.*?)</a>', block, re.S)
        )
        text_m = re.search(r'class="[^"]*review-item-text[^"]*"[^>]*>(.*?)</div>', block, re.S)
        item_m = (
            re.search(r'class="[^"]*review-item-detail[^"]*"[^>]*>(.*?)</div>', block, re.S)
            or re.search(r'class="[^"]*review-item-order[^"]*"[^>]*>(.*?)</div>', block, re.S)
        )
        reply_m = (
            re.search(r'class="[^"]*review-item-answer[^"]*"[^>]*>\s*<div[^>]*>(.*?)</div>', block, re.S)
            or re.search(r'class="[^"]*review-item-answer[^"]*"[^>]*>(.*?)</div>', block, re.S)
            or re.search(r'class="[^"]*review-item-reply[^"]*"[^>]*>(.*?)</div>', block, re.S)
            or re.search(r'class="[^"]*review-reply[^"]*"[^>]*>(.*?)</div>', block, re.S)
        )
        date_m = re.search(r'class="[^"]*review-item-date[^"]*"[^>]*>(.*?)</div>', block, re.S)
        star_m = re.search(r'rating-(\d)', block)
        rid_m = re.search(r'data-id=["\']?(\d+)', block)

        raw_author = clean(author_m.group(1)) if author_m else ""
        author = sanitize_author(raw_author)

        text = INVISIBLE_RE.sub("", clean(text_m.group(1))) if text_m else ""
        raw_item = clean(item_m.group(1)) if item_m else ""
        item = sanitize_item(raw_item)

        reply_src = re.sub(r"<br\s*/?>", " ", reply_m.group(1), flags=re.I) if reply_m else ""
        reply = INVISIBLE_RE.sub("", clean(reply_src)) if reply_src else ""
        date_str = INVISIBLE_RE.sub("", clean(date_m.group(1))) if date_m else ""
        stars = max(1, min(5, int(star_m.group(1)))) if star_m else 5

        digest = hashlib.sha1(
            f"{chunk_tag}|{idx}|{item_match.start()}|{item}|{date_str}|{stars}|{text}|{reply}".encode("utf-8", "ignore")
        ).hexdigest()[:16]
        rid = rid_m.group(1) if rid_m else digest

        reviews.append({
            "id": rid,
            "author": author,
            "item": item,
            "stars": stars,
            "date": date_str,
            "text": text,
            "reply": reply,
        })
    return reviews


def extract_reviews_continuation(blob: str) -> str:
    if not blob:
        return ""
    m = re.search(r'data-continuation=["\']([^"\']+)["\']', blob)
    if m:
        return html.unescape(m.group(1)).strip()
    form_m = re.search(r'<form[^>]*users/reviews[^>]*>.*?</form>', blob, re.S | re.I)
    scope = form_m.group(0) if form_m else blob
    inp_m = re.search(
        r'<input[^>]*name=["\']continue["\'][^>]*value=["\']([^"\']*)["\']|'
        r'<input[^>]*value=["\']([^"\']*)["\'][^>]*name=["\']continue["\']',
        scope,
        re.S | re.I,
    )
    if inp_m:
        return html.unescape((inp_m.group(1) or inp_m.group(2) or "")).strip()
    return ""


def post_reviews_page(user_id: str, cont: str, filter_val: str = "", referer: str = "") -> tuple[int, str]:
    body = urllib.parse.urlencode({
        "user_id": str(user_id),
        "continue": str(cont),
        "filter": str(filter_val),
    }).encode("utf-8")
    headers = {
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": USER_AGENT,
    }
    if referer:
        headers["Referer"] = referer
    req_obj = urllib.request.Request(f"{BASE_URL}/users/reviews", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req_obj, timeout=25) as resp:
            raw_bytes = resp.read()
            status = getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        raw_bytes = exc.read() if hasattr(exc, "read") else b""
        status = exc.code
    return status, raw_bytes.decode("utf-8", errors="replace")


def fetch_profile_and_reviews() -> tuple[str, list[dict], int, bool]:
    code, raw = req(f"{BASE_URL}/users/{PROFILE_ID}/", referer=BASE_URL)
    if code != 200 or not isinstance(raw, str) or not raw:
        raise RuntimeError(f"Profile HTTP {code}")
    rating_m = re.search(r'class="rating-value[^"]*"[^>]*>([^<]+)<', raw)
    rating = clean(rating_m.group(1)) if rating_m else "5.0"
    declared = 0
    for pat in (r'reviews-count[^>]*>\s*(\d+)', r'Отзывы\s*<[^>]*>\s*(\d+)'):
        m = re.search(pat, raw, re.IGNORECASE)
        if m:
            declared = int(m.group(1))
            break
    reviews_by_id = {r["id"]: r for r in parse_reviews_chunk(raw, "p0")}
    cont_m = re.search(r'data-continuation=["\']([^"\']+)["\']', raw)
    cont = html.unescape(cont_m.group(1)) if cont_m else ""
    partial = False
    batch = 1
    seen_conts = set()
    referer_url = f"{BASE_URL}/users/{PROFILE_ID}/"
    empty_pages = 0
    while cont and cont not in seen_conts and batch < MAX_BATCHES:
        seen_conts.add(cont)
        batch += 1
        time.sleep(REQUEST_DELAY)
        st, chunk_raw = post_reviews_page(PROFILE_ID, cont, "", referer=referer_url)
        if st != 200 or not chunk_raw:
            partial = True
            print(f"REVIEWS_PAGE_ERR: batch={batch} status={st}")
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
        before = len(reviews_by_id)
        parsed = parse_reviews_chunk(chunk, f"{batch}:{cont[:12]}")
        for r in parsed:
            reviews_by_id[r["id"]] = r
        added = len(reviews_by_id) - before
        next_cont = extract_reviews_continuation(chunk) or next_cont
        if batch % 5 == 0 or added == 0:
            print(
                f"REVIEWS_BATCH: batch={batch} parsed={len(parsed)} added={added} "
                f"total={len(reviews_by_id)} next={bool(next_cont)}"
            )
        if not next_cont:
            break
        if not parsed and added == 0:
            empty_pages += 1
            if empty_pages >= 2:
                break
        else:
            empty_pages = 0
        cont = next_cont
    if declared and len(reviews_by_id) < declared:
        partial = True
    return rating, list(reviews_by_id.values()), declared, partial


def merge_by_id(old_items: list[dict], new_items: list[dict], is_review: bool = False) -> list[dict]:
    merged: dict[str, dict] = {}
    for idx, item in enumerate(old_items or []):
        rec = normalize_review_record(item) if is_review and isinstance(item, dict) else item
        merged[str(rec.get("id") or f"old-{idx}")] = rec
    for idx, item in enumerate(new_items or []):
        rec = normalize_review_record(item) if is_review and isinstance(item, dict) else item
        merged[str(rec.get("id") or f"new-{idx}")] = rec
    return list(merged.values())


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
    return [{"title": k, "count": v, "share": f"{round(v * 100 / total)}%"} for k, v in buckets.items()]


def main() -> None:
    existing = load_existing(OUT_PATH)
    rating = existing.get("rating") or "5.0"
    merged_reviews = [normalize_review_record(r) for r in (existing.get("reviews") or []) if isinstance(r, dict)]
    reviews_count = int(existing.get("reviewsCount") or 0)
    reviews_partial = False

    if not ONLY_LOCAL_EXPORT:
        try:
            rating, new_reviews, declared_reviews, reviews_partial = fetch_profile_and_reviews()
            merged_reviews = merge_by_id(merged_reviews, new_reviews, is_review=True)
            reviews_count = max(declared_reviews or 0, len(merged_reviews), reviews_count)
        except Exception as exc:
            print(f"REVIEWS_SKIP: {type(exc).__name__}: {exc}")

    export_source = "none"
    exported_orders: list[dict] = []

    if not ONLY_LOCAL_EXPORT and GOLDEN_KEY and not NO_EXPORT:
        req(f"{BASE_URL}/", referer=BASE_URL)
        exp_code, exp_html = req(f"{BASE_URL}/exports/", referer=BASE_URL)
        csrf = get_csrf_token(str(exp_html)) if exp_code == 200 else ""
        if csrf:
            created: list[str] = []
            try:
                raw_rows = export_sales_to_file(csrf, None, None, created)
                exported_orders = normalize_export_orders(raw_rows)
                export_source = "live_export"
            except Exception as exc:
                print(f"EXPORT_SKIP: {type(exc).__name__}: {exc}")
        else:
            print(f"EXPORT_NO_CSRF: status={exp_code}, using local/cache fallback")

    if export_source == "none":
        saved_file = find_saved_export_file()
        if saved_file:
            try:
                raw_rows = parse_export_file(saved_file)
                exported_orders = normalize_export_orders(raw_rows)
                export_source = f"file:{saved_file.name}"
            except Exception as exc:
                print(f"LOCAL_EXPORT_SKIP: {type(exc).__name__}: {exc}")

    if export_source != "none":
        merged_orders = merge_by_id(existing.get("orders") or [], exported_orders)
        closed_orders = [o for o in merged_orders if is_closed_order(o.get("status", ""))]
        refunds_count = sum(1 for o in merged_orders if "refund" in o.get("status", "") or "возврат" in o.get("status", ""))
        closed_count = len(closed_orders)
        orders_count = closed_count if closed_count > 0 else len(merged_orders)
        orders_partial = False
        sold_by_item = build_sold_by_item(closed_orders or merged_orders)
    else:
        merged_orders = existing.get("orders") or []
        closed_orders = [o for o in merged_orders if is_closed_order(o.get("status", ""))]
        closed_count = int(existing.get("closedOrdersCount") or len(closed_orders))
        refunds_count = int(existing.get("refundsCount") or 0)
        orders_count = max(int(existing.get("ordersCount") or 0), reviews_count, closed_count)
        orders_partial = True
        sold_by_item = existing.get("soldByItem") or build_sold_by_item(merged_reviews)

    out = {
        "profileId": PROFILE_ID,
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "rating": rating,
        "exportSource": export_source,
        "ordersCount": orders_count,
        "closedOrdersCount": closed_count,
        "refundsCount": refunds_count,
        "ordersCollected": max(len(merged_orders), int(existing.get("ordersCollected") or 0)),
        "reviewsCount": reviews_count,
        "ordersPartial": orders_partial,
        "reviewsPartial": bool(reviews_partial and len(merged_reviews) < reviews_count),
        "soldByItem": sold_by_item,
        "orders": merged_orders,
        "reviews": merged_reviews,
    }
    OUT_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"DONE: source={export_source}, closed={closed_count}, orders={orders_count}, "
        f"reviews={len(merged_reviews)}/{reviews_count}"
    )


if __name__ == "__main__":
    main()
