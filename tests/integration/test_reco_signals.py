"""추천 요청에 실리는 컨텍스트(장소 감정 신호 등)와 쿼리 수 검증.

AI 추천기와의 계약 (ai/recommender/schema.py):
- posRatio: 장소의 공개 메모 감정 중 긍정(기쁨·놀람) 비율. 데이터가 없으면 None -> AI 가 중립 0.5 사용
- followedPositiveCount: 그 장소에 긍정 메모를 남긴 팔로우한 작성자 수
"""
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import event

BASE_LAT, BASE_LNG = 35.1796, 129.0756  # 다른 테스트 데이터(서울)와 겹치지 않는 위치


@pytest.fixture(scope="module")
def mq(infra):
    import core.mq as mq_module
    return mq_module


@pytest.fixture(scope="module")
def world(infra):
    from db.database import SessionLocal
    from models import model

    db = SessionLocal()

    def user(tag):
        u = model.UserEntity(email=f"reco_{tag}_{uuid.uuid4().hex[:6]}@example.com", password="x",
                             name=tag[:10], nickname=uuid.uuid4().hex[:8], phone="01000000000")
        db.add(u)
        db.flush()
        return u

    def place(name, d_lat, category="카페"):
        loc = model.LocationEntity(name=name, latitude=BASE_LAT + d_lat, longitude=BASE_LNG + d_lat,
                                   address="부산", category=category)
        db.add(loc)
        db.flush()
        return loc

    def memo(author, loc, public, label=None):
        m = model.MemoEntity(title="t", content="c", is_public=public, user_id=author.user_id,
                             location_id=loc.location_id)
        db.add(m)
        db.flush()
        if label:
            db.add(model.EmotionEntity(memo_id=m.memo_id, emotion_label=label, emotion_score=0.9))
        return m

    me, friend, stranger = user("me"), user("friend"), user("stranger")
    db.add(model.FollowEntity(follower_id=me.user_id, following_id=friend.user_id, is_approved=True))

    cafe = place("후보카페", 0.001)
    memo(friend, cafe, True, "기쁨")
    memo(friend, cafe, True, "놀람")        # 같은 팔로우 작성자의 두 번째 긍정 -> 작성자 수는 1
    memo(stranger, cafe, True, "슬픔")
    memo(stranger, cafe, False, "기쁨")     # 비공개 메모는 장소 신호에 넣지 않는다
    scrapped = memo(friend, cafe, True)    # 분석 전 메모 (감정 없음)

    quiet = place("조용한곳", 0.002)
    memo(stranger, quiet, True)            # 공개 메모는 있지만 분석된 감정이 없음 -> posRatio None

    hidden = place("비공개만", 0.003, category="공원")
    memo(me, hidden, False, "슬픔")         # 내 최근 메모(비공개). 후보는 아니지만 내 취향·최근 감정에 반영

    far = place("먼곳", 0.2)
    memo(stranger, far, True, "기쁨")       # 반경 밖

    db.add(model.MemoScrapEntity(user_id=me.user_id, memo_id=scrapped.memo_id))
    db.commit()
    ids = {"me": me.user_id, "friend": friend.user_id, "cafe": cafe.location_id, "quiet": quiet.location_id,
           "hidden": hidden.location_id, "far": far.location_id}
    yield db, model, place, memo, ids
    db.close()


def _recommend(mq, db, me_id, monkeypatch):
    sent = []
    monkeypatch.setattr(mq, "_publish", lambda url, payload, attributes=None: sent.append(payload))
    # ORM 객체를 넘기면 커밋 뒤 만료된 속성을 다시 읽는 쿼리까지 세게 되므로 id 만 가진 객체를 쓴다
    current_user = SimpleNamespace(user_id=me_id)
    res = mq.recommend_places(user_latitude=BASE_LAT, user_longitude=BASE_LNG, top=5, db=db,
                              current_user=current_user)
    assert res["status"] == "PENDING"
    return sent[0]


def test_place_signals_follow_ai_contract(mq, world, monkeypatch):
    db, _, _, _, ids = world
    payload = _recommend(mq, db, ids["me"], monkeypatch)

    assert {c["placeId"] for c in payload["candidates"]} == {ids["cafe"], ids["quiet"]}
    signals = {s["placeId"]: s for s in payload["context"]["placeSignals"]}
    # 공개 감정 3개(기쁨, 놀람, 슬픔) 중 긍정 2개
    assert signals[ids["cafe"]]["posRatio"] == pytest.approx(0.67)
    assert signals[ids["cafe"]]["followedPositiveCount"] == 1
    assert signals[ids["quiet"]]["posRatio"] is None
    assert signals[ids["quiet"]]["followedPositiveCount"] == 0


def test_user_context(mq, world, monkeypatch):
    db, _, _, _, ids = world
    ctx = _recommend(mq, db, ids["me"], monkeypatch)["context"]
    assert ctx["favCategories"] == {"공원": 1}
    assert ctx["scrapPlaceIds"] == [ids["cafe"]]
    assert ctx["followedUserIds"] == [ids["friend"]]
    assert ctx["recentEmotion"][0]["label"] == "슬픔"


def test_query_count_does_not_grow_with_data(mq, world, monkeypatch, infra):
    db, model, place, memo, ids = world
    engine = infra["engine"]
    count = {"n": 0}

    def on_execute(*_args, **_kwargs):
        count["n"] += 1

    def measure():
        count["n"] = 0
        event.listen(engine, "before_cursor_execute", on_execute)
        try:
            payload = _recommend(mq, db, ids["me"], monkeypatch)
        finally:
            event.remove(engine, "before_cursor_execute", on_execute)
        return count["n"], len(payload["candidates"])

    queries_small, candidates_small = measure()

    stranger = db.get(model.UserEntity, ids["friend"])
    for i in range(15):
        loc = place(f"추가{i}", 0.004 + i * 0.001)
        for label in ("기쁨", "슬픔", "놀람"):
            memo(stranger, loc, True, label)
    db.commit()

    queries_large, candidates_large = measure()
    assert candidates_large == candidates_small + 15
    assert queries_large == queries_small, (queries_small, queries_large)
