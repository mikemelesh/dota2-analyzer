from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    DATABASE_URL: str = "sqlite:///./dota2_analyzer.db"
    OPENDOTA_API_KEY: str | None = None

    LIVE_UPDATE_INTERVAL_SEC: int = 10

    # Telegram bot settings
    TELEGRAM_BOT_TOKEN: str | None = None
    TELEGRAM_CHAT_ID: str | None = None  # optional channel/chat ID (or comma-separated IDs)
    TELEGRAM_BOT_ENABLED: bool = True
    TELEGRAM_POLL_INTERVAL_SEC: int = 45
    TELEGRAM_MIN_CONFIDENCE: float = 0.0  # e.g. 0.55 to alert only when favored >= 55%
    APP_PUBLIC_URL: str | None = None  # optional web UI URL for match links in Telegram


settings = Settings()
