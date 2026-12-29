"""OpenDota API client - https://docs.opendota.com/

Features:
- Shared httpx client
- TTL cache
- Single-flight coalescing (concurrent identical requests share one HTTP call)
- Global concurrency cap to protect rate limits
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)
_invalid_api_key_warned = False

OPENDOTA_BASE = "https://api.opendota.com/api"

_cache: dict[str, tuple[Any, float]] = {}
_inflight: dict[str, asyncio.Future] = {}
_cache_lock = asyncio.Lock()
_http_sem = asyncio.Semaphore(4)  # cap concurrent OpenDota HTTP calls
_pace_lock = asyncio.Lock()
_last_req_ts: float = 0.0
_rate_limited_until: float = 0.0
_client: httpx.AsyncClient | None = None
_client_lock = asyncio.Lock()

CACHE_TTL_HERO_STATS = 3600
CACHE_TTL_HEROES = 86400
CACHE_TTL_TEAM = 600  # 10 min — teams change slowly
CACHE_TTL_TEAM_MATCHES = 300  # 5 min
CACHE_TTL_HERO_MATCHUPS = 3600
CACHE_TTL_PLAYER_HEROES = 600
CACHE_TTL_FIND_MATCHES = 1800
CACHE_TTL_MATCH = 20
CACHE_TTL_LIVE_GAMES = 20
CACHE_TTL_PRO_MATCHES = 90
CACHE_TTL_SERIES = 120

# Minimum interval between OpenDota HTTP calls when running on free tier (~60 req/min)
_FREE_TIER_MIN_INTERVAL_SEC = 0.45
_DEFAULT_429_COOLDOWN_SEC = 15.0


def _add_api_key(
    params: dict | list[tuple[str, Any]] | None,
    *,
    include_key: bool = True,
) -> dict | list[tuple[str, Any]]:
    use_key = include_key and bool(settings.OPENDOTA_API_KEY) and not _invalid_api_key_warned
    if isinstance(params, list):
        p = list(params)
        if use_key:
            p.append(("api_key", settings.OPENDOTA_API_KEY))
        return p
    p_dict = dict(params) if params else {}
    if use_key:
        p_dict["api_key"] = settings.OPENDOTA_API_KEY
    return p_dict


async def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is not None and not _client.is_closed:
        return _client
    async with _client_lock:
        if _client is None or _client.is_closed:
            _client = httpx.AsyncClient(
                base_url=OPENDOTA_BASE,
                timeout=30.0,
                headers={"Accept": "application/json"},
            )
        return _client


async def get(
    path: str,
    params: dict | list[tuple[str, Any]] | None = None,
    cache_key: str | None = None,
    cache_ttl: float | None = None,
) -> Any:
    """GET with optional TTL cache, single-flight dedup, and stale-on-429/5xx fallback."""
    if cache_key and cache_ttl:
        stale: Any = None
        has_stale = False
        async with _cache_lock:
            hit = _cache.get(cache_key)
            now = time.monotonic()
            if hit:
                stale = hit[0]
                has_stale = True
                if now < hit[1]:
                    return hit[0]
                # During an active 429 cooldown, serve stale cache instead of hammering OpenDota
                if now < _rate_limited_until:
                    return stale
            existing = _inflight.get(cache_key)
            if existing is not None:
                waiter: asyncio.Future = existing
                is_leader = False
            else:
                loop = asyncio.get_running_loop()
                waiter = loop.create_future()
                _inflight[cache_key] = waiter
                is_leader = True

        if not is_leader:
            return await waiter

        try:
            data = await _http_get(path, params)
            async with _cache_lock:
                _cache[cache_key] = (data, time.monotonic() + cache_ttl)
            if not waiter.done():
                waiter.set_result(data)
            return data
        except (httpx.HTTPStatusError, httpx.RequestError) as e:
            status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
            if has_stale and (status in (429, 500, 502, 503, 504) or status is None):
                grace_ttl = min(cache_ttl, 30.0)
                logger.warning(
                    "OpenDota request %s failed (%s); serving stale cached data for %.0fs.",
                    path,
                    status or type(e).__name__,
                    grace_ttl,
                )
                async with _cache_lock:
                    _cache[cache_key] = (stale, time.monotonic() + grace_ttl)
                if not waiter.done():
                    waiter.set_result(stale)
                return stale
            if not waiter.done():
                waiter.set_exception(e)
            try:
                waiter.exception()
            except Exception:
                pass
            raise
        except Exception as e:
            if not waiter.done():
                waiter.set_exception(e)
            # Consume exception on our future so GC doesn't log "never retrieved"
            # when we were the only waiter (leader doesn't await waiter).
            try:
                waiter.exception()
            except Exception:
                pass
            raise
        finally:
            async with _cache_lock:
                if _inflight.get(cache_key) is waiter:
                    _inflight.pop(cache_key, None)

    return await _http_get(path, params)


def _parse_retry_after(r: httpx.Response) -> float:
    raw = r.headers.get("Retry-After")
    if raw:
        try:
            return max(1.0, min(60.0, float(raw)))
        except ValueError:
            pass
    return _DEFAULT_429_COOLDOWN_SEC


async def _pace_request(using_api_key: bool) -> None:
    """Smooth bursts on the free OpenDota tier so we don't trip 429."""
    global _last_req_ts
    min_gap = 0.0 if using_api_key else _FREE_TIER_MIN_INTERVAL_SEC
    if min_gap <= 0:
        return
    async with _pace_lock:
        now = time.monotonic()
        wait_s = (_last_req_ts + min_gap) - now
        if wait_s > 0:
            await asyncio.sleep(wait_s)
            now = time.monotonic()
        _last_req_ts = now


