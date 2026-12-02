import datetime
import hashlib
import hmac
import os
import unittest
from unittest import mock
from urllib.parse import urlencode

import ad_store
import coupang_api
import refresh_coupang_ads as refresh
from coupang_api import CoupangApiError

TEST_ENV = {"COUPANG_ACCESS_KEY": "ak-test", "COUPANG_SECRET_KEY": "sk-test"}


def product(pid, price, rocket=False, free=False, name=None, url=None,
            image="https://static.coupangcdn.com/thumb.jpg"):
    return {
        "productId": pid,
        "productName": name or f"상품{pid}",
        "productPrice": price,
        "productUrl": url or f"https://link.coupang.com/re/AFFSDP?pageKey={pid}",
        "productImage": image,
        "isRocket": rocket,
        "isFreeShipping": free,
        "rank": 1,
    }


def http_response(status, body):
    response = mock.Mock(status_code=status)
    response.json.return_value = body
    return response


class CoupangApiTests(unittest.TestCase):
    def test_authorization_header_format_and_signature(self):
        header = coupang_api.make_authorization(
            "ak", "sk", "GET", "/v2/p", "keyword=a&limit=10", signed_date="261202T010203Z"
        )

        expected = hmac.new(b"sk", b"261202T010203ZGET/v2/pkeyword=a&limit=10", hashlib.sha256).hexdigest()
        self.assertEqual(
            header,
            f"CEA algorithm=HmacSHA256, access-key=ak, signed-date=261202T010203Z, signature={expected}",
        )

    @mock.patch.dict(os.environ, TEST_ENV)
    def test_search_sends_signed_query_and_returns_products(self):
        body = {"rCode": "0", "data": {"productData": [product(1, 5000)]}}
        with mock.patch.object(coupang_api.requests, "get", return_value=http_response(200, body)) as get:
            products = coupang_api.search_products("멀티탭")

        self.assertEqual([p["productId"] for p in products], [1])
        url = get.call_args.args[0]
        self.assertTrue(url.endswith("?" + urlencode({"keyword": "멀티탭", "limit": 10})))
        self.assertIn("access-key=ak-test", get.call_args.kwargs["headers"]["Authorization"])
        self.assertEqual(get.call_args.kwargs["timeout"], coupang_api.TIMEOUT_SEC)

    @mock.patch.dict(os.environ, TEST_ENV)
    def test_search_raises_on_rate_limit_and_bad_rcode(self):
        with mock.patch.object(coupang_api.requests, "get", return_value=http_response(429, {})):
            with self.assertRaises(CoupangApiError) as ctx:
                coupang_api.search_products("멀티탭")
        self.assertEqual(ctx.exception.status, 429)

        bad = {"rCode": "400", "rMessage": "Invalid request"}
        with mock.patch.object(coupang_api.requests, "get", return_value=http_response(200, bad)):
            with self.assertRaises(CoupangApiError):
                coupang_api.search_products("멀티탭")

    def test_search_without_keys_never_calls_api(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(coupang_api.requests, "get") as get:
            with self.assertRaises(CoupangApiError):
                coupang_api.search_products("멀티탭")
        get.assert_not_called()


class PickAndMapTests(unittest.TestCase):
    def test_pick_applies_price_cap_link_check_and_prefers_rocket(self):
        products = [
            product(1, 25000, rocket=True),  # 상한 초과
            product(2, 9000),
            product(3, 8000, free=True),
            product(4, 7000, rocket=True),
            product(5, 5000, url="http://link.coupang.com/x"),  # https 아님
            product(6, 5000, url="https://evil.example/x"),  # 쿠팡 아님
            product(7, 0),
            product(8, 20000),  # 상한과 같으면 포함
        ]

        picked = refresh.pick_products(products, max_price=20000)

        self.assertEqual([p["productId"] for p in picked], [4, 3, 2, 8])

    def test_to_ad_maps_existing_doc_shape(self):
        long_name = "가" * 60
        ad = refresh.to_ad(product(42, 8900, rocket=True, name=long_name, image="http://x/y.jpg"), "NOW")

        self.assertEqual(ad["ad_id"], "cp-42")
        self.assertEqual(len(ad["title"]), refresh.TITLE_MAX)
        self.assertTrue(ad["title"].endswith("…"))
        self.assertEqual(ad["description"].splitlines()[0], "8,900원 · 로켓배송")
        self.assertIn("바뀔 수 있어요", ad["description"])
        self.assertEqual(ad["image_url"], "")  # https가 아니면 버립니다.
        self.assertEqual(ad["link"], "https://link.coupang.com/re/AFFSDP?pageKey=42")
        self.assertEqual(ad["button_label"], "쿠팡에서 보기")
        self.assertIs(ad["active"], True)
        self.assertEqual(ad["source"], "coupang_api")
        self.assertEqual(ad["updated_at"], "NOW")

    def test_collect_dedupes_across_keywords_and_caps_per_keyword(self):
        results = {
            "a": [product(i, 1000 * i) for i in range(1, 6)],
            "b": [product(1, 1000), product(6, 6000)],
        }
        sleep = mock.Mock()

        ads, calls, error = refresh.collect(keywords=("a", "b"), search=results.get, sleep=sleep)

        self.assertIsNone(error)
        self.assertEqual(calls, 2)
        self.assertEqual([ad["ad_id"] for ad in ads], ["cp-1", "cp-2", "cp-3", "cp-6"])
        sleep.assert_called_once_with(refresh.CALL_INTERVAL_SEC)


class RefreshSafetyTests(unittest.TestCase):
    def save_mock(self):
        return mock.Mock(side_effect=lambda ads, deactivate_missing: {"saved": len(ads), "deactivated": 0})

    def test_failed_run_stops_immediately_and_does_not_deactivate(self):
        search = mock.Mock(side_effect=[[product(1, 1000)], CoupangApiError("HTTP 429", status=429)])
        save = self.save_mock()

        run = refresh.refresh(search=search, save=save, sleep=lambda _: None)

        self.assertEqual(search.call_count, 2)  # 남은 키워드는 호출하지 않습니다.
        self.assertEqual(run["calls"], 2)
        self.assertFalse(run["healthy"])
        save.assert_called_once()
        self.assertEqual(save.call_args.kwargs, {"deactivate_missing": False})

    def test_empty_run_does_not_deactivate(self):
        save = self.save_mock()

        run = refresh.refresh(search=lambda _: [], save=save, sleep=lambda _: None)

        self.assertEqual(run["calls"], len(refresh.KEYWORDS))
        save.assert_called_once_with([], deactivate_missing=False)

    def test_healthy_run_deactivates_missing_api_items(self):
        counter = iter(range(1, 1000))
        save = self.save_mock()

        run = refresh.refresh(
            search=lambda _: [product(next(counter), 5000) for _ in range(3)],
            save=save,
            sleep=lambda _: None,
        )

        self.assertTrue(run["healthy"])
        self.assertEqual(len(run["ads"]), len(refresh.KEYWORDS) * refresh.PER_KEYWORD)
        self.assertEqual(save.call_args.kwargs, {"deactivate_missing": True})

    def test_keywords_fit_call_limit_and_have_no_spaces(self):
        self.assertLessEqual(len(refresh.KEYWORDS), refresh.MAX_CALLS)
        self.assertFalse([k for k in refresh.KEYWORDS if " " in k])


class AdStoreTests(unittest.TestCase):
    def setUp(self):
        self.col = mock.MagicMock()
        self._saved_col = ad_store._col
        ad_store._col = self.col

    def tearDown(self):
        ad_store._col = self._saved_col

    def matches(self):
        return [c.args[0][0]["$match"] for c in self.col.aggregate.call_args_list]

    def test_get_random_ad_prefers_api_items(self):
        self.col.aggregate.side_effect = [iter([{"ad_id": "cp-1"}])]

        self.assertEqual(ad_store.get_random_ad(), {"ad_id": "cp-1"})
        self.assertEqual(self.matches(), [{"active": True, "source": "coupang_api"}])

    def test_get_random_ad_falls_back_to_any_active_item(self):
        self.col.aggregate.side_effect = [iter([]), iter([{"ad_id": "manual"}])]

        self.assertEqual(ad_store.get_random_ad(), {"ad_id": "manual"})
        self.assertEqual(self.matches(), [{"active": True, "source": "coupang_api"}, {"active": True}])

    def test_get_random_ad_returns_none_when_nothing_active(self):
        self.col.aggregate.side_effect = [iter([]), iter([])]

        self.assertIsNone(ad_store.get_random_ad())

    def test_sync_ads_only_touches_manual_items(self):
        self.col.update_one.return_value = mock.Mock(upserted_id=None, modified_count=1)
        self.col.delete_many.return_value = mock.Mock(deleted_count=0)

        ad_store.sync_ads([{"ad_id": "m1", "title": "수동"}])

        manual_only = {"source": {"$ne": "coupang_api"}}
        self.assertEqual(self.col.update_one.call_args.args[0], {"ad_id": "m1", **manual_only})
        self.assertEqual(self.col.delete_many.call_args.args[0], {"ad_id": {"$nin": ["m1"]}, **manual_only})

    def test_save_api_ads_deactivates_only_missing_api_items_when_asked(self):
        self.col.update_many.return_value = mock.Mock(modified_count=2)
        ads = [{"ad_id": "cp-1"}, {"ad_id": "cp-2"}]

        self.assertEqual(ad_store.save_api_ads(ads, deactivate_missing=False), {"saved": 2, "deactivated": 0})
        self.col.update_many.assert_not_called()

        self.assertEqual(ad_store.save_api_ads(ads, deactivate_missing=True), {"saved": 2, "deactivated": 2})
        self.assertEqual(
            self.col.update_many.call_args.args[0],
            {"source": "coupang_api", "active": True, "ad_id": {"$nin": ["cp-1", "cp-2"]}},
        )
        self.assertEqual(self.col.update_one.call_args.args[0], {"ad_id": "cp-2", "source": "coupang_api"})



class WeeklyAdTests(unittest.TestCase):
    """이번주학식 응답: 식단표 이미지 아래에 상품 카드가 붙고, 상품 조회가 실패해도 이미지는 나간다."""

    AD = {"title": "멀티탭", "description": "5,500원", "link": "https://link.coupang.com/a/x",
          "image_url": "https://static.coupangcdn.com/thumb.jpg"}

    def post_weekly(self, ad_side_effect):
        import app
        app._img_cache.clear()
        app._weekly_image_cache.clear()
        body = {"userRequest": {"utterance": "이번주학식", "user": {"id": "u1"}}}
        with mock.patch.object(app, "get_user_dorm", return_value="mosirae"), \
                mock.patch.object(app, "get_week_data", return_value=({}, datetime.date(2026, 11, 30), {})), \
                mock.patch("image_gen.generate_weekly_image", return_value=b"png"), \
                mock.patch.object(app, "get_random_ad", side_effect=ad_side_effect):
            res = app.app.test_client().post("/api/weekly", json=body)
        return [list(o.keys())[0] for o in res.get_json()["template"]["outputs"]]

    def test_weekly_appends_product_card_below_image(self):
        self.assertEqual(self.post_weekly([self.AD]), ["simpleImage", "basicCard"])

    def test_weekly_sends_image_only_when_ad_lookup_fails(self):
        self.assertEqual(self.post_weekly(RuntimeError("mongo down")), ["simpleImage"])


class ImageResolveTests(unittest.TestCase):
    """카카오 썸네일은 302를 따라가지 않으므로 ads-partners 이미지는 실제 주소로 바꿔 저장한다."""

    SRC = "https://ads-partners.coupang.com/image1/abc"
    REAL = "https://img1a.coupangcdn.com/image/retail/images/x.jpg"

    def test_redirecting_image_is_replaced_with_its_target(self):
        get = mock.Mock(return_value=mock.Mock(status_code=302, headers={"Location": self.REAL}))
        self.assertEqual(refresh.resolve_image_url(self.SRC, get=get), self.REAL)
        self.assertFalse(get.call_args.kwargs["allow_redirects"])

    def test_keeps_original_on_failure_and_skips_other_hosts(self):
        failing = mock.Mock(side_effect=refresh.requests.RequestException("timeout"))
        self.assertEqual(refresh.resolve_image_url(self.SRC, get=failing), self.SRC)
        untouched = mock.Mock()
        self.assertEqual(refresh.resolve_image_url(self.REAL, get=untouched), self.REAL)
        untouched.assert_not_called()


if __name__ == "__main__":
    unittest.main()
