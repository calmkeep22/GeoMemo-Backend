"""인증과 권한(IDOR) 검증. AI 워커 없이 백엔드만으로 돈다."""
import uuid

import pytest

from tests.integration.support import LAT, LNG, PASSWORD, create_memo, http, signup_verified_user


@pytest.fixture(scope="module")
def users(infra, backend):
    engine = infra["engine"]
    return signup_verified_user(engine, "owner"), signup_verified_user(engine, "other")


def test_login_requires_email_verification(backend):
    email = f"itest_unverified_{uuid.uuid4().hex[:6]}@example.com"
    s, _ = http("POST", "/api/auth/signup", body={
        "email": email, "password": PASSWORD, "name": "u", "nickname": uuid.uuid4().hex[:8], "phone": "01000000000"})
    assert s == 201
    s, _ = http("POST", "/api/auth/login", body={"email": email, "password": PASSWORD})
    assert s == 401


def test_private_memo_visible_only_to_owner(users):
    owner, other = users
    memo_id = create_memo(owner["token"], "비밀", "나만 볼 메모", public=False)
    assert http("GET", f"/api/memo/{memo_id}", owner["token"])[0] == 200
    # 존재 여부도 드러내지 않도록 403이 아니라 404
    assert http("GET", f"/api/memo/{memo_id}", other["token"])[0] == 404
    assert http("GET", f"/api/memo/{memo_id}")[0] == 404


def test_public_memo_readable_without_login(users):
    owner, _ = users
    memo_id = create_memo(owner["token"], "공개", "모두가 볼 메모")
    assert http("GET", f"/api/memo/{memo_id}")[0] == 200


def test_only_owner_can_delete_memo(users):
    owner, other = users
    memo_id = create_memo(owner["token"], "삭제", "지울 메모")
    assert http("POST", f"/api/memo/delete/{memo_id}")[0] == 401
    assert http("POST", f"/api/memo/delete/{memo_id}", other["token"])[0] == 403
    assert http("POST", f"/api/memo/delete/{memo_id}", owner["token"])[0] == 200


def test_emotion_result_only_for_owner(users):
    owner, other = users
    memo_id = create_memo(owner["token"], "감정", "오늘 기분")
    s, b = http("GET", f"/api/memo/{memo_id}/emotion", owner["token"])
    assert s == 200 and b["data"]["status"] in ("PENDING", "DONE")
    assert http("GET", f"/api/memo/{memo_id}/emotion", other["token"])[0] == 404


def test_insight_only_for_owner(users):
    owner, other = users
    assert http("GET", f"/api/mq/insights/{owner['id']}", other["token"])[0] == 403


def test_recommendation_result_only_for_requester(users):
    owner, other = users
    s, b = http("POST", f"/api/mq/recommend?user_latitude={LAT}&user_longitude={LNG}&top=3", owner["token"])
    assert s == 200 and b["status"] == "PENDING" and b["requestId"]
    rid = b["requestId"]
    assert http("GET", f"/api/mq/recommendations/{rid}", owner["token"])[0] == 200
    assert http("GET", f"/api/mq/recommendations/{rid}", other["token"])[0] == 404
    assert http("GET", f"/api/mq/recommendations/{uuid.uuid4()}", owner["token"])[0] == 404


def test_presigned_upload_url_requires_login(backend):
    s, _ = http("GET", "/generate-presigned-url?file_name=a.jpg&file_type=image/jpeg")
    assert s == 401
