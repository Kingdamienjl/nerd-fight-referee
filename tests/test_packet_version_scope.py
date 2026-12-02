"""Regression tests: compact_profile must carry version_scope from the
review mirror, not only from the top level.

sanitize_generated_profile pops top-level version_scope off a generated
profile (CharacterProfile extra="forbid" does not declare it) and mirrors
it under review.version_scope. readiness._evidence_scoped and
scope_key_for_contender already honor both locations; compact_profile
read only the top level, so every fight packet carried version_scope {}
and the scope-aware difficulty path never fired. See row-4 fix,
2026-12-02.
"""

import unittest

from battlebot.profiles.fight_packet import compact_profile


def _row(*, version_scope=None, review_scope=None):
    profile_json = {
        "power_scale": {
            "tier": {"text": "5-B"},
            "attack_potency": {"text": "Planet level"},
            "speed": {"text": "Relativistic"},
            "durability": {"text": "Planet level"},
            "range": {"text": "Planetary"},
            "stamina": {"text": "High"},
            "intelligence": {"text": "Genius"},
        },
        "abilities": [],
        "equipment": [],
        "weaknesses": [],
        "sources": [],
        "variant": {},
    }
    if version_scope is not None:
        profile_json["version_scope"] = version_scope
    if review_scope is not None:
        profile_json["review"] = {"version_scope": review_scope}
    return {
        "character_id": "test-fighter",
        "canonical_name": "Test Fighter",
        "franchise": "Test",
        "category": "test",
        "profile_id": "test-fighter",
        "profile_hash": "0" * 64,
        "profile_type": "auto_evidence_profile",
        "profile_json": profile_json,
    }


class PacketVersionScopeTests(unittest.TestCase):
    def test_compact_profile_carries_review_version_scope(self):
        row = _row(
            review_scope={
                "evidence_scoped": True,
                "scoped_key": "Pre-Serenity Base",
                "scoped_by": "repair_rule:version_scope_default_v1",
            }
        )
        packet = compact_profile(row)
        self.assertEqual(packet["version_scope"].get("scoped_key"), "Pre-Serenity Base")
        self.assertTrue(packet["version_scope"].get("evidence_scoped"))

    def test_compact_profile_prefers_top_level_version_scope(self):
        row = _row(
            version_scope={"scoped_key": "Top Key", "evidence_scoped": True},
            review_scope={"scoped_key": "Review Key", "evidence_scoped": True},
        )
        packet = compact_profile(row)
        self.assertEqual(packet["version_scope"].get("scoped_key"), "Top Key")

    def test_compact_profile_version_scope_empty_when_absent(self):
        row = _row()
        packet = compact_profile(row)
        self.assertEqual(packet["version_scope"], {})


if __name__ == "__main__":
    unittest.main()
