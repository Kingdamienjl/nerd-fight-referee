"""Verdict-consistency regression tests (2026-12-13, cache row 405).

Chris ran blackbeard vs whitebeard: headline winner Whitebeard, but the
judge's analysis argued Teach, and the cache stored verdict_winner=Teach.
Two causes, both in cached_judge:

1. The store wrote the draft's predicted_winner/difficulty/confidence
   instead of the served decision's winner/difficulty/confidence.
2. The SB rewrite narrates the draft; when the draft prediction and the
   schema verdict split, the served narration argues for the loser and
   the checker never compares it against the verdict.

No test spends a real LLM call: judge and rewrite are faked.
"""

import json
from unittest.mock import AsyncMock, patch

from battlebot.fight import cached_judge
from battlebot.fight.cached_judge import (
    judge_fight_packet_cached,
    reconstruct_decision,
)
from battlebot.fight.rewrite_prompt import PROMPT_VERSION

TEACH = "anime-one-piece-marshall-d-teach-one-piece"
WHITEBEARD = "anime-one-piece-whitebeard"
VERDICT_SUMMARY = (
    "Prime Whitebeard swings with more force than Marshall D. Teach "
    "can absorb, so Whitebeard wins without ever being in danger."
)
LOSER_NARRATION = (
    "Marshall D. Teach lands consistent hits on Whitebeard from afar. "
    "Whitebeard struggles to strike back effectively."
)


def _contender(name, char_id, h):
    return {
        "canonical_name": name,
        "character_id": char_id,
        "profile_id": char_id,
        "profile_hash": h,
        "variant": {"default_variant": True, "variant_name": "base"},
    }


def _packet():
    return {
        "contender_a": _contender(
            "Marshall D. Teach (One Piece)", TEACH, "hash_a"
        ),
        "contender_b": _contender("Whitebeard", WHITEBEARD, "hash_b"),
        "profile_hashes": ["hash_a", "hash_b"],
    }


def _smoke():
    return {
        "label": "Nerd Fight Referee Decision",
        "winner": "Whitebeard",
        "loser": "Marshall D. Teach (One Piece)",
        "confidence": "high",
        "difficulty": "High Diff",
        "matchup_card": [],
    }


def _draft_rs(predicted="Marshall D. Teach (One Piece)", difficulty="High Diff"):
    return {
        "quick_verdict": LOSER_NARRATION,
        "phase_1": "Teach lands the first clean hit.",
        "phase_2": "Teach keeps the pressure on.",
        "phase_3": "Teach ends it from range.",
        "difficulty": difficulty,
        "confidence": "high",
        "predicted_winner": predicted,
    }


def _decision(predicted="Marshall D. Teach (One Piece)"):
    """Row 405 shape: verdict Whitebeard, draft predicted Teach."""
    return {
        "winner": "Whitebeard",
        "loser": "Marshall D. Teach (One Piece)",
        "confidence": "high",
        "difficulty": "High Diff",
        "summary": LOSER_NARRATION,
        "referee_structured": _draft_rs(predicted=predicted),
        "analyst_breakdown": LOSER_NARRATION,
        "fight_verdict": {
            "winner": "b",
            "difficulty": "Low Diff",
            "confidence": 0.7,
            "summary": VERDICT_SUMMARY,
        },
        "diagnostics": {"fallback": False, "difficulty_source": "a_only"},
    }


class _FakeConn:
    def __init__(self):
        self.rows = []
        self.executes = []

    async def fetchrow(self, sql, *params):
        return None

    async def execute(self, sql, *params):
        self.executes.append((sql, params))
        if "INSERT INTO cached_fight_results" in " ".join(str(sql).split()):
            self.rows.append(
                {
                    "verdict_winner": params[10],
                    "difficulty": params[11],
                    "confidence": params[12],
                    "draft_json": json.loads(params[13]),
                    "rewritten_json": json.loads(params[14]),
                }
            )
        return "INSERT 0 1"


class _FakeDBCM:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


async def _run(conn, decision, rewritten):
    fake_judge = AsyncMock(return_value=decision)
    fake_rewrite = AsyncMock(return_value=(rewritten, {"model": "fake"}))
    with (
        patch.object(cached_judge, "connect_database", return_value=_FakeDBCM(conn)),
        patch.object(cached_judge, "rewrite_narration", new=fake_rewrite),
    ):
        return await judge_fight_packet_cached(
            _packet(), _smoke(), judge_fn=fake_judge
        )


async def test_split_serves_verdict_summary_and_stores_nothing():
    """Bug 1: analyst/verdict split must not serve loser narration."""
    conn = _FakeConn()
    out = await _run(conn, _decision(), _draft_rs())
    assert out["winner"] == "Whitebeard"
    assert out["summary"] == VERDICT_SUMMARY
    assert out["quick_verdict"] == VERDICT_SUMMARY
    assert LOSER_NARRATION not in out["summary"]
    assert out["diagnostics"].get("verdict_split") is True
    assert conn.rows == []


async def test_store_writes_served_winner_and_difficulty():
    """Bug 2: stored row equals the served decision, not the draft.

    Draft predicted "whitebeard" (case variant, no split) at Mid Diff;
    served winner is "Whitebeard" and served difficulty is the rewrite's
    High Diff. The stored row must carry the served values.
    """
    conn = _FakeConn()
    decision = _decision(predicted="whitebeard")
    decision["referee_structured"]["difficulty"] = "Mid Diff"
    rewritten = _draft_rs(predicted="whitebeard", difficulty="High Diff")
    rewritten["quick_verdict"] = VERDICT_SUMMARY
    out = await _run(conn, decision, rewritten)
    assert out["winner"] == "Whitebeard"
    assert out["difficulty"] == "High Diff"
    assert len(conn.rows) == 1
    assert conn.rows[0]["verdict_winner"] == "Whitebeard"
    assert conn.rows[0]["difficulty"] == "High Diff"


def test_reconstruct_guards_pre_fix_contradictory_row():
    """Cache-hit guard: a pre-fix row whose narration argues for the
    loser serves the verdict summary instead."""
    row = {
        "id": 405,
        "verdict_winner": "Whitebeard",
        "difficulty": "High Diff",
        "confidence": "high",
        "draft_json": {
            "referee_structured_draft": _draft_rs(),
            "analyst_breakdown": LOSER_NARRATION,
            "fight_verdict": {"winner": "b", "summary": VERDICT_SUMMARY},
            "diagnostics": {"engine_verdict": {"winner": "Whitebeard"}},
        },
        "rewritten_json": _draft_rs(),
    }
    # Row 405 was stored under the current prompt version; the guard is
    # version-independent, but keep the fixture honest.
    assert PROMPT_VERSION
    out = reconstruct_decision(_packet(), _smoke(), row)
    assert out["winner"] == "Whitebeard"
    assert out["summary"] == VERDICT_SUMMARY
    assert LOSER_NARRATION not in out["win_condition"]
