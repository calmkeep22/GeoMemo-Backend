# core/mq.py
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Counter, Optional

import boto3
from fastapi import APIRouter, Depends
import redis
from sqlalchemy import case, distinct, func, or_
from sqlalchemy.orm import Session

from core.deps import get_current_user
from db.database import SessionLocal, get_db
from exception.exception import ErrorCode, OperatedException
from models import model

log = logging.getLogger("geomemo.mq")

router = APIRouter(prefix="/api/mq", tags=["Mq"])

# 추천 결과 보관 시간 (요청 시점의 위치·최근 감정 기준 결과라 짧게 유지)
RECO_TTL_SECONDS = 300

# 감정 모델 라벨(기쁨/놀람/분노/불안/상처/슬픔) 중 긍정으로 보는 것.
# AI 추천기(ai/recommender/recommender.py POSITIVE_LABELS)와 같은 기준이어야 한다.
POSITIVE_EMOTION_LABELS = ("기쁨", "놀람")

# 추천 후보 장소 상한 (반경 안 장소가 아무리 많아도 메시지 크기·AI 처리 시간이 일정하도록)
RECO_MAX_CANDIDATES = 100

# 감정 분석 재발행(간이 outbox) 정책
EMOTION_RETRY_DELAY = timedelta(minutes=5)   # 이 시간 동안 결과가 없으면 재발행 대상
EMOTION_RETRY_WINDOW = timedelta(hours=24)   # 이 시간이 지나도 결과가 없으면 FAILED
EMOTION_MAX_REPUBLISH = 3                    # 메모당 최대 재발행 횟수

# ── ENV (SQS & Redis) ─────────────────────────────────────────────────────────
AWS_REGION = os.getenv("AWS_REGION", "ap-northeast-2")
EMOTION_REQ_QUEUE_URL = os.getenv("EMOTION_REQ_QUEUE_URL")
INSIGHT_REQ_QUEUE_URL = os.getenv("INSIGHT_REQ_QUEUE_URL")
RECO_REQ_QUEUE_URL    = os.getenv("RECO_REQ_QUEUE_URL")
RECO_RES_QUEUE_URL    = os.getenv("RECO_RES_QUEUE_URL")

REDIS_HOST = os.getenv("REDIS_HOST")
REDIS_USER = os.getenv("REDIS_USER")
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD")

if not all([EMOTION_REQ_QUEUE_URL, INSIGHT_REQ_QUEUE_URL, RECO_REQ_QUEUE_URL, RECO_RES_QUEUE_URL]):
    raise RuntimeError("모든 SQS 큐 URL이 필요합니다.")

