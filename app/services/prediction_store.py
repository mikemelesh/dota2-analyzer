"""Persist finished-match predictions so form/H2H aren't recomputed after later games."""
from __future__ import annotations

import json
from sqlalchemy.orm import Session

from app.models.prediction import MatchPredictionSnapshot
from app.services.combine import combined_pre_draft


def get_snapshot(db: Session, match_id: int) -> MatchPredictionSnapshot | None:
    return db.get(MatchPredictionSnapshot, match_id)


def snapshot_to_prematch_dict(row: MatchPredictionSnapshot) -> dict:
    return {
        "radiant_win_probability": row.prematch_probability,
        "dire_win_probability": round(1 - row.prematch_probability, 4),
        "components": {
            "rating_probability": row.rating_probability,
            "form_probability": row.form_probability,
            "h2h_probability": row.h2h_probability,
        },
        "radiant_form": None,
        "dire_form": None,
        "radiant_matches_analyzed": 0,
        "dire_matches_analyzed": 0,
        "from_cache": True,
        "match_id": row.match_id,
        "draft_probability": row.draft_probability,
        "combined_probability": row.combined_probability,
        "captured_stage": row.captured_stage,
        "baseline_frozen": bool(row.baseline_frozen),
    }


def refresh_combined_weights(db: Session, row: MatchPredictionSnapshot) -> MatchPredictionSnapshot:
    """Recompute 0.45 prematch + 0.55 draft on stored snapshots (no OpenDota)."""
    if row.draft_probability is None or row.prematch_probability is None:
        return row
    new_c = round(combined_pre_draft(row.prematch_probability, row.draft_probability), 4)
    if row.combined_probability == new_c:
        return row
    row.combined_probability = new_c
    row.final_probability = new_c
    db.commit()
    db.refresh(row)
    return row


def snapshot_to_full_response(row: MatchPredictionSnapshot) -> dict:
    """Rebuild WinProbabilityResponse fields from a frozen snapshot."""
    extra: dict = {}
    if row.components_json:
        try:
            extra = json.loads(row.components_json)
        except json.JSONDecodeError:
            extra = {}
    final = row.final_probability if row.final_probability is not None else row.prematch_probability
    combined = row.combined_probability if row.combined_probability is not None else final
    return {
        "match_id": row.match_id,
        "pre_match_probability": row.prematch_probability,
        "pre_match_components": {
            "rating_probability": row.rating_probability,
            "form_probability": row.form_probability,
            "h2h_probability": row.h2h_probability,
        },
        "draft_probability": row.draft_probability if row.draft_probability is not None else 0.5,
        "draft_breakdown": extra.get("draft_breakdown"),
        "combined_pre_draft_probability": combined,
        "live_state_probability": extra.get("live_state_probability"),
        "live_components": extra.get("live_components"),
        "item_timing_factor": extra.get("item_timing_factor"),
        "final_win_probability": final,
        "radiant_win": final,
        "dire_win": round(1 - final, 4),
        "from_cache": True,
        "captured_stage": row.captured_stage,
        "baseline_frozen": bool(row.baseline_frozen),
    }


def record_match_outcome(
    db: Session,
    row: MatchPredictionSnapshot,
    radiant_win: bool | None,
    *,
    freeze: bool = False,
) -> MatchPredictionSnapshot:
    """Record actual result (and optionally lock frozen=True) without changing probabilities."""
    changed = False
    if radiant_win is not None and row.radiant_win is None:
        row.radiant_win = radiant_win
        changed = True
    if freeze and not row.frozen:
        row.frozen = True
        changed = True
    if freeze and row.combined_probability is not None and row.final_probability != row.combined_probability:
        row.final_probability = row.combined_probability
        changed = True
    if changed:
        db.commit()
        db.refresh(row)
    return row


