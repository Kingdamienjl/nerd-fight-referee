"""Stale-row re-cache tests (2026-11-28 stalerow build).

Two distinct staleness classes, both diagnosed live before this fix:

1. BLOCKED (same pair key, changed hash): the fetch only matches
   current hashes, so a stale row is a miss -- but the old store was
   INSERT ... ON CONFLICT (pair key) DO NOTHING, so the fresh result
   was silently dropped and the pair re-judged live forever. The fix
   is an upsert: the fresh result replaces the stale row in place
   (same row id, hit count reset).
2. ORPHANED (form drift): the profile's variant changed, so no live
   request can ever produce the row's pair key again. The serving path
   already stores fresh results under the new key; the old row is dead
   weight. The audit now reports such rows as orphaned, not stale.

The fake DB below applies the conflict clause in the SQL the code
actually sends (DO NOTHING drops, DO UPDATE replaces), so these tests
FAIL on the pre-change code and PASS on the fixed code. No test spends
a real LLM call: the judge and the rewrite are always faked.
"""

import json
from unittest.mock import AsyncMock, patch

from battlebot.audit.cache_audit import audit_cache, orphan_check, stale_check
from battlebot.audit.runner import format_report
from battlebot.fight import cached_judge
from battlebot.fight.cached_judge import (
    cache_key_from_packet,
    judge_fight_packet_cached,
)
from battlebot.fight.rewrite_prompt import PROMPT_VERSION

GOKU = "mixed-crossover-icons-goku"
VEGETA = "anime-dragon-ball-vegeta"
SPAWN = "comic-image-comics-spawn"
BULMA = "anime-dragon-ball-bulma"


def _contender(name, char_id, h, variant=None):
    return {
        "canonical_name": name,
        "character_id": char_id,
        "profile_id": char_id,
        "profile_hash": h,
        "variant": variant if variant is not None else {"default_variant": True, "variant_name": "base"},
        "power_scale": {
            "attack_potency": "Large Building level+",
            "speed": "Hypersonic",
            "durability": "Large Building level+",
            "range": "Standard melee range",
            "stamina": "Superhuman",
            "intelligence": "Average",
        },
        "power_scale_source_ids": {},
        "claims": [],
        "equipment": [],
        "abilities": [{"name": "Flight"}],
    }


def _packet(hash_a="NEW_HASH_A", hash_b="bbb", variant_a=None):
    return {
        "contender_a": _contender("Goku", GOKU, hash_a, variant_a),
        "contender_b": _contender("Vegeta", VEGETA, hash_b),
        "profile_hashes": [hash_a, hash_b],
    }


def _smoke():
    return {
        "label": "Nerd Fight Referee Decision",
        "winner": "Goku",
        "loser": "Vegeta",
        "confidence": "high",
        "winner_probability": 0.85,
        "loser_probability": 0.15,
        "difficulty": "Low Diff",
        "matchup_card": [
            {"name": "Goku", "key_tools": ["Flight"], "best_route": "r", "risk": "x", "style": "s"},
            {"name": "Vegeta", "key_tools": ["Flight"], "best_route": "r", "risk": "x", "style": "s"},
        ],
    }


def _draft_rs(winner="Goku", difficulty="Mid Diff"):
    return {
        "quick_verdict": "Goku wins the early exchanges.",
        "phase_1": "Goku lands the first clean hit. Vegeta answers with a fast strike.",
        "phase_2": "Goku keeps the pressure on. Vegeta cannot find an opening.",
        "phase_3": "Goku ends it with one clean shot. It is a spark against a campfire.",
        "difficulty": difficulty,
        "confidence": "high",
        "predicted_winner": winner,
    }


def _live_decision(difficulty="Mid Diff"):
    return {
        "referee_structured": _draft_rs(difficulty=difficulty),
        "analyst_breakdown": "Goku outspeeds Vegeta.",
        "fight_verdict": {"winner": "Goku"},
        "diagnostics": {"fallback": False},
    }


def _stored_row(row_id=1, hash_a="OLD_HASH_A", hash_b="bbb", difficulty="Low Diff", **over):
    base = {
        "id": row_id,
        "fighter_a": GOKU,
        "form_a": "base",
        "fighter_b": VEGETA,
        "form_b": "base",
        "energy_equalization": False,
        "arena": "Neutral Dimensional Void",
        "prep_time": "Random Encounter",
        "prompt_version": PROMPT_VERSION,
        "profile_hash_a": hash_a,
        "profile_hash_b": hash_b,
        "verdict_winner": "Goku",
        "difficulty": difficulty,
        "confidence": "high",
        "draft_json": {
            "referee_structured_draft": _draft_rs(),
            "analyst_breakdown": "Goku outspeeds Vegeta.",
            "fight_verdict": {"winner": "Goku"},
            "diagnostics": {"engine_verdict": {"winner": "Goku", "loser": "Vegeta"}},
        },
        "rewritten_json": _draft_rs(),
        "hit_count": 6,
        "last_served_at": "2026-11-09T00:00:00Z",
        "created_at": "2026-11-09T00:00:00Z",
    }
    base.update(over)
    return base


