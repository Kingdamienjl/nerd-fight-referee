"""Tests for the numbers guardrail + cloud (120B) analyst/verdict fallback.

Regression proof (required by the cloud-switch brief): the guardrail must
REJECT the saved Ryu analyst output from the 120B test (2 invented
numbers: "Ken reacts at roughly 860 m/s" and "nearly two million m/s when
channeling Satsui no Hado") and ACCEPT the other three saved outputs
(Goku-live, Namor, crossover). Saved data lives in
data/cloud-analyst-test/ (analyst_*.txt + packet_*.json).

GLM-5.3-Flash regression (2026-12-08 replacement test): all four saved
GLM analyst outputs in data/glm-flash-test/ must ACCEPT. They restate
packet probabilities as percentages/odds (70/30, 62 times in 100,
85 to 15); percent equivalence grounds those exact forms without
weakening the invented-value rejection above.
"""

import json
import unittest
from pathlib import Path

from battlebot.fight.llm_judge import (
    _run_analyst_with_fallback,
    build_analyst_prompt,
    request_fight_verdict,
)
from battlebot.fight.numbers_guard import (
    check_numbers,
    extract_numbers,
    ungrounded_numbers,
)
from battlebot.fight.smoke_judge import smoke_judge_packet

DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "cloud-analyst-test"
GLM_DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "glm-flash-test"

# (key, expected guardrail outcome, numbers that must be flagged if rejected)
REGRESSION_CASES = [
    ("ryu_vs_ken", False, [860.0, 2000000.0]),
    ("goku_vs_vegeta_live", True, []),
    ("namor_vs_black_panther", True, []),
    ("goku_vs_vegeta_crossover", True, []),
]


GLM_REGRESSION_CASES = [
    "ryu_vs_ken",
    "goku_vs_vegeta_live",
    "namor_vs_black_panther",
    "goku_vs_vegeta_crossover",
]


def _load_saved(key, data_dir=DATA_DIR):
    data = json.loads((data_dir / f"packet_{key}.json").read_text())
    text = (data_dir / f"analyst_{key}.txt").read_text()
    return data["packet"], data["smoke"], text


def _evidence(packet, smoke, messages):
    return [
        json.dumps(packet, default=str),
        json.dumps(smoke, default=str),
        *(m.get("content", "") for m in messages),
    ]


def contender(name, character_id, attack, speed, durability, abilities=None):
    return {
        "canonical_name": name,
        "character_id": character_id,
        "franchise": "Test",
        "category": "comic",
        "power_scale": {
            "attack_potency": attack,
            "speed": speed,
            "durability": durability,
            "range": "Extended melee",
        },
        "abilities": abilities or [],
        "equipment": [],
        "weaknesses": [],
    }


def packet():
    return {
        "errors": [],
        "contender_a": contender(
            "Batman",
            "batman",
            "Building level",
            "Peak Human",
            "Building level",
            abilities=[{"name": "Martial Arts", "description": "Close combat skill"}],
        ),
        "contender_b": contender(
            "Superman",
            "superman",
            "Solar System level",
            "Massively FTL+",
            "Solar System level",
            abilities=[{"name": "Flight", "description": "Can fly"}],
        ),
        "warnings": [],
    }


_VALID_VERDICT_JSON = json.dumps(
    {
        "reasoning": "A leads on every axis.",
        "rubric": {
            "feat_quality": 3,
            "stat_differential": 3,
            "hax_counterplay": 3,
            "win_condition_count": 3,
            "speed_advantage": 3,
        },
        "winner": "a",
        "confidence": 0.8,
        "summary": "A wins.",
        "difficulty": "Mid Diff",
    }
)


