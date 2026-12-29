"""Pre-match win probability based on Elo rating, recent form, and H2H.

Proven basis:
- Elo win prob = logistic on rating difference (equiv. to logistic regression on team strength).
  See: Elo / FiveThirtyEight; p-kostic/dota2-elo-predictor.
- Recent form differential correlates ~linearly with win chance in pro Dota
  (Dota Diesel CRW analysis ≈ +1% per extra recent win vs opponent).
  We apply Beta-Binomial shrinkage toward 0.5 before mapping form_diff through a logistic.
- H2H is computed symmetrically across both teams' histories (deduplicated by match_id),
  shrunk toward 0.5 for small samples, and blended in log-odds space.
"""
from __future__ import annotations

import asyncio
import math

from app.services.opendota import get_team, get_team_matches

# Recency: last 5 games full weight, next 5 half (max effective sample = 7.5)
FORM_RECENCY_WEIGHTS = [1.0] * 5 + [0.5] * 5

# Bayesian prior pseudo-games toward 0.5 to prevent small-sample explosions
FORM_PRIOR_GAMES = 5.0
H2H_PRIOR_GAMES = 3.0

# Logistic steepness for shrunk form_diff in [-1, 1] → win prob
FORM_LOGIT_K = 3.0


def _clamp01(p: float) -> float:
    return max(0.01, min(0.99, float(p)))


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def _logit(p: float) -> float:
    q = _clamp01(p)
    return math.log(q / (1.0 - q))


def _team_won(m: dict) -> bool:
    radiant = bool(m.get("radiant", True))
    radiant_win = bool(m.get("radiant_win", False))
    return (radiant and radiant_win) or (not radiant and not radiant_win)


def _filter_matches_before(
    matches: list[dict],
    *,
    before_start_time: int | None,
    exclude_match_id: int | None,
) -> list[dict]:
    """Keep only finished history strictly before this match (avoids leak from later results)."""
    out = []
    for m in matches:
        if not isinstance(m, dict):
            continue
        if m.get("radiant_win") is None:
            continue
        mid = m.get("match_id")
        if exclude_match_id and mid == exclude_match_id:
            continue
        st = m.get("start_time")
        if before_start_time is not None and st is not None and st >= before_start_time:
            continue
        out.append(m)
    out.sort(key=lambda m: (m.get("start_time") or 0, m.get("match_id") or 0), reverse=True)
    return out


async def _get_team_form_and_history(
    team_id: int,
    last_n: int = 10,
    *,
    before_start_time: int | None = None,
    exclude_match_id: int | None = None,
) -> tuple[float, list[dict], list[dict], dict]:
    """Returns (shrunk recency-weighted win_rate, recent matches, all filtered history, team)."""
    try:
        team = await get_team(team_id)
    except Exception:
        return (0.5, [], [], {})
    try:
        matches = await get_team_matches(team_id)
    except Exception:
        matches = []
    if not isinstance(matches, list):
        matches = list(matches.values()) if isinstance(matches, dict) else []

    filtered = _filter_matches_before(
        matches,
        before_start_time=before_start_time,
        exclude_match_id=exclude_match_id,
    )
    recent = filtered[:last_n]
    if not recent:
        # Never leak current all-time record into historical snapshots
        if before_start_time is not None or exclude_match_id is not None:
            return (0.5, [], filtered, team)
        wins = float(team.get("wins") or 0)
        losses = float(team.get("losses") or 0)
        total = wins + losses
        if total <= 0:
            return (0.5, [], filtered, team)
        shrunk = (wins + 0.5 * FORM_PRIOR_GAMES) / (total + FORM_PRIOR_GAMES)
        return (shrunk, [], filtered, team)

    weighted_wins = 0.0
    weighted_total = 0.0
    for i, m in enumerate(recent):
        w = FORM_RECENCY_WEIGHTS[i] if i < len(FORM_RECENCY_WEIGHTS) else 0.5
        weighted_total += w
        if _team_won(m):
            weighted_wins += w
    if weighted_total <= 0:
        return (0.5, recent, filtered, team)
    form_wr = (weighted_wins + 0.5 * FORM_PRIOR_GAMES) / (weighted_total + FORM_PRIOR_GAMES)
    return (form_wr, recent, filtered, team)


async def get_team_form(
    team_id: int,
    last_n: int = 10,
    *,
    before_start_time: int | None = None,
    exclude_match_id: int | None = None,
) -> tuple[float, list[dict], dict]:
    """Returns (shrunk recency-weighted win_rate, matches used, team)."""
    form_wr, recent, _filtered, team = await _get_team_form_and_history(
        team_id,
        last_n=last_n,
        before_start_time=before_start_time,
        exclude_match_id=exclude_match_id,
    )
    return (form_wr, recent, team)


def _head_to_head_from_matches(rad_matches: list[dict], dire_team_id: int) -> float | None:
    h2h = [
        m
        for m in rad_matches
        if isinstance(m, dict) and m.get("opposing_team_id") == dire_team_id
    ]
    if not h2h:
        return None
    radiant_wins = sum(1 for m in h2h if _team_won(m))
    return (radiant_wins + 0.5 * H2H_PRIOR_GAMES) / (len(h2h) + H2H_PRIOR_GAMES)


