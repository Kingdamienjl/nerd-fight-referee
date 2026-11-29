"""Difficulty-label redesign (DESIGN §7.4): the verdict judge decides
difficulty from the §1 scale; the deterministic engine is the fallback,
on active-form inputs.

Fixtures use the LIVE power-scale texts from character_profiles (read
2026-11-29) for the three poison pairs, verbatim, so a test failure
means the live data changed — not the fixture.
"""

import unittest

from pydantic import ValidationError

from battlebot.audit.cache_audit import REJUDGE_SYSTEM, build_rejudge_messages
from battlebot.fight.difficulty_scale import (
    DIFFICULTY_LABELS,
    DIFFICULTY_SCALE_TEXT,
    form_labels_for_contender,
    scope_key_for_contender,
    select_scoped_segment,
)
from battlebot.fight.llm_judge import (
    AP_TIER_RANKINGS,
    SPEED_TIER_RANKINGS,
    _scoped_axis_rank,
    build_referee_stage2_prompt,
    build_verdict_prompt,
    compute_deterministic_powerscaling_metrics,
    deterministic_difficulty,
    extract_tier_rank,
    fallback_decision,
    llm_explained_decision,
)
from battlebot.fight.tier_utils import maybe_stomp_decision, scoped_fighter_tier
from battlebot.fight.verdict_schema import (
    FightVerdict,
    RubricScores,
    fight_verdict_json_schema,
)

BANNED = ("counterplay", "leverage", "thresholds", "deployment", "tempo")


def _forms(*names):
    return [{"id": n.lower().replace(" ", "-"), "name": n, "source_field": "keys"} for n in names]


def _contender(name, variant, forms, tier, ap, speed, durability):
    return {
        "canonical_name": name,
        "variant": variant or {},
        "tactical_profile": {"forms": forms},
        "power_scale": {
            "tier": tier,
            "attack_potency": ap,
            "speed": speed,
            "durability": durability,
        },
    }


VS = {"variant_name": "VS Battles Wiki interpretation", "variant_type": "fan_interpretation", "default_variant": False}

RYU = _contender(
    "Ryu (Street Fighter)", VS,
    _forms("SFI-Alpha 3", "SFII-IV", "SFV-III", "SFVI"),
    "At most {{9-A}}, {{High 7-A}} with the Satsui no Hado",
    "At most Small Building level+ (Matched Sagat in the first tournament and established himself as his rival "
    "across the Alpha series. Equal to Ken Masters. A replica of Ryu's Alpha-self was the only opponent who gave "
    "troubles to Alex when he was kidnapped by Shadaloo.Street Fighter V - Alex's Character Story 0.18 Tons of TNT), "
    "Large Mountain level with the Satsui no Hado (Defeated Alpha 3 M. Bison in a single hit. The latter used Ryu's "
    "Satsui no Hado to destroy Bangkok in an alternate ending.Street Fighter Alpha 3 - M. Bison's Arcade Ending1.285 Gigatons of TNT)",
    "High Hypersonic travel, reaction and combat speed (Kept up with Sagat in SF and matched him in SFA.8660.25 m/s), "
    "Massively Hypersonic+ reaction and combat speed with the Satsui no Hado 1932321.938 m/s",
    "At most Small Building level+, Large Mountain level with the Satsui no Hado.",
)

KEN = _contender(
    "Ken Masters", VS,
    _forms("Base", "Violent Ken"),
    "At most {{9-A}}",
    "At most Small Building level+ (Could fight Ryu evenly until his special training in SFV. Kept improving and "
    "becoming stronger over the years. Hurt Zangief badly. Defeated F.A.N.G and Birdie.Street Fighter V - A Shadow "
    "FallsStreet Fighter V - Ken's Character Story Fought casually with Laura and others. Proved himself superior to "
    "C. Viper. Defeated Luke in a serious bout.Street Fighter VI Comics - Chapter 4 0.18 Tons of TNT)",
    "High Hypersonic travel, reaction and combat speed (Has always been on par with Ryu until SFV. His strikes were "
    "too fast for a drone to record.Street Fighter VI Comics - Chapter 18660.25 m/s)",
    "At most Small Building level+",
)

