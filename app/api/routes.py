"""API routes — orchestration for prematch, draft, live, and stored snapshots."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.schemas.prematch import (
    PrematchRequest,
    PrematchResponse,
    BatchPrematchRequest,
    BatchPrematchResponse,
)
from app.schemas.draft import DraftRequest, DraftResponse
from app.schemas.live import LiveUpdateRequest, LiveUpdateResponse
from app.schemas.prediction import FullPredictionRequest, WinProbabilityResponse
from app.services.prematch import prematch_win_probability
from app.services.draft import draft_win_probability
from app.services.live import live_win_probability
from app.services.opendota import (
    get_live_games,
    get_match,
    get_heroes_constants,
    get_pro_matches,
    get_series_matches,
)
from app.services.prediction_store import (
    get_snapshot,
    snapshot_to_prematch_dict,
    snapshot_to_full_response,
    save_baseline_snapshot,
    save_prematch_snapshot,
    save_full_snapshot,
    record_match_outcome,
    refresh_combined_weights,
    compute_accuracy_stats,
)
from app.services.combine import combined_pre_draft
from app.services.telegram_bot import bot_runner
from app.core.sync import sync_hero_stats, sync_item_timings

router = APIRouter(prefix="/api", tags=["analysis"])


def _picks_from_opendota_match(match: dict) -> tuple[list[dict], list[dict]]:
    rad: list[dict] = []
    dire: list[dict] = []
    for p in match.get("players") or []:
        if not isinstance(p, dict) or not p.get("hero_id"):
            continue
        pick = {"hero_id": p["hero_id"], "account_id": p.get("account_id") or 0}
        is_rad = p.get("isRadiant")
        slot = p.get("player_slot")
        if is_rad is True or (isinstance(slot, int) and slot < 128):
            rad.append(pick)
        else:
            dire.append(pick)
    return rad, dire


def _result_from_snapshot(row) -> dict:
    return snapshot_to_prematch_dict(row)


@router.post("/prematch", response_model=PrematchResponse)
async def analyze_prematch(req: PrematchRequest, db: Session = Depends(get_db)):
    """Pre-match win probability. With match_id+persist, returns/stores frozen snapshot."""
    if req.match_id and req.persist:
        cached = get_snapshot(db, req.match_id)
        if cached and cached.frozen:
            return PrematchResponse(**snapshot_to_prematch_dict(cached))

    result = await prematch_win_probability(
        req.radiant_team_id,
        req.dire_team_id,
        before_start_time=req.before_start_time,
        exclude_match_id=req.match_id,
    )

    if req.match_id and req.persist:
        save_prematch_snapshot(
            db,
            match_id=req.match_id,
            radiant_team_id=req.radiant_team_id,
            dire_team_id=req.dire_team_id,
            start_time=req.before_start_time,
            prematch=result,
            radiant_win=req.radiant_win,
        )
        result["from_cache"] = False
        result["match_id"] = req.match_id

    return PrematchResponse(**{k: v for k, v in result.items() if k in PrematchResponse.model_fields})


@router.post("/predictions/prematch-batch", response_model=BatchPrematchResponse)
async def batch_prematch(req: BatchPrematchRequest, db: Session = Depends(get_db)):
    """
    Batch predictions for finished pro matches.
    Frozen snapshots are reused. Missing draft is filled once from match picks
    (no findMatches) so cards/accuracy can use 0.55 draft + 0.45 prematch.
    """

    results: dict = {}
    pending = list(req.matches)
    need_draft: list = []

    for i in range(0, len(pending), 3):
        chunk = pending[i : i + 3]
        to_fetch = []
        for item in chunk:
            cached = get_snapshot(db, item.match_id)
            if cached and (cached.frozen or cached.baseline_frozen):
                if cached.draft_probability is not None:
                    # Record actual winner & lock snapshot without recalculating
                    record_match_outcome(db, cached, item.radiant_win, freeze=True)
                    refresh_combined_weights(db, cached)
                    results[str(item.match_id)] = _result_from_snapshot(cached)
                else:
                    record_match_outcome(db, cached, item.radiant_win, freeze=cached.frozen)
                    need_draft.append((item, cached))
                    results[str(item.match_id)] = _result_from_snapshot(cached)
            else:
                to_fetch.append(item)

        if not to_fetch:
            continue

        computed = await asyncio.gather(
            *[
                prematch_win_probability(
                    m.radiant_team_id,
                    m.dire_team_id,
                    before_start_time=m.start_time,
                    exclude_match_id=m.match_id,
                )
                for m in to_fetch
            ]
        )
        for m, result in zip(to_fetch, computed):
            row = save_prematch_snapshot(
                db,
                match_id=m.match_id,
                radiant_team_id=m.radiant_team_id,
                dire_team_id=m.dire_team_id,
                start_time=m.start_time,
                prematch=result,
                radiant_win=m.radiant_win,
                captured_stage="post_match",
            )
            result["from_cache"] = False
            result["match_id"] = m.match_id
            result["draft_probability"] = None
            result["combined_probability"] = None
            result["captured_stage"] = row.captured_stage
            result["baseline_frozen"] = bool(row.baseline_frozen)
            results[str(m.match_id)] = result
            need_draft.append((m, row))

    # Upgrade snapshots with draft (cached hero matchups; skip lineup history)
    for j in range(0, len(need_draft), 2):
        pair = need_draft[j : j + 2]
        matches_data = await asyncio.gather(
            *[get_match(item.match_id) for item, _row in pair],
            return_exceptions=True,
        )
        draft_jobs = []
        job_meta = []
        for (item, row), match in zip(pair, matches_data):
            if isinstance(match, Exception) or not isinstance(match, dict):
                continue
            rad, dire = _picks_from_opendota_match(match)
            if not rad or not dire:
                continue
            start_ts = item.start_time or match.get("start_time")
            outcome = (
                item.radiant_win
                if item.radiant_win is not None
                else match.get("radiant_win")
            )
            draft_jobs.append(
                draft_win_probability(
                    rad,
                    dire,
                    include_lineup_history=False,
                    exclude_match_id=item.match_id,
                    before_start_time=start_ts,
                    radiant_win=outcome,
                )
            )
            job_meta.append((item, row, start_ts, outcome))
        if not draft_jobs:
            continue
        drafts = await asyncio.gather(*draft_jobs, return_exceptions=True)
        for (item, row, start_ts, outcome), draft in zip(job_meta, drafts):
            if isinstance(draft, Exception) or not isinstance(draft, dict):
                continue
            draft_prob = float(draft["radiant_win_probability"])
            pre = float(row.prematch_probability)
            combined = round(combined_pre_draft(pre, draft_prob), 4)
            saved = save_full_snapshot(
                db,
                match_id=item.match_id,
                radiant_team_id=item.radiant_team_id,
                dire_team_id=item.dire_team_id,
                start_time=start_ts,
                response={
                    "pre_match_probability": pre,
                    "pre_match_components": {
                        "rating_probability": row.rating_probability,
                        "form_probability": row.form_probability,
                        "h2h_probability": row.h2h_probability,
                    },
                    "draft_probability": draft_prob,
                    "combined_pre_draft_probability": combined,
                    "final_win_probability": combined,
                    "live_components": None,
                    "live_state_probability": None,
                    "item_timing_factor": None,
                    "draft_breakdown": None,
                },
                radiant_win=outcome,
                freeze=True,
                captured_stage=row.captured_stage or "post_match",
            )
            payload = results.get(str(item.match_id), {})
            payload["draft_probability"] = saved.draft_probability
            payload["combined_probability"] = saved.combined_probability
            payload["captured_stage"] = saved.captured_stage
            payload["baseline_frozen"] = bool(saved.baseline_frozen)
            results[str(item.match_id)] = payload

    return BatchPrematchResponse(results=results)


@router.get("/predictions/stats")
async def get_prediction_stats(db: Session = Depends(get_db)):
    """Persistent accuracy statistics across all saved match prediction snapshots."""
    return compute_accuracy_stats(db)


@router.get("/predictions/{match_id}")
async def get_stored_prediction(match_id: int, db: Session = Depends(get_db)):
    """Return frozen snapshot if it exists."""
    row = get_snapshot(db, match_id)
    if not row:
        return {"found": False}
    if row.source == "full":
        return {"found": True, **snapshot_to_full_response(row)}
    return {"found": True, **snapshot_to_prematch_dict(row), "frozen": row.frozen, "source": row.source}


@router.post("/draft", response_model=DraftResponse)
async def analyze_draft(req: DraftRequest):
    """Draft win probability. Partial lineups (1+ heroes) are valid."""
    rad = [{"hero_id": p.hero_id, "account_id": p.account_id or 0} for p in req.radiant_picks]
    dire = [{"hero_id": p.hero_id, "account_id": p.account_id or 0} for p in req.dire_picks]
    result = await draft_win_probability(
        rad,
        dire,
        include_lineup_history=req.include_lineup_history,
    )
    return DraftResponse(**result)


@router.post("/live", response_model=LiveUpdateResponse)
async def analyze_live(req: LiveUpdateRequest, db: Session = Depends(get_db)):
    """Real-time win probability. Pass frozen prematch/draft from earlier analysis."""
    pl_items = [
        {
            "hero_id": p.hero_id,
            "account_id": p.account_id,
            "is_radiant": p.is_radiant,
            "team": p.team,
            "player_slot": p.player_slot,
            "items": p.items or [],
            "purchase_log": p.purchase_log or [],
        }
        for p in req.player_items
    ]
    result = live_win_probability(
        match_id=req.match_id,
        game_time=req.game_time,
        radiant_gold_lead=req.radiant_gold_lead,
        radiant_xp_lead=req.radiant_xp_lead,
        towers_destroyed=req.towers_destroyed,
        player_items=pl_items,
        draft_probability=req.draft_probability,
        prematch_probability=req.prematch_probability,
        db=db,
    )
    return LiveUpdateResponse(**result)


@router.get("/live/games")
async def list_live_games():
    return await get_live_games()


@router.get("/constants/heroes")
async def heroes_constants():
    return await get_heroes_constants()


@router.get("/pro-matches")
async def pro_matches(less_than_match_id: int | None = None):
    return await get_pro_matches(less_than_match_id)


@router.get("/match/{match_id}")
async def get_match_data(match_id: int):
    return await get_match(match_id)


@router.get("/series/{series_id}")
async def series_matches(
    series_id: int,
    match_id: int | None = None,
    radiant_team_id: int | None = None,
    dire_team_id: int | None = None,
    start_time: int | None = None,
):
    """Maps that belong to a BO3/BO5 series (or clustered H2H if series_id is 0)."""
    return await get_series_matches(
        series_id if series_id > 0 else None,
        radiant_team_id=radiant_team_id,
        dire_team_id=dire_team_id,
        start_time=start_time,
        current_match_id=match_id,
    )


@router.post("/prediction/full", response_model=WinProbabilityResponse)
async def full_prediction(req: FullPredictionRequest, db: Session = Depends(get_db)):
    """
    Full pipeline.
    - While a match is LIVE with full 5v5 picks, freezes the pre-match + draft
      baseline in SQLite so later polling and match completion never recalculate it.
    - For finished matches (freeze_if_finished=True), reuses any live baseline or
      frozen snapshot and records the actual outcome without leaking future data.
    """
    from_cache = False
    cached_row = get_snapshot(db, req.match_id) if req.match_id else None
    cached_baseline = None
    cached_prematch_only = None

    if cached_row is not None:
        if cached_row.frozen and cached_row.source == "full" and cached_row.final_probability is not None:
            if req.freeze_if_finished:
                record_match_outcome(db, cached_row, req.radiant_win, freeze=True)
                return WinProbabilityResponse(**snapshot_to_full_response(cached_row))
        if (cached_row.frozen or cached_row.baseline_frozen) and cached_row.draft_probability is not None:
            if req.freeze_if_finished:
                record_match_outcome(db, cached_row, req.radiant_win, freeze=True)
                return WinProbabilityResponse(**snapshot_to_full_response(cached_row))
            cached_baseline = cached_row
        elif cached_row.frozen and cached_row.prematch_probability is not None:
            cached_prematch_only = cached_row

    draft_prob = 0.5
    draft_breakdown = None
    valid_rad = [
        {"hero_id": int(p["hero_id"]), "account_id": p.get("account_id") or 0}
        for p in (req.radiant_picks or [])
        if p and (p.get("hero_id") or 0) > 0
    ]
    valid_dire = [
        {"hero_id": int(p["hero_id"]), "account_id": p.get("account_id") or 0}
        for p in (req.dire_picks or [])
        if p and (p.get("hero_id") or 0) > 0
    ]
    has_any_draft = bool(valid_rad and valid_dire)
    has_complete_draft = len(valid_rad) >= 5 and len(valid_dire) >= 5
    before = req.before_start_time or req.start_time
    outcome_for_exclusion = req.radiant_win if req.freeze_if_finished else None
    captured_stage = "post_match" if req.freeze_if_finished else ("live" if req.game_time > 0 else "prematch")

    if cached_baseline is not None:
        prematch_prob = float(cached_baseline.prematch_probability)
        pre_components = {
            "rating_probability": cached_baseline.rating_probability,
            "form_probability": cached_baseline.form_probability,
            "h2h_probability": cached_baseline.h2h_probability,
        }
        draft_prob = float(cached_baseline.draft_probability)
        if cached_baseline.components_json:
            try:
                import json as _json
                draft_breakdown = _json.loads(cached_baseline.components_json).get("draft_breakdown")
            except Exception:
                draft_breakdown = None
        captured_stage = cached_baseline.captured_stage or captured_stage
        from_cache = True
    elif cached_prematch_only is not None:
        prematch_prob = float(cached_prematch_only.prematch_probability)
        pre_components = {
            "rating_probability": cached_prematch_only.rating_probability,
            "form_probability": cached_prematch_only.form_probability,
            "h2h_probability": cached_prematch_only.h2h_probability,
        }
        captured_stage = cached_prematch_only.captured_stage or captured_stage
        from_cache = True
        if has_any_draft:
            draft_result = await draft_win_probability(
                valid_rad,
                valid_dire,
                include_lineup_history=req.include_lineup_history,
                exclude_match_id=req.match_id,
                before_start_time=before,
                radiant_win=outcome_for_exclusion,
            )
            draft_prob = draft_result["radiant_win_probability"]
            draft_breakdown = {
                "radiant_pick_scores": draft_result.get("radiant_pick_scores", []),
                "dire_pick_scores": draft_result.get("dire_pick_scores", []),
                "radiant_pick_breakdown": draft_result.get("radiant_pick_breakdown", []),
                "dire_pick_breakdown": draft_result.get("dire_pick_breakdown", []),
                "draft_matchup_wr": draft_result.get("draft_matchup_wr"),
            }
    elif has_any_draft:
        pre, draft_result = await asyncio.gather(
            prematch_win_probability(
                req.radiant_team_id,
                req.dire_team_id,
                before_start_time=before,
                exclude_match_id=req.match_id,
            ),
            draft_win_probability(
                valid_rad,
                valid_dire,
                include_lineup_history=req.include_lineup_history,
                exclude_match_id=req.match_id,
                before_start_time=before,
                radiant_win=outcome_for_exclusion,
            ),
        )
        prematch_prob = pre["radiant_win_probability"]
        pre_components = pre.get("components", {})
        draft_prob = draft_result["radiant_win_probability"]
        draft_breakdown = {
            "radiant_pick_scores": draft_result.get("radiant_pick_scores", []),
            "dire_pick_scores": draft_result.get("dire_pick_scores", []),
            "radiant_pick_breakdown": draft_result.get("radiant_pick_breakdown", []),
            "dire_pick_breakdown": draft_result.get("dire_pick_breakdown", []),
            "draft_matchup_wr": draft_result.get("draft_matchup_wr"),
        }
    else:
        pre = await prematch_win_probability(
            req.radiant_team_id,
            req.dire_team_id,
            before_start_time=before,
            exclude_match_id=req.match_id,
        )
        prematch_prob = pre["radiant_win_probability"]
        pre_components = pre.get("components", {})

    combined = round(combined_pre_draft(prematch_prob, draft_prob), 4)

    baseline_frozen = bool(cached_baseline is not None)
    # Persist immutable live/prematch baseline once both teams & 5v5 picks are known
    if (
        not req.freeze_if_finished
        and cached_baseline is None
        and req.match_id
        and req.radiant_team_id
        and req.dire_team_id
        and has_complete_draft
    ):
        saved_base = save_baseline_snapshot(
            db,
            match_id=req.match_id,
            radiant_team_id=req.radiant_team_id,
            dire_team_id=req.dire_team_id,
            start_time=before,
            prematch_probability=prematch_prob,
            pre_match_components=pre_components,
            draft_probability=draft_prob,
            combined_probability=combined,
            draft_breakdown=draft_breakdown,
            captured_stage="live" if req.game_time > 0 else "prematch",
        )
        captured_stage = saved_base.captured_stage
        baseline_frozen = bool(saved_base.baseline_frozen)

    live_prob = None
    item_factor = None
    live_components = None
    if req.game_time > 0 and req.match_id:
        live_result = live_win_probability(
            match_id=req.match_id,
            game_time=req.game_time,
            radiant_gold_lead=req.radiant_gold_lead,
            radiant_xp_lead=req.radiant_xp_lead,
            towers_destroyed=req.towers_destroyed,
            player_items=req.player_items or [],
            draft_probability=draft_prob,
            prematch_probability=prematch_prob,
            db=db,
        )
        live_prob = live_result["radiant_win_probability"]
        item_factor = live_result["components"].get("item_timing_multiplier")
        live_components = live_result.get("components", {})

    final = live_prob if live_prob is not None else combined
    final = round(max(0.01, min(0.99, final)), 4)

    resp = WinProbabilityResponse(
        match_id=req.match_id,
        pre_match_probability=prematch_prob,
        pre_match_components=pre_components,
        draft_probability=draft_prob,
        draft_breakdown=draft_breakdown,
        combined_pre_draft_probability=combined,
        live_state_probability=live_prob,
        live_components=live_components,
        item_timing_factor=item_factor,
        final_win_probability=final,
        radiant_win=final,
        dire_win=round(1 - final, 4),
        from_cache=from_cache,
        captured_stage=captured_stage,
        baseline_frozen=baseline_frozen,
    )

    if req.match_id and req.freeze_if_finished:
        saved = save_full_snapshot(
            db,
            match_id=req.match_id,
            radiant_team_id=req.radiant_team_id,
            dire_team_id=req.dire_team_id,
            start_time=before,
            response=resp.model_dump(),
            radiant_win=req.radiant_win,
            freeze=True,
            captured_stage="post_match",
        )
        resp.captured_stage = saved.captured_stage
        resp.baseline_frozen = bool(saved.baseline_frozen)

    return resp


@router.post("/sync/init")
async def initialize_data(db: Session = Depends(get_db)):
    await sync_hero_stats(db)
    return {"status": "Hero stats synchronized"}


@router.post("/sync/item-timings")
async def sync_items(hero_id: int, item_name: str, db: Session = Depends(get_db)):
    await sync_item_timings(db, hero_id, item_name)
    return {"status": f"Item timings synced for hero {hero_id}, item {item_name}"}


@router.get("/bot/status")
def telegram_bot_status(db: Session = Depends(get_db)):
    """Health & statistics for the embedded Telegram bot worker."""
    return bot_runner.status_dict(db)
