"""백엔드 ↔ SQS ↔ AI 워커 흐름 검증. 테스트는 위에서부터 순서대로 실행된다."""
import os
from datetime import datetime, timedelta

import pytest

from tests.integration.support import (
    LAT, LNG, create_memo, http, memo_emotion, queue_depth, signup_verified_user,
    sql, wait, wait_emotion_done,
)

EMOTION_Q = os.environ["EMOTION_REQ_QUEUE_URL"]
EMOTION_DLQ = os.environ["EMOTION_DLQ_URL"]


@pytest.fixture(scope="module")
def mq():
    import core.mq as mq_module
    return mq_module


@pytest.fixture(scope="module")
def ctx(infra, ai_workers):
    engine = infra["engine"]
    return {"engine": engine, "sqs": infra["sqs"],
            "a": signup_verified_user(engine, "writer"), "b": signup_verified_user(engine, "friend")}


def test_memo_emotion_is_analysed_and_exposed(ctx):
    a = ctx["a"]
    memo_id = create_memo(a["token"], "하루", "오늘은 정말 슬프다")
    first = memo_emotion(memo_id, a["token"])
    assert first["status"] in ("PENDING", "DONE")
    done = wait_emotion_done(memo_id, a["token"])
    assert done and done["label"] == "슬픔"
    ctx["sad_memo"] = memo_id


def test_redelivered_emotion_message_is_idempotent(ctx, mq):
    from db.database import SessionLocal
    from models import model
    memo_id = ctx["sad_memo"]
    with SessionLocal() as db:
        memo = db.get(model.MemoEntity, memo_id)
        # at-least-once 전달로 같은 메시지가 여러 번 오는 상황
        assert mq.request_emotion_analysis(memo)
        assert mq.request_emotion_analysis(memo)
    assert wait(lambda: queue_depth(ctx["sqs"], EMOTION_Q) == 0, 30)
    rows = sql(ctx["engine"], "SELECT COUNT(*) FROM EmotionEntity WHERE memo_id=:m", m=memo_id)[0][0]
    assert rows == 1


def test_recommendation_round_trip_by_request_id(ctx):
    a, b = ctx["a"], ctx["b"]
    create_memo(b["token"], "산책", "공원 산책 기쁘다", d=0.002, name="서울광장", category="공원")
    create_memo(b["token"], "전시", "전시 좋았다", d=0.004, name="미술관", category="문화")
    s, body = http("POST", f"/api/mq/recommend?user_latitude={LAT}&user_longitude={LNG}&top=3", a["token"])
    assert s == 200 and body["status"] == "PENDING"
    assert body["candidateCount"] >= 3

    def finished():
        code, r = http("GET", f"/api/mq/recommendations/{body['requestId']}", a["token"])
        return r if code == 200 and r["status"] in ("DONE", "FAILED") else None
    result = wait(finished, 40)
    assert result and result["status"] == "DONE"
    assert len(result["items"]) >= 1


def test_weekly_insight_generated_once_per_week(ctx, mq):
    from db.database import SessionLocal
    a = ctx["a"]
    # 지난주(KST) 메모로 만들어 인사이트 대상이 되게 한다
    start, _ = mq._insight_target_week(datetime.utcnow())
    sql(ctx["engine"], "UPDATE MemoEntity SET createdAt=:t WHERE user_id=:u",
        t=start + timedelta(days=1, hours=3), u=a["id"])
    with SessionLocal() as db:
        created = mq.create_insight_for_user(a["id"], db)
        assert created and str(created["status"]).endswith("PENDING")
        assert mq.create_insight_for_user(a["id"], db) is None  # 같은 주 중복 생성 방지

    def finished():
        code, r = http("GET", f"/api/mq/insights/{a['id']}", a["token"])
        return r if code == 200 and str(r["status"]).endswith(("DONE", "FAILED")) else None
    insight = wait(finished, 60)
    # OPENAI_API_KEY 가 없으면 워커는 규칙 기반 문구로 대체한다
    assert insight and str(insight["status"]).endswith("DONE") and insight["content"]
    assert insight["emotionCount"].get("슬픔", 0) >= 1
    with SessionLocal() as db:
        assert mq.create_insight_for_user(a["id"], db) is None


def test_relay_republishes_lost_emotion_request(ctx, mq, ai_workers):
    a, sqs, engine = ctx["a"], ctx["sqs"], ctx["engine"]
    ai_workers.stop("emotion")
    memo_id = create_memo(a["token"], "걱정", "내일 발표가 불안하다")
    sqs.purge_queue(QueueUrl=EMOTION_Q)  # 발행된 메시지가 사라진 상황을 재현
    assert memo_emotion(memo_id, a["token"])["status"] == "PENDING"

    # 5분이 안 된 메모는 워커가 처리 중일 수 있으니 건드리지 않는다
    mq.republish_pending_emotions()
    assert queue_depth(sqs, EMOTION_Q) == 0

    sql(engine, "UPDATE MemoEntity SET updatedAt = UTC_TIMESTAMP() - INTERVAL 6 MINUTE WHERE memo_id=:m", m=memo_id)
    mq.republish_pending_emotions()
    assert queue_depth(sqs, EMOTION_Q) == 1
    assert int(mq.redis_client.get(f"emotion:retry:{memo_id}") or 0) == 1

    ai_workers.start("emotion")
    ai_workers.wait_worker_ready("emotion")
    done = wait_emotion_done(memo_id, a["token"], 60)
    assert done and done["label"] == "불안"

    mq.republish_pending_emotions()  # 결과가 생긴 메모는 다시 보내지 않는다
    assert queue_depth(sqs, EMOTION_Q) == 0


def test_poison_message_goes_to_dlq_without_blocking(ctx):
    a, sqs, engine = ctx["a"], ctx["sqs"], ctx["engine"]
    sqs.purge_queue(QueueUrl=EMOTION_DLQ)
    poison = create_memo(a["token"], "이상", "POISON 메시지")
    normal = create_memo(a["token"], "정상", "놀라운 하루")

    done = wait_emotion_done(normal, a["token"], 40)
    assert done and done["label"] == "놀람", "다른 메시지는 poison message 와 상관없이 처리돼야 한다"

    assert wait(lambda: queue_depth(sqs, EMOTION_DLQ) >= 1, 90, 3)
    msgs = sqs.receive_message(QueueUrl=EMOTION_DLQ, MessageAttributeNames=["All"],
                               WaitTimeSeconds=1).get("Messages", [])
    assert msgs and msgs[0]["MessageAttributes"]["dead_letter_reason"]["StringValue"].startswith("max_receive_exceeded")
    assert queue_depth(sqs, EMOTION_Q) == 0
    assert sql(engine, "SELECT COUNT(*) FROM EmotionEntity WHERE memo_id=:m", m=poison)[0][0] == 0
