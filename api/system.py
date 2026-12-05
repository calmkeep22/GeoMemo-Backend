import logging
# api/system.py

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import text
from db.database import get_db

log = logging.getLogger("geomemo.api.system")

router = APIRouter(
    prefix="/api",
    tags=["System"]
)

@router.get("/health")
def health_check():
    return {"status": "ok"}

@router.get("/dbhealth")
def db_health_check(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))  # 간단한 연결 테스트
        return {"status": "ok"}
    except Exception as e:
        log.exception("unhandled error")
        raise HTTPException(status_code=500, detail="Database health check failed")
