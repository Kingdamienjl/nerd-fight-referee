"""Proactive automated production duels with Discord Webhook broadcasting.

Fight path is the standard serving path (smoke -> stomp prefilter ->
cache-first judge), so an already-cached pair serves instantly with zero
Ollama/VRAM load and a new pair judges live once, then stores for the
next asker. Stomps are never cached, by the same rule as the Discord
and web call sites.
"""
import argparse
import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from battlebot.common.db import connect_database
from battlebot.fight.cached_judge import judge_fight_packet_cached
from battlebot.fight.decision_formatter import fighter_cards
from battlebot.fight.llm_judge import judge_fight_packet
from battlebot.fight.personality import details
from battlebot.fight.smoke_judge import smoke_judge_packet
from battlebot.fight.tier_utils import maybe_stomp_decision
from battlebot.profiles.fight_packet import build_fight_packet
from battlebot.web.webhook import build_discord_webhook_payload, dispatch_discord_webhook

LOGGER = logging.getLogger(__name__)


def _webhook_decision(decision: dict) -> dict:
    """Attach ``fighter_cards`` for the Discord webhook payload.

    The webhook reads top-level ``fighter_cards``; the raw judge decision
    carries the cards nested at ``diagnostics.engine_verdict.matchup_card``
    (live/cache path) or top-level ``matchup_card`` (stomp prefilter).
    Deriving them here keeps the verdict/cache path untouched.
    """
    cards = decision.get("fighter_cards")
    if not cards:
        diagnostics = decision.get("diagnostics") or {}
        engine = diagnostics.get("engine_verdict") or {}
        cards = fighter_cards(engine) or fighter_cards(decision)
    if not cards:
        return decision
    return {**decision, "fighter_cards": cards}

def _is_fallback_decision(decision: dict) -> bool:
    """True when the judge fell back to a deterministic verdict (no LLM).

    Stomps and cache hits both carry ``diagnostics.fallback == False``;
    only a genuine LLM failure produces True, so this never blocks a
    stomp or a cached real fight.
    """
    return bool((decision.get("diagnostics") or {}).get("fallback"))


async def get_random_or_curated_pair(connection):
    """Fetch an interesting random pair of battle-eligible characters or fallback to classics."""
    try:
        rows = await connection.fetch("""
            SELECT canonical_name 
            FROM characters 
            WHERE id IN (
                SELECT character_id 
                FROM character_profiles 
                WHERE battle_eligible = true
            )
            ORDER BY RANDOM() 
            LIMIT 2;
        """)
        if len(rows) >= 2:
            return (rows[0]["canonical_name"], rows[1]["canonical_name"])
    except Exception as exc:
        LOGGER.warning("Could not sample random fighters from DB: %s", exc)

    return ("Son Goku", "Vegeta")


async def run(args):
    curated_pairs = [("Batman", "Superman"), ("Son Goku", "Vegeta")]
    webhook_url = os.getenv("DISCORD_WEBHOOK_URL")

    while True:
        report = []
        async with connect_database(None) as connection:
            # Alternate between curated clashes and random battle-ready match-ups
            sampled_pair = await get_random_or_curated_pair(connection)
            run_pairs = [sampled_pair] if args.loop else curated_pairs

            for first, second in run_pairs:
                LOGGER.info("Simulating clash: %s vs %s", first, second)
                packet = await build_fight_packet(connection, first, second)
                if packet.get("errors"):
                    report.append({"pair": [first, second], "profile_errors": packet["errors"]})
                    continue
                smoke_result = smoke_judge_packet(packet)
                stomp_decision = maybe_stomp_decision(packet)
                if stomp_decision is not None:
                    decision = stomp_decision
                    LOGGER.info("Stomp prefilter: %s vs %s (no LLM calls)", first, second)
                else:
                    decision = await judge_fight_packet_cached(
                        packet, smoke_result, judge_fn=judge_fight_packet
                    )
                    if (decision.get("diagnostics") or {}).get("cache_hit"):
                        LOGGER.info(
                            "Cache hit: %s vs %s (row %s)",
                            first,
                            second,
                            (decision.get("diagnostics") or {}).get("cache_row_id"),
                        )
                sections = details(decision, packet)
                decision["sections"] = sections
                report.append({
                    "pair": [first, second],
                    "decision": decision,
                    "sections": sections,
                    "profile_hashes": packet.get("profile_hashes")
                })

                # Fallback verdicts are never published: a deterministic
                # verdict is not a real fight, and posting it as one
                # misleads the channel. The report file written below
                # still records it, so the canary signal is kept.
                if _is_fallback_decision(decision):
                    LOGGER.warning(
                        "Skipping Discord dispatch: fallback verdict for %s vs %s (reason=%s)",
                        first,
                        second,
                        (decision.get("diagnostics") or {}).get("fallback_reason"),
                    )
                elif webhook_url:
                    try:
                        payload = build_discord_webhook_payload(
                            _webhook_decision(decision),
                            contender_a_name=first,
                            contender_b_name=second,
                            custom_note=f"??? **NEW SIMULATED MATCHUP**: `{first}` vs `{second}`!",
                        )
                        res = await dispatch_discord_webhook(webhook_url, payload)
                        LOGGER.info("Dispatched fight to Discord webhook: %s", res)
                    except Exception as exc:
                        LOGGER.error("Failed to dispatch duel result to Discord: %s", exc)

        output = Path("data/mock_duels")
        output.mkdir(parents=True, exist_ok=True)
        path = output / (datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + ".json")
        path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print(json.dumps({"report": str(path), "pairs": len(report), "results": [
            {"pair": r["pair"], "profile_errors": bool(r.get("profile_errors")),
             "diagnostics": r.get("decision", {}).get("diagnostics")} for r in report]}), flush=True)

        if not args.loop:
            return
        await asyncio.sleep(max(300, args.interval))


def main():
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--interval", type=int, default=1800)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
