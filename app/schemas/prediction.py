from pydantic import BaseModel
from typing import List, Dict, Any


class FullPredictionRequest(BaseModel):
    radiant_team_id: int
    dire_team_id: int
    radiant_picks: List[Dict[str, Any]] = []
    dire_picks: List[Dict[str, Any]] = []
    match_id: int | None = None
    game_time: int = 0
    radiant_gold_lead: int = 0
    radiant_xp_lead: int = 0
    towers_destroyed: Dict[str, int] = {}
    player_items: List[Dict[str, Any]] = []
    # History cutoff for finished matches (unix start_time)
    before_start_time: int | None = None
    # Skip expensive findMatches on list cards
    include_lineup_history: bool = True
    # If true and match finished, freeze snapshot in DB
    freeze_if_finished: bool = False
    radiant_win: bool | None = None
    start_time: int | None = None


class WinProbabilityResponse(BaseModel):
    match_id: int | None
    pre_match_probability: float
    pre_match_components: dict | None = None
    draft_probability: float
    draft_breakdown: dict | None = None
    combined_pre_draft_probability: float
    live_state_probability: float | None = None
    live_components: dict | None = None
    item_timing_factor: float | None = None
    final_win_probability: float
    radiant_win: float
    dire_win: float
    from_cache: bool = False
    captured_stage: str | None = None
    baseline_frozen: bool = False
