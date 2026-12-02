from mongo import get_collection

API_SOURCE = "coupang_api"  # refresh_coupang_ads.py 가 넣은 상품의 source 값
_MANUAL_ONLY = {"source": {"$ne": API_SOURCE}}  # source가 없는 문서(ads.json 수동 상품)도 포함

_col = None


def _get_col():
    global _col
    if _col is None:
        _col = get_collection("ads")
        _col.create_index("ad_id", unique=True)
    return _col


def get_random_ad():
    """활성화된 쿠팡 파트너스 상품 중 하나를 무작위로 반환합니다. 없으면 None.

    API로 자동 수집한 상품을 우선하고, 하나도 없을 때만 ads.json 수동 상품을 씁니다.
    """
    col = _get_col()
    for match in ({"active": True, "source": API_SOURCE}, {"active": True}):
        docs = list(col.aggregate([
            {"$match": match},
            {"$sample": {"size": 1}},
        ]))
        if docs:
            return docs[0]
    return None


def list_ads():
    """등록된 모든 상품을 ad_id 순으로 반환합니다."""
    return list(_get_col().find({}, {"_id": 0}).sort("ad_id", 1))


def sync_ads(ads):
    """ads.json 내용으로 컬렉션의 수동 상품을 동기화합니다.

    목록에 있는 상품은 ad_id 기준으로 upsert하고,
    목록에 없는 기존 수동 상품은 삭제해 파일과 DB 상태를 일치시킵니다.
    API로 자동 수집한 상품(source: coupang_api)은 건드리지 않습니다.
    """
    col = _get_col()
    kept_ids = [ad["ad_id"] for ad in ads]
    upserted = 0
    updated = 0

    for ad in ads:
        result = col.update_one({"ad_id": ad["ad_id"], **_MANUAL_ONLY}, {"$set": ad}, upsert=True)
        if result.upserted_id is not None:
            upserted += 1
        elif result.modified_count:
            updated += 1

    removed = col.delete_many({"ad_id": {"$nin": kept_ids}, **_MANUAL_ONLY}).deleted_count
    return {"upserted": upserted, "updated": updated, "removed": removed}


def save_api_ads(ads, deactivate_missing):
    """API로 수집한 상품을 ad_id 기준으로 upsert합니다.

    deactivate_missing이 참이면 이번 목록에 없는 API 상품을 비활성화합니다(삭제하지 않음).
    수동 상품은 건드리지 않습니다.
    """
    col = _get_col()
    for ad in ads:
        # source 조건 덕분에 같은 ad_id의 수동 상품이 있으면 덮어쓰지 않고 중복 키 오류가 납니다.
        col.update_one({"ad_id": ad["ad_id"], "source": API_SOURCE}, {"$set": ad}, upsert=True)

    deactivated = 0
    if deactivate_missing:
        deactivated = col.update_many(
            {"source": API_SOURCE, "active": True, "ad_id": {"$nin": [ad["ad_id"] for ad in ads]}},
            {"$set": {"active": False}},
        ).modified_count
    return {"saved": len(ads), "deactivated": deactivated}


def count_active_by_source():
    """활성 상품 수를 출처별로 셉니다. 예: {"coupang_api": 30, "manual": 14}"""
    counts = _get_col().aggregate([
        {"$match": {"active": True}},
        {"$group": {"_id": {"$ifNull": ["$source", "manual"]}, "count": {"$sum": 1}}},
    ])
    return {row["_id"]: row["count"] for row in counts}
