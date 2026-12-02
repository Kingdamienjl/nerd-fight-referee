"""A-only difficulty selector (2026-12-02 stamp): deterministic-on-scoped-
inputs is the production difficulty; the schema judge still decides the
winner but its difficulty field never pins the narration or the guard.

The selector is a DEDICATED env var, BATTLEBOT_DIFFICULTY_MODE=a_only —
it does NOT reuse BATTLEBOT_SCHEMA_JUDGE_ENABLED, which would also kill
the schema winner verdict.

Fixtures (RYU/KEN packet, smoke, verdict, raw text) are imported from
test_difficulty_redesign — the verbatim live-data fixtures — so the
A-only acceptance values (Ryu vs Ken -> Mid) are asserted on the same
inputs the B build proved.
"""

import asyncio
import json
import os
import unittest
from unittest.mock import patch

from battlebot.fight import llm_judge
from battlebot.fight.llm_judge import (
    deterministic_difficulty,
    difficulty_a_only_enabled,
    fallback_decision,
    judge_fight_packet,
    llm_explained_decision,
)
from tests.test_difficulty_redesign import (
    KEN,
    RYU,
    _packet,
    _raw_with_difficulty,
    _smoke,
    _verdict,
)

A_ONLY_ENV = {"BATTLEBOT_DIFFICULTY_MODE": "a_only"}


def _a_only_env(**extra):
    env = dict(A_ONLY_ENV)
    env["BATTLEBOT_LLM_ENABLED"] = "true"
    env["BATTLEBOT_JUDGE_TOTAL_TIMEOUT_SECONDS"] = "60"
    env.update(extra)
    return env


class SelectorTests(unittest.TestCase):
    def test_helper_reads_env_mapping(self):
        self.assertTrue(difficulty_a_only_enabled({"BATTLEBOT_DIFFICULTY_MODE": "a_only"}))
        self.assertTrue(difficulty_a_only_enabled({"BATTLEBOT_DIFFICULTY_MODE": "a-only"}))
        self.assertTrue(difficulty_a_only_enabled({"BATTLEBOT_DIFFICULTY_MODE": "deterministic"}))
        self.assertTrue(difficulty_a_only_enabled({"BATTLEBOT_DIFFICULTY_MODE": " A_ONLY "}))
        self.assertFalse(difficulty_a_only_enabled({}))
        self.assertFalse(difficulty_a_only_enabled({"BATTLEBOT_DIFFICULTY_MODE": ""}))
        self.assertFalse(difficulty_a_only_enabled({"BATTLEBOT_DIFFICULTY_MODE": "judge"}))
        self.assertFalse(difficulty_a_only_enabled({"BATTLEBOT_DIFFICULTY_MODE": "b"}))
        # The schema-judge flag is a different selector: disabling the
        # schema judge must NOT turn A-only on.
        self.assertFalse(
            difficulty_a_only_enabled({"BATTLEBOT_SCHEMA_JUDGE_ENABLED": "false"})
        )

    def test_helper_reads_os_environ_when_no_mapping(self):
        with patch.dict(os.environ, {"BATTLEBOT_DIFFICULTY_MODE": "a_only"}, clear=False):
            self.assertTrue(difficulty_a_only_enabled())
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(difficulty_a_only_enabled())
        # An explicit env mapping beats os.environ either way.
        with patch.dict(os.environ, {"BATTLEBOT_DIFFICULTY_MODE": "a_only"}, clear=False):
            self.assertFalse(difficulty_a_only_enabled({}))


