import logging
from datetime import datetime

from db.database import SessionLocal
from models.model import UserEntity
from core.mq import create_insight_for_user

log = logging.getLogger("geomemo.scheduler")


def daily_job():
    """매일 실행. 지난주 인사이트가 아직 없거나 실패한 사용자만 새로 요청한다.
    (중복 방지는 create_insight_for_user가 담당 → 사실상 사용자당 주 1회)"""
    now_utc = datetime.utcnow()
    created = skipped = failed = 0
    with SessionLocal() as db:
        user_ids = [uid for (uid,) in db.query(UserEntity.user_id).all()]
        for user_id in user_ids:
            try:
                result = create_insight_for_user(user_id, db, now_utc=now_utc)
            except Exception:
                # 한 사용자의 실패가 나머지 사용자 처리를 막지 않도록 한다
                db.rollback()
                failed += 1
                log.exception("[insight] job failed user_id=%s", user_id)
                continue
            if result is None:
                skipped += 1
            else:
                created += 1
    log.info("[insight] daily_job done created=%s skipped=%s failed=%s", created, skipped, failed)
