---
name: opendota-api
description: OpenDota API integration patterns for Dota 2 Analyzer. Use when adding endpoints, fixing cache issues, handling rate limits, or understanding which OpenDota data feeds prematch, draft, or live predictions.
---

# OpenDota API (this project)

All HTTP calls go through `app/services/opendota.py`. Do not add raw httpx elsewhere.

## Endpoints used

| OpenDota path | Used by | Purpose |
|---------------|---------|---------|
| `/teams/{id}` | prematch | Team rating |
| `/teams/{id}/matches` | prematch | Form + H2H |
| `/heroStats` | draft | Patch hero win rates |
| `/heroes/{id}/matchups` | draft | Versus win rates |
| `/players/{id}/heroes` | draft | Player hero WR |
| `/findMatches` | draft | Exact lineup historical WR |
| `/live` | routes | Live pro games list |
| `/matches/{id}` | routes | Full match detail |
| `/proMatches` | routes | Recent pro matches |
| `/constants/heroes` | routes | Hero ID → name map |
| `/scenarios/itemTimings` | sync | Item timing scenarios → SQLite |

## Cache TTLs (in-memory)

Check `_cache` dict in `opendota.py`. Typical: 10s for live, minutes–hours for static data. Clear by restarting server.

## API key

Set in `.env`: `OPENDOTA_API_KEY=your-key`. Passed as `?api_key=` query param automatically.

## Adding a new endpoint

```python
# In opendota.py
async def get_new_thing(id: int) -> dict:
    return await _cached_get(f"/new/{id}", ttl=300)
```

Then call from the relevant service — never from routes directly.

## Rate limits

- Batch with `asyncio.gather` but cap concurrency for many heroes
- HomePage fires up to 8 full predictions — watch for 429s
- Pro API key increases limits

## Reference

Full OpenDota docs: https://docs.opendota.com/
