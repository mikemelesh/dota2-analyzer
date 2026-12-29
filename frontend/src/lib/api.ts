const API_BASE = '/api';

async function fetcher<T>(url: string, options?: RequestInit): Promise<T> {
  const res = await fetch(url, options);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

/** In-flight GET coalescing — identical URLs share one network call */
const inflightGets = new Map<string, Promise<unknown>>();

async function getOnce<T>(url: string): Promise<T> {
  const existing = inflightGets.get(url);
  if (existing) return existing as Promise<T>;
  const p = fetcher<T>(url).finally(() => inflightGets.delete(url));
  inflightGets.set(url, p);
  return p;
}

/** In-flight POST coalescing (batch / strict-mode double mount) */
const inflightPosts = new Map<string, Promise<unknown>>();

async function postOnce<T>(key: string, exec: () => Promise<T>): Promise<T> {
  const existing = inflightPosts.get(key);
  if (existing) return existing as Promise<T>;
  const p = exec().finally(() => inflightPosts.delete(key));
  inflightPosts.set(key, p);
  return p;
}

export async function fetchLiveGames() {
  return getOnce<unknown[]>(`${API_BASE}/live/games`);
}

export async function fetchProMatches(lessThanMatchId?: number) {
  const params = lessThanMatchId ? `?less_than_match_id=${lessThanMatchId}` : '';
  return getOnce<unknown[]>(`${API_BASE}/pro-matches${params}`);
}

const matchCache = new Map<string, { data: Record<string, unknown>; timestamp: number }>();
const MATCH_CACHE_TTL = 15 * 1000;

export async function fetchMatch(matchId: string | number) {
  const key = String(matchId);
  const cached = matchCache.get(key);
  if (cached && Date.now() - cached.timestamp < MATCH_CACHE_TTL) {
    return cached.data;
  }
  const result = await getOnce<Record<string, unknown>>(`${API_BASE}/match/${matchId}`);
  matchCache.set(key, { data: result, timestamp: Date.now() });
  return result;
}

const heroesCache = new Map<string, { data: unknown; timestamp: number }>();
const HEROES_CACHE_TTL = 24 * 60 * 60 * 1000;

export async function fetchHeroes() {
  const key = 'heroes';
  const cached = heroesCache.get(key);
  if (cached && Date.now() - cached.timestamp < HEROES_CACHE_TTL) {
    return cached.data as Awaited<
      ReturnType<typeof fetcher<Record<string, { id: number; name: string; localized_name: string }>>>
    >;
  }
  const result = await getOnce<
    Record<string, { id: number; name: string; localized_name: string }>
  >(`${API_BASE}/constants/heroes`);
  heroesCache.set(key, { data: result, timestamp: Date.now() });
  return result;
}

export async function fetchPrematch(
  radiantTeamId: number,
  direTeamId: number,
  opts?: {
    matchId?: number;
    beforeStartTime?: number;
    radiantWin?: boolean | null;
    persist?: boolean;
  }
) {
  return fetcher<{
    radiant_win_probability: number;
    dire_win_probability: number;
    components?: Record<string, number | null>;
    from_cache?: boolean;
  }>(`${API_BASE}/prematch`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      radiant_team_id: radiantTeamId,
      dire_team_id: direTeamId,
      match_id: opts?.matchId,
      before_start_time: opts?.beforeStartTime,
      radiant_win: opts?.radiantWin ?? null,
      persist: opts?.persist ?? false,
    }),
  });
}

/** Batch prematch for finished matches — server stores forever after first compute */
export async function fetchPrematchBatch(
  matches: {
    match_id: number;
    radiant_team_id: number;
    dire_team_id: number;
    start_time?: number;
    radiant_win?: boolean | null;
  }[]
) {
  const key = `batch:${[...matches.map((m) => m.match_id)].sort((a, b) => a - b).join(',')}`;
  return postOnce(key, () =>
    fetcher<{
      results: Record<
        string,
        {
          radiant_win_probability: number;
          components?: Record<string, number | null>;
          from_cache?: boolean;
          draft_probability?: number | null;
          combined_probability?: number | null;
          captured_stage?: string | null;
          baseline_frozen?: boolean;
        }
      >;
    }>(`${API_BASE}/predictions/prematch-batch`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ matches }),
    })
  );
}