NAMOR = _contender(
    "Namor", None,
    _forms("Base", "1/5 of the Phoenix Force Name: Namor McKenzie Origin: Marvel Comics",
           "Marvel Mystery Comics #4 (Is one of Marvel's first superheroes and first anti-hero) Gender: Male Age: 90 years old Classification: Half-Human/Half-Atlantean Mutant"),
    "{{5-B}} | At least {{5-B}}, at most {{3-C}}",
    "Planet level (Comparable to The Thing, and has competed with the Hulk multiple times1.2 Yottatons) | At least "
    "Planet level, at most Galaxy level (Stronger than his base self. Beat down Gladiator alongside ColossusWolverine "
    "and the X-Men #13, September 2012. Blasted away several Avengers and individually broke Red Hulk's arm, harmed "
    "The Thing and fought with ThorAvengers vs. X-Men #8, September 2012, although he was somewhat weakened due to "
    "being previously injured by the Phoenix Force63 ZettaFoe)",
    "Hypersonic Mach 8.23 combat and reaction speed (Has consistently kept up with the Human Torch). Massively "
    "Hypersonic+ flight speed (Flew from sea to space) | Massively FTL+ combat speed (Scaling from Thor4.2 million c)",
    "Planet level(1.2 Yottatons) | At least Planet level, at most Galaxy level (Comparable to his striking strength. "
    "Took a punch from Iron Fist and withstood being slammed in the back of the head by Thor63 ZettaFoe)",
)

BLACK_PANTHER = _contender(
    "Black Panther", VS,
    [{"id": "strongest-consistent-canonical-form", "name": "Strongest consistent canonical form", "source_field": None}],
    "{{9-A}}, higher as King of the Dead; up to {{5-B}} with preparations and technology",
    "Small Building level (Consistently shown as Captain America's equal. Has fought Wolverine. Far superior to Karnak. "
    "Stronger than Deadpool), higher as King of the Dead (He received the combined power and knowledge of all Black "
    "Panthers who have ever lived); up to Planet level with preparations and technology (Capable of harming the Hulk, "
    "Iron Man, and Namor)",
    "Transonic with Hypersonic combat & reaction speed (Comparable to Captain America. Dodged a glider thrown by the Hulk "
    "in a microsecond)Mach 8.23",
    "Small Building level (Endures attacks from Captain America. Daredevil was \"too weak to do any harm\" to him), far "
    "higher with the Panther Habit; up to Planet level with preparations and technology",
)

