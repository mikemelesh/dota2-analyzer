"""SQLite models for Telegram bot subscribers and sent match notifications."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import BigInteger, Boolean, Column, DateTime, Float, String, Text

from app.db.session import Base


class TelegramSubscriber(Base):
    """Chats subscribed via /start (stored persistently across restarts)."""

    __tablename__ = "telegram_subscribers"

    chat_id = Column(String, primary_key=True, index=True)
    username = Column(String, nullable=True)
    first_name = Column(String, nullable=True)
    chat_type = Column(String, default="private", nullable=False)
    active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class TelegramNotification(Base):
    """Tracks sent prediction & result alerts per match to prevent duplicate spam."""

    __tablename__ = "telegram_notifications"

    match_id = Column(BigInteger, primary_key=True, index=True)
    prediction_sent = Column(Boolean, default=False, nullable=False)
    result_sent = Column(Boolean, default=False, nullable=False)

    predicted_radiant_prob = Column(Float, nullable=True)
    radiant_name = Column(String, nullable=True)
    dire_name = Column(String, nullable=True)
    league_name = Column(String, nullable=True)
    start_time = Column(BigInteger, nullable=True)

    # JSON map: {"<chat_id>": <message_id>} so finish alerts can reply to original prediction
    sent_messages_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