export type AccuracyMetric = {
  total: number;
  correct: number;
  accuracy: number | null;
};

export type AccuracyBucket = {
  matches: number;
  combined: AccuracyMetric;
  prematch: AccuracyMetric;
  draft: AccuracyMetric;
  rating: AccuracyMetric;
  form: AccuracyMetric;
};

export type PredictionStats = {
  total_snapshots: number;
  pending_live: number;
  forward: AccuracyBucket;
  post_match: AccuracyBucket;
  overall: AccuracyBucket;
};

export async function fetchPredictionStats() {
  return getOnce<PredictionStats>(`${API_BASE}/predictions/stats`);
}

const predictionCache = new Map<string, { data: unknown; timestamp: number }>();
const CACHE_TTL = 5 * 60 * 1000;

const fullPredictionCache = new Map<string, { data: unknown; timestamp: number }>();
const FULL_PREDICTION_CACHE_LIVE = 30 * 1000;
const FULL_PREDICTION_CACHE_FINISHED = 24 * 60 * 60 * 1000;

export async function fetchPrematchCached(radiantTeamId: number, direTeamId: number) {
  const key = `prematch:${radiantTeamId}:${direTeamId}`;
  const cached = predictionCache.get(key);
  if (cached && Date.now() - cached.timestamp < CACHE_TTL) {
    return cached.data as Awaited<ReturnType<typeof fetchPrematch>>;
  }
  const result = await fetchPrematch(radiantTeamId, direTeamId);
  predictionCache.set(key, { data: result, timestamp: Date.now() });
  return result;
}

type FullPredictionResponse = {
  final_win_probability: number;
  pre_match_probability: number;
  pre_match_components?: Record<string, number | null>;
  draft_probability: number;
  draft_breakdown?: unknown;
  combined_pre_draft_probability: number;
  live_state_probability?: number | null;
  live_components?: Record<string, number> | null;
  from_cache?: boolean;
  captured_stage?: string | null;
  baseline_frozen?: boolean;
};

function _fullPredictionCacheKey(params: {
  radiant_team_id: number;
  dire_team_id: number;
  match_id?: number;
  game_time?: number;
  freeze_if_finished?: boolean;
  liveBucket?: boolean;
}) {
  if (params.freeze_if_finished && params.match_id) {
    return `full:done:${params.match_id}`;
  }
  if (params.liveBucket && params.match_id) {
    const bucket = Math.floor((params.game_time ?? 0) / 30);
    return `full:live:${params.match_id}:${bucket}`;
  }
  return `full:${params.radiant_team_id}:${params.dire_team_id}:${params.match_id ?? 0}`;
}

export async function fetchFullPrediction(params: {
  radiant_team_id: number;
  dire_team_id: number;
  radiant_picks?: unknown[];
  dire_picks?: unknown[];
  match_id?: number;
  game_time?: number;
  radiant_gold_lead?: number;
  radiant_xp_lead?: number;
  towers_destroyed?: Record<string, number>;
  include_lineup_history?: boolean;
  freeze_if_finished?: boolean;
  before_start_time?: number;
  start_time?: number;
  radiant_win?: boolean | null;
}) {
  const isLive = (params.game_time ?? 0) > 0 && !params.freeze_if_finished;
  const cacheTtl = isLive ? FULL_PREDICTION_CACHE_LIVE : FULL_PREDICTION_CACHE_FINISHED;
  const key = _fullPredictionCacheKey({
    radiant_team_id: params.radiant_team_id,
    dire_team_id: params.dire_team_id,
    match_id: params.match_id,
    game_time: params.game_time,
    freeze_if_finished: params.freeze_if_finished,
    liveBucket: isLive,
  });
  const cached = fullPredictionCache.get(key);
  if (cached && Date.now() - cached.timestamp < cacheTtl) {
    return cached.data as FullPredictionResponse;
  }
  const result = await postOnce(`full:${key}`, () =>
    fetcher<FullPredictionResponse>(`${API_BASE}/prediction/full`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(params),
    })
  );
  fullPredictionCache.set(key, { data: result, timestamp: Date.now() });
  return result;
}
