"""Regression tests for prediction leaks, baseline freezing, and accuracy stats."""
from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.session import Base, ensure_snapshot_columns, get_db
from app.main import app
from app.models.analytics import ItemTimingScenario
from app.models.prediction import MatchPredictionSnapshot
from app.services import combine, draft, live, opendota, prematch


class TestPrematchNoLeak(unittest.TestCase):
    def test_filters_future_self_and_unfinished_matches(self):
        matches = [
            {"match_id": 100, "start_time": 1000, "radiant": True, "radiant_win": True, "opposing_team_id": 2},
            {"match_id": 101, "start_time": 2000, "radiant": True, "radiant_win": None, "opposing_team_id": 2},
            {"match_id": 102, "start_time": 3000, "radiant": False, "radiant_win": False, "opposing_team_id": 2},
            {"match_id": 103, "start_time": 4000, "radiant": True, "radiant_win": True, "opposing_team_id": 2},
        ]
        filtered = prematch._filter_matches_before(
            matches,
            before_start_time=3000,
            exclude_match_id=102,
        )
        self.assertEqual([m["match_id"] for m in filtered], [100])

    def test_empty_filtered_history_does_not_leak_alltime_record(self):
        with (
            patch.object(prematch, "get_team", new=AsyncMock(return_value={"rating": 1500, "wins": 99, "losses": 1})),
            patch.object(prematch, "get_team_matches", new=AsyncMock(return_value=[])),
        ):
            wr, used, _team = asyncio.run(
                prematch.get_team_form(1, before_start_time=1700000000, exclude_match_id=555)
            )
        self.assertEqual(wr, 0.5)
        self.assertEqual(used, [])

    def test_h2h_uses_history_beyond_last_10_games(self):
        # 12 games for radiant: latest 10 are vs team 99, games 11 and 12 are vs dire team 2
        rad_matches = [
            {"match_id": i, "start_time": 5000 - i, "radiant": True, "radiant_win": False, "opposing_team_id": 99}
            for i in range(10)
        ] + [
            {"match_id": 20, "start_time": 1000, "radiant": True, "radiant_win": True, "opposing_team_id": 2},
            {"match_id": 21, "start_time": 900, "radiant": True, "radiant_win": True, "opposing_team_id": 2},
        ]
        dire_matches = [
            {"match_id": 30 + i, "start_time": 5000 - i, "radiant": True, "radiant_win": False, "opposing_team_id": 88}
            for i in range(10)
        ]
        with (
            patch.object(prematch, "get_team", new=AsyncMock(return_value={"rating": 1500})),
            patch.object(
                prematch,
                "get_team_matches",
                new=AsyncMock(side_effect=lambda tid: rad_matches if tid == 1 else dire_matches),
            ),
        ):
            res = asyncio.run(prematch.prematch_win_probability(1, 2, before_start_time=6000, exclude_match_id=999))
        # 2/2 H2H wins shrunk with H2H_PRIOR_GAMES=3.0 -> (2 + 1.5) / 5 = 0.7
        self.assertAlmostEqual(res["components"]["h2h_probability"], 0.7, places=4)


