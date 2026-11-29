"""Clean-harvesting regression tests (2026-11-29 harvest fix).

The three live VS Battles wikitexts that proved the mash mechanisms,
frozen in tests/fixtures/harvest/:
  - Kratos, revid 9741961 (215,678 chars): nested Border + <tabber> +
    #tag:tabber crashed _expand_tabber_mwparse (ValueError replacing an
    orphaned inner template); the unpacker fell back to regex and the
    P&A label went with it, so the field was a 120-char Border header
    and list_items yielded 0 abilities.
  - Spawn, revid 9711747 (45,605 chars): the Border wrapper was deleted
    whole, so the P&A field was the 18-char tab header
    'Pre-Metamorphosis=' and list_items yielded 1 stub item.
  - Vegeta (live page, 48,951 chars): Border/Content residue tripped
    the split_listish tabber guard, so list_items yielded 0 items.

Pre-fix: Kratos 0, Spawn 1 stub, Vegeta 0. Post-fix: Kratos 27,
Spawn 38, Vegeta 14 clean items.

Negative control: these tests FAIL on pre-fix code -- the three live
wikitext tests fail behaviorally (wrong counts/names) using only
pre-existing functions, and the helper/guard tests fail on the missing
new names/reasons. They PASS after the fix.
"""
import unittest
from pathlib import Path

