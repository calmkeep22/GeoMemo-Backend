"""통합 테스트 헬퍼: HTTP 호출, DB 조회, 조건 대기, 큐 깊이."""
import json
import os
import time
import urllib.error
import urllib.request
import uuid

from sqlalchemy import text

BASE_URL = f"http://127.0.0.1:{os.environ['BACKEND_PORT']}"
PASSWORD = "itestpass1234"
LAT, LNG = 37.5665, 126.9780


def http(method, path, token=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE_URL + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw.decode(errors="replace")


def sql(engine, query, **params):
    with engine.begin() as c:
        r = c.execute(text(query), params)
        return r.fetchall() if r.returns_rows else None


def wait(fn, timeout=40, every=1.0):
    """fn 이 참 값을 돌려줄 때까지 기다려 그 값을 반환. 시간 초과면 None."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(every)
    return None


def queue_depth(sqs, url):
    a = sqs.get_queue_attributes(
        QueueUrl=url,
        AttributeNames=["ApproximateNumberOfMessages", "ApproximateNumberOfMessagesNotVisible"],
    )["Attributes"]
    return int(a["ApproximateNumberOfMessages"]) + int(a["ApproximateNumberOfMessagesNotVisible"])


def signup_verified_user(engine, key):
    """가입 후 메일 인증을 DB에서 완료 처리하고 토큰까지 받아온다 (테스트 환경엔 SMTP 가 없다)."""
    suffix = uuid.uuid4().hex[:6]
    email = f"itest_{key}_{suffix}@example.com"
    s, b = http("POST", "/api/auth/signup", body={
        "email": email, "password": PASSWORD, "name": key[:10],
        "nickname": f"{key[:3]}{suffix}", "phone": "01000000000"})
    assert s == 201, (s, b)
    user = {"id": b["user_id"], "email": email}
    sql(engine, "INSERT INTO EmailVerifyEntity (user_id, verification_code, is_verified, requested_at, verified_at) "
                "VALUES (:u, 123456, 1, UTC_TIMESTAMP(), UTC_TIMESTAMP())", u=user["id"])
    s, b = http("POST", "/api/auth/login", body={"email": email, "password": PASSWORD})
    assert s == 200, (s, b)
    user["token"] = b["access_token"]
    return user


def create_memo(token, title, content, public=True, d=0.0, name="테스트카페", category="카페"):
    s, b = http("POST", "/api/memo/", token, {
        "title": title, "content": content, "is_public": public,
        "location_name": name, "location_latitude": LAT + d, "location_longitude": LNG + d,
        "location_address": "서울 중구", "location_category": category, "file_url": ""})
    assert s == 200, (s, b)
    return b["data"]


def memo_emotion(memo_id, token):
    s, b = http("GET", f"/api/memo/{memo_id}/emotion", token)
    return b.get("data") if s == 200 else None


def wait_emotion_done(memo_id, token, timeout=40):
    def done():
        d = memo_emotion(memo_id, token)
        return d if d and d["status"] == "DONE" else None
    return wait(done, timeout)