class TestDraftAndOpenDotaNoLeak(unittest.TestCase):
    def test_get_player_heroes_omits_limit_by_default(self):
        mock_get = AsyncMock(return_value=[])
        with patch.object(opendota, "get", new=mock_get):
            asyncio.run(opendota.get_player_heroes(12345))
        args, kwargs = mock_get.call_args
        self.assertEqual(args[0], "/players/12345/heroes")
        self.assertIsNone(args[1])
        self.assertEqual(kwargs["cache_key"], "player_heroes:12345:all")

    def test_find_matches_uses_repeated_query_params(self):
        mock_get = AsyncMock(return_value=[])
        with patch.object(opendota, "get", new=mock_get):
            asyncio.run(opendota.find_matches([5, 1, 3, 2, 4], [10, 6, 8, 7, 9]))
        args, _kwargs = mock_get.call_args
        self.assertEqual(args[0], "/findMatches")
        self.assertIsInstance(args[1], list)
        self.assertEqual(
            args[1],
            [
                ("teamA", 1), ("teamA", 2), ("teamA", 3), ("teamA", 4), ("teamA", 5),
                ("teamB", 6), ("teamB", 7), ("teamB", 8), ("teamB", 9), ("teamB", 10),
            ],
        )

    def test_player_hero_wr_subtracts_current_finished_match(self):
        # Single-game sample where the player JUST won match at start_time=1700000000
        with patch.object(
            draft,
            "get_player_heroes",
            new=AsyncMock(return_value=[{"hero_id": 41, "games": 1, "win": 1, "last_played": 1700000000}]),
        ):
            wr_excluded = asyncio.run(
                draft.get_player_hero_win_rate(
                    111, 41, exclude_match_start_time=1700000000, exclude_match_won=True
                )
            )
            wr_kept = asyncio.run(draft.get_player_hero_win_rate(111, 41))
        self.assertEqual(wr_excluded, 0.5)  # 0 prior games → neutral 0.5
        self.assertGreater(wr_kept, 0.55)

    def test_draft_matchup_uses_teamawin_and_excludes_self(self):
        sample = [
            {"match_id": 999, "teamawin": True, "start_time": 2000},   # self (must exclude)
            {"match_id": 100, "teamawin": False, "start_time": 1000},  # older loss
            {"match_id": 101, "teamawin": False, "start_time": 1200},  # older loss
            {"match_id": 102, "teamawin": True, "start_time": 1500},   # older win
        ]
        with patch.object(draft, "find_matches", new=AsyncMock(return_value=sample)):
            wr, count = asyncio.run(
                draft.get_draft_matchup_win_rate(
                    [1, 2, 3, 4, 5],
                    [6, 7, 8, 9, 10],
                    exclude_match_id=999,
                    before_start_time=2000,
                )
            )
        self.assertEqual(count, 3)
        self.assertAlmostEqual(wr, 1 / 3, places=4)


