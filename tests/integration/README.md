# 통합 테스트

실제 백엔드(uvicorn)와 GeoMemo-AI 워커(감정·인사이트·추천)를 프로세스로 띄우고
MySQL / Redis / ElasticMQ(SQS 호환) 위에서 흐름 전체를 검증한다.
감정 모델 추론만 `fake_emotion_worker.py` 의 키워드 규칙으로 대체하고, 큐 처리·DB 저장·DLQ 는 실제 코드다.

| 파일 | 검증 내용 |
|---|---|
| `test_auth_permissions.py` | 메일 인증 전 로그인 차단, 비공개 메모·감정·인사이트·추천 결과의 소유자 검사, presigned URL 인증 |
| `test_mq_flows.py` | 메모 → 감정 분석 → 상태 API, 중복 메시지 멱등성, requestId 로 추천 폴링, 주간 인사이트 생성·중복 방지, 워커 다운 + 메시지 유실 시 relay 재발행, poison message → DLQ |
| `test_entity_fixes.py` | 인증된 계정 재발송 차단·인증 시도 제한·만료, 팔로우 카운트(승인 대기·거절·동시 요청·회원 삭제), 업로드 키 서버 지정·비공개 사진 presigned GET 권한, 닉네임·비밀번호·장소 입력값 검증 |
| `test_logic_fixes.py` | 메모 생성 단일 트랜잭션, 에러 코드 중복 금지, 팔로우 피드의 승인 대기 제외, 빈 목록 200, 토큰 만료 설정, 422 응답에 비밀번호 미노출, 유저 검색 이메일 전체 일치·와일드카드 이스케이프 |
| `test_reco_signals.py` | 추천 요청 컨텍스트가 AI 추천기 계약(posRatio, followedPositiveCount)과 맞는지, 데이터가 늘어도 쿼리 수가 일정한지 |

## 실행

```bash
docker compose -f tests/integration/docker-compose.yml up -d

python -m venv .venv-backend && .venv-backend/bin/pip install -r requirements.txt pytest
python -m venv .venv-ai && .venv-ai/bin/pip install -r tests/integration/requirements-ai.txt

AI_DIR=../GeoMemo-AI AI_PYTHON=.venv-ai/bin/python \
  .venv-backend/bin/python -m pytest tests/integration -v
```

- `AI_DIR`, `AI_PYTHON` 이 없으면 AI 워커가 필요한 `test_mq_flows.py` 는 건너뛴다.
- 테스트 시작 시 테스트 DB 스키마를 지우고 다시 만든다. 기본 접속 정보(`conftest.py`)가 테스트 컨테이너를 가리키는지 확인할 것.
- 서비스 로그는 `tests/integration/.logs/` (CI 에서는 실패 시 아티팩트로 업로드).
- CI: `.github/workflows/integration-test.yml`
