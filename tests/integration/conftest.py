"""통합 테스트 공통 준비.

실제 백엔드(uvicorn)와 AI 레포의 워커들을 프로세스로 띄우고,
MySQL / Redis / ElasticMQ(SQS 호환) 컨테이너에 붙여서 검증한다.

필요한 것
- 인프라: docker compose -f tests/integration/docker-compose.yml up -d
- AI 워커 테스트: AI_DIR(GeoMemo-AI 체크아웃 경로), AI_PYTHON(그 의존성이 설치된 파이썬)
  둘 중 하나라도 없으면 워커가 필요한 테스트는 skip 된다.
"""
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]

ENV_DEFAULTS = {
    "SECRET_KEY": "itest-only-secret",
    "AWS_REGION": "ap-northeast-2",
    "AWS_DEFAULT_REGION": "ap-northeast-2",
    "AWS_ACCESS_KEY_ID": "itest",
    "AWS_SECRET_ACCESS_KEY": "itest",
    "SQS_ENDPOINT_URL": "http://localhost:9324",
    "REDIS_HOST": "localhost",
    "REDIS_PORT": "6390",
    "REDIS_SSL": "false",
    "DATABASE_URL": "mysql+pymysql://root:itestpw@127.0.0.1:3317/geomemo",
    "AI_DATABASE_URL": "mysql+aiomysql://root:itestpw@127.0.0.1:3317/geomemo",
    # 워커가 빨리 반응하고, poison message 가 금방 DLQ 로 가도록 짧게
    "SQS_WAIT_TIME": "2",
    "SQS_VISIBILITY_TIMEOUT": "10",
    "SQS_MAX_RECEIVE_COUNT": "3",
    "BACKEND_PORT": "8765",
    # 백엔드 스케줄러의 relay 가 테스트 도중 끼어들지 않게 한다 (테스트가 직접 호출)
    "EMOTION_RELAY_INTERVAL_MINUTES": "600",
    "PYTHONUTF8": "1",
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUNBUFFERED": "1",
}
QUEUES = {
    "EMOTION_REQ_QUEUE_URL": "geomemo-emotion-req",
    "INSIGHT_REQ_QUEUE_URL": "geomemo-insight-req",
    "RECO_REQ_QUEUE_URL": "geomemo-reco-req",
    "RECO_RES_QUEUE_URL": "geomemo-reco-res",
    "EMOTION_DLQ_URL": "geomemo-emotion-dlq",
    "INSIGHT_DLQ_URL": "geomemo-insight-dlq",
    "RECO_DLQ_URL": "geomemo-reco-dlq",
}

# 백엔드 모듈은 import 시점에 환경변수를 읽으므로 가장 먼저 채운다
for _k, _v in ENV_DEFAULTS.items():
    os.environ.setdefault(_k, _v)
_queue_base = os.environ["SQS_ENDPOINT_URL"].rstrip("/") + "/000000000000/"
for _k, _name in QUEUES.items():
    os.environ.setdefault(_k, _queue_base + _name)
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

LOG_DIR = Path(os.environ.get("ITEST_LOG_DIR", HERE / ".logs"))
BASE_URL = f"http://127.0.0.1:{os.environ['BACKEND_PORT']}"
AI_DIR = os.environ.get("AI_DIR")
AI_PYTHON = os.environ.get("AI_PYTHON")


def _wait_for(check, timeout, what):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            if check():
                return
        except Exception as e:  # 준비 중에는 연결 오류가 정상
            last = e
        time.sleep(1)
    raise RuntimeError(f"{what} not ready in {timeout}s (last error: {last!r})")