class _FakePostgres:
    """asyncpg stand-in that applies the conflict clause in the SQL
    the code actually sends: DO NOTHING drops a conflicting insert,
    DO UPDATE replaces the conflicting row. fetchrow matches the full
    key (pair + forms + prompt version + both hashes), exactly like
    the production fetch."""

    KEY_COLS = (
        "fighter_a", "form_a", "fighter_b", "form_b",
        "energy_equalization", "arena", "prep_time", "prompt_version",
    )

    def __init__(self, rows=None):
        self.rows = [dict(r) for r in (rows or [])]
        self.executes = []
        self._next_id = max([r["id"] for r in self.rows], default=0) + 1

    def _pair_key(self, row):
        return tuple(row[c] for c in self.KEY_COLS)

    async def fetchrow(self, sql, *params):
        for r in self.rows:
            full = (
                r["fighter_a"], r["form_a"], r["fighter_b"], r["form_b"],
                r["energy_equalization"], r["arena"], r["prep_time"],
                r["prompt_version"], r["profile_hash_a"], r["profile_hash_b"],
            )
            if full == tuple(params):
                return dict(r)
        return None

    async def execute(self, sql, *params):
        self.executes.append((sql, params))
        text = " ".join(str(sql).split())
        if text.startswith("INSERT INTO cached_fight_results"):
            key = tuple(params[:8])
            existing = next(
                (r for r in self.rows if self._pair_key(r) == key), None
            )
            if existing is None:
                self.rows.append(
                    {
                        "id": self._next_id,
                        "fighter_a": params[0],
                        "form_a": params[1],
                        "fighter_b": params[2],
                        "form_b": params[3],
                        "energy_equalization": params[4],
                        "arena": params[5],
                        "prep_time": params[6],
                        "prompt_version": params[7],
                        "profile_hash_a": params[8],
                        "profile_hash_b": params[9],
                        "verdict_winner": params[10],
                        "difficulty": params[11],
                        "confidence": params[12],
                        "draft_json": json.loads(params[13]),
                        "rewritten_json": json.loads(params[14]),
                        "hit_count": 0,
                        "last_served_at": None,
                        "created_at": "now",
                    }
                )
                self._next_id += 1
                return "INSERT 0 1"
            if "DO NOTHING" in text:
                return "INSERT 0 0"
            if "DO UPDATE" in text:
                existing.update(
                    {
                        "profile_hash_a": params[8],
                        "profile_hash_b": params[9],
                        "verdict_winner": params[10],
                        "difficulty": params[11],
                        "confidence": params[12],
                        "draft_json": json.loads(params[13]),
                        "rewritten_json": json.loads(params[14]),
                        "hit_count": 0,
                        "last_served_at": None,
                        "created_at": "now",
                    }
                )
                return "INSERT 0 1"
            raise AssertionError("unknown conflict clause in store SQL")
        if text.startswith("UPDATE cached_fight_results"):
            for r in self.rows:
                if r["id"] == params[0]:
                    r["hit_count"] += 1
            return "UPDATE 1"
        raise AssertionError(f"unexpected SQL: {text[:60]}")


class _FakeDBCM:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False


async def _run_cached(conn, packet, difficulty="Mid Diff"):
    fake_judge = AsyncMock(return_value=_live_decision(difficulty))
    fake_rewrite = AsyncMock(return_value=(_draft_rs(difficulty=difficulty), {"model": "fake"}))
    with (
        patch.object(cached_judge, "connect_database", return_value=_FakeDBCM(conn)),
        patch.object(cached_judge, "rewrite_narration", new=fake_rewrite),
    ):
        out = await judge_fight_packet_cached(packet, _smoke(), judge_fn=fake_judge)
    return out, fake_judge, fake_rewrite


# --- upsert: the blocked class --------------------------------------


async def test_stale_row_is_replaced_on_recache():
    """Row 1 shape: same pair key, Goku's hash changed. The fresh
    result must replace the stale row in place (same id, hit count
    reset), and a repeat request must serve it as a hit."""
    conn = _FakePostgres([_stored_row()])
    packet = _packet(hash_a="NEW_HASH_A")
    _out, judge, _rewrite = await _run_cached(conn, packet)
    assert judge.await_count == 1
    assert len(conn.rows) == 1
    row = conn.rows[0]
    assert row["id"] == 1
    assert row["profile_hash_a"] == "NEW_HASH_A"
    assert row["difficulty"] == "Mid Diff"
    assert row["hit_count"] == 0
    assert row["last_served_at"] is None
    out2, judge2, _ = await _run_cached(conn, packet)
    assert judge2.await_count == 0
    assert out2["diagnostics"]["cache_hit"] is True
    assert out2["diagnostics"]["cache_row_id"] == 1
    assert conn.rows[0]["hit_count"] == 1


