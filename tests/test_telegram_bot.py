"""Unit tests for the Telegram bot (broadcasts, freeze-on-live, results, commands)."""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.session import Base, get_db
from app.main import app
from app.models.prediction import MatchPredictionSnapshot
from app.models.telegram import TelegramNotification, TelegramSubscriber
from app.services import telegram_bot as tg


class TestTelegramBot(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

    def tearDown(self):
        app.dependency_overrides.clear()
        self.engine.dispose()

    def _make_runner(self) -> tuple[tg.TelegramBotRunner, list[dict]]:
        sent: list[dict] = []
        runner = tg.TelegramBotRunner(token="test-token", session_factory=self.Session)

        async def fake_send(chat_id: str, text: str, *, reply_to_message_id: int | None = None):
            msg_id = 1000 + len(sent)
            sent.append(
                {
                    "chat_id": chat_id,
                    "text": text,
                    "reply_to_message_id": reply_to_message_id,
                    "message_id": msg_id,
                }
            )
            return msg_id

        runner.client.send_message = fake_send  # type: ignore[method-assign]
        return runner, sent

    def test_start_and_stop_subscriptions_and_channel_union(self):
        runner, sent = self._make_runner()
        with patch.object(tg.settings, "TELEGRAM_CHAT_ID", "-100999, -100888"):
            asyncio.run(
                runner.handle_command(
                    {
                        "text": "/start",
                        "chat": {"id": 42, "type": "private"},
                        "from": {"username": "alice", "first_name": "Alice"},
                    }
                )
            )
            with self.Session() as db:
                targets = tg.get_all_target_chat_ids(db)
            self.assertEqual(targets, ["-100999", "-100888", "42"])
            self.assertEqual(len(sent), 1)
            self.assertIn("подписаны", sent[0]["text"])

            asyncio.run(
                runner.handle_command(
                    {
                        "text": "/stop",
                        "chat": {"id": 42, "type": "private"},
                        "from": {"username": "alice", "first_name": "Alice"},
                    }
                )
            )
            with self.Session() as db:
                targets_after = tg.get_all_target_chat_ids(db)
            self.assertEqual(targets_after, ["-100999", "-100888"])

    def test_live_5v5_prediction_and_finish_result_flow_no_duplicates(self):
        runner, sent = self._make_runner()
        heroes_map = {
            str(i): {"id": i, "localized_name": f"Hero{i}"}
            for i in range(1, 11)
        }
        incomplete_game = {
            "match_id": 888001,
            "team_id_radiant": 10,
            "team_id_dire": 20,
            "team_name_radiant": "Team <Alpha>",
            "team_name_dire": "Team & Beta",
            "league_name": "DreamLeague",
            "game_time": 120,
            "radiant_lead": 500,
            "activate_time": 1700000000,
            "deactivate_time": 0,
            "players": [
                {"hero_id": i, "team": 0, "account_id": 100 + i, "name": f"RadP{i}"}
                for i in range(1, 5)  # only 4 radiant picks
            ]
            + [
                {"hero_id": i, "team": 1, "account_id": 200 + i, "name": f"DireP{i}"}
                for i in range(6, 11)
            ],
        }
        complete_game = dict(incomplete_game)
        complete_game["players"] = [
            {"hero_id": i, "team": 0, "account_id": 100 + i, "name": f"RadP{i}"}
            for i in range(1, 6)
        ] + [
            {"hero_id": i, "team": 1, "account_id": 200 + i, "name": f"DireP{i}"}
            for i in range(6, 11)
        ]

        pre_mock = AsyncMock(
            return_value={
                "radiant_win_probability": 0.62,
                "components": {"rating_probability": 0.60, "form_probability": 0.64, "h2h_probability": None},
            }
        )
        draft_mock = AsyncMock(
            return_value={
                "radiant_win_probability": 0.68,
                "radiant_pick_scores": [],
                "dire_pick_scores": [],
                "radiant_pick_breakdown": [],
                "dire_pick_breakdown": [],
                "draft_matchup_wr": None,
            }
        )

        with (
            patch.object(tg.settings, "TELEGRAM_CHAT_ID", "-100123"),
            patch.object(tg.settings, "TELEGRAM_MIN_CONFIDENCE", 0.0),
            patch.object(tg, "get_heroes_constants", new=AsyncMock(return_value=heroes_map)),
            patch.object(tg, "get_match", new=AsyncMock(side_effect=RuntimeError("should not call"))),
            patch.object(tg, "prematch_win_probability", new=pre_mock),
            patch.object(tg, "draft_win_probability", new=draft_mock),
        ):
            # 1. Incomplete draft (4v5) -> nothing sent
            with (
                patch.object(tg, "get_live_games", new=AsyncMock(return_value=[incomplete_game])),
                patch.object(tg, "get_pro_matches", new=AsyncMock(return_value=[])),
            ):
                r0 = asyncio.run(runner.process_once())
            self.assertEqual(r0, {"predictions_sent": 0, "results_sent": 0})
            self.assertEqual(len(sent), 0)

            # 2. Complete 5v5 draft -> sends prediction ONCE and freezes live baseline
            with (
                patch.object(tg, "get_live_games", new=AsyncMock(return_value=[complete_game])),
                patch.object(tg, "get_pro_matches", new=AsyncMock(return_value=[])),
            ):
                r1 = asyncio.run(runner.process_once())
                r2 = asyncio.run(runner.process_once())  # idempotent!
            self.assertEqual(r1, {"predictions_sent": 1, "results_sent": 0})
            self.assertEqual(r2, {"predictions_sent": 0, "results_sent": 0})
            self.assertEqual(len(sent), 1)
            pred_msg = sent[0]
            self.assertIn("Team &lt;Alpha&gt;", pred_msg["text"])
            self.assertIn("Team &amp; Beta", pred_msg["text"])
            self.assertIn("Hero1", pred_msg["text"])
            self.assertIn("RadP1", pred_msg["text"])
            self.assertIn("DreamLeague", pred_msg["text"])
            self.assertEqual(pre_mock.await_count, 1)
            self.assertEqual(draft_mock.await_count, 1)

            with self.Session() as db:
                snap = db.get(MatchPredictionSnapshot, 888001)
                self.assertIsNotNone(snap)
                self.assertEqual(snap.captured_stage, "live")
                self.assertTrue(snap.baseline_frozen)
                self.assertFalse(snap.frozen)
                self.assertIsNone(snap.radiant_win)
                frozen_combined = snap.combined_probability

            # 3. Match finishes -> sends result reply, locks snapshot without recalculating
            finished_match = {
                "match_id": 888001,
                "radiant_win": True,
                "radiant_score": 32,
                "dire_score": 18,
                "duration": 2150,
            }
            with (
                patch.object(tg, "get_live_games", new=AsyncMock(return_value=[])),
                patch.object(tg, "get_pro_matches", new=AsyncMock(return_value=[finished_match])),
            ):
                r3 = asyncio.run(runner.process_once())
                r4 = asyncio.run(runner.process_once())  # idempotent!
            self.assertEqual(r3, {"predictions_sent": 0, "results_sent": 1})
            self.assertEqual(r4, {"predictions_sent": 0, "results_sent": 0})
            self.assertEqual(len(sent), 2)
            res_msg = sent[1]
            self.assertEqual(res_msg["reply_to_message_id"], pred_msg["message_id"])
            self.assertIn("Прогноз зашёл", res_msg["text"])
            self.assertIn("1/1 (100.0%)", res_msg["text"])
            # Still never recomputed!
            self.assertEqual(pre_mock.await_count, 1)
            self.assertEqual(draft_mock.await_count, 1)

            with self.Session() as db:
                snap = db.get(MatchPredictionSnapshot, 888001)
                self.assertTrue(snap.frozen)
                self.assertTrue(snap.radiant_win)
                self.assertEqual(snap.combined_probability, frozen_combined)
                notif = db.get(TelegramNotification, 888001)
                self.assertTrue(notif.prediction_sent)
                self.assertTrue(notif.result_sent)

    def test_blocked_subscriber_auto_deactivated(self):
        runner = tg.TelegramBotRunner(token="test-token", session_factory=self.Session)
        with self.Session() as db:
            tg.upsert_subscriber(db, chat_id="555", active=True)

        async def raise_403(chat_id: str, text: str, *, reply_to_message_id: int | None = None):
            raise PermissionError("403")

        runner.client.send_message = raise_403  # type: ignore[method-assign]
        with patch.object(tg.settings, "TELEGRAM_CHAT_ID", None):
            with self.Session() as db:
                asyncio.run(runner._broadcast(db, "hello"))
            with self.Session() as db:
                sub = db.get(TelegramSubscriber, "555")
                self.assertFalse(sub.active)

    def test_bot_status_endpoint(self):
        def override_get_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        client = TestClient(app)
        r = client.get("/api/bot/status")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertIn("running", data)
        self.assertIn("active_subscribers", data)
        self.assertIn("predictions_sent", data)

    def test_postgres_compatibility_url_and_64bit_match_id(self):
        from sqlalchemy import BigInteger
        from app.db.session import normalize_database_url

        self.assertEqual(
            normalize_database_url("postgres://u:p@host/db?sslmode=require"),
            "postgresql://u:p@host/db?sslmode=require",
        )
        self.assertEqual(
            normalize_database_url("sqlite:///./dota2_analyzer.db"),
            "sqlite:///./dota2_analyzer.db",
        )
        # Ensure 9-billion Dota 2 match IDs won't overflow 32-bit Postgres INT4
        self.assertIsInstance(MatchPredictionSnapshot.__table__.c.match_id.type, BigInteger)
        self.assertIsInstance(TelegramNotification.__table__.c.match_id.type, BigInteger)

        big_id = 9170465167
        with self.Session() as db:
            db.add(
                MatchPredictionSnapshot(
                    match_id=big_id,
                    radiant_team_id=10208608,
                    dire_team_id=8965331,
                    start_time=1798297456,
                    prematch_probability=0.55,
                )
            )
            db.add(TelegramNotification(match_id=big_id, prediction_sent=True))
            db.commit()
            self.assertIsNotNone(db.get(MatchPredictionSnapshot, big_id))
            self.assertIsNotNone(db.get(TelegramNotification, big_id))


if __name__ == "__main__":
    unittest.main()
