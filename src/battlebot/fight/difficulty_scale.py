"""Shared difficulty scale + active-form segment selection (option A).

Single source of truth for what the five difficulty labels mean (DESIGN §1),
used by the verdict prompt, the audit re-judge ruler, and the docs — not
three copies. Also the shared helper that reads only the power-scale
segment for the form actually being fought, instead of the whole
multi-form blob (DESIGN §4 option A).

Segment selection, in order (DESIGN §4):
  (1) the profile's reviewed scope key (``version_scope.scoped_key`` —
      live location: auto-repair writes top-level ``version_scope`` on the
      profile; the design's ``review.version_scope`` cite is stale, the
      helper checks both);
  (2) the segment whose form name matches the packet's variant;
  (3) the first segment (the base form, by the harvester's ordering).

How segments are found: the harvester's multi-key separator is ``|``
(``apply_version_scope_default`` splits on it only). VS Battles prose
also joins form clauses with top-level ``", "`` ("At most Small Building
level+, Large Mountain level with the Satsui no Hado") — a comma list is
treated as segments only when at least two pieces are stat-led (start
with a tier phrase), so ordinary feat prose with commas is never split.

Fallbacks (no crash, no invented mapping):
  - a text with a single segment is returned whole (current behaviour);
  - a profile with no scope information at all (no forms list, no scope
    key, no variant key) is returned whole — the repair rule refuses
    those too (``apply_version_scope_default``: "no_scope_key");
  - a scope key that cannot be mapped positionally (segment count != key
    count) falls to the first segment per rule (3) — NOT to a whole-blob
    read. This is deliberate: live data proves whole-blob-on-mismatch
    would fail the design's own acceptance tests (Namor speed: 2 pipe
    segments vs 3 form keys; Ryu durability: 2 comma clauses vs 4 form
    keys — both must scope to the base segment or the poison pairs
    stay Neg).
  - within a selected multi-part segment, only its first sentence is the
    headline stat; later sentences elaborate (flight speed, scaling
    notes, feat prose). Single-segment texts are never truncated.
  - a scoped segment that ranks 0 while the whole text ranks above 0 is
    treated as a failed split: callers fall back to the whole-blob rank.

The five labels (DESIGN §1) contain none of the SB banned words
(counterplay, leverage, thresholds, deployment, tempo).
"""

from __future__ import annotations

import re
from typing import Any

DIFFICULTY_LABELS = ("Neg/No Diff", "Low Diff", "Mid Diff", "High Diff", "Extreme Diff")

DIFFICULTY_SCALE_TEXT = (
    "Difficulty is how hard the winner had to work — from a fight the loser "
    "could never win to one either side could have taken.\n"
    "\n"
    "Neg/No Diff (\"No contest\"): The loser could not hurt the winner at "
    "all. The winner needed one clean hit.\n"
    "Low Diff: The winner was never in danger. The loser could land hits "
    "but never turn the fight.\n"
    "Mid Diff: The winner held the edge the whole way but had to work for "
    "it. The loser had real chances that fell short.\n"
    "High Diff: The winner barely took it. The loser had the fight in "
    "reach and one mistake the other way flips it.\n"
    "Extreme Diff: Either side could have won. It came down to the last "
    "exchange."
)

_STAT_PREFIX_RE = re.compile(r"^(?:at most|at least)\s+", re.IGNORECASE)
_TIER_TOKEN_HEAD_RE = re.compile(r"^(?:(?:low|high)\s+)?\d{1,2}\s*-\s*[abc]\b", re.IGNORECASE)


def _split_top_level_commas(text: str) -> list[str]:
    """Split on ', ' that is not inside parentheses."""
    parts: list[str] = []
    depth = 0
    start = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0 and text[i : i + 2] == ", ":
            parts.append(text[start:i].strip())
            i += 2
            start = i
            continue
        i += 1
    parts.append(text[start:].strip())
    return [p for p in parts if p]


def _strip_stat_prefix(piece: str) -> str:
    return _STAT_PREFIX_RE.sub("", piece.strip()).strip()


def _is_stat_led(piece: str, stat_phrases: tuple[str, ...]) -> bool:
    """True when a clause starts with a stat phrase (a tier phrase for
    the axis, a '{{...}}' tier template, or a bare tier token).

    The phrase may sit behind a size adjective the ranking dict does
    not carry ("Large Mountain level" — the dict has only "mountain"),
    so the test looks for a phrase at a word boundary inside the
    clause's opening words, not only at its very start. The window is
    the first four words, so feat prose inside parentheses (which can
    mention another tier word, e.g. "a hole in a wall") cannot qualify
    a non-stat clause.
    """
    head = _strip_stat_prefix(piece)
    if head.startswith("{{"):
        return True
    if head.casefold().startswith("tier "):
        return True
    if _TIER_TOKEN_HEAD_RE.match(head):
        return True
    opening = " ".join(head.casefold().split()[:4])
    return any(re.search(r"\b" + re.escape(p) + r"\b", opening) for p in stat_phrases)


