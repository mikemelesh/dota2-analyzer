/**
 * Dota 2 minimap with accurate lanes, diagonal river, dual Roshan pits,
 * towers (T1-T4), barracks (Melee/Ranged), Ancients, and parsed objectives summary.
 * Radiant base: bottom-left, Dire base: top-right.
 */
import {
  createFullBuildingState,
  parseBuildingState,
  parseMatchBuildings,
} from '../lib/towerState';

export type MatchObjective = {
  time?: number;
  type?: string;
  team?: number;
  player_slot?: number;
  slot?: number;
  key?: string | number;
};

type DotaMapProps = {
  buildingState?: number;
  towerStatusRadiant?: number;
  towerStatusDire?: number;
  barracksStatusRadiant?: number;
  barracksStatusDire?: number;
  radiantWin?: boolean | null;
  objectives?: MatchObjective[];
};

const RAD_TOWERS = [
  { x: 10, y: 38, label: 'Top T1' },
  { x: 10, y: 54, label: 'Top T2' },
  { x: 10, y: 69, label: 'Top T3' },
  { x: 39, y: 61, label: 'Mid T1' },
  { x: 30, y: 70, label: 'Mid T2' },
  { x: 23, y: 77, label: 'Mid T3' },
  { x: 71, y: 90, label: 'Bot T1' },
  { x: 50, y: 90, label: 'Bot T2' },
  { x: 31, y: 90, label: 'Bot T3' },
  { x: 13.5, y: 83.5, label: 'Ancient Top T4' },
  { x: 16.5, y: 86.5, label: 'Ancient Bot T4' },
] as const;

const DIRE_TOWERS = [
  { x: 29, y: 10, label: 'Top T1' },
  { x: 50, y: 10, label: 'Top T2' },
  { x: 69, y: 10, label: 'Top T3' },
  { x: 61, y: 39, label: 'Mid T1' },
  { x: 70, y: 30, label: 'Mid T2' },
  { x: 77, y: 23, label: 'Mid T3' },
  { x: 90, y: 62, label: 'Bot T1' },
  { x: 90, y: 46, label: 'Bot T2' },
  { x: 90, y: 31, label: 'Bot T3' },
  { x: 83.5, y: 13.5, label: 'Ancient Top T4' },
  { x: 86.5, y: 16.5, label: 'Ancient Bot T4' },
] as const;

const RAD_BARRACKS = [
  { x: 7.5, y: 75.5, label: 'Top Melee Barracks' },
  { x: 12.5, y: 75.5, label: 'Top Ranged Barracks' },
  { x: 17.5, y: 79.0, label: 'Mid Melee Barracks' },
  { x: 21.0, y: 82.5, label: 'Mid Ranged Barracks' },
  { x: 24.5, y: 87.5, label: 'Bot Melee Barracks' },
  { x: 24.5, y: 92.5, label: 'Bot Ranged Barracks' },
] as const;

const DIRE_BARRACKS = [
  { x: 75.5, y: 12.5, label: 'Top Melee Barracks' },
  { x: 75.5, y: 7.5, label: 'Top Ranged Barracks' },
  { x: 82.5, y: 21.0, label: 'Mid Melee Barracks' },
  { x: 79.0, y: 17.5, label: 'Mid Ranged Barracks' },
  { x: 92.5, y: 24.5, label: 'Bot Melee Barracks' },
  { x: 87.5, y: 24.5, label: 'Bot Ranged Barracks' },
] as const;

function getObjectiveTeam(obj: MatchObjective): 'radiant' | 'dire' | null {
  if (obj.team === 2) return 'radiant';
  if (obj.team === 3) return 'dire';
  if (typeof obj.player_slot === 'number') {
    return obj.player_slot < 128 ? 'radiant' : 'dire';
  }
  if (typeof obj.slot === 'number') {
    return obj.slot < 5 ? 'radiant' : 'dire';
  }
  return null;
}

function formatObjectiveTime(sec?: number): string {
  if (typeof sec !== 'number' || Number.isNaN(sec)) return '';
  const sign = sec < 0 ? '-' : '';
  const abs = Math.abs(Math.floor(sec));
  const m = Math.floor(abs / 60);
  const s = abs % 60;
  return `${sign}${m}:${s.toString().padStart(2, '0')}`;
}