GOKU = _contender(
    "Son Goku", None,
    _forms("Emperor Pilaf Arc", "21st Budōkai", "Post-Muscle Tower", "Post-Korin Training", "22nd Budōkai",
           "Post-Chōshinsui", "23rd Budōkai Name: Son Goku Origin: Dragon Ball Age: 12",
           "12-13 during the 21st Budōkai", "15-16 during the 22nd Budōkai",
           "18-19 during the 23rd Budōkai Gender: Male Classification: Saiyan"),
    "{{8-C}}, {{Varies}}, up to far higher with Kamehameha, {{High 8-C}} as an Great Ape | {{8-C}}, {{Varies}}, up to "
    "far higher with Kamehameha, {{8-B}} as an Great Ape | {{High 8-C}}, {{Varies}}, up to far higher with Kamehameha, "
    "{{8-B}} as an Great Ape | {{High 8-C}}, {{Varies}}, up to far higher with Kamehameha, {{8-B}} as an Great Ape | "
    "{{5-B}}, {{Varies}}, up to far higher with Kamehameha, even higher as an Great Ape | At least {{5-B}}, {{Varies}}, "
    "up to far higher with Kamehameha, {{5-A}} as an Great Ape | At least {{5-A}}, {{Varies}}, up to far higher with Kamehameha",
    "Building level (Can smash apart wood, crush boulders in his hands, destroy cars, and in chapter 3 he killed a large "
    "bear with one punch. Exactly 10 times weaker than his Great Ape form0.744 Tons), Varies (The Kamehameha works by "
    "condensing one's Ki into a single point, the power of the move proportionally varying depending on how much power is "
    "condensed), up to far higher with Kamehameha (Easily made a hole in a wall he couldn't even scratch with his physical "
    "attacks. The Kamehameha can get strong enough to completely annihilate beings far superior to the user), Large Building "
    "level+ as a Great Ape (Destroyed Pilaf's castle. Killed Grandpa Gohan, who fought well against Post-Korin Training Goku, "
    "who defeated Tao Pai Pai and is far superior to General Blue7.44 Tons)",
    "Superhuman travel speed with Subsonic+ combat and reaction speed (Managed to react to and tag a pteranodon, which can "
    "reach up to 67 miles per hour.Dragon Ball - Chapter 2 Evaded a large bear that should have such speeds. Before his "
    "training with Master Roshi, he easily ran 100 meters in just 8.5 seconds, earning a speed of 11.7 meters per "
    "secondMach 0.717908), Supersonic+ flight speed with Flying Nimbus (Can keep up with and outright out-speed Red Ribbon "
    "Army jetsDragon Ball - Chapter 81Dragon Ball - Chapter 70Dragon Ball - Chapter 93Mach 2.5 (Since it heavily upscales "
    "from Mach 2 speed, allowing it to reach the next speed tier with such a small gap in-between)), at least Hypersonic "
    "combat speed as a Great Ape (Can land hits on Grandpa GohanMach 7.17908), Relativistic attack speed via Power Pole "
    "extension (Propelled Goku fast enough to tag King PiccoloDragon Ball - Chapter 158)",
    "Building level (Recovered from being punched through several pillars. 10 times weaker than his Great Ape form), "
    "Large Building level+ as a Great Ape)",
)

VEGETA = _contender(
    "Vegeta", None,
    [{"id": "strongest-consistent-canonical-form", "name": "Strongest consistent canonical form", "source_field": None}],
    "At least {{5-A}}, {{Varies}}, up to far higher with Galick Gun, higher as a Great Ape | At least {{5-A}}, {{Varies}}, "
    "up to far higher with Galick Gun | {{Low 4-C}}, higher after his fourth Zenkai, {{Varies}}, up to far higher with "
    "Galick Gun | {{Low 4-C}}, {{High 4-C}} as a Super Saiyan, {{Varies}}, up to far higher with Galick Gun, even higher "
    "with Big Bang Attack | {{4-C}}, {{High 4-C}} as a Super Saiyan, far higher as a Super Saiyan Grade 2, {{Varies}}, up "
    "to far higher with Galick Gun, even higher with Big Bang Attack, much higher with Final Flash | {{4-C}}, {{High 4-C}} "
    "as a Super Saiyan, {{Varies}}, up to far higher with charged attacks | {{High 4-C}}, {{4-B}} with Super Saiyan "
    "transformations, {{Varies}}, up to far higher with charged attacks, even higher with Final Explosion",
    "At least Large Planet level (Much stronger than Nappa and is superior to Goku with Kaioken x2. Has a Battle Power of "
    "18,000, which is more than enough to destroy the average planet>540.562923327 Yottatons), Varies (The Galick Gun is "
    "Vegeta's version of the Kamehameha.Daizenshuu 7 – Dragon Ball Encyclopedia: Special Attack DictionaryDragon Ball Z - "
    "Chapter 37 It works by condensing one's Ki into a single point, the power of the move proportionally varying depending "
    "on how much power is condensed), up to far higher with Galick Gun (Threatened to destroy Earth. Matched Goku's Kaioken "
    "x3 Kamehameha until he used Kaioken x4), higher as a Great Ape (10 times stronger than before. Even when weakened, he "
    "was able to easily overwhelm Goku>3.60375282218 Ronnatons)",
    "FTL+ combat speed (Superior in speed to Kaioken x2 Goku), higher attack speed as a Great Ape",
    "At least Large Planet level (Survived being hit by Goku's Kaioken x4 Kamehameha without being severely injured, and "
    "went on to survive being hit by a weakened Spirit Bomb), higher as a Great Ape",
)


def _packet(a, b):
    return {"errors": [], "contender_a": a, "contender_b": b, "warnings": []}


