"""엔티티 점검에서 나온 P0 버그 회귀 테스트. AI 워커 없이 백엔드만으로 돈다.

- 이메일 인증: 인증된 계정 재발송 차단, 시도 횟수 제한, 만료, 재발송 간격, is_verified NULL
- 팔로우 카운트: 승인된 관계만 세고, 중복·동시 요청과 회원 삭제에도 어긋나지 않음
- S3: 업로드 키는 서버가 정하고, 비공개 메모 사진은 볼 권한이 있을 때만 presigned GET 발급
- 닉네임 중복·길이, 비밀번호 변경 응답, 장소 입력값 검증
"""
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.integration.support import LAT, LNG, PASSWORD, http, signup_verified_user, sql

S3_BASE = "https://geomemo.s3.ap-northeast-2.amazonaws.com/"


@pytest.fixture
def engine(infra, backend):
    return infra["engine"]


@pytest.fixture
def make_user(engine):
    return lambda key: signup_verified_user(engine, key)


def _signup_unverified(key):
    suffix = uuid.uuid4().hex[:6]
    email = f"itest_{key}_{suffix}@example.com"
    s, b = http("POST", "/api/auth/signup", body={
        "email": email, "password": PASSWORD, "name": key[:10],
        "nickname": f"{key[:3]}{suffix}", "phone": "01000000000"})
    assert s == 201, (s, b)
    return {"id": b["user_id"], "email": email}


def _login(email, password=PASSWORD):
    return http("POST", "/api/auth/login", body={"email": email, "password": password})


def _issued_code(engine, user_id):
    rows = sql(engine, "SELECT verification_code FROM EmailVerifyEntity WHERE user_id=:u AND is_verified=0", u=user_id)
    assert len(rows) == 1, rows
    return str(rows[0][0])


# ── 이메일 인증 ─────────────────────────────────────────────────────────────

def test_send_mail_cannot_unverify_verified_account(make_user):
    """이메일만 아는 사람이 send-mail로 남의 계정을 미인증 상태로 되돌릴 수 없어야 한다."""
    victim = make_user("victim")
    s, _ = http("POST", f"/api/auth/send-mail?email={victim['email']}")
    assert s == 400
    assert _login(victim["email"])[0] == 200


def test_verify_code_attempts_are_limited(engine):
    user = _signup_unverified("brute")
    assert http("POST", f"/api/auth/send-mail?email={user['email']}")[0] == 200
    code = _issued_code(engine, user["id"])
    wrong = "000000" if code != "000000" else "111111"

    for _ in range(5):
        assert http("POST", f"/api/auth/check-mail?email={user['email']}&code={wrong}")[0] == 400
    # 횟수를 다 쓰면 맞는 코드도 거부
    assert http("POST", f"/api/auth/check-mail?email={user['email']}&code={code}")[0] == 429
    assert _login(user["email"])[0] == 401


def test_verify_code_success_is_one_time(engine):
    user = _signup_unverified("verify")
    assert http("POST", f"/api/auth/send-mail?email={user['email']}")[0] == 200
    code = _issued_code(engine, user["id"])

    assert http("POST", f"/api/auth/check-mail?email={user['email']}&code=abc")[0] == 400  # 기존: 500
    assert http("POST", f"/api/auth/check-mail?email={user['email']}&code={code}")[0] == 200
    assert http("POST", f"/api/auth/check-mail?email={user['email']}&code={code}")[0] == 400
    assert _login(user["email"])[0] == 200


def test_expired_code_is_rejected(engine):
    user = _signup_unverified("expired")
    assert http("POST", f"/api/auth/send-mail?email={user['email']}")[0] == 200
    code = _issued_code(engine, user["id"])
    sql(engine, "UPDATE EmailVerifyEntity SET requested_at = UTC_TIMESTAMP() - INTERVAL 25 HOUR WHERE user_id=:u",
        u=user["id"])
    s, b = http("POST", f"/api/auth/check-mail?email={user['email']}&code={code}")
    assert s == 400 and "만료" in b["detail"]


