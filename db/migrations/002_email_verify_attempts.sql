-- 이메일 인증 코드 검증 시도 횟수 (models/model.py EmailVerifyEntity.attempt_count 와 같은 정의)
-- 이 버전의 백엔드를 배포하기 전에 운영 DB에 한 번 적용한다. 컬럼이 없으면 /api/auth/send-mail, check-mail 이 실패한다.
-- MySQL 8.0 은 마지막 위치에 컬럼을 추가할 때 ALGORITHM=INSTANT 로 테이블 복사 없이 적용된다.

ALTER TABLE EmailVerifyEntity
    ADD COLUMN attempt_count INT NOT NULL DEFAULT 0,
    ALGORITHM=INSTANT;

-- 되돌리기
-- ALTER TABLE EmailVerifyEntity DROP COLUMN attempt_count;
