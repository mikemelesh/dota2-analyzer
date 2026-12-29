from pydantic import BaseModel
from typing import List


class PrematchRequest(BaseModel):
    radiant_team_id: int
    dire_team_id: int
    match_id: int | None = None
    before_start_time: int | None = None
    radiant_win: bool | None = None
    # If match_id set, persist/read frozen snapshot
    persist: bool = False


class PrematchResponse(BaseModel):
    radiant_win_probability: float
    dire_win_probability: float
    components: dict
    radiant_form: float | None = None
    dire_form: float | None = None
    radiant_matches_analyzed: int = 0
    dire_matches_analyzed: int = 0
    from_cache: bool = False
    match_id: int | None = None
    captured_stage: str | None = None
    baseline_frozen: bool = False


class BatchPrematchItem(BaseModel):
    match_id: int
    radiant_team_id: int
    dire_team_id: int
    start_time: int | None = None
    radiant_win: bool | None = None


class BatchPrematchRequest(BaseModel):
    matches: List[BatchPrematchItem]


class BatchPrematchResponse(BaseModel):
    results: dict  # match_id -> PrematchResponse-like dict
