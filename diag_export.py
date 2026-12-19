import html, json, os, re, urllib.parse, urllib.request
from http.cookiejar import CookieJar

BASE = "https://funpay.com"
GK = os.environ["FUNPAY_GOLDEN_KEY"].strip()
cj = CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

def call(path, method="GET", data=None, referer=BASE):
    headers = {
        "User-Agent": UA,
        "Cookie": f"golden_key={GK}",
        "Referer": referer,
        "Origin": BASE,
        "X-Requested-With": "XMLHttpRequest",
    }
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    req = urllib.request.Request(BASE + path, data=body, headers=headers, method=method)
    try:
        with opener.open(req, timeout=30) as r:
            txt = r.read().decode("utf-8", "replace")
            print(method, path, "->", r.status, "url=", r.geturl(), "len=", len(txt))
            return r.status, txt
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        print(method, path, "-> HTTP", e.code, txt[:300].replace("\n", " "))
        return e.code, txt

call("/")
_, trade = call("/orders/trade/", referer=BASE + "/")
m = re.search(r'csrf-token["\']?\s*[:=]\s*["\']?([a-zA-Z0-9]+)', html.unescape(trade))
csrf = m.group(1) if m else ""
print("CSRF_FOUND:", bool(csrf), csrf[:8])
call("/exports/", referer=BASE + "/orders/trade/")
if csrf:
    call("/exports/create", "POST", {"csrf_token": csrf, "type": "orders_seller", "format": "jsonl", "from": "", "to": ""}, referer=BASE + "/exports/")