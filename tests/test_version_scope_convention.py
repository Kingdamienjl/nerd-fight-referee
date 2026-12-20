"""Version-scope primary-key convention (Chris, Dec 20 2026).

Route 2 from the stage-1 design: when Fix B's strict rule refuses because
the profile never recorded which form it is, attribute the first segment
of each piped stat axis to the profile, provenance-stamped
``version_scope_primary_convention_v1``. Variant generation inherits the
shared powers block per key, stamped ``shared_block_inherited_v1``.
Refusals (identity mismatch, unnamed key, empty first segment, already
evidence-scoped) are preserved.
"""

import copy
import unittest

from battlebot.harvest.version_scope import (
    scope_extracted_fields,
    shared_block_sections,
)
from battlebot.review.auto_repair import (
    VERSION_SCOPE_CLEAN_STATS_RULE_ID,
    VERSION_SCOPE_CONVENTION_RULE_ID,
    apply_version_scope_convention,
    apply_version_scope_default,
)


def _profile(**overrides):
    profile = {
        "name": "Sigma",
        "forms": [
            {"name": "Archie Comics", "source_field": "keys"},
        ],
        "power_scale": {
            "attack_potency": {"text": "Planet level | Star level | Solar System level"},
            "speed": {"text": "FTL | FTL+ | Massively FTL+"},
            "durability": {"text": "Planet level | Star level | Solar System level"},
        },
        "abilities": [{"name": "Flight"}],
    }
    profile.update(overrides)
    return profile


class ConventionScopingTests(unittest.TestCase):
    def test_first_segment_scoped_with_provenance(self):
        profile = _profile()
        # Fix B refuses: key "Archie Comics" is not among stat labels and
        # there are no labels to position against.
        fix_b = apply_version_scope_default(profile)
        self.assertFalse(fix_b["fired"])
        report = apply_version_scope_convention(profile)
        self.assertTrue(report["fired"])
        self.assertEqual(profile["power_scale"]["attack_potency"]["text"], "Planet level")
        self.assertEqual(profile["power_scale"]["speed"]["text"], "FTL")
        scope = profile["version_scope"]
        self.assertTrue(scope["evidence_scoped"])
        self.assertEqual(scope["scoped_by"], VERSION_SCOPE_CONVENTION_RULE_ID)
        self.assertEqual(scope["key_origin"], "convention_primary_segment")
        self.assertEqual(scope["scoped_key"], "Archie Comics")
        self.assertEqual(
            scope["axes"]["attack_potency"],
            {"method": "primary_segment_convention", "segments": 3},
        )
        self.assertEqual(scope["remaining_piped_axes"], [])

    def test_single_key_piped_stats_scoped(self):
        profile = _profile(
            forms=[{"name": "Base", "source_field": "keys"}],
            power_scale={
                "attack_potency": {"text": "City level | Mountain level"},
                "speed": {"text": "Supersonic"},
                "durability": {"text": "City level | Mountain level"},
            },
        )
        report = apply_version_scope_convention(profile)
        self.assertTrue(report["fired"])
        self.assertEqual(profile["power_scale"]["attack_potency"]["text"], "City level")
        self.assertTrue(profile["version_scope"]["evidence_scoped"])

    def test_clean_stats_multi_key_gets_stamp(self):
        profile = _profile(
            forms=[
                {"name": "KHI", "source_field": "keys"},
                {"name": "KHII", "source_field": "keys"},
            ],
            power_scale={
                "attack_potency": {"text": "Planet level"},
                "speed": {"text": "FTL"},
                "durability": {"text": "Planet level"},
            },
        )
        report = apply_version_scope_convention(profile)
        self.assertTrue(report["fired"])
        scope = profile["version_scope"]
        self.assertTrue(scope["evidence_scoped"])
        self.assertEqual(scope["scoped_by"], VERSION_SCOPE_CLEAN_STATS_RULE_ID)
        self.assertEqual(scope["scoped_key"], "KHI")

    def test_clean_stats_without_abilities_not_stamped(self):
        profile = _profile(
            forms=[
                {"name": "KHI", "source_field": "keys"},
                {"name": "KHII", "source_field": "keys"},
            ],
            power_scale={
                "attack_potency": {"text": "Planet level"},
                "speed": {"text": "FTL"},
                "durability": {"text": "Planet level"},
            },
            abilities=[],
        )
        report = apply_version_scope_convention(profile)
        self.assertFalse(report["fired"])
        self.assertNotIn("version_scope", profile)


