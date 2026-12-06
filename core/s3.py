import logging
import uuid
from pathlib import PurePosixPath
from urllib.parse import unquote, urlparse
from fastapi import APIRouter, Query, HTTPException, Depends
from botocore.exceptions import ClientError
import boto3
from sqlalchemy import or_
from sqlalchemy.orm import Session

from core.deps import get_current_user
from db.database import get_db
from models.model import MemoEntity, PhotoEntity, UserEntity

log = logging.getLogger("geomemo.s3")

router = APIRouter()

# s3_client는 보통 전역으로 만들거나, Depends로 주입해도 됨
from botocore.config import Config
import boto3, os

BUCKET_NAME = "geomemo"
AWS_REGION  = "ap-northeast-2"

boto_cfg = Config(signature_version="s3v4")
session = boto3.session.Session(region_name=AWS_REGION)
s3_client = session.client("s3", config=boto_cfg)

ALLOWED_UPLOAD_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp", "image/heic", "image/heif"}


# 업로드 키는 서버가 정한다 (확장자도 Content-Type 기준). 클라이언트가 키를 고르면 남의 파일을 덮어쓸 수 있다.
UPLOAD_EXTENSIONS = {
    "image/jpeg": "jpg", "image/png": "png", "image/gif": "gif",
    "image/webp": "webp", "image/heic": "heic", "image/heif": "heif",
}


def upload_key_for(user_id: int, file_type: str) -> str:
    return f"users/{user_id}/{uuid.uuid4().hex}.{UPLOAD_EXTENSIONS[file_type.lower()]}"


def s3_key_from_url(file_url: str) -> str:
    """저장된 URL(https://geomemo.s3.<region>.amazonaws.com/<key>, path-style, 또는 키 자체)에서 S3 키를 꺼낸다."""
    parsed = urlparse(file_url)
    if not parsed.scheme:
        return unquote(file_url).lstrip("/")
    key = unquote(parsed.path).lstrip("/")
    # path-style URL(https://s3.<region>.amazonaws.com/<bucket>/<key>)이면 버킷 이름을 뗀다
    if not parsed.netloc.startswith(f"{BUCKET_NAME}.") and key.startswith(f"{BUCKET_NAME}/"):
        key = key[len(BUCKET_NAME) + 1:]
    return key


DEFAULT_PROFILE_IMAGE = "default_image.jpg"


def is_own_upload(user_id: int, file_url: str) -> bool:
    """이 사용자가 presigned URL로 올린 파일인지. 프로필·메모 사진으로 저장할 URL은 이것만 허용한다.
    (남의 비공개 사진 URL을 자기 프로필·공개 메모에 붙여 조회 권한을 얻는 것을 막는다)"""
    return _in_user_prefix(user_id, s3_key_from_url(file_url))


def _in_user_prefix(user_id: int, key: str) -> bool:
    return key.startswith(f"users/{user_id}/") and ".." not in key.split("/")


def _url_matches(column, file_url: str, key: str):
    return or_(column == file_url, column == key, column.endswith(f"/{key}", autoescape=True))


def can_read_key(db: Session, user_id: int, file_url: str, key: str) -> bool:
    """이 사용자에게 보여줘도 되는 파일인지. 본인 업로드, 누군가의 프로필 사진,
    공개 메모 또는 본인 메모의 사진만 허용한다 (비공개 메모 사진이 파일명만으로 열리지 않도록)."""
    if _in_user_prefix(user_id, key):
        return True
    if db.query(UserEntity.user_id).filter(_url_matches(UserEntity.profile_image_url, file_url, key)).first():
        return True
    return db.query(PhotoEntity.photo_id).join(MemoEntity, MemoEntity.memo_id == PhotoEntity.memo_id).filter(
        _url_matches(PhotoEntity.photo_url, file_url, key),
        or_(MemoEntity.is_public == True, MemoEntity.user_id == user_id),
    ).first() is not None


@router.get("/generate-presigned-get-url")
def generate_presigned_get_url(
    file_url: str = Query(..., description="조회할 S3 파일 URL"),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    key = s3_key_from_url(file_url)
    # 없는 파일과 볼 수 없는 파일을 구분하지 않도록 둘 다 404
    if not key or not can_read_key(db, current_user.user_id, file_url, key):
        raise HTTPException(status_code=404, detail="파일을 찾을 수 없습니다.")
    try:
        presigned_url = s3_client.generate_presigned_url(
            ClientMethod='get_object',
            Params={
                'Bucket': BUCKET_NAME,
                'Key': key,
            },
            ExpiresIn=3600  # URL 유효시간 1시간
        )
        return {"url": presigned_url, "file_name": PurePosixPath(key).name}
    except ClientError as e:
        log.exception("unhandled error")
        raise HTTPException(status_code=500, detail="요청을 처리하는 중 오류가 발생했습니다.")

@router.get("/generate-presigned-url")
async def generate_presigned_url(
    file_name: str = Query(..., description="원본 파일명 (기록용. 실제 저장 키는 서버가 정한다)"),
    file_type: str = Query(..., description="파일의 Content-Type"),
    current_user=Depends(get_current_user),  # 로그인한 사용자만 업로드 URL 발급
):
    # 이미지 외 파일(예: HTML)을 올려 버킷을 악성 파일 호스팅에 쓰는 것을 막는다
    if file_type.lower() not in ALLOWED_UPLOAD_TYPES:
        raise HTTPException(status_code=400, detail="이미지 파일만 업로드할 수 있습니다.")
    # 키는 users/<user_id>/<랜덤>.<확장자>. 프론트는 presigned URL에서 쿼리를 뗀 값을 파일 URL로 저장한다
    key = upload_key_for(current_user.user_id, file_type)
    try:
        presigned_url = s3_client.generate_presigned_url(
            ClientMethod='put_object',
            Params={
                'Bucket': BUCKET_NAME,
                'Key': key,
                'ContentType': file_type,
            },
            ExpiresIn=3600  # URL 유효시간 1시간
        )
        return {"url": presigned_url, "key": key}
    except ClientError as e:
        log.exception("unhandled error")
        raise HTTPException(status_code=500, detail="요청을 처리하는 중 오류가 발생했습니다.")