class TestBaselineFreezeAndStatsAPI(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

        def override_get_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)

    def tearDown(self):
        app.dependency_overrides.clear()
        self.engine.dispose()

    def test_health_route_not_shadowed(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"status": "online"})

    def test_live_baseline_is_frozen_and_never_recalculated_on_finish(self):
        rad_picks = [{"hero_id": h, "account_id": 100 + h} for h in [1, 2, 3, 4, 5]]
        dire_picks = [{"hero_id": h, "account_id": 200 + h} for h in [6, 7, 8, 9, 10]]

        pre_mock = AsyncMock(
            return_value={
                "radiant_win_probability": 0.60,
                "dire_win_probability": 0.40,
                "components": {"rating_probability": 0.58, "form_probability": 0.62, "h2h_probability": None},
            }
        )
        draft_mock = AsyncMock(
            return_value={
                "radiant_win_probability": 0.70,
                "dire_win_probability": 0.30,
                "radiant_pick_scores": [],
                "dire_pick_scores": [],
                "radiant_pick_breakdown": [],
                "dire_pick_breakdown": [],
                "draft_matchup_wr": None,
            }
        )

        expected_combined = round(combine.combined_pre_draft(0.60, 0.70), 4)

        with (
            patch("app.api.routes.prematch_win_probability", new=pre_mock),
            patch("app.api.routes.draft_win_probability", new=draft_mock),
        ):
            # 1. First live snapshot at 10:00 — computes and freezes baseline
            r1 = self.client.post(
                "/api/prediction/full",
                json={
                    "match_id": 777001,
                    "radiant_team_id": 10,
                    "dire_team_id": 20,
                    "radiant_picks": rad_picks,
                    "dire_picks": dire_picks,
                    "game_time": 600,
                    "radiant_gold_lead": 0,
                    "start_time": 1700000000,
                },
            )
            self.assertEqual(r1.status_code, 200)
            d1 = r1.json()
            self.assertTrue(d1["baseline_frozen"])
            self.assertEqual(d1["captured_stage"], "live")
            self.assertAlmostEqual(d1["combined_pre_draft_probability"], expected_combined, places=4)
            self.assertEqual(pre_mock.await_count, 1)
            self.assertEqual(draft_mock.await_count, 1)

            # 2. Live poll at 30:00 with huge gold lead — MUST reuse frozen baseline
            r2 = self.client.post(
                "/api/prediction/full",
                json={
                    "match_id": 777001,
                    "radiant_team_id": 10,
                    "dire_team_id": 20,
                    "radiant_picks": rad_picks,
                    "dire_picks": dire_picks,
                    "game_time": 1800,
                    "radiant_gold_lead": 15000,
                    "start_time": 1700000000,
                },
            )
            self.assertEqual(r2.status_code, 200)
            d2 = r2.json()
            self.assertTrue(d2["from_cache"])
            self.assertEqual(d2["captured_stage"], "live")
            self.assertAlmostEqual(d2["combined_pre_draft_probability"], expected_combined, places=4)
            self.assertGreater(d2["final_win_probability"], 0.80)  # live gold affects live final only
            self.assertEqual(pre_mock.await_count, 1)  # NOT recomputed!
            self.assertEqual(draft_mock.await_count, 1)  # NOT recomputed!

            # 3. Match finishes — batch endpoint records outcome WITHOUT recalculating
            r3 = self.client.post(
                "/api/predictions/prematch-batch",
                json={
                    "matches": [
                        {
                            "match_id": 777001,
                            "radiant_team_id": 10,
                            "dire_team_id": 20,
                            "start_time": 1700000000,
                            "radiant_win": True,
                        }
                    ]
                },
            )
            self.assertEqual(r3.status_code, 200)
            row3 = r3.json()["results"]["777001"]
            self.assertEqual(row3["captured_stage"], "live")
            self.assertAlmostEqual(row3["combined_probability"], expected_combined, places=4)
            self.assertEqual(pre_mock.await_count, 1)
            self.assertEqual(draft_mock.await_count, 1)

            # 4. Opening finished match detail — MUST return exact frozen live baseline (not live gold)
            r4 = self.client.post(
                "/api/prediction/full",
                json={
                    "match_id": 777001,
                    "radiant_team_id": 10,
                    "dire_team_id": 20,
                    "radiant_picks": rad_picks,
                    "dire_picks": dire_picks,
                    "game_time": 0,
                    "freeze_if_finished": True,
                    "radiant_win": True,
                },
            )
            self.assertEqual(r4.status_code, 200)
            d4 = r4.json()
            self.assertTrue(d4["from_cache"])
            self.assertEqual(d4["captured_stage"], "live")
            self.assertAlmostEqual(d4["final_win_probability"], expected_combined, places=4)
            self.assertEqual(pre_mock.await_count, 1)
            self.assertEqual(draft_mock.await_count, 1)

        # 5. Stats API separates verified live snapshot from post-match archive
        with self.Session() as db:
            db.add(
                MatchPredictionSnapshot(
                    match_id=777002,
                    radiant_team_id=1,
                    dire_team_id=2,
                    prematch_probability=0.3,
                    draft_probability=0.2,
                    combined_probability=0.245,
                    final_probability=0.245,
                    rating_probability=0.3,
                    form_probability=0.3,
                    radiant_win=True,
                    frozen=True,
                    baseline_frozen=True,
                    captured_stage="post_match",
                    source="full",
                )
            )
            db.commit()

        stats = self.client.get("/api/predictions/stats")
        self.assertEqual(stats.status_code, 200)
        s = stats.json()
        self.assertEqual(s["total_snapshots"], 2)
        self.assertEqual(s["pending_live"], 0)
        self.assertEqual(s["forward"]["combined"], {"total": 1, "correct": 1, "accuracy": 1.0})
        self.assertEqual(s["post_match"]["combined"], {"total": 1, "correct": 0, "accuracy": 0.0})
        self.assertEqual(s["overall"]["combined"], {"total": 2, "correct": 1, "accuracy": 0.5})

    def test_sqlite_migration_adds_missing_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                """
                CREATE TABLE match_prediction_snapshots (
                    match_id INTEGER PRIMARY KEY,
                    radiant_team_id INTEGER NOT NULL,
                    dire_team_id INTEGER NOT NULL,
                    prematch_probability FLOAT NOT NULL,
                    frozen BOOLEAN NOT NULL DEFAULT 1
                )
                """
            )
            conn.execute(
                "INSERT INTO match_prediction_snapshots VALUES (1, 10, 20, 0.55, 1)"
            )
            conn.commit()
            conn.close()

            test_engine = create_engine(f"sqlite:///{db_path}")
            try:
                with patch("app.db.session.engine", test_engine):
                    ensure_snapshot_columns()
                    ensure_snapshot_columns()  # idempotent
            finally:
                test_engine.dispose()

            conn = sqlite3.connect(db_path)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(match_prediction_snapshots)").fetchall()}
            row = conn.execute(
                "SELECT captured_stage, baseline_frozen FROM match_prediction_snapshots WHERE match_id=1"
            ).fetchone()
            conn.close()
            self.assertIn("captured_stage", cols)
            self.assertIn("baseline_frozen", cols)
            self.assertEqual(row, ("post_match", 1))