def test_resend_has_cooldown():
    user = _signup_unverified("resend")
    assert http("POST", f"/api/auth/send-mail?email={user['email']}")[0] == 200
    assert http("POST", f"/api/auth/send-mail?email={user['email']}")[0] == 429


def test_null_verification_state_does_not_allow_login(engine):
    user = _signup_unverified("nullver")
    sql(engine, "INSERT INTO EmailVerifyEntity (user_id, verification_code, is_verified, requested_at) "
                "VALUES (:u, 123456, NULL, UTC_TIMESTAMP())", u=user["id"])
    assert _login(user["email"])[0] == 401


# ── 팔로우 카운트 ───────────────────────────────────────────────────────────

def _counts(user):
    s, b = http("GET", f"/api/user/{user['id']}")
    assert s == 200, (s, b)
    return b["follower_count"], b["following_count"]


def _set_privacy(user, value):
    s, b = http("POST", "/api/user/update-privacy", user["token"], {"privacy_settings": value})
    assert s == 200 and b["success"], (s, b)


def _act(user, action, target):
    s, b = http("POST", f"/api/user/{action}/{target['id']}", user["token"])
    assert s == 200, (s, b)
    return b["success"]


def test_pending_request_is_not_counted_until_accepted(make_user):
    a, b = make_user("fa"), make_user("fb")
    _set_privacy(b, "semi")

    assert _act(a, "follow", b)
    assert _counts(b) == (0, 0) and _counts(a) == (0, 0)   # 기존: 승인 대기인데 +1

    assert _act(b, "accept", a)
    assert _counts(b) == (1, 0) and _counts(a) == (0, 1)   # 기존: 승인 시 한 번 더 올라 2

    assert not _act(b, "accept", a)                          # 중복 승인은 카운트를 바꾸지 않음
    assert _counts(b) == (1, 0)

    assert _act(a, "unfollow", b)
    assert _counts(b) == (0, 0) and _counts(a) == (0, 0)


def test_declined_request_leaves_counts_unchanged(make_user):
    a, b = make_user("da"), make_user("db")
    _set_privacy(b, "semi")
    assert _act(a, "follow", b)
    assert _act(b, "decline", a)
    assert _counts(b) == (0, 0) and _counts(a) == (0, 0)    # 기존: +1이 남음


def test_concurrent_follow_counts_once(make_user):
    a, b = make_user("ca"), make_user("cb")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: http("POST", f"/api/user/follow/{b['id']}", a["token"]), range(8)))
    assert sum(1 for s, body in results if s == 200 and body["success"]) == 1
    assert _counts(b) == (1, 0) and _counts(a) == (0, 1)

    assert _act(b, "defollow", a)
    assert not _act(b, "defollow", a)
    assert _counts(b) == (0, 0) and _counts(a) == (0, 0)


def test_deleting_user_fixes_remaining_users_counts(make_user):
    gone, stay = make_user("gone"), make_user("stay")
    assert _act(gone, "follow", stay) and _act(stay, "follow", gone)
    assert _counts(stay) == (1, 1)

    s, b = http("POST", "/api/user/delete-account", gone["token"])
    assert s == 200 and b["success"], (s, b)
    assert _counts(stay) == (0, 0)


# ── S3 presigned URL ───────────────────────────────────────────────────────

def _upload_url(user, file_name="photo.jpg"):
    s, b = http("GET", f"/generate-presigned-url?file_name={file_name}&file_type=image/jpeg", user["token"])
    assert s == 200, (s, b)
    return S3_BASE + b["key"], b


def _get_url(user, file_url):
    return http("GET", f"/generate-presigned-get-url?file_url={file_url}", user["token"])[0]


def _memo(user, public, file_url):
    return http("POST", "/api/memo/", user["token"], {
        "title": "사진", "content": "사진 메모", "is_public": public,
        "location_name": "테스트카페", "location_latitude": LAT, "location_longitude": LNG,
        "location_address": "서울 중구", "location_category": "카페", "file_url": file_url})


