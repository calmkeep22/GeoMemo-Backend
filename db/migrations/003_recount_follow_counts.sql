-- 팔로우 카운트 재계산 (데이터 보정, 스키마 변경 없음)
-- 이전 코드는 승인 대기 요청에도 카운트를 올리고 승인 시 한 번 더 올렸으며, 거절·회원 삭제 시 내리지 않았다.
-- 새 코드를 배포한 뒤 한 번 실행한다. 승인된 팔로우만 센다. 여러 번 실행해도 결과는 같다.

-- 실행 전 어긋난 사용자 수 확인
SELECT COUNT(*) AS mismatched_users
FROM UserEntity u
WHERE u.follower_count  <> (SELECT COUNT(*) FROM FollowEntity f WHERE f.following_id = u.user_id AND f.is_approved = 1)
   OR u.following_count <> (SELECT COUNT(*) FROM FollowEntity f WHERE f.follower_id  = u.user_id AND f.is_approved = 1);

UPDATE UserEntity u
SET u.follower_count  = (SELECT COUNT(*) FROM FollowEntity f WHERE f.following_id = u.user_id AND f.is_approved = 1),
    u.following_count = (SELECT COUNT(*) FROM FollowEntity f WHERE f.follower_id  = u.user_id AND f.is_approved = 1);
