import { useEffect, useState, useCallback, useRef } from 'react';
import { Link } from 'react-router-dom';
import {
  fetchLiveGames,
  fetchProMatches,
  fetchHeroes,
  fetchPrematchBatch,
  fetchFullPrediction,
  fetchPredictionStats,
  type PredictionStats,
} from '../lib/api';
import { getHeroIconUrlById } from '../lib/heroes';
import { parseBuildingState, toLiveObjectivesPayload } from '../lib/towerState';

type LiveGame = {
  match_id: string;
  game_time: number;
  radiant_lead: number;
  radiant_score: number;
  dire_score: number;
  team_name_radiant: string;
  team_name_dire: string;
  team_id_radiant: number;
  team_id_dire: number;
  league_id: number;
  league_name?: string;
  average_mmr: number;
  spectators: number;
  players: { hero_id: number; team: number; name?: string; account_id?: number }[];
  activate_time?: number;
  deactivate_time?: number;
  building_state?: number;
};

type ProMatch = {
  match_id: number;
  start_time: number;
  radiant_name: string;
  dire_name: string;
  radiant_team_id: number;
  dire_team_id: number;
  league_name: string;
  radiant_score: number;
  dire_score: number;
  radiant_win: boolean | null;
  duration: number;
};

type MatchPrediction = {
  prematch: number;
  draft: number | null;
  combined: number | null;
  rating: number;
  form: number;
  h2h: number | null;
  captured_stage?: string | null;
};

type LivePrediction = {
  final: number;  // Radiant win probability
  pre_match?: number;
  draft?: number;
  combined?: number;
  captured_stage?: string | null;
  baseline_frozen?: boolean;
};

function formatDate(timestamp: number): string {
  const date = new Date(timestamp * 1000);
  const now = new Date();
  const diffMs = now.getTime() - date.getTime();
  const diffMins = Math.floor(diffMs / 60000);
  const diffHours = Math.floor(diffMs / 3600000);
  const diffDays = Math.floor(diffMs / 86400000);

  if (diffMins < 60) return `${diffMins}m ago`;
  if (diffHours < 24) return `${diffHours}h ago`;
  if (diffDays < 7) return `${diffDays}d ago`;
  return date.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
}