async def _http_get(path: str, params: dict | list[tuple[str, Any]] | None) -> Any:
    global _invalid_api_key_warned, _rate_limited_until
    async with _http_sem:
        client = await _get_client()
        sent_key = bool(settings.OPENDOTA_API_KEY) and not _invalid_api_key_warned
        await _pace_request(sent_key)
        r = await client.get(path, params=_add_api_key(params, include_key=sent_key))
        if (
            sent_key
            and r.status_code == 400
            and "api key invalid" in (r.text or "").lower()
        ):
            if not _invalid_api_key_warned:
                _invalid_api_key_warned = True
                logger.warning(
                    "Configured OPENDOTA_API_KEY was rejected as invalid (HTTP 400). "
                    "Falling back to unauthenticated OpenDota requests. "
                    "Update or remove OPENDOTA_API_KEY in .env."
                )
            sent_key = False
            await _pace_request(False)
            r = await client.get(path, params=_add_api_key(params, include_key=False))

        if r.status_code == 429:
            retry_after = _parse_retry_after(r)
            if retry_after <= 3.0:
                await asyncio.sleep(retry_after)
                await _pace_request(sent_key)
                r = await client.get(path, params=_add_api_key(params, include_key=sent_key))
            if r.status_code == 429:
                cooldown = _parse_retry_after(r)
                _rate_limited_until = max(_rate_limited_until, time.monotonic() + cooldown)
                logger.warning(
                    "OpenDota rate limit hit (429) on %s; cooling down for %.1fs.",
                    path,
                    cooldown,
                )

        r.raise_for_status()
        return r.json()


# --- Hero data ---
async def get_hero_stats() -> list[dict]:
    return await get("/heroStats", cache_key="hero_stats", cache_ttl=CACHE_TTL_HERO_STATS)


async def get_hero_matchups(hero_id: int) -> list[dict]:
    return await get(
        f"/heroes/{hero_id}/matchups",
        cache_key=f"hero_matchups:{hero_id}",
        cache_ttl=CACHE_TTL_HERO_MATCHUPS,
    )


async def get_heroes() -> list[dict]:
    return await get("/heroes", cache_key="heroes", cache_ttl=CACHE_TTL_HEROES)


# --- Team data ---
async def get_team(team_id: int) -> dict:
    return await get(f"/teams/{team_id}", cache_key=f"team:{team_id}", cache_ttl=CACHE_TTL_TEAM)