function summarizeObjectives(objectives?: MatchObjective[]) {
  if (!objectives || objectives.length === 0) return null;

  let firstBlood: { team: 'radiant' | 'dire' | null; time?: number } | null = null;
  const roshan = { radiant: 0, dire: 0 };
  const aegis = { radiant: 0, dire: 0 };
  const tormentor = { radiant: 0, dire: 0 };

  for (const obj of objectives) {
    const team = getObjectiveTeam(obj);
    if (obj.type === 'CHAT_MESSAGE_FIRSTBLOOD' && !firstBlood) {
      firstBlood = { team, time: obj.time };
    } else if (obj.type === 'CHAT_MESSAGE_ROSHAN_KILL' && team) {
      roshan[team] += 1;
    } else if (
      (obj.type === 'CHAT_MESSAGE_AEGIS' || obj.type === 'CHAT_MESSAGE_AEGIS_STOLEN') &&
      team
    ) {
      aegis[team] += 1;
    } else if (obj.type === 'CHAT_MESSAGE_MINIBOSS_KILL' && team) {
      tormentor[team] += 1;
    }
  }

  const hasAny =
    firstBlood !== null ||
    roshan.radiant + roshan.dire > 0 ||
    aegis.radiant + aegis.dire > 0 ||
    tormentor.radiant + tormentor.dire > 0;

  if (!hasAny) return null;
  return { firstBlood, roshan, aegis, tormentor };
}

