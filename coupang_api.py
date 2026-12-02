"""쿠팡 파트너스 Open API 상품 검색 클라이언트.

COUPANG_ACCESS_KEY, COUPANG_SECRET_KEY 환경변수를 사용합니다. 키 값은 절대 출력하지 않습니다.
계정 단위 호출 제한(대략 시간당 30회, 넘으면 24시간 정지)이 있어 사용자 요청에서는 호출하지 말고
refresh_coupang_ads.py 배치에서만 씁니다.
"""
import hashlib
import hmac
import os
import time
from urllib.parse import urlencode

import requests

API_HOST = "https://api-gateway.coupang.com"
SEARCH_PATH = "/v2/providers/affiliate_open_api/apis/openapi/products/search"
SEARCH_LIMIT_MAX = 10  # API가 허용하는 최대 개수
TIMEOUT_SEC = 10


class CoupangApiError(Exception):
    """검색 실패. 호출 제한에 걸리지 않도록 이 오류가 나면 배치를 그 자리에서 멈춥니다."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def make_authorization(access_key, secret_key, method, path, query, signed_date=None):
    """CEA HmacSHA256 서명 헤더 값을 만듭니다. 서명 대상은 signed-date + method + path + query 입니다."""
    signed_date = signed_date or time.strftime("%y%m%dT%H%M%SZ", time.gmtime())
    message = signed_date + method + path + query
    signature = hmac.new(secret_key.encode(), message.encode(), hashlib.sha256).hexdigest()
    return (
        f"CEA algorithm=HmacSHA256, access-key={access_key}, "
        f"signed-date={signed_date}, signature={signature}"
    )


def search_products(keyword, limit=SEARCH_LIMIT_MAX):
    """키워드로 상품을 검색해 productData 목록을 돌려줍니다. 실패하면 CoupangApiError."""
    access_key = os.environ.get("COUPANG_ACCESS_KEY")
    secret_key = os.environ.get("COUPANG_SECRET_KEY")
    if not access_key or not secret_key:
        raise CoupangApiError("COUPANG_ACCESS_KEY / COUPANG_SECRET_KEY 환경변수가 없습니다.")

    query = urlencode({"keyword": keyword, "limit": limit})
    headers = {"Authorization": make_authorization(access_key, secret_key, "GET", SEARCH_PATH, query)}
    # 서명한 query 문자열을 그대로 보내야 하므로 params= 대신 URL에 직접 붙입니다.
    try:
        response = requests.get(f"{API_HOST}{SEARCH_PATH}?{query}", headers=headers, timeout=TIMEOUT_SEC)
    except requests.RequestException as e:
        raise CoupangApiError(f"요청 실패 - {e.__class__.__name__}") from None

    if response.status_code != 200:
        raise CoupangApiError(f"HTTP {response.status_code}", status=response.status_code)
    try:
        body = response.json()
    except ValueError:
        raise CoupangApiError("응답이 JSON이 아닙니다.", status=response.status_code) from None
    if not isinstance(body, dict):
        raise CoupangApiError("응답 형식이 올바르지 않습니다.")
    if str(body.get("rCode")) != "0":
        raise CoupangApiError(f"rCode={body.get('rCode')} {body.get('rMessage', '')}".strip())

    products = (body.get("data") or {}).get("productData") or []
    if not isinstance(products, list):
        raise CoupangApiError("productData가 목록이 아닙니다.")
    return [p for p in products if isinstance(p, dict)]
