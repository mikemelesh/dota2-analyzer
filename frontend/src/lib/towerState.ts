/**
 * Dota 2 building bitmask parsers for OpenDota `/matches/{id}` and `/live`.
 *
 * Normalized convention across all arrays returned here:
 *   1 = standing, 0 = destroyed
 *
 * Tower array index order (11 towers per team):
 *   0: Top T1,  1: Top T2,  2: Top T3
 *   3: Mid T1,  4: Mid T2,  5: Mid T3
 *   6: Bot T1,  7: Bot T2,  8: Bot T3
 *   9: Ancient Top T4, 10: Ancient Bot T4
 *
 * Barracks array index order (6 barracks per team):
 *   0: Top Melee, 1: Top Ranged
 *   2: Mid Melee, 3: Mid Ranged
 *   4: Bot Melee, 5: Bot Ranged
 */

export type BuildingMapState = {
  radiantTowers: number[];
  direTowers: number[];
  radiantBarracks: number[];
  direBarracks: number[];
  radiantAncient: number;
  direAncient: number;
};

/**
 * Shared contract with backend `/api/prediction/full` (`towers_destroyed` field):
 * - radiant / dire: count of towers DESTROYED (0..11)
 * - radiant_barracks / dire_barracks: count of barracks STANDING (0..6)
 */
export type LiveObjectivesPayload = {
  radiant: number;
  dire: number;
  radiant_barracks: number;
  dire_barracks: number;
};

export function createFullBuildingState(): BuildingMapState {
  return {
    radiantTowers: Array(11).fill(1) as number[],
    direTowers: Array(11).fill(1) as number[],
    radiantBarracks: Array(6).fill(1) as number[],
    direBarracks: Array(6).fill(1) as number[],
    radiantAncient: 1,
    direAncient: 1,
  };
}

/** Parse 11-bit OpenDota `tower_status_radiant` / `tower_status_dire` (1 = standing, 0 = destroyed). */
export function parseTowerStatus(bits: number): number[] {
  const out: number[] = [];
  for (let i = 0; i < 11; i++) {
    out.push((bits >>> i) & 1);
  }
  return out;
}

/** Parse 6-bit OpenDota `barracks_status_radiant` / `barracks_status_dire` (1 = standing, 0 = destroyed). */
export function parseBarracksStatus(bits: number): number[] {
  const out: number[] = [];
  for (let i = 0; i < 6; i++) {
    out.push((bits >>> i) & 1);
  }
  return out;
}

/** Parse completed/parsed match bitmasks into a unified BuildingMapState. */
export function parseMatchBuildings(params: {
  towerStatusRadiant?: number;
  towerStatusDire?: number;
  barracksStatusRadiant?: number;
  barracksStatusDire?: number;
  radiantWin?: boolean | null;
}): BuildingMapState {
  return {
    radiantTowers:
      params.towerStatusRadiant != null
        ? parseTowerStatus(params.towerStatusRadiant)
        : (Array(11).fill(1) as number[]),
    direTowers:
      params.towerStatusDire != null
        ? parseTowerStatus(params.towerStatusDire)
        : (Array(11).fill(1) as number[]),
    radiantBarracks:
      params.barracksStatusRadiant != null
        ? parseBarracksStatus(params.barracksStatusRadiant)
        : (Array(6).fill(1) as number[]),
    direBarracks:
      params.barracksStatusDire != null
        ? parseBarracksStatus(params.barracksStatusDire)
        : (Array(6).fill(1) as number[]),
    radiantAncient: params.radiantWin === false ? 0 : 1,
    direAncient: params.radiantWin === true ? 0 : 1,
  };
}

/** Decode 3 lanes (bits 0..8) from one 16-bit half of Valve's live `building_state`. */
function decodeLiveTeamLanes(half: number): {
  laneTowers: number[];
  barracks: number[];
  hasT3Down: boolean;
  destructionScore: number;
} {
  const laneTowers: number[] = [];
  const barracks: number[] = [];
  let hasT3Down = false;
  let destructionScore = 0;

  for (let lane = 0; lane < 3; lane++) {
    const code = (half >>> (lane * 3)) & 0x7;
    if (code <= 1) {
      // 1 (0b001) = all lane structures standing; 0 = uninitialized fallback
      laneTowers.push(1, 1, 1);
      barracks.push(1, 1);
    } else if (code === 2) {
      // 2 (0b010) = T1 destroyed
      laneTowers.push(0, 1, 1);
      barracks.push(1, 1);
      destructionScore += 1;
    } else if (code === 3) {
      // 3 (0b011) = T1, T2 destroyed
      laneTowers.push(0, 0, 1);
      barracks.push(1, 1);
      destructionScore += 2;
    } else {
      // 4..7 (0b100..0b111) = T1, T2, T3 destroyed;
      // bit 0 = Melee rax destroyed, bit 1 = Ranged rax destroyed
      const meleeStanding = (code & 1) === 1 ? 0 : 1;
      const rangedStanding = (code & 2) === 2 ? 0 : 1;
      laneTowers.push(0, 0, 0);
      barracks.push(meleeStanding, rangedStanding);
      hasT3Down = true;
      destructionScore += 3 + (1 - meleeStanding) + (1 - rangedStanding);
    }
  }

  return { laneTowers, barracks, hasT3Down, destructionScore };
}

