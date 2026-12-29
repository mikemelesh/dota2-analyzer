"""Draft-phase win probability.

Research basis (Yang et al. 2017, arXiv:1701.03162):
- Hero + player + hero-player features raise pre-match accuracy ~58% → ~71%.
- Hero-player (player WR on hero) is the single most informative prior feature (~70% alone).

Method:
1. Smooth Bayesian shrinkage on hero patch WR, player-on-hero WR, and versus matchup WR
   (eliminates sample-count step discontinuities and small-sample explosions).
2. Team-level aggregation separates hero WR, player WR, and symmetrized versus WR
   (halving (rad_vs - dire_vs)/2 because opposite-side matchup tables measure the same games).
3. Calibrated logistic steepness (SCORE_LOGIT_K = 7.0) keeps realistic pro drafts in ~38-62%,
   reaching ~70-75% only on extreme multi-channel outdrafts.
4. Optional exact-lineup history (findMatches) is shrunk toward 0.5 and blended in log-odds
   space with weight scaling smoothly by sample count.
"""
from __future__ import annotations

import asyncio
import math

from app.services.opendota import (
    get_hero_stats,
    get_hero_matchups,
    get_player_heroes,
    find_matches,
)

# Calibrated logistic steepness on net weighted draft edge
SCORE_LOGIT_K = 7.0

# Continuous Bayesian shrinkage priors (pseudo-games)
HERO_PRO_PRIOR_GAMES = 10.0
PLAYER_HERO_PRIOR_GAMES = 6.0
VERSUS_PRIOR_GAMES = 10.0
LINEUP_PRIOR_GAMES = 6.0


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


async def _hero_win_rates() -> dict[int, float]:
    """Pro WR smoothly shrunk toward pub WR (or 0.5) by pro sample size."""
    stats = await get_hero_stats()
    out: dict[int, float] = {}
    for h in stats:
        pid = h.get("id") or h.get("hero_id")
        if pid is None:
            continue
        pro_pick = float(h.get("pro_pick") or 0)
        pro_win = float(h.get("pro_win") or 0)
        pub_pick = float(h.get("pub_pick") or 0)
        pub_win = float(h.get("pub_win") or 0)
        prior = (pub_win / pub_pick) if pub_pick >= 100 else 0.5
        if pro_pick > 0:
            wr = (pro_win + HERO_PRO_PRIOR_GAMES * prior) / (pro_pick + HERO_PRO_PRIOR_GAMES)
        else:
            wr = prior
        out[int(pid)] = wr
    return out


async def _const(val: float) -> float:
    return val


async def get_player_hero_win_rate(
    account_id: int,
    hero_id: int,
    *,
    exclude_match_start_time: int | None = None,
    exclude_match_won: bool | None = None,
) -> float:
    """Player WR on hero (career stats), smoothly shrunk toward 0.5.

    When evaluating a finished match retroactively, subtracts that match if
    OpenDota reports `last_played == exclude_match_start_time` so the match
    cannot leak into its own draft prediction.
    """
    if not account_id or not hero_id:
        return 0.5
    heroes = await get_player_heroes(account_id)
    for h in heroes:
        if h.get("hero_id") == hero_id:
            g = int(h.get("games", 0) or 0)
            w = int(h.get("win", 0) or 0)
            if (
                exclude_match_start_time is not None
                and exclude_match_won is not None
                and h.get("last_played") == exclude_match_start_time
                and g >= 1
            ):
                g -= 1
                if exclude_match_won:
                    w = max(0, w - 1)
            if g < 1:
                return 0.5
            return (w + 0.5 * PLAYER_HERO_PRIOR_GAMES) / (g + PLAYER_HERO_PRIOR_GAMES)
    return 0.5


async def get_versus_win_rate(hero_id: int, vs_hero_ids: list[int]) -> float:
    """WR of hero vs opposing lineup, smoothly shrunk toward 0.5."""
    if not vs_hero_ids:
        return 0.5
    matchups = await get_hero_matchups(hero_id)
    match_map = {m["hero_id"]: m for m in matchups if "hero_id" in m}
    total_games = 0
    total_wins = 0
    for vid in vs_hero_ids:
        m = match_map.get(vid)
        if m:
            g = m.get("games_played", 0)
            w = m.get("wins", 0)
            total_games += g
            total_wins += w
    if total_games < 5:
        return 0.5
    return (total_wins + 0.5 * VERSUS_PRIOR_GAMES) / (total_games + VERSUS_PRIOR_GAMES)