class TestCombineFormula(unittest.TestCase):
    def test_symmetry_and_bounds(self):
        for pre in (0.0, 0.15, 0.35, 0.50, 0.60, 0.75, 0.90, 1.0):
            for dr in (0.0, 0.20, 0.45, 0.50, 0.70, 0.85, 1.0):
                p = combine.combined_pre_draft(pre, dr)
                q = combine.combined_pre_draft(1.0 - pre, 1.0 - dr)
                self.assertGreaterEqual(p, 0.01)
                self.assertLessEqual(p, 0.99)
                self.assertAlmostEqual(p + q, 1.0, places=6)

    def test_compounds_agreeing_evidence_without_overconfidence(self):
        p = combine.combined_pre_draft(0.75, 0.75)
        self.assertGreater(p, 0.78)
        self.assertLess(p, 0.86)
        # Strong team + even draft stays clearly favored
        p_even_draft = combine.combined_pre_draft(0.80, 0.50)
        self.assertGreater(p_even_draft, 0.68)
        # Draft weighted slightly above prematch when opposing equally
        self.assertLess(combine.combined_pre_draft(0.70, 0.30), 0.50)


class TestPrematchCalibrationAndSymmetry(unittest.TestCase):
    def test_small_sample_form_and_h2h_shrinkage(self):
        rad_matches = [
            {"match_id": 1, "start_time": 1000, "radiant": True, "radiant_win": True, "opposing_team_id": 2},
            {"match_id": 2, "start_time": 1100, "radiant": True, "radiant_win": True, "opposing_team_id": 2},
        ]
        dire_matches = [
            {"match_id": 1, "start_time": 1000, "radiant": False, "radiant_win": True, "opposing_team_id": 1},
            {"match_id": 2, "start_time": 1100, "radiant": False, "radiant_win": True, "opposing_team_id": 1},
        ]
        with (
            patch.object(prematch, "get_team", new=AsyncMock(return_value={"rating": 1400})),
            patch.object(
                prematch,
                "get_team_matches",
                new=AsyncMock(side_effect=lambda tid: rad_matches if tid == 1 else dire_matches),
            ),
        ):
            res = asyncio.run(prematch.prematch_win_probability(1, 2))
        # 2-0 vs 0-2 must NOT explode to ~96%
        self.assertLess(res["components"]["form_probability"], 0.78)
        self.assertAlmostEqual(res["components"]["h2h_probability"], 0.70, places=4)
        self.assertLess(res["radiant_win_probability"], 0.70)

    def test_single_game_form_no_explosion(self):
        rad_m = [{"match_id": 10, "start_time": 1000, "radiant": True, "radiant_win": True, "opposing_team_id": 99}]
        dire_m = [{"match_id": 11, "start_time": 1000, "radiant": True, "radiant_win": False, "opposing_team_id": 88}]
        with (
            patch.object(prematch, "get_team", new=AsyncMock(return_value={"rating": 1400})),
            patch.object(
                prematch,
                "get_team_matches",
                new=AsyncMock(side_effect=lambda tid: rad_m if tid == 1 else dire_m),
            ),
        ):
            res = asyncio.run(prematch.prematch_win_probability(1, 2))
        self.assertLess(res["components"]["form_probability"], 0.65)
        self.assertLess(res["radiant_win_probability"], 0.56)

    def test_missing_rating_does_not_fabricate_elo_edge(self):
        teams = {1: {"rating": 1550}, 2: {"rating": None}}
        with (
            patch.object(prematch, "get_team", new=AsyncMock(side_effect=lambda tid: teams[tid])),
            patch.object(prematch, "get_team_matches", new=AsyncMock(return_value=[])),
        ):
            res = asyncio.run(prematch.prematch_win_probability(1, 2))
        self.assertEqual(res["components"]["rating_probability"], 0.5)
        self.assertEqual(res["radiant_win_probability"], 0.5)

    def test_prematch_symmetry_even_with_one_sided_h2h_history(self):
        teams = {1: {"rating": 1520}, 2: {"rating": 1380}}
        # Only team 1's list contains the H2H games (asymmetric API window)
        hist_1 = [
            {"match_id": 101, "start_time": 2000, "radiant": True, "radiant_win": True, "opposing_team_id": 2},
            {"match_id": 102, "start_time": 1900, "radiant": False, "radiant_win": False, "opposing_team_id": 2},
            {"match_id": 103, "start_time": 1800, "radiant": True, "radiant_win": False, "opposing_team_id": 99},
        ]
        hist_2 = [
            {"match_id": 201, "start_time": 2100, "radiant": True, "radiant_win": True, "opposing_team_id": 88},
            {"match_id": 202, "start_time": 2050, "radiant": True, "radiant_win": False, "opposing_team_id": 88},
        ]
        with (
            patch.object(prematch, "get_team", new=AsyncMock(side_effect=lambda tid: teams[tid])),
            patch.object(
                prematch,
                "get_team_matches",
                new=AsyncMock(side_effect=lambda tid: hist_1 if tid == 1 else hist_2),
            ),
        ):
            ab = asyncio.run(prematch.prematch_win_probability(1, 2))
            ba = asyncio.run(prematch.prematch_win_probability(2, 1))
        self.assertAlmostEqual(
            ab["radiant_win_probability"] + ba["radiant_win_probability"], 1.0, places=4
        )
        self.assertAlmostEqual(
            ab["components"]["h2h_probability"] + ba["components"]["h2h_probability"], 1.0, places=4
        )