async def get_team_matches(team_id: int) -> list[dict]:
    data = await get(
        f"/teams/{team_id}/matches",
        cache_key=f"team_matches:{team_id}",
        cache_ttl=CACHE_TTL_TEAM_MATCHES,
    )
    if isinstance(data, list):
        return data[:50]
    if isinstance(data, dict):
        return list(data.values())[:50] if data else []
    return []


# --- Player data ---
async def get_player_heroes(account_id: int, limit: int | None = None) -> list[dict]:
    """Player hero stats. Omit `limit` for career stats (OpenDota `limit` caps recent matches, not hero rows)."""
    params = {"limit": limit} if limit is not None else None
    cache_key = (
        f"player_heroes:{account_id}:{limit}"
        if limit is not None
        else f"player_heroes:{account_id}:all"
    )
    return await get(
        f"/players/{account_id}/heroes",
        params,
        cache_key=cache_key,
        cache_ttl=CACHE_TTL_PLAYER_HEROES,
    )


async def get_player_wl(account_id: int, **params) -> dict:
    return await get(f"/players/{account_id}/wl", params)


# --- Match data ---
async def get_match(match_id: int) -> dict:
    return await get(
        f"/matches/{match_id}",
        cache_key=f"match:{match_id}",
        cache_ttl=CACHE_TTL_MATCH,
    )


async def find_matches(team_a_heroes: list[int], team_b_heroes: list[int]) -> list[dict]:
    clean_a = sorted(int(h) for h in team_a_heroes if h and int(h) > 0)
    clean_b = sorted(int(h) for h in team_b_heroes if h and int(h) > 0)
    if len(clean_a) < 5 or len(clean_b) < 5:
        return []
    cache_key = (
        f"find_matches:{','.join(map(str, clean_a))}:"
        f"{','.join(map(str, clean_b))}"
    )
    # OpenDota expects repeated query params: ?teamA=1&teamA=2&teamB=3...
    params: list[tuple[str, Any]] = [("teamA", h) for h in clean_a] + [
        ("teamB", h) for h in clean_b
    ]
    return await get("/findMatches", params, cache_key=cache_key, cache_ttl=CACHE_TTL_FIND_MATCHES)


# --- Live games ---
async def get_live_games() -> list[dict]:
    return await get("/live", cache_key="live_games", cache_ttl=CACHE_TTL_LIVE_GAMES)


# --- Constants ---
async def get_heroes_constants() -> dict:
    return await get(
        "/constants/heroes",
        cache_key="constants/heroes",
        cache_ttl=CACHE_TTL_HEROES,
    )


# --- Pro matches ---
async def get_pro_matches(less_than_match_id: int | None = None) -> list[dict]:
    params = {}
    if less_than_match_id:
        params["less_than_match_id"] = less_than_match_id
    cache_key = (
        f"pro_matches:{less_than_match_id}" if less_than_match_id is not None else "pro_matches"
    )
    cache_ttl = CACHE_TTL_PRO_MATCHES if less_than_match_id is None else None
    return await get("/proMatches", params if params else None, cache_key=cache_key, cache_ttl=cache_ttl)


SERIES_TYPE_LABEL = {0: "BO1", 1: "BO3", 2: "BO5"}


def series_label(series_type: int | None) -> str:
    return SERIES_TYPE_LABEL.get(int(series_type or 0), "Series")


async def _pro_match_pages(max_pages: int = 3) -> list[dict]:
    """Recent pro matches, a few pages — enough to reconstruct an active series."""
    out: list[dict] = []
    cursor: int | None = None
    for _ in range(max_pages):
        page = await get_pro_matches(cursor)
        if not isinstance(page, list) or not page:
            break
        out.extend(page)
        last_id = page[-1].get("match_id")
        if last_id is None or len(page) < 50:
            break
        cursor = int(last_id)
    return out


