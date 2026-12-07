"""Tests for the rewrite tier-word hard ban (tier-interaction fix).

Diagnosis (Dec 7, diag_tier.py, 2 fresh cloud-analyst runs for Ryu vs Ken):
- analyst (cloud 120B): 3-4 tier lines, all the verb "level".
- voice draft (hermes3:8b): 0-1 tier lines -- the voice model is NOT the
  leaker.
- Gemini rewrite attempt 1: 2 tier lines -> check_fail ["tier"] both runs.
  Run 1: "city block" (Gemini's OWN invention -- in neither the draft nor
  the breakdown) + "level". Run 2: "level" twice, both times in the analogy
  last sentences ("Ryu's warm-up counter can level an entire house").
- Root cause: the old rule 8 only banned "bare tier labels" and explicitly
  permitted keeping a tier label "with plain-words meaning in the same
  sentence" -- and the verb "level" is not a tier label at all, so Gemini
  never registered it as banned. The checker (TIER_PAT) bans both outright.
- Fix: rule 8 is now a hard ban (every tier word, anywhere in the output,
  including analogies) + PROMPT_VERSION bumped (69c03d76...). The bump
  invalidates the old cache rows by design (prompt_version is in the key).
"""

import ast
import hashlib
import json
import unittest
from pathlib import Path

from battlebot.fight.rewrite import rewrite_narration
from battlebot.fight.rewrite_check import check_rewrite
from battlebot.fight.rewrite_prompt import (
    PROMPT_VERSION,
    REWRITE_SYSTEM,
    build_rewrite_prompt,
)

MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "battlebot"
    / "fight"
    / "rewrite_prompt.py"
)

# Draft modeled on the real diag outputs: the voice draft is nearly clean
# (0-1 "level" lines); the breakdown carries the analyst's tier words.
DRAFT = {
    "predicted_winner": "Ryu",
    "quick_verdict": "Ryu wins by landing the harder blows.",
    "phase_1": "Ken opens fast. Ryu slips away. Ryu lands the cleaner hits.",
    "phase_2": "Ken presses. Ryu answers with counters. Ryu controls the pace.",
    "phase_3": "Ryu lands the finishing blow. Ken cannot survive it. Ryu wins.",
    "difficulty": "Mid Diff",
    "confidence": "high",
}

BREAKDOWN = (
    "1. STAT & SPEED TIER COMPARISON: Ryu moves at hypersonic speed. "
    "His Satsui no Hado strike can level a multi-story building. "
    "Ken's strongest strike can only level a small building.\n"
    "2. TOOL & ABILITY INTERACTIONS: Ryu's Hadoken outranges Ken's tools.\n"
    "3. DECISIVE WIN CONDITIONS: Ryu wins by landing a mountain-level strike."
)

# The exact sentences Gemini wrote in the diag runs (run 2 phase 1/3
# analogies + run 1 "city block").
BAD_RW = {
    "predicted_winner": "Ryu",
    "quick_verdict": "Ryu wins by landing the harder blows.",
    "phase_1": (
        "Ken opens fast. Ryu slips away. Ryu lands the cleaner hits. "
        "Ken's best rush can shatter a wooden door; "
        "Ryu's warm-up counter can level an entire house."
    ),
    "phase_2": "Ken presses. Ryu answers with counters. Ryu controls the pace.",
    "phase_3": (
        "Ryu lands the finishing blow. Ken cannot survive it. Ryu wins. "
        "His best punch hits like a wrecking ball through a city block."
    ),
    "difficulty": "Mid Diff",
    "confidence": "high",
}

# The same content with the tier words translated to plain words.
GOOD_RW = {
    "predicted_winner": "Ryu",
    "quick_verdict": "Ryu wins by landing the harder blows.",
    "phase_1": (
        "Ken opens fast. Ryu slips away. Ryu lands the cleaner hits. "
        "Ken's best rush can shatter a wooden door; "
        "Ryu's warm-up counter can flatten an entire house."
    ),
    "phase_2": "Ken presses. Ryu answers with counters. Ryu controls the pace.",
    "phase_3": (
        "Ryu lands the finishing blow. Ken cannot survive it. Ryu wins. "
        "His best punch hits like a wrecking ball through a house."
    ),
    "difficulty": "Mid Diff",
    "confidence": "high",
}


class PromptVersionTests(unittest.TestCase):
    def test_prompt_version_matches_source(self):
        # The module rule: PROMPT_VERSION must be md5(REWRITE_SYSTEM +
        # newline + source of build_rewrite_prompt). Any prompt edit
        # without a bump must fail this test.
        src = MODULE_PATH.read_text()
        tree = ast.parse(src)
        seg = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "build_rewrite_prompt":
                seg = ast.get_source_segment(src, node)
                break
        self.assertIsNotNone(seg)
        computed = hashlib.md5((REWRITE_SYSTEM + "\n" + seg).encode()).hexdigest()
        self.assertEqual(computed, PROMPT_VERSION)


class RewritePromptTierBanTests(unittest.TestCase):
    def test_prompt_carries_hard_tier_ban(self):
        messages, _winner, _difficulty, _confidence = build_rewrite_prompt(
            DRAFT, BREAKDOWN
        )
        user = "\n".join(m.get("content", "") for m in messages)
        self.assertIn("Remove EVERY tier word", user)
        self.assertIn("anywhere in your output", user)
        self.assertIn("NEVER write these words or phrases", user)
        self.assertIn("city block", user)
        self.assertIn('never "level"', user)
        self.assertIn("concrete objects only", user)
        # The old permission must be gone: keeping a tier label "with
        # plain-words meaning" is what Gemini did, and the checker failed it.
        self.assertNotIn("either drop the label or state what it means", user)


class RewriteCheckerTierTests(unittest.TestCase):
    def test_checker_flags_level_verb_and_city_block(self):
        fail, _flags, detail = check_rewrite(DRAFT, BAD_RW)
        self.assertIn("tier", fail)
        self.assertEqual(len(detail["tier"]), 2)

    def test_checker_passes_plain_words_rewrite(self):
        fail, flags, _detail = check_rewrite(DRAFT, GOOD_RW)
        self.assertEqual(fail, [])
        self.assertEqual(flags, [])


class RewriteTierRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_tier_failing_attempt_is_rejected_and_retried(self):
        calls = {"n": 0}

        async def fake_caller(messages, **kwargs):
            calls["n"] += 1
            return json.dumps(BAD_RW if calls["n"] == 1 else GOOD_RW)

        rewritten, info = await rewrite_narration(DRAFT, BREAKDOWN, caller=fake_caller)
        self.assertIsNotNone(rewritten)
        self.assertEqual(rewritten["phase_1"], GOOD_RW["phase_1"])
        self.assertEqual(calls["n"], 2)
        self.assertEqual(info["attempts"][0]["check_fail"], ["tier"])
        self.assertTrue(info["attempts"][1]["accepted"])
