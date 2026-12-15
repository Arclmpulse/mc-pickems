"""
HLTV Pick'Em engine — Swiss stage prediction rules.

Rules:
  - Per Swiss stage (Stage 1, Stage 2, Stage 3), up to 10 picks:
      * 2 teams in "3-0"     → correct ONLY if team finishes 3-0
      * 2 teams in "0-3"     → correct ONLY if team finishes 0-3
      * 6 teams in "advance" → correct ONLY if team finishes 3-1 or 3-2
  - Strict placement:
      * A team picked for 3-0 that finishes 3-1 or 3-2 is INCORRECT.
      * A team picked for 3-1/3-2 that finishes 3-0 is INCORRECT.
  - Each decided pick is worth 1 point (10 eligible per stage, 30 across 3 stages).
"""

import re
from typing import Dict, List, Optional, Tuple

from engine.swiss import TeamRecord


HLTV_CATEGORIES: Tuple[str, ...] = ("3-0", "0-3", "advance")
HLTV_SLOT_COUNTS: Dict[str, int] = {
    "3-0": 2,
    "0-3": 2,
    "advance": 6,
}

_PLACEHOLDER_PATTERNS = (
    re.compile(r".*_adv\d+$", re.IGNORECASE),
    re.compile(r".*_seed\d+$", re.IGNORECASE),
    re.compile(r"^tbd\d*$", re.IGNORECASE),
    re.compile(r"^playin_winner$", re.IGNORECASE),
)


def is_placeholder_team_id(team_id: Optional[str]) -> bool:
    """Return True if team_id represents an unresolved placeholder slot."""
    if not team_id:
        return True
    tid = str(team_id).strip()
    if not tid:
        return True
    return any(pat.match(tid) for pat in _PLACEHOLDER_PATTERNS)


def empty_hltv_stage_picks() -> Dict[str, List[Optional[str]]]:
    """Return a fresh empty pick structure for one HLTV stage."""
    return {
        cat: [None] * count
        for cat, count in HLTV_SLOT_COUNTS.items()
    }


def normalize_hltv_stage_picks(raw: Optional[dict]) -> Dict[str, List[Optional[str]]]:
    """Normalize a raw dict from JSON into exact-length slot lists with no duplicate teams."""
    result = empty_hltv_stage_picks()
    if not isinstance(raw, dict):
        return result

    seen = set()
    for cat, count in HLTV_SLOT_COUNTS.items():
        vals = raw.get(cat, [])
        if not isinstance(vals, list):
            continue
        for i in range(min(count, len(vals))):
            tid = vals[i]
            if isinstance(tid, str) and tid and tid not in seen:
                result[cat][i] = tid
                seen.add(tid)
    return result


def evaluate_hltv_slot(
    category: str,
    team_id: Optional[str],
    actual_teams: Dict[str, TeamRecord],
) -> str:
    """
    Evaluate a single HLTV pick against actual Swiss records.

    Returns:
      "empty"   — no team picked in this slot
      "pending" — outcome is not yet mathematically decided
      "correct" — team achieved the exact predicted outcome
      "wrong"   — team can no longer achieve (or missed) the predicted outcome
    """
    if not team_id:
        return "empty"

    team = actual_teams.get(team_id)
    if team is None:
        return "pending"

    if category == "3-0":
        if team.wins == 3 and team.losses == 0:
            return "correct"
        if team.losses >= 1:
            return "wrong"
        return "pending"

    if category == "0-3":
        if team.losses == 3 and team.wins == 0:
            return "correct"
        if team.wins >= 1:
            return "wrong"
        return "pending"

    if category == "advance":
        if team.wins == 3 and team.losses in (1, 2):
            return "correct"
        if team.wins == 3 and team.losses == 0:
            return "wrong"
        if team.losses == 3:
            return "wrong"
        return "pending"

    return "pending"


def score_hltv_stage(
    picks: Optional[dict],
    actual_teams: Dict[str, TeamRecord],
) -> Tuple[int, int]:
    """
    Score a single HLTV stage against actual team records.

    Returns (correct, decided_total) where only filled slots whose outcome is
    mathematically decided count toward decided_total (max 10).
    """
    norm = normalize_hltv_stage_picks(picks)
    correct = 0
    decided = 0
    for cat in HLTV_CATEGORIES:
        for tid in norm[cat]:
            outcome = evaluate_hltv_slot(cat, tid, actual_teams)
            if outcome == "correct":
                correct += 1
                decided += 1
            elif outcome == "wrong":
                decided += 1
    return correct, decided
