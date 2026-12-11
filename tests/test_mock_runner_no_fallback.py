"""Mock runner must never publish a fallback verdict (2026-12-11).

A deterministic fallback fight is not a real fight: when the LLM path
fails, the runner still records the canary signal in its report file
but must not dispatch it to Discord. Stomps (deterministic by design,
diagnostics.fallback False) and real LLM decisions keep dispatching.
The cache path already refuses fallback rows (judge_fight_packet_cached
returns them before the store); the test below pins that too.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from battlebot.fight import cached_judge, mock_runner
from battlebot.fight.cached_judge import judge_fight_packet_cached


def _contender(name, char_id, h):
    return {
        "canonical_name": name,
        "character_id": char_id,
        "profile_id": char_id,
        "profile_hash": h,
        "variant": {"default_variant": True, "variant_name": "base"},
        "power_scale": {
            "attack_potency": "Large Building level+",
            "speed": "Hypersonic",
            "durability": "Large Building level+",
            "range": "Standard melee range",
            "stamina": "Superhuman",
            "intelligence": "Average",
        },
        "power_scale_source_ids": {},
        "claims": [],
        "equipment": [],
        "abilities": [{"name": "Flight"}],
    }


def _packet():
    return {
        "contender_a": _contender("Goku", "mixed-crossover-icons-goku", "aaa"),
        "contender_b": _contender("Vegeta", "anime-dragon-ball-vegeta", "bbb"),
        "profile_hashes": ["aaa", "bbb"],
    }


def _smoke():
    return {
        "label": "Nerd Fight Referee Decision",
        "winner": "Goku",
        "loser": "Vegeta",
        "confidence": "high",
        "winner_probability": 0.85,
        "loser_probability": 0.15,
        "difficulty": "Low Diff",
        "matchup_card": [
            {"name": "Goku", "key_tools": ["Flight"], "best_route": "r", "risk": "x", "style": "s"},
            {"name": "Vegeta", "key_tools": ["Flight"], "best_route": "r", "risk": "x", "style": "s"},
        ],
    }


def _fallback_decision():
    """Fabricated deterministic fallback: LLM timed out, no real verdict."""
    return {
        "winner": "Goku",
        "loser": "Vegeta",
        "confidence": "needs_judge_review",
        "difficulty": "Low Diff",
        "quick_verdict": "Goku wins the early exchanges.",
        "summary": "LLM judge unavailable; using deterministic fallback.",
        "narrative_phases": ["Goku leads on speed.", "Vegeta cannot close.", "Goku takes it."],
        "winner_probability": 0.85,
        "loser_probability": 0.15,
        "diagnostics": {
            "fallback": True,
            "fallback_reason": "timeout",
            "fallback_detail": "LLM judge exceeded the total wait budget; using deterministic explanation.",
            "difficulty_source": "a_only",
        },
    }


def _live_decision():
    """Fabricated real LLM verdict: analyst + verdict served."""
    return {
        "winner": "Goku",
        "loser": "Vegeta",
        "confidence": "high",
        "difficulty": "Low Diff",
        "quick_verdict": "Goku wins the early exchanges.",
        "summary": "Goku wins the early exchanges.",
        "narrative_phases": [
            "Goku lands the first clean hit.",
            "Goku keeps the pressure on.",
            "Goku ends it with one clean shot.",
        ],
        "winner_probability": 0.85,
        "loser_probability": 0.15,
        "diagnostics": {"fallback": False, "fallback_reason": "llm_explanation"},
    }


def _stomp_decision():
    return {
        "title": "Nerd Fight Referee Decision",
        "winner": "Goku",
        "loser": "Vegeta",
        "verdict_type": "stomp_tier_gap",
        "verdict_label": "Stomp",
        "confidence": "High",
        "summary": "Vegeta cannot hurt Goku. Goku only needs one clean hit to end it.",
        "quick_verdict": "Goku wins with no contest. Vegeta cannot hurt Goku.",
        "win_condition": "Vegeta cannot hurt Goku.",
        "difficulty": "Neg/No Diff",
        "narrative_phases": [],
        "winner_probability": 0.95,
        "loser_probability": 0.05,
        "matchup_card": [
            {"name": "Goku", "key_tools": ["Flight"], "best_route": "r", "risk": "x", "style": "s"},
            {"name": "Vegeta", "key_tools": ["Flight"], "best_route": "r", "risk": "x", "style": "s"},
        ],
        "presentation_packet": _packet(),
        "diagnostics": {"fallback": False, "pipeline": "tier_prefilter"},
    }


class _FakeConn:
    """Minimal async CM yielding a dummy connection for run()."""

    def __init__(self):
        self.connection = MagicMock()
        self.connection.fetch = AsyncMock(return_value=[])

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, *exc):
        return False


def _patch_run(monkeypatch, tmp_path, cached=None, stomp=None):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.example/hook")
    monkeypatch.chdir(tmp_path)
    fake_cached = AsyncMock(return_value=_live_decision() if cached is None else cached)
    fake_raw_judge = AsyncMock(return_value=_live_decision())
    fake_details = MagicMock(
        return_value={
            "phase_0": "p0",
            "phase_1": "p1",
            "phase_2": "p2",
            "decisive": "d",
            "stats": "s",
            "equipment": "e",
        }
    )
    fake_payload = MagicMock(return_value={"content": "x"})
    fake_dispatch = AsyncMock(return_value={"ok": True, "status_code": 204})
    patches = [
        patch.object(mock_runner, "connect_database", return_value=_FakeConn()),
        patch.object(
            mock_runner, "build_fight_packet",
            new=AsyncMock(return_value=_packet()),
        ),
        patch.object(mock_runner, "smoke_judge_packet", return_value=_smoke()),
        patch.object(mock_runner, "maybe_stomp_decision", return_value=stomp),
        patch.object(mock_runner, "judge_fight_packet_cached", new=fake_cached),
        patch.object(mock_runner, "judge_fight_packet", new=fake_raw_judge),
        patch.object(mock_runner, "details", new=fake_details),
        patch.object(mock_runner, "build_discord_webhook_payload", new=fake_payload),
        patch.object(mock_runner, "dispatch_discord_webhook", new=fake_dispatch),
    ]
    for p in patches:
        p.start()
    return {
        "cached": fake_cached,
        "raw_judge": fake_raw_judge,
        "details": fake_details,
        "payload": fake_payload,
        "dispatch": fake_dispatch,
        "patches": patches,
    }


def test_is_fallback_decision_only_true_for_real_fallbacks():
    assert mock_runner._is_fallback_decision(_fallback_decision()) is True
    assert mock_runner._is_fallback_decision(_live_decision()) is False
    assert mock_runner._is_fallback_decision(_stomp_decision()) is False
    assert mock_runner._is_fallback_decision({"diagnostics": {"fallback": False, "fallback_reason": "cache_hit"}}) is False
    assert mock_runner._is_fallback_decision({}) is False
    assert mock_runner._is_fallback_decision({"diagnostics": None}) is False


async def test_run_skips_dispatch_for_fallback_decision(monkeypatch, tmp_path):
    fakes = _patch_run(monkeypatch, tmp_path, cached=_fallback_decision())
    try:
        await mock_runner.run(SimpleNamespace(loop=False, interval=1800))
    finally:
        for p in fakes["patches"]:
            p.stop()
    assert fakes["cached"].await_count == 2
    assert fakes["dispatch"].await_count == 0
    assert fakes["payload"].call_count == 0
    reports = list((tmp_path / "data" / "mock_duels").glob("*.json"))
    assert len(reports) == 1
    saved = json.loads(reports[0].read_text())
    assert len(saved) == 2
    assert saved[0]["decision"]["diagnostics"]["fallback"] is True
    assert saved[0]["decision"]["diagnostics"]["fallback_reason"] == "timeout"


async def test_run_dispatches_live_llm_decision(monkeypatch, tmp_path):
    fakes = _patch_run(monkeypatch, tmp_path, cached=_live_decision())
    try:
        await mock_runner.run(SimpleNamespace(loop=False, interval=1800))
    finally:
        for p in fakes["patches"]:
            p.stop()
    assert fakes["cached"].await_count == 2
    assert fakes["dispatch"].await_count == 2
    assert fakes["payload"].call_count == 2


async def test_run_still_dispatches_stomp(monkeypatch, tmp_path):
    fakes = _patch_run(monkeypatch, tmp_path, stomp=_stomp_decision())
    try:
        await mock_runner.run(SimpleNamespace(loop=False, interval=1800))
    finally:
        for p in fakes["patches"]:
            p.stop()
    assert fakes["cached"].await_count == 0
    assert fakes["dispatch"].await_count == 2
    first_decision = fakes["payload"].call_args_list[0].args[0]
    assert first_decision["verdict_type"] == "stomp_tier_gap"


class _FakeDBConn:
    def __init__(self):
        self.executes = []
        self.row = None

    async def fetchrow(self, *args):
        return self.row

    async def execute(self, *args):
        self.executes.append(args)
        return "INSERT 0 1"


class _FakeDBCM:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


async def test_cached_wrapper_never_stores_fallback(monkeypatch):
    conn = _FakeDBConn()
    draft = {
        "quick_verdict": "Goku wins the early exchanges.",
        "phase_1": "Goku lands the first clean hit. Vegeta answers with a fast strike.",
        "phase_2": "Goku keeps the pressure on. Vegeta cannot find an opening.",
        "phase_3": "Goku ends it with one clean shot. It is a spark against a campfire.",
        "difficulty": "Low Diff",
        "confidence": "high",
        "predicted_winner": "Goku",
    }
    fallback = {
        "referee_structured": draft,
        "analyst_breakdown": "",
        "fight_verdict": {"winner": "Goku"},
        "diagnostics": {"fallback": True, "fallback_reason": "timeout"},
    }
    fake_judge = AsyncMock(return_value=fallback)
    fake_rewrite = AsyncMock(return_value=(draft, {"model": "fake"}))
    with (
        patch.object(cached_judge, "connect_database", return_value=_FakeDBCM(conn)),
        patch.object(cached_judge, "rewrite_narration", new=fake_rewrite),
    ):
        out = await judge_fight_packet_cached(_packet(), _smoke(), judge_fn=fake_judge)
    assert fake_judge.await_count == 1
    assert fake_rewrite.await_count == 0
    assert out is fallback
    inserts = [e for e in conn.executes if e[0].strip().startswith("INSERT")]
    assert len(inserts) == 0