def _smoke(packet, winner, probability, confidence="medium"):
    smoke = {
        "winner": winner,
        "confidence": confidence,
        "winner_probability": probability,
        "powerscaling_metrics": compute_deterministic_powerscaling_metrics(packet),
    }
    return smoke


def _verdict(difficulty, winner="a"):
    return FightVerdict(
        reasoning="The winner holds the edge on the cited evidence.",
        rubric=RubricScores(feat_quality=3, stat_differential=3, hax_counterplay=3, win_condition_count=3, speed_advantage=3),
        winner=winner,
        confidence=0.8,
        summary="The winner takes it.",
        difficulty=difficulty,
    )


def _raw_with_difficulty(winner, difficulty):
    return (
        f"Predicted winner: {winner}\n"
        "Quick Verdict: Ryu takes the fight on cleaner fundamentals. Ken has real chances late. The edge stays with Ryu.\n"
        "Phase 1: Neutral & Probing Exchange\n"
        "Ryu opens with measured strikes. Ken answers in kind. Neither fighter can end the other early. The exchanges stay even. Ryu holds a small edge in timing.\n"
        "Phase 2: Escalation & Tool Deployment\n"
        "Ryu presses with fireballs. Ken closes the distance. Ken lands clean hits. Ryu answers with a rising uppercut. The round stays close.\n"
        "Phase 3: The Climax & Finishing Blow\n"
        "Ken commits to a final rush. Ryu meets him head on. Ryu lands the deciding blow. Ken goes down after a hard fight.\n"
        f"Difficulty: {difficulty}\n"
    )


class ScopedRankTests(unittest.TestCase):
    def test_ryu_scoped_durability_is_small_building(self):
        # Whole blob reads Large Mountain (rank 12) from the Satsui no Hado
        # clause; the scoped base segment reads Small Building (rank 6).
        whole = extract_tier_rank(RYU["power_scale"]["durability"], AP_TIER_RANKINGS)
        self.assertEqual(whole, 12)
        rank, _ = _scoped_axis_rank(RYU, "durability", AP_TIER_RANKINGS)
        self.assertEqual(rank, 6)

    def test_namor_scoped_speed_is_hypersonic(self):
        # Whole blob reads Massively FTL+ (rank 10) from the scaling segment;
        # the scoped base segment reads Hypersonic (rank 4).
        whole = extract_tier_rank(NAMOR["power_scale"]["speed"], SPEED_TIER_RANKINGS)
        self.assertEqual(whole, 10)
        rank, _ = _scoped_axis_rank(NAMOR, "speed", SPEED_TIER_RANKINGS)
        self.assertEqual(rank, 4)

    def test_goku_scoped_ap_is_child_goku_building(self):
        # DESIGN §7.4 pins this as "Building (rank 7)" — that is the
        # WHOLE-BLOB value (Large Building / Great Ape clause). The scoped
        # first segment is child Goku's "Building level", rank 6: no
        # structural rule splits Ryu's comma clauses while leaving Goku's
        # identical comma clauses whole, so the honest scoped value is 6.
        # The deterministic outcome is Neg either way (gap uses Goku
        # durability: scoped 6 vs Vegeta AP 19).
        whole = extract_tier_rank(GOKU["power_scale"]["attack_potency"], AP_TIER_RANKINGS)
        self.assertEqual(whole, 7)
        rank, _ = _scoped_axis_rank(GOKU, "attack_potency", AP_TIER_RANKINGS)
        self.assertEqual(rank, 6)

    def test_scoped_key_positional_and_variant_match(self):
        contender = {
            "canonical_name": "Keyed",
            "variant": {},
            "version_scope": {"scoped_key": "Key Two"},
            "tactical_profile": {"forms": _forms("Key One", "Key Two")},
            "power_scale": {"speed": "Subsonic | Hypersonic"},
        }
        rank, _ = _scoped_axis_rank(contender, "speed", SPEED_TIER_RANKINGS)
        self.assertEqual(rank, 4)
        contender["version_scope"] = {}
        contender["variant"] = {"variant_name": "Key Two"}
        rank, _ = _scoped_axis_rank(contender, "speed", SPEED_TIER_RANKINGS)
        self.assertEqual(rank, 4)
        contender["variant"] = {}
        rank, _ = _scoped_axis_rank(contender, "speed", SPEED_TIER_RANKINGS)
        self.assertEqual(rank, 1)

    def test_no_scope_info_keeps_whole_blob(self):
        contender = {
            "canonical_name": "Unscoped",
            "variant": {},
            "tactical_profile": {"forms": []},
            "power_scale": {"speed": "Subsonic | Hypersonic"},
        }
        self.assertEqual(scope_key_for_contender(contender), None)
        self.assertEqual(form_labels_for_contender(contender), [])
        rank, _ = _scoped_axis_rank(contender, "speed", SPEED_TIER_RANKINGS)
        self.assertEqual(rank, 4)
        segment = select_scoped_segment("Subsonic | Hypersonic", scope_key=None, labels=())
        self.assertEqual(segment, "Subsonic | Hypersonic")


