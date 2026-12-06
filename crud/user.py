import logging
import re
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from exception.exception import ErrorCode, OperatedException
from models.model import UserEntity as User
from schemas.user import UserCreate, NicknameUpdateResponse, PasswordUpdateResponse, DeleteUserResponse
from core.security import hash_password, verify_password
from datetime import datetime
from models import model
from core.security import hash_password, verify_password  # verify_password 추가

log = logging.getLogger("geomemo.crud.user")

# 컬럼 길이(UserEntity.nickname = VARCHAR(10))와 맞춘다. 더 길면 DB가 거부해 500이 났다
NICKNAME_MAX_LEN = User.__table__.c.nickname.type.length


def is_valid_password(password: str) -> bool:
    """8자 이상, 문자+숫자 포함"""
    return len(password) >= 8 and bool(re.search(r"[A-Za-z]", password)) and bool(re.search(r"\d", password))


def nickname_error(nickname: str) -> str | None:
    if not nickname or not nickname.strip():
        return "닉네임을 입력해주세요."
    if len(nickname) > NICKNAME_MAX_LEN:
        return f"닉네임 길이가 너무 깁니다. (최대 {NICKNAME_MAX_LEN}자)"
    return None

def get_user_by_email(db: Session, email: str) -> User | None:
    return db.query(User).filter(User.email == email).first()

def create_user(db: Session, user: UserCreate) -> User:
    
    # 3. 비밀번호 형식 체크 (예: 8자 이상, 숫자/문자 포함)
    if not is_valid_password(user.password):
        raise OperatedException(
            status_code=400,
            error_code=ErrorCode.USR_003,
            detail="비밀번호 형식이 올바르지 않습니다. (최소 8자, 문자+숫자 포함)"
        )

    # 4. 닉네임 길이 체크
    error = nickname_error(user.nickname)
    if error:
        raise OperatedException(
            status_code=400,
            error_code=ErrorCode.USR_006,
            detail=error
        )

    # 5. 전화번호 형식 체크 (숫자만, 10~11자리)
    if not re.fullmatch(r"\d{10,11}", user.phone):
        raise OperatedException(
            status_code=400,
            error_code=ErrorCode.USR_007,
            detail="전화번호 형식이 올바르지 않습니다."
        )

    # 6. 닉네임 중복 체크
    existing_nickname = db.query(User).filter(User.nickname == user.nickname).first()
    if existing_nickname:
        raise OperatedException(
            status_code=409,
            error_code=ErrorCode.USR_004,
            detail="이미 존재하는 사용자명입니다."
        )

    # 7. 이메일 중복 체크
    existing_email = db.query(User).filter(User.email == user.email).first()
    if existing_email:
        raise OperatedException(
            status_code=409,
            error_code=ErrorCode.USR_005,
            detail="이미 사용 중인 이메일입니다."
        )

    # 8. 사용자 생성
    db_user = User(
        email=user.email,
        password=hash_password(user.password),
        name=user.name,
        nickname=user.nickname,
        phone=user.phone,
    )
    try:
        db.add(db_user)
        db.commit()
        db.refresh(db_user)
    except Exception as e:
        log.exception("unhandled error")
        db.rollback()
        raise OperatedException(
            status_code=500,
            error_code=ErrorCode.USR_999,
            detail="요청을 처리하는 중 오류가 발생했습니다."
        )

    return db_user

def authenticate_user(db: Session, email: str, password: str) -> User | None:
    user = get_user_by_email(db, email)
    if not user:
        return None
    if not verify_password(password, user.password):
        return None
    return user


def update_user_password(db, user_id: int, password: str, new_password: str):
    # 사용자 조회
    user = db.query(model.UserEntity).filter(model.UserEntity.user_id == user_id).first()
    if not user:
        return PasswordUpdateResponse(
            success=False,
            data=None,
            error="사용자를 찾을 수 없습니다."
        )

    # 기존 비밀번호 검증
    if not verify_password(password, user.password):
        return PasswordUpdateResponse(
            success=False,
            data=None,
            error="기존 비밀번호가 일치하지 않습니다."
        )

    if not is_valid_password(new_password):
        return PasswordUpdateResponse(
            success=False,
            data=None,
            error="비밀번호 형식이 올바르지 않습니다. (최소 8자, 문자+숫자 포함)"
        )

    # 새 비밀번호 저장
    user.password = hash_password(new_password)
    user.updatedAt = datetime.now()
    db.commit()
    db.refresh(user)

    # 비밀번호 해시는 응답에 싣지 않는다 (오프라인 대입 공격 재료가 된다)
    return PasswordUpdateResponse(
        success=True,
        data={"updatedAt": user.updatedAt.isoformat()},
        error=None
    )


def update_user_nickname(db: Session, user_id: int, new_nickname: str) -> NicknameUpdateResponse:
    user = db.query(model.UserEntity).filter(model.UserEntity.user_id == user_id).first()
    if not user:
        return NicknameUpdateResponse(success=False, data=None, error="User not found")

    error = nickname_error(new_nickname)
    if error:
        return NicknameUpdateResponse(success=False, data=None, error=error)

    # 가입 때와 같은 중복 검사 (UNIQUE 제약은 마이그레이션 단계에서 추가)
    taken = db.query(User.user_id).filter(User.nickname == new_nickname, User.user_id != user_id).first()
    if taken:
        return NicknameUpdateResponse(success=False, data=None, error="이미 존재하는 사용자명입니다.")

    user.nickname = new_nickname
    user.updatedAt = datetime.now()
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return NicknameUpdateResponse(success=False, data=None, error="이미 존재하는 사용자명입니다.")
    db.refresh(user)

    return NicknameUpdateResponse(
        success=True,
        data={
            "nickname": user.nickname,
            "updatedAt": user.updatedAt.isoformat()
        },
        error=None
    )

def delete_user(user_id: int, db: Session) -> DeleteUserResponse:
    user = db.query(model.UserEntity).filter(model.UserEntity.user_id == user_id).first()
    if not user:
        return DeleteUserResponse(success=False, data=None, error="User not found")

    # 팔로우 행은 DB의 ON DELETE CASCADE로 지워지지만 남는 사용자들의 카운트는 그대로 남는다.
    # 같은 트랜잭션에서 승인된 관계만큼 상대방 카운트를 내린다.
    F = model.FollowEntity
    i_follow = select(F.following_id).where(F.follower_id == user_id, F.is_approved == True)
    follows_me = select(F.follower_id).where(F.following_id == user_id, F.is_approved == True)
    db.query(User).filter(User.user_id.in_(i_follow)).update(
        {User.follower_count: func.greatest(User.follower_count - 1, 0)}, synchronize_session=False)
    db.query(User).filter(User.user_id.in_(follows_me)).update(
        {User.following_count: func.greatest(User.following_count - 1, 0)}, synchronize_session=False)

    db.delete(user)
    db.commit()

    return DeleteUserResponse(success=True, data={"userId": user_id}, error=None)

def get_user_details(db: Session, user_id:int):
    user = db.query(model.UserEntity).filter(model.UserEntity.user_id==user_id).first()
    if not user:
        return None  # 또는 예외 발생
    return {
        "user_id": user.user_id,
        "user_profile": user.profile_image_url,
        "user_privacy": user.privacy_settings,
        "user_nickname": user.nickname,
        "follower_count": user.follower_count,
        "following_count": user.following_count
    }