from battlebot.harvest import auto_profile_harvester as _harv
from battlebot.harvest.auto_profile_harvester import (
    RosterRow,
    build_profile,
    extract_vsbattles_fields,
    list_items_from_text,
    split_listish,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "harvest"

# The 14 abilities the Nov 29 re-extraction curated from the June page
# (Kratos notes: Innate 4 + Dory first 10; the bare 'Superhuman Physical
# Characteristics' header was excluded as unrebuildable prose, but the
# fixed extractor keeps it as a real bullet -- see test_kratos below).
KRATOS_14 = [
    "Soul Magic",
    "Enhanced Senses and Time Manipulation",
    "Accelerated Development",
    "Attack Reflection",
    "Damage Boost",
    "Curse Manipulation and Necromancy",
    "Fire Manipulation",
    "Ice Manipulation",
    "Explosion Manipulation",
    "Spatial Manipulation",
    "Time Manipulation and Time Stop",
    "Poison Manipulation",
    "Electricity Manipulation and Forcefield Creation",
    "Petrification and Earth Manipulation",
]

# The 37 Pre-Metamorphosis tab names the Nov 29 re-extraction curated,
# as headers (the name before the first ' (' -- the extractor's rule).
# 'Intimidation' is asserted by prefix: the live wikitext glues its
# citation to the name ('IntimidationSpawn Vol 1 #15'), a source-text
# quirk the deterministic splitter does not strip.
SPAWN_37_HEADERS = [
    "Superhuman Physical Characteristics",
    "Genius Intelligence",
    "Acrobatics",
    "Martial Arts",
    "Weapon Mastery",
    "Immortality",
    "Rage Power",
    "Necroplasm Manipulation",
    "Chain Manipulation",
    "Durability Negation",
    "Flight",
    "Multiple Selves",
    "Enhanced Senses",
    "Memory Manipulation",
    "Biological Manipulation",
    "Illusion Creation",
    "Reality Warping",
    "Cloth Manipulation",
    "Density Manipulation",
    "Healing",
    "Instinctive Action",
    "Energy Manipulation and Projection",
    "Precognition",
    "Regeneration",
    "Teleportation",
    "Resurrection",
    "Matter Manipulation and Transmutation",
    "Transformation",
    "Intangibility",
    "Stealth Mastery",
    "Magic and Invisibility Negation",
    "Creation",
    "Explosion Manipulation",
    "Reactive Evolution",
    "Text Manipulation",
    "Power Bestowal",
]

# The 9 Saiyan Arc names the Nov 29 re-extraction curated.
VEGETA_9 = [
    "Superhuman Physical Characteristics",
    "Master Martial Artist",
    "Ki Manipulation",
    "Power Mimicry",
    "Rage Power",
    "Fire Manipulation",
    "Radiation Manipulation",
    "Telekinesis & Explosion Manipulation",
    "Accelerated Development",
]

_EMPTY_KWARGS = {
    "source_ids": [],
    "inherited_tags": [],
    "inherited_dependencies": [],
    "inherited_scope_limitations": [],
}


def _items_for(fixture_name):
    wikitext = (FIXTURES / fixture_name).read_text(encoding="utf-8")
    fields = extract_vsbattles_fields(wikitext)
    items = list_items_from_text(
        "powers_and_abilities",
        fields.get("powers_and_abilities"),
        **_EMPTY_KWARGS,
    )
    return items, fields


def _assert_no_debris(testcase, items):
    """No item name may be a tabber stub, a template fragment, a fused
    tail, or a 120-char truncation."""
    for item in items:
        name = item["name"]
        testcase.assertFalse(name.endswith("="), name)
        for token in ("{{", "}}", "Border", "tabber", "|-|"):
            testcase.assertNotIn(token, name, name)
        testcase.assertLess(len(name), 120, name)
        testcase.assertTrue(name and not name[0].islower(), name)


def _require_helper(testcase, name):
    """Fail cleanly (not ImportError) when the fix is absent."""
    testcase.assertTrue(
        hasattr(_harv, name), f"harvest fix missing: {_harv.__name__}.{name}"
    )
    return getattr(_harv, name)


class LiveWikitextRegressionTests(unittest.TestCase):
    def test_kratos_yields_clean_abilities(self):
        items, fields = _items_for("kratos.wikitext")
        names = [item["name"] for item in items]
        # The P&A field is real content now, not a 120-char Border header.
        self.assertGreater(len(fields.get("powers_and_abilities") or ""), 1000)
        for expected in KRATOS_14:
            self.assertIn(expected, names, expected)
        self.assertIn("Superhuman Physical Characteristics", names)
        _assert_no_debris(self, items)
        # Measured on the frozen fixture (revid 9741961): 27 items.
        # Composition: the 14 curated + the bare SPC header + 3 newer
        # live Dory items (Vibration, Air, Energy Projection) + Blessed
        # and Passive Fate Manipulation + Aspis Forcefield + 3 later-tab
        # repeats (Attack Reflection, Damage Boost, Explosion
        # Manipulation appear twice -- different tabs, different
        # descriptions; the extractor concatenates all tabs by design).
        # If this count moves, the composition above is what changed.
        self.assertEqual(len(items), 27)

    def test_spawn_yields_real_entries_not_tab_header(self):
        items, fields = _items_for("spawn.wikitext")
        names = [item["name"] for item in items]
        # The P&A field is no longer the 18-char 'Pre-Metamorphosis=' stub.
        self.assertGreater(len(fields.get("powers_and_abilities") or ""), 1000)
        self.assertNotEqual(fields.get("powers_and_abilities"), "Pre-Metamorphosis=")
        for expected in SPAWN_37_HEADERS:
            self.assertIn(expected, names, expected)
        # Intimidation carries its glued citation (see module docstring).
        self.assertTrue(
            any(name.startswith("Intimidation") for name in names),
            "Intimidation",
        )
        _assert_no_debris(self, items)
        # Measured on the frozen fixture: 38 items = the 37 Pre-tab
        # entries (Intimidation by prefix, above) + the resistance
        # clause kept whole as one piece ('Resistance to the following').
        self.assertEqual(len(items), 38)

    def test_vegeta_yields_real_entries_not_zero(self):
        items, fields = _items_for("vegeta.wikitext")
        names = [item["name"] for item in items]
        self.assertGreater(len(fields.get("powers_and_abilities") or ""), 1000)
        for expected in VEGETA_9:
            self.assertIn(expected, names, expected)
        _assert_no_debris(self, items)
        # Measured on the frozen fixture: 14 items = the 9 Saiyan Arc
        # entries + 5 later-arc tabs (Disease Manipulation, Cold &
        # Radiation, Transformation, Adaptation, Enhanced Accelerated
        # Development); the extractor concatenates all tabs by design.
        self.assertEqual(len(items), 14)


class TabberResidueTests(unittest.TestCase):
    def test_strip_tabber_residue(self):
        _strip_tabber_residue = _require_helper(self, "_strip_tabber_residue")
        text = (
            "<tabber>\n"
            "|-|Pre-Metamorphosis=\n"
            "-Powers and Abilities= <div class=\"scrollable\">\n"
            "Border|||Content= *Fire Manipulation\n"
            "|-| *Ice Manipulation\n"
            "</tabber>\n"
        )
        cleaned = _strip_tabber_residue(text)
        self.assertNotIn("<tabber>", cleaned)
        self.assertNotIn("Pre-Metamorphosis=", cleaned)
        self.assertNotIn("Powers and Abilities=", cleaned)
        self.assertNotIn("Border|||Content=", cleaned)
        self.assertIn("*Fire Manipulation", cleaned)
        self.assertIn("*Ice Manipulation", cleaned)

    def test_section_header_double_equals_is_not_a_tab_name(self):
        # Aladdin scaffolding: 'None Notable == Others == ...' is a
        # section header, not a tab name. The residue strip must keep
        # it, or the frag screens see 'unparseable_list' instead of
        # 'page_scaffolding' (test_recovery_guard Iteration3).
        _strip_tabber_residue = _require_helper(self, "_strip_tabber_residue")
        line = "None Notable == Others == Notable Victories: Notable Losses:"
        self.assertIn(line, _strip_tabber_residue(line))

    def test_split_bullets_folds_sub_bullets(self):
        _split_bullets = _require_helper(self, "_split_bullets")
        text = (
            "*Superhuman Physical Characteristics "
            "**Bodily Weaponry (Conventional; Via Saiyan Tail) "
            "**Enhanced Senses (Vision, Hearing)"
        )
        pieces = _split_bullets(text)
        self.assertEqual(len(pieces), 1)
        self.assertIn("Bodily Weaponry", pieces[0])
        self.assertIn("Enhanced Senses", pieces[0])

    def test_split_bullets_group_header_stands_alone(self):
        _split_bullets = _require_helper(self, "_split_bullets")
        text = (
            "*Spartan Dory: "
            "**Damage Boost (Via Steel Edge) "
            "**Fire Manipulation (Via the Burnt Splinter)"
        )
        pieces = _split_bullets(text)
        self.assertEqual(len(pieces), 2)
        self.assertTrue(pieces[0].startswith("Damage Boost"))
        self.assertTrue(pieces[1].startswith("Fire Manipulation"))

    def test_split_bullets_never_fuses_on_commas(self):
        # The Kratos mash: a comma inside one ability's parenthetical
        # fused it to the next ability's header.
        _split_bullets = _require_helper(self, "_split_bullets")
        text = (
            "*Fire Manipulation (Via the Burnt Splinter, which creates fire) "
            "*Ice Manipulation (Via the Frigid Spiral, which creates ice)"
        )
        pieces = _split_bullets(text)
        self.assertEqual(len(pieces), 2)
        self.assertNotIn("Fire Manipulation (Via the Burnt Splinter", pieces[1])
        self.assertTrue(pieces[1].startswith("Ice Manipulation"))


class AbilityNameTests(unittest.TestCase):
    def test_header_before_paren(self):
        _ability_name_from_piece = _require_helper(
            self, "_ability_name_from_piece"
        )
        self.assertEqual(
            _ability_name_from_piece("Fire Manipulation (Via the Burnt Splinter)"),
            "Fire Manipulation",
        )

    def test_folded_sub_bullets_do_not_enter_name(self):
        _ability_name_from_piece = _require_helper(
            self, "_ability_name_from_piece"
        )
        self.assertEqual(
            _ability_name_from_piece(
                "Superhuman Physical Characteristics; Bodily Weaponry (x)"
            ),
            "Superhuman Physical Characteristics",
        )

    def test_lowercase_tail_is_not_an_ability(self):
        _ability_name_from_piece = _require_helper(
            self, "_ability_name_from_piece"
        )
        self.assertIsNone(
            _ability_name_from_piece(
                "through Bane of Terror) **Fire Manipulation (Via the Burnt Splinter"
            )
        )

    def test_bare_tab_name_is_not_an_ability(self):
        _ability_name_from_piece = _require_helper(
            self, "_ability_name_from_piece"
        )
        self.assertIsNone(_ability_name_from_piece("Pre-Metamorphosis="))
        self.assertIsNone(_ability_name_from_piece("Greek Era= #tag:tabber"))

    def test_overlong_header_is_not_an_ability(self):
        _ability_name_from_piece = _require_helper(
            self, "_ability_name_from_piece"
        )
        self.assertIsNone(_ability_name_from_piece("A" * 130 + " (details)"))

    def test_image_filename_is_not_an_ability(self):
        _ability_name_from_piece = _require_helper(
            self, "_ability_name_from_piece"
        )
        self.assertIsNone(_ability_name_from_piece("DMC5Rebellion.png"))
        self.assertIsNone(_ability_name_from_piece("Rebellion DMC5E&I.png"))

    def test_long_prose_piece_named_by_first_sentence(self):
        _ability_name_from_piece = _require_helper(
            self, "_ability_name_from_piece"
        )
        piece = (
            "Standard Devil Fruit weaknesses. When the flames on his back are "
            "lowered, his durability decreases in return for his speed increase. "
            "Rather arrogant, albeit not to a crippling extent."
        )
        self.assertEqual(
            _ability_name_from_piece(piece), "Standard Devil Fruit weaknesses"
        )

    def test_long_single_sentence_named_by_first_clause(self):
        _ability_name_from_piece = _require_helper(
            self, "_ability_name_from_piece"
        )
        # Brain Unglaus: one 121-char sentence, no '. ' boundary -- the
        # first-sentence fallback alone would drop it.
        piece = (
            "The use of Martial Arts slowly builds up fatigue in the user's "
            "body and mind, and stronger techniques require more focus."
        )
        self.assertEqual(
            _ability_name_from_piece(piece),
            "The use of Martial Arts slowly builds up fatigue in the user's "
            "body and mind",
        )


class LeftoverTemplateTests(unittest.TestCase):
    def test_unwrap_leftover_border(self):
        _unwrap = _require_helper(self, "_unwrap_leftover_content_templates")
        text = (
            "{{Border|Scroll=No|Visible=Yes|Padding=Yes|Content="
            " *Demon Physiology (Low Level) *Flight}}"
        )
        out = _unwrap(text)
        self.assertNotIn("{{Border", out)
        self.assertIn("*Demon Physiology", out)
        self.assertIn("*Flight", out)

    def test_unwrap_leaves_templates_without_content(self):
        _unwrap = _require_helper(self, "_unwrap_leftover_content_templates")
        text = "Some {{Quote|text}} here"
        self.assertEqual(_unwrap(text), text)


class ProseSplitTests(unittest.TestCase):
    def test_prose_is_comma_split_for_the_frag_screens(self):
        # The splitter DOES split prose on commas: the frag screens
        # (auto_repair) and the name guard are the layers that drop the
        # shard pieces. Keeping prose whole here would bypass those
        # screens (fix4, reverted in fix5 -- see test_recovery_guard
        # EighthGenFrag8Tests).
        text = (
            "Standard Devil Fruit weaknesses. When the flames on his back are "
            "lowered, his durability decreases in return for his speed increase."
        )
        pieces = split_listish(text)
        self.assertEqual(len(pieces), 2)
        self.assertTrue(pieces[0].startswith("Standard Devil Fruit weaknesses"))

    def test_comma_list_still_splits(self):
        pieces = split_listish("Flight, Super Strength, Teleportation")
        self.assertEqual(len(pieces), 3)

    def test_lowercase_comma_list_still_splits(self):
        # ThousandsCommaSplitTests: a lowercase list is a list, not prose.
        self.assertEqual(
            split_listish("fire, ice, lightning"),
            ["fire", "ice", "lightning"],
        )


class ExtractionGuardTests(unittest.TestCase):
    def test_stub_detection(self):
        _looks_like_extraction_stub = _require_helper(
            self, "_looks_like_extraction_stub"
        )
        self.assertTrue(_looks_like_extraction_stub("Pre-Metamorphosis="))
        self.assertTrue(
            _looks_like_extraction_stub("{{Border|Scroll=Yes|Content= *Flight")
        )
        self.assertFalse(_looks_like_extraction_stub("Flight, Super Strength"))
        self.assertFalse(_looks_like_extraction_stub(""))

    def _profile_with_fields(self, name, fields):
        return build_profile(
            row=RosterRow(category="anime", franchise="Test", name=name),
            anilist_identity=None,
            igdb_identity=None,
            wiki_source={
                "fields": fields,
                "revision_id": "123",
                "revision_timestamp": "2026-01-01T00:00:00Z",
                "source_id": "src",
                "title": name,
                "full_url": "https://example.com",
                "page_id": "1",
                "retrieved_at": "2026-01-01T00:00:00Z",
                "cache_key": "cache",
            },
            errors=[],
        )

    def test_stub_powers_flagged_in_review_state(self):
        profile = self._profile_with_fields(
            "Stub Hero", {"powers_and_abilities": "Pre-Metamorphosis="}
        )
        reasons = profile["generation"]["ineligible_reasons"]
        self.assertIn("missing_powers_and_abilities", reasons)
        self.assertIn("abilities_extraction_stub", reasons)
        self.assertFalse(profile["battle_eligible"])

    def test_overlong_name_flagged_in_review_state(self):
        # The import-poison class: a whole skill description pasted into
        # a form key (Kamen Rider Nov 22, Vandalieu Nov 27) blows up the
        # DB btree index and rolls back the whole import transaction.
        max_name_bytes = getattr(_harv, "MAX_PROFILE_NAME_BYTES", 1000)
        profile = self._profile_with_fields("x" * (max_name_bytes + 500), {})
        reasons = profile["generation"]["ineligible_reasons"]
        self.assertIn("name_too_long_for_index", reasons)
        self.assertFalse(profile["battle_eligible"])

    def test_normal_name_not_flagged(self):
        profile = self._profile_with_fields("Normal Hero", {})
        self.assertNotIn(
            "name_too_long_for_index", profile["generation"]["ineligible_reasons"]
        )


if __name__ == "__main__":
    unittest.main()
