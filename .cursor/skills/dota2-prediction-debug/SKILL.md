---
name: dota2-prediction-debug
description: Debug Dota 2 Analyzer win probability issues across prematch, draft, and live layers. Use when predictions seem wrong, inaccurate, stuck, or not updating; when tuning weights; or when tracing data from OpenDota to UI display.
---

# Dota 2 Prediction Debug

## Quick triage

1. Read `AGENTS.md` pipeline section — identify which layer is wrong (prematch / draft / live / UI).
2. Hit isolated endpoints at `http://localhost:8000/docs`:
   - `POST /api/prematch` — team IDs only
   - `POST /api/draft` — hero picks + account IDs
   - `POST /api/live` — needs game_time, gold/XP lead, towers
   - `POST /api/prediction/full` — full pipeline
3. Compare API response vs UI — bug may be in display (Radiant vs favored team).

## Common failure modes

| Symptom | Likely cause | Fix location |
|---------|--------------|--------------|
| Always ~50% | Missing team IDs or empty picks | HomePage/MatchDetailPage request payload |
| Draft never changes | No account_id on picks | draft request `account_id` field |
| Live stuck at combined | `game_time` is 0 | Match data parsing |
| Item timing no effect | DB not synced | `POST /api/sync/item-timings` |
| Stale data | OpenDota cache TTL | `opendota.py` cache dict |
| Wrong team favored | UI inversion bug | `WinRateCard.tsx` |
| 429 / slow | OpenDota rate limit | Reduce parallel calls; check API key |

## Debug workflow

```
1. Get match_id from live game or pro match
2. GET /api/match/{id} — inspect raw picks, game_time, gold_lead, tower bitmasks
3. POST /api/prediction/full with same payload frontend sends
4. If backend correct → frontend bug (api.ts or page)
5. If backend wrong → isolate layer (prematch/draft/live) via /docs
6. Trace OpenDota call in opendota.py if data missing
```

## Weight tuning

Edit blend weights in:
- `app/services/prematch.py` — rating/form/H2H
- `app/services/draft.py` — hero/player/versus per pick
- `app/services/live.py` — game_state sigmoid coeffs + time-decay blend

**Trust code over README** — docs may be outdated.

## Verify in browser

Use browser MCP: navigate to `http://localhost:5173`, open a live match, compare displayed % with `/docs` response for same match_id.
