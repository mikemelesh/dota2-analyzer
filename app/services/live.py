"""Real-time live match win probability in log-odds (logit) space.

Research basis (Yang et al. 2017 arXiv:1701.03162):
- Gold / XP / objective differentials dominate mid-to-late-game prediction.
- Prior features (prematch + draft) decay smoothly as game time advances.

Method:
- Gold/XP leads map via Elo-equivalent log-odds with a time-varying scale that
  accounts for early-game noise and late-game net-worth inflation.
- Missing XP lead (OpenDota /live sends 0) does not dampen the gold signal.
- Towers destroyed and barracks standing combine additively in log-odds space
  (diminishing returns near 0/1, never saturating linearly).
- Final probability updates the combined_pre_draft prior smoothly from t=0:
  logit(P_final) = exp(-min / 25) * logit(P_prior) + state_logit + item_logit
"""
from __future__ import annotations

import math
from sqlalchemy.orm import Session

from app.models.analytics import ItemTimingScenario
from app.services.combine import combined_pre_draft

LN10 = math.log(10.0)
TOWER_LOGIT = 0.14      # ~+3.5% per net tower at 50/50
BARRACKS_LOGIT = 0.28   # ~+7.0% per net barracks (~+14% per lane, ~+34% for mega creeps at 50/50)
PRIOR_DECAY_MIN = 25.0  # e-folding decay time of pre-game prior (minutes)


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


def _elo_prob(advantage: float, scale: float) -> float:
    """Elo/logistic: advantage mapped like rating points (overflow-safe)."""
    if scale <= 0:
        return 0.5
    return _sigmoid(LN10 * advantage / scale)


def _game_state_logit(
    game_time: int,
    radiant_gold_lead: int,
    radiant_xp_lead: int,
    towers_radiant_down: int,
    towers_dire_down: int,
    radiant_barracks: int = 6,
    dire_barracks: int = 6,
) -> float:
    """Log-odds advantage for Radiant from current in-game state."""
    minute = max(0.0, game_time / 60.0) if game_time > 0 else 0.0

    # Early-game noise floor + late-game net-worth inflation
    gold_scale = 8500.0 + 150.0 * minute + 3500.0 * math.exp(-minute / 5.0)
    xp_scale = gold_scale * 1.35

    gold_logit = LN10 * float(radiant_gold_lead) / gold_scale
    xp_logit = LN10 * float(radiant_xp_lead) / xp_scale

    # OpenDota /live omits XP lead (sends 0): don't dampen gold by 30% when XP is absent
    if radiant_xp_lead == 0 and radiant_gold_lead != 0:
        resource_logit = gold_logit
    else:
        resource_logit = 0.70 * gold_logit + 0.30 * xp_logit

    # More Dire towers destroyed -> positive (favors Radiant)
    tower_diff = towers_dire_down - towers_radiant_down
    # More Radiant barracks standing than Dire barracks standing -> positive (favors Radiant)
    barracks_diff = radiant_barracks - dire_barracks

    return resource_logit + tower_diff * TOWER_LOGIT + barracks_diff * BARRACKS_LOGIT


def game_state_probability(
    game_time: int,
    radiant_gold_lead: int,
    radiant_xp_lead: int,
    towers_radiant_down: int,
    towers_dire_down: int,
    radiant_barracks: int = 6,
    dire_barracks: int = 6,
) -> float:
    """Radiant win probability from current game state."""
    state_logit = _game_state_logit(
        game_time=game_time,
        radiant_gold_lead=radiant_gold_lead,
        radiant_xp_lead=radiant_xp_lead,
        towers_radiant_down=towers_radiant_down,
        towers_dire_down=towers_dire_down,
        radiant_barracks=radiant_barracks,
        dire_barracks=dire_barracks,
    )
    return _clamp01(_sigmoid(state_logit))


def _player_side_sign(p: dict) -> int:
    """Return +1 for Radiant, -1 for Dire, 0 if side cannot be determined."""
    if "is_radiant" in p and p["is_radiant"] is not None:
        return 1 if bool(p["is_radiant"]) else -1
    if "isRadiant" in p and p["isRadiant"] is not None:
        return 1 if bool(p["isRadiant"]) else -1
    team = p.get("team")
    if team is not None:
        if isinstance(team, str):
            t = team.strip().lower()
            if t in ("radiant", "0"):
                return 1
            if t in ("dire", "1"):
                return -1
        elif isinstance(team, int) and not isinstance(team, bool):
            if team == 0:
                return 1
            if team == 1:
                return -1
    slot = p.get("player_slot")
    if isinstance(slot, int) and not isinstance(slot, bool):
        return 1 if slot < 128 else -1
    return 0


