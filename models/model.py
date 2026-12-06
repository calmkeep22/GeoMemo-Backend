import enum
from sqlalchemy import Enum
from sqlalchemy import (
    Column, Integer, String, Float, Text, Boolean,
    DateTime, ForeignKey, Double, Index
)
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func, text
from db.database import Base

class InsightStatus(str, enum.Enum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    DONE = "DONE"
    FAILED = "FAILED"

class UserEntity(Base):
    __tablename__ = "UserEntity"

    user_id = Column(Integer, primary_key=True, autoincrement=True, index=True)
    email = Column(String(100), nullable=True)
    password = Column(String(256), nullable=True)
    name = Column(String(10), nullable=True)
    nickname = Column(String(10), nullable=True)
    phone = Column(String(11), nullable=True)
    profile_image_url = Column(String(512), nullable=True, default="default_image.jpg")
    privacy_settings = Column(String(10), nullable=False, default="open")
    view_settings = Column(String(10), nullable=False, default="all")

    createdAt = Column(DateTime(timezone=True), server_default=func.now())
    updatedAt = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    follower_count = Column(Integer, nullable=False, default=0)
    following_count = Column(Integer, nullable=False, default=0)

    memos = relationship("MemoEntity", back_populates="user", cascade="all, delete-orphan", passive_deletes=True)
    memo_scraps = relationship("MemoScrapEntity", back_populates="user", cascade="all, delete-orphan", passive_deletes=True)
    insights = relationship("InsightEntity", back_populates="user", cascade="all, delete-orphan", passive_deletes=True)
    email_verifies = relationship("EmailVerifyEntity", back_populates="user", cascade="all, delete-orphan", passive_deletes=True)
    followers = relationship("FollowEntity", foreign_keys="[FollowEntity.following_id]", back_populates="following", cascade="all, delete-orphan", passive_deletes=True)
    followings = relationship("FollowEntity", foreign_keys="[FollowEntity.follower_id]", back_populates="follower", cascade="all, delete-orphan", passive_deletes=True)


class EmotionEntity(Base):
    __tablename__ = "EmotionEntity"

    emotion_id = Column(Integer, primary_key=True, autoincrement=True, index=True)
    emotion_score = Column(Float, nullable=True)
    emotion_label = Column(String(10), nullable=True)
    memo_id = Column(Integer, ForeignKey("MemoEntity.memo_id", ondelete="CASCADE"), nullable=False)

    memo = relationship("MemoEntity", back_populates="emotions")


class LocationEntity(Base):
    __tablename__ = "LocationEntity"

    location_id = Column(Integer, primary_key=True, autoincrement=True, index=True)
    name = Column(String(20), nullable=True)
    latitude = Column(Double, nullable=True)
    longitude = Column(Double, nullable=True)
    address = Column(String(40), nullable=True)
    category = Column(String(30), nullable=True)
    createdAt = Column(DateTime(timezone=True), server_default=func.now())

    memos = relationship("MemoEntity", back_populates="location", cascade="all, delete-orphan", passive_deletes=True)

    __table_args__ = (
        Index("ix_location_lat_lng", "latitude", "longitude"),  # 추천 반경(위경도 박스) 검색
    )


class MemoScrapEntity(Base):
    __tablename__ = "MemoScrapEntity"

    scrap_id = Column(Integer, primary_key=True, autoincrement=True, index=True)
    createdAt = Column(DateTime(timezone=True), server_default=func.now())
    user_id = Column(Integer, ForeignKey("UserEntity.user_id", ondelete="CASCADE"), nullable=False)
    memo_id = Column(Integer, ForeignKey("MemoEntity.memo_id", ondelete="CASCADE"), nullable=False)

    user = relationship("UserEntity", back_populates="memo_scraps")
    memo = relationship("MemoEntity", back_populates="memo_scraps")


class InsightEntity(Base):
    __tablename__ = "InsightEntity"

    insight_id = Column(Integer, primary_key=True, autoincrement=True, index=True)
    user_id = Column(Integer, ForeignKey("UserEntity.user_id", ondelete="CASCADE"), nullable=False)
    content = Column(Text, nullable=True)
    status = Column(
        Enum(InsightStatus, native_enum=False, length=50),
        nullable=False,
        default=InsightStatus.PENDING.value
    )
    createdAt = Column(DateTime(timezone=True), server_default=func.now())

    user = relationship("UserEntity", back_populates="insights")


class MemoEntity(Base):
    __tablename__ = "MemoEntity"

    memo_id = Column(Integer, primary_key=True, autoincrement=True, index=True)
    title = Column(String(255))
    content = Column(Text, nullable=True)
    createdAt = Column(DateTime(timezone=True), server_default=func.now())
    updatedAt = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    is_public = Column(Boolean, nullable=True)
    user_id = Column(Integer, ForeignKey("UserEntity.user_id", ondelete="CASCADE"), nullable=False)
    location_id = Column(Integer, ForeignKey("LocationEntity.location_id", ondelete="CASCADE"), nullable=False)

    user = relationship("UserEntity", back_populates="memos")
    location = relationship("LocationEntity", back_populates="memos")
    emotions = relationship("EmotionEntity", back_populates="memo", cascade="all, delete-orphan", passive_deletes=True)
    memo_scraps = relationship("MemoScrapEntity", back_populates="memo", cascade="all, delete-orphan", passive_deletes=True)
    photos = relationship("PhotoEntity", back_populates="memo", cascade="all, delete-orphan", passive_deletes=True)

    # 기존 DB에는 db/migrations/001_query_indexes.sql 로 적용한다
    __table_args__ = (
        Index("ix_memo_user_created", "user_id", "createdAt"),        # 최근 메모, 주간 인사이트 집계
        Index("ix_memo_location_public", "location_id", "is_public"),  # 추천 후보·장소 감정 집계
    )


class PhotoEntity(Base):
    __tablename__ = "PhotoEntity"

    photo_id = Column(Integer, primary_key=True, autoincrement=True, index=True)
    photo_url = Column(String(255), nullable=True)
    createdAt = Column(DateTime(timezone=True), server_default=func.now())
    updatedAt = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    memo_id = Column(Integer, ForeignKey("MemoEntity.memo_id", ondelete="CASCADE"), nullable=False)

    memo = relationship("MemoEntity", back_populates="photos")


class EmailVerifyEntity(Base):
    __tablename__ = "EmailVerifyEntity"

    verify_id = Column(Integer, primary_key=True, autoincrement=True, index=True)
    user_id = Column(Integer, ForeignKey("UserEntity.user_id", ondelete="CASCADE"), nullable=False)
    verification_code = Column(Integer, nullable=True)
    is_verified = Column(Boolean, nullable=True)
    # 코드 검증 시도 횟수. 기존 DB에는 db/migrations/002_email_verify_attempts.sql 로 추가한다
    attempt_count = Column(Integer, nullable=False, default=0, server_default=text("0"))
    requested_at = Column(DateTime(timezone=True), server_default=func.now())
    verified_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("UserEntity", back_populates="email_verifies")


class FollowEntity(Base):
    __tablename__ = "FollowEntity"

    follower_id = Column(Integer, ForeignKey("UserEntity.user_id", ondelete="CASCADE"), primary_key=True)
    following_id = Column(Integer, ForeignKey("UserEntity.user_id", ondelete="CASCADE"), primary_key=True)
    is_approved = Column(Boolean, nullable=False, default=False)

    createdAt = Column(DateTime(timezone=True), server_default=func.now())
    updatedAt = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    follower = relationship("UserEntity", foreign_keys=[follower_id], back_populates="followings")
    following = relationship("UserEntity", foreign_keys=[following_id], back_populates="followers")
