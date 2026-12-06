import logging
from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from db.database import get_db
from models.model import FollowEntity, UserEntity
from core.deps import get_current_user
from schemas.follow import FollowActionResponse, FollowListResponse, FollowUserSummary

follow_router = APIRouter(tags=["follow"])  # ✅ prefix 제거

log = logging.getLogger("geomemo.api.follow")

def shift_follow_counts(db: Session, follower_id: int, following_id: int, delta: int):
    """승인된 팔로우 1건이 생기거나(+1) 사라질 때(-1) 양쪽 카운트를 DB에서 원자적으로 바꾼다.
    (ORM 객체의 += 1 은 읽은 값을 다시 쓰는 방식이라 동시 요청 시 갱신이 유실된다)
    잠금 순서를 일정하게 해 교착을 줄이려고 user_id 오름차순으로 갱신한다."""
    columns = {follower_id: UserEntity.following_count, following_id: UserEntity.follower_count}
    for uid in sorted(columns):
        col = columns[uid]
        db.query(UserEntity).filter(UserEntity.user_id == uid).update(
            {col: func.greatest(col + delta, 0)}, synchronize_session=False
        )


def _error(db: Session) -> FollowActionResponse:
    log.exception("unhandled error")
    db.rollback()
    return FollowActionResponse(success=False, error="요청을 처리하는 중 오류가 발생했습니다.")


def _remove_follow(db: Session, follower_id: int, following_id: int) -> bool | None:
    """팔로우 관계를 지우고 승인된 관계였다면 카운트를 내린다. 관계가 없으면 None.
    행을 잠그고 승인 여부를 읽으므로 동시에 들어온 승인·취소와 카운트가 어긋나지 않는다."""
    follow = db.query(FollowEntity).filter_by(
        follower_id=follower_id, following_id=following_id
    ).with_for_update().first()
    if not follow:
        return None
    was_approved = follow.is_approved
    db.delete(follow)
    if was_approved:
        shift_follow_counts(db, follower_id, following_id, -1)
    db.commit()
    return was_approved


@follow_router.post("/follow/{user_id}", response_model=FollowActionResponse)
def follow_user(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: UserEntity = Depends(get_current_user)
):
    if current_user.user_id == user_id:
        return FollowActionResponse(success=False, error="자기 자신은 팔로우할 수 없습니다.")

    target_user = db.query(UserEntity).filter_by(user_id=user_id).first()
    if not target_user:
        return FollowActionResponse(success=False, error="대상 유저가 존재하지 않습니다.")

    existing = db.query(FollowEntity).filter_by(
        follower_id=current_user.user_id,
        following_id=user_id
    ).first()
    if existing:
        return FollowActionResponse(success=False, error="이미 팔로우 요청을 보냈거나 팔로우 중입니다.")

    if target_user.privacy_settings == "closed":
        return FollowActionResponse(success=False, error="해당 유저는 팔로우 요청을 받을 수 없습니다.")

    # open 계정은 바로 승인, semi 계정은 승인 대기. 카운트는 승인된 관계만 센다
    is_approved = target_user.privacy_settings == "open"

    try:
        db.add(FollowEntity(
            follower_id=current_user.user_id,
            following_id=user_id,
            is_approved=is_approved
        ))
        # 복합 PK가 중복 팔로우를 막는다. INSERT가 먼저 실패해야 카운트가 두 번 오르지 않는다
        db.flush()
        if is_approved:
            shift_follow_counts(db, current_user.user_id, user_id, +1)
        db.commit()
        return FollowActionResponse(success=True, error=None)
    except IntegrityError:
        db.rollback()
        return FollowActionResponse(success=False, error="이미 팔로우 요청을 보냈거나 팔로우 중입니다.")
    except Exception:
        return _error(db)


@follow_router.post("/unfollow/{user_id}", response_model=FollowActionResponse)
def unfollow_user(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: UserEntity = Depends(get_current_user)
):
    """내가 보낸 팔로우(승인 대기 포함)를 취소한다."""
    try:
        removed = _remove_follow(db, current_user.user_id, user_id)
    except Exception:
        return _error(db)
    if removed is None:
        db.rollback()
        return FollowActionResponse(success=False, error="팔로우 관계가 존재하지 않습니다.")
    return FollowActionResponse(success=True, error=None)