async def get_draft_matchup_win_rate(
    radiant_hero_ids: list[int],
    dire_hero_ids: list[int],
    *,
    exclude_match_id: int | None = None,
    before_start_time: int | None = None,
) -> tuple[float | None, int]:
    clean_rad = [int(h) for h in radiant_hero_ids if h and int(h) > 0]
    clean_dire = [int(h) for h in dire_hero_ids if h and int(h) > 0]
    if len(clean_rad) < 5 or len(clean_dire) < 5:
        return (None, 0)
    try:
        matches = await find_matches(clean_rad, clean_dire)
        if not matches:
            return (None, 0)
        filtered = []
        for m in matches:
            if not isinstance(m, dict):
                continue
            if exclude_match_id and m.get("match_id") == exclude_match_id:
                continue
            st = m.get("start_time")
            if before_start_time is not None and st is not None and st >= before_start_time:
                continue
            filtered.append(m)
        if not filtered:
            return (None, 0)
        wins = 0
        counted = 0
        for m in filtered:
            if "teamawin" in m and m.get("teamawin") is not None:
                wins += 1 if bool(m["teamawin"]) else 0
                counted += 1
            elif m.get("radiant") is not None and m.get("radiant_win") is not None:
                wins += 1 if m.get("radiant") == m.get("radiant_win") else 0
                counted += 1
        if counted == 0:
            return (None, 0)
        return (wins / counted, counted)
    except Exception:
        return (None, 0)


def _pick_weights(has_player: bool) -> tuple[float, float, float]:
    """
    Player-on-hero is most informative (Yang 2017).
    When account_id missing, redistribute player weight to hero + versus.
    """
    if has_player:
        return 0.25, 0.45, 0.30  # hero, player, versus
    return 0.40, 0.0, 0.60


