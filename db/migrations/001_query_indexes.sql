-- 추천·인사이트 조회용 인덱스 (models/model.py 의 __table_args__ 와 같은 정의)
-- 운영 DB에 한 번 적용한다. MySQL 8.0 은 ALGORITHM=INPLACE 로 테이블 잠금 없이 생성된다.

CREATE INDEX ix_location_lat_lng ON LocationEntity (latitude, longitude) ALGORITHM=INPLACE LOCK=NONE;

-- 최근 메모 조회, 주간 인사이트의 사용자별 기간 집계
CREATE INDEX ix_memo_user_created ON MemoEntity (user_id, createdAt) ALGORITHM=INPLACE LOCK=NONE;

-- 추천 후보(장소별 공개 메모 수)와 장소별 감정 집계
CREATE INDEX ix_memo_location_public ON MemoEntity (location_id, is_public) ALGORITHM=INPLACE LOCK=NONE;

-- 되돌리기
-- DROP INDEX ix_location_lat_lng ON LocationEntity;
-- DROP INDEX ix_memo_user_created ON MemoEntity;
-- DROP INDEX ix_memo_location_public ON MemoEntity;
