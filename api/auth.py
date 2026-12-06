from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from db.database import get_db
from crud import user as crud_user
from schemas.user import UserCreate, UserLogin
from schemas.token import Token
from core.jwt import create_access_token
from core.security import verify_password
from models.model import UserEntity, EmailVerifyEntity
from datetime import datetime, timedelta, timezone
from core.deps import get_current_user
import hmac
import secrets
import smtplib
from email.message import EmailMessage
from core import settings
from dotenv import load_dotenv
load_dotenv()  # .env 파일 로드

router = APIRouter(
    prefix="/api/auth",
    tags=["auth"]
)

# 이메일 인증 정책
VERIFY_CODE_TTL = timedelta(hours=24)          # 메일에 안내한 유효기간과 같아야 한다
VERIFY_MAX_ATTEMPTS = 5                        # 코드 1개당 검증 시도 횟수 (6자리 무차별 대입 방지)
VERIFY_RESEND_COOLDOWN = timedelta(seconds=60) # 같은 계정으로 메일 재발송 최소 간격


def _naive_utc(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _latest_verify(db: Session, user_id: int) -> EmailVerifyEntity | None:
    return db.query(EmailVerifyEntity)        .filter(EmailVerifyEntity.user_id == user_id)        .order_by(EmailVerifyEntity.requested_at.desc(), EmailVerifyEntity.verify_id.desc())        .first()

# --- Gmail SMTP 발송 헬퍼 ---
def send_email_gmail(to_email: str, subject: str, body: str):
    smtp_user = settings.SMTP_USER
    smtp_pass = settings.SMTP_PASS
    smtp_host = settings.SMTP_HOST
    smtp_port = settings.SMTP_PORT

    if not smtp_user or not smtp_pass:
        print("[WARN] SMTP_USER/SMTP_PASS not set. Skipping real email send.")
        print(f"[MOCK] {to_email} → {subject}\n{body}")
        return

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = to_email
    msg.set_content(body)

    with smtplib.SMTP(smtp_host, smtp_port) as s:
        s.ehlo()
        s.starttls()
        s.login(smtp_user, smtp_pass)
        s.send_message(msg)

@router.post("/signup", status_code=status.HTTP_201_CREATED)
def signup(user: UserCreate, db: Session = Depends(get_db)):
    # 이메일 중복 체크
    existing_user = crud_user.get_user_by_email(db, user.email)
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="이미 등록된 이메일입니다."
        )

    # 사용자 생성
    new_user = crud_user.create_user(db, user)

    # 응답 반환
    return {
        "message": "회원가입 완료",
        "user_id": new_user.user_id,
        "email": new_user.email
    }

# --- /login 교체: 이메일 인증 필수 + 24시간 만료 시 탈퇴 처리 ---
@router.post("/login", response_model=Token)
def login(user_data: UserLogin, db: Session = Depends(get_db)):
    user_db: UserEntity = crud_user.get_user_by_email(db, user_data.email)
    if not user_db or not verify_password(user_data.password, user_db.password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    # 최신 인증 상태 조회 (단일 레코드 정책 기준)
    entry = _latest_verify(db, user_db.user_id)

    # (1) 인증 엔트리가 없거나, 인증이 완료되지 않았다면 로그인 거부 (is_verified가 NULL인 행도 미인증으로 본다)
    if not entry or not entry.is_verified:
        # (2) 미인증 상태이고, 최초(또는 최근) 요청 시점으로부터 24시간 경과 시 회원 삭제
        if entry and entry.requested_at and (datetime.utcnow() - _naive_utc(entry.requested_at)) >= VERIFY_CODE_TTL:
            try:
                # 관련 인증 레코드 삭제
                db.query(EmailVerifyEntity).filter(EmailVerifyEntity.user_id == user_db.user_id).delete(synchronize_session=False)
                # 유저 삭제
                db.delete(user_db)
                db.commit()
            except Exception:
                db.rollback()
                raise HTTPException(status_code=500, detail="만료 처리 중 오류가 발생했습니다.")
            # 24시간 경과 알림
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="이메일 인증 요청 후 24시간이 지나 가입이 만료되었습니다. 다시 회원가입을 진행해주세요."
            )

        # 24시간 이내라면 단순히 인증 필요 안내
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="이메일 인증이 완료되지 않았습니다. 메일함에서 인증을 완료해주세요."
        )

    # (인증 완료) → 토큰 발급
    token = create_access_token(data={"sub": str(user_db.user_id)})
    return {"access_token": token, "token_type": "bearer"}


@router.get("/me")
def get_my_profile(current_user: UserEntity = Depends(get_current_user)):
    return {
        "user_id": current_user.user_id,
        "email": current_user.email,
        "name": current_user.name,
        "nickname": current_user.nickname,
        "phone": current_user.phone,
        "profile_image_url": current_user.profile_image_url,
        "privacy_settings": current_user.privacy_settings,
        "view_settings": current_user.view_settings
    }