async def get_series_matches(
    series_id: int | None,
    *,
    radiant_team_id: int | None = None,
    dire_team_id: int | None = None,
    start_time: int | None = None,
    current_match_id: int | None = None,
) -> dict:
    """
    All maps in a series (BO3/BO5). Prefers OpenDota series_id on /proMatches;
    falls back to clustering team H2H games within ~8 hours.
    """
    games: list[dict] = []
    series_type = 0

    if series_id:
        pages = await _pro_match_pages(3)
        games = [m for m in pages if isinstance(m, dict) and m.get("series_id") == series_id]
        if games:
            series_type = int(games[0].get("series_type") or 0)

    if not games and radiant_team_id and dire_team_id:
        tm = await get_team_matches(radiant_team_id)
        vs = [
            m
            for m in tm
            if isinstance(m, dict) and m.get("opposing_team_id") == dire_team_id
        ]
        vs.sort(key=lambda m: m.get("start_time") or 0)
        window = 8 * 3600
        clusters: list[list[dict]] = []
        for m in vs:
            st = m.get("start_time") or 0
            if clusters and st - (clusters[-1][-1].get("start_time") or 0) <= window:
                clusters[-1].append(m)
            else:
                clusters.append([m])
        chosen: list[dict] = []
        if start_time:
            for c in clusters:
                times = [x.get("start_time") or 0 for x in c]
                if min(times) - window <= start_time <= max(times) + window:
                    chosen = c
                    break
        if not chosen and current_match_id:
            for c in clusters:
                if any(x.get("match_id") == current_match_id for x in c):
                    chosen = c
                    break
        if not chosen and clusters:
            chosen = max(clusters, key=len)
        games = chosen
        n = len(games)
        series_type = 2 if n >= 4 else (1 if n >= 2 else 0)

    games = sorted(games, key=lambda m: (m.get("start_time") or 0, m.get("match_id") or 0))

    # Deduplicate
    seen: set[int] = set()
    uniq: list[dict] = []
    for m in games:
        mid = m.get("match_id")
        if mid in seen:
            continue
        seen.add(mid)
        uniq.append(m)
    games = uniq

    if current_match_id and current_match_id not in seen:
        games.append(
            {
                "match_id": current_match_id,
                "start_time": start_time,
                "radiant_team_id": radiant_team_id,
                "dire_team_id": dire_team_id,
            }
        )
        games = sorted(games, key=lambda m: (m.get("start_time") or 0, m.get("match_id") or 0))

    n = len(games)
    if series_type == 0 and n >= 2:
        series_type = 2 if n >= 4 else 1

    normalized = []
    for m in games:
        if m.get("radiant_team_id") is not None:
            normalized.append(
                {
                    "match_id": m.get("match_id"),
                    "start_time": m.get("start_time"),
                    "duration": m.get("duration"),
                    "radiant_team_id": m.get("radiant_team_id"),
                    "dire_team_id": m.get("dire_team_id"),
                    "radiant_name": m.get("radiant_name"),
                    "dire_name": m.get("dire_name"),
                    "radiant_win": m.get("radiant_win"),
                    "radiant_score": m.get("radiant_score"),
                    "dire_score": m.get("dire_score"),
                }
            )
            continue
        this_rad = bool(m.get("radiant", True))
        opp_id = m.get("opposing_team_id")
        opp_name = m.get("opposing_team_name")
        rad_id = radiant_team_id if this_rad else opp_id
        dire_id = opp_id if this_rad else radiant_team_id
        normalized.append(
            {
                "match_id": m.get("match_id"),
                "start_time": m.get("start_time"),
                "duration": m.get("duration"),
                "radiant_team_id": rad_id,
                "dire_team_id": dire_id,
                "radiant_name": None,
                "dire_name": opp_name if this_rad else None,
                "radiant_win": m.get("radiant_win"),
                "radiant_score": None,
                "dire_score": None,
            }
        )

    return {
        "series_id": series_id or 0,
        "series_type": series_type,
        "label": series_label(series_type) if n > 1 else "BO1",
        "matches": normalized,
    }


# --- Item timings ---
async def get_item_timings(hero_id: int | None = None, item: str | None = None) -> list[dict]:
    params = {}
    if hero_id is not None:
        params["hero_id"] = hero_id
    if item:
        params["item"] = item
    return await get("/scenarios/itemTimings", params if params else None)