async def draft_win_probability(
    radiant_picks: list[dict],
    dire_picks: list[dict],
    *,
    include_lineup_history: bool = True,
    exclude_match_id: int | None = None,
    before_start_time: int | None = None,
    radiant_win: bool | None = None,
) -> dict:
    """Draft win probability for Radiant."""
    rad_picks = [p for p in radiant_picks if p and (p.get("hero_id") or 0) > 0]
    dire_picks_clean = [p for p in dire_picks if p and (p.get("hero_id") or 0) > 0]
    if not rad_picks and not dire_picks_clean:
        return {
            "radiant_win_probability": 0.5,
            "dire_win_probability": 0.5,
            "draft_matchup_wr": None,
            "radiant_pick_scores": [],
            "dire_pick_scores": [],
            "radiant_pick_breakdown": [],
            "dire_pick_breakdown": [],
        }

    rad_hero_ids = [int(p["hero_id"]) for p in rad_picks]
    dire_hero_ids = [int(p["hero_id"]) for p in dire_picks_clean]

    rad_won = radiant_win if radiant_win is not None else None
    dire_won = (not radiant_win) if radiant_win is not None else None

    rad_pl_tasks = [
        get_player_hero_win_rate(
            p.get("account_id") or 0,
            int(p["hero_id"]),
            exclude_match_start_time=before_start_time,
            exclude_match_won=rad_won,
        )
        if p.get("account_id")
        else _const(0.5)
        for p in rad_picks
    ]
    dire_pl_tasks = [
        get_player_hero_win_rate(
            p.get("account_id") or 0,
            int(p["hero_id"]),
            exclude_match_start_time=before_start_time,
            exclude_match_won=dire_won,
        )
        if p.get("account_id")
        else _const(0.5)
        for p in dire_picks_clean
    ]
    rad_vs_tasks = [get_versus_win_rate(hid, dire_hero_ids) for hid in rad_hero_ids]
    dire_vs_tasks = [get_versus_win_rate(hid, rad_hero_ids) for hid in dire_hero_ids]

    async def _lineup() -> tuple[float | None, int]:
        if (
            include_lineup_history
            and len(rad_hero_ids) >= 5
            and len(dire_hero_ids) >= 5
        ):
            return await get_draft_matchup_win_rate(
                rad_hero_ids,
                dire_hero_ids,
                exclude_match_id=exclude_match_id,
                before_start_time=before_start_time,
            )
        return (None, 0)

    hero_wrs, *rest = await asyncio.gather(
        _hero_win_rates(),
        *rad_pl_tasks,
        *dire_pl_tasks,
        *rad_vs_tasks,
        *dire_vs_tasks,
        _lineup(),
    )
    n_rad, n_dire = len(rad_picks), len(dire_picks_clean)
    rad_pl_wrs = list(rest[:n_rad])
    dire_pl_wrs = list(rest[n_rad : n_rad + n_dire])
    rad_vs_wrs = list(rest[n_rad + n_dire : n_rad + n_dire + n_rad])
    dire_vs_wrs = list(rest[n_rad + n_dire + n_rad : -1])
    draft_matchup_wr, lineup_match_count = rest[-1]

    rad_scores: list[float] = []
    rad_breakdown: list[dict] = []
    rad_hero_vals: list[float] = []
    rad_pl_vals: list[float] = []
    rad_vs_vals: list[float] = []
    any_player = False

    for i, p in enumerate(rad_picks):
        hid = int(p["hero_id"])
        h_wr = hero_wrs.get(hid, 0.5)
        pl_wr = rad_pl_wrs[i] if i < len(rad_pl_wrs) else 0.5
        vs_wr = rad_vs_wrs[i] if i < len(rad_vs_wrs) else 0.5
        has_pl = bool(p.get("account_id"))
        if has_pl:
            any_player = True
        hw, pw, vw = _pick_weights(has_pl)
        score = h_wr * hw + pl_wr * pw + vs_wr * vw
        rad_scores.append(score)
        rad_breakdown.append({"hero_wr": h_wr, "player_wr": pl_wr, "versus_wr": vs_wr})
        rad_hero_vals.append(h_wr)
        rad_pl_vals.append(pl_wr)
        rad_vs_vals.append(vs_wr)

    dire_scores: list[float] = []
    dire_breakdown: list[dict] = []
    dire_hero_vals: list[float] = []
    dire_pl_vals: list[float] = []
    dire_vs_vals: list[float] = []

    for i, p in enumerate(dire_picks_clean):
        hid = int(p["hero_id"])
        h_wr = hero_wrs.get(hid, 0.5)
        pl_wr = dire_pl_wrs[i] if i < len(dire_pl_wrs) else 0.5
        vs_wr = dire_vs_wrs[i] if i < len(dire_vs_wrs) else 0.5
        has_pl = bool(p.get("account_id"))
        if has_pl:
            any_player = True
        hw, pw, vw = _pick_weights(has_pl)
        score = h_wr * hw + pl_wr * pw + vs_wr * vw
        dire_scores.append(score)
        dire_breakdown.append({"hero_wr": h_wr, "player_wr": pl_wr, "versus_wr": vs_wr})
        dire_hero_vals.append(h_wr)
        dire_pl_vals.append(pl_wr)
        dire_vs_vals.append(vs_wr)

    rad_hero_mean = sum(rad_hero_vals) / len(rad_hero_vals) if rad_hero_vals else 0.5
    dire_hero_mean = sum(dire_hero_vals) / len(dire_hero_vals) if dire_hero_vals else 0.5
    rad_pl_mean = sum(rad_pl_vals) / len(rad_pl_vals) if rad_pl_vals else 0.5
    dire_pl_mean = sum(dire_pl_vals) / len(dire_pl_vals) if dire_pl_vals else 0.5
    rad_vs_mean = sum(rad_vs_vals) / len(rad_vs_vals) if rad_vs_vals else 0.5
    dire_vs_mean = sum(dire_vs_vals) / len(dire_vs_vals) if dire_vs_vals else 0.5

    # Channel differentials: halve versus diff because vs(A,B) and vs(B,A) measure the same games
    delta_hero = rad_hero_mean - dire_hero_mean
    delta_player = rad_pl_mean - dire_pl_mean
    delta_vs = 0.5 * (rad_vs_mean - dire_vs_mean)

    hw, pw, vw = _pick_weights(any_player)
    draft_edge = hw * delta_hero + pw * delta_player + vw * delta_vs
    base_logit = SCORE_LOGIT_K * draft_edge

    # Optional exact-lineup history: shrink small samples and blend cleanly in log-odds
    if draft_matchup_wr is not None and lineup_match_count > 0:
        shrunk_matchup_wr = (
            draft_matchup_wr * lineup_match_count + 0.5 * LINEUP_PRIOR_GAMES
        ) / (lineup_match_count + LINEUP_PRIOR_GAMES)
        lineup_weight = min(0.35, 0.35 * lineup_match_count / (lineup_match_count + 8.0))
        final_logit = (1.0 - lineup_weight) * base_logit + lineup_weight * _logit(shrunk_matchup_wr)
    else:
        final_logit = base_logit

    rad_prob = _clamp01(_sigmoid(final_logit))
    rad_r = round(rad_prob, 4)

    return {
        "radiant_win_probability": rad_r,
        "dire_win_probability": round(1.0 - rad_r, 4),
        "draft_matchup_wr": round(draft_matchup_wr, 4) if draft_matchup_wr is not None else None,
        "radiant_pick_scores": [round(s, 4) for s in rad_scores],
        "dire_pick_scores": [round(s, 4) for s in dire_scores],
        "radiant_pick_breakdown": [
            {k: round(v, 4) for k, v in b.items()} for b in rad_breakdown
        ],
        "dire_pick_breakdown": [
            {k: round(v, 4) for k, v in b.items()} for b in dire_breakdown
        ],
    }