def save_baseline_snapshot(
    db: Session,
    *,
    match_id: int,
    radiant_team_id: int,
    dire_team_id: int,
    start_time: int | None,
    prematch_probability: float,
    pre_match_components: dict | None,
    draft_probability: float,
    combined_probability: float,
    draft_breakdown: dict | None = None,
    captured_stage: str = "live",
) -> MatchPredictionSnapshot:
    """Freeze pre-match + 5v5 draft baseline while a match is live/prematch.

    Once baseline_frozen=True, later polling and post-match completion never
    overwrite these probabilities — preventing self-referential winrate drift.
    """
    existing = get_snapshot(db, match_id)
    if existing and (existing.frozen or existing.baseline_frozen) and existing.draft_probability is not None:
        return existing

    comps = pre_match_components or {}
    row = existing or MatchPredictionSnapshot(match_id=match_id)
    if not existing:
        row.radiant_team_id = radiant_team_id
        row.dire_team_id = dire_team_id
        row.captured_stage = captured_stage
    elif not row.captured_stage or row.captured_stage == "post_match":
        # Preserve earliest non-post-match capture stage if upgrading prematch->live_baseline
        if captured_stage in ("live", "prematch"):
            row.captured_stage = captured_stage
    if start_time is not None and row.start_time is None:
        row.start_time = start_time

    # Preserve previously frozen prematch values if upgrading from prematch-only
    if not existing or not existing.baseline_frozen:
        row.prematch_probability = float(prematch_probability)
        row.rating_probability = comps.get("rating_probability")
        row.form_probability = comps.get("form_probability")
        row.h2h_probability = comps.get("h2h_probability")
        used_pre = row.prematch_probability
    else:
        used_pre = float(row.prematch_probability)

    row.draft_probability = float(draft_probability)
    row.combined_probability = round(combined_pre_draft(used_pre, row.draft_probability), 4)
    # Stored final_probability holds the leak-free pre-game combined forecast
    row.final_probability = row.combined_probability
    row.baseline_frozen = True
    row.frozen = False  # becomes True once match finishes & outcome is recorded
    row.source = "live_baseline"
    row.components_json = json.dumps(
        {
            "pre_match_components": {
                "rating_probability": row.rating_probability,
                "form_probability": row.form_probability,
                "h2h_probability": row.h2h_probability,
            },
            "live_components": None,
            "live_state_probability": None,
            "item_timing_factor": None,
            "draft_breakdown": draft_breakdown,
        }
    )

    if not existing:
        db.add(row)
    db.commit()
    db.refresh(row)
    return row


def save_prematch_snapshot(
    db: Session,
    *,
    match_id: int,
    radiant_team_id: int,
    dire_team_id: int,
    start_time: int | None,
    prematch: dict,
    radiant_win: bool | None = None,
    captured_stage: str = "post_match",
) -> MatchPredictionSnapshot:
    existing = get_snapshot(db, match_id)
    comps = prematch.get("components") or {}
    if existing and (existing.frozen or existing.baseline_frozen):
        # Already frozen — never overwrite probabilities
        return record_match_outcome(db, existing, radiant_win, freeze=existing.frozen)

    row = existing or MatchPredictionSnapshot(match_id=match_id)
    row.radiant_team_id = radiant_team_id
    row.dire_team_id = dire_team_id
    row.start_time = start_time
    row.prematch_probability = float(prematch["radiant_win_probability"])
    row.rating_probability = comps.get("rating_probability")
    row.form_probability = comps.get("form_probability")
    row.h2h_probability = comps.get("h2h_probability")
    row.final_probability = row.prematch_probability
    row.frozen = True
    row.baseline_frozen = True
    row.captured_stage = captured_stage
    row.source = "prematch"
    if radiant_win is not None:
        row.radiant_win = radiant_win
    row.components_json = json.dumps(comps)

    if not existing:
        db.add(row)
    db.commit()
    db.refresh(row)
    return row