class NumbersGuardTests(unittest.TestCase):
    def test_extract_digit_tokens(self):
        self.assertEqual(extract_numbers("8660.25 m/s"), [8660.25])
        self.assertEqual(extract_numbers("Mach 8.23"), [8.23])
        self.assertEqual(extract_numbers("8640c"), [8640.0])
        self.assertEqual(extract_numbers("Kaioken-x4"), [4.0])

    def test_extract_thousands_grouping(self):
        self.assertEqual(extract_numbers("about 8 600 m/s"), [8600.0])
        self.assertEqual(extract_numbers("about 8,600 m/s"), [8600.0])
        self.assertEqual(extract_numbers("1,000,000 hits"), [1000000.0])

    def test_extract_multiplier_phrases(self):
        self.assertEqual(extract_numbers("nearly two million m/s"), [2000000.0])
        self.assertEqual(extract_numbers("4.2 million c"), [4200000.0])
        self.assertEqual(extract_numbers("a thousand cuts"), [1000.0])
        self.assertEqual(extract_numbers("twenty one thousand years"), [21000.0])

    def test_extract_ignores_bare_words(self):
        self.assertEqual(extract_numbers("tenfold"), [])
        self.assertEqual(extract_numbers("tens of meters"), [])
        self.assertEqual(extract_numbers("a single strike"), [])
        self.assertEqual(extract_numbers("several hundred meters"), [])

    def test_ungrounded_tolerance_rounding(self):
        # "about 8 600" for a packet literal of 8660.25 (0.7% off) is fine.
        self.assertEqual(
            ungrounded_numbers("about 8 600 m/s", ["speed 8660.25 m/s"]), []
        )
        # "860" is 90% off 8660.25 and is not.
        self.assertEqual(
            ungrounded_numbers("reacts at 860 m/s", ["speed 8660.25 m/s"]),
            [860.0],
        )

    def test_percent_equivalence_for_probabilities(self):
        evidence = [
            json.dumps(
                {
                    "winner_probability": 0.7,
                    "loser_probability": 0.3,
                    "overall_probability": {"winner": 0.85, "loser": 0.15},
                }
            )
        ]
        self.assertEqual(
            ungrounded_numbers("a 70/30 split, 85 to 15 at the top", evidence),
            [],
        )
        # Embedded assignment form (analyst prompt compact evidence).
        # The denominator is stated in the evidence, as in production.
        self.assertEqual(
            ungrounded_numbers(
                "wins 62 times in 100",
                ['"winner_probability": 0.62', "out of 100"],
            ),
            [],
        )

    def test_percent_equivalence_is_narrow(self):
        # An arbitrary packet decimal is not a probability: no percent form.
        self.assertEqual(
            ungrounded_numbers("a 70 percent edge", ['{"ratio": 0.7}']),
            [70.0],
        )
        # Percent equivalence is exact, not tolerance-based: 63 does not
        # ground against a 0.62 probability.
        self.assertEqual(
            ungrounded_numbers(
                "wins 63 times in 100",
                ['{"winner_probability": 0.62}', "out of 100"],
            ),
            [63.0],
        )
        # Invented feat values still reject even beside a probability.
        self.assertEqual(
            ungrounded_numbers(
                "reacts at 860 m/s in a 70/30 fight",
                ['{"winner_probability": 0.7, "loser_probability": 0.3}'],
            ),
            [860.0],
        )

    def test_check_numbers_ok_shape(self):
        result = check_numbers("speed 8.23", ["Mach 8.23"])
        self.assertEqual(
            result,
            {"ok": True, "ungrounded": [], "numbers_found": [8.23], "numbers_checked": 1},
        )


class SavedAnalystRegressionTests(unittest.TestCase):
    def test_saved_outputs_guardrail(self):
        self.assertTrue(DATA_DIR.is_dir(), f"missing test data dir: {DATA_DIR}")
        for key, should_pass, must_flag in REGRESSION_CASES:
            with self.subTest(key=key):
                saved_packet, smoke, text = _load_saved(key)
                messages = build_analyst_prompt(saved_packet, smoke)
                result = check_numbers(text, _evidence(saved_packet, smoke, messages))
                self.assertEqual(
                    result["ok"],
                    should_pass,
                    f"{key}: ungrounded={result['ungrounded']}",
                )
                for value in must_flag:
                    self.assertIn(value, result["ungrounded"], key)

    def test_saved_glm_outputs_guardrail(self):
        self.assertTrue(GLM_DATA_DIR.is_dir(), f"missing test data dir: {GLM_DATA_DIR}")
        for key in GLM_REGRESSION_CASES:
            with self.subTest(key=key):
                saved_packet, smoke, text = _load_saved(key, GLM_DATA_DIR)
                messages = build_analyst_prompt(saved_packet, smoke)
                result = check_numbers(text, _evidence(saved_packet, smoke, messages))
                self.assertTrue(
                    result["ok"],
                    f"{key}: ungrounded={result['ungrounded']}",
                )


class AnalystPromptTests(unittest.TestCase):
    def test_prompt_carries_zero_invented_numbers(self):
        pkt = packet()
        smoke = smoke_judge_packet(pkt)
        messages = build_analyst_prompt(pkt, smoke)
        # The briefing (with the ZERO INVENTED lines) is the user message,
        # not the system prompt — search every message.
        briefing = "\n".join(m.get("content", "") for m in messages)
        self.assertIn("ZERO INVENTED NUMBERS", briefing)
        self.assertIn("restated verbatim", briefing)
        self.assertIn("never derive ratios or multiples", briefing)
        self.assertIn("never convert units", briefing)
        self.assertIn("except restating stated probabilities", briefing)
        self.assertIn("never convert a qualitative tier into a number", briefing)

    def test_prompt_carries_zero_tier_words(self):
        # The rewrite's SB tier checker flags tier words in the rewritten
        # output; the analyst must not seed them (proven by the Dec 7
        # repro runs: cloud-analyst drafts failed the tier check 3/3).
        pkt = packet()
        smoke = smoke_judge_packet(pkt)
        messages = build_analyst_prompt(pkt, smoke)
        briefing = "\n".join(m.get("content", "") for m in messages)
        self.assertIn("ZERO TIER WORDS", briefing)
        self.assertIn("no 'level'", briefing)


class CloudFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_cloud_success_serves_cloud(self):
        async def fake(messages, *, model=None, env=None, request_info=None):
            if request_info is not None:
                request_info["model_group"] = "referee-cloud-judge"
                request_info["usage"] = {"prompt_tokens": 1000, "completion_tokens": 500}
            return "moves at 8660.25 m/s"

        result = await _run_analyst_with_fallback(
            fake,
            [{"role": "user", "content": "speed 8660.25 m/s"}],
            {"speed": "8660.25 m/s"},
            {},
            primary_model="referee-cloud-judge",
            fallback_model="qwen3:8b",
        )
        self.assertEqual(result["served_by"], "cloud")
        self.assertEqual(result["guardrail"], "pass")
        self.assertEqual(result["text"], "moves at 8660.25 m/s")
        self.assertGreater(result["cloud_cost_usd"], 0.0)

    async def test_cloud_guardrail_rejection_falls_back_to_local(self):
        async def fake(messages, *, model=None, env=None, request_info=None):
            if request_info is not None:
                request_info["model_group"] = (
                    "referee-cloud-judge" if model == "referee-cloud-judge" else "referee-analyst"
                )
            if model == "referee-cloud-judge":
                return "moves at 999999 m/s"
            return "moves at 8660.25 m/s"

        result = await _run_analyst_with_fallback(
            fake,
            [{"role": "user", "content": "speed 8660.25 m/s"}],
            {"speed": "8660.25 m/s"},
            {},
            primary_model="referee-cloud-judge",
            fallback_model="qwen3:8b",
        )
        self.assertEqual(result["served_by"], "local")
        self.assertEqual(result["guardrail"], "rejected")
        self.assertEqual(result["ungrounded"], [999999.0])
        self.assertEqual(result["text"], "moves at 8660.25 m/s")

    async def test_cloud_transport_error_falls_back_to_local(self):
        async def fake(messages, *, model=None, env=None, request_info=None):
            if model == "referee-cloud-judge":
                raise RuntimeError("together timeout")
            if request_info is not None:
                request_info["model_group"] = "referee-analyst"
            return "moves at 8660.25 m/s"

        result = await _run_analyst_with_fallback(
            fake,
            [{"role": "user", "content": "speed 8660.25 m/s"}],
            {"speed": "8660.25 m/s"},
            {},
            primary_model="referee-cloud-judge",
            fallback_model="qwen3:8b",
        )
        self.assertEqual(result["served_by"], "local")
        self.assertEqual(result["guardrail"], "not_applicable")
        self.assertEqual(result["text"], "moves at 8660.25 m/s")

    async def test_local_primary_error_still_raises(self):
        async def fake(messages, *, model=None, env=None, request_info=None):
            raise RuntimeError("ollama down")

        with self.assertRaises(RuntimeError):
            await _run_analyst_with_fallback(
                fake,
                [{"role": "user", "content": "speed 8660.25 m/s"}],
                {"speed": "8660.25 m/s"},
                {},
                primary_model="qwen3:8b",
                fallback_model="qwen3:8b",
            )

    async def test_verdict_falls_back_to_local_schema_judge(self):
        seen_models: list[str] = []

        async def fake(
            messages,
            *,
            model=None,
            env=None,
            json_schema=None,
            temperature=None,
            num_predict=None,
            num_ctx=None,
            timeout=None,
            request_info=None,
        ):
            seen_models.append(model)
            if model == "referee-cloud-judge":
                raise RuntimeError("together timeout")
            if request_info is not None:
                request_info["model_group"] = "referee-judge"
            return _VALID_VERDICT_JSON

        pkt = packet()
        smoke = smoke_judge_packet(pkt)
        verdict = await request_fight_verdict(
            pkt,
            smoke,
            analyst_breakdown="A is faster.",
            caller=fake,
            env={
                "LITELLM_BASE_URL": "http://litellm:4000",
                "REFEREE_VERDICT_MODEL": "referee-cloud-judge",
            },
        )
        self.assertIsNotNone(verdict)
        assert verdict is not None
        self.assertEqual(verdict.winner, "a")
        self.assertEqual(seen_models, ["referee-cloud-judge", "referee-judge"])

    async def test_verdict_primary_success_never_calls_fallback(self):
        seen_models: list[str] = []

        async def fake(
            messages,
            *,
            model=None,
            env=None,
            json_schema=None,
            temperature=None,
            num_predict=None,
            num_ctx=None,
            timeout=None,
            request_info=None,
        ):
            seen_models.append(model)
            if request_info is not None:
                request_info["model_group"] = "referee-cloud-judge"
            return _VALID_VERDICT_JSON

        pkt = packet()
        smoke = smoke_judge_packet(pkt)
        verdict = await request_fight_verdict(
            pkt,
            smoke,
            analyst_breakdown="A is faster.",
            caller=fake,
            env={
                "LITELLM_BASE_URL": "http://litellm:4000",
                "REFEREE_VERDICT_MODEL": "referee-cloud-judge",
            },
        )
        self.assertIsNotNone(verdict)
        self.assertEqual(seen_models, ["referee-cloud-judge"])


if __name__ == "__main__":
    unittest.main()