async def test_fresh_pair_still_inserts_normally():
    conn = _FakePostgres()
    _out, judge, _rewrite = await _run_cached(conn, _packet())
    assert judge.await_count == 1
    assert len(conn.rows) == 1
    assert conn.rows[0]["profile_hash_a"] == "NEW_HASH_A"
    assert conn.rows[0]["hit_count"] == 0


async def test_live_row_serves_without_rejudge():
    conn = _FakePostgres([_stored_row(hash_a="NEW_HASH_A")])
    out, judge, _rewrite = await _run_cached(conn, _packet(hash_a="NEW_HASH_A"))
    assert judge.await_count == 0
    assert out["diagnostics"]["cache_hit"] is True
    assert conn.rows[0]["hit_count"] == 7  # bumped from 6


async def test_recache_does_not_touch_other_pairs():
    other = _stored_row(
        row_id=2, fighter_a=SPAWN, fighter_b=BULMA,
        hash_a="spawn-hash", hash_b="bulma-hash",
    )
    conn = _FakePostgres([_stored_row(), other])
    await _run_cached(conn, _packet(hash_a="NEW_HASH_A"))
    assert conn.rows[1]["profile_hash_a"] == "spawn-hash"
    assert conn.rows[1]["hit_count"] == 6
    assert conn.rows[1]["difficulty"] == "Low Diff"


async def test_fetch_misses_stale_row_before_store():
    """The miss side of the block: the production fetch (full key
    incl. hashes) returns nothing when only a stale row exists."""
    conn = _FakePostgres([_stored_row()])
    key = cache_key_from_packet(_packet(hash_a="NEW_HASH_A"))
    assert key is not None
    row = await cached_judge._fetch_cached_row(conn, key)
    assert row is None


# --- audit: orphan vs blocked ---------------------------------------


def _audit_row(form_a="base", form_b="base", hash_a="aaa", hash_b="bbb", **over):
    base = {
        "id": 1,
        "fighter_a": GOKU,
        "form_a": form_a,
        "fighter_b": VEGETA,
        "form_b": form_b,
        "prompt_version": PROMPT_VERSION,
        "profile_hash_a": hash_a,
        "profile_hash_b": hash_b,
        "verdict_winner": "Goku",
        "difficulty": "Low Diff",
        "confidence": "high",
        "draft_json": {"referee_structured_draft": _draft_rs()},
        "rewritten_json": _draft_rs(),
        "hit_count": 0,
        "created_at": "2026-11-09T00:00:00Z",
    }
    base.update(over)
    return base


class _FakeAuditConn:
    """Dispatches audit_cache's four fetches by SQL content."""

    def __init__(self, rows, hashes, forms, names):
        self._rows = rows
        self._hashes = hashes
        self._forms = forms
        self._names = names

    async def fetch(self, sql, *params):
        text = " ".join(str(sql).split())
        if "FROM cached_fight_results ORDER BY id" in text:
            return [dict(r) for r in self._rows]
        if "profile_json->'variant'" in text:
            # asyncpg returns a jsonb column as a JSON *string*, not a
            # dict -- the fake must match production, or the tests pass
            # while the audit silently reports 0 orphaned live.
            return [
                {
                    "character_id": k,
                    "variant": json.dumps(v) if isinstance(v, dict) else v,
                }
                for k, v in self._forms.items()
            ]
        if "FROM character_profiles" in text:
            return [
                {"character_id": k, "profile_hash": v}
                for k, v in self._hashes.items()
            ]
        if "FROM characters" in text:
            return [{"id": k, "canonical_name": v} for k, v in self._names.items()]
        raise AssertionError(f"unexpected audit SQL: {text[:80]}")


def _audit_conn(rows, hashes, forms):
    names = {GOKU: "Goku", VEGETA: "Vegeta"}
    return _FakeAuditConn(rows, hashes, forms, names)


async def test_audit_blocked_row_is_stale_not_orphaned():
    """Same forms, changed hash: the upsert will replace it on the
    next fight -- it stays on the stale list."""
    row = _audit_row()
    conn = _audit_conn(
        [row],
        {GOKU: "aaa", VEGETA: "DIFFERENT"},
        {GOKU: {"default_variant": True}, VEGETA: {"default_variant": True}},
    )
    out = await audit_cache(conn, rejudge=False)
    assert [r["row_id"] for r in out["stale"]] == [1]
    assert out["orphaned"] == []