# --- /send-mail ---
@router.post("/send-mail")
def send_mail(email: str, db: Session = Depends(get_db)):
    user = crud_user.get_user_by_email(db, email)
    if not user:
        raise HTTPException(status_code=404, detail="해당 이메일로 등록된 유저가 없습니다.")

    latest = _latest_verify(db, user.user_id)
    # 인증이 끝난 계정의 기록을 미인증으로 바꾸면, 이메일만 아는 사람이 로그인을 막고
    # 24시간 뒤 로그인 시도 때 계정이 삭제되게 만들 수 있다 → 인증된 계정은 재발송하지 않는다
    if latest and latest.is_verified:
        raise HTTPException(status_code=400, detail="이미 이메일 인증이 완료된 계정입니다.")

    now = datetime.utcnow()
    if latest and latest.requested_at and now - _naive_utc(latest.requested_at) < VERIFY_RESEND_COOLDOWN:
        raise HTTPException(status_code=429, detail="인증 메일은 잠시 후 다시 요청해주세요.")

    # 6자리 숫자 코드 (예측 가능한 random 대신 secrets 사용)
    code = f"{secrets.randbelow(900000) + 100000}"

    # 재발급 시 기존 미인증 코드는 무효화
    db.query(EmailVerifyEntity).filter(
        EmailVerifyEntity.user_id == user.user_id,
        EmailVerifyEntity.is_verified.isnot(True),
    ).delete(synchronize_session=False)

    db.add(EmailVerifyEntity(
        user_id=user.user_id,
        verification_code=int(code),
        is_verified=False,
        attempt_count=0,
        requested_at=now,
        verified_at=None,
    ))
    db.commit()

    # 실제 이메일 전송 (지메일 SMTP)
    subject = "[GeoMemo] 이메일 인증 코드"
    body = f"""다음 인증코드를 입력해주세요.

인증코드: {code}

본 메일은 인증 요청에 따라 자동 발송되었습니다. (유효기간: 24시간)
"""
    try:
        send_email_gmail(email, subject, body)
    except Exception as e:
        # 발송 실패 시 롤백할지 여부는 정책에 따라. 여기선 코드 저장은 유지하고 경고만.
        print(f"[ERROR] Email send failed: {e}")

    return {"message": "인증코드가 이메일로 전송되었습니다", "email": email}


@router.post("/check-mail")
def check_mail(email: str, code: str, db: Session = Depends(get_db)):
    user = crud_user.get_user_by_email(db, email)
    if not user:
        raise HTTPException(status_code=404, detail="해당 이메일로 등록된 유저가 없습니다.")

    code = code.strip()
    if len(code) != 6 or not code.isdigit():
        raise HTTPException(status_code=400, detail="인증코드는 6자리 숫자입니다.")

    entry = db.query(EmailVerifyEntity).filter(
        EmailVerifyEntity.user_id == user.user_id,
        EmailVerifyEntity.is_verified.isnot(True),
    ).order_by(EmailVerifyEntity.requested_at.desc(), EmailVerifyEntity.verify_id.desc()).first()
    if not entry:
        raise HTTPException(status_code=400, detail="인증 요청이 없거나 이미 인증되었습니다.")

    if entry.requested_at is None or datetime.utcnow() - _naive_utc(entry.requested_at) >= VERIFY_CODE_TTL:
        raise HTTPException(status_code=400, detail="인증코드가 만료되었습니다. 인증코드를 다시 요청해주세요.")

    # 시도 횟수를 먼저 원자적으로 차감한다. 동시에 여러 번 보내도 VERIFY_MAX_ATTEMPTS회를 넘지 못한다.
    claimed = db.query(EmailVerifyEntity).filter(
        EmailVerifyEntity.verify_id == entry.verify_id,
        EmailVerifyEntity.attempt_count < VERIFY_MAX_ATTEMPTS,
    ).update({EmailVerifyEntity.attempt_count: EmailVerifyEntity.attempt_count + 1}, synchronize_session=False)
    db.commit()
    if not claimed:
        raise HTTPException(status_code=429, detail="인증 시도 횟수를 초과했습니다. 인증코드를 다시 요청해주세요.")

    if not hmac.compare_digest(str(entry.verification_code), code):
        raise HTTPException(status_code=400, detail="인증코드가 일치하지 않습니다.")

    db.query(EmailVerifyEntity).filter(
        EmailVerifyEntity.verify_id == entry.verify_id,
        EmailVerifyEntity.is_verified.isnot(True),
    ).update({EmailVerifyEntity.is_verified: True, EmailVerifyEntity.verified_at: datetime.utcnow()},
             synchronize_session=False)
    db.commit()

    return {"message": "이메일 인증이 완료되었습니다", "email": email}