/**
 * Parse Valve / OpenDota `/live` `building_state` (uint32 from CSourceTVGameSmall).
 *
 * Verified empirically against live + finished OpenDota matches:
 * - Lower 16 bits (`state & 0xffff`): Radiant lanes (bits 0..2 Top, 3..5 Mid, 6..8 Bot)
 * - Upper 16 bits (`(state >>> 16) & 0xffff`): Dire lanes (bits 0..2 Top, 3..5 Mid, 6..8 Bot)
 * - Each 3-bit lane code:
 *     1 (001) = all standing (0x00490049 at game start)
 *     2 (010) = T1 destroyed
 *     3 (011) = T1+T2 destroyed
 *     4 (100) = T1+T2+T3 destroyed, both barracks standing
 *     5 (101) = T1..T3 + Melee barracks destroyed
 *     6 (110) = T1..T3 + Ranged barracks destroyed
 *     7 (111) = T1..T3 + both barracks destroyed
 * - Bits 9..10 of the lower half encode destroyed T4 towers (1 = destroyed).
 *   Valve's live server writes T4 destruction into bits 9..10 of the lower half
 *   for either team, so when upper bits 25..26 are 0 we attribute T4 losses to
 *   the team that actually has an exposed base (at least one T3 destroyed).
 */
export function parseBuildingState(state: number): BuildingMapState {
  if (!state) {
    return createFullBuildingState();
  }

  const lo = state & 0xffff;
  const hi = (state >>> 16) & 0xffff;

  const rad = decodeLiveTeamLanes(lo);
  const dire = decodeLiveTeamLanes(hi);

  const loT4Destroyed = (lo >>> 9) & 0x3;
  const hiT4Destroyed = (hi >>> 9) & 0x3;

  let radT4: [number, number] = [1, 1];
  let direT4: [number, number] = [1, 1];

  const decodeT4 = (mask: number): [number, number] => [
    (mask & 1) === 1 ? 0 : 1,
    (mask & 2) === 2 ? 0 : 1,
  ];

  if (hiT4Destroyed !== 0) {
    radT4 = decodeT4(loT4Destroyed);
    direT4 = decodeT4(hiT4Destroyed);
  } else if (loT4Destroyed !== 0) {
    if (dire.hasT3Down && !rad.hasT3Down) {
      direT4 = decodeT4(loT4Destroyed);
    } else if (rad.hasT3Down && !dire.hasT3Down) {
      radT4 = decodeT4(loT4Destroyed);
    } else if (rad.hasT3Down && dire.hasT3Down) {
      if (dire.destructionScore > rad.destructionScore) {
        direT4 = decodeT4(loT4Destroyed);
      } else {
        radT4 = decodeT4(loT4Destroyed);
      }
    }
  }

  return {
    radiantTowers: [...rad.laneTowers, ...radT4],
    direTowers: [...dire.laneTowers, ...direT4],
    radiantBarracks: rad.barracks,
    direBarracks: dire.barracks,
    radiantAncient: 1,
    direAncient: 1,
  };
}

/** Convert parsed BuildingMapState into the backend live prediction `towers_destroyed` payload. */
export function toLiveObjectivesPayload(state: BuildingMapState): LiveObjectivesPayload {
  return {
    radiant: state.radiantTowers.filter((x) => x === 0).length,
    dire: state.direTowers.filter((x) => x === 0).length,
    radiant_barracks: state.radiantBarracks.filter((x) => x === 1).length,
    dire_barracks: state.direBarracks.filter((x) => x === 1).length,
  };
}

/** Convenience wrapper returning only the 11-tower arrays for a finished match. */
export function parseMatchTowers(
  radiant?: number,
  dire?: number
): { radiant: number[]; dire: number[] } {
  const state = parseMatchBuildings({
    towerStatusRadiant: radiant,
    towerStatusDire: dire,
  });
  return { radiant: state.radiantTowers, dire: state.direTowers };
}