class Services:
    """테스트 중 띄운 프로세스 관리. stop/start 로 워커 장애를 재현한다."""

    def __init__(self):
        self.procs = {}
        self.offsets = {}
        self._logs = []
        LOG_DIR.mkdir(parents=True, exist_ok=True)

    def _spec(self, name):
        backend_env = dict(os.environ)
        ai_env = dict(os.environ, DATABASE_URL=os.environ["AI_DATABASE_URL"], AI_DIR=AI_DIR or "")
        specs = {
            "backend": ([sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1",
                         "--port", os.environ["BACKEND_PORT"]], str(REPO), backend_env),
            "emotion": ([AI_PYTHON, str(HERE / "fake_emotion_worker.py")], AI_DIR, ai_env),
            "insight": ([AI_PYTHON, "-m", "ai.infra.mq_emotion", "insight"], AI_DIR, ai_env),
            "reco": ([AI_PYTHON, "-m", "ai.recommender.mq_recommender_worker"], AI_DIR, ai_env),
        }
        return specs[name]

    def log_path(self, name):
        return LOG_DIR / f"{name}.log"

    def start(self, name):
        cmd, cwd, env = self._spec(name)
        log = open(self.log_path(name), "ab")
        log.write(f"\n===== start {time.strftime('%H:%M:%S')} =====\n".encode())
        log.flush()
        self.offsets[name] = log.tell()
        kwargs = {"start_new_session": True} if os.name != "nt" else {}
        self.procs[name] = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT,
                                            stdin=subprocess.DEVNULL, **kwargs)
        self._logs.append(log)

    def stop(self, name):
        p = self.procs.pop(name, None)
        if not p or p.poll() is not None:
            return
        if os.name == "nt":
            # venv 의 python.exe 는 실제 인터프리터를 자식으로 띄우므로 트리째 종료
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
        else:
            os.killpg(p.pid, signal.SIGTERM)
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            if os.name != "nt":
                os.killpg(p.pid, signal.SIGKILL)
            p.wait(timeout=5)

    def wait_worker_ready(self, name, timeout=120):
        """이번 start 이후에 찍힌 로그에서 컨슈머 시작 줄을 기다린다."""
        def ready():
            if self.procs[name].poll() is not None:
                raise RuntimeError(f"{name} exited, see {self.log_path(name)}")
            with open(self.log_path(name), "rb") as f:
                f.seek(self.offsets[name])
                return b"consuming url=" in f.read()
        _wait_for(ready, timeout, f"worker {name}")

    def stop_all(self):
        for name in list(self.procs):
            self.stop(name)
        for log in self._logs:
            log.close()


@pytest.fixture(scope="session")
def infra():
    """빈 스키마 + 빈 큐 + 빈 Redis 로 시작한다."""
    import boto3
    import redis
    from sqlalchemy import create_engine, text

    server_url = os.environ["DATABASE_URL"].rsplit("/", 1)[0] + "/"

    def mysql_ready():
        with create_engine(server_url).connect() as c:
            c.execute(text("CREATE DATABASE IF NOT EXISTS geomemo CHARACTER SET utf8mb4"))
        return True
    _wait_for(mysql_ready, 180, "mysql")

    from db.database import Base, engine
    from models import model  # noqa: F401  (테이블 등록)
    engine.echo = False
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)

    sqs = boto3.client("sqs", endpoint_url=os.environ["SQS_ENDPOINT_URL"], region_name=os.environ["AWS_REGION"])
    _wait_for(lambda: sqs.list_queues() is not None, 60, "elasticmq")
    for name in QUEUES.values():
        url = sqs.create_queue(QueueName=name)["QueueUrl"]
        sqs.purge_queue(QueueUrl=url)

    r = redis.Redis(host=os.environ["REDIS_HOST"], port=int(os.environ["REDIS_PORT"]))
    _wait_for(r.ping, 60, "redis")
    r.flushdb()
    return {"sqs": sqs, "redis": r, "engine": engine}


@pytest.fixture(scope="session")
def services(infra):
    svc = Services()
    yield svc
    svc.stop_all()


@pytest.fixture(scope="session")
def backend(services):
    services.start("backend")

    def healthy():
        with urllib.request.urlopen(BASE_URL + "/api/health", timeout=3) as r:
            return r.status == 200
    _wait_for(healthy, 120, "backend")
    return BASE_URL


@pytest.fixture(scope="session")
def ai_workers(services, backend):
    if not (AI_DIR and AI_PYTHON):
        pytest.skip("AI_DIR / AI_PYTHON 이 없어 AI 워커가 필요한 테스트를 건너뜀")
    for name in ("emotion", "insight", "reco"):
        services.start(name)
    for name in ("emotion", "insight", "reco"):
        services.wait_worker_ready(name)
    return services
