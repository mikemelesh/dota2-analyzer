from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker, declarative_base

from app.core.config import settings


def normalize_database_url(url: str) -> str:
    """Normalize legacy `postgres://` scheme to SQLAlchemy 2.0 `postgresql://`."""
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://") :]
    return url


_db_url = normalize_database_url(settings.DATABASE_URL)
_is_sqlite = _db_url.startswith("sqlite")

engine = create_engine(
    _db_url,
    connect_args={"check_same_thread": False} if _is_sqlite else {},
    pool_pre_ping=not _is_sqlite,
    **({} if _is_sqlite else {"pool_recycle": 300}),
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def ensure_snapshot_columns() -> None:
    """Idempotently add new snapshot tracking columns to existing SQLite/Postgres DBs."""
    inspector = inspect(engine)
    if "match_prediction_snapshots" not in inspector.get_table_names():
        return
    cols = {c["name"] for c in inspector.get_columns("match_prediction_snapshots")}
    with engine.begin() as conn:
        if "captured_stage" not in cols:
            conn.execute(
                text(
                    "ALTER TABLE match_prediction_snapshots "
                    "ADD COLUMN captured_stage VARCHAR NOT NULL DEFAULT 'post_match'"
                )
            )
        if "baseline_frozen" not in cols:
            conn.execute(
                text(
                    "ALTER TABLE match_prediction_snapshots "
                    "ADD COLUMN baseline_frozen BOOLEAN NOT NULL DEFAULT TRUE"
                )
            )


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
