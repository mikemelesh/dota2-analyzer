# Dota 2 Analyzer — Agent Navigation Graph

> **Read this file first.** Do not explore the full repo unless the answer is not here.
> ~48 source files total. This doc replaces broad folder scans.

## Quick Start

```bash
# Terminal 1 — backend (from repo root, NOT cd app)
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000

# Terminal 2 — frontend
cd frontend && npm install && npm run dev
# → http://localhost:5173  (proxies /api → :8000)
```

Optional: copy `.env.example` → `.env` and set `OPENDOTA_API_KEY`.

---

## Architecture (one glance)

```
OpenDota API ──► opendota.py (HTTP + cache)
                      │
         ┌────────────┼────────────┐
         ▼            ▼            ▼
    prematch.py   draft.py     live.py
    (teams/form)  (hero/pick)  (gold/towers/items)
         │            │            │
         └────────────┴────────────┘
                      │
              api/routes.py  ◄── POST /api/prediction/full (orchestrator)
                      │
              frontend/lib/api.ts
                      │
         HomePage.tsx / MatchDetailPage.tsx
```

**Stack:** FastAPI + SQLAlchemy (SQLite) + httpx | React 19 + Vite 7 + Tailwind 4

---

## File Map (where to edit what)

| Task | File(s) |
|------|---------|
| Win probability formulas | `app/services/prematch.py`, `draft.py`, `live.py` |
| Frozen match snapshots | `app/models/prediction.py`, `services/prediction_store.py` |
| API endpoints / orchestration | `app/api/routes.py` |
| OpenDota calls, caching, rate limits | `app/services/opendota.py` |
| Request/response shapes | `app/schemas/*.py` |
| DB models + sync | `app/models/`, `app/core/sync.py` |
| App entry, CORS, static mount | `app/main.py` |
| Config / env | `app/core/config.py`, `.env` |
| Frontend API client + caches | `frontend/src/lib/api.ts` |
| Match list (live + pro tabs) | `frontend/src/pages/HomePage.tsx` |
| Match detail + predictions UI | `frontend/src/pages/MatchDetailPage.tsx` |
| Win % display card | `frontend/src/components/WinRateCard.tsx` |
| Tower minimap | `frontend/src/components/DotaMap.tsx`, `lib/towerState.ts` |
| Hero icons/names | `frontend/src/lib/heroes.ts` |

---

## Skills (agents: read before exploring)

| When… | Read `.cursor/skills/…/SKILL.md` |
|-------|----------------------------------|
| Predictions wrong, stuck, or need weight tuning | `dota2-prediction-debug` |
| OpenDota API, cache, rate limits | `opendota-api` |

Skills auto-load when descriptions match your task. User can force with `@skill-name`.

---

## Prediction Pipeline (actual code — not README)

All probabilities are **Radiant-centric (0–1)**. UI shows the **favored team** (if Radiant=0.12 → "88% Dire").

**Evidence:** Elo ≡ logistic on rating (FiveThirtyEight / Elo predictors); form differential correlates with pro win chance (Dota Diesel CRW); gold/XP differentials dominate late-game (Yang et al. 2017 arXiv:1701.03162, up to ~94% @ 40 min).

### 1. Prematch (`prematch.py`)

```
rating_prob = 1 / (1 + 10^((dire_rating - rad_rating) / 400))   # classic Elo
form_prob   = sigmoid(3.2 × (rad_form − dire_form))             # logistic on form diff
  form = recency-weighted last 10 games BEFORE this match (start_time cutoff)

Weights: rating 50–65% / form 20–35% by sample size; H2H ≤15% if ≥2 games
```

Finished matches: `before_start_time` + DB snapshot (`match_prediction_snapshots`) — never recalculate after later games.

### 2. Draft (`draft.py`)

```
Per hero: hero 25% + player 40% + versus 35% (player most informative — Yang 2017)
  If no account_id → hero 40% + versus 60%
Soft synergy: 15% blend of mean ally hero patch WR (no extra API)
Team scores → sigmoid(10 × (rad − dire))   # not rad/(rad+dire)
Optional findMatches lineup history (skip on HomePage: include_lineup_history=false)
```

### 3. Combined (`routes.py`)

```
combined = 0.45 × prematch + 0.55 × draft
```

### 4. Live (`live.py`) — when game_time > 0

```
gold_prob = Elo(gold_lead, scale=2800+180×max(0,25−min))
xp_prob   = Elo(xp_lead, larger scale)
resource  = 0.70×gold + 0.30×xp; ramp trust over first 20 min
state     = 0.5 + (resource−0.5)×time_w + tower×0.035 + barracks×0.05
progress  = min(1, t/2400)
final     = 0.45(1−p)×pre + 0.30(1−p)×draft + (0.25+0.75p)×state
            then centered item_mult
```

### Persistence & API thrift

| Endpoint | Role |
|----------|------|
| `POST /api/predictions/prematch-batch` | Finished pro cards — compute once, store forever |
| `GET /api/predictions/{match_id}` | Read frozen snapshot |
| `POST /api/prediction/full` | `freeze_if_finished` stores full; reuses prematch snapshot |