def item_timing_probability(
    player_items: list[dict],
    db: Session | None,
) -> float:
    """
    Odds multiplier centered at 1.0 from synced ItemTimingScenario rows.

    Values > 1.0 favor Radiant, < 1.0 favor Dire (ln(mult) is added directly in logit space).
    Players whose side (Radiant vs Dire) is unknown are skipped so they never shift the wrong team.
    """
    if not player_items or not db:
        return 1.0

    total_factor = 0.0
    count = 0
    for p in player_items:
        if not isinstance(p, dict):
            continue
        side_sign = _player_side_sign(p)
        if side_sign == 0:
            continue
        hero_id = p.get("hero_id")
        items = p.get("items") or p.get("purchase_log") or []
        for it in items:
            if not isinstance(it, dict):
                continue
            name = it.get("name") or it.get("key", "").replace("item_", "")
            time_bought = it.get("time", 0)
            if not name or time_bought <= 0:
                continue
            bucket = (time_bought // 300) * 300
            row = (
                db.query(ItemTimingScenario)
                .filter(
                    ItemTimingScenario.hero_id == hero_id,
                    ItemTimingScenario.item_name == name,
                    ItemTimingScenario.time_bucket == bucket,
                )
                .first()
            )
            if row and row.win_rate is not None:
                total_factor += side_sign * (float(row.win_rate) - 0.5)
                count += 1
    if count == 0:
        return 1.0
    # Shrink small item counts toward 0 so 1 item cannot saturate the adjustment
    avg = total_factor / max(count, 4)
    item_logit = max(-0.20, min(0.20, avg * 1.2))
    return math.exp(item_logit)


def live_win_probability(
    match_id: int,
    game_time: int,
    radiant_gold_lead: int,
    radiant_xp_lead: int,
    towers_destroyed: dict,
    player_items: list[dict],
    draft_probability: float,
    prematch_probability: float,
    db: Session | None = None,
) -> dict:
    """
    Bayesian log-odds update of combined_pre_draft(prematch, draft) with live game state.

    Continuous at t=0 -> t=1s (starts from exact combined_pre_draft prior, decays smoothly
    as game time progresses) and strictly symmetric under Radiant <-> Dire swap.
    """
    towers_radiant = max(0, min(11, towers_destroyed.get("radiant", 0)))
    towers_dire = max(0, min(11, towers_destroyed.get("dire", 0)))
    barracks_radiant = max(0, min(6, towers_destroyed.get("radiant_barracks", 6)))
    barracks_dire = max(0, min(6, towers_destroyed.get("dire_barracks", 6)))

    state_logit = _game_state_logit(
        game_time=game_time,
        radiant_gold_lead=radiant_gold_lead,
        radiant_xp_lead=radiant_xp_lead,
        towers_radiant_down=towers_radiant,
        towers_dire_down=towers_dire,
        radiant_barracks=barracks_radiant,
        dire_barracks=barracks_dire,
    )
    state_prob = _clamp01(_sigmoid(state_logit))

    item_mult = item_timing_probability(player_items, db)
    item_logit = math.log(item_mult) if item_mult > 0 else 0.0

    prior_prob = combined_pre_draft(prematch_probability, draft_probability)
    prior_logit = _logit(prior_prob)

    minute = max(0.0, game_time / 60.0) if game_time > 0 else 0.0
    prior_weight = math.exp(-minute / PRIOR_DECAY_MIN)

    final_logit = prior_weight * prior_logit + state_logit + item_logit
    prob = _clamp01(_sigmoid(final_logit))
    rad_r = round(prob, 4)

    return {
        "radiant_win_probability": rad_r,
        "dire_win_probability": round(1.0 - rad_r, 4),
        "components": {
            "prematch": round(prematch_probability, 4),
            "draft": round(draft_probability, 4),
            "game_state": round(state_prob, 4),
            "item_timing_multiplier": round(item_mult, 4),
        },
        "game_time_seconds": game_time,
    }