def save_full_snapshot(
    db: Session,
    *,
    match_id: int,
    radiant_team_id: int,
    dire_team_id: int,
    start_time: int | None,
    response: dict,
    radiant_win: bool | None = None,
    freeze: bool = False,
    captured_stage: str = "post_match",
) -> MatchPredictionSnapshot:
    existing = get_snapshot(db, match_id)
    # Fully frozen full/baseline snapshots are immutable (except recording actual winner)
    if existing and (
        (existing.frozen and existing.source == "full" and freeze)
        or (existing.baseline_frozen and existing.draft_probability is not None)
    ):
        return record_match_outcome(db, existing, radiant_win, freeze=freeze)

    row = existing or MatchPredictionSnapshot(match_id=match_id)
    row.radiant_team_id = radiant_team_id
    row.dire_team_id = dire_team_id
    if start_time is not None:
        row.start_time = start_time

    # If upgrading from a frozen prematch-only snapshot, keep its prematch fields intact
    keep_prematch = bool(existing and existing.baseline_frozen and existing.prematch_probability is not None)
    if not keep_prematch:
        row.prematch_probability = float(response["pre_match_probability"])
        comps = response.get("pre_match_components") or {}
        row.rating_probability = comps.get("rating_probability")
        row.form_probability = comps.get("form_probability")
        row.h2h_probability = comps.get("h2h_probability")
        row.captured_stage = captured_stage
    else:
        comps = {
            "rating_probability": row.rating_probability,
            "form_probability": row.form_probability,
            "h2h_probability": row.h2h_probability,
        }

    row.draft_probability = response.get("draft_probability")
    row.combined_probability = response.get("combined_pre_draft_probability")
    if row.draft_probability is not None and row.prematch_probability is not None:
        row.combined_probability = round(combined_pre_draft(row.prematch_probability, row.draft_probability), 4)
    # Store pre-game combined as final when freezing a completed match so live gold doesn't leak
    row.final_probability = row.combined_probability if freeze and row.combined_probability is not None else response.get("final_win_probability")
    row.source = "full"
    row.frozen = freeze
    row.baseline_frozen = freeze or (row.draft_probability is not None)
    if radiant_win is not None:
        row.radiant_win = radiant_win
    row.components_json = json.dumps(
        {
            "pre_match_components": comps,
            "live_components": response.get("live_components"),
            "live_state_probability": response.get("live_state_probability"),
            "item_timing_factor": response.get("item_timing_factor"),
            "draft_breakdown": response.get("draft_breakdown"),
        }
    )
    if not existing:
        db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _bucket_accuracy(rows: list[MatchPredictionSnapshot]) -> dict:
    def _calc(attr: str) -> dict:
        total = 0
        correct = 0
        for r in rows:
            val = getattr(r, attr, None)
            if val is None or r.radiant_win is None:
                continue
            total += 1
            if (val >= 0.5 and r.radiant_win) or (val < 0.5 and not r.radiant_win):
                correct += 1
        return {
            "total": total,
            "correct": correct,
            "accuracy": round(correct / total, 4) if total > 0 else None,
        }

    return {
        "matches": len(rows),
        "combined": _calc("combined_probability"),
        "prematch": _calc("prematch_probability"),
        "draft": _calc("draft_probability"),
        "rating": _calc("rating_probability"),
        "form": _calc("form_probability"),
    }


def compute_accuracy_stats(db: Session) -> dict:
    """Compute persistent accuracy across all stored snapshots with known outcomes."""
    all_rows = db.query(MatchPredictionSnapshot).all()
    settled = [r for r in all_rows if r.radiant_win is not None]
    pending_live = sum(1 for r in all_rows if r.radiant_win is None and r.baseline_frozen)
    forward = [r for r in settled if r.captured_stage in ("live", "prematch")]
    post_match = [r for r in settled if r.captured_stage not in ("live", "prematch")]
    return {
        "total_snapshots": len(all_rows),
        "pending_live": pending_live,
        "forward": _bucket_accuracy(forward),
        "post_match": _bucket_accuracy(post_match),
        "overall": _bucket_accuracy(settled),
    }