def test_upload_key_is_chosen_by_server(make_user):
    user = make_user("upkey")
    file_url, body = _upload_url(user, file_name="profile_1.jpg")
    assert body["key"].startswith(f"users/{user['id']}/") and body["key"].endswith(".jpg")
    assert "profile_1" not in body["key"]                    # 기존: 클라이언트 파일명이 그대로 키 → 덮어쓰기 가능
    assert body["key"] in body["url"]


def test_private_memo_photo_needs_permission(make_user):
    owner, other = make_user("powner"), make_user("pother")
    private_url, _ = _upload_url(owner)
    public_url, _ = _upload_url(owner)
    assert _memo(owner, False, private_url)[0] == 200
    assert _memo(owner, True, public_url)[0] == 200

    assert _get_url(owner, private_url) == 200
    assert _get_url(other, private_url) == 404               # 기존: 로그인만 하면 발급
    assert _get_url(other, public_url) == 200
    assert _get_url(other, S3_BASE + "anything.jpg") == 404


def test_cannot_borrow_others_file_url(make_user):
    """남의 파일 URL을 내 프로필·공개 메모에 붙여 조회 권한을 얻을 수 없어야 한다."""
    owner, thief = make_user("bowner"), make_user("bthief")
    private_url, _ = _upload_url(owner)
    assert _memo(owner, False, private_url)[0] == 200

    s, b = http("POST", "/api/user/profile-image", thief["token"], {"profile_image_url": private_url})
    assert s == 200 and not b["success"]
    assert _memo(thief, True, private_url)[0] == 400
    assert _get_url(thief, private_url) == 404

    own_url, _ = _upload_url(thief)
    s, b = http("POST", "/api/user/profile-image", thief["token"], {"profile_image_url": own_url})
    assert s == 200 and b["success"]
    assert _get_url(owner, own_url) == 200                   # 프로필 사진은 다른 사용자도 볼 수 있다


# ── 닉네임 / 비밀번호 / 장소 입력값 ─────────────────────────────────────────

def test_nickname_update_checks_duplicates_and_length(engine, make_user):
    a, b = make_user("nicka"), make_user("nickb")
    b_nick = sql(engine, "SELECT nickname FROM UserEntity WHERE user_id=:u", u=b["id"])[0][0]

    s, body = http("POST", "/api/user/update-nickname", a["token"], {"nickname": b_nick})
    assert s == 200 and not body["success"]                  # 기존: 중복 닉네임으로 변경됨
    s, body = http("POST", "/api/user/update-nickname", a["token"], {"nickname": "x" * 11})
    assert s == 200 and not body["success"]                  # 기존: 컬럼 길이 초과로 500


def test_signup_rejects_nickname_longer_than_column():
    s, _ = http("POST", "/api/auth/signup", body={
        "email": f"itest_long_{uuid.uuid4().hex[:6]}@example.com", "password": PASSWORD,
        "name": "long", "nickname": "n" * 11, "phone": "01000000000"})
    assert s == 400


def test_password_update_does_not_return_hash(make_user):
    user = make_user("pwchg")
    s, body = http("POST", "/api/user/update-password", user["token"],
                   {"password": PASSWORD, "new_password": "short"})
    assert s == 200 and not body["success"]

    s, body = http("POST", "/api/user/update-password", user["token"],
                   {"password": PASSWORD, "new_password": "newpass1234"})
    assert s == 200 and body["success"], body
    assert "password" not in body["data"]
    assert _login(user["email"], "newpass1234")[0] == 200


@pytest.mark.parametrize("override", [
    {"location_address": "가" * 41},
    {"location_name": "가" * 21},
    {"location_latitude": 91.0},
    {"location_longitude": -181.0},
])
def test_invalid_location_is_400_not_500(make_user, override):
    user = make_user("loc")
    body = {
        "title": "장소", "content": "장소 검증", "is_public": True,
        "location_name": "테스트카페", "location_latitude": LAT, "location_longitude": LNG,
        "location_address": "서울 중구", "location_category": "카페", "file_url": "", **override}
    assert http("POST", "/api/memo/", user["token"], body)[0] == 400