export default function DotaMap({
  buildingState,
  towerStatusRadiant,
  towerStatusDire,
  barracksStatusRadiant,
  barracksStatusDire,
  radiantWin,
  objectives,
}: DotaMapProps) {
  const hasMatchBitmasks = towerStatusRadiant != null && towerStatusDire != null;
  const mapState = hasMatchBitmasks
    ? parseMatchBuildings({
        towerStatusRadiant,
        towerStatusDire,
        barracksStatusRadiant,
        barracksStatusDire,
        radiantWin,
      })
    : buildingState != null
      ? parseBuildingState(buildingState)
      : createFullBuildingState();

  const radiantTowersStanding = mapState.radiantTowers.filter((s) => s === 1).length;
  const direTowersStanding = mapState.direTowers.filter((s) => s === 1).length;
  const radiantRaxStanding = mapState.radiantBarracks.filter((s) => s === 1).length;
  const direRaxStanding = mapState.direBarracks.filter((s) => s === 1).length;

  const objSummary = summarizeObjectives(objectives);

  return (
    <div className="overflow-hidden rounded-xl border border-[#21262d] bg-[#0d1117]">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#21262d] px-4 py-2.5">
        <h3 className="text-sm font-semibold text-white">Map &amp; Objectives</h3>
        <div className="flex flex-wrap items-center gap-4 text-xs">
          <span className="text-[#7cb342]" title="Radiant standing towers and barracks">
            Radiant: {radiantTowersStanding}/11 T · {radiantRaxStanding}/6 Rax
          </span>
          <span className="text-[#e53935]" title="Dire standing towers and barracks">
            Dire: {direTowersStanding}/11 T · {direRaxStanding}/6 Rax
          </span>
        </div>
      </div>

      <div className="p-4">
        <svg viewBox="0 0 100 100" className="mx-auto w-full max-w-sm">
          <defs>
            <linearGradient id="mapBg" x1="0%" y1="100%" x2="100%" y2="0%">
              <stop offset="0%" stopColor="#162e18" />
              <stop offset="48%" stopColor="#171b20" />
              <stop offset="100%" stopColor="#311719" />
            </linearGradient>
            <linearGradient id="riverGrad" x1="0%" y1="0%" x2="100%" y2="100%">
              <stop offset="0%" stopColor="#1e4d6b" />
              <stop offset="50%" stopColor="#2c6f96" />
              <stop offset="100%" stopColor="#1e4d6b" />
            </linearGradient>
          </defs>

          {/* Map terrain */}
          <rect width="100" height="100" fill="url(#mapBg)" rx="4" />

          {/* Subtle jungle quadrants */}
          <path d="M15 24 L42 51 L15 72 Z" fill="#1f3b21" opacity="0.28" />
          <path d="M28 85 L49 58 L76 85 Z" fill="#1f3b21" opacity="0.28" />
          <path d="M24 15 L51 42 L72 15 Z" fill="#3d1e21" opacity="0.28" />
          <path d="M85 28 L58 49 L85 76 Z" fill="#3d1e21" opacity="0.28" />

          {/* Diagonal River (top-left to bottom-right, perpendicular to mid lane) */}
          <path
            d="M17 17 C29 29, 39 42, 50 50 C61 58, 71 71, 83 83"
            stroke="#102a3c"
            strokeWidth="8.5"
            strokeLinecap="round"
            fill="none"
            opacity="0.7"
          />
          <path
            d="M17 17 C29 29, 39 42, 50 50 C61 58, 71 71, 83 83"
            stroke="url(#riverGrad)"
            strokeWidth="5.2"
            strokeLinecap="round"
            fill="none"
            opacity="0.75"
          />

          {/* Lanes */}
          {/* Top lane */}
          <path
            d="M10 90 L10 12 Q10 10 12 10 L90 10"
            stroke="#3a3f47"
            strokeWidth="3.2"
            fill="none"
            opacity="0.65"
          />
          {/* Bot lane */}
          <path
            d="M10 90 L88 90 Q90 90 90 88 L90 10"
            stroke="#3a3f47"
            strokeWidth="3.2"
            fill="none"
            opacity="0.65"
          />
          {/* Mid lane */}
          <path
            d="M10 90 L90 10"
            stroke="#3a3f47"
            strokeWidth="3.2"
            fill="none"
            opacity="0.65"
          />

          {/* Radiant base highground */}
          <path
            d="M3 72 L15 72 L28 85 L28 97 L3 97 Z"
            fill="#7cb342"
            fillOpacity="0.14"
            stroke="#7cb342"
            strokeOpacity="0.32"
            strokeWidth="0.6"
          />
          {/* Dire base highground */}
          <path
            d="M97 28 L85 28 L72 15 L72 3 L97 3 Z"
            fill="#e53935"
            fillOpacity="0.14"
            stroke="#e53935"
            strokeOpacity="0.32"
            strokeWidth="0.6"
          />

          {/* Roshan Pits (Top-Left Night Pit & Bottom-Right Day Pit, 7.33+ map) */}
          <g>
            <title>Roshan Pit (Top-Left / Night)</title>
            <circle
              cx="18"
              cy="18"
              r="4.2"
              fill="#f59e0b"
              fillOpacity="0.18"
              stroke="#f59e0b"
              strokeOpacity="0.65"
              strokeWidth="0.7"
            />
            <text
              x="18"
              y="19.3"
              fontSize="3.3"
              fill="#fbbf24"
              textAnchor="middle"
              fontWeight="bold"
            >
              RS
            </text>
          </g>
          <g>
            <title>Roshan Pit (Bottom-Right / Day)</title>
            <circle
              cx="82"
              cy="82"
              r="4.2"
              fill="#f59e0b"
              fillOpacity="0.18"
              stroke="#f59e0b"
              strokeOpacity="0.65"
              strokeWidth="0.7"
            />
            <text
              x="82"
              y="83.3"
              fontSize="3.3"
              fill="#fbbf24"
              textAnchor="middle"
              fontWeight="bold"
            >
              RS
            </text>
          </g>

          {/* Radiant Ancient */}
          <g>
            <title>
              Radiant Ancient - {mapState.radiantAncient === 1 ? 'Standing' : 'Destroyed'}
            </title>
            {mapState.radiantAncient === 1 && (
              <polygon
                points="10,84.4 15.6,90 10,95.6 4.4,90"
                fill="#7cb342"
                opacity="0.28"
              />
            )}
            <polygon
              points="10,86.1 13.9,90 10,93.9 6.1,90"
              fill={mapState.radiantAncient === 1 ? '#7cb342' : '#262b33'}
              stroke={mapState.radiantAncient === 1 ? '#ecfccb' : '#525866'}
              strokeWidth={mapState.radiantAncient === 1 ? 0.9 : 0.6}
              opacity={mapState.radiantAncient === 1 ? 1 : 0.6}
            />
            {mapState.radiantAncient === 0 && (
              <path d="M8.3 88.3 L11.7 91.7 M11.7 88.3 L8.3 91.7" stroke="#8b949e" strokeWidth="0.8" />
            )}
          </g>

          {/* Dire Ancient */}
          <g>
            <title>Dire Ancient - {mapState.direAncient === 1 ? 'Standing' : 'Destroyed'}</title>
            {mapState.direAncient === 1 && (
              <polygon
                points="90,4.4 95.6,10 90,15.6 84.4,10"
                fill="#e53935"
                opacity="0.28"
              />
            )}
            <polygon
              points="90,6.1 93.9,10 90,13.9 86.1,10"
              fill={mapState.direAncient === 1 ? '#e53935' : '#262b33'}
              stroke={mapState.direAncient === 1 ? '#fecaca' : '#525866'}
              strokeWidth={mapState.direAncient === 1 ? 0.9 : 0.6}
              opacity={mapState.direAncient === 1 ? 1 : 0.6}
            />
            {mapState.direAncient === 0 && (
              <path d="M88.3 8.3 L91.7 11.7 M91.7 8.3 L88.3 11.7" stroke="#8b949e" strokeWidth="0.8" />
            )}
          </g>

          {/* Radiant Barracks (squares) */}
          {RAD_BARRACKS.map((b, i) => {
            const isStanding = mapState.radiantBarracks[i] === 1;
            const size = isStanding ? 3.0 : 2.3;
            return (
              <g key={`rad-rax-${i}`}>
                <title>
                  Radiant {b.label} - {isStanding ? 'Standing' : 'Destroyed'}
                </title>
                <rect
                  x={b.x - size / 2}
                  y={b.y - size / 2}
                  width={size}
                  height={size}
                  rx="0.5"
                  fill={isStanding ? '#9ccc65' : '#262b33'}
                  stroke={isStanding ? '#f1f8e9' : '#4b5563'}
                  strokeWidth={isStanding ? 0.65 : 0.45}
                  opacity={isStanding ? 0.95 : 0.5}
                />
              </g>
            );
          })}

          {/* Dire Barracks (squares) */}
          {DIRE_BARRACKS.map((b, i) => {
            const isStanding = mapState.direBarracks[i] === 1;
            const size = isStanding ? 3.0 : 2.3;
            return (
              <g key={`dire-rax-${i}`}>
                <title>
                  Dire {b.label} - {isStanding ? 'Standing' : 'Destroyed'}
                </title>
                <rect
                  x={b.x - size / 2}
                  y={b.y - size / 2}
                  width={size}
                  height={size}
                  rx="0.5"
                  fill={isStanding ? '#ef5350' : '#262b33'}
                  stroke={isStanding ? '#ffebee' : '#4b5563'}
                  strokeWidth={isStanding ? 0.65 : 0.45}
                  opacity={isStanding ? 0.95 : 0.5}
                />
              </g>
            );
          })}

          {/* Radiant Towers (circles) */}
          {RAD_TOWERS.map((t, i) => {
            const isStanding = mapState.radiantTowers[i] === 1;
            const isT4 = i >= 9;
            return (
              <g key={`rad-t-${i}`}>
                <title>
                  Radiant {t.label} - {isStanding ? 'Standing' : 'Destroyed'}
                </title>
                {isStanding && (
                  <circle cx={t.x} cy={t.y} r={isT4 ? 3.3 : 4.0} fill="#7cb342" opacity={0.28} />
                )}
                <circle
                  cx={t.x}
                  cy={t.y}
                  r={isStanding ? (isT4 ? 2.1 : 2.6) : 1.7}
                  fill={isStanding ? '#7cb342' : '#262b33'}
                  stroke={isStanding ? '#ffffff' : '#4b5563'}
                  strokeWidth={isStanding ? 0.8 : 0.45}
                  opacity={isStanding ? 1 : 0.5}
                />
              </g>
            );
          })}

          {/* Dire Towers (circles) */}
          {DIRE_TOWERS.map((t, i) => {
            const isStanding = mapState.direTowers[i] === 1;
            const isT4 = i >= 9;
            return (
              <g key={`dire-t-${i}`}>
                <title>
                  Dire {t.label} - {isStanding ? 'Standing' : 'Destroyed'}
                </title>
                {isStanding && (
                  <circle cx={t.x} cy={t.y} r={isT4 ? 3.3 : 4.0} fill="#e53935" opacity={0.28} />
                )}
                <circle
                  cx={t.x}
                  cy={t.y}
                  r={isStanding ? (isT4 ? 2.1 : 2.6) : 1.7}
                  fill={isStanding ? '#e53935' : '#262b33'}
                  stroke={isStanding ? '#ffffff' : '#4b5563'}
                  strokeWidth={isStanding ? 0.8 : 0.45}
                  opacity={isStanding ? 1 : 0.5}
                />
              </g>
            );
          })}
        </svg>

        {/* Legend */}
        <div className="mt-3 flex flex-wrap justify-center gap-x-4 gap-y-1.5 text-xs text-[#8b949e]">
          <div className="flex items-center gap-1.5">
            <span className="inline-block h-2.5 w-2.5 rounded-full bg-[#7cb342] shadow-[0_0_5px_#7cb342]" />
            <span>Radiant</span>
          </div>
          <div className="flex items-center gap-1.5">
            <span className="inline-block h-2.5 w-2.5 rounded-full bg-[#e53935] shadow-[0_0_5px_#e53935]" />
            <span>Dire</span>
          </div>
          <div className="flex items-center gap-1.5">
            <span className="inline-block h-2.5 w-2.5 rounded-full border border-white/80 bg-[#6e7681]" />
            <span>Tower</span>
          </div>
          <div className="flex items-center gap-1.5">
            <span className="inline-block h-2.5 w-2.5 rounded-[2px] border border-white/80 bg-[#6e7681]" />
            <span>Barracks</span>
          </div>
          <div className="flex items-center gap-1.5">
            <span className="inline-block h-2.5 w-2.5 rotate-45 border border-white/80 bg-[#6e7681]" />
            <span>Ancient</span>
          </div>
          <div className="flex items-center gap-1.5">
            <span className="inline-block h-2.5 w-2.5 rounded-full border border-[#f59e0b] bg-[#f59e0b]/25" />
            <span>Roshan</span>
          </div>
          <div className="flex items-center gap-1.5">
            <span className="inline-block h-2 w-2 rounded-full border border-[#4b5563] bg-[#262b33]" />
            <span>Destroyed</span>
          </div>
        </div>

        {/* Parsed Match Objectives Summary (when OpenDota replay objectives are available) */}
        {objSummary && (
          <div className="mt-3 flex flex-wrap items-center justify-center gap-x-4 gap-y-1.5 border-t border-[#21262d] pt-3 text-xs">
            {objSummary.firstBlood && (
              <div className="flex items-center gap-1.5">
                <span className="text-[#8b949e]">First Blood:</span>
                <span
                  className={
                    objSummary.firstBlood.team === 'radiant'
                      ? 'font-medium text-[#7cb342]'
                      : objSummary.firstBlood.team === 'dire'
                        ? 'font-medium text-[#e53935]'
                        : 'font-medium text-white'
                  }
                >
                  {objSummary.firstBlood.team === 'radiant'
                    ? 'Radiant'
                    : objSummary.firstBlood.team === 'dire'
                      ? 'Dire'
                      : 'Yes'}
                  {objSummary.firstBlood.time != null
                    ? ` (${formatObjectiveTime(objSummary.firstBlood.time)})`
                    : ''}
                </span>
              </div>
            )}
            {objSummary.roshan.radiant + objSummary.roshan.dire > 0 && (
              <div className="flex items-center gap-1.5">
                <span className="text-[#8b949e]">Roshan:</span>
                <span className="font-mono font-medium text-[#7cb342]">
                  {objSummary.roshan.radiant}
                </span>
                <span className="text-[#6e7681]">:</span>
                <span className="font-mono font-medium text-[#e53935]">
                  {objSummary.roshan.dire}
                </span>
              </div>
            )}
            {objSummary.aegis.radiant + objSummary.aegis.dire > 0 && (
              <div className="flex items-center gap-1.5">
                <span className="text-[#8b949e]">Aegis:</span>
                <span className="font-mono font-medium text-[#7cb342]">
                  {objSummary.aegis.radiant}
                </span>
                <span className="text-[#6e7681]">:</span>
                <span className="font-mono font-medium text-[#e53935]">
                  {objSummary.aegis.dire}
                </span>
              </div>
            )}
            {objSummary.tormentor.radiant + objSummary.tormentor.dire > 0 && (
              <div className="flex items-center gap-1.5">
                <span className="text-[#8b949e]">Tormentor:</span>
                <span className="font-mono font-medium text-[#7cb342]">
                  {objSummary.tormentor.radiant}
                </span>
                <span className="text-[#6e7681]">:</span>
                <span className="font-mono font-medium text-[#e53935]">
                  {objSummary.tormentor.dire}
                </span>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
