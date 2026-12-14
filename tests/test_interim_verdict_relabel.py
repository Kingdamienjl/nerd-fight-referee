"""Interim quick-verdict relabel (Chris, Dec 14 2026).

On a fresh Discord /fight the bot posts a provisional Quick Verdict page
while the full breakdown generates. It must read as generating, never
"Unresolved". Completed decisions render exactly as before.
"""

import unittest

from battlebot.bot.commands.fight import fight_detail_payload


class InterimVerdictRelabelTests(unittest.TestCase):
    def test_interim_with_provisional_winner_reads_as_generating(self):
        payload = fight_detail_payload({"winner": "Thragg"}, interim=True)
        quick = payload["quick_verdict"]
        self.assertIn("**Provisional pick: Thragg**", quick)
        self.assertIn("**Difficulty: generating\u2026**", quick)
        self.assertIn("Full referee breakdown is generating", quick)
        self.assertNotIn("Unresolved", quick)
        self.assertNotIn("matchup-specific verdict is not available", quick)

    def test_interim_without_winner_reads_as_generating(self):
        payload = fight_detail_payload({}, interim=True)
        quick = payload["quick_verdict"]
        self.assertIn("**Provisional pick: generating\u2026**", quick)
        self.assertIn("**Difficulty: generating\u2026**", quick)
        self.assertNotIn("Unresolved", quick)

    def test_completed_decision_renders_unchanged(self):
        decision = {
            "winner": "Thragg",
            "difficulty": "Low Diff",
            "quick_verdict": "Thragg wins.",
        }
        payload = fight_detail_payload(decision)
        self.assertEqual(
            payload["quick_verdict"],
            "**Predicted winner: Thragg**\n**Difficulty: Low Diff**\n\nThragg wins.",
        )


if __name__ == "__main__":
    unittest.main()