class DeterministicDifficultyTests(unittest.TestCase):
    def test_poison_pairs_scoped(self):
        ryu_ken = _packet(RYU, KEN)
        self.assertEqual(
            deterministic_difficulty(_smoke(ryu_ken, "Ryu (Street Fighter)", 0.70)), "Mid Diff"
        )
        namor_bp = _packet(NAMOR, BLACK_PANTHER)
        self.assertEqual(
            deterministic_difficulty(_smoke(namor_bp, "Namor", 0.85)), "Low Diff"
        )
        goku_vegeta = _packet(GOKU, VEGETA)
        # Goku vs Vegeta stays Neg under A — asserted honestly. The judge
        # path (option B) is what gives High; tested in the gate, not here.
        self.assertEqual(
            deterministic_difficulty(_smoke(goku_vegeta, "Vegeta", 0.62)), "Neg/No Diff"
        )

    def test_bands_unchanged_for_same_inputs(self):
        base = {"powerscaling_metrics": {"speed_delta": 0, "ap_dur_gap_a_vs_b": 0, "ap_dur_gap_b_vs_a": 0}}
        cases = [
            ({"winner_probability": 0.95}, "Neg/No Diff"),
            ({"winner_probability": 0.85}, "Low Diff"),
            ({"winner_probability": 0.70}, "Mid Diff"),
            ({"winner_probability": 0.62}, "High Diff"),
            ({"winner_probability": 0.50}, "Extreme Diff"),
            ({"winner_probability": 0.50, "powerscaling_metrics": {"speed_delta": 3, "ap_dur_gap_a_vs_b": 0, "ap_dur_gap_b_vs_a": 0}}, "Neg/No Diff"),
            ({"winner_probability": 0.50, "powerscaling_metrics": {"speed_delta": 0, "ap_dur_gap_a_vs_b": 6, "ap_dur_gap_b_vs_a": 0}}, "Neg/No Diff"),
            ({"winner_probability": 0.50, "powerscaling_metrics": {"speed_delta": 2, "ap_dur_gap_a_vs_b": 0, "ap_dur_gap_b_vs_a": 0}}, "Low Diff"),
            ({"winner_probability": 0.50, "powerscaling_metrics": {"speed_delta": 0, "ap_dur_gap_a_vs_b": 3, "ap_dur_gap_b_vs_a": 0}}, "Low Diff"),
        ]
        for over, expected in cases:
            smoke = dict(base)
            smoke.update(over)
            self.assertEqual(deterministic_difficulty(smoke), expected, over)
        # Confidence branch (no probability) is unchanged too.
        self.assertEqual(deterministic_difficulty({"confidence": "strong", "powerscaling_metrics": {}}), "Mid Diff")
        self.assertEqual(deterministic_difficulty({"confidence": "clear", "powerscaling_metrics": {}}), "Mid Diff")
        self.assertEqual(deterministic_difficulty({"confidence": "medium", "powerscaling_metrics": {}}), "High Diff")


