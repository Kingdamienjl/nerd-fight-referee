"""Automated enriched profile harvester.

Phase 2A intentionally keeps this module self-contained. It can read a CSV roster,
look up source metadata from AniList, optional IGDB, and MediaWiki-compatible APIs,
cache raw API responses under ``data/cache``, and write enriched YAML profile drafts.

It does not import profiles into Postgres, implement /fight, call the battle referee,
or perform any live Discord/worker behavior.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import os
import re
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from battlebot.profiles import yaml_io
from battlebot.profiles.variants import variant_metadata
from battlebot.schemas.profile import CharacterProfile

try:
    import mwparserfromhell
    _HAS_MWPARSE = True
except ImportError:
    mwparserfromhell = None
    _HAS_MWPARSE = False

import mwclient
import mwclient.errors
import requests
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
    wait_random,
)

DEFAULT_MEDIAWIKI_API = "https://vsbattles.fandom.com/api.php"
ANILIST_GRAPHQL_URL = "https://graphql.anilist.co"
IGDB_TOKEN_URL = "https://id.twitch.tv/oauth2/token"
IGDB_CHARACTER_URL = "https://api.igdb.com/v4/characters"

CORE_FIELDS = ("attack_potency", "speed", "durability", "powers_and_abilities")
POWER_SCALE_FIELDS = (
    "tier",
    "attack_potency",
    "speed",
    "lifting_strength",
    "striking_strength",
    "durability",
    "stamina",
    "range",
    "intelligence",
)
REQUIRED_POWER_FIELDS = ("attack_potency", "speed", "durability")

FIELD_ALIASES = {
    "origin": "origin",
    "tier": "tier",
    "keys": "keys",
    "key": "keys",
    "forms": "keys",
    "form": "keys",
    "attack potency": "attack_potency",
    "attack": "attack_potency",
    "ap": "attack_potency",
    "attack power": "attack_potency",
    "destructive capacity": "attack_potency",
    "attack_potency": "attack_potency",
    "speed": "speed",
    "lifting strength": "lifting_strength",
    "ls": "lifting_strength",
    "lifting_strength": "lifting_strength",
    "striking strength": "striking_strength",
    "ss": "striking_strength",
    "striking_strength": "striking_strength",
    "durability": "durability",
    "durability level": "durability",
    "stamina": "stamina",
    "range": "range",
    "standard equipment": "standard_equipment",
    "equipment": "standard_equipment",
    "notable equipment": "standard_equipment",
    "weapons": "standard_equipment",
    "standard_equipment": "standard_equipment",
    "intelligence": "intelligence",
    "weaknesses": "weaknesses",
    "weakness": "weaknesses",
    "powers and abilities": "powers_and_abilities",
    "powers & abilities": "powers_and_abilities",
    "powers": "powers_and_abilities",
    "abilities": "powers_and_abilities",
    "p&a": "powers_and_abilities",
    "p & a": "powers_and_abilities",
    "powers/abilities": "powers_and_abilities",
    "powers / abilities": "powers_and_abilities",
    "powers_and_abilities": "powers_and_abilities",
}

DELIMITERLESS_FIELD_LABELS = (
    "Attack Potency",
    "AP",
    "Speed",
    "Durability",
    "Powers and Abilities",
    "Powers/Abilities",
    "Abilities",
    "Tier",
    "Stamina",
    "Range",
    "Weaknesses",
)

KEYWORD_RULES = {
    "biological_possession": ["possession", "possess", "host body", "parasite", "symbiote"],
    "armor_intrusion": ["infiltrate armor", "inside armor", "bypass armor", "armor intrusion"],
    "powered_armor": ["powered armor", "armor suit", "exoskeleton", "iron man armor"],
    "technology_dependency": ["technology", "computer", "software", "machine", "device"],
    "pilot_dependency": ["pilot", "operator", "remote controlled", "requires user"],
    "sonic_attack": ["sonic", "sound wave", "vibration", "ultrasonic"],
    "heat_attack": ["heat", "fire", "flame", "thermal", "plasma"],
    "sonic_or_heat_interaction": ["sonic", "sound", "heat", "fire", "flame"],
    "reality_warping": ["reality warping", "alter reality", "rewrite reality"],
    "time_manipulation": ["time stop", "time travel", "time manipulation", "temporal"],
    "dimensional_travel": ["dimensional travel", "dimension", "portal", "teleport"],
    "battlefield_relocation": ["battlefield", "relocate", "teleport", "banish", "portal"],
    "native_scope_limited": ["native realm", "own realm", "home dimension", "limited to"],
    "artifact_dependency": ["artifact", "relic", "gem", "stone", "amulet"],
    "resource_dependency": ["energy source", "battery", "fuel", "mana", "stamina"],
    "mind_control": ["mind control", "telepathy", "hypnosis", "brainwash"],
    "soul_attack": ["soul", "spirit", "spiritual", "soul manipulation"],
    "regeneration": ["regeneration", "regenerate", "healing factor", "heal rapidly"],
    "technology_hacking": ["hack", "hacking", "cyber", "network", "override"],
    "summoning": ["summon", "summoning", "familiar", "minion", "servant"],
}

SCOPE_DEPENDENCY_RULES = {
    "native_realm_only": ["native realm", "home realm", "own dimension"],
    "requires_artifact": ["artifact", "relic", "stone", "gem", "amulet"],
    "requires_contact": ["contact", "touch", "physical contact", "grab"],
    "requires_energy_source": ["energy source", "battery", "fuel", "mana"],
    "requires_summon": ["summon", "familiar", "servant", "minion"],
    "battlefield_dependent": ["battlefield", "terrain", "environment", "arena"],
    "dimensional_scope": ["dimension", "realm", "universe", "plane"],
    "range_limit": ["range", "distance", "meters", "kilometers", "line of sight"],
}


@dataclass(frozen=True)
class RosterRow:
    category: str
    franchise: str
    name: str
    aliases: list[str] = field(default_factory=list)
    wiki_title: str | None = None
    wiki_url: str | None = None
    wiki_page_id: str | None = None

    def __post_init__(self):
        if self.wiki_page_id is not None and not re.fullmatch(r"[1-9][0-9]*", str(self.wiki_page_id)):
            raise ValueError("wiki_page_id must be a positive MediaWiki page ID")


@dataclass
class HarvestResult:
    row: RosterRow
    output_path: Path | None
    status: str
    errors: list[str] = field(default_factory=list)


@dataclass
class QueueCycleSummary:
    roster_rows: int = 0
    completed: int = 0
    needs_review: int = 0
    pending: int = 0
    processed_this_cycle: int = 0
    generated_this_cycle: int = 0
    needs_review_this_cycle: int = 0
    failed_this_cycle: int = 0
    revid_checked: int = 0
    revid_skipped: int = 0
    revid_changed: int = 0
    rc_injected: int = 0


class RawCache:
    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cooldowns_path = self.cache_dir / "_cooldowns.json"

    def cache_key(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
    ) -> str:
        payload = {
            "method": method.upper(),
            "url": url,
            "params": params or {},
            "body": body,
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=True, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def path_for(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def read(self, key: str) -> dict[str, Any] | None:
        path = self.path_for(key)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def write(
        self,
        key: str,
        *,
        method: str,
        url: str,
        status: int,
        headers: dict[str, str],
        body: Any,
        source_type: str,
    ) -> dict[str, Any]:
        record = {
            "cache_key": key,
            "method": method.upper(),
            "url": url,
            "source_type": source_type,
            "status": status,
            "headers": dict(headers),
            "body": body,
            "retrieved_at": now_iso(),
            "response_hash": stable_hash(body),
        }
        self.path_for(key).write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
        return record

    def load_cooldowns(self) -> dict[str, float]:
        if not self.cooldowns_path.exists():
            return {}
        return json.loads(self.cooldowns_path.read_text(encoding="utf-8"))

    def set_cooldown(self, host: str, until_epoch: float) -> None:
        cooldowns = self.load_cooldowns()
        cooldowns[host] = until_epoch
        self.cooldowns_path.write_text(json.dumps(cooldowns, indent=2, sort_keys=True), encoding="utf-8")

    async def wait_for_cooldown(self, host: str, min_interval: float) -> None:
        cooldowns = self.load_cooldowns()
        now = time.time()
        wait_until = max(cooldowns.get(host, 0), now + max(0, min_interval))
        wait_seconds = wait_until - now
        if wait_seconds > 0:
            await asyncio.sleep(wait_seconds)


class HttpClient:
    def __init__(
        self,
        *,
        cache: RawCache,
        user_agent: str,
        min_interval_seconds: float,
        use_cache: bool,
    ) -> None:
        self.cache = cache
        self.user_agent = user_agent
        self.min_interval_seconds = min_interval_seconds
        self.use_cache = use_cache

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        data_body: str | None = None,
        headers: dict[str, str] | None = None,
        source_type: str,
    ) -> dict[str, Any]:
        import aiohttp

        request_body = json_body if json_body is not None else data_body
        cache_key = self.cache.cache_key(method, url, params=params, body=request_body)
        cached = self.cache.read(cache_key)
        if cached and self.use_cache and 200 <= int(cached.get("status", 200)) < 300:
            return cached

        host = urlparse(url).netloc
        await self.cache.wait_for_cooldown(host, self.min_interval_seconds)

        request_headers = {"User-Agent": self.user_agent, **(headers or {})}
        timeout = aiohttp.ClientTimeout(total=8, connect=3, sock_connect=3, sock_read=5)
        async with aiohttp.ClientSession(headers=request_headers, timeout=timeout) as session, session.request( method, url, params=params, json=json_body, data=data_body, ) as response:
            text = await response.text()
            if response.status == 429:
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                self.cache.set_cooldown(host, time.time() + retry_after)
            try:
                body = json.loads(text)
            except json.JSONDecodeError:
                body = {"text": text}
            record = self.cache.write(
                cache_key,
                method=method,
                url=str(response.url),
                status=response.status,
                headers=dict(response.headers),
                body=body,
                source_type=source_type,
            )
            if response.status >= 400:
                raise RuntimeError(f"{source_type} request failed: HTTP {response.status}")
            return record


def _mediawiki_error_retryable(exc: BaseException) -> bool:
    """Decide whether a MediaWiki fetch failure is worth retrying.

    Transient network problems (timeouts, connection errors) and HTTP 5xx
    responses are retried. HTTP 4xx responses (bad title, bad revision,
    permission denied, ...) are never retried.
    """
    if isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        return True
    if isinstance(exc, requests.exceptions.HTTPError):
        response = exc.response
        status = response.status_code if response is not None else 0
        return 500 <= status < 600
    # mwclient already retried internally; still transient, worth another
    # attempt under the tenacity backoff.
    return isinstance(exc, mwclient.errors.MaximumRetriesExceeded)


mediawiki_retry = retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=30) + wait_random(0, 2),
    retry=retry_if_exception(_mediawiki_error_retryable),
    reraise=True,
)


class MediaWikiClient:
    """MediaWiki api.php fetch layer built on mwclient.

    Replaces the hand-rolled MediaWiki request code: mwclient wraps API
    errors and handles its own transport retries, while tenacity adds
    exponential backoff + jitter across attempts (3 total) for transient
    failures. Returns the same RawCache record shape as
    HttpClient.request_json so callers are unchanged.

    mwclient is synchronous, so network calls run in a worker thread via
    asyncio.to_thread to keep the harvester event loop free.
    """

    def __init__(
        self,
        *,
        cache: RawCache,
        user_agent: str,
        min_interval_seconds: float,
        use_cache: bool,
    ) -> None:
        self.cache = cache
        self.user_agent = user_agent
        self.min_interval_seconds = min_interval_seconds
        self.use_cache = use_cache
        self._sites: dict[str, mwclient.Site] = {}

    def _site_for(self, api_url: str) -> mwclient.Site:
        parsed = urlparse(api_url)
        path = parsed.path
        path = path.removesuffix("api.php")
        if not path.endswith("/"):
            path += "/"
        site_key = f"{parsed.scheme}://{parsed.netloc}{path}"
        site = self._sites.get(site_key)
        if site is None:
            site = mwclient.Site(
                parsed.netloc,
                path=path,
                scheme=parsed.scheme or "https",
                # Keep mwclient's own retry loop short; tenacity owns the
                # retry policy (3 attempts, exponential backoff + jitter).
                max_retries=1,
                connection_options={"timeout": (3, 8)},
                clients_useragent=self.user_agent,
            )
            self._sites[site_key] = site
        return site

    @mediawiki_retry
    def _api_get(self, api_url: str, params: dict[str, Any]) -> dict[str, Any]:
        site = self._site_for(api_url)
        action = str(params.get("action", "query"))
        call_params = {key: value for key, value in params.items() if key != "action"}
        try:
            result = site.api(action, "GET", **call_params)
        except mwclient.errors.APIError as exc:
            raise RuntimeError(
                f"mediawiki request failed: API error {exc.code}: {exc.info}"
            ) from exc
        if not isinstance(result, dict):
            raise RuntimeError("mediawiki request failed: unexpected API response")  # noqa: TRY004 -- _api_get reports failures as RuntimeError by contract
        return result

    async def request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        source_type: str,
    ) -> dict[str, Any]:
        cache_key = self.cache.cache_key(method, url, params=params, body=None)
        cached = self.cache.read(cache_key)
        if cached and self.use_cache and 200 <= int(cached.get("status", 200)) < 300:
            return cached

        host = urlparse(url).netloc
        await self.cache.wait_for_cooldown(host, self.min_interval_seconds)

        try:
            body = await asyncio.to_thread(self._api_get, url, params or {})
        except requests.exceptions.HTTPError as exc:
            response = exc.response
            status = response.status_code if response is not None else 0
            if status == 429 and response is not None:
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                self.cache.set_cooldown(host, time.time() + retry_after)
            raise RuntimeError(f"{source_type} request failed: HTTP {status}") from exc

        record = self.cache.write(
            cache_key,
            method=method,
            url=url,
            status=200,
            headers={"X-Fetch-Layer": "mwclient/0.11.0"},
            body=body,
            source_type=source_type,
        )
        return record


class ProfileHarvester:
    def __init__(
        self,
        *,
        http: HttpClient,
        mediawiki_api: str,
        output_dir: Path,
        needs_review_dir: Path,
        force: bool,
        debug_extract: bool,
    ) -> None:
        self.http = http
        self.mediawiki_api = mediawiki_api
        self.output_dir = output_dir
        self.needs_review_dir = needs_review_dir
        self.force = force
        self.debug_extract = debug_extract
        self.mw = MediaWikiClient(
            cache=http.cache,
            user_agent=http.user_agent,
            min_interval_seconds=http.min_interval_seconds,
            use_cache=http.use_cache,
        )

    async def harvest_row(self, row: RosterRow) -> HarvestResult:
        errors: list[str] = []
        profile_path = profile_output_path(self.output_dir, row)
        review_path = profile_output_path(self.needs_review_dir, row)

        if not self.force and (profile_path.exists() or review_path.exists()):
            return HarvestResult(row=row, output_path=profile_path, status="skipped_existing")

        anilist_identity = await safe_call(
            lambda: self.fetch_anilist_identity(row),
            errors,
            f"AniList lookup failed for {row.name}",
        )
        igdb_identity = await safe_call(
            lambda: self.fetch_igdb_identity(row),
            errors,
            f"IGDB lookup failed for {row.name}",
        )
        wiki_source = await safe_call(
            lambda: self.fetch_mediawiki_source(row),
            errors,
            f"MediaWiki lookup failed for {row.name}",
        )

        profile = build_profile(
            row=row,
            anilist_identity=anilist_identity,
            igdb_identity=igdb_identity,
            wiki_source=wiki_source,
            errors=errors,
        )
        # Export only versions whose source supplies explicit ability blocks and aligned stats.
        if wiki_source and not (profile.get("variant") or {}).get("variant_name"):
            from dataclasses import replace

            from battlebot.harvest.version_scope import (
                scope_extracted_fields,
                shared_block_sections,
            )
            for form in (profile.get("forms") or [])[:16]:
                key = form.get("name") or ""
                scoped_fields = scope_extracted_fields(
                    wiki_source.get("fields") or {}, key, inherit_shared_block=True
                )
                if not scoped_fields:
                    continue
                scoped_name = f"{row.name} ({key})"
                if len(scoped_name.encode("utf-8")) > MAX_PROFILE_NAME_BYTES:
                    # The form key is a pasted skill description, not a
                    # form name (the Vandalieu/Kamen Rider poison class).
                    # Skip the variant visibly instead of writing a
                    # profile whose name blows up the import index.
                    errors.append(f"skipped_oversized_form_key:{key[:80]}")
                    continue
                scoped_row = replace(row, name=scoped_name, aliases=[])
                scoped_source = {**wiki_source, "fields": scoped_fields}
                scoped = build_profile(row=scoped_row, anilist_identity=anilist_identity, igdb_identity=igdb_identity, wiki_source=scoped_source, errors=errors)
                scoped["variant"].update(source_key=key, evidence_scoped=True)
                if shared_block_sections(wiki_source.get("fields") or {}, key):
                    scoped["variant"]["scope_provenance"] = (
                        "shared_block_inherited_v1"
                    )
                scoped["profile_hash"] = stable_hash_without_profile_hash(scoped)
                target = profile_output_path(self.output_dir if scoped["battle_eligible"] else self.needs_review_dir, scoped_row)
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    write_yaml(target, scoped)
        if self.debug_extract:
            print_extraction_debug(wiki_source, profile)

        destination = profile_path if profile["battle_eligible"] else review_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        profile["profile_hash"] = stable_hash_without_profile_hash(profile)
        write_yaml(destination, profile)
        return HarvestResult(row=row, output_path=destination, status=profile["status"], errors=errors)

    async def fetch_anilist_identity(self, row: RosterRow) -> dict[str, Any] | None:
        if row.category.lower() not in {"anime", "manga"}:
            return None
        query = """
        query($search: String) {
          Character(search: $search) {
            id
            name { full native alternative }
            image { large }
            siteUrl
            media(perPage: 10) {
              nodes {
                id
                type
                title { romaji english native }
                siteUrl
              }
            }
          }
        }
        """
        record = await self.http.request_json(
            "POST",
            ANILIST_GRAPHQL_URL,
            json_body={"query": query, "variables": {"search": row.name}},
            source_type="anilist",
        )
        return record["body"].get("data", {}).get("Character")

    async def fetch_igdb_identity(self, row: RosterRow) -> dict[str, Any] | None:
        if row.category.lower() != "game":
            return None

        client_id = os.getenv("IGDB_CLIENT_ID")
        access_token = os.getenv("IGDB_ACCESS_TOKEN")
        client_secret = os.getenv("IGDB_CLIENT_SECRET")
        if not client_id:
            return None
        if not access_token and client_secret:
            token_record = await self.http.request_json(
                "POST",
                IGDB_TOKEN_URL,
                params={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "client_credentials",
                },
                source_type="igdb_oauth",
            )
            access_token = token_record["body"].get("access_token")
        if not access_token:
            return None

        body = f'search "{row.name}"; fields name,slug,url; limit 5;'
        record = await self.http.request_json(
            "POST",
            IGDB_CHARACTER_URL,
            data_body=body,
            headers={
                "Client-ID": client_id,
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
                "Content-Type": "text/plain",
            },
            source_type="igdb",
        )
        return record["body"][0] if isinstance(record["body"], list) and record["body"] else None

    async def fetch_mediawiki_source(self, row: RosterRow) -> dict[str, Any] | None:
        title = row.wiki_title or title_from_wiki_url(row.wiki_url) or row.name
        api_url = mediawiki_api_from_url(row.wiki_url) or self.mediawiki_api
        params = {
            "action": "query",
            "format": "json",
            "formatversion": "2",
            "prop": "revisions|info",
            "inprop": "url",
            "rvprop": "ids|timestamp|content",
            "rvslots": "main",
        }
        if row.wiki_page_id:
            # Titles can be reused for a different fighter/version after a move.
            # A known page ID is authoritative; don't follow it to another page.
            params["pageids"] = str(row.wiki_page_id)
        else:
            params.update({"titles": title, "redirects": "1"})
        record = await self.mw.request_json(
            "GET",
            api_url,
            params=params,
            source_type="mediawiki",
        )
        pages = record["body"].get("query", {}).get("pages", [])
        if not pages:
            return None
        page = pages[0]
        if "missing" in page or "invalid" in page:
            return None
        if row.wiki_page_id and str(page.get("pageid")) != str(row.wiki_page_id):
            raise ValueError("MediaWiki returned a different page than the pinned source")
        revision = first_revision(page)
        content = revision_content(revision)
        if not content or not revision.get("revid"):
            return None
        fields = extract_vsbattles_fields(content)
        parse_record = None
        parse_text = ""
        # [fallback-chain] Round 2: leak/weak-parse escalation chain
        # mwparserfromhell -> wikitextparser -> rendered HTML -> LLM (env-gated).
        # Fully defensive: any failure leaves the step-1 fields intact.
        parser_used = "mwparserfromhell"  # [fallback-chain]
        extraction_method = "parser"  # [fallback-chain]
        _chain_holder: dict[str, Any] = {}  # [fallback-chain]

        async def _chain_fetch_rendered_html() -> str:  # [fallback-chain]
            # Raw HTML: the fallback chain's BeautifulSoup step needs real tags.  # [fallback-chain]
            record = await self.fetch_mediawiki_parse(api_url, revision["revid"])  # [fallback-chain]
            _chain_holder["record"] = record  # [fallback-chain]
            return raw_html_from_parse(record["body"])  # [fallback-chain]

        # step-1 fields and defaults stand  # [fallback-chain]
        with suppress(Exception):  # [fallback-chain]
            from battlebot.harvest import (
                fallback_parsers as _fp,  # [fallback-chain] deferred: avoids import cycle
            )
            _chain = await _fp.run_parse_fallback_chain(  # [fallback-chain]
                wikitext=content,  # [fallback-chain]
                title=title,  # [fallback-chain]
                first_pass_fields=fields,  # [fallback-chain]
                fetch_rendered_html=_chain_fetch_rendered_html,  # [fallback-chain]
            )  # [fallback-chain]
            fields = _chain["fields"]  # [fallback-chain]
            parser_used = _chain["parser_used"]  # [fallback-chain]
            extraction_method = _chain["extraction_method"]  # [fallback-chain]
            if _chain["used_rendered_html"]:  # [fallback-chain]
                parse_record = _chain_holder.get("record")  # [fallback-chain]
                parse_text = rendered_text_from_parse(parse_record["body"]) if parse_record else ""  # [fallback-chain]
        return {
            "source_id": source_id("mediawiki", page.get("pageid"), title),
            "title": page.get("title") or title,
            "full_url": page.get("fullurl") or row.wiki_url or "",
            "page_id": str(page.get("pageid") or ""),
            "revision_id": str(revision.get("revid") or ""),
            "revision_timestamp": revision.get("timestamp"),
            "retrieved_at": record["retrieved_at"],
            "cache_key": record["cache_key"],
            "parse_cache_key": parse_record["cache_key"] if parse_record else None,
            "api_url": api_url,
            "parser_used": parser_used,  # [fallback-chain]
            "extraction_method": extraction_method,  # [fallback-chain]
            "raw_content": content,
            "parse_text": parse_text,
            "fields": fields,
        }

    async def fetch_mediawiki_parse(self, api_url: str, revision_id: int | str) -> dict[str, Any]:
        params = {
            "action": "parse",
            "oldid": str(revision_id),
            "prop": "text|sections|revid",
            "format": "json",
            "formatversion": "2",
        }
        record = await self.mw.request_json(
            "GET",
            api_url,
            params=params,
            source_type="mediawiki_parse",
        )
        if str(record.get("body", {}).get("parse", {}).get("revid", "")) != str(revision_id):
            raise ValueError("Rendered MediaWiki response does not match source revision")
        return record


def _looks_like_extraction_stub(raw: str) -> bool:
    """True when a non-empty P&A field is a tabber stub, not abilities.

    Spawn's whole field was the 18-char tab header 'Pre-Metamorphosis='.
    Any surviving template/tabber markup in the field, or a field that
    is nothing but a bare tab name, means the extractor could not unwrap
    the section -- the profile must say so, not land a stub ability.
    """
    if not raw or not raw.strip():
        return False
    s = raw.strip()
    if re.search(r"\{\{|\}\}|#tag:|\btabber\b|\b(?:Border|Scroll|Visible|Padding|Content)\s*=|\|-\|", s, re.IGNORECASE):
        return True
    return bool(re.match(r"^[A-Za-z][A-Za-z0-9 /&\-'\u2019]*\s*=\s*$", s))


def build_profile(
    *,
    row: RosterRow,
    anilist_identity: dict[str, Any] | None,
    igdb_identity: dict[str, Any] | None,
    wiki_source: dict[str, Any] | None,
    errors: list[str],
) -> dict[str, Any]:
    extracted = wiki_source.get("fields", {}) if wiki_source else {}
    tags, scopes, dependencies = enrich_metadata(extracted)
    sources = build_sources(anilist_identity, igdb_identity, wiki_source)
    mediawiki_source_ids = [
        source["id"] for source in sources if source.get("source_type") == "mediawiki"
    ]
    claims = build_claims(extracted, sources)
    abilities = list_items_from_text(
        "powers_and_abilities",
        extracted.get("powers_and_abilities"),
        source_ids=mediawiki_source_ids,
        inherited_tags=tags,
        inherited_dependencies=dependencies,
        inherited_scope_limitations=scopes.get("scope_limitations", []),
    )
    resistances = [item for item in abilities if re.match(r"(?i)^(?:resistance\b|resistant\b|immunity\b|immune\b)", item["description"])]
    abilities = [item for item in abilities if item not in resistances]
    for item in resistances:
        item["tags"] = ["defensive_resistance"]
    equipment = list_items_from_text(
        "standard_equipment",
        extracted.get("standard_equipment"),
        source_ids=mediawiki_source_ids,
        inherited_tags=tags,
        inherited_dependencies=dependencies,
        inherited_scope_limitations=scopes.get("scope_limitations", []),
    )
    weaknesses = list_items_from_text(
        "weaknesses",
        extracted.get("weaknesses"),
        source_ids=mediawiki_source_ids,
        inherited_tags=tags,
        inherited_dependencies=dependencies,
        inherited_scope_limitations=scopes.get("scope_limitations", []),
    )
    required_power_count = sum(1 for field_name in REQUIRED_POWER_FIELDS if extracted.get(field_name))
    confidence = compute_confidence(
        required_power_count=required_power_count,
        has_abilities=bool(abilities),
        has_revision=has_revision(wiki_source),
    )
    ineligible_reasons = []
    from battlebot.profiles.source_identity import identity_matches, origin_matches
    if wiki_source and not identity_matches(row.name, wiki_source.get("title"), row.franchise):
        # Derived, explicitly source-scoped forms are handled separately below.
        source_key = extracted.get("keys")
        parent = row.name.removesuffix(f" ({source_key})") if source_key else row.name
        if not (source_key and parent != row.name and identity_matches(parent, wiki_source.get("title"), row.franchise)):
            ineligible_reasons.append("source_identity_mismatch")
    if not origin_matches(row.franchise, extracted.get("origin")):
        ineligible_reasons.append("source_franchise_mismatch")
    if not has_revision(wiki_source):
        ineligible_reasons.append("missing_source_revision_metadata")
    for field_name in REQUIRED_POWER_FIELDS:
        if not extracted.get(field_name):
            ineligible_reasons.append(f"missing_{field_name}")
    if not abilities:
        ineligible_reasons.append("missing_powers_and_abilities")
        # Injection guard: a non-empty P&A field that yields no clean
        # abilities is a tabber stub the extractor could not unwrap
        # (Spawn's 18-char tab header), not a page with no powers.
        # Record which, so the failure is visible in review state.
        if _looks_like_extraction_stub(extracted.get("powers_and_abilities") or ""):
            ineligible_reasons.append("abilities_extraction_stub")
    if confidence < 0.55:
        ineligible_reasons.append("confidence_below_0_55")
    # Import-poison guard: the DB btree index caps canonical_name at
    # 2704 bytes (TOAST-compressed). A name past that -- a whole skill
    # description pasted into a form key (Kamen Rider Nov 22,
    # Vandalieu Nov 27) -- rolls back the entire import transaction.
    # Reject oversized names at build time, visibly, instead of
    # writing a profile the import can never land.
    if len(row.name.encode("utf-8")) > MAX_PROFILE_NAME_BYTES:
        ineligible_reasons.append("name_too_long_for_index")

    battle_eligible = not ineligible_reasons
    now = now_iso()
    profile = {
        "schema_version": "1",
        "id": slugify(f"{row.category}-{row.franchise}-{row.name}"),
        "name": row.name,
        "franchise": row.franchise,
        "category": row.category,
        "aliases": row.aliases,
        "profile_type": "auto_evidence_profile" if battle_eligible else "needs_review",
        "status": "auto_generated" if battle_eligible else "needs_review",
        "battle_eligible": battle_eligible,
        "generation": {
            "generated_at": now,
            "generator": "battlebot.harvest.auto_profile_harvester",
            "confidence": confidence,
            "ineligible_reasons": ineligible_reasons,
            "parser_used": (wiki_source or {}).get("parser_used", "mwparserfromhell"),  # [fallback-chain]
        },
        "identity": build_identity(row, anilist_identity, igdb_identity),
        "canon_policy": {
            "default": "strongest_consistent_canonical_form",
            "composite_allowed": False,
        },
        "battle_policy": {
            "prepared": True,
            "standard_equipment": True,
            "standard_summons": True,
            "outside_help": False,
        },
        "variant": variant_metadata(row.name, slugify(f"{row.category}-{row.franchise}-{row.name}")),
        "forms": build_forms(extracted),
        "sources": sources,
        "power_scale": build_power_scale(extracted, mediawiki_source_ids, confidence),
        "claims": claims,
        "abilities": abilities,
        "equipment": equipment,
        "summons": [],
        "resistances": resistances,
        "weaknesses": weaknesses,
        "win_conditions": [],
        "loss_conditions": [],
        "battlefield_dependencies": scopes.get("battlefield_dependencies", []),
        "interaction_tags": tags,
        "resource_dependencies": dependencies,
        "scope_limitations": {
            "items": scopes.get("scope_limitations", []),
            "native_realm_only": "native_realm_only" in scopes.get("scope_limitations", []),
            "dimensional_scope": "dimensional_scope" in scopes.get("scope_limitations", []),
            "range_limit": "range_limit" in scopes.get("scope_limitations", []),
        },
        "review": {
            "ineligible_reasons": ineligible_reasons,
            "source_errors": errors,
            "notes": [],
        },
        "profile_hash": "",
        "extraction_method": (wiki_source or {}).get("extraction_method", "parser"),  # [fallback-chain]
    }
    from battlebot.profiles.readiness import assess_readiness
    readiness = assess_readiness(profile)
    if not readiness["battle_ready"]:
        profile["battle_eligible"] = False
        profile["status"] = "needs_review"
        profile["profile_type"] = "needs_review"
        profile["generation"]["ineligible_reasons"] = sorted(set(ineligible_reasons + readiness["blockers"]))
        profile["review"]["ineligible_reasons"] = profile["generation"]["ineligible_reasons"]
    return profile


def build_power_scale(
    extracted: dict[str, str],
    source_ids: list[str],
    profile_confidence: float,
) -> dict[str, dict[str, Any]]:
    return {
        field_name: {
            "text": extracted.get(field_name) or None,
            "source_ids": source_ids if extracted.get(field_name) else [],
            "confidence": profile_confidence if extracted.get(field_name) else 0.0,
        }
        for field_name in POWER_SCALE_FIELDS
    }


def build_sources(
    anilist_identity: dict[str, Any] | None,
    igdb_identity: dict[str, Any] | None,
    wiki_source: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    sources = []
    if anilist_identity:
        sources.append(
            {
                "id": source_id("anilist", anilist_identity.get("id"), anilist_identity.get("siteUrl")),
                "title": anilist_identity.get("name", {}).get("full") or "AniList Character",
                "url": anilist_identity.get("siteUrl"),
                "source_type": "anilist",
                "source_tier": "B",
                "page_id": str(anilist_identity.get("id") or ""),
                "revision_id": None,
                "revision_timestamp": None,
                "retrieved_at": None,
            }
        )
    if igdb_identity:
        sources.append(
            {
                "id": source_id("igdb", igdb_identity.get("id"), igdb_identity.get("url")),
                "title": igdb_identity.get("name") or "IGDB Character",
                "url": igdb_identity.get("url"),
                "source_type": "igdb",
                "source_tier": "B",
                "page_id": str(igdb_identity.get("id") or ""),
                "revision_id": None,
                "revision_timestamp": None,
                "retrieved_at": None,
            }
        )
    if wiki_source:
        sources.append(
            {
                "id": wiki_source["source_id"],
                "title": wiki_source["title"],
                "url": wiki_source["full_url"],
                "source_type": "mediawiki",
                "source_tier": "C",
                "page_id": wiki_source["page_id"],
                "revision_id": wiki_source["revision_id"],
                "revision_timestamp": wiki_source["revision_timestamp"],
                "retrieved_at": wiki_source["retrieved_at"],
                "raw_cache_key": wiki_source["cache_key"],
                "origin": (wiki_source.get("fields") or {}).get("origin"),
            }
        )
    return sources


def build_identity(
    row: RosterRow,
    anilist_identity: dict[str, Any] | None,
    igdb_identity: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "canonical_name": row.name,
        "franchise": row.franchise,
        "category": row.category,
        "aliases": row.aliases,
        "external_ids": {
            "anilist": str(anilist_identity.get("id")) if anilist_identity else None,
            "igdb": str(igdb_identity.get("id")) if igdb_identity else None,
        },
    }


def build_forms(extracted: dict[str, str]) -> list[dict[str, Any]]:
    raw_keys = re.split(r"(?i)\b(?:Name|Origin|Age|Gender|Classification)\s*:", extracted.get("keys") or "")[0]
    keys = [normalize_text(part) for part in raw_keys.split("|") if normalize_text(part)] or ["Strongest consistent canonical form"]
    return [
        {
            "id": slugify(key),
            "name": key,
            "source_field": "keys" if extracted.get("keys") else None,
        }
        for key in keys
    ]


def build_claims(extracted: dict[str, str], sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    source_ids = [source["id"] for source in sources if source["source_type"] == "mediawiki"]
    claims = []
    for field_name in (
        "tier",
        "attack_potency",
        "speed",
        "lifting_strength",
        "striking_strength",
        "durability",
        "stamina",
        "range",
        "standard_equipment",
        "intelligence",
        "weaknesses",
        "powers_and_abilities",
    ):
        text = extracted.get(field_name)
        if not text:
            continue
        claims.append(
            {
                "id": slugify(f"claim-{field_name}-{stable_hash(text)[:8]}"),
                "section": section_for_field(field_name),
                "axis": axis_for_field(field_name),
                "text": text,
                "source_ids": source_ids,
                "decisive": field_name in CORE_FIELDS,
                "status": "unverified",
                "policy_flags": ["fan_wiki_single_source"] if source_ids else ["missing_source"],
            }
        )
    return claims


def enrich_metadata(extracted: dict[str, str]) -> tuple[list[str], dict[str, list[str]], list[str]]:
    searchable = "\n".join(value for value in extracted.values() if value).lower()
    tags = sorted(tag for tag, keywords in KEYWORD_RULES.items() if any(k in searchable for k in keywords))
    scope_items = sorted(
        scope for scope, keywords in SCOPE_DEPENDENCY_RULES.items() if any(k in searchable for k in keywords)
    )
    dependencies = sorted(
        item
        for item in scope_items
        if item
        in {
            "requires_artifact",
            "requires_contact",
            "requires_energy_source",
            "requires_summon",
        }
    )
    scopes = {
        "scope_limitations": [
            item
            for item in scope_items
            if item
            in {
                "native_realm_only",
                "dimensional_scope",
                "range_limit",
            }
        ],
        "battlefield_dependencies": [
            item for item in scope_items if item == "battlefield_dependent"
        ],
    }
    return tags, scopes, dependencies


def extract_vsbattles_fields(content: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    fields.update(extract_template_pipe_fields(content))
    # Expand tabber/templates with mwparserfromhell before text extraction
    # This prevents {{#tag:tabber}} markup from leaking into field values
    expanded = unpack_mediawiki_templates(content)
    light_text = light_markup_to_text(expanded)
    fields.update({k: v for k, v in extract_inline_labeled_fields(light_text).items() if k not in fields})
    fields.update({k: v for k, v in extract_delimiterless_labeled_fields(light_text).items() if k not in fields})
    text = strip_markup(content)
    fields.update({k: v for k, v in extract_inline_labeled_fields(text).items() if k not in fields})
    fields.update({k: v for k, v in extract_delimiterless_labeled_fields(text).items() if k not in fields})
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for index, line in enumerate(lines):
        parsed = parse_field_line(line)
        if parsed:
            key, value = parsed
            fields.setdefault(key, value)
            continue
        header = normalize_field_name(line)
        canonical = field_alias(header)
        if canonical and index + 1 < len(lines):
            fields.setdefault(canonical, lines[index + 1])
    section_fields = extract_section_fields(content)
    for key, value in section_fields.items():
        if key not in fields or (key == "powers_and_abilities" and len(value) > len(fields.get(key, ""))):
            fields[key] = value
    # An explicit-none weaknesses value ("Weaknesses: None notable")
    # states the section is empty: yield NO weaknesses field at all,
    # so no itemizer downstream can file following-section text (or
    # the none statement itself) as a weakness.
    if fields.get("weaknesses") and explicit_none_value(fields["weaknesses"]):
        del fields["weaknesses"]
    return fields


def parse_field_line(line: str) -> tuple[str, str] | None:
    clean = clean_label_line(line)
    match = re.match(r"^\|?\s*(?P<key>[A-Za-z _&/&().-]+?)\s*(?:=|:|：)\s*(?P<value>.+)$", clean)
    if not match:
        return None
    key = normalize_field_name(match.group("key"))
    value = normalize_text(match.group("value"))
    canonical = field_alias(key)
    if not canonical or not value:
        return None
    return canonical, truncate_at_section_boundary(value)


def extract_template_pipe_fields(content: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    current_key: str | None = None
    current_value: list[str] = []
    for raw_line in content.splitlines():
        line = raw_line.rstrip()
        match = re.match(r"^\s*\|\s*(?P<key>[^=|]+?)\s*=\s*(?P<value>.*)$", line)
        if match:
            flush_multiline_field(fields, current_key, current_value)
            current_key = field_alias(match.group("key"))
            current_value = [match.group("value").strip()] if current_key else []
            continue
        if current_key:
            if re.match(r"^\s*[|}]", line):
                flush_multiline_field(fields, current_key, current_value)
                current_key = None
                current_value = []
            else:
                current_value.append(line.strip())
    flush_multiline_field(fields, current_key, current_value)
    return fields


def flush_multiline_field(
    fields: dict[str, str],
    current_key: str | None,
    current_value: list[str],
) -> None:
    if not current_key:
        return
    raw = "\n".join(current_value)
    # Expand tabber and other templates with mwparserfromhell before stripping
    raw = unpack_mediawiki_templates(raw)
    value = normalize_text(strip_markup(raw))
    if value:
        fields[current_key] = value


def extract_section_fields(content: str) -> dict[str, str]:
    # Expand tabber/templates with mwparserfromhell before stripping markup
    text = strip_markup(unpack_mediawiki_templates(content))
    section_pattern = re.compile(
        r"(?im)^\s*=+\s*(?P<title>[^=\n]+?)\s*=+\s*$"
    )
    matches = list(section_pattern.finditer(text))
    fields: dict[str, str] = {}
    for index, match in enumerate(matches):
        title = normalize_field_name(match.group("title"))
        canonical = field_alias(title)
        if not canonical:
            continue
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        value = first_useful_section_text(text[start:end])
        if value:
            fields[canonical] = value
    return fields


def extract_inline_labeled_fields(text: str) -> dict[str, str]:
    aliases = sorted(set(FIELD_ALIASES) | {"Name", "Origin", "Age", "Gender", "Classification"}, key=len, reverse=True)
    label_pattern = "|".join(re.escape(alias) for alias in aliases)
    pattern = re.compile(
        rf"(?i)(?<![\w])(?P<label>{label_pattern})\s*(?:=|:|：)"
    )
    matches = list(pattern.finditer(text))
    fields: dict[str, str] = {}
    for index, match in enumerate(matches):
        if inline_match_is_heading(text, match):
            continue
        label = normalize_field_name(match.group("label"))
        canonical = field_alias(label)
        if not canonical:
            continue
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        value = truncate_at_section_boundary(normalize_extracted_value(text[start:end]))
        if value and not fields.get(canonical):
            fields[canonical] = value
    return fields


def extract_delimiterless_labeled_fields(text: str) -> dict[str, str]:
    label_pattern = "|".join(re.escape(label) for label in sorted(DELIMITERLESS_FIELD_LABELS, key=len, reverse=True))
    pattern = re.compile(rf"\b(?P<label>{label_pattern})\b(?:(?:\s*(?:=|:|：)\s*)|\s+)")
    matches = list(pattern.finditer(text))
    if len(matches) < 2:
        return {}

    accepted: list[tuple[re.Match[str], str]] = []
    for match in matches:
        canonical = field_alias(match.group("label"))
        if not canonical:
            continue
        if not accepted:
            prefix = text[max(0, match.start() - 3):match.start()].rstrip()
            if match.start() != 0 and not re.search(r"[\n|}=]$", prefix):
                continue
        elif canonical == accepted[-1][1]:
            continue
        accepted.append((match, canonical))

    fields: dict[str, str] = {}
    for index, (match, canonical) in enumerate(accepted):
        start = match.end()
        end = accepted[index + 1][0].start() if index + 1 < len(accepted) else len(text)
        value = truncate_at_section_boundary(normalize_extracted_value(text[start:end]))
        if value and not fields.get(canonical):
            fields[canonical] = value
    return fields


def inline_match_is_heading(text: str, match: re.Match[str]) -> bool:
    line_start = text.rfind("\n", 0, match.start()) + 1
    line_end = text.find("\n", match.end())
    if line_end == -1:
        line_end = len(text)
    prefix = text[line_start:match.start()].strip()
    suffix = text[match.end():line_end].strip()
    return bool(prefix) and set(prefix) == {"="} and suffix.startswith("=")


def merge_extracted_fields(primary: dict[str, str], fallback: dict[str, str]) -> dict[str, str]:
    merged = dict(primary)
    for key, value in fallback.items():
        if value and not merged.get(key):
            merged[key] = value
    return merged


def count_core_fields(fields: dict[str, str]) -> int:
    return sum(1 for field_name in CORE_FIELDS if fields.get(field_name))


def clean_label_line(line: str) -> str:
    clean = line.strip()
    clean = re.sub(r"^\*+\s*", "", clean)
    clean = re.sub(r"^['=*#:\s]+|['=*#:\s]+$", "", clean)
    clean = clean.replace("'''", "").replace("''", "")
    return clean.strip()


def _expand_tabber_mwparse(code) -> str:
    """Expand {{#tag:tabber}} and <tabber> blocks into concatenated tab contents using mwparserfromhell."""
    import re as _re

    def _tabber_block_to_text(tab_content: str) -> str:
        """Convert one <tabber> block's inner content into concatenated tab text."""
        # Tabber tabs are separated by |-|
        tab_content = _re.sub(r"\|\-\|", "\n", tab_content)
        # Strip tab name headers
        lines = []
        for line in tab_content.split("\n"):
            # A tab separator (|-|) or its {{!}} residue (-) may cling
            # to the front of a tab-name line; strip it before matching.
            line = _re.sub(r"^\s*\|-\|\s*", "", line)
            line = _re.sub(r"^\s*-\s*(?=[A-Za-z][A-Za-z0-9 /&\-]*\s*=)", "", line)
            header_match = _re.match(r"^\s*[A-Za-z][A-Za-z0-9 /&\-]*\s*=\s*$", line)
            if header_match:
                continue
            inline_match = _re.match(r"^\s*[A-Za-z][A-Za-z0-9 /&\-]*\s*=\s*(.+)$", line)
            if inline_match:
                line = inline_match.group(1)
            lines.append(line)
        return "\n".join(lines)

    # Handle <tabber> HTML tags via regex on the raw text: mwparserfromhell's
    # filter_tags() misses <tabber> tags nested inside other HTML tags
    # (e.g. <div>), so expand them textually first, then re-parse.
    text = str(code)
    for _ in range(10):  # repeat to unwrap nested tabbers
        new_text = _re.sub(
            r"<tabber[^>]*>(.*?)</tabber>",
            lambda m: _tabber_block_to_text(m.group(1)),
            text,
            flags=_re.IGNORECASE | _re.DOTALL,
        )
        if new_text == text:
            break
        text = new_text
    # Malformed source: unclosed <tabber> with no </tabber>. Treat everything
    # up to the next section header (or end of text) as the tabber body.
    text = _re.sub(
        r"<tabber[^>]*>((?:(?!</tabber>).)*?)(?=\n==|\Z)",
        lambda m: _tabber_block_to_text(m.group(1)),
        text,
        flags=_re.IGNORECASE | _re.DOTALL,
    )
    # Re-parse to catch nested {{#tag:tabber}} that were inside <tabber> tags
    code = mwparserfromhell.parse(text)
    # Expand innermost first: replacing an outer tabber orphans the inner
    # templates still in the iteration list, and mwparserfromhell raises
    # ValueError replacing a node no longer in the tree (the nested-tabber
    # crash that silently dropped Border-wrapped P&A sections -- the
    # unpacker then fell back to regex and the label went with it).
    # Reverse document order is innermost-first for nesting.
    for tmpl in reversed([t for t in code.filter_templates() if str(t.name).strip().lower() == "#tag:tabber"]):
        tname = str(tmpl.name).strip()
        if tname.lower() == "#tag:tabber":
            # Collect all tab contents
            tab_texts = []
            for param in tmpl.params:
                pname = str(param.name).strip() if param.showkey else ""
                pval = str(param.value).strip()
                # Skip layout params, keep actual content tabs
                if pname.lower() in ("border", "scroll", "visible", "padding", "header", "title", "width", "content"):
                    # Content param holds the actual tabber body
                    if pname.lower() == "content":
                        pass  # process below
                    else:
                        continue
                # Recursively expand nested templates in tab content
                sub_code = mwparserfromhell.parse(pval)
                # Replace {{!}} with pipe
                for sub_tmpl in sub_code.filter_templates():
                    if str(sub_tmpl.name).strip() == "!":
                        sub_code.replace(sub_tmpl, "|")
                tab_content = str(sub_code)
                # Strip tab separators (|-|) and tab name headers (TabName=)
                # Tabber uses |-| as tab separator, optionally followed by TabName=
                tab_content = _re.sub(r"\|\-\|", "\n", tab_content)
                # Remove tab-name headers like "Shown Resistances=" (own line or inline)
                lines = []
                for line in tab_content.split("\n"):
                    # A tab separator (|-|) or its {{!}} residue (-) may
                    # cling to the front of a tab-name line.
                    line = _re.sub(r"^\s*\|-\|\s*", "", line)
                    line = _re.sub(r"^\s*-\s*(?=[A-Za-z][A-Za-z0-9 /&\-]*\s*=)", "", line)
                    # Strip "TabName=" prefix if line looks like a tab header (own line)
                    header_match = _re.match(r"^\s*[A-Za-z][A-Za-z0-9 /&\-]*\s*=\s*$", line)
                    if header_match:
                        continue
                    # Strip inline "TabName=" prefix (e.g. "Shown Resistances= *Fire...",
                    # or "Powers and Abilities= <div...>" where the bullets
                    # follow on later lines).
                    inline_match = _re.match(r"^\s*[A-Za-z][A-Za-z0-9 /&\-]*\s*=\s*((?:\*|<).+)$", line)
                    if inline_match:
                        line = inline_match.group(1)
                    lines.append(line)
                tab_content = "\n".join(lines)
                tab_texts.append(tab_content)
            # Replace the entire tabber with concatenated tab contents
            replacement = "\n".join(tab_texts)
            try:
                code.replace(tmpl, replacement)
            except ValueError:
                pass  # already replaced as part of an outer tabber
    return str(code)


# VSB tier ratings are TEMPLATES, not bold text: {{Low 5-B}}, {{High 5-A}},
# {{9-C}} render as bold linked ratings on the page. Every template
# stripper in this module deleted them, so a tier of "Low 5-B, likely
# higher. High 5-A with swords" arrived as "likely higher. with swords"
# (gate 50m, all five Transformers tiers). A rating template's NAME is
# its value: preserve it as plain text, remove every other template.
_TIER_RATING_TEMPLATE_RE = re.compile(
    r"\{\{\s*((?:Low|High|At least|At most)?\s*\d+-[A-C](?:\+)?)\s*\}\}"
)
_TIER_RATING_NAME_RE = re.compile(
    r"^(?:Low|High|At least|At most)?\s*\d+-[A-C](?:\+)?$"
)


def _preserve_tier_rating_templates(text: str) -> str:
    """Replace tier-rating templates with their name text.

    {{Low 5-B}} -> "Low 5-B". Every other template is left for the
    caller's own removal step.
    """
    return _TIER_RATING_TEMPLATE_RE.sub(r"\1", text or "")


def _template_content_param(tmpl) -> str | None:
    """Return the value of a template's Content= parameter, if it has one.

    Layout wrappers ({{Border|...|Content=<text>}}) hold the article text
    in Content; the removal loop must substitute it, not delete it.
    """
    for param in tmpl.params:
        pname = _safe_param_name(param)
        if pname is None:
            continue
        if pname == "content":
            return str(param.value)
    return None


def _safe_param_name(param) -> str | None:
    """A template parameter's lowercased name, or None if unusable."""
    try:
        return str(param.name).strip().lower()
    except Exception:  # noqa: BLE001 -- a param without a usable name is not Content
        return None


_TABBER_RESIDUE_TAB_SEP_RE = re.compile(r"^\s*\|-\|\s*(.*)$")
_TABBER_RESIDUE_TAB_NAME_RE = re.compile(
    r"^\s*(?:-\s*)?[A-Za-z][A-Za-z0-9 /&\-\u25be()\.,']*\s*=(?!=)\s*(.*)$")
_TABBER_RESIDUE_WRAPPER_RE = re.compile(
    r"^\s*[A-Za-z][A-Za-z0-9 /&\-]*\|\|\|Content=\s*(.*)$")
_TABBER_RESIDUE_TAG_ONLY_RE = re.compile(r"^\s*(?:<[^>]+>)+\s*$")


def _strip_tabber_residue(text: str) -> str:
    """Drop tabber/tab-name residue lines left after template expansion.

    Observed forms: a stray <tabber> tag; a tab separator line
    ('|-|Pre-Metamorphosis='); a bare tab name ('-Powers and
    Abilities= '); a wrapper prefix ('Border|||Content=') ahead of
    real content. A line is dropped only when nothing but residue
    remains on it; a bullet after a separator ('|-| *Fire...') keeps
    the bullet.
    """
    out = []
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped in ("<tabber>", "</tabber>"):
            continue
        m = _TABBER_RESIDUE_TAB_SEP_RE.match(line)
        if m:
            rest = m.group(1)
            if rest.startswith("*"):
                out.append(rest)
            continue
        m = _TABBER_RESIDUE_TAB_NAME_RE.match(line)
        if m:
            rest = m.group(1)
            if rest.startswith(("*", "<")):
                out.append(rest)
            continue
        m = _TABBER_RESIDUE_WRAPPER_RE.match(line)
        if m:
            rest = m.group(1)
            if rest:
                out.append(rest)
            continue
        if _TABBER_RESIDUE_TAG_ONLY_RE.match(line):
            continue
        out.append(line)
    return "\n".join(out)


def _top_level_content_param(inner: str) -> str | None:
    """Return the value of a top-level |Content= parameter in a template
    body (the text between {{ and its matching }}), or None. Only
    |Content= at brace-depth 0 counts; nested templates' params do not.
    The last such parameter wins (Content is conventionally last)."""
    depth = 0
    k = 0
    found = None
    while k < len(inner):
        if inner[k:k + 2] == "{{":
            depth += 1
            k += 2
        elif inner[k:k + 2] == "}}":
            depth -= 1
            k += 2
        elif depth == 0 and inner[k] == "|" and inner[k + 1:k + 9].lower() == "content=":
            found = k + 9
            k += 9
        else:
            k += 1
    if found is None:
        return None
    return inner[found:]


def _unwrap_leftover_content_templates(text: str) -> str:
    """Replace any {{Name|...|Content=<value>}} wrapper the mwparse pass
    could not parse with its Content value.

    A template whose Content holds unbalanced braces (Dante's P&A
    Border) is invisible to mwparserfromhell's filter_templates(), so
    the removal loop never sees it and the raw wrapper survives into
    the field text -- where the split guard then yields 0 items. This
    brace-counting scan finds those leftovers and substitutes their
    Content. Templates without a Content parameter are left alone.
    Bounded passes: a Content value can itself hold a wrapper.
    """
    for _ in range(3):
        out = []
        i = 0
        changed = False
        while i < len(text):
            start = text.find("{{", i)
            if start == -1:
                out.append(text[i:])
                break
            out.append(text[i:start])
            depth = 0
            j = start
            end = -1
            while j < len(text) - 1:
                if text[j:j + 2] == "{{":
                    depth += 1
                    j += 2
                elif text[j:j + 2] == "}}":
                    depth -= 1
                    j += 2
                    if depth == 0:
                        end = j
                        break
                else:
                    j += 1
            if end == -1:
                out.append(text[start:])
                break
            content = _top_level_content_param(text[start + 2:end - 2])
            if content is None:
                out.append(text[start:end])
                i = end
            else:
                out.append(content)
                changed = True
                i = end
        text = "".join(out)
        if not changed:
            break
    return text


def unpack_mediawiki_templates(text: str) -> str:
    if not text:
        return ""
    if _HAS_MWPARSE:
        try:
            code = mwparserfromhell.parse(text)
            # Expand tabber blocks properly
            text = _expand_tabber_mwparse(code)
            # Re-parse after tabber expansion
            code = mwparserfromhell.parse(text)
            # Replace {{!}} (pipe template) with actual pipe
            for tmpl in list(code.filter_templates()):
                if str(tmpl.name).strip() == "!":
                    try:
                        code.replace(tmpl, "|")
                    except ValueError:
                        pass
            # Remove all remaining templates -- except tier-rating
            # templates, whose name IS the value (see above), and
            # layout wrappers ({{Border|...|Content=<text>}}) whose
            # Content parameter HOLDS the article text: deleting the
            # template deletes the content (the Spawn/Vegeta/Kratos
            # stub mechanism). Replace those with their Content value.
            # Bounded re-pass: a Content value can itself contain a
            # template (a nested Border), which only becomes visible
            # to filter_templates() once the outer one is replaced.
            for _ in range(3):
                templates = list(code.filter_templates())
                if not templates:
                    break
                progressed = False
                for tmpl in templates:
                    try:
                        name = str(tmpl.name).strip()
                        if _TIER_RATING_NAME_RE.match(name):
                            code.replace(tmpl, name)
                        else:
                            content = _template_content_param(tmpl)
                            code.replace(tmpl, content if content is not None else "")
                        progressed = True
                    except ValueError:
                        pass
                if not progressed:
                    break
            text = str(code)
        except Exception:  # noqa: S110 -- fall through to regex approach on parse failure
            # Fall through to regex approach on parse failure
            pass
        else:
            return _strip_tabber_residue(_unwrap_leftover_content_templates(text))
    # Fallback: original regex-based approach
    text = re.sub(r"\{\{#tag:tabber\s*\|", "", text, flags=re.IGNORECASE)
    content_match = re.search(r"\|\s*Content\s*=\s*(.+?)(?:\}\}\$|\}\}\s*\n)", text, flags=re.DOTALL | re.IGNORECASE)
    if content_match:
        text = content_match.group(1)
    text = re.sub(r"\b(?:Border|Scroll|Visible|Padding|Header|Title|Width)\s*=\s*[^|\n}]*", "", text, flags=re.IGNORECASE)
    text = _preserve_tier_rating_templates(text)
    for _ in range(5):
        prev = text
        text = re.sub(r"\{\{[^{}]*\}\}", "", text)
        if text == prev:
            break
    text = text.replace("{{", "").replace("}}", "")
    return _strip_tabber_residue(_unwrap_leftover_content_templates(text))

def strip_markup(content: str) -> str:
    text = re.sub(r"<ref[^>]*>.*?</ref>", "", content, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</(?:p|li|tr|div|h[1-6])>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]", r"\1", text)
    text = _preserve_tier_rating_templates(text)
    text = re.sub(r"\{\{[^{}]*\}\}", "", text)
    text = text.replace("'''", "").replace("''", "")
    return text


def light_markup_to_text(content: str) -> str:
    text = re.sub(r"<ref[^/>]*/>", "", content, flags=re.IGNORECASE)
    text = re.sub(r"</?ref[^>]*>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</(?:p|li|tr|div|h[1-6])>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]", r"\1", text)
    text = re.sub(r"\[(?:https?://[^\s\]]+)\s+([^\]]+)\]", r"\1", text)
    text = text.replace("'''", "").replace("''", "")
    return text


def normalize_field_name(value: str) -> str:
    value = value.strip().lower().replace("_", " ")
    value = value.replace("&amp;", "&")
    value = re.sub(r"['*|=\[\]{}]", " ", value)
    value = re.sub(r"\s*/\s*", "/", value)
    value = re.sub(r"\s*&\s*", " & ", value)
    return re.sub(r"\s+", " ", value).strip()


def field_alias(value: str) -> str | None:
    normalized = normalize_field_name(value)
    canonical = FIELD_ALIASES.get(normalized)
    if canonical:
        return canonical
    slash_spaced = normalized.replace("/", " / ")
    canonical = FIELD_ALIASES.get(re.sub(r"\s+", " ", slash_spaced).strip())
    if canonical:
        return canonical
    ampersand_expanded = normalized.replace(" & ", " and ")
    return FIELD_ALIASES.get(re.sub(r"\s+", " ", ampersand_expanded).strip())


def normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def normalize_extracted_value(value: str) -> str:
    value = normalize_text(value)
    # Linear-time separator strip: the old nested quantifiers
    # (?:[-|=]+|▾)+ partitioned a separator run in 2**(N-1) ways
    # whenever the trailing $ failed -- a 22-char '=' run took
    # 0.76s, 30+ chars is minutes (SpongeBob frag-12 hang, faulthandler
    # stack at re.sub in this function). The single char class
    # matches exactly the same language (runs of -, |, =, ▾).
    value = re.sub(r"^\s*[-|=▾]+\s*", "", value)
    value = re.sub(r"\s*[-|=▾]+\s*$", "", value)
    return value[:5000].strip()


# A labeled field's value ends at the next canonical label -- but pages
# also carry section structure the alias table does not model: ==
# headings == and bold sub-labels like "Notable Attacks/Techniques:".
# A terminal label (Weaknesses is usually last in Powers and Stats)
# otherwise swallows every following section into its value -- the
# frag-7 root cause: "Weaknesses: None notable" absorbed the whole
# Notable Attacks bullet list, and the itemizer then filed the
# character's own attacks as weaknesses.
_SECTION_BOUNDARY_RE = re.compile(
    r"(?:\s|^)==+[^=]{1,80}==+"
    r"|\b(?:notable attacks(?:\s*/\s*techniques)?|notable matchups)\s*[:=]",
    re.IGNORECASE,
)


def truncate_at_section_boundary(value: str) -> str:
    """Cut a labeled-field value at the first following section boundary."""
    match = _SECTION_BOUNDARY_RE.search(value)
    if match:
        value = value[: match.start()]
    return value.strip(" \t\r\n,;|")


_EXPLICIT_NONE_RE = re.compile(
    r"^(?:none(?:[-\s]+(?:notable|known|whatsoever|shown))?"
    r"|no\s+(?:known\s+)?weaknesses?"
    r"|no\s+notable\s+weaknesses?"
    r"|nothing\s+notable"
    r"|n/?a"
    r"|not\s+applicable)$"
)


def explicit_none_value(value: Any) -> bool:
    """True when a whole field value is an explicit-none statement
    ("None notable", "None known", "N/A", "No weaknesses", ...).

    Such a value is a statement that the section is EMPTY -- it must
    yield zero items, never an item of its own and never a vehicle
    for whatever text the extractor glued onto it.
    """
    text = normalize_text(str(value or "")).casefold().strip(" .!*,")
    # Wikitext bold/italic residue clings to section-scoped values:
    # the gate profiles' own source yields "''' None notable" --
    # markup quotes are not part of the statement.
    text = text.strip("'").strip(" .!*,").strip("'")
    if not text:
        return False
    # "None notable as of Season 2" -- the temporal tail still states
    # the section is empty.
    text = re.sub(r"^(none[-\s]+(?:notable|known))\s+as\s+of\s+.*$", r"\1", text)
    if _EXPLICIT_NONE_RE.match(text):
        return True
    # "None Notable (Has never displayed a weakness)" -- a none head
    # whose only tail is a parenthetical gloss.
    return bool(
        re.match(r"^none(?:[-\s]+(?:notable|known))?\s*\(.*\)$", text)
    )


def first_useful_section_text(value: str) -> str:
    text = normalize_extracted_value(value)
    if not text:
        return ""
    stop = re.search(r"(?i)\b(?:gallery|notable matchups|references|notes/explanations)\b", text)
    if stop:
        text = text[:stop.start()].strip()
    if explicit_none_value(text):
        return ""
    return text


def _ability_name_from_piece(piece: str) -> str | None:
    """Derive a clean ability name from a list piece, or None to drop it.

    A piece is dropped when it is not an ability at all: tabber/template
    residue, a bare tab name (ends in '='), a mid-fragment tail (starts
    lowercase, or with '(' -- an orphaned parenthetical), or a header
    that runs past the 120-char truncation point. The name is the text
    up to the first ' (', ' - ', or ': ' -- the header before the prose.
    A gallery image filename is never a name. A long prose piece is
    named by its first sentence instead of being dropped.
    """
    s = piece.strip()
    if not s:
        return None
    if any(token in s for token in ("{{", "}}", "#tag:", "tabber", "Border|Scroll", "Border|Visible", "Border|Padding", "Border|Content=", "|-|")):
        return None
    if s.endswith("="):
        return None
    if s[0].islower() or s.startswith("("):
        return None
    header = re.split(r"\s\(|\s-\s|:\s|;\s", s, maxsplit=1)[0]
    header = header.strip().strip("\"'*[]").rstrip(":").strip()
    if not header or header.endswith((",", ";")):
        return None
    if re.search(r"\.(?:png|jpe?g|gif|webp|svg|bmp|tiff?)$", header, re.IGNORECASE):
        # A gallery image filename is not an ability or a piece of
        # equipment (Dante's equipment field surfaced 'DMC5Rebellion.png').
        return None
    if len(header) > 120:
        # A long prose piece (a whole paragraph): name it by its first
        # sentence instead of dropping it -- but only if that sentence
        # is itself a clean short header. A single long sentence has no
        # sentence boundary, so fall back to its first comma-clause.
        # A fused tail has no clean first sentence or clause and still
        # drops.
        first = re.split(r"\.\s+", s, maxsplit=1)[0].strip()
        first = first.strip("\"'*[]").rstrip(":").strip()
        if first and len(first) <= 120 and not first[0].islower():
            return first
        first = s.split(",", 1)[0].strip()
        first = first.strip("\"'*[]").rstrip(":").strip()
        if first and len(first) <= 120 and not first[0].islower():
            return first
        return None
    return header


def list_items_from_text(
    kind: str,
    text: str | None,
    *,
    source_ids: list[str],
    inherited_tags: list[str],
    inherited_dependencies: list[str],
    inherited_scope_limitations: list[str],
) -> list[dict[str, Any]]:
    if not text:
        return []
    pieces = split_listish(unpack_mediawiki_templates(text))
    items = []
    for piece in pieces[:40]:
        name = _ability_name_from_piece(piece)
        if name is None:
            # No clean header: a mid-fragment tail, a tabber stub, or
            # fused prose. Do not mint an ability from it.
            continue
        items.append(
            {
                "id": slugify(f"{kind}-{piece}")[:80],
                "name": name,
                "description": piece,
                "source_ids": source_ids,
                "source_claim_ids": [],
                "confidence": 0.85 if source_ids else 0.5,
                # Page-wide metadata is not evidence for this individual claim.
                "tags": tags_for_text(piece, []),
                "targets": [],
                "activation_requirements": [],
                "counters": [],
                "resource_dependencies": dependencies_for_text(piece, []),
                "scope_limitations": scope_limitations_for_text(piece, []),
                "enrichment": {
                    "method": "deterministic_keyword_rules",
                    "metadata_only": True,
                },
            }
        )
    return items


def _is_thousands_comma(text: str, index: int) -> bool:
    """A comma inside a thousands-grouped number (4,000 / 1,000,000):
    digit immediately before, exactly three digits immediately after,
    then a non-digit (or end of string). Such a comma is part of the
    number, not a list separator -- splitting it sheds fragment
    halves like "radiation up to 4" / "000 hertz" (gate 50l), which
    then merge as two bogus weakness items. Ordinary list commas
    ("Strength 4, Speed 5", "1,000, 2,000") fail the test: the comma
    after "1,000" is followed by a space, and the comma inside
    "2,000" is a thousands comma of its own number."""
    if index == 0 or not text[index - 1].isdigit():
        return False
    after = text[index + 1:index + 4]
    if len(after) != 3 or not after.isdigit():
        return False
    return not (index + 4 < len(text) and text[index + 4].isdigit())


_BULLET_MARKER_RE = re.compile(r"(?:^|(?<=[\s]))(\*+)(?=\s*(?:[A-Z\['\"\(0-9]|$))")


def _has_bullet_markers(text: str) -> bool:
    """True when the text contains real bullet markers ('*', '**', ...).

    A '*' only counts when it starts a line (or follows whitespace) and
    the next non-space character is a capital, a bracket/quote, a digit,
    or end of text -- prose asterisks (emphasis, multiplication) do not
    count.
    """
    return bool(_BULLET_MARKER_RE.search(text))


def _split_bullets(text: str) -> list[str]:
    """Split a bullet list into one piece per top-level bullet.

    A '*' item is one ability; its '**'/'***' sub-bullets fold into it
    -- unless the '*' item is a bare group header (a name ending in ':',
    e.g. 'Spartan Dory:'), in which case the sub-bullets ARE the
    abilities and each stands alone. Commas and semicolons inside a
    bullet's prose never split (the Kratos mash: a comma inside one
    ability's parenthetical fused it to the next ability's header).
    """
    markers = list(_BULLET_MARKER_RE.finditer(text))
    if not markers:
        return [normalize_text(text)] if re.search(r"\w", text) else []
    segments = []
    first = markers[0]
    preamble = text[: first.start()].strip()
    if preamble:
        segments.append((0, preamble))
    for idx, m in enumerate(markers):
        level = len(m.group(1))
        content_start = m.end()
        content_end = markers[idx + 1].start() if idx + 1 < len(markers) else len(text)
        segments.append((level, text[content_start:content_end]))
    pieces: list[str] = []
    current = None  # [is_group_header, parts, origin_level]

    def flush() -> None:
        nonlocal current
        if current is None:
            return
        is_header, parts, _origin = current
        current = None
        if is_header:
            return  # a group header is not an ability
        joined = "; ".join(p for p in parts if p.strip())
        if re.search(r"\w", joined):
            pieces.append(normalize_text(joined))

    for level, content in segments:
        content = content.strip()
        if not content:
            continue
        if level == 0:
            # Preamble before the first bullet: its own piece; the
            # name guard in list_items decides whether it stands.
            flush()
            if re.search(r"\w", content):
                pieces.append(normalize_text(content))
            continue
        if level == 1:
            flush()
            own = re.sub(r"['\"*\[\]]", "", content).strip()
            is_header = bool(re.match(r"^[A-Za-z][A-Za-z0-9 /&\-'\u2019]*:\s*$", own))
            current = [is_header, [] if is_header else [content], 1]
        elif current is not None and current[0]:
            # Sub-bullet under a group header: stands alone.
            flush()  # drops the header
            current = [False, [content], level]
        elif current is not None and current[2] == 1 and level == 2:
            # Sub-bullet under a real top-level item: folds into it.
            current[1].append(content)
        elif current is not None and current[2] >= 2 and level == current[2]:
            # Next sibling under a group header: the previous one is done.
            flush()
            current = [False, [content], level]
        elif current is None:
            current = [False, [content], level]
        else:
            # Deeper nesting under whatever is open: fold it in.
            current[1].append(content)
    flush()
    return [p for p in pieces if re.search(r"\w", p)]


def split_listish(text: str | None) -> list[str]:
    """Split a prose value into a list of entries.

    Bullet lists split on real bullet markers ('*', '**', ...) -- never
    on commas or semicolons inside a bullet's prose (the Kratos mash:
    a comma inside one ability's parenthetical fused it to the next
    ability's header). Plain prose falls back to the delimiter scan
    ('|', ';', ',', newlines) at paren-depth 0. Comma-fragments of
    prose are the frag screens' job (auto_repair drops the shards, the
    name guard drops lowercase continuations) -- the splitter does not
    try to keep prose whole. Returns ``[]`` if the text still looks
    like a MediaWiki template/tabber blob.
    """
    if not text:
        return []
    # A partially parsed tabber has lost its form/era boundaries. Do not promote
    # layout parameters or assign its surviving clauses to canonical base form.
    if re.search(r"\{\{|\}\}|#tag:|\btabber\b|\b(?:Border|Scroll|Visible|Padding|Content)\s*=", text, re.IGNORECASE):
        return []
    # Keep the complete resistance clause together: splitting its commas would
    # turn subsequent defensive properties into offensive abilities.
    defensive = re.search(r"(?i)\b(?:resistance(?:s)? to|resistant to|immunity to|immune to)\b", text)
    if defensive:
        prefix, suffix = text[:defensive.start()], text[defensive.start():]
        return split_listish(prefix.rstrip(" ,;|\n")) + [normalize_text(suffix)]
    if _has_bullet_markers(text):
        return _split_bullets(text)
    parts, start, depth = [], 0, 0
    for index, char in enumerate(text):
        if char == '(':
            depth += 1
        elif char == ')':
            if depth == 0:
                return []
            depth -= 1
        elif depth == 0 and char in '|;,\n\u2022':
            if char == ',' and _is_thousands_comma(text, index):
                continue
            parts.append(text[start:index])
            start = index + 1
    if depth:
        return []
    parts.append(text[start:])
    return [normalize_text(part) for part in parts if re.search(r"\w", part)]


def tags_for_text(text: str, inherited_tags: list[str]) -> list[str]:
    lowered = text.lower()
    local_tags = [
        tag
        for tag, keywords in KEYWORD_RULES.items()
        if any(keyword in lowered for keyword in keywords)
    ]
    return sorted(set(local_tags) | set(inherited_tags))


def dependencies_for_text(text: str, inherited_dependencies: list[str]) -> list[str]:
    lowered = text.lower()
    local_dependencies = [
        dependency
        for dependency, keywords in SCOPE_DEPENDENCY_RULES.items()
        if dependency.startswith("requires_") and any(keyword in lowered for keyword in keywords)
    ]
    return sorted(set(local_dependencies) | set(inherited_dependencies))


def scope_limitations_for_text(text: str, inherited_scope_limitations: list[str]) -> list[str]:
    lowered = text.lower()
    local_scopes = [
        scope
        for scope, keywords in SCOPE_DEPENDENCY_RULES.items()
        if scope in {"native_realm_only", "dimensional_scope", "range_limit"}
        and any(keyword in lowered for keyword in keywords)
    ]
    return sorted(set(local_scopes) | set(inherited_scope_limitations))


def compute_confidence(
    *,
    required_power_count: int,
    has_abilities: bool,
    has_revision: bool,
) -> float:
    core_count = required_power_count + int(has_abilities)
    score = 0.1 + (0.15 * core_count)
    if has_revision:
        score += 0.25
    if core_count == 0:
        score = min(score, 0.35)
    return round(min(score, 0.95), 2)


def rendered_text_from_parse(parse_body: dict[str, Any]) -> str:
    parse_data = parse_body.get("parse", {})
    html = parse_data.get("text") or ""
    if isinstance(html, dict):
        html = html.get("*", "")
    return strip_markup(str(html))


def raw_html_from_parse(parse_body: dict[str, Any]) -> str:  # [fallback-chain]
    """Raw rendered HTML from an action=parse response (for BeautifulSoup)."""  # [fallback-chain]
    parse_data = parse_body.get("parse", {})  # [fallback-chain]
    html = parse_data.get("text") or ""  # [fallback-chain]
    if isinstance(html, dict):  # [fallback-chain]
        html = html.get("*", "")  # [fallback-chain]
    return str(html)  # [fallback-chain]


def has_revision(wiki_source: dict[str, Any] | None) -> bool:
    return bool(wiki_source and wiki_source.get("revision_id") and wiki_source.get("revision_timestamp"))


def first_revision(page: dict[str, Any]) -> dict[str, Any]:
    revisions = page.get("revisions") or []
    return revisions[0] if revisions else {}


def revision_content(revision: dict[str, Any]) -> str:
    slots = revision.get("slots") or {}
    main = slots.get("main") or {}
    return (
        main.get("content")
        or main.get("*")
        or revision.get("content")
        or revision.get("*")
        or ""
    )


def source_id(source_type: str, stable_id: Any, fallback: Any) -> str:
    raw = f"{source_type}:{stable_id or fallback}"
    return slugify(raw)[:96]


def section_for_field(field_name: str) -> str:
    if field_name in {"standard_equipment"}:
        return "equipment"
    if field_name == "weaknesses":
        return "weaknesses"
    if field_name == "powers_and_abilities":
        return "abilities"
    return "power_scale"


def axis_for_field(field_name: str) -> str:
    return {
        "attack_potency": "attack",
        "speed": "speed",
        "durability": "durability",
        "standard_equipment": "equipment",
        "powers_and_abilities": "hax",
        "weaknesses": "weakness",
        "range": "range",
        "stamina": "stamina",
        "intelligence": "battle_iq",
    }.get(field_name, "other")


def mediawiki_api_from_url(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.path.endswith("/api.php"):
        return url
    if "api.php" in parsed.path:
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    return None


def title_from_wiki_url(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    if params.get("title"):
        return params["title"][0].replace("_", " ")
    last = parsed.path.rstrip("/").split("/")[-1]
    if not last or last == "api.php":
        return None
    return unquote(last).replace("_", " ")


# Filesystem filename components cap at 255 bytes. Scoped-form names can
# carry whole paragraphs of page text (e.g. a form key that is a section
# summary), so an unguarded slug blows past the limit and the write dies
# with OSError [Errno 36]. Cap the target at 250 bytes, not 255: the YAML
# writer stages through a ".<name>.tmp" sibling (5 bytes longer), so a
# 255-byte target would still blow up on the temp file. Truncate
# deterministically with a hash suffix: the same input always maps to the
# same filename, and two different long names never collide into one file.
MAX_PROFILE_FILENAME_BYTES = 250
# DB btree cap on the indexed name is 2704 bytes (TOAST-compressed size);
# 1000 bytes is far above any legitimate character/form name and far
# below the poison class (both poisons were ~5000 bytes).
MAX_PROFILE_NAME_BYTES = 1000


def safe_profile_filename(name: str) -> str:
    """Slug ``name`` into a ``.yaml`` filename that always fits 250 bytes
    (255 minus the 5-byte ``.<name>.tmp`` staging sibling the YAML writer
    creates next to it)."""
    slug = slugify(name)
    filename = f"{slug}.yaml"
    if len(filename.encode("utf-8")) <= MAX_PROFILE_FILENAME_BYTES:
        return filename
    digest = hashlib.sha256(slug.encode("utf-8")).hexdigest()[:8]
    keep = MAX_PROFILE_FILENAME_BYTES - len(".yaml") - len(digest) - 1
    stem = slug[:keep].rstrip("-")
    return f"{stem}-{digest}.yaml"


def profile_output_path(base_dir: Path, row: RosterRow) -> Path:
    return (
        base_dir
        / slugify(row.category)
        / slugify(row.franchise)
        / safe_profile_filename(row.name)
    )


def character_row_id(row: RosterRow) -> str:
    return slugify(f"{row.category}-{row.franchise}-{row.name}")


def row_fingerprint(row: RosterRow) -> str:
    return stable_hash(
        {
            "category": row.category,
            "franchise": row.franchise,
            "name": row.name,
            "aliases": row.aliases,
            "wiki_title": row.wiki_title,
            "wiki_url": row.wiki_url,
            **({"wiki_page_id": str(row.wiki_page_id)} if row.wiki_page_id else {}),
        }
    )


def roster_state_key(input_path: Path | None, roster_id: str | None) -> str:
    path_key = input_path.resolve().as_posix() if input_path else "single-character"
    return f"{roster_id or 'default'}::{path_key}"


def empty_roster_state() -> dict[str, Any]:
    return {
        "cursor_index": 0,
        "completed": {},
        "needs_review": {},
        "failed": {},
        "last_processed_at": None,
    }


def load_json_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def write_json_state_atomic(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f"{path.name}.tmp")
    temp_path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    temp_path.replace(path)


def get_roster_state(
    state: dict[str, Any],
    *,
    input_path: Path | None,
    roster_id: str | None,
) -> tuple[str, dict[str, Any]]:
    key = roster_state_key(input_path, roster_id)
    rosters = state.setdefault("rosters", {})
    roster_state = rosters.setdefault(key, empty_roster_state())
    for field_name, default in empty_roster_state().items():
        roster_state.setdefault(field_name, default)
    return key, roster_state


def reset_roster_state(
    state: dict[str, Any],
    *,
    input_path: Path | None,
    roster_id: str | None,
) -> None:
    state.setdefault("rosters", {}).pop(roster_state_key(input_path, roster_id), None)


def row_is_done(
    row: RosterRow,
    *,
    output_dir: Path,
    needs_review_dir: Path,
    roster_state: dict[str, Any],
    skip_needs_review_existing: bool,
) -> tuple[bool, str | None]:
    row_id = character_row_id(row)
    fingerprint = row_fingerprint(row)
    if profile_output_path(output_dir, row).exists():
        roster_state.setdefault("completed", {})[row_id] = fingerprint
        return True, "completed"
    if skip_needs_review_existing and profile_output_path(needs_review_dir, row).exists():
        roster_state.setdefault("needs_review", {})[row_id] = fingerprint
        return True, "needs_review"
    if roster_state.get("completed", {}).get(row_id) == fingerprint:
        return True, "completed"
    if (
        skip_needs_review_existing
        and roster_state.get("needs_review", {}).get(row_id) == fingerprint
    ):
        return True, "needs_review"
    return False, None


def queue_summary_for_rows(
    rows: list[RosterRow],
    *,
    output_dir: Path,
    needs_review_dir: Path,
    roster_state: dict[str, Any],
    skip_needs_review_existing: bool,
) -> QueueCycleSummary:
    summary = QueueCycleSummary(roster_rows=len(rows))
    for row in rows:
        done, done_type = row_is_done(
            row,
            output_dir=output_dir,
            needs_review_dir=needs_review_dir,
            roster_state=roster_state,
            skip_needs_review_existing=skip_needs_review_existing,
        )
        if done_type == "completed":
            summary.completed += 1
        elif done_type == "needs_review":
            summary.needs_review += 1
        if not done:
            summary.pending += 1
    return summary


def select_queue_rows(
    rows: list[RosterRow],
    *,
    output_dir: Path,
    needs_review_dir: Path,
    roster_state: dict[str, Any],
    skip_needs_review_existing: bool,
    max_per_cycle: int,
) -> tuple[list[tuple[int, RosterRow]], QueueCycleSummary]:
    selected: list[tuple[int, RosterRow]] = []
    start_index = min(int(roster_state.get("cursor_index", 0) or 0), len(rows))
    index = start_index
    limit = max_per_cycle if max_per_cycle and max_per_cycle > 0 else len(rows)

    while index < len(rows) and len(selected) < limit:
        row = rows[index]
        done, _done_type = row_is_done(
            row,
            output_dir=output_dir,
            needs_review_dir=needs_review_dir,
            roster_state=roster_state,
            skip_needs_review_existing=skip_needs_review_existing,
        )
        index += 1
        if done:
            continue
        selected.append((index - 1, row))

    roster_state["cursor_index"] = index
    summary = queue_summary_for_rows(
        rows,
        output_dir=output_dir,
        needs_review_dir=needs_review_dir,
        roster_state=roster_state,
        skip_needs_review_existing=skip_needs_review_existing,
    )
    return selected, summary


def mark_queue_result(
    roster_state: dict[str, Any],
    row: RosterRow,
    result: HarvestResult,
) -> None:
    row_id = character_row_id(row)
    fingerprint = row_fingerprint(row)
    if result.errors:
        failed = roster_state.setdefault("failed", {}).setdefault(row_id, {})
        failed["fingerprint"] = fingerprint
        failed["error_count"] = int(failed.get("error_count", 0)) + 1
        failed["last_error"] = "; ".join(result.errors)
    if result.status == "auto_generated":
        roster_state.setdefault("completed", {})[row_id] = fingerprint
        roster_state.setdefault("failed", {}).pop(row_id, None)
    elif result.status == "needs_review":
        roster_state.setdefault("needs_review", {})[row_id] = fingerprint
    roster_state["last_processed_at"] = now_iso()


def print_queue_summary(summary: QueueCycleSummary) -> None:
    print("QUEUE SUMMARY")
    print(f"  roster_rows: {summary.roster_rows}")
    print(f"  completed: {summary.completed}")
    print(f"  needs_review: {summary.needs_review}")
    print(f"  pending: {summary.pending}")
    print(f"  processed_this_cycle: {summary.processed_this_cycle}")
    print(f"  generated_this_cycle: {summary.generated_this_cycle}")
    print(f"  needs_review_this_cycle: {summary.needs_review_this_cycle}")
    print(f"  failed_this_cycle: {summary.failed_this_cycle}")
    print(f"  revid_checked: {summary.revid_checked}")
    print(f"  revid_skipped: {summary.revid_skipped}")
    print(f"  revid_changed: {summary.revid_changed}")
    print(f"  rc_injected: {summary.rc_injected}")


def read_roster_csv(path: Path) -> list[RosterRow]:
    rows = []
    with path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for raw in reader:
            name = (raw.get("name") or "").strip()
            if not name:
                continue
            aliases = [
                alias.strip()
                for alias in (raw.get("aliases") or "").split("|")
                if alias.strip()
            ]
            rows.append(
                RosterRow(
                    category=(raw.get("category") or "unknown").strip(),
                    franchise=(raw.get("franchise") or "unknown").strip(),
                    name=name,
                    aliases=aliases,
                    wiki_title=(raw.get("wiki_title") or "").strip() or None,
                    wiki_url=(raw.get("wiki_url") or "").strip() or None,
                    wiki_page_id=(raw.get("wiki_page_id") or "").strip() or None,
                )
            )
    return rows


def single_row_from_args(args: argparse.Namespace) -> RosterRow:
    aliases = [alias.strip() for alias in (args.aliases or "").split("|") if alias.strip()]
    return RosterRow(
        category=args.category,
        franchise=args.franchise,
        name=args.character,
        aliases=aliases,
        wiki_title=args.wiki_title,
        wiki_url=args.wiki_url,
        wiki_page_id=getattr(args, "wiki_page_id", None),
    )


async def safe_call(coro_factory, errors: list[str], message: str):
    try:
        return await coro_factory()
    except Exception as exc:
        errors.append(f"{message}: {exc}")
        return None


def parse_retry_after(value: str | None) -> float:
    if not value:
        return 60.0
    try:
        return max(float(value), 1.0)
    except ValueError:
        return 60.0


def stable_hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=True, default=str).encode("utf-8")
    ).hexdigest()


def stable_hash_without_profile_hash(profile: dict[str, Any]) -> str:
    clone = json.loads(json.dumps(profile, sort_keys=True, default=str))
    clone["profile_hash"] = ""
    return stable_hash(clone)


def slugify(value: str) -> str:
    value = value.strip().lower()
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-") or "unknown"


def now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def write_yaml(path: Path, data: dict[str, Any]) -> None:
    validate = CharacterProfile.model_validate if data.get("battle_eligible") else None
    yaml_io.write_yaml(
        path,
        data,
        validate=validate,
        width=100,
    )


def print_extraction_debug(wiki_source: dict[str, Any] | None, profile: dict[str, Any]) -> None:
    print("[debug-extract]", flush=True)
    if not wiki_source:
        print("  selected_title: <none>", flush=True)
        print("  revision_id: <none>", flush=True)
        print("  extracted_fields: []", flush=True)
        print(f"  eligibility_reasons: {profile['generation']['ineligible_reasons']}", flush=True)
        return
    raw_content = wiki_source.get("raw_content") or ""
    print(f"  selected_title: {wiki_source.get('title')}", flush=True)
    print(f"  revision_id: {wiki_source.get('revision_id')}", flush=True)
    for needle in (
        "Tier",
        "Attack Potency",
        "Speed",
        "Durability",
        "Powers and Abilities",
        "Standard Equipment",
        "Weaknesses",
    ):
        print(f"  contains_{slugify(needle)}: {needle in raw_content}", flush=True)
    print(f"  extracted_fields: {sorted((wiki_source.get('fields') or {}).keys())}", flush=True)
    print(f"  eligibility_reasons: {profile['generation']['ineligible_reasons']}", flush=True)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate enriched character YAML profiles")
    parser.add_argument("--input", type=Path, help="Roster CSV path")
    parser.add_argument("--character", help="Single character name")
    parser.add_argument("--category", default="unknown", help="Single-character category")
    parser.add_argument("--franchise", default="unknown", help="Single-character franchise")
    parser.add_argument("--aliases", default="", help="Pipe-separated aliases for single-character mode")
    parser.add_argument("--wiki-title", help="MediaWiki page title for single-character mode")
    parser.add_argument("--wiki-url", help="MediaWiki page URL or api.php URL")
    parser.add_argument("--wiki-page-id", help="Known MediaWiki page ID; preserves identity when a title moves")
    parser.add_argument("--mediawiki-api", default=DEFAULT_MEDIAWIKI_API)
    parser.add_argument("--output", type=Path, default=Path("profiles/generated"))
    parser.add_argument("--needs-review", type=Path, default=Path("profiles/needs_review"))
    parser.add_argument("--cache-dir", type=Path, default=Path("data/cache"))
    parser.add_argument("--state-file", type=Path, default=Path("data/harvest_state.json"))
    parser.add_argument("--queue-mode", action="store_true", help="Process roster rows as a durable queue")
    parser.add_argument("--quiet-skips", action="store_true", help="Do not print skipped_existing rows")
    parser.add_argument(
        "--skip-needs-review-existing",
        action="store_true",
        help="Treat existing needs_review profiles as completed queue items",
    )
    parser.add_argument("--max-total", type=int, default=0, help="Stop after this many pending rows")
    parser.add_argument("--reset-state", action="store_true", help="Reset this roster queue state")
    parser.add_argument("--roster-id", help="Optional stable roster identifier for queue state")
    parser.add_argument("--force", action="store_true", help="Regenerate existing profiles")
    parser.add_argument("--no-cache", action="store_true", help="Ignore existing raw response cache")
    parser.add_argument("--debug-extract", action="store_true", help="Print MediaWiki extraction details")
    parser.add_argument("--loop", action="store_true", help="Keep processing the roster forever")
    parser.add_argument("--idle-sleep", type=float, default=120)
    parser.add_argument("--max-per-cycle", type=int, default=0)
    return parser


async def run_once(args: argparse.Namespace) -> list[HarvestResult]:
    if args.input:
        rows = read_roster_csv(args.input)
    elif args.character:
        rows = [single_row_from_args(args)]
    else:
        raise SystemExit("--input or --character is required")

    if args.max_per_cycle and args.max_per_cycle > 0:
        rows = rows[: args.max_per_cycle]

    cache = RawCache(args.cache_dir)
    http = HttpClient(
        cache=cache,
        user_agent=os.getenv("HARVEST_USER_AGENT", "ai-nerd-fight-bot/0.1"),
        min_interval_seconds=float(os.getenv("HARVEST_MIN_INTERVAL_SECONDS", "2")),
        use_cache=not args.no_cache,
    )
    harvester = ProfileHarvester(
        http=http,
        mediawiki_api=args.mediawiki_api,
        output_dir=args.output,
        needs_review_dir=args.needs_review,
        force=args.force,
        debug_extract=args.debug_extract,
    )
    results = []
    for row in rows:
        try:
            result = await harvester.harvest_row(row)
        except Exception as exc:  # one poison row must not kill the batch
            result = HarvestResult(
                row=row,
                output_path=None,
                status="failed",
                errors=[f"harvest_row failed for {row.name}: {exc}"],
            )
        results.append(result)
        where = result.output_path.as_posix() if result.output_path else "-"
        if not (args.quiet_skips and result.status == "skipped_existing"):
            print(f"{result.status}: {row.name} -> {where}", flush=True)
        for error in result.errors:
            print(f"  warning: {error}", flush=True)
    return results


def drain_recentchanges_feed(selected, max_per_cycle):
    """Poll the recentchanges feed, drain its queue, convert new titles to rows.

    Returns (rc_entries, rc_injected). Entries duplicating already-selected
    roster rows (by wiki title) are dropped. Never raises: on any error it
    logs and returns ([], 0) so the roster cycle is unaffected.
    Toggle: HARVEST_RECENTCHANGES=1 (default on).
    """
    if (os.environ.get("HARVEST_RECENTCHANGES", "1") or "").strip().lower() not in (
        "1", "true", "yes", "on",
    ):
        return [], 0
    try:
        from battlebot.harvest.recentchanges_feed import (
            default_queue_path as _rc_default_queue_path,
        )
        from battlebot.harvest.recentchanges_feed import (
            load_queue as _rc_load_queue,
        )
        from battlebot.harvest.recentchanges_feed import (
            poll_once as _rc_poll_once,
        )
        from battlebot.harvest.recentchanges_feed import (
            save_queue as _rc_save_queue,
        )
        _rc_poll_once()  # incremental poll; updates watermark + queue file
        _rc_queue_path = _rc_default_queue_path()
        _rc_queue = _rc_load_queue(_rc_queue_path)
        _roster_titles = {
            (row.wiki_title or row.name or "").strip().lower()
            for _, row in selected
        }
        _rc_rows = []
        _consumed = 0
        _rc_cap = max(1, max_per_cycle or 4)
        for _entry in _rc_queue:
            _consumed += 1
            if len(_rc_rows) >= _rc_cap:
                continue
            _title = (_entry.get("title") or "").strip()
            if not _title or _title.lower() in _roster_titles:
                continue
            _pageid = _entry.get("pageid")
            _rc_rows.append(
                RosterRow(
                    category="recentchanges",
                    franchise="unknown",
                    name=_title,
                    wiki_title=_title,
                    wiki_page_id=str(_pageid) if _pageid else None,
                )
            )
            _roster_titles.add(_title.lower())
        if _consumed:
            _rc_save_queue(_rc_queue_path, _rc_queue[_consumed:])
        # index -1 marks non-roster rows; mark_queue_result keys on row id, not index
        _entries = [(-1, _r) for _r in _rc_rows]
        if _entries:
            print(f"  recentchanges injected: {len(_entries)} rows", flush=True)
        return _entries, len(_entries)
    except Exception as _rc_exc:  # never let the feed break the roster cycle
        print(f"  recentchanges feed skipped: {_rc_exc}", flush=True)
        return [], 0


async def run_queue_once(args: argparse.Namespace, processed_total: int) -> tuple[list[HarvestResult], int]:
    if not args.input:
        raise SystemExit("--queue-mode requires --input")

    rows = read_roster_csv(args.input)
    state = load_json_state(args.state_file)
    if args.reset_state:
        reset_roster_state(state, input_path=args.input, roster_id=args.roster_id)
        args.reset_state = False
    _key, roster_state = get_roster_state(state, input_path=args.input, roster_id=args.roster_id)
    rc_injected = 0
    _rc_only_mode = False

    if int(roster_state.get("cursor_index", 0) or 0) >= len(rows):
        summary = queue_summary_for_rows(
            rows,
            output_dir=args.output,
            needs_review_dir=args.needs_review,
            roster_state=roster_state,
            skip_needs_review_existing=args.skip_needs_review_existing,
        )
        # A completed cursor only means that one pass ended. Failed or
        # otherwise unresolved rows remain pending and must be revisited on
        # the next roster rotation instead of becoming permanently stranded.
        if summary.pending:
            roster_state["cursor_index"] = 0
        # Roster exhausted: the recentchanges feed is still worth draining --
        # wiki pages change even when the roster pass is complete.
        _rc_only, _rc_n = drain_recentchanges_feed([], args.max_per_cycle)
        if _rc_n:
            selected = _rc_only
            summary = QueueCycleSummary()
            rc_injected = _rc_n
            _rc_only_mode = True
        else:
            print_queue_summary(summary)
            write_json_state_atomic(args.state_file, state)
            return [], processed_total

    if not _rc_only_mode:
        selected, summary = select_queue_rows(
            rows,
            output_dir=args.output,
            needs_review_dir=args.needs_review,
            roster_state=roster_state,
            skip_needs_review_existing=args.skip_needs_review_existing,
            max_per_cycle=args.max_per_cycle,
        )
    if not _rc_only_mode:
        rc_entries, rc_injected = drain_recentchanges_feed(selected, args.max_per_cycle)
        selected = selected + rc_entries
    if args.max_total and args.max_total > 0:
        remaining = max(args.max_total - processed_total, 0)
        selected = selected[:remaining]

    cache = RawCache(args.cache_dir)
    http = HttpClient(
        cache=cache,
        user_agent=os.getenv("HARVEST_USER_AGENT", "ai-nerd-fight-bot/0.1"),
        min_interval_seconds=float(os.getenv("HARVEST_MIN_INTERVAL_SECONDS", "2")),
        use_cache=not args.no_cache,
    )
    harvester = ProfileHarvester(
        http=http,
        mediawiki_api=args.mediawiki_api,
        output_dir=args.output,
        needs_review_dir=args.needs_review,
        force=args.force,
        debug_extract=args.debug_extract,
    )

    # --- revid change detection: skip pages whose wiki revision is unchanged ---
    from battlebot.harvest.revid_checker import RevidGate
    revid_gate = RevidGate(harvester.mw)
    to_harvest, _revid_decisions = await revid_gate.filter_rows(
        [row for _index, row in selected],
        output_dir=args.output,
        needs_review_dir=args.needs_review,
    )
    keep_ids = {id(row) for row in to_harvest}
    selected = [(index, row) for index, row in selected if id(row) in keep_ids]
    revid_gate.log_summary()
    # --- end revid gate ---

    results = []
    for _index, row in selected:
        try:
            result = await harvester.harvest_row(row)
        except Exception as exc:  # one poison row must not kill the run
            result = HarvestResult(
                row=row,
                output_path=None,
                status="failed",
                errors=[f"harvest_row failed for {row.name}: {exc}"],
            )
        results.append(result)
        mark_queue_result(roster_state, row, result)
        summary.processed_this_cycle += 1
        if result.status == "auto_generated":
            summary.generated_this_cycle += 1
        elif result.status == "needs_review":
            summary.needs_review_this_cycle += 1
        if result.errors:
            summary.failed_this_cycle += 1
        where = result.output_path.as_posix() if result.output_path else "-"
        if not (args.quiet_skips and result.status == "skipped_existing"):
            print(f"{result.status}: {row.name} -> {where}", flush=True)
        for error in result.errors:
            print(f"  warning: {error}", flush=True)

    processed_total += len(selected)
    final_summary = queue_summary_for_rows(
        rows,
        output_dir=args.output,
        needs_review_dir=args.needs_review,
        roster_state=roster_state,
        skip_needs_review_existing=args.skip_needs_review_existing,
    )
    final_summary.processed_this_cycle = summary.processed_this_cycle
    final_summary.generated_this_cycle = summary.generated_this_cycle
    final_summary.needs_review_this_cycle = summary.needs_review_this_cycle
    final_summary.failed_this_cycle = summary.failed_this_cycle
    final_summary.revid_checked = revid_gate.stats["revid_checked"]
    final_summary.revid_skipped = revid_gate.stats["revid_skipped"]
    final_summary.revid_changed = revid_gate.stats["revid_changed"]
    final_summary.rc_injected = rc_injected
    print_queue_summary(final_summary)
    write_json_state_atomic(args.state_file, state)
    return results, processed_total


async def async_main(args: argparse.Namespace) -> None:
    processed_total = 0
    while True:
        if args.queue_mode:
            _results, processed_total = await run_queue_once(args, processed_total)
        else:
            results = await run_once(args)
            processed_total += len([result for result in results if result.status != "skipped_existing"])
        if args.max_total and args.max_total > 0 and processed_total >= args.max_total:
            return
        if not args.loop:
            return
        await asyncio.sleep(args.idle_sleep)


def main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()
    asyncio.run(async_main(args))


if __name__ == "__main__":
    main()
