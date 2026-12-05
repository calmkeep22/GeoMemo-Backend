import logging
from pathlib import PurePosixPath
from fastapi import APIRouter, Query, HTTPException, Depends
from botocore.exceptions import ClientError
import boto3

from core.deps import get_current_user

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


@router.get("/generate-presigned-get-url")
async def generate_presigned_get_url(
    file_url: str = Query(..., description="조회할 S3 파일 URL"),
    current_user=Depends(get_current_user),  # 로그인한 사용자만 발급 (기존: 누구나 발급 가능)
):
    try:
        # URL에서 파일 이름만 추출
        file_name = PurePosixPath(file_url).name

        presigned_url = s3_client.generate_presigned_url(
            ClientMethod='get_object',
            Params={
                'Bucket': BUCKET_NAME,
                'Key': file_name,
            },
            ExpiresIn=3600  # URL 유효시간 1시간
        )
        return {"url": presigned_url, "file_name": file_name}
    except ClientError as e:
        log.exception("unhandled error")
        raise HTTPException(status_code=500, detail="요청을 처리하는 중 오류가 발생했습니다.")

@router.get("/generate-presigned-url")
async def generate_presigned_url(
    file_name: str = Query(..., description="업로드할 파일명"),
    file_type: str = Query(..., description="파일의 Content-Type"),
    current_user=Depends(get_current_user),  # 로그인한 사용자만 업로드 URL 발급 (기존: 누구나 버킷에 업로드 가능)
):
    # 이미지 외 파일(예: HTML)을 올려 버킷을 악성 파일 호스팅에 쓰는 것을 막는다
    if file_type.lower() not in ALLOWED_UPLOAD_TYPES:
        raise HTTPException(status_code=400, detail="이미지 파일만 업로드할 수 있습니다.")
    # 경로 구분자를 막아 다른 경로(prefix)에 쓰지 못하게 한다
    if not file_name or "/" in file_name or "\\" in file_name or file_name in (".", ".."):
        raise HTTPException(status_code=400, detail="유효하지 않은 파일명입니다.")
    try:
        presigned_url = s3_client.generate_presigned_url(
            ClientMethod='put_object',
            Params={
                'Bucket': BUCKET_NAME,
                'Key': file_name,
                'ContentType': file_type,
            },
            ExpiresIn=3600  # URL 유효시간 1시간
        )
        return {"url": presigned_url}
    except ClientError as e:
        log.exception("unhandled error")
        raise HTTPException(status_code=500, detail="요청을 처리하는 중 오류가 발생했습니다.")