async def test_audit_form_drifted_row_is_orphaned_not_stale():
    """Stored form base, live form 'VS Battles Wiki interpretation':
    no live request can produce this row's key -- orphaned."""
    row = _audit_row()
    conn = _audit_conn(
        [row],
        {GOKU: "CHANGED", VEGETA: "bbb"},
        {
            GOKU: {"variant_name": "VS Battles Wiki interpretation", "default_variant": False},
            VEGETA: {"default_variant": True},
        },
    )
    out = await audit_cache(conn, rejudge=False)
    assert out["stale"] == []
    assert [r["row_id"] for r in out["orphaned"]] == [1]
    assert any("orphaned_form_a" in f for f in out["orphaned"][0]["orphan"])


async def test_audit_hash_clean_form_drifted_row_is_orphaned():
    """Row-31 shape: hashes match live, but the stored form drifted.
    The row is orphaned even though nothing is hash-stale -- orphan
    detection must run on every row, not only hash-stale ones."""
    row = _audit_row()
    conn = _audit_conn(
        [row],
        {GOKU: "aaa", VEGETA: "bbb"},
        {
            GOKU: {"variant_name": "VS Battles Wiki interpretation", "default_variant": False},
            VEGETA: {"default_variant": True},
        },
    )
    out = await audit_cache(conn, rejudge=False)
    assert out["stale"] == []
    assert [r["row_id"] for r in out["orphaned"]] == [1]


async def test_audit_live_row_in_neither_list():
    row = _audit_row()
    conn = _audit_conn(
        [row],
        {GOKU: "aaa", VEGETA: "bbb"},
        {GOKU: {"default_variant": True}, VEGETA: {"default_variant": True}},
    )
    out = await audit_cache(conn, rejudge=False)
    assert out["stale"] == []
    assert out["orphaned"] == []


async def test_audit_missing_fighter_stays_stale_not_orphaned():
    """No live form exists for a missing fighter, so it cannot be
    called orphaned -- stale_check's not_in_db finding stands."""
    row = _audit_row()
    conn = _audit_conn(
        [row],
        {GOKU: "aaa"},
        {GOKU: {"default_variant": True}},
    )
    out = await audit_cache(conn, rejudge=False)
    assert [r["row_id"] for r in out["stale"]] == [1]
    assert out["orphaned"] == []


def test_orphan_check_pure():
    live = {
        GOKU: "VS Battles Wiki interpretation",
        VEGETA: "base",
    }
    assert orphan_check(_audit_row(), live) == [
        "orphaned_form_a:stored=base live=VS Battles Wiki interpretation"
    ]
    assert orphan_check(_audit_row(form_a="VS Battles Wiki interpretation"), live) == []
    assert orphan_check(_audit_row(), {}) == []


def test_stale_check_unchanged_for_form_drift():
    """stale_check itself is hash/prompt only: form drift still shows
    as stale_hash there -- the orphan split happens in audit_cache."""
    live = {GOKU: "DIFFERENT", VEGETA: "bbb"}
    assert any(f.startswith("stale_hash_a:") for f in stale_check(_audit_row(), live))


# --- runner renders the orphaned section ----------------------------


def _results(orphaned, stale):
    return {
        "date": "2026-11-28",
        "generated_at": "2026-11-28T00:00:00Z",
        "cache": {
            "rows_checked": 2,
            "checker_failed": [],
            "stale": stale,
            "orphaned": orphaned,
            "disagreements": [],
            "rejudge_errors": [],
            "est_cost_usd": 0.0,
        },
        "profiles": {
            "top_n": 20,
            "ranked_total": 0,
            "audited": [],
            "flagged": [],
            "unresolved": [],
            "clean": 0,
        },
        "counts": {
            "cache_rows_checked": 2,
            "cache_checker_failed": 0,
            "cache_stale": len(stale),
            "cache_orphaned": len(orphaned),
            "cache_rejudged": 0,
            "cache_disagreements": 0,
            "cache_rejudge_errors": 0,
            "profiles_ranked": 0,
            "profiles_audited": 0,
            "profiles_unresolved": 0,
            "profiles_flagged": 0,
            "profiles_clean": 0,
        },
    }


def test_report_renders_orphaned_section():
    orphaned = [
        {
            "row_id": 1,
            "pair": f"{GOKU} vs {VEGETA}",
            "findings": ["stale_hash_a:mixed-crossover-icons-goku"],
            "orphan": ["orphaned_form_a:stored=base live=VS Battles Wiki interpretation"],
        }
    ]
    text = format_report(_results(orphaned, []))
    assert "## Orphaned cache rows" in text
    assert "Cache orphaned rows: 1" in text
    assert "orphaned_form_a:stored=base live=VS Battles Wiki interpretation" in text


def test_report_renders_no_orphans():
    text = format_report(_results([], []))
    assert "## Orphaned cache rows" in text
    assert "Cache orphaned rows: 0" in text