class ConventionRefusalTests(unittest.TestCase):
    def test_identity_mismatch_refuses(self):
        profile = _profile(
            generation={"ineligible_reasons": ["source_identity_mismatch"]}
        )
        before = copy.deepcopy(profile)
        report = apply_version_scope_convention(profile)
        self.assertFalse(report["fired"])
        self.assertIn("identity_mismatch", report["refused"])
        self.assertEqual(profile, before)

    def test_no_key_no_labels_refuses(self):
        profile = _profile(forms=[])
        before = copy.deepcopy(profile)
        report = apply_version_scope_convention(profile)
        self.assertFalse(report["fired"])
        self.assertIn("no_scope_key", report["refused"])
        self.assertEqual(profile, before)

    def test_empty_first_segment_refused_per_axis(self):
        profile = _profile(
            power_scale={
                "attack_potency": {"text": " | Star level"},
                "speed": {"text": "FTL | FTL+"},
                "durability": {"text": "Planet level | Star level"},
            }
        )
        report = apply_version_scope_convention(profile)
        self.assertIn("attack_potency", report["refused"])
        self.assertEqual(
            profile["power_scale"]["attack_potency"]["text"], " | Star level"
        )
        self.assertFalse(profile["version_scope"]["evidence_scoped"])
        self.assertEqual(
            profile["version_scope"]["remaining_piped_axes"], ["attack_potency"]
        )

    def test_already_evidence_scoped_unchanged(self):
        profile = _profile(
            version_scope={
                "evidence_scoped": True,
                "scoped_key": "Sigma-1",
                "scoped_by": "repair_rule:version_scope_default_v1",
            }
        )
        before = copy.deepcopy(profile)
        report = apply_version_scope_convention(profile)
        self.assertFalse(report["fired"])
        self.assertEqual(profile, before)

    def test_fix_b_scoped_profile_unchanged_by_convention(self):
        profile = _profile(
            forms=[
                {"name": "Base", "source_field": "keys"},
                {"name": "Final", "source_field": "keys"},
            ],
            variant={"source_key": "Final"},
            power_scale={
                "attack_potency": {"text": "City level | Planet level"},
                "speed": {"text": "Supersonic | FTL"},
                "durability": {"text": "City level | Planet level"},
            },
        )
        fix_b = apply_version_scope_default(profile)
        self.assertTrue(fix_b["fired"])
        self.assertEqual(profile["power_scale"]["attack_potency"]["text"], "Planet level")
        before = copy.deepcopy(profile)
        report = apply_version_scope_convention(profile)
        self.assertFalse(report["fired"])
        self.assertEqual(profile, before)


def _fields(**overrides):
    fields = {
        "keys": "Base | Final",
        "origin": "Example",
        "tier": "8-A | 5-B",
        "attack_potency": "City level | Planet level",
        "speed": "Supersonic | FTL",
        "durability": "City level | Planet level",
        "powers_and_abilities": "Flight, Energy Projection, Regeneration",
        "standard_equipment": "Sword",
        "weaknesses": "None notable",
    }
    fields.update(overrides)
    return fields


class VariantInheritanceTests(unittest.TestCase):
    def test_shared_block_refused_without_convention(self):
        self.assertIsNone(scope_extracted_fields(_fields(), "Final"))

    def test_shared_powers_inherited_with_convention(self):
        scoped = scope_extracted_fields(
            _fields(), "Final", inherit_shared_block=True
        )
        self.assertIsNotNone(scoped)
        self.assertEqual(scoped["keys"], "Final")
        self.assertEqual(scoped["attack_potency"], "Planet level")
        self.assertEqual(
            scoped["powers_and_abilities"],
            "Flight, Energy Projection, Regeneration",
        )
        self.assertEqual(
            shared_block_sections(_fields(), "Final"),
            ["powers_and_abilities", "standard_equipment", "weaknesses"],
        )

    def test_labelled_section_not_reported_as_inherited(self):
        fields = _fields(
            powers_and_abilities="Base = Flight | Final = Flight, Regeneration"
        )
        scoped = scope_extracted_fields(fields, "Final", inherit_shared_block=True)
        self.assertEqual(scoped["powers_and_abilities"], "Flight, Regeneration")
        self.assertNotIn("powers_and_abilities", shared_block_sections(fields, "Final"))

    def test_stat_count_mismatch_still_refuses(self):
        fields = _fields(attack_potency="City level")
        self.assertIsNone(
            scope_extracted_fields(fields, "Final", inherit_shared_block=True)
        )


if __name__ == "__main__":
    unittest.main()