class GuardAOnlyTests(unittest.TestCase):
    def test_wild_disagreement_resolves_to_det_not_judge(self):
        packet = _packet(RYU, KEN)
        # det is Neg (prob 0.95); judge says Low, voice model says Extreme.
        # Wild (Neg vs Extreme) -> the DET pin wins under A-only, not the judge.
        smoke = _smoke(packet, "Ryu (Street Fighter)", 0.95)
        self.assertEqual(deterministic_difficulty(smoke), "Neg/No Diff")
        decision = llm_explained_decision(
            smoke,
            _raw_with_difficulty("Ryu (Street Fighter)", "Extreme Diff"),
            packet=packet,
            schema_verdict=_verdict("Low Diff"),
            env=_a_only_env(),
        )
        self.assertEqual(decision["difficulty"], "Neg/No Diff")
        self.assertEqual(decision["diagnostics"]["difficulty_source"], "a_only")

    def test_same_inputs_without_a_only_resolve_to_judge(self):
        # Contrast case: the selector off, the B behaviour stands — the
        # same wild pair resolves to the judge's Low, not det Neg.
        packet = _packet(RYU, KEN)
        smoke = _smoke(packet, "Ryu (Street Fighter)", 0.95)
        decision = llm_explained_decision(
            smoke,
            _raw_with_difficulty("Ryu (Street Fighter)", "Extreme Diff"),
            packet=packet,
            schema_verdict=_verdict("Low Diff"),
            env={"BATTLEBOT_LLM_ENABLED": "true"},
        )
        self.assertEqual(decision["difficulty"], "Low Diff")
        self.assertEqual(decision["diagnostics"]["difficulty_source"], "judge")

    def test_no_schema_verdict_under_a_only_still_det(self):
        packet = _packet(RYU, KEN)
        smoke = _smoke(packet, "Ryu (Street Fighter)", 0.95)
        decision = llm_explained_decision(
            smoke,
            _raw_with_difficulty("Ryu (Street Fighter)", "Extreme Diff"),
            packet=packet,
            env=_a_only_env(),
        )
        self.assertEqual(decision["difficulty"], "Neg/No Diff")
        self.assertEqual(decision["diagnostics"]["difficulty_source"], "a_only")

    def test_guard_shape_unchanged_under_a_only(self):
        # A-only changes the PIN, not the guard: a non-wild disagreement
        # (det Mid vs voice High) still lets the voice model's label
        # stand — the guard only overrides wild disagreement.
        packet = _packet(RYU, KEN)
        smoke = _smoke(packet, "Ryu (Street Fighter)", 0.70)
        decision = llm_explained_decision(
            smoke,
            _raw_with_difficulty("Ryu (Street Fighter)", "High Diff"),
            packet=packet,
            schema_verdict=_verdict("Low Diff"),
            env=_a_only_env(),
        )
        self.assertEqual(decision["difficulty"], "High Diff")
        self.assertEqual(decision["diagnostics"]["difficulty_source"], "a_only")


class FallbackAOnlyTests(unittest.TestCase):
    def test_fallback_marks_a_only_and_serves_det(self):
        packet = _packet(RYU, KEN)
        smoke = _smoke(packet, "Ryu (Street Fighter)", 0.70)
        decision = fallback_decision(smoke, "test_reason", "test detail", env=_a_only_env())
        self.assertEqual(decision["difficulty"], "Mid Diff")
        self.assertEqual(decision["diagnostics"]["difficulty_source"], "a_only")
        self.assertTrue(decision["diagnostics"]["fallback"])

    def test_fallback_under_a_only_ignores_preset_smoke_difficulty(self):
        # The B-path exception preset must not leak through: under A-only
        # the deterministic label is the production difficulty, always.
        packet = _packet(RYU, KEN)
        smoke = _smoke(packet, "Ryu (Street Fighter)", 0.70)
        smoke["difficulty"] = "High Diff"
        decision = fallback_decision(smoke, "test_reason", "test detail", env=_a_only_env())
        self.assertEqual(decision["difficulty"], "Mid Diff")
        self.assertEqual(decision["diagnostics"]["difficulty_source"], "a_only")