class TestDraftCalibrationAndSymmetry(unittest.TestCase):
    def _mock_draft_env(self, hero_stats, player_heroes, matchups, lineup_matches):
        return (
            patch.object(draft, "get_hero_stats", new=AsyncMock(return_value=hero_stats)),
            patch.object(draft, "get_player_heroes", new=AsyncMock(side_effect=lambda aid: player_heroes.get(aid, []))),
            patch.object(draft, "get_hero_matchups", new=AsyncMock(side_effect=lambda hid: matchups.get(hid, []))),
            patch.object(draft, "find_matches", new=AsyncMock(side_effect=lineup_matches)),
        )

    def test_draft_symmetry_and_realistic_range(self):
        rad = [{"hero_id": h, "account_id": 100 + h} for h in [1, 2, 3, 4, 5]]
        dire = [{"hero_id": h, "account_id": 200 + h} for h in [6, 7, 8, 9, 10]]

        # Moderate-strong Radiant draft edge: heroes 54% vs 46%, players 58% vs 46%, matchups 55% vs 45%
        hero_stats = [
            {"id": h, "pro_pick": 100, "pro_win": 54, "pub_pick": 1000, "pub_win": 540} for h in [1, 2, 3, 4, 5]
        ] + [
            {"id": h, "pro_pick": 100, "pro_win": 46, "pub_pick": 1000, "pub_win": 460} for h in [6, 7, 8, 9, 10]
        ]
        player_heroes = {
            **{100 + h: [{"hero_id": h, "games": 40, "win": 23}] for h in [1, 2, 3, 4, 5]},
            **{200 + h: [{"hero_id": h, "games": 40, "win": 18}] for h in [6, 7, 8, 9, 10]},
        }
        matchups = {
            **{h: [{"hero_id": opp, "games_played": 100, "wins": 55} for opp in [6, 7, 8, 9, 10]] for h in [1, 2, 3, 4, 5]},
            **{h: [{"hero_id": opp, "games_played": 100, "wins": 45} for opp in [1, 2, 3, 4, 5]] for h in [6, 7, 8, 9, 10]},
        }

        def lineup_fn(team_a, team_b):
            rad_is_a = set(team_a) == {1, 2, 3, 4, 5}
            return [
                {"match_id": 1, "teamawin": rad_is_a, "start_time": 1000},
                {"match_id": 2, "teamawin": rad_is_a, "start_time": 1100},
                {"match_id": 3, "teamawin": not rad_is_a, "start_time": 1200},
            ]

        p1, p2, p3, p4 = self._mock_draft_env(hero_stats, player_heroes, matchups, lineup_fn)
        with p1, p2, p3, p4:
            ab = asyncio.run(draft.draft_win_probability(rad, dire, include_lineup_history=True))
            ba = asyncio.run(draft.draft_win_probability(dire, rad, include_lineup_history=True))

        self.assertAlmostEqual(
            ab["radiant_win_probability"] + ba["radiant_win_probability"], 1.0, places=4
        )
        # Calibrated realistic pro draft edge (~58%-68%, not overconfident >80%)
        self.assertGreater(ab["radiant_win_probability"], 0.58)
        self.assertLess(ab["radiant_win_probability"], 0.68)

    def test_single_historical_lineup_match_is_shrunk_and_does_not_explode(self):
        rad = [{"hero_id": h, "account_id": 0} for h in [1, 2, 3, 4, 5]]
        dire = [{"hero_id": h, "account_id": 0} for h in [6, 7, 8, 9, 10]]
        hero_stats = [{"id": h, "pro_pick": 100, "pro_win": 50} for h in range(1, 11)]
        matchups = {h: [] for h in range(1, 11)}

        def one_match(_a, _b):
            return [{"match_id": 1, "teamawin": True, "start_time": 1000}]

        p1, p2, p3, p4 = self._mock_draft_env(hero_stats, {}, matchups, one_match)
        with p1, p2, p3, p4:
            res = asyncio.run(draft.draft_win_probability(rad, dire, include_lineup_history=True))
        # Old bug jumped to 95.3% from 1 match! Now should stay modest (< 55%).
        self.assertGreater(res["radiant_win_probability"], 0.50)
        self.assertLess(res["radiant_win_probability"], 0.55)

    def test_no_soft_synergy_and_no_versus_double_count(self):
        # Pure hero WR gap without player data or matchup data: verify exact calibrated formula
        rad = [{"hero_id": 1, "account_id": 0}]
        dire = [{"hero_id": 2, "account_id": 0}]
        hero_stats = [
            {"id": 1, "pro_pick": 1000, "pro_win": 550, "pub_pick": 0, "pub_win": 0},
            {"id": 2, "pro_pick": 1000, "pro_win": 450, "pub_pick": 0, "pub_win": 0},
        ]
        # Pure complementary matchup: 1 beats 2 55% of the time, 2 beats 1 45%
        matchups = {
            1: [{"hero_id": 2, "games_played": 1000, "wins": 550}],
            2: [{"hero_id": 1, "games_played": 1000, "wins": 450}],
        }
        p1, p2, p3, p4 = self._mock_draft_env(hero_stats, {}, matchups, lambda _a, _b: [])
        with p1, p2, p3, p4:
            res = asyncio.run(draft.draft_win_probability(rad, dire, include_lineup_history=False))
        # Without double-counting versus or soft-synergy, 55% vs 45% heroes + 55% vs 45% matchup -> ~61-64%
        self.assertGreater(res["radiant_win_probability"], 0.59)
        self.assertLess(res["radiant_win_probability"], 0.65)