class StompCoherenceTests(unittest.TestCase):
    def test_scoped_pairs_do_not_stomp(self):
        self.assertIsNone(maybe_stomp_decision(_packet(RYU, KEN)))
        self.assertIsNone(maybe_stomp_decision(_packet(NAMOR, BLACK_PANTHER)))
        # Goku vs Vegeta must NOT start stomping under scoping: the scoped
        # tier gap (child Goku vs arrival Vegeta, 4.0) exceeds the
        # whole-blob gap (0.75), so the no-new-stomps guard holds it off.
        self.assertIsNone(maybe_stomp_decision(_packet(GOKU, VEGETA)))
        self.assertEqual(scoped_fighter_tier(RYU).display, "9-A")
        self.assertEqual(scoped_fighter_tier(KEN).display, "9-A")

    def test_genuine_blowout_still_stomps(self):
        weak = _contender("Street Brawler", None, [], "{{9-A}}", "Small Building level", "Subsonic", "Small Building level")
        strong = _contender("Cosmic Titan", None, [], "{{2-B}}", "Universe level", "Massively FTL+", "Universe level")
        stomp = maybe_stomp_decision(_packet(weak, strong))
        self.assertIsNotNone(stomp)
        self.assertEqual(stomp["difficulty"], "Neg/No Diff")
        self.assertEqual(stomp["diagnostics"]["difficulty_source"], "stomp")
        self.assertEqual(stomp["winner"], "Cosmic Titan")


class GuardTests(unittest.TestCase):
    def test_wild_disagreement_resolves_to_judge_difficulty(self):
        packet = _packet(RYU, KEN)
        smoke = _smoke(packet, "Ryu (Street Fighter)", 0.70)
        # Judge says Low, voice model says Extreme: wild -> judge wins.
        decision = llm_explained_decision(
            smoke,
            _raw_with_difficulty("Ryu (Street Fighter)", "Extreme Diff"),
            packet=packet,
            schema_verdict=_verdict("Low Diff"),
        )
        self.assertEqual(decision["difficulty"], "Low Diff")
        self.assertEqual(decision["diagnostics"]["difficulty_source"], "judge")
        # Judge says Extreme, voice model says Neg: wild -> judge wins.
        decision = llm_explained_decision(
            smoke,
            _raw_with_difficulty("Ryu (Street Fighter)", "Neg/No Diff"),
            packet=packet,
            schema_verdict=_verdict("Extreme Diff"),
        )
        self.assertEqual(decision["difficulty"], "Extreme Diff")

    def test_no_schema_verdict_falls_back_to_deterministic_pin(self):
        packet = _packet(RYU, KEN)
        smoke = _smoke(packet, "Ryu (Street Fighter)", 0.95)
        # det_diff is Neg (prob 0.95); voice says Extreme: wild -> det wins.
        decision = llm_explained_decision(
            smoke,
            _raw_with_difficulty("Ryu (Street Fighter)", "Extreme Diff"),
            packet=packet,
        )
        self.assertEqual(decision["difficulty"], "Neg/No Diff")
        self.assertEqual(decision["diagnostics"]["difficulty_source"], "fallback")


class FightVerdictSchemaTests(unittest.TestCase):
    def test_difficulty_field_present_and_valid(self):
        verdict = _verdict("High Diff")
        self.assertEqual(verdict.difficulty, "High Diff")
        self.assertEqual(verdict.model_dump()["difficulty"], "High Diff")
        schema = fight_verdict_json_schema()
        self.assertEqual(
            sorted(schema["properties"]["difficulty"]["enum"]),
            sorted(DIFFICULTY_LABELS),
        )
        # Reasoning still comes first (reason-then-commit order).
        self.assertEqual(next(iter(schema["properties"])), "reasoning")

    def test_difficulty_outside_five_literals_rejected(self):
        for bad in ("No Diff", "Medium Diff", "Stomp", "neg", ""):
            with self.assertRaises(ValidationError, msg=bad):
                _verdict(bad)

    def test_scale_text_has_no_banned_words(self):
        low = DIFFICULTY_SCALE_TEXT.casefold()
        for word in BANNED:
            self.assertNotIn(word, low)
        for label in DIFFICULTY_LABELS:
            self.assertIn(label, DIFFICULTY_SCALE_TEXT)