def _symmetric_head_to_head(
    rad_history: list[dict],
    dire_history: list[dict],
    radiant_team_id: int,
    dire_team_id: int,
) -> tuple[float | None, int]:
    """Symmetric, deduplicated H2H across both teams' histories with Bayesian shrinkage."""
    by_id: dict[int, bool] = {}
    keyless_outcomes: list[bool] = []

    for m in rad_history:
        if not isinstance(m, dict) or m.get("opposing_team_id") != dire_team_id:
            continue
        rad_won = _team_won(m)
        mid = m.get("match_id")
        if mid is not None:
            by_id[int(mid)] = rad_won
        else:
            keyless_outcomes.append(rad_won)

    for m in dire_history:
        if not isinstance(m, dict) or m.get("opposing_team_id") != radiant_team_id:
            continue
        rad_won = not _team_won(m)
        mid = m.get("match_id")
        if mid is not None:
            if int(mid) not in by_id:
                by_id[int(mid)] = rad_won
        else:
            keyless_outcomes.append(rad_won)

    outcomes = list(by_id.values()) + keyless_outcomes
    count = len(outcomes)
    if count == 0:
        return (None, 0)
    rad_wins = sum(1 for won in outcomes if won)
    shrunk = (rad_wins + 0.5 * H2H_PRIOR_GAMES) / (count + H2H_PRIOR_GAMES)
    return (shrunk, count)


def _parse_valid_rating(team: dict) -> float | None:
    raw = team.get("rating") if isinstance(team, dict) else None
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


async def prematch_win_probability(
    radiant_team_id: int,
    dire_team_id: int,
    *,
    before_start_time: int | None = None,
    exclude_match_id: int | None = None,
) -> dict:
    """
    Pre-match Radiant win probability.

    before_start_time / exclude_match_id: use only history before this match
    (required for finished-match snapshots so later games don't leak into form).
    """
    if not radiant_team_id or not dire_team_id:
        return {
            "radiant_win_probability": 0.5,
            "dire_win_probability": 0.5,
            "components": {
                "rating_probability": 0.5,
                "form_probability": 0.5,
                "h2h_probability": None,
            },
            "radiant_form": 0.5,
            "dire_form": 0.5,
            "radiant_matches_analyzed": 0,
            "dire_matches_analyzed": 0,
            "from_cache": False,
        }

    (rad_form, rad_matches, rad_history, rad_team), (
        dire_form,
        dire_matches,
        dire_history,
        dire_team,
    ) = await asyncio.gather(
        _get_team_form_and_history(
            radiant_team_id,
            before_start_time=before_start_time,
            exclude_match_id=exclude_match_id,
        ),
        _get_team_form_and_history(
            dire_team_id,
            before_start_time=before_start_time,
            exclude_match_id=exclude_match_id,
        ),
    )

    rad_rating = _parse_valid_rating(rad_team)
    dire_rating = _parse_valid_rating(dire_team)
    has_both_ratings = rad_rating is not None and dire_rating is not None

    if has_both_ratings:
        # Classic Elo: P(A beats B) = 1 / (1 + 10^((Rb-Ra)/400))
        elo_logit = math.log(10.0) * (rad_rating - dire_rating) / 400.0
        rating_prob = _sigmoid(elo_logit)
    else:
        # Never fabricate a fake Elo gap from a missing rating
        rating_prob = 0.5

    # Form via logistic on shrunk form differential
    form_diff = rad_form - dire_form
    form_prob = _sigmoid(FORM_LOGIT_K * form_diff)

    h2h_prob, h2h_count = _symmetric_head_to_head(
        rad_history if rad_history else rad_matches,
        dire_history if dire_history else dire_matches,
        radiant_team_id,
        dire_team_id,
    )

    n_form = len(rad_matches) + len(dire_matches)
    use_h2h = h2h_prob is not None and h2h_count >= 2
    h2h_display = h2h_prob if use_h2h else None

    if has_both_ratings:
        # Rating is more stable; lean harder on it with sparse form
        if n_form >= 8:
            base_rating, base_form = 0.50, 0.35
        elif n_form >= 4:
            base_rating, base_form = 0.55, 0.30
        else:
            base_rating, base_form = 0.65, 0.20

        if not use_h2h:
            denom = base_rating + base_form
            w_rating = base_rating / denom
            w_form = base_form / denom
            w_h2h = 0.0
        else:
            # 2 games ≈ 8%, 5+ ≈ 15% max
            w_h2h = min(0.15, 0.03 * h2h_count + 0.02)
            remainder = 1.0 - w_h2h
            denom = base_rating + base_form
            w_rating = base_rating * remainder / denom
            w_form = base_form * remainder / denom
    else:
        # Without ratings, anchor missing evidence at neutral 50% (sum of weights <= 1)
        w_rating = 0.0
        if n_form >= 8:
            w_form = 0.70
        elif n_form >= 4:
            w_form = 0.55
        elif n_form > 0 or form_diff != 0.0:
            w_form = 0.35
        else:
            w_form = 0.0
        w_h2h = min(0.20, 0.04 * h2h_count + 0.04) if use_h2h else 0.0
        total_w = w_form + w_h2h
        if total_w > 1.0:
            w_form /= total_w
            w_h2h /= total_w

    combined_logit = (
        w_rating * _logit(rating_prob)
        + w_form * _logit(form_prob)
        + (w_h2h * _logit(h2h_prob) if use_h2h and h2h_prob is not None else 0.0)
    )
    prob = _clamp01(_sigmoid(combined_logit))
    rad_r = round(prob, 4)

    return {
        "radiant_win_probability": rad_r,
        "dire_win_probability": round(1.0 - rad_r, 4),
        "components": {
            "rating_probability": round(rating_prob, 4),
            "form_probability": round(form_prob, 4),
            "h2h_probability": round(h2h_display, 4) if h2h_display is not None else None,
        },
        "radiant_form": round(rad_form, 4),
        "dire_form": round(dire_form, 4),
        "radiant_matches_analyzed": len(rad_matches),
        "dire_matches_analyzed": len(dire_matches),
        "from_cache": False,
    }
