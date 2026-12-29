"""Pre-draft blend using damped log-odds pooling.

Prematch (team Elo/form/H2H) and draft (hero/player/matchups) are partially
independent signals (player-on-hero WR overlaps moderately with team skill).
- Pure linear pooling fails to compound agreeing evidence (0.75 + 0.75 -> 0.75)
  and overly dampens a strong favorite on a neutral 50/50 draft.
- Pure naive Bayes (scale=2.0) over-compounds correlated player/team skill.
- Damped log-odds with scale=1.40 preserves the 45:55 prematch:draft ratio
  (effective logit weights 0.63 / 0.77), compounds agreeing evidence cleanly,
  and guarantees exact symmetry: combined(1-a, 1-b) == 1 - combined(a, b).
"""
from __future__ import annotations

import math

COMBINED_PREMATCH_W = 0.45
COMBINED_DRAFT_W = 0.55
COMBINED_LOGIT_SCALE = 1.40


def _clamp01(p: float) -> float:
    return max(0.01, min(0.99, float(p)))


def _logit(p: float) -> float:
    q = _clamp01(p)
    return math.log(q / (1.0 - q))


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def combined_pre_draft(prematch: float, draft: float) -> float:
    logit_pre = _logit(prematch)
    logit_draft = _logit(draft)
    combined_logit = COMBINED_LOGIT_SCALE * (
        COMBINED_PREMATCH_W * logit_pre + COMBINED_DRAFT_W * logit_draft
    )
    return _clamp01(_sigmoid(combined_logit))