class InnerPipelineAOnlyTests(unittest.TestCase):
    """End-to-end through judge_fight_packet with a fake module-level
    call_ollama. Smoke prob 0.95 makes the deterministic label Neg; the
    schema verdict says Low (B run) or High (A-only run), the voice model
    says Extreme. Under A-only the served difficulty is the det Neg and
    the stage-2 prompt pins Neg; with the selector off the served
    difficulty is the judge's Low."""

    def _fake_call_ollama(self, calls, verdict_difficulty, voice_difficulty):
        async def fake(messages, model=None, env=None, format_json=False, json_schema=None, **kw):
            if json_schema is not None:
                calls.append("verdict")
                return json.dumps({
                    "reasoning": "Ryu holds the edge on the cited evidence.",
                    "rubric": {"feat_quality": 3, "stat_differential": 3, "hax_counterplay": 3,
                               "win_condition_count": 3, "speed_advantage": 3},
                    "winner": "a",
                    "confidence": 0.8,
                    "summary": "Ryu takes it.",
                    "difficulty": verdict_difficulty,
                })
            if format_json:
                calls.append("voice")
                return json.dumps({
                    "predicted_winner": "Ryu (Street Fighter)",
                    "quick_verdict": "Ryu takes the fight on cleaner fundamentals.",
                    "phase_1": "Ryu opens with measured strikes. Ken answers in kind.",
                    "phase_2": "Ryu presses with fireballs. Ken closes the distance.",
                    "phase_3": "Ken commits to a final rush. Ryu lands the deciding blow.",
                    "difficulty": voice_difficulty,
                    "confidence": "high",
                })
            calls.append("analyst")
            return "Analyst breakdown text. Ryu holds the edge on fundamentals."
        return fake

    def _run(self, env, prob, verdict_difficulty, voice_difficulty):
        packet = _packet(RYU, KEN)
        smoke = _smoke(packet, "Ryu (Street Fighter)", prob)
        smoke["presentation_packet"] = packet
        calls = []
        fake = self._fake_call_ollama(calls, verdict_difficulty, voice_difficulty)
        captured = {}

        orig_stage2 = llm_judge.build_referee_stage2_prompt

        def spy_stage2(*args, **kwargs):
            messages = orig_stage2(*args, **kwargs)
            captured["messages"] = messages
            return messages

        with patch.object(llm_judge, "call_ollama", fake), patch.object(
            llm_judge, "build_referee_stage2_prompt", spy_stage2
        ):
            decision = asyncio.run(judge_fight_packet(packet, smoke, env=env))
        return decision, calls, captured

    def test_inner_a_only_serves_det_and_pins_stage2_to_det(self):
        decision, calls, captured = self._run(_a_only_env(), 0.95, "High Diff", "Extreme Diff")
        self.assertEqual(calls, ["analyst", "verdict", "voice"])
        # The judge's difficulty is recorded verbatim in fight_verdict
        # (provenance) but is NOT the served difficulty.
        self.assertEqual(decision["fight_verdict"]["difficulty"], "High Diff")
        self.assertEqual(decision["difficulty"], "Neg/No Diff")
        self.assertEqual(decision["diagnostics"]["difficulty_source"], "a_only")
        # The stage-2 prompt the voice model saw pins det, not the judge.
        stage2_user = captured["messages"][1]["content"]
        self.assertIn("difficulty: exactly 'Neg/No Diff'", stage2_user)
        self.assertNotIn("difficulty: exactly 'High Diff'", stage2_user)
        self.assertIn("deterministic powerscaling engine calculated", stage2_user)

    def test_inner_without_a_only_serves_judge_difficulty(self):
        decision, calls, captured = self._run(
            {"BATTLEBOT_LLM_ENABLED": "true", "BATTLEBOT_JUDGE_TOTAL_TIMEOUT_SECONDS": "60"},
            0.95, "Low Diff", "Extreme Diff",
        )
        self.assertEqual(calls, ["analyst", "verdict", "voice"])
        self.assertEqual(decision["difficulty"], "Low Diff")
        self.assertEqual(decision["diagnostics"]["difficulty_source"], "judge")
        stage2_user = captured["messages"][1]["content"]
        self.assertIn("difficulty: exactly 'Low Diff'", stage2_user)


if __name__ == "__main__":
    unittest.main()
