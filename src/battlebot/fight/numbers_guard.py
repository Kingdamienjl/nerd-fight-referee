"""Deterministic numbers guardrail for cloud (gpt-oss-120b) analyst output.

The 120B analyst test (2026-12-07) found the one failure mode the SB
checker cannot see: the model fabricated precise numbers ("Ken reacts at
roughly 860 m/s", "nearly two million m/s when channeling Satsui no Hado")
from a qualitative tier ("Massively Hypersonic+"). This module is the
guard: every number in the analysis must appear in the fight packet (plus
the smoke baseline and the analyst prompt the model actually saw — the
briefing and the compact evidence are packet-derived, so this is the same
ground, not a wider one). Any number that does not is ungrounded and the
analysis is rejected in favour of the local 8B path.

Numbers recognised:
- digit tokens: ``8660.25``, ``8.23``, ``8640c``, thousands-grouped
  ``8 600`` / ``8,600`` / ``1,000,000`` (spaces and commas are grouping,
  including the narrow no-break space the 120B emits);
- multiplier phrases: ``two million`` -> 2,000,000, ``4.2 million`` ->
  4,200,000, ``a thousand`` -> 1,000.

Deliberately NOT numbers: bare words ("tenfold", "single", "several",
"tens") and ordinals without digits ("first"). A word like "tenfold" is a
qualitative multiplier, not a stated figure; extracting it would turn a
legit qualitative claim into a false rejection.

Matching is approximate with a 2% relative tolerance: the model may round
a packet literal ("about 8 600 m/s" for the packet's 8660.25, 0.7% off)
but may not invent a different order of magnitude ("860" is 90% off
8660.25 and is rejected).
"""

from __future__ import annotations

import re
from typing import Any

DEFAULT_TOLERANCE = 0.02

_ONES = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}
_TENS = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
_MULTIPLIERS = {
    "hundred": 100,
    "thousand": 1_000,
    "million": 1_000_000,
    "billion": 1_000_000_000,
    "trillion": 1_000_000_000_000,
}

_WORD = (
    r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
    r"|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen"
    r"|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)"
)
# "two million", "4.2 million", "a thousand", "twenty one thousand".
_PHRASE_RE = re.compile(
    r"(?<!\w)(?:(\d+(?:\.\d+)?)|(" + _WORD + r"(?:[ -]" + _WORD + r")?)|(a|an))"
    r"\s+(hundred|thousand|million|billion|trillion)s?\b",
    re.IGNORECASE,
)
# Thousands-grouped ("8 600", "8,600", "1,000,000") or plain ("8660.25").
_DIGIT_RE = re.compile(r"\d{1,3}(?:[,\s]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")


def _parse_word_number(text: str) -> float:
    """Parse a number word phrase ("twenty one", "two", "ninety") to a value."""
    total = 0.0
    for part in re.split(r"[ -]", text.strip().lower()):
        if part in _ONES:
            total += _ONES[part]
        elif part in _TENS:
            total += _TENS[part]
    return total


def _normalize(text: str) -> str:
    """Collapse all whitespace (incl. NBSP / narrow NBSP from LLM output)."""
    return re.sub(r"\s+", " ", text)


def extract_numbers(text: str) -> list[float]:
    """Return the sorted, deduplicated numbers found in ``text``.

    Multiplier phrases are consumed first so "4.2 million" yields one
    number (4,200,000) rather than two (4.2 and a stray digit).
    """
    if not text:
        return []
    text = _normalize(text)
    found: set[float] = set()

    def _phrase_value(match: re.Match[str]) -> float:
        digits, words, _article, multiplier = match.groups()
        if digits is not None:
            prefix = float(digits)
        elif words is not None:
            prefix = _parse_word_number(words)
        else:  # "a"/"an"
            prefix = 1.0
        return prefix * _MULTIPLIERS[multiplier.lower()]

    # Blank phrase spans so their digits are not double-counted below.
    spans: list[tuple[int, int]] = []
    for match in _PHRASE_RE.finditer(text):
        found.add(_phrase_value(match))
        spans.append(match.span())
    if spans:
        chars = list(text)
        for start, end in spans:
            for i in range(start, end):
                chars[i] = " "
        text = "".join(chars)

    for match in _DIGIT_RE.finditer(text):
        token = match.group(0).replace(",", "").replace(" ", "")
        try:
            found.add(float(token))
        except ValueError:
            continue
    return sorted(found)


def _is_grounded(value: float, ground: list[float], tolerance: float) -> bool:
    """True when ``value`` is within ``tolerance`` (relative) of a ground number."""
    for candidate in ground:
        if abs(value - candidate) <= tolerance * max(abs(candidate), 1.0):
            return True
    return False


def ungrounded_numbers(
    text: str,
    evidence_texts: list[str],
    *,
    tolerance: float = DEFAULT_TOLERANCE,
) -> list[float]:
    """Numbers in ``text`` with no match in any of ``evidence_texts``.

    ``evidence_texts`` is the ground the model saw: the fight packet JSON,
    the smoke JSON (which carries the deterministic metrics), and the
    analyst prompt messages. An empty list means every number is grounded.
    """
    ground: set[float] = set()
    for evidence in evidence_texts:
        ground.update(extract_numbers(evidence))
    ground_sorted = sorted(ground)
    return [
        value
        for value in extract_numbers(text)
        if not _is_grounded(value, ground_sorted, tolerance)
    ]


def check_numbers(
    text: str,
    evidence_texts: list[str],
    *,
    tolerance: float = DEFAULT_TOLERANCE,
) -> dict[str, Any]:
    """Guardrail verdict for one analyst output.

    Returns {"ok": bool, "ungrounded": [...], "numbers_found": [...],
    "numbers_checked": int}. ``ok`` is False exactly when the output
    contains at least one ungrounded number.
    """
    found = extract_numbers(text)
    ungrounded = ungrounded_numbers(text, evidence_texts, tolerance=tolerance)
    return {
        "ok": not ungrounded,
        "ungrounded": ungrounded,
        "numbers_found": found,
        "numbers_checked": len(found),
    }