class PromptTests(unittest.TestCase):
    def test_verdict_prompt_drops_engine_difficulty_and_carries_scale(self):
        packet = _packet(RYU, KEN)
        smoke = _smoke(packet, "Ryu (Street Fighter)", 0.70)
        messages = build_verdict_prompt(packet, smoke, "Analyst breakdown text.")
        user = messages[1]["content"]
        self.assertNotIn("Engine difficulty", user)
        self.assertIn("Engine winner", user)
        self.assertIn("Engine confidence", user)
        self.assertIn("Either side could have won. It came down to the last exchange.", user)
        self.assertIn("The loser could not hurt the winner at all.", user)

    def test_stage2_pins_judge_difficulty(self):
        packet = _packet(RYU, KEN)
        smoke = _smoke(packet, "Ryu (Street Fighter)", 0.70)
        messages = build_referee_stage2_prompt(
            packet, smoke, "Analyst breakdown text.",
            decided_winner="Ryu (Street Fighter)", decided_difficulty="High Diff",
        )
        user = messages[1]["content"]
        self.assertIn("difficulty: exactly 'High Diff'", user)
        self.assertIn("You MUST output exactly 'Difficulty: High Diff'", user)
        self.assertNotIn("Difficulty: Mid Diff", user)
        # No schema verdict: falls back to the deterministic label (Mid).
        messages = build_referee_stage2_prompt(packet, smoke, "Analyst breakdown text.")
        user = messages[1]["content"]
        self.assertIn("difficulty: exactly 'Mid Diff'", user)


class RejudgeRulerTests(unittest.TestCase):
    def _row(self):
        draft_rs = {
            "quick_verdict": "Goku wins the early exchanges.",
            "phase_1": "Goku lands the first clean hit.",
            "phase_2": "Goku keeps the pressure on.",
            "phase_3": "Goku ends it with one clean shot.",
            "difficulty": "Low Diff",
            "confidence": "high",
            "predicted_winner": "Goku",
        }
        return {
            "id": 1,
            "fighter_a": "mixed-crossover-icons-goku",
            "fighter_b": "anime-dragon-ball-vegeta",
            "draft_json": {
                "referee_structured_draft": draft_rs,
                "analyst_breakdown": "Goku holds the edge throughout.",
                "fight_verdict": {"summary": "Goku wins.", "reasoning": "Goku wins on the cited feats."},
            },
        }

    def test_rejudge_system_carries_the_scale(self):
        self.assertIn("Either side could have won. It came down to the last exchange.", REJUDGE_SYSTEM)
        self.assertIn("The loser could not hurt the winner at all.", REJUDGE_SYSTEM)

    def test_rejudge_messages_blind_the_draft_difficulty(self):
        messages = build_rejudge_messages(self._row(), "Goku", "Vegeta")
        user = messages[1]["content"]
        self.assertNotIn("difficulty=", user)
        self.assertNotIn("Low Diff", user)
        self.assertIn("Fighter A: Goku", user)
        self.assertIn("winner=Goku", user)


class FallbackTests(unittest.TestCase):
    def test_fallback_decision_marks_source_and_keeps_det_diff(self):
        packet = _packet(RYU, KEN)
        smoke = _smoke(packet, "Ryu (Street Fighter)", 0.70)
        decision = fallback_decision(smoke, "test_reason", "test detail")
        self.assertEqual(decision["difficulty"], "Mid Diff")
        self.assertEqual(decision["diagnostics"]["difficulty_source"], "fallback")
        self.assertTrue(decision["diagnostics"]["fallback"])

    def test_fallback_decision_prefers_schema_difficulty_when_present(self):
        packet = _packet(RYU, KEN)
        smoke = _smoke(packet, "Ryu (Street Fighter)", 0.70)
        smoke["difficulty"] = "High Diff"
        decision = fallback_decision(smoke, "test_reason", "test detail")
        self.assertEqual(decision["difficulty"], "High Diff")
        self.assertEqual(decision["diagnostics"]["difficulty_source"], "judge")


if __name__ == "__main__":
    unittest.main()