def _labelled_section(text: str, key: str, labels: list[str]) -> str | None:
    """Explicit 'Key = value' section, via the harvester's own rule.

    Single implementation lives in ``battlebot.harvest.version_scope``;
    imported lazily so this module stays import-light.
    """
    try:
        from battlebot.harvest.version_scope import labelled_section
    except Exception:
        return None
    try:
        return labelled_section(text, key, labels)
    except Exception:
        return None


def select_scoped_segment(
    text: str,
    *,
    scope_key: str | None = None,
    labels: tuple[str, ...] | list[str] = (),
    stat_phrases: tuple[str, ...] | list[str] = (),
) -> str:
    """Return the segment of one power-scale axis text for the fighting form.

    ``scope_key`` is the form key from :func:`scope_key_for_contender`;
    ``labels`` are the profile's key-form names (forms with
    ``source_field == "keys"``, in order); ``stat_phrases`` are the
    ranking-dict keys for the axis (case-insensitive), used only to
    recognise a top-level comma list as form clauses.
    """
    raw = str(text or "")
    if not raw:
        return raw
    phrases = tuple(p.casefold() for p in stat_phrases)
    if "|" in raw:
        parts = [p.strip() for p in raw.split("|") if p.strip()]
    else:
        parts = _split_top_level_commas(raw)
        if len(parts) < 2 or sum(1 for p in parts if _is_stat_led(p, phrases)) < 2:
            return raw
        # A clause that does not open with a stat is a continuation of
        # the previous clause, not a new form: "High Hypersonic travel,
        # reaction and combat speed" is one speed description, and
        # "Building level (...), Varies (...), up to far higher (...)"
        # is one form's AP. Fold continuations back into the clause
        # they continue so the chosen segment is the whole form clause.
        merged: list[str] = []
        for part in parts:
            if merged and not _is_stat_led(part, phrases):
                merged[-1] = merged[-1] + ", " + part
            else:
                merged.append(part)
        parts = merged
    if len(parts) < 2:
        return raw
    label_list = list(labels)
    if not scope_key and not label_list:
        # No scope information at all: keep the whole-blob read.
        return raw
    chosen: str | None = None
    if scope_key:
        candidates = list(dict.fromkeys([*label_list, scope_key]))
        explicit = _labelled_section(raw, scope_key, candidates)
        if explicit and "|" not in explicit:
            chosen = explicit.strip()
        if chosen is None and label_list and scope_key in label_list and len(parts) == len(label_list):
            chosen = parts[label_list.index(scope_key)]
    if chosen is None:
        chosen = parts[0]
    # Headline sentence only: later sentences in the same segment are
    # elaboration (flight speed, scaling notes, feat prose), not the
    # form's headline stat.
    first = re.split(r"\.\s+", chosen, maxsplit=1)[0].strip()
    return first or chosen


def form_labels_for_contender(contender: dict[str, Any] | None) -> list[str]:
    """Key-form names for one fight-packet contender, in order.

    The packet carries the profile's ``forms`` list under
    ``tactical_profile.forms`` (see ``compact_profile``); a bare
    profile-style dict with top-level ``forms`` is accepted too.
    Only forms with ``source_field == "keys"`` are version keys.
    """
    if not isinstance(contender, dict):
        return []
    tactical = contender.get("tactical_profile") or {}
    forms = tactical.get("forms") if isinstance(tactical, dict) else None
    if not forms:
        forms = contender.get("forms") or []
    labels: list[str] = []
    for form in forms or []:
        if isinstance(form, dict) and form.get("source_field") == "keys":
            name = str(form.get("name") or "").strip()
            if name:
                labels.append(name)
    return labels


def scope_key_for_contender(contender: dict[str, Any] | None) -> str | None:
    """The form key a fight-packet contender is scoped to, if any.

    (1) the profile's reviewed scope key — live location is top-level
    ``version_scope.scoped_key`` (written by
    ``repair_rule:version_scope_default_v1``); ``review.version_scope``
    is checked defensively for packets that carry it;
    (2) the packet variant's key (``variant.source_key`` /
    ``variant.variant_name``) — used for explicit 'Key = value'
    matching, and positionally when it names a key form;
    (3) the first key form (the base/default form).
    Returns None when the profile carries no scope information at all.
    """
    if not isinstance(contender, dict):
        return None
    for scope in (contender.get("version_scope"), (contender.get("review") or {}).get("version_scope")):
        if isinstance(scope, dict):
            key = str(scope.get("scoped_key") or "").strip()
            if key:
                return key
    variant = contender.get("variant") or {}
    if isinstance(variant, dict):
        for field in ("source_key", "variant_name"):
            value = str(variant.get(field) or "").strip()
            if value:
                return value
    labels = form_labels_for_contender(contender)
    return labels[0] if labels else None
