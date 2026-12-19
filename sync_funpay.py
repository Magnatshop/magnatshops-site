import json
import os
import re
from datetime import datetime, timezone
from urllib.request import Request, urlopen

PROFILE_ID = os.getenv("FUNPAY_PROFILE_ID", "8106160")
GOLDEN_KEY = os.getenv("FUNPAY_GOLDEN_KEY", "").strip()
OUT_PATH = os.getenv("FUNPAY_OUT_PATH", "funpay-stats.json")


def fetch_profile_html(profile_id: str, golden_key: str) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept-Language": "ru-RU,ru;q=0.9",
    }
    if golden_key:
        headers["Cookie"] = f"golden_key={golden_key}"
    req = Request(f"https://funpay.com/users/{profile_id}/", headers=headers)
    with urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_stats(html: str) -> dict:
    reviews_match = re.findall(r'class="review-item-text[^"]*"[^>]*>(.*?)</div>', html, flags=re.S)
    reviews = []
    for raw in reviews_match[:12]:
        clean = re.sub(r"<[^>]+>", " ", raw)
        clean = re.sub(r"\s+", " ", clean).strip()
        if clean:
            reviews.append({
                "author": "Покупатель FunPay",
                "item": "Заказ FunPay",
                "stars": 5,
                "date": "недавно",
                "text": clean[:260],
            })

    rating_match = re.search(r"(\d\.\d)\s*/\s*5|rating[^>]*>(\d\.\d)", html, flags=re.I)
    rating = "5.0"
    if rating_match:
        rating = rating_match.group(1) or rating_match.group(2) or "5.0"

    return {
        "updatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "rating": rating,
        "reviews": reviews,
    }


def main() -> None:
    existing = {}
    if os.path.exists(OUT_PATH):
        try:
            with open(OUT_PATH, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = {}

    try:
        html = fetch_profile_html(PROFILE_ID, GOLDEN_KEY)
        parsed = parse_stats(html)
        reviews = parsed["reviews"] or existing.get("reviews", [])
        merged = {
            "updatedAt": parsed["updatedAt"],
            "profileId": PROFILE_ID,
            "ordersCount": existing.get("ordersCount", 600),
            "reviewsCount": max(len(reviews), existing.get("reviewsCount", 600)),
            "rating": parsed["rating"],
            "soldByItem": existing.get("soldByItem", [
                {"title": "Telegram Stars", "count": 420, "share": "70%"},
                {"title": "Discord Boost", "count": 130, "share": "22%"},
                {"title": "Прочие товары", "count": 50, "share": "8%"},
            ]),
            "reviews": reviews,
        }
        with open(OUT_PATH, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
        print(f"Updated {OUT_PATH} ({len(reviews)} reviews)")
    except Exception as exc:
        print(f"Keep existing cache: {exc}")


if __name__ == "__main__":
    main()