class TestLiveCalibrationAndSymmetry(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.Session = sessionmaker(autocommit=False, autoflush=False, bind=self.engine)

    def tearDown(self):
        self.engine.dispose()

    def test_barracks_sign_invariant(self):
        # Radiant has all 6 barracks standing, Dire has 0 (Radiant mega creeps!)
        rad_megas = live.game_state_probability(
            game_time=2400,
            radiant_gold_lead=0,
            radiant_xp_lead=0,
            towers_radiant_down=0,
            towers_dire_down=0,
            radiant_barracks=6,
            dire_barracks=0,
        )
        dire_megas = live.game_state_probability(
            game_time=2400,
            radiant_gold_lead=0,
            radiant_xp_lead=0,
            towers_radiant_down=0,
            towers_dire_down=0,
            radiant_barracks=0,
            dire_barracks=6,
        )
        self.assertGreater(rad_megas, 0.80)
        self.assertLess(dire_megas, 0.20)
        self.assertAlmostEqual(rad_megas + dire_megas, 1.0, places=6)

    def test_continuity_at_t0_to_t1s(self):
        pre, dr = 0.65, 0.72
        expected_prior = combine.combined_pre_draft(pre, dr)
        at_0 = live.live_win_probability(
            match_id=1,
            game_time=0,
            radiant_gold_lead=0,
            radiant_xp_lead=0,
            towers_destroyed={"radiant": 0, "dire": 0, "radiant_barracks": 6, "dire_barracks": 6},
            player_items=[],
            draft_probability=dr,
            prematch_probability=pre,
        )
        at_1s = live.live_win_probability(
            match_id=1,
            game_time=1,
            radiant_gold_lead=0,
            radiant_xp_lead=0,
            towers_destroyed={"radiant": 0, "dire": 0, "radiant_barracks": 6, "dire_barracks": 6},
            player_items=[],
            draft_probability=dr,
            prematch_probability=pre,
        )
        self.assertAlmostEqual(at_0["radiant_win_probability"], expected_prior, places=4)
        self.assertAlmostEqual(
            at_1s["radiant_win_probability"], expected_prior, delta=0.002
        )

    def test_zero_xp_does_not_dampen_live_gold(self):
        # At 20 min with +10k gold and missing XP (xp=0 from OpenDota /live), prob should reflect full gold lead
        p_no_xp = live.game_state_probability(1200, 10000, 0, 0, 0, 6, 6)
        # If XP were actually negative/flat (-1), blending 70/30 with flat XP is lower than missing XP
        p_flat_xp = live.game_state_probability(1200, 10000, 1, 0, 0, 6, 6)
        self.assertGreater(p_no_xp, 0.85)
        self.assertGreater(p_no_xp, p_flat_xp)

    def test_monotonic_gold_towers_barracks(self):
        g0 = live.game_state_probability(1500, 0, 0, 2, 2, 6, 6)
        g5 = live.game_state_probability(1500, 5000, 0, 2, 2, 6, 6)
        g10 = live.game_state_probability(1500, 10000, 0, 2, 2, 6, 6)
        self.assertLess(g0, g5)
        self.assertLess(g5, g10)

        t0 = live.game_state_probability(1500, 0, 0, 3, 3, 6, 6)
        t_rad = live.game_state_probability(1500, 0, 0, 1, 5, 6, 6)
        self.assertGreater(t_rad, t0)

        b_even = live.game_state_probability(1500, 0, 0, 3, 3, 6, 6)
        b_rad = live.game_state_probability(1500, 0, 0, 3, 3, 6, 4)
        self.assertGreater(b_rad, b_even)

    def test_item_timing_respects_team_side_and_shifts_correctly(self):
        with self.Session() as db:
            db.add(
                ItemTimingScenario(
                    hero_id=1,
                    item_name="bfury",
                    time_bucket=900,
                    win_rate=0.65,
                )
            )
            db.commit()

            rad_item = [{"hero_id": 1, "is_radiant": True, "items": [{"name": "bfury", "time": 920}]}]
            dire_item = [{"hero_id": 1, "is_radiant": False, "items": [{"name": "bfury", "time": 920}]}]
            unknown_item = [{"hero_id": 1, "items": [{"name": "bfury", "time": 920}]}]

            # Unknown side must default safely to neutral 1.0
            self.assertEqual(live.item_timing_probability(unknown_item, db), 1.0)

            rad_mult = live.item_timing_probability(rad_item, db)
            dire_mult = live.item_timing_probability(dire_item, db)
            self.assertGreater(rad_mult, 1.0)
            self.assertLess(dire_mult, 1.0)
            self.assertAlmostEqual(rad_mult * dire_mult, 1.0, places=6)

            # Even when Radiant is behind (base < 0.50), Radiant hitting a strong timing MUST raise Radiant prob!
            base_res = live.live_win_probability(
                1, 900, -4000, 0, {}, [], 0.45, 0.45, db=db
            )
            rad_res = live.live_win_probability(
                1, 900, -4000, 0, {}, rad_item, 0.45, 0.45, db=db
            )
            dire_res = live.live_win_probability(
                1, 900, -4000, 0, {}, dire_item, 0.45, 0.45, db=db
            )
            self.assertGreater(rad_res["radiant_win_probability"], base_res["radiant_win_probability"])
            self.assertLess(dire_res["radiant_win_probability"], base_res["radiant_win_probability"])

    def test_live_full_symmetry(self):
        with self.Session() as db:
            db.add(
                ItemTimingScenario(
                    hero_id=1,
                    item_name="bfury",
                    time_bucket=900,
                    win_rate=0.68,
                )
            )
            db.commit()

            ab = live.live_win_probability(
                match_id=10,
                game_time=1500,
                radiant_gold_lead=6500,
                radiant_xp_lead=4200,
                towers_destroyed={"radiant": 2, "dire": 5, "radiant_barracks": 6, "dire_barracks": 4},
                player_items=[{"hero_id": 1, "player_slot": 0, "items": [{"name": "bfury", "time": 950}]}],
                draft_probability=0.62,
                prematch_probability=0.58,
                db=db,
            )
            ba = live.live_win_probability(
                match_id=10,
                game_time=1500,
                radiant_gold_lead=-6500,
                radiant_xp_lead=-4200,
                towers_destroyed={"radiant": 5, "dire": 2, "radiant_barracks": 4, "dire_barracks": 6},
                player_items=[{"hero_id": 1, "player_slot": 128, "items": [{"name": "bfury", "time": 950}]}],
                draft_probability=0.38,
                prematch_probability=0.42,
                db=db,
            )
            self.assertAlmostEqual(
                ab["radiant_win_probability"] + ba["radiant_win_probability"], 1.0, places=4
            )
            self.assertAlmostEqual(
                ab["components"]["game_state"] + ba["components"]["game_state"], 1.0, places=4
            )


class TestOpenDota429Resilience(unittest.TestCase):
    def test_stale_cache_served_on_429(self):
        import httpx

        key = "test_429_stale_key"
        opendota._cache[key] = ([{"match_id": 123}], 0.0)  # expired entry
        req = httpx.Request("GET", "https://api.opendota.com/api/live")
        resp = httpx.Response(429, request=req, headers={"Retry-After": "10"})
        err = httpx.HTTPStatusError("429", request=req, response=resp)
        try:
            with patch.object(opendota, "_http_get", new=AsyncMock(side_effect=err)):
                out = asyncio.run(opendota.get("/live", cache_key=key, cache_ttl=20))
            self.assertEqual(out, [{"match_id": 123}])
        finally:
            opendota._cache.pop(key, None)

    def test_429_without_cache_returns_clean_http_429(self):
        import httpx

        req = httpx.Request("GET", "https://api.opendota.com/api/live")
        resp = httpx.Response(429, request=req)
        err = httpx.HTTPStatusError("429", request=req, response=resp)
        with patch("app.api.routes.get_live_games", new=AsyncMock(side_effect=err)):
            client = TestClient(app, raise_server_exceptions=False)
            r = client.get("/api/live/games")
        self.assertEqual(r.status_code, 429)
        self.assertIn("429", r.json()["detail"])


if __name__ == "__main__":
    unittest.main()