function formatFullDate(timestamp: number): string {
  return new Date(timestamp * 1000).toLocaleString('en-US', {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

function formatGameTime(sec: number): string {
  const m = Math.floor(Math.max(0, sec) / 60);
  const s = Math.floor(Math.max(0, sec) % 60);
  return `${m}:${s.toString().padStart(2, '0')}`;
}

// Format win probability to show favored team's % (or Even at 50%)
function formatWinProb(radiantProb: number): { pct: string; team: 'Radiant' | 'Dire' | 'Even'; color: string } {
  const isEven = radiantProb === 0.5;
  const isRadiantFavored = radiantProb > 0.5;
  const favoredPct = isRadiantFavored ? radiantProb : 1 - radiantProb;
  return {
    pct: `${(favoredPct * 100).toFixed(0)}%`,
    team: isEven ? 'Even' : isRadiantFavored ? 'Radiant' : 'Dire',
    color: isEven ? 'text-[#8b949e]' : isRadiantFavored ? 'text-[#7cb342]' : 'text-[#e53935]',
  };
}

function LiveMatchCard({ 
  game, 
  heroes,
  displayTime,
  prediction,
}: { 
  game: LiveGame; 
  heroes: Record<string, { name: string }>;
  displayTime: number;
  prediction?: LivePrediction;
}) {
  const radLead = game.radiant_lead >= 0;
  const radPlayers = game.players?.filter((p) => p.team === 0) || [];
  const direPlayers = game.players?.filter((p) => p.team === 1) || [];
  const wp = prediction ? formatWinProb(prediction.final) : null;
  const combinedWp =
    prediction?.combined != null ? formatWinProb(prediction.combined) : null;

  return (
    <Link
      to={`/match/${game.match_id}`}
      className="block rounded-xl border border-[#21262d] bg-[#161b22] p-4 transition hover:border-[#7cb342]/50 hover:bg-[#21262d]"
    >
      <div className="mb-3 flex items-center justify-between">
        <div className="flex items-center gap-2">
          <span className="relative flex h-2 w-2">
            <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-[#7cb342] opacity-75"></span>
            <span className="relative inline-flex h-2 w-2 rounded-full bg-[#7cb342]"></span>
          </span>
          <span className="text-xs font-medium text-[#7cb342]">LIVE</span>
          <span className="font-mono text-xs text-[#8b949e]">{formatGameTime(displayTime)}</span>
          {game.spectators > 0 && (
            <span className="text-xs text-[#8b949e]">• {game.spectators.toLocaleString()} watching</span>
          )}
        </div>
        <span className={`font-mono text-sm font-bold ${radLead ? 'text-[#7cb342]' : 'text-[#e53935]'}`}>
          {radLead ? '+' : ''}{game.radiant_lead.toLocaleString()}g
        </span>
      </div>

      {game.league_name && (
        <div className="mb-2 text-xs text-[#8b949e]">{game.league_name}</div>
      )}

      <div className="flex items-center justify-between gap-4">
        <div className="flex flex-1 items-center gap-2">
          <div className="flex -space-x-1">
            {radPlayers.slice(0, 5).map((p, i) => (
              <img
                key={`${game.match_id}-rad-${i}-${p.hero_id}`}
                src={getHeroIconUrlById(heroes, p.hero_id)}
                alt=""
                className="h-8 w-8 rounded border border-[#21262d] object-cover"
              />
            ))}
          </div>
          <span className="truncate text-sm font-medium text-[#7cb342]">
            {game.team_name_radiant || 'Radiant'}
          </span>
        </div>
        <div className="flex shrink-0 items-center gap-2 rounded-lg bg-[#0d1117] px-3 py-1">
          <span className="font-mono font-bold text-[#7cb342]">{game.radiant_score}</span>
          <span className="text-[#8b949e]">:</span>
          <span className="font-mono font-bold text-[#e53935]">{game.dire_score}</span>
        </div>
        <div className="flex flex-1 items-center justify-end gap-2">
          <span className="truncate text-right text-sm font-medium text-[#e53935]">
            {game.team_name_dire || 'Dire'}
          </span>
          <div className="flex -space-x-1">
            {direPlayers.slice(0, 5).map((p, i) => (
              <img
                key={`${game.match_id}-dire-${i}-${p.hero_id}`}
                src={getHeroIconUrlById(heroes, p.hero_id)}
                alt=""
                className="h-8 w-8 rounded border border-[#21262d] object-cover"
              />
            ))}
          </div>
        </div>
      </div>

      {prediction && wp && (
        <div className="mt-3 pt-3 border-t border-[#21262d] space-y-1">
          {combinedWp && (
            <div className="flex items-center justify-between text-xs">
              <span className="text-[#8b949e]">Combined (45% pre / 55% draft):</span>
              <span className={`font-medium ${combinedWp.color}`}>
                {combinedWp.team === 'Even' ? 'Even ' : `${combinedWp.team} `}{combinedWp.pct}
              </span>
            </div>
          )}
          <div className="flex items-center justify-between text-xs">
            <span className="text-[#8b949e]">Live win probability:</span>
            <span className={`font-medium ${wp.color}`}>
              {wp.team === 'Even' ? 'Even ' : `${wp.team} `}{wp.pct}
            </span>
          </div>
        </div>
      )}
    </Link>
  );
}

function ProMatchCard({ 
  match, 
  prediction,
}: { 
  match: ProMatch;
  prediction?: MatchPrediction;
}) {
  const isFinished = match.radiant_win !== null;
  const radiantWon = match.radiant_win === true;
  const durationMins = Math.floor(match.duration / 60);
  
  const scored = prediction?.combined ?? prediction?.prematch;
  const predictionCorrect =
    prediction && isFinished && scored != null
      ? (scored >= 0.5 && radiantWon) || (scored < 0.5 && !radiantWon)
      : null;

  const wp = scored != null ? formatWinProb(scored) : null;

  return (
    <Link
      to={`/match/${match.match_id}`}
      className="block rounded-xl border border-[#21262d] bg-[#161b22] p-4 transition hover:border-[#30363d] hover:bg-[#21262d]"
    >
      <div className="mb-2 flex items-center justify-between">
        <span className="text-xs text-[#8b949e]">{match.league_name || 'Pro Match'}</span>
        <div className="flex items-center gap-2 text-xs text-[#8b949e]">
          {isFinished && <span>{durationMins} min</span>}
          <span>•</span>
          <span title={formatFullDate(match.start_time)}>{formatDate(match.start_time)}</span>
        </div>
      </div>
      
      <div className="flex items-center justify-between gap-4">
        <span className={`flex-1 truncate text-sm font-medium ${isFinished && radiantWon ? 'text-[#7cb342]' : 'text-white'}`}>
          {match.radiant_name || 'Radiant'}
          {isFinished && radiantWon && <span className="ml-1 text-xs">✓</span>}
        </span>
        <div className="flex shrink-0 items-center gap-2 rounded-lg bg-[#0d1117] px-3 py-1">
          <span className={`font-mono font-bold ${isFinished && radiantWon ? 'text-[#7cb342]' : 'text-white'}`}>
            {match.radiant_score}
          </span>
          <span className="text-[#8b949e]">:</span>
          <span className={`font-mono font-bold ${isFinished && !radiantWon ? 'text-[#e53935]' : 'text-white'}`}>
            {match.dire_score}
          </span>
        </div>
        <span className={`flex-1 truncate text-right text-sm font-medium ${isFinished && !radiantWon ? 'text-[#e53935]' : 'text-white'}`}>
          {isFinished && !radiantWon && <span className="mr-1 text-xs">✓</span>}
          {match.dire_name || 'Dire'}
        </span>
      </div>

      {prediction && wp && (
        <div className="mt-3 pt-3 border-t border-[#21262d]">
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
            <div className="flex items-center gap-2">
              <span className="text-[#8b949e]">
                {prediction.combined != null ? 'Combined prediction:' : 'Pre-match prediction:'}
              </span>
              {(prediction.captured_stage === 'live' || prediction.captured_stage === 'prematch') ? (
                <span
                  className="rounded bg-[#7cb342]/15 px-1.5 py-0.5 text-[10px] font-medium text-[#7cb342]"
                  title="Saved before match finished (no self-referential leak)"
                >
                  Frozen {prediction.captured_stage}
                </span>
              ) : (
                <span
                  className="rounded bg-[#21262d] px-1.5 py-0.5 text-[10px] text-[#8b949e]"
                  title="Computed after match finished (saved permanently)"
                >
                  Post-match
                </span>
              )}
            </div>
            <div className="flex items-center gap-3">
              <span className="text-[#6e7681]" title="Radiant win probability from team Elo rating">
                Rating: {(prediction.rating * 100).toFixed(0)}%
              </span>
              <span className="text-[#6e7681]" title="Radiant win probability from recent form">
                Form: {(prediction.form * 100).toFixed(0)}%
              </span>
              {prediction.h2h !== null ? (
                <span className="text-[#6e7681]" title="Radiant win rate in past head-to-head games">
                  H2H: {(prediction.h2h * 100).toFixed(0)}%
                </span>
              ) : (
                <span className="text-[#6e7681]" title="No head-to-head history">H2H: —</span>
              )}
              {prediction.draft != null && (
                <span className="text-[#6e7681]" title="Draft win probability">
                  Draft: {(prediction.draft * 100).toFixed(0)}%
                </span>
              )}
              <span className={`font-medium ${wp.color}`}>
                {wp.team} {wp.pct}
              </span>
              {predictionCorrect !== null && (
                <span className={predictionCorrect ? 'text-[#7cb342]' : 'text-[#e53935]'}>
                  {predictionCorrect ? '✓' : '✗'}
                </span>
              )}
            </div>
          </div>
        </div>
      )}
    </Link>
  );
}

export default function HomePage() {
  const [liveGames, setLiveGames] = useState<LiveGame[]>([]);
  const [proMatches, setProMatches] = useState<ProMatch[]>([]);
  const [heroes, setHeroes] = useState<Record<string, { name: string }>>({});
  const [predictions, setPredictions] = useState<Record<number, MatchPrediction>>({});
  const [livePredictions, setLivePredictions] = useState<Record<string, LivePrediction>>({});
  const [serverStats, setServerStats] = useState<PredictionStats | null>(null);
  const [loading, setLoading] = useState(true);
  const [predictionsLoading, setPredictionsLoading] = useState(false);
  const [lastUpdate, setLastUpdate] = useState<Date>(new Date());
  const [activeTab, setActiveTab] = useState<'live' | 'recent'>('live');
  
  // Client-side timer for live games
  const [displayTimes, setDisplayTimes] = useState<Record<string, number>>({});
  const baseTimesRef = useRef<Record<string, { time: number; fetchedAt: number }>>({});
  
  // Track which finished-match predictions we've already requested this session
  const fetchedPredictionsRef = useRef<Set<number>>(new Set());
  const lastLivePredFetchRef = useRef(0);

  // Load main data (fast)
  const loadData = useCallback(async () => {
    try {
      const [live, pro, heroData] = await Promise.all([
        fetchLiveGames(),
        fetchProMatches(),
        fetchHeroes(),
      ]);

      const filteredLive = (live as LiveGame[]).filter((g) => 
        g.game_time >= 0 && 
        (!g.deactivate_time || g.deactivate_time === 0) &&
        (g.team_name_radiant || g.team_name_dire)
      );

      const filteredPro = (pro as ProMatch[]).filter((m) => 
        m.radiant_name && m.dire_name
      ).slice(0, 50);

      setLiveGames(filteredLive);
      setProMatches(filteredPro);
      setHeroes(heroData as Record<string, { name: string }>);
      setLastUpdate(new Date());

      // Update base times for live games
      const now = Date.now();
      const newBaseTimes: Record<string, { time: number; fetchedAt: number }> = {};
      filteredLive.forEach((g) => {
        newBaseTimes[g.match_id] = { time: g.game_time, fetchedAt: now };
      });
      baseTimesRef.current = newBaseTimes;
      
      const newDisplayTimes: Record<string, number> = {};
      filteredLive.forEach((g) => {
        newDisplayTimes[g.match_id] = g.game_time;
      });
      setDisplayTimes(newDisplayTimes);

      return { pro: filteredPro, live: filteredLive };
    } catch (e) {
      console.error(e);
      return { pro: [], live: [] };
    } finally {
      setLoading(false);
    }
  }, []);

  // Live cards: full prediction, skip expensive findMatches; throttle to ~30s wall clock
  const loadLivePredictions = useCallback(async (games: LiveGame[], force = false) => {
    const now = Date.now();
    if (!force && now - lastLivePredFetchRef.current < 28000) return;
    lastLivePredFetchRef.current = now;

    const toFetch = games
      .filter(g => g.team_id_radiant && g.team_id_dire)
      .slice(0, 6);

    if (toFetch.length === 0) return;

    const results = await Promise.allSettled(
      toFetch.map(async (g) => {
        const radPicks = (g.players || [])
          .filter(p => p.team === 0 && p.hero_id > 0)
          .map(p => ({ hero_id: p.hero_id, account_id: p.account_id || 0 }));
        const direPicks = (g.players || [])
          .filter(p => p.team === 1 && p.hero_id > 0)
          .map(p => ({ hero_id: p.hero_id, account_id: p.account_id || 0 }));

        let towers_destroyed: Record<string, number> = {};
        if (g.building_state != null) {
          towers_destroyed = toLiveObjectivesPayload(parseBuildingState(g.building_state));
        }

        const res = await fetchFullPrediction({
          radiant_team_id: g.team_id_radiant,
          dire_team_id: g.team_id_dire,
          radiant_picks: radPicks,
          dire_picks: direPicks,
          match_id: parseInt(String(g.match_id), 10),
          game_time: g.game_time,
          radiant_gold_lead: g.radiant_lead ?? 0,
          radiant_xp_lead: 0,
          towers_destroyed,
          include_lineup_history: false,
          before_start_time: g.activate_time,
          start_time: g.activate_time,
        });
        return {
          matchId: String(g.match_id),
          final: res.final_win_probability,
          pre_match: res.pre_match_probability,
          draft: res.draft_probability,
          combined: res.combined_pre_draft_probability,
          captured_stage: res.captured_stage,
          baseline_frozen: res.baseline_frozen,
        };
      })
    );

    const newPreds: Record<string, LivePrediction> = {};
    results.forEach((r) => {
      if (r.status === 'fulfilled') {
        newPreds[r.value.matchId] = {
          final: r.value.final,
          pre_match: r.value.pre_match,
          draft: r.value.draft,
          combined: r.value.combined,
          captured_stage: r.value.captured_stage,
          baseline_frozen: r.value.baseline_frozen,
        };
      }
    });
    if (Object.keys(newPreds).length > 0) {
      setLivePredictions(prev => ({ ...prev, ...newPreds }));
      fetchPredictionStats().then(setServerStats).catch(() => {});
    }
  }, []);

  // Finished pro matches: one batch call; server freezes snapshots forever
  const loadPredictions = useCallback(async (matches: ProMatch[]) => {
    const matchesToPredict = matches
      .filter(m => !fetchedPredictionsRef.current.has(m.match_id))
      .filter(m => m.radiant_team_id && m.dire_team_id)
      .slice(0, 20);

    if (matchesToPredict.length === 0) return;

    setPredictionsLoading(true);
    matchesToPredict.forEach(m => fetchedPredictionsRef.current.add(m.match_id));

    try {
      const { results } = await fetchPrematchBatch(
        matchesToPredict.map((m) => ({
          match_id: m.match_id,
          radiant_team_id: m.radiant_team_id,
          dire_team_id: m.dire_team_id,
          start_time: m.start_time,
          radiant_win: m.radiant_win,
        }))
      );

      const newPredictions: Record<number, MatchPrediction> = {};
      for (const [id, res] of Object.entries(results)) {
        newPredictions[Number(id)] = {
          prematch: res.radiant_win_probability,
          draft: res.draft_probability ?? null,
          combined: res.combined_probability ?? null,
          rating: res.components?.rating_probability ?? 0.5,
          form: res.components?.form_probability ?? 0.5,
          h2h: res.components?.h2h_probability ?? null,
          captured_stage: res.captured_stage ?? null,
        };
      }
      if (Object.keys(newPredictions).length > 0) {
        setPredictions(prev => ({ ...prev, ...newPredictions }));
      }
      fetchPredictionStats().then(setServerStats).catch(() => {});
    } catch (e) {
      console.error(e);
      matchesToPredict.forEach(m => fetchedPredictionsRef.current.delete(m.match_id));
    } finally {
      setPredictionsLoading(false);
    }
  }, []);

  // Initial load
  useEffect(() => {
    fetchPredictionStats().then(setServerStats).catch(() => {});
    loadData().then(({ pro, live }) => {
      if (pro.length > 0) loadPredictions(pro);
      if (live.length > 0) loadLivePredictions(live, true);
    });
  }, [loadData, loadPredictions, loadLivePredictions]);

  // Periodic refresh
  useEffect(() => {
    const t = setInterval(() => {
      loadData().then(({ pro, live }) => {
        if (pro.length > 0) loadPredictions(pro);
        if (live.length > 0) loadLivePredictions(live);
      });
    }, 15000);
    return () => clearInterval(t);
  }, [loadData, loadPredictions, loadLivePredictions]);

  // Client-side timer
  useEffect(() => {
    const timer = setInterval(() => {
      const now = Date.now();
      const newDisplayTimes: Record<string, number> = {};
      Object.entries(baseTimesRef.current).forEach(([id, { time, fetchedAt }]) => {
        const elapsed = (now - fetchedAt) / 1000;
        newDisplayTimes[id] = time + elapsed;
      });
      setDisplayTimes(newDisplayTimes);
    }, 1000);

    return () => clearInterval(timer);
  }, []);

  if (loading) {
    return (
      <div className="flex min-h-[400px] items-center justify-center">
        <div className="h-8 w-8 animate-spin rounded-full border-2 border-[#7cb342] border-t-transparent" />
      </div>
    );
  }

  return (
    <div>
      {/* Header */}
      <div className="mb-6 flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-white">Dota 2 Matches</h1>
          <p className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-sm text-[#8b949e]">
            <span>Last updated: {lastUpdate.toLocaleTimeString()}</span>
            {serverStats && serverStats.forward.combined.total > 0 && (
              <span
                className="text-[#7cb342]"
                title="Matches whose prediction was frozen while live or pre-match before completion"
              >
                Live-verified accuracy: {serverStats.forward.combined.correct}/{serverStats.forward.combined.total} (
                {((serverStats.forward.combined.accuracy ?? 0) * 100).toFixed(0)}%)
              </span>
            )}
            {serverStats && serverStats.pending_live > 0 && (
              <span
                className="text-xs text-[#6e7681]"
                title="Live baselines already frozen in SQLite awaiting match result"
              >
                ({serverStats.pending_live} live locked)
              </span>
            )}
            {serverStats && serverStats.post_match.combined.total > 0 && (
              <span
                className="text-xs text-[#6e7681]"
                title="Retroactive snapshots computed after matches finished (OpenDota Elo reflects post-match rating)"
              >
                Post-match archive: {serverStats.post_match.combined.correct}/{serverStats.post_match.combined.total} (
                {((serverStats.post_match.combined.accuracy ?? 0) * 100).toFixed(0)}%)
              </span>
            )}
            {predictionsLoading && (
              <span className="text-[#7cb342]">Loading predictions...</span>
            )}
          </p>
        </div>
        <div className="flex items-center gap-3">
          <button
            onClick={() => {
              loadData().then(({ pro, live }) => {
                if (pro.length > 0) loadPredictions(pro);
                if (live.length > 0) loadLivePredictions(live, true);
              });
            }}
            className="rounded-lg border border-[#21262d] bg-[#161b22] px-3 py-2 text-sm text-[#8b949e] transition hover:border-[#7cb342] hover:text-white"
          >
            ↻ Refresh
          </button>
          <div className="flex rounded-lg bg-[#161b22] p-1">
            <button
              onClick={() => setActiveTab('live')}
              className={`rounded px-4 py-2 text-sm font-medium transition ${
                activeTab === 'live' ? 'bg-[#7cb342] text-black' : 'text-[#8b949e] hover:text-white'
              }`}
            >
              Live ({liveGames.length})
            </button>
            <button
              onClick={() => setActiveTab('recent')}
              className={`rounded px-4 py-2 text-sm font-medium transition ${
                activeTab === 'recent' ? 'bg-[#7cb342] text-black' : 'text-[#8b949e] hover:text-white'
              }`}
            >
              Recent ({proMatches.length})
            </button>
          </div>
        </div>
      </div>

      {/* Content */}
      <div className="space-y-3">
        {activeTab === 'live' && (
          <>
            {liveGames.length > 0 ? (
              liveGames.map((game) => (
                <LiveMatchCard 
                  key={game.match_id} 
                  game={game} 
                  heroes={heroes}
                  displayTime={displayTimes[game.match_id] ?? game.game_time}
                  prediction={livePredictions[game.match_id]}
                />
              ))
            ) : (
              <div className="rounded-xl border border-[#21262d] bg-[#161b22] p-12 text-center">
                <div className="mb-2 text-4xl">🎮</div>
                <div className="text-[#8b949e]">No live pro matches at the moment</div>
                <div className="mt-2 text-xs text-[#8b949e]">Check back later or view recent matches</div>
              </div>
            )}
          </>
        )}

        {activeTab === 'recent' && (
          <>
            {proMatches.length > 0 ? (
              proMatches.map((match) => (
                <ProMatchCard 
                  key={match.match_id} 
                  match={match}
                  prediction={predictions[match.match_id]}
                />
              ))
            ) : (
              <div className="rounded-xl border border-[#21262d] bg-[#161b22] p-12 text-center text-[#8b949e]">
                No recent pro matches found
              </div>
            )}
          </>
        )}
      </div>
    </div>
  );
}
