"""코드 점검에서 나온 로직 버그 회귀 테스트. AI 워커 없이 백엔드만으로 돈다.

- 메모 생성이 한 트랜잭션: 사진 저장이 실패하면 위치·메모도 남지 않음
- 에러 코드 값 중복 금지 (LOCATION_NOT_FOUND가 USR_003의 별칭이었다)
- "팔로우" 피드에 승인 대기 요청 상대의 메모가 섞이지 않음
- 내 메모·스크랩 목록이 비어 있으면 404가 아니라 빈 목록
- 토큰 만료 시간이 ACCESS_TOKEN_EXPIRE_MINUTES 설정을 따름
- 입력 검증 실패 응답에 요청 본문(비밀번호)이 실리지 않음
- 유저 검색: 이메일은 전체 일치만, 닉네임의 %, _ 는 글자 그대로
"""
from urllib.parse import quote

import pytest
from sqlalchemy.dialects import mysql

from tests.integration.support import create_memo, http, signup_verified_user


@pytest.fixture
def engine(infra, backend):
    return infra["engine"]


@pytest.fixture
def make_user(engine):
    return lambda key: signup_verified_user(engine, key)


def _set_privacy(user, value):
    s, b = http("POST", "/api/user/update-privacy", user["token"], {"privacy_settings": value})
    assert s == 200 and b["success"], (s, b)


# ── DB 없이 확인하는 것 ─────────────────────────────────────────────────────

def test_error_codes_are_unique():
    from exception.exception import ErrorCode
    values = [m.value for m in ErrorCode.__members__.values()]
    assert len(values) == len(set(values))
    assert ErrorCode.LOCATION_NOT_FOUND.name == "LOCATION_NOT_FOUND"


def test_token_expiry_follows_setting(monkeypatch):
    import time
    from core import jwt as core_jwt
    monkeypatch.setattr(core_jwt, "ACCESS_TOKEN_EXPIRE_MINUTES", 5)
    payload = core_jwt.decode_access_token(core_jwt.create_access_token({"sub": "1"}))
    assert 4 * 60 < payload["exp"] - time.time() <= 5 * 60


def test_nickname_search_escapes_wildcards():
    from models.model import UserEntity
    clause = UserEntity.nickname.contains("50%_off", autoescape=True)
    compiled = clause.compile(dialect=mysql.dialect(), compile_kwargs={"literal_binds": True})
    sql_text = str(compiled)
    # mysql 드라이버용으로 %가 %%로 두 번 적힌다. 핵심은 %와 _ 앞에 이스케이프 문자가 붙는 것
    assert "ESCAPE '/'" in sql_text and "50/%%/_off" in sql_text


def test_create_memo_is_atomic(monkeypatch):
    """사진 행 저장이 실패하면 위치·메모까지 모두 롤백돼야 한다 (기존: 커밋 3번이라 위치·메모가 남았다)."""
    from unittest.mock import MagicMock

    from crud import memo as crud_memo
    from schemas.memo import CreateMemoRequest

    db = MagicMock()
    db.commit.side_effect = RuntimeError("photo insert failed")
    monkeypatch.setattr(crud_memo, "is_own_upload", lambda uid, url: True)
    req = CreateMemoRequest(
        title="t", content="c", is_public=True, location_name="카페",
        location_latitude=37.5, location_longitude=127.0, location_address="서울",
        location_category="카페", file_url="users/1/a.jpg")

    with pytest.raises(Exception):
        crud_memo.create_memo(db, 1, req)
    # 커밋은 마지막에 한 번만 시도하고, 실패하면 롤백한다
    assert db.commit.call_count == 1
    db.rollback.assert_called_once()


# ── 백엔드를 띄워 확인하는 것 ───────────────────────────────────────────────

def test_follows_feed_excludes_pending_requests(make_user):
    author, viewer = make_user("semiauth"), make_user("pendview")
    _set_privacy(author, "semi")
    memo_id = create_memo(author["token"], "semi memo", "hello")

    s, b = http("POST", f"/api/user/follow/{author['id']}", viewer["token"])
    assert s == 200 and b["success"], (s, b)

    def feed_ids():
        s, b = http("GET", "/api/memo/all?view_setting=follows", viewer["token"])
        assert s == 200, (s, b)
        return {m["memoId"] for m in b["data"]}

    assert memo_id not in feed_ids()                     # 승인 대기
    assert http("POST", f"/api/user/accept/{viewer['id']}", author["token"])[1]["success"]
    assert memo_id in feed_ids()                         # 승인 후


def test_empty_memo_and_scrap_lists_are_200(make_user):
    user = make_user("emptylst")
    for path in ("/api/memo/", "/api/memo/scrap"):
        s, b = http("GET", path, user["token"])
        assert s == 200, (path, s, b)
        assert b["data"] == []


def test_validation_error_does_not_echo_password(backend):
    secret = "NeverEchoMe123"
    s, b = http("POST", "/api/auth/signup", body={"email": "not-an-email", "password": secret})
    assert s == 422, (s, b)
    assert secret not in str(b)
    assert "body" not in b
    assert all(set(e) <= {"loc", "msg", "type"} for e in b["detail"])


def test_user_search_email_exact_and_wildcards_literal(make_user):
    searcher, target = make_user("searcher"), make_user("target")

    def search(kind, keyword):
        s, b = http("GET", f"/api/user/search?type={kind}&keyword={quote(keyword)}", searcher["token"])
        assert s == 200 and b["success"], (s, b)
        return {u["userId"] for u in b["data"]["users"]}

    # 이메일 일부로는 찾을 수 없고, 전체 주소로만 찾는다
    assert target["id"] not in search("email", "example.com")
    assert search("email", target["email"]) == {target["id"]}
    # "%" 는 와일드카드가 아니라 글자 "%" 로 찾는다 (닉네임에 %가 든 사용자는 없다)
    assert search("nickname", "%") == set()
