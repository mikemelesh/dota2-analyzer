"""Standalone entrypoint to run the Telegram bot without uvicorn: `python -m app.bot`."""
from __future__ import annotations

import asyncio
import logging
import signal
import sys

from app.db.session import Base, engine, ensure_snapshot_columns
from app.models import (  # noqa: F401
    HeroStat,
    ItemTimingScenario,
    MatchPredictionSnapshot,
    Team,
    TelegramNotification,
    TelegramSubscriber,
)
from app.services.telegram_bot import TelegramBotRunner


async def _run() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    Base.metadata.create_all(bind=engine)
    ensure_snapshot_columns()

    runner = TelegramBotRunner()
    ok = await runner.start()
    if not ok:
        logging.error(
            "Telegram bot did not start. Set TELEGRAM_BOT_TOKEN in .env and try again."
        )
        sys.exit(1)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass  # Windows event loop uses KeyboardInterrupt

    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await runner.stop()


def main() -> None:
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
