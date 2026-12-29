from sqlalchemy import BigInteger, Column, Float, String, DateTime, Boolean, Text
from datetime import datetime, timezone

from app.db.session import Base


class MatchPredictionSnapshot(Base):
    """Frozen prediction for a finished match — never recalculated from later team form."""

    __tablename__ = "match_prediction_snapshots"

    match_id = Column(BigInteger, primary_key=True, index=True)
    radiant_team_id = Column(BigInteger, nullable=False)
    dire_team_id = Column(BigInteger, nullable=False)
    start_time = Column(BigInteger, nullable=True)  # unix seconds at match start

    prematch_probability = Column(Float, nullable=False)
    rating_probability = Column(Float, nullable=True)
    form_probability = Column(Float, nullable=True)
    h2h_probability = Column(Float, nullable=True)

    draft_probability = Column(Float, nullable=True)
    combined_probability = Column(Float, nullable=True)
    final_probability = Column(Float, nullable=True)

    radiant_win = Column(Boolean, nullable=True)  # actual outcome if known
    frozen = Column(Boolean, default=True, nullable=False)
    baseline_frozen = Column(Boolean, default=True, nullable=False)
    captured_stage = Column(String, default="post_match", nullable=False)  # live | prematch | post_match
    source = Column(String, default="prematch")  # prematch | live_baseline | full

    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    components_json = Column(Text, nullable=True)  # optional extra JSON