OpenDota client: shared httpx, TTL cache, **single-flight** coalescing, max 6 concurrent HTTP.

### `/api/prediction/full` orchestrator

```
1. if frozen full snapshot → return (no OpenDota)
2. else prematch (or reuse prematch snapshot) + draft
3. combined = 0.45×prematch + 0.55×draft
4. if game_time > 0 → live overwrites final
5. if freeze_if_finished → save snapshot
```

### Frontend polling

| Page | Interval | Endpoint |
|------|----------|----------|
| HomePage live cards | 15s | `POST /api/prediction/full` (≤6, no findMatches; client 30s bucket) |
| HomePage pro tab | on load | `POST /api/predictions/prematch-batch` (frozen snapshots) |
| MatchDetailPage live | 15s full / lightweight finished | `POST /api/prediction/full` |

---

## API Endpoints

| Method | Path | Service | DB |
|--------|------|---------|-----|
| POST | `/api/prematch` | prematch | Optional persist |
| POST | `/api/predictions/prematch-batch` | prematch + store | Yes |
| GET | `/api/predictions/{id}` | prediction_store | Yes |
| POST | `/api/draft` | draft | No |
| POST | `/api/live` | live | Yes |
| POST | `/api/prediction/full` | all three + store | Yes |
| GET | `/api/live/games` | opendota | No |
| GET | `/api/pro-matches` | opendota | No |
| GET | `/api/match/{id}` | opendota | No |
| GET | `/api/constants/heroes` | opendota | No |
| POST | `/api/sync/init` | sync hero stats | Yes |
| POST | `/api/sync/item-timings` | sync item scenarios | Yes |
| GET | `/health` | health check | No |

OpenAPI docs: `http://localhost:8000/docs`

---

## Data Flow Diagrams

### Live match card (HomePage)

```
GET /api/live/games
  → for each game (≤6): POST /api/prediction/full
    { team_ids, picks, game_time, gold_lead, building_state→towers,
      include_lineup_history: false }
  → WinRateCard shows favored team %
```

### Recent pro matches (HomePage)

```
GET /api/pro-matches
  → POST /api/predictions/prematch-batch [{match_id, teams, start_time}]
  → server: return frozen snapshot OR compute with history before start_time + store
  → never changes on reload after first compute
```

### Match detail (full analysis)

```
GET /api/match/{id}  (fallback: live games list)
  → parse picks, towers (towerState.ts bitmasks)
  → POST /api/prediction/full { freeze_if_finished, before_start_time, towers }
  → 5× WinRateCard + DotaMap + player rows
  → baseline prematch/draft frozen on first load for live matches
```

### Tower bitmasks

```
OpenDota: tower_status_radiant/dire (11-bit) or building_state (22-bit live)
  → frontend/src/lib/towerState.ts → DotaMap + towers_destroyed for live API
```

---

## Known Issues & Caveats

1. **Predictions are heuristic** — Elo + logistic blends, not a trained ML model. Tune in `app/services/*.py`.
2. **Item timing multiplier = 1.0** unless `POST /api/sync/item-timings` was run and frontend sends `player_items`.
3. **`Team` DB model unused** — team data fetched live from OpenDota; finished predictions use `MatchPredictionSnapshot`.
4. **API key** — prefer `.env` (`OPENDOTA_API_KEY`); avoid committing secrets.
5. **README may lag code** — trust this file + services.
6. **No automated tests** — verify via `/docs` or browser.
7. **Live XP** — OpenDota `/live` often lacks XP lead; HomePage sends 0 (gold + towers still used).

---

## Agent Workflow (save tokens)

1. Read this file → identify the layer (service / route / frontend / opendota).
2. Read **only** the 1–3 files from the File Map above.
3. Use project skill `.cursor/skills/dota2-prediction-debug/` when predictions misbehave.
4. Use `.cursor/skills/opendota-api/` for API/cache questions.
5. Use **browser MCP** to verify UI at `localhost:5173` — don't read all TSX unless UI bug.
6. Avoid reading `frontend/dist/`, `node_modules/`, `*.db`, lock files.

---

## Mermaid Dependency Graph

```mermaid
flowchart LR
    subgraph FE["frontend/src"]
        HP[HomePage]
        MDP[MatchDetailPage]
        API[lib/api.ts]
        WRC[WinRateCard]
        DM[DotaMap]
    end
    subgraph BE["app"]
        R[routes.py]
        PM[prematch.py]
        DR[draft.py]
        LV[live.py]
        OD[opendota.py]
        PS[prediction_store]
        DB[(SQLite snapshots)]
    end
    OD --> OpenDota[(OpenDota API)]

    HP --> API
    MDP --> API
    MDP --> DM
    HP & MDP --> WRC
    API --> R
    R --> PM & DR & LV & OD & PS
    LV --> DB
    PS --> DB
```
