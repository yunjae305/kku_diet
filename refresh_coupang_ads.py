"""쿠팡 파트너스 Open API로 싼 기숙사·자취 필수템을 찾아 ads 컬렉션을 갱신합니다.

deploy/kku-coupang-refresh.timer 가 하루 한 번 실행합니다. 수동 실행:
    python refresh_coupang_ads.py

API 호출은 키워드당 1회(최대 MAX_CALLS회)이고, 오류가 나면 재시도 없이 바로 멈춥니다.
계정 단위 시간당 호출 제한이 있으니 1시간 안에 여러 번 돌리지 마세요.
상품 링크에는 파트너스 ID가 들어 있으므로 로그에 출력하지 않습니다.
"""
import os
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv

load_dotenv()

from pymongo.errors import PyMongoError

from ad_store import API_SOURCE, count_active_by_source, save_api_ads
from coupang_api import CoupangApiError, search_products
from seed_ads import DEFAULT_BUTTON_LABEL

# 공백이 든 키워드는 서명 검증을 해보지 않아 한 단어로만 적습니다. 정가가 상한보다 싼 물건 위주.
KEYWORDS = (
    "멀티탭", "핫팩", "수면양말", "무릎담요", "문풍지", "수면안대",
    "귀마개", "옷걸이", "세탁망", "욕실화", "독서등", "수납박스",
)
MAX_PRICE = int(os.environ.get("COUPANG_MAX_PRICE", "20000"))
MAX_CALLS = 15  # 한 번 실행할 때 API 호출 상한
PER_KEYWORD = 3  # 키워드당 최대 상품 수 (12 × 3 = 최대 36개)
MIN_HEALTHY_ITEMS = 10  # 이보다 적게 모이면 기존 API 상품을 비활성화하지 않습니다.
CALL_INTERVAL_SEC = 2
TITLE_MAX = 40  # 카카오 카드 제목이 길면 잘리므로 미리 줄입니다.
PRICE_NOTE = "가격은 매일 아침 갱신되며 쿠팡에서 바뀔 수 있어요."
REDIRECT_IMAGE_HOST = "ads-partners.coupang.com"  # 이미지 대신 302로 실제 주소를 넘겨주는 호스트
IMAGE_RESOLVE_TIMEOUT_SEC = 5


def _is_coupang_link(url):
    """/go/coupang 과 같은 기준으로 https 쿠팡 주소만 통과시킵니다."""
    if not isinstance(url, str) or any(char.isspace() for char in url):
        return False
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    return parsed.scheme == "https" and (host == "coupang.com" or host.endswith(".coupang.com"))


def pick_products(products, max_price=MAX_PRICE):
    """가격 상한 이하이고 링크가 올바른 상품만 남기고, 로켓배송·무료배송 상품을 앞으로 보냅니다."""
    usable = [
        p for p in products
        if isinstance(p.get("productPrice"), (int, float)) and 0 < p["productPrice"] <= max_price
        and str(p.get("productName") or "").strip()
        and p.get("productId")
        and _is_coupang_link(p.get("productUrl"))
    ]
    # sorted는 안정 정렬이라 조건이 같으면 API 순서(rank)가 유지됩니다.
    return sorted(usable, key=lambda p: (not p.get("isRocket"), not p.get("isFreeShipping")))


def to_ad(product, now):
    """API 상품 하나를 ads 컬렉션 문서 형태로 바꿉니다."""
    title = str(product["productName"]).strip()
    if len(title) > TITLE_MAX:
        title = title[:TITLE_MAX - 1].rstrip() + "…"

    price = f"{int(product['productPrice']):,}원"
    if product.get("isRocket"):
        price += " · 로켓배송"
    elif product.get("isFreeShipping"):
        price += " · 무료배송"

    image_url = product.get("productImage")
    return {
        "ad_id": f"cp-{product['productId']}",
        "title": title,
        "description": f"{price}\n{PRICE_NOTE}",
        "image_url": image_url if isinstance(image_url, str) and image_url.startswith("https://") else "",
        "link": product["productUrl"],
        "button_label": DEFAULT_BUTTON_LABEL,
        "active": True,
        "source": API_SOURCE,
        "updated_at": now,
    }