@follow_router.post("/accept/{user_id}", response_model=FollowActionResponse)
def accept_follow_request(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: UserEntity = Depends(get_current_user)
):
    try:
        # 승인 대기 → 승인으로 실제로 바뀐 경우에만 카운트를 올린다 (중복 승인 요청 방지)
        changed = db.query(FollowEntity).filter(
            FollowEntity.follower_id == user_id,
            FollowEntity.following_id == current_user.user_id,
            FollowEntity.is_approved == False,
        ).update({FollowEntity.is_approved: True}, synchronize_session=False)
        if changed:
            shift_follow_counts(db, user_id, current_user.user_id, +1)
        db.commit()
    except Exception:
        return _error(db)

    if not changed:
        exists = db.query(FollowEntity).filter_by(follower_id=user_id, following_id=current_user.user_id).first()
        if exists:
            return FollowActionResponse(success=False, error="이미 승인된 팔로우입니다.")
        return FollowActionResponse(success=False, error="팔로우 요청이 존재하지 않습니다.")
    return FollowActionResponse(success=True, error=None)


@follow_router.post("/decline/{user_id}", response_model=FollowActionResponse)
def decline_follow_request(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: UserEntity = Depends(get_current_user)
):
    try:
        # 승인 대기 요청만 지운다. 승인 대기 관계는 카운트에 들어 있지 않으므로 카운트는 그대로
        deleted = db.query(FollowEntity).filter(
            FollowEntity.follower_id == user_id,
            FollowEntity.following_id == current_user.user_id,
            FollowEntity.is_approved == False,
        ).delete(synchronize_session=False)
        db.commit()
    except Exception:
        return _error(db)

    if not deleted:
        exists = db.query(FollowEntity).filter_by(follower_id=user_id, following_id=current_user.user_id).first()
        if exists:
            return FollowActionResponse(success=False, error="이미 승인된 팔로우는 거절할 수 없습니다.")
        return FollowActionResponse(success=False, error="팔로우 요청이 존재하지 않습니다.")
    return FollowActionResponse(success=True, error=None)


@follow_router.post("/defollow/{user_id}", response_model=FollowActionResponse)
def defollow_user(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: UserEntity = Depends(get_current_user)
):
    """나를 팔로우하는 사람을 팔로워에서 뺀다."""
    try:
        removed = _remove_follow(db, user_id, current_user.user_id)
    except Exception:
        return _error(db)
    if removed is None:
        db.rollback()
        return FollowActionResponse(success=False, error="해당 유저는 현재 나를 팔로우하고 있지 않습니다.")
    return FollowActionResponse(success=True, error=None)


@follow_router.get("/follows", response_model=FollowListResponse)
def get_followings(
    limit: int = Query(10, le=50),
    offset: int = Query(0),
    db: Session = Depends(get_db),
    current_user: UserEntity = Depends(get_current_user)
):
    try:
        query = db.query(FollowEntity).filter(FollowEntity.follower_id == current_user.user_id)
        total = query.count()

        follows = query.offset(offset).limit(limit).all()

        result = []
        for follow in follows:
            user = db.query(UserEntity).filter_by(user_id=follow.following_id).first()
            result.append({
                "userId": user.user_id,  # ✅ userId 추가
                "email": user.email,
                "nickname": user.nickname,
                "profileImageUrl": user.profile_image_url,
                "status": "approved" if follow.is_approved else "pending"
            })

        return {
            "success": True,
            "data": {
                "users": result,
                "total": total
            },
            "error": None
        }
    except Exception as e:
        log.exception("unhandled error")
        return {
            "success": False,
            "data": None,
            "error": "요청을 처리하는 중 오류가 발생했습니다."
        }


@follow_router.get("/followers", response_model=FollowListResponse)
def get_followers(
    limit: int = Query(10, le=50),
    offset: int = Query(0),
    db: Session = Depends(get_db),
    current_user: UserEntity = Depends(get_current_user)
):
    try:
        query = db.query(FollowEntity).filter(FollowEntity.following_id == current_user.user_id)
        total = query.count()

        follows = query.offset(offset).limit(limit).all()

        result = []
        for follow in follows:
            user = db.query(UserEntity).filter_by(user_id=follow.follower_id).first()
            result.append({
                "userId": user.user_id,  # ✅ userId 추가
                "email": user.email,
                "nickname": user.nickname,
                "profileImageUrl": user.profile_image_url,
                "status": "approved" if follow.is_approved else "pending"
            })

        return {
            "success": True,
            "data": {
                "users": result,
                "total": total
            },
            "error": None
        }
    except Exception as e:
        log.exception("unhandled error")
        return {
            "success": False,
            "data": None,
            "error": "요청을 처리하는 중 오류가 발생했습니다."
        }
