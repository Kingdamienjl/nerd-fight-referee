"""Mock-runner cache-path tests (2026-11-23 mockcache build).

The proactive broadcaster must serve cached pairs without touching
the LLM and store new pairs via the standard serving path (smoke ->
stomp prefilter -> cache-first judge). The judge and the rewrite are
always faked -- no test spends a real LLM call.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from battlebot.fight import cached_judge, mock_runner
from battlebot.fight.cached_judge import judge_fight_packet_cached, reconstruct_decision
from battlebot.fight.personality import details
from battlebot.fight.rewrite_prompt import PROMPT_VERSION
from battlebot.web.webhook import build_discord_webhook_payload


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


def _draft_rs(winner="Goku", difficulty="Low Diff"):
    return {
        "quick_verdict": "Goku wins the early exchanges.",
        "phase_1": "Goku lands the first clean hit. Vegeta answers with a fast strike.",
        "phase_2": "Goku keeps the pressure on. Vegeta cannot find an opening.",
        "phase_3": "Goku ends it with one clean shot. It is a spark against a campfire.",
        "difficulty": difficulty,
        "confidence": "high",
        "predicted_winner": winner,
    }


def _row(row_id=34, **over):
    base = {
        "id": row_id,
        "fighter_a": "mixed-crossover-icons-goku",
        "form_a": "base",
        "fighter_b": "anime-dragon-ball-vegeta",
        "form_b": "base",
        "prompt_version": PROMPT_VERSION,
        "profile_hash_a": "aaa",
        "profile_hash_b": "bbb",
        "verdict_winner": "Goku",
        "difficulty": "Low Diff",
        "confidence": "high",
        "draft_json": {
            "referee_structured_draft": _draft_rs(),
            "analyst_breakdown": "Goku outspeeds Vegeta.",
            "fight_verdict": {"winner": "Goku"},
            "diagnostics": {"engine_verdict": {"winner": "Goku", "loser": "Vegeta"}},
        },
        "rewritten_json": _draft_rs(),
        "hit_count": 0,
    }
    base.update(over)
    return base


def _cached_decision():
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
        "diagnostics": {"cache_hit": True, "cache_row_id": 34, "fallback": False},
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
        "public_summary": "Goku wins with no contest. Vegeta cannot hurt Goku.",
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


def _patch_run(monkeypatch, tmp_path, packet=None, cached=None, stomp=None):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.example/hook")
    monkeypatch.chdir(tmp_path)
    fake_cached = AsyncMock(return_value=_cached_decision() if cached is None else cached)
    fake_raw_judge = AsyncMock(return_value=_cached_decision())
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
            new=AsyncMock(return_value=_packet() if packet is None else packet),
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


async def test_run_serves_cached_pair_without_raw_judge(monkeypatch, tmp_path):
    fakes = _patch_run(monkeypatch, tmp_path)
    try:
        await mock_runner.run(SimpleNamespace(loop=False, interval=1800))
    finally:
        for p in fakes["patches"]:
            p.stop()
    assert fakes["cached"].await_count == 2
    for call in fakes["cached"].await_args_list:
        assert call.kwargs["judge_fn"] is fakes["raw_judge"]
    assert fakes["raw_judge"].await_count == 0
    assert fakes["dispatch"].await_count == 2
    assert fakes["payload"].call_count == 2
    reports = list((tmp_path / "data" / "mock_duels").glob("*.json"))
    assert len(reports) == 1
    import json

    saved = json.loads(reports[0].read_text())
    assert len(saved) == 2
    assert saved[0]["decision"]["diagnostics"]["cache_hit"] is True


async def test_run_uses_stomp_without_cached_judge(monkeypatch, tmp_path):
    stomp = _stomp_decision()
    fakes = _patch_run(monkeypatch, tmp_path, stomp=stomp)
    try:
        await mock_runner.run(SimpleNamespace(loop=False, interval=1800))
    finally:
        for p in fakes["patches"]:
            p.stop()
    assert fakes["cached"].await_count == 0
    assert fakes["raw_judge"].await_count == 0
    assert fakes["dispatch"].await_count == 2
    first_decision = fakes["payload"].call_args_list[0].args[0]
    assert first_decision["verdict_type"] == "stomp_tier_gap"


async def test_run_skips_packet_errors(monkeypatch, tmp_path):
    fakes = _patch_run(
        monkeypatch, tmp_path,
        packet={"errors": [{"contender": "a", "status": "not_found"}]},
    )
    try:
        await mock_runner.run(SimpleNamespace(loop=False, interval=1800))
    finally:
        for p in fakes["patches"]:
            p.stop()
    assert fakes["cached"].await_count == 0
    assert fakes["dispatch"].await_count == 0
    import json

    reports = list((tmp_path / "data" / "mock_duels").glob("*.json"))
    saved = json.loads(reports[0].read_text())
    assert saved[0]["profile_errors"]


def test_cache_hit_decision_flows_through_details_and_webhook():
    decision = reconstruct_decision(_packet(), _smoke(), _row())
    assert decision["diagnostics"]["cache_hit"] is True
    sections = details(decision, _packet())
    assert sections["phase_0"]
    assert sections["phase_1"]
    assert sections["phase_2"]
    assert "Goku wins the early exchanges." in sections["decisive"]
    decision["sections"] = sections
    payload = build_discord_webhook_payload(
        decision, contender_a_name="Goku", contender_b_name="Vegeta"
    )
    embed = payload["embeds"][0]
    assert "GOKU" in embed["title"] and "VEGETA" in embed["title"]
    assert "Goku" in str(embed["fields"])
    assert "Goku wins the early exchanges." in str(embed["fields"])


def test_stomp_decision_flows_through_details_and_webhook():
    decision = _stomp_decision()
    sections = details(decision, _packet())
    assert sections["phase_0"]
    assert sections["phase_1"]
    assert sections["phase_2"]
    decision["sections"] = sections
    payload = build_discord_webhook_payload(
        decision, contender_a_name="Goku", contender_b_name="Vegeta"
    )
    embed = payload["embeds"][0]
    assert "GOKU" in embed["title"]
    assert "Goku" in str(embed["fields"])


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


async def test_cached_wrapper_miss_judges_rewrites_and_stores(monkeypatch):
    conn = _FakeDBConn()
    draft = _draft_rs()
    live = {
        "referee_structured": draft,
        "analyst_breakdown": "Goku outspeeds Vegeta.",
        "fight_verdict": {"winner": "Goku"},
        "diagnostics": {"fallback": False},
    }
    rewritten = _draft_rs()
    fake_judge = AsyncMock(return_value=live)
    fake_rewrite = AsyncMock(return_value=(rewritten, {"model": "fake"}))
    with (
        patch.object(cached_judge, "connect_database", return_value=_FakeDBCM(conn)),
        patch.object(cached_judge, "rewrite_narration", new=fake_rewrite),
    ):
        out = await judge_fight_packet_cached(_packet(), _smoke(), judge_fn=fake_judge)
    assert fake_judge.await_count == 1
    assert fake_rewrite.await_count == 1
    assert out["narrative_phases"][0].startswith("Goku lands the first clean hit.")
    assert out["quick_verdict"] == "Goku wins the early exchanges."
    inserts = [e for e in conn.executes if e[0].strip().startswith("INSERT")]
    assert len(inserts) == 1
    assert inserts[0][11] == "Goku"
    assert inserts[0][12] == "Low Diff"


def _engine_verdict_decision():
    """Mock-shaped decision: cards nested at diagnostics.engine_verdict."""
    return {
        "winner": "Chaos Kin",
        "loser": "Leysritt",
        "confidence": "strong",
        "difficulty": "Low Diff",
        "quick_verdict": "Chaos Kin wins by striking first.",
        "summary": "Chaos Kin wins by striking first.",
        "winner_probability": 0.85,
        "loser_probability": 0.15,
        "diagnostics": {
            "cache_hit": False,
            "fallback": False,
            "engine_verdict": {
                "winner": "Chaos Kin",
                "loser": "Leysritt",
                "matchup_card": [
                    {
                        "name": "Leysritt",
                        "key_tools": [
                            "Superhuman Physical Characteristics and Adept using a Halberd",
                            "Reisenarm",
                        ],
                        "best_route": "Leysritt must force the fight into her most reliable opening.",
                        "risk": "No clean exploitable weakness supplied.",
                        "style": "packet-defined fighter",
                    },
                    {
                        "name": "Chaos Kin",
                        "key_tools": [
                            "Superhuman Physical Characteristics",
                            "Natural Weaponry",
                            "Additional Limbs",
                        ],
                        "best_route": "Chaos Kin wins by pairing mobility with finishing power.",
                        "risk": "No clean exploitable weakness supplied.",
                        "style": "cosmic/reality hax user",
                    },
                ],
            },
        },
    }


def test_webhook_decision_derives_cards_from_engine_verdict():
    decision = _engine_verdict_decision()
    enriched = mock_runner._webhook_decision(decision)
    assert enriched["fighter_cards"][0]["key_tools"][1] == "Reisenarm"
    assert enriched["fighter_cards"][1]["key_tools"][:2] == [
        "Superhuman Physical Characteristics",
        "Natural Weaponry",
    ]
    payload = build_discord_webhook_payload(
        enriched, contender_a_name="Leysritt", contender_b_name="Chaos Kin"
    )
    fields = str(payload["embeds"][0]["fields"])
    assert "Reisenarm" in fields
    assert "Natural Weaponry" in fields
    assert "Chaos Kin wins by pairing mobility with finishing power." in fields
    assert "Standard combat capabilities" not in fields
    assert "Presses combat advantages to control the pace." not in fields


def test_webhook_decision_without_cards_falls_back_safely():
    decision = _cached_decision()
    enriched = mock_runner._webhook_decision(decision)
    assert "fighter_cards" not in enriched
    payload = build_discord_webhook_payload(
        enriched, contender_a_name="Goku", contender_b_name="Vegeta"
    )
    fields = str(payload["embeds"][0]["fields"])
    assert "Standard combat capabilities" in fields


async def test_run_passes_fighter_cards_to_webhook(monkeypatch, tmp_path):
    cached = _cached_decision()
    cached["diagnostics"] = {
        "cache_hit": True,
        "cache_row_id": 34,
        "fallback": False,
        "engine_verdict": _engine_verdict_decision()["diagnostics"]["engine_verdict"],
    }
    fakes = _patch_run(monkeypatch, tmp_path, cached=cached)
    try:
        await mock_runner.run(SimpleNamespace(loop=False, interval=1800))
    finally:
        for p in fakes["patches"]:
            p.stop()
    assert fakes["payload"].call_count == 2
    first_decision = fakes["payload"].call_args_list[0].args[0]
    assert first_decision["fighter_cards"][1]["key_tools"][1] == "Natural Weaponry"