def _env_flag(name: str, default: bool) -> bool:
    v = os.getenv(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")

# TLS는 기본으로 켜고 서버 인증서도 검증한다 (기존: ssl_cert_reqs=None → 검증 안 함, 중간자 공격에 취약)
# 로컬 개발용 Redis처럼 TLS가 없는 경우에만 REDIS_SSL=false로 끈다.
REDIS_SSL = _env_flag("REDIS_SSL", True)
redis_client = redis.Redis(
    host=REDIS_HOST,
    port=int(os.getenv("REDIS_PORT", "6379")),
    db=0,
    username=REDIS_USER,
    password=REDIS_PASSWORD,
    ssl=REDIS_SSL,
    ssl_cert_reqs="required" if REDIS_SSL else None,
    ssl_check_hostname=REDIS_SSL,
    ssl_ca_certs=os.getenv("REDIS_CA_CERTS"),  # 사설 CA를 쓸 때만 지정, 없으면 시스템 CA 사용
)

# 추천 점수 분해(reason)를 응답에 싣는 디버그 모드. 운영에서는 끈다.
RECO_DEBUG = _env_flag("RECO_DEBUG", False)

sqs_client = boto3.client(
    "sqs",
    region_name=AWS_REGION,
    aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
    aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"),
    endpoint_url=os.getenv("SQS_ENDPOINT_URL") or None,  # 로컬 테스트용 SQS 호환 서버(ElasticMQ 등)
)

# ── SQS 유틸 ────────────────────────────────────────────────────────────────
def _publish(queue_url: str, message: dict, attributes: Optional[dict] = None):
    """SQS로 발행. 실패 시 예외를 그대로 올려 호출부가 처리 방식을 정한다.
    (boto3 기본 재시도 이후에도 실패한 경우)"""
    kwargs = {"QueueUrl": queue_url, "MessageBody": json.dumps(message, ensure_ascii=False)}
    if attributes:
        kwargs["MessageAttributes"] = {
            k: {"DataType": "String", "StringValue": str(v)} for k, v in attributes.items()
        }
    sqs_client.send_message(**kwargs)


# ── 감정 분석 요청 ───────────────────────────────────────────────────────────
def request_emotion_analysis(memo: model.MemoEntity) -> bool:
    """감정 분석 요청을 발행한다. 실패해도 메모 저장은 이미 끝났으므로 예외를 올리지 않는다.
    발행에 실패한 메모는 republish_pending_emotions()가 다시 발행한다."""
    payload = {"userId": memo.user_id, "memoId": memo.memo_id, "content": memo.content}
    try:
        _publish(EMOTION_REQ_QUEUE_URL, payload)
        return True
    except Exception:
        log.exception("[emotion] publish failed memo_id=%s (relay will retry)", memo.memo_id)
        return False


def republish_pending_emotions():
    """간이 outbox relay.
    결과가 없는 메모(감정 행이 없거나 라벨이 비어 있음)를 찾아 다시 발행한다.
    - 발행 자체가 실패한 경우, 워커가 처리 중 메시지를 버린 경우를 모두 복구한다.
    - AI 워커는 memo_id 기준 UPDATE→INSERT라 중복 발행돼도 결과는 한 건만 남는다(멱등).
    - 메모당 재발행 횟수는 Redis 카운터로 EMOTION_MAX_REPUBLISH회로 제한한다."""
    now = datetime.utcnow()  # MemoEntity의 createdAt/updatedAt은 utcnow로 저장된다
    with SessionLocal() as db:
        memos = (
            db.query(model.MemoEntity)
            .outerjoin(model.EmotionEntity, model.EmotionEntity.memo_id == model.MemoEntity.memo_id)
            .filter(
                or_(model.EmotionEntity.emotion_id.is_(None), model.EmotionEntity.emotion_label.is_(None)),
                model.MemoEntity.updatedAt.between(now - EMOTION_RETRY_WINDOW, now - EMOTION_RETRY_DELAY),
            )
            .limit(100)
            .all()
        )
        for memo in memos:
            retry_key = f"emotion:retry:{memo.memo_id}"
            try:
                attempts = redis_client.incr(retry_key)
                if attempts == 1:
                    redis_client.expire(retry_key, int(EMOTION_RETRY_WINDOW.total_seconds()))
                if attempts > EMOTION_MAX_REPUBLISH:
                    continue
            except redis.exceptions.RedisError:
                log.warning("[emotion] retry counter unavailable; republishing memo_id=%s", memo.memo_id)
            request_emotion_analysis(memo)


def emotion_status(memo: model.MemoEntity, emotion: Optional[model.EmotionEntity]) -> str:
    if emotion is not None and emotion.emotion_label:
        return "DONE"
    updated = memo.updatedAt or memo.createdAt
    if updated is not None and updated.tzinfo is not None:
        updated = updated.replace(tzinfo=None)
    if updated is not None and updated < datetime.utcnow() - EMOTION_RETRY_WINDOW:
        return "FAILED"
    return "PENDING"


# ── 추천 응답 컨슈머 (SQS poll, reco.res만) ─────────────────────────────────
def _reco_key(request_id: str) -> str:
    return f"reco:req:{request_id}"


def _handle_reco_response(msg: dict) -> bool:
    """reco.res 메시지 1건 처리. True면 큐에서 삭제, False/예외면 남겨서 재전달받는다."""
    try:
        data = json.loads(msg["Body"])
    except (KeyError, ValueError):
        log.error("[reco] invalid response body -> drop")
        return True

    attrs = msg.get("MessageAttributes") or {}
    request_id = data.get("requestId") or (attrs.get("correlation_id") or {}).get("StringValue")
    if not request_id:
        log.warning("[reco] response without requestId/correlation_id -> drop")
        return True

    key = _reco_key(request_id)
    raw = redis_client.get(key)  # RedisError는 위로 올려 메시지를 지우지 않는다
    if raw is None:
        # TTL이 지난 요청이거나 이 서버가 만든 요청이 아님
        log.info("[reco] stale or unknown requestId=%s -> drop", request_id)
        return True

    pending = json.loads(raw)
    if str(pending.get("userId")) != str(data.get("userId")):
        log.warning("[reco] userId mismatch for requestId=%s -> drop", request_id)
        return True

    record = {
        "status": "DONE" if data.get("status") == "ok" else "FAILED",
        "userId": pending.get("userId"),
        "items": data.get("items") or [],
        "meta": data.get("meta"),
    }
    redis_client.setex(key, RECO_TTL_SECONDS, json.dumps(record, ensure_ascii=False))
    return True


def _consume_reco_responses():
    while True:
        try:
            resp = sqs_client.receive_message(
                QueueUrl=RECO_RES_QUEUE_URL,
                MaxNumberOfMessages=10,
                WaitTimeSeconds=20,
                MessageAttributeNames=["All"],
            )
        except Exception:
            log.exception("[reco] receive failed; retry")
            time.sleep(1.0)
            continue

        for msg in resp.get("Messages", []):
            try:
                done = _handle_reco_response(msg)
            except Exception:
                # Redis 장애 등: 지우지 않으면 visibility timeout 뒤 다시 받는다
                log.exception("[reco] handling failed; will be redelivered")
                continue
            if done:
                try:
                    sqs_client.delete_message(QueueUrl=RECO_RES_QUEUE_URL, ReceiptHandle=msg["ReceiptHandle"])
                except Exception:
                    log.exception("[reco] delete failed; message may be redelivered")

def consume_messages():
    threading.Thread(target=_consume_reco_responses, daemon=True).start()


# ── 인사이트 생성 / 상태 조회 ──────────────────────────────────────────────────
# 주 경계는 한국 시간 월요일 00:00 기준. 메모 시각은 utcnow(naive)로 저장되므로 UTC naive로 변환해 비교한다.
KST = timezone(timedelta(hours=9))  # 한국은 서머타임이 없어 고정 오프셋으로 충분
INSIGHT_PENDING_STALE = timedelta(hours=6)  # 이 시간 넘게 PENDING이면 유실로 보고 다시 생성


def _week_start_utc(at_utc: datetime) -> datetime:
    """at_utc(UTC naive)가 속한 주의 월요일 00:00(KST)을 UTC naive로 반환"""
    kst = at_utc.replace(tzinfo=timezone.utc).astimezone(KST)
    monday = (kst - timedelta(days=kst.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return monday.astimezone(timezone.utc).replace(tzinfo=None)


def _insight_target_week(created_at_utc: datetime):
    """인사이트는 생성 시점 기준 '지난주'를 요약한다. [start, end) 반환"""
    end = _week_start_utc(created_at_utc)
    return end - timedelta(days=7), end


def _naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is not None and dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def create_insight_for_user(user_id: int, db: Session, now_utc: Optional[datetime] = None):
    """지난주 인사이트를 요청한다. 매일 실행해도 안전하도록 중복을 막는다.
    - 이번 주에 이미 DONE이 있거나, 최근 PENDING/PROCESSING이 진행 중이면 건너뜀
    - 지난주 메모가 없으면 GPT 비용을 쓰지 않도록 건너뜀
    - 발행 실패 시 FAILED로 표시 → 다음 실행 때 다시 시도
    """
    now_utc = now_utc or datetime.utcnow()
    this_week = _week_start_utc(now_utc)
    start, end = _insight_target_week(now_utc)

    recent = (
        db.query(model.InsightEntity)
        .filter(model.InsightEntity.user_id == user_id, model.InsightEntity.createdAt >= this_week)
        .all()
    )
    for ins in recent:
        if ins.status == model.InsightStatus.DONE:
            return None
        if ins.status in (model.InsightStatus.PENDING, model.InsightStatus.PROCESSING) \
                and _naive_utc(ins.createdAt) > now_utc - INSIGHT_PENDING_STALE:
            return None

    memos = db.query(model.MemoEntity).filter(
        model.MemoEntity.user_id == user_id,
        model.MemoEntity.createdAt >= start,
        model.MemoEntity.createdAt < end,
    ).all()
    if not memos:
        return None

    insight = model.InsightEntity(
        user_id=user_id,
        content="인사이트가 생성되는중이에요",
        status=model.InsightStatus.PENDING,
        createdAt=now_utc,  # 주 계산 기준을 메모와 같은 UTC로 맞춘다 (server_default는 DB 시간대에 의존)
    )
    db.add(insight)
    db.commit()
    db.refresh(insight)

    memo_ids = [m.memo_id for m in memos]
    location_ids = [m.location_id for m in memos if m.location_id]

    emotions = db.query(model.EmotionEntity).filter(model.EmotionEntity.memo_id.in_(memo_ids)).all()
    locations = db.query(model.LocationEntity).filter(model.LocationEntity.location_id.in_(location_ids)).all()

    emotion_map = {e.memo_id: e for e in emotions}
    location_map = {l.location_id: l for l in locations}

    logs = [{
        "timestamp": m.createdAt.isoformat(),
        "label": (emotion_map.get(m.memo_id).emotion_label if emotion_map.get(m.memo_id) else None),
        "score": (emotion_map.get(m.memo_id).emotion_score if emotion_map.get(m.memo_id) else None),
        "category": (location_map.get(m.location_id).category if location_map.get(m.location_id) else None),
        "placeName": (location_map.get(m.location_id).name if location_map.get(m.location_id) else None),
    } for m in memos]

    payload = {"insightId": insight.insight_id, "userId": user_id, "logs": logs}
    try:
        _publish(INSIGHT_REQ_QUEUE_URL, payload)
    except Exception:
        log.exception("[insight] publish failed user_id=%s insight_id=%s", user_id, insight.insight_id)
        insight.status = model.InsightStatus.FAILED
        db.commit()
    return {"insightId": insight.insight_id, "status": insight.status}


@router.get("/insights/{user_id}")
def get_insight_status(user_id: int, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    # 감정 통계는 본인만 조회 가능 (기존 경로는 프론트 호환을 위해 유지)
    if user_id != current_user.user_id:
        raise OperatedException(
            status_code=403,
            error_code=ErrorCode.DENIED_PERMISSION,
            detail="본인의 인사이트만 조회할 수 있습니다."
        )

    insight = (
        db.query(model.InsightEntity)
        .filter(model.InsightEntity.user_id == user_id)
        .order_by(model.InsightEntity.createdAt.desc(), model.InsightEntity.insight_id.desc())
        .first()
    )
    if not insight:
        raise OperatedException(
            status_code=404,
            error_code=ErrorCode.INSIGHT_NOT_FOUND,
            detail="인사이트가 없습니다."
        )

    # 감정 분포도 인사이트 문장과 같은 주(생성 시점의 지난주)로 집계해야 화면이 일관된다
    start, end = _insight_target_week(_naive_utc(insight.createdAt) or datetime.utcnow())
    memos = db.query(model.MemoEntity).filter(
        model.MemoEntity.user_id == user_id,
        model.MemoEntity.createdAt >= start,
        model.MemoEntity.createdAt < end,
    ).all()
    memo_ids = [m.memo_id for m in memos]

    emotions = db.query(model.EmotionEntity).filter(model.EmotionEntity.memo_id.in_(memo_ids)).all()
    emotion_labels = [e.emotion_label for e in emotions if e.emotion_label]
    emotion_count = dict(Counter(emotion_labels))

    return {
        "id": insight.insight_id,
        "status": insight.status,
        "content": insight.content,
        "emotionCount": emotion_count
    }


# ── 장소 추천 API ─────────────────────────────────────────────────────────────
@router.post("/recommend")
def recommend_places(
    user_latitude: float,
    user_longitude: float,
    top: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    # 데이터 양과 상관없이 쿼리 수가 일정하도록(N+1 제거) 집계는 모두 GROUP BY 한 번으로 한다.
    uid = current_user.user_id
    lat_min, lat_max = user_latitude - 0.05, user_latitude + 0.05
    lon_min, lon_max = user_longitude - 0.05, user_longitude + 0.05

    # 후보: 반경 안에서 공개 메모가 있는 장소. 메모가 많은 장소부터 최대 RECO_MAX_CANDIDATES개
    memo_count = func.count(model.MemoEntity.memo_id)
    locations = [
        loc for loc, _ in (
            db.query(model.LocationEntity, memo_count)
            .join(model.MemoEntity, model.MemoEntity.location_id == model.LocationEntity.location_id)
            .filter(
                model.LocationEntity.latitude.between(lat_min, lat_max),
                model.LocationEntity.longitude.between(lon_min, lon_max),
                model.MemoEntity.is_public == True,
            )
            .group_by(model.LocationEntity.location_id)
            .order_by(memo_count.desc(), model.LocationEntity.location_id)
            .limit(RECO_MAX_CANDIDATES)
            .all()
        )
    ]
    location_ids = [loc.location_id for loc in locations]

    candidates = [
        {
            "placeId": loc.location_id,
            "name": loc.name,
            "category": loc.category,
            "latitude": float(loc.latitude or 0),
            "longitude": float(loc.longitude or 0),
        }
        for loc in locations
    ]

    # ── context ──
    # 최근 메모의 감정 (메모 1건 + 감정 조회를 한 번에)
    recent_memo_id = (
        db.query(model.MemoEntity.memo_id)
        .filter(model.MemoEntity.user_id == uid)
        .order_by(model.MemoEntity.createdAt.desc(), model.MemoEntity.memo_id.desc())
        .limit(1)
        .scalar_subquery()
    )
    recent_emotion = [
        {"label": label, "score": score}
        for label, score in db.query(model.EmotionEntity.emotion_label, model.EmotionEntity.emotion_score)
        .filter(model.EmotionEntity.memo_id == recent_memo_id)
        .all()
    ] or None

    # 내가 메모를 남긴 장소 카테고리 분포
    fav_categories = dict(
        db.query(model.LocationEntity.category, func.count(model.MemoEntity.memo_id))
        .join(model.MemoEntity, model.MemoEntity.location_id == model.LocationEntity.location_id)
        .filter(model.MemoEntity.user_id == uid, model.LocationEntity.category.isnot(None))
        .group_by(model.LocationEntity.category)
        .all()
    )

    scrap_place_ids = [
        location_id for (location_id,) in
        db.query(model.MemoEntity.location_id)
        .join(model.MemoScrapEntity, model.MemoScrapEntity.memo_id == model.MemoEntity.memo_id)
        .filter(model.MemoScrapEntity.user_id == uid)
        .distinct()
        .all()
    ]

    followed_user_ids = [
        following_id for (following_id,) in
        db.query(model.FollowEntity.following_id)
        .filter(model.FollowEntity.follower_id == uid, model.FollowEntity.is_approved == True)
        .all()
    ]

    # posRatio: 장소의 "공개" 메모 감정 중 긍정 비율. 분석된 감정이 없으면 None을 보내
    #           AI가 중립값(0.5)을 쓰게 한다 (0.0을 보내면 데이터 없는 장소가 불이익을 받는다).
    # followedPositiveCount: 그 장소에 긍정 메모를 남긴 "팔로우한 작성자" 수 (AI 스키마 정의)
    is_positive = model.EmotionEntity.emotion_label.in_(POSITIVE_EMOTION_LABELS)
    ratio_rows, followed_rows = [], []
    if location_ids:
        ratio_rows = (
            db.query(
                model.MemoEntity.location_id,
                func.count(model.EmotionEntity.emotion_id),
                func.sum(case((is_positive, 1), else_=0)),
            )
            .join(model.EmotionEntity, model.EmotionEntity.memo_id == model.MemoEntity.memo_id)
            .filter(
                model.MemoEntity.location_id.in_(location_ids),
                model.MemoEntity.is_public == True,
                model.EmotionEntity.emotion_label.isnot(None),
            )
            .group_by(model.MemoEntity.location_id)
            .all()
        )
        if followed_user_ids:
            followed_rows = (
                db.query(model.MemoEntity.location_id, func.count(distinct(model.MemoEntity.user_id)))
                .join(model.EmotionEntity, model.EmotionEntity.memo_id == model.MemoEntity.memo_id)
                .filter(
                    model.MemoEntity.location_id.in_(location_ids),
                    model.MemoEntity.is_public == True,
                    model.MemoEntity.user_id.in_(followed_user_ids),
                    is_positive,
                )
                .group_by(model.MemoEntity.location_id)
                .all()
            )
    ratios = {lid: (int(total), int(pos or 0)) for lid, total, pos in ratio_rows}
    followed_pos = {lid: int(n) for lid, n in followed_rows}

    place_signals = []
    for lid in location_ids:
        total, pos = ratios.get(lid, (0, 0))
        place_signals.append({
            "placeId": lid,
            "posRatio": round(pos / total, 2) if total else None,
            "followedPositiveCount": followed_pos.get(lid, 0),
        })

    context = {
        "recentEmotion": recent_emotion,
        "favCategories": fav_categories,
        "scrapPlaceIds": scrap_place_ids,
        "followedUserIds": followed_user_ids,
        "placeSignals": place_signals,
    }

    request_id = str(uuid.uuid4())
    payload = {
        "requestId": request_id,
        "userId": current_user.user_id,
        "top": top,
        "candidates": candidates,
        "context": context,
        "debug": RECO_DEBUG,
    }

    # 1) 발행 전에 PENDING을 먼저 기록해 두어야 응답이 아주 빨리 와도 매칭할 수 있다
    key = _reco_key(request_id)
    try:
        redis_client.setex(key, RECO_TTL_SECONDS,
                           json.dumps({"status": "PENDING", "userId": current_user.user_id}))
    except redis.exceptions.RedisError:
        log.exception("[reco] redis unavailable")
        raise OperatedException(
            status_code=503,
            error_code=ErrorCode.CONNECTION_ERROR,
            detail="추천 요청을 처리할 수 없습니다. 잠시 후 다시 시도해주세요."
        )

    # 2) requestId를 본문과 correlation_id 속성 양쪽에 실어 AI 워커가 응답에 되돌려주게 한다
    try:
        _publish(RECO_REQ_QUEUE_URL, payload, attributes={"correlation_id": request_id})
    except Exception:
        log.exception("[reco] publish failed requestId=%s", request_id)
        try:
            redis_client.delete(key)
        except redis.exceptions.RedisError:
            pass
        raise OperatedException(
            status_code=503,
            error_code=ErrorCode.CONNECTION_ERROR,
            detail="추천 요청을 처리할 수 없습니다. 잠시 후 다시 시도해주세요."
        )

    return {
        "requestId": request_id,
        "status": "PENDING",
        "candidateCount": len(candidates)
    }


# ── 감정 분석 API ───────────────────────────────────────────────────────────
@router.post("/emotion_analysis/{memo_id}")
def emotion_analysis(memo_id: int, db: Session = Depends(get_db), current_user=Depends(get_current_user)):
    """수동 재요청용. 메모 작성 시에는 자동으로 발행된다."""
    memo = db.query(model.MemoEntity).filter_by(memo_id=memo_id).first()
    if not memo or memo.user_id != current_user.user_id:
        raise OperatedException(
            status_code=404,
            error_code=ErrorCode.MEMO_NOT_FOUND,
            detail="해당 메모를 찾을 수 없습니다."
        )
    if not request_emotion_analysis(memo):
        raise OperatedException(
            status_code=503,
            error_code=ErrorCode.CONNECTION_ERROR,
            detail="감정 분석 요청에 실패했습니다. 잠시 후 자동으로 다시 시도됩니다."
        )
    return {"memo_id": memo.memo_id, "queued": True}


# ── 추천 결과 조회 API (requestId 기준 폴링) ─────────────────────────────────
@router.get("/recommendations/{request_id}")
def get_recommendations(request_id: str, current_user=Depends(get_current_user)):
    try:
        raw = redis_client.get(_reco_key(request_id))
    except redis.exceptions.RedisError:
        log.exception("[reco] redis unavailable")
        raise OperatedException(
            status_code=503,
            error_code=ErrorCode.CONNECTION_ERROR,
            detail="추천 결과를 조회할 수 없습니다. 잠시 후 다시 시도해주세요."
        )

    record = json.loads(raw) if raw else None
    # 남의 요청은 존재 여부도 드러내지 않도록 404로 통일
    if record is None or str(record.get("userId")) != str(current_user.user_id):
        raise OperatedException(
            status_code=404,
            error_code=ErrorCode.RECOMMENDATION_NOT_FOUND,
            detail="추천 요청이 없거나 만료되었습니다."
        )

    return {
        "requestId": request_id,
        "status": record.get("status"),   # PENDING | DONE | FAILED
        "items": record.get("items", []),
        "meta": record.get("meta"),
    }
