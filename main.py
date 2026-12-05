from contextlib import asynccontextmanager
import logging
import os
import threading
from fastapi import FastAPI
from apscheduler.schedulers.background import BackgroundScheduler
from api import auth, memo, user, system
from fastapi.openapi.utils import get_openapi
from core import mq, s3
from exception.handler import set_error_handlers
from api.scheduler import daily_job  # daily_job 함수 import

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

app = FastAPI()
set_error_handlers(app)

scheduler = BackgroundScheduler()

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 서버 시작 시
    threading.Thread(target=mq.consume_messages, daemon=True).start()
    # 매일 00:10(KST) 실행. 이미 이번 주 인사이트가 있는 사용자는 건너뛰므로 사실상 주 1회 + 실패분 재시도
    scheduler.add_job(daily_job, "cron", hour=0, minute=10, timezone="Asia/Seoul")
    # 감정 분석 결과가 없는 메모 재발행 (간이 outbox relay). 통합 테스트는 직접 호출하려고 간격을 늘린다
    relay_minutes = int(os.getenv("EMOTION_RELAY_INTERVAL_MINUTES", "5"))
    scheduler.add_job(mq.republish_pending_emotions, "interval", minutes=relay_minutes)

 # 테스트용 10초 간격
    scheduler.start()
    print("스케줄러 시작")
    yield
    # 서버 종료 시
    scheduler.shutdown()
    print("스케줄러 종료")

# lifespan 컨텍스트 등록
app.router.lifespan_context = lifespan

# 라우터 등록
app.include_router(auth.router)
app.include_router(user.router)
app.include_router(system.router)
app.include_router(memo.router)
app.include_router(s3.router)
app.include_router(mq.router)

# OpenAPI 커스터마이징
def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    openapi_schema = get_openapi(
        title="GeoMemo API",
        version="1.0.0",
        description="GeoMemo 백엔드 API 문서입니다.",
        routes=app.routes,
    )
    openapi_schema["components"]["securitySchemes"] = {
        "BearerAuth": {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT"
        }
    }
    for path in openapi_schema["paths"].values():
        for operation in path.values():
            operation["security"] = [{"BearerAuth": []}]
    app.openapi_schema = openapi_schema
    return app.openapi_schema

app.openapi = custom_openapi