def resolve_image_url(url, get=requests.get):
    """ads-partners 이미지 주소는 302로 실제 이미지(coupangcdn)를 넘겨주는데, 카카오 썸네일은
    리다이렉트를 따라가지 않아 빈 칸이 됩니다. 실제 주소를 찾아 돌려주고, 못 찾으면 원래 주소를 둡니다."""
    if not url or (urlsplit(url).hostname or "").lower() != REDIRECT_IMAGE_HOST:
        return url
    try:
        res = get(url, allow_redirects=False, timeout=IMAGE_RESOLVE_TIMEOUT_SEC)
    except requests.RequestException:
        return url
    location = res.headers.get("Location", "")
    if 300 <= res.status_code < 400 and location.startswith("https://"):
        return location
    return url


def collect(keywords=KEYWORDS, search=search_products, sleep=time.sleep, resolve=resolve_image_url):
    """키워드마다 한 번 검색해 상품을 모읍니다. API 오류가 나면 남은 키워드는 건너뜁니다.

    반환: (상품 문서 목록, API 호출 횟수, 오류 또는 None)
    """
    now = datetime.now(timezone.utc)
    ads, seen, calls = [], set(), 0
    for keyword in keywords[:MAX_CALLS]:
        if calls:
            sleep(CALL_INTERVAL_SEC)
        calls += 1
        try:
            products = search(keyword)
        except CoupangApiError as e:
            return ads, calls, e

        kept = 0
        for product in pick_products(products):
            if kept == PER_KEYWORD:
                break
            ad = to_ad(product, now)
            if ad["ad_id"] in seen:
                continue
            seen.add(ad["ad_id"])
            ad["image_url"] = resolve(ad["image_url"])
            ads.append(ad)
            kept += 1
        print(f"- {keyword}: {len(products)}개 중 {kept}개 사용")
    return ads, calls, None


def refresh(search=search_products, save=save_api_ads, sleep=time.sleep):
    """수집한 상품을 저장합니다.

    중단 없이 MIN_HEALTHY_ITEMS개 이상 모였을 때만 이번에 없던 API 상품을 비활성화해,
    실패하거나 텅 빈 실행이 기존 상품을 지우지 않게 합니다.
    """
    ads, calls, error = collect(search=search, sleep=sleep)
    healthy = error is None and len(ads) >= MIN_HEALTHY_ITEMS
    result = save(ads, deactivate_missing=healthy)
    return {"ads": ads, "calls": calls, "error": error, "healthy": healthy, **result}


def main():
    if not (os.environ.get("COUPANG_ACCESS_KEY") and os.environ.get("COUPANG_SECRET_KEY")):
        print("COUPANG_ACCESS_KEY / COUPANG_SECRET_KEY 환경변수가 없습니다.")
        return 1
    # API를 부르기 전에 DB 연결부터 확인합니다. DB 오류로 배치를 다시 돌리며 호출 한도를 쓰지 않도록.
    print(f"갱신 전 활성 상품: {count_active_by_source()}")

    run = refresh()
    print(
        f"API 호출 {run['calls']}회 / 저장 {run['saved']}개 / 비활성화 {run['deactivated']}개"
        f" (가격 상한 {MAX_PRICE:,}원)"
    )
    if run["error"]:
        print(f"API 오류로 중단 - {run['error']}. 기존 상품은 비활성화하지 않았습니다.")
    elif not run["healthy"]:
        print(f"상품이 {MIN_HEALTHY_ITEMS}개 미만이라 기존 상품은 비활성화하지 않았습니다.")
    print(f"갱신 후 활성 상품: {count_active_by_source()}")
    for ad in run["ads"][:5]:
        print(f"  예) {ad['title']} | {ad['description'].splitlines()[0]}")
    return 0 if run["healthy"] else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except PyMongoError as e:
        print(f"DB 오류 - {e.__class__.__name__}: {e}")
        sys.exit(1)
