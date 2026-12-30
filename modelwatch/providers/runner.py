"""Runner and artifact writer for Phase 2 provider adapters."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import httpx

from modelwatch.contract_api import (
    FEED_LOOKBACK_DAYS,
    merge_provider_events_into_v1_feed,
)
from modelwatch.json_output import dump_model_line, write_model_json
from modelwatch.providers.anthropic import AnthropicAdapter
from modelwatch.providers.azure import AzureAdapter
from modelwatch.providers.base import ProviderAdapter, ProviderFetchResult
from modelwatch.providers.bedrock import BedrockAdapter
from modelwatch.providers.deepinfra import DeepInfraAdapter
from modelwatch.providers.fireworks import FireworksAdapter
from modelwatch.providers.google import GoogleAdapter
from modelwatch.providers.openai import OpenAIAdapter
from modelwatch.providers.schemas import (
    CandidateDiff,
    ProviderCatalogOutput,
    ProviderIndexEntry,
    ProviderIndexOutput,
    ProviderName,
    ProviderSnapshotState,
    ProviderStagingQueue,
    SanityCheckResult,
    SourceKind,
)
from modelwatch.providers.staging import (
    compute_candidate_diffs,
    evaluate_scrape_sanity,
    load_provider_state,
    load_staging_queue,
    merge_staging_candidates,
    save_provider_state,
    save_staging_queue,
)
from modelwatch.providers.together import TogetherAdapter
from modelwatch.providers.vertex import VertexAdapter
from modelwatch.schemas import LifecycleEventRecord

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_STATE_DIR = ROOT / "data" / "snapshots" / "providers"
DEFAULT_OUTPUT_DIR = ROOT / "web" / "public" / "data" / "v1" / "providers"
DEFAULT_TIMEOUT_SECONDS = 30.0

TIER1_ADAPTERS: dict[ProviderName, ProviderAdapter] = {
    "openai": OpenAIAdapter(),
    "anthropic": AnthropicAdapter(),
    "google": GoogleAdapter(),
}

TIER2_ADAPTERS: dict[ProviderName, ProviderAdapter] = {
    "bedrock": BedrockAdapter(),
    "vertex": VertexAdapter(),
    "azure": AzureAdapter(),
}

TIER3_ADAPTERS: dict[ProviderName, ProviderAdapter] = {
    "together": TogetherAdapter(),
    "fireworks": FireworksAdapter(),
    "deepinfra": DeepInfraAdapter(),
}

ALL_ADAPTERS: dict[ProviderName, ProviderAdapter] = {
    **TIER1_ADAPTERS,
    **TIER2_ADAPTERS,
    **TIER3_ADAPTERS,
}


@dataclass(frozen=True)
class ProviderRunOutcome:
    provider: ProviderName
    fetch: ProviderFetchResult
    sanity: SanityCheckResult
    diffs: list[CandidateDiff]
    state: ProviderSnapshotState
    staged: bool
    had_previous: bool = False


def candidate_diff_to_lifecycle_event(diff: CandidateDiff) -> LifecycleEventRecord:
    """Convert a verified provider ``CandidateDiff`` into a v1 feed event."""
    if diff.kind == "model_removed":
        event_name = "model_delisted"
    elif diff.kind == "price_changed":
        event_name = "price_change"
    elif diff.kind == "sunset_changed":
        event_name = "expiration_set" if diff.new_value else "expiration_cleared"
    else:
        event_name = diff.kind
    details: dict[str, object] = {
        "provider": diff.provider,
        "source_kind": diff.source_kind,
        "source_url": diff.source_url,
        "parser_version": diff.parser_version,
    }
    if diff.content_sha256:
        details["content_sha256"] = diff.content_sha256
    return LifecycleEventRecord(
        detected_at=diff.detected_at,
        event=event_name,
        model_id=diff.canonical_key,
        field=diff.field,
        old_value=diff.old_value,
        new_value=diff.new_value,
        details=details,
    )


def _load_provider_events_log(
    path: Path,
    *,
    cutoff: datetime,
) -> list[LifecycleEventRecord]:
    if not path.exists():
        return []
    events: list[LifecycleEventRecord] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        event = LifecycleEventRecord.model_validate_json(line)
        if event.detected_at >= cutoff:
            events.append(event)
    return events


def _save_provider_events_log(
    path: Path,
    events: list[LifecycleEventRecord],
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(dump_model_line(event) + "\n" for event in events),
        encoding="utf-8",
    )


def _doc_checksum_signature(docs: list[tuple[str, str]]) -> str | None:
    if not docs:
        return None
    parts = [f"{url}={checksum}" for url, checksum in sorted(docs)]
    return ";".join(parts)


def _expected_schema_checksum(
    previous: ProviderSnapshotState | None,
    current: ProviderFetchResult,
) -> str | None:
    if previous is None or not previous.docs:
        return None
    curr_urls = {doc.url for doc in current.docs}
    matched = [
        (doc.url, doc.schema_checksum) for doc in previous.docs if doc.url in curr_urls
    ]
    return _doc_checksum_signature(matched)


def _actual_schema_checksum(
    previous: ProviderSnapshotState | None,
    current: ProviderFetchResult,
) -> str | None:
    if previous is None or not previous.docs:
        return current.schema_checksum or None
    prev_urls = {doc.url for doc in previous.docs}
    matched = [
        (doc.url, doc.schema_checksum) for doc in current.docs if doc.url in prev_urls
    ]
    return _doc_checksum_signature(matched)


def _combined_docs_hash(fetch: ProviderFetchResult) -> str | None:
    if not fetch.docs:
        return None
    return ";".join(
        f"{doc.url}={doc.content_sha256[:12]}"
        for doc in sorted(fetch.docs, key=lambda d: d.url)
    )


def evaluate_and_update_provider(
    fetch: ProviderFetchResult,
    previous: ProviderSnapshotState | None,
) -> ProviderRunOutcome:
    """Apply sanity checks and decide whether to verify or stage diffs."""
    prev_records = previous.records if previous is not None else []
    expected_checksum = _expected_schema_checksum(previous, fetch)
    actual_checksum = _actual_schema_checksum(previous, fetch)

    sanity = evaluate_scrape_sanity(
        prev_records,
        fetch.records,
        expected_schema_checksum=expected_checksum,
        actual_schema_checksum=actual_checksum,
        previous_parser_version=previous.parser_version if previous else None,
        current_parser_version=fetch.parser_version,
        fetch_errors=fetch.errors,
    )
    primary_source_url = (
        fetch.docs[0].url
        if fetch.docs
        else (fetch.records[0].source_url if fetch.records else "")
    )
    primary_source_kind: SourceKind = (
        "official_docs_page" if fetch.docs else "public_api"
    )
    diffs = compute_candidate_diffs(
        fetch.provider,
        prev_records,
        fetch.records,
        source_url=primary_source_url,
        source_kind=primary_source_kind,
        content_hash=_combined_docs_hash(fetch),
        parser_version=fetch.parser_version,
        detected_at=fetch.fetched_at,
        sanity=sanity,
    )
    staged = not sanity.ok
    if staged and previous is not None:
        # Keep the last verified records intact when sanity checks fail.
        next_state = previous.model_copy(
            update={"last_fetched_at": fetch.fetched_at},
        )
    else:
        next_state = ProviderSnapshotState(
            provider=fetch.provider,
            parser_version=fetch.parser_version,
            last_fetched_at=fetch.fetched_at,
            last_verified_at=fetch.fetched_at if not staged else None,
            docs=fetch.docs,
            records=fetch.records,
        )
    return ProviderRunOutcome(
        provider=fetch.provider,
        fetch=fetch,
        sanity=sanity,
        diffs=diffs,
        state=next_state,
        staged=staged,
        had_previous=previous is not None,
    )


def write_provider_artifacts(
    outcomes: list[ProviderRunOutcome],
    *,
    state_dir: Path = DEFAULT_STATE_DIR,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    generated_at: datetime | None = None,
) -> Path:
    now = generated_at or datetime.now(UTC)
    state_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    staging_path = output_dir / "staging.json"
    existing_queue = load_staging_queue(staging_path)
    all_candidates = list(existing_queue.candidates) if existing_queue else []
    new_pending: list[CandidateDiff] = []
    new_verified_events: list[LifecycleEventRecord] = []
    index_entries: list[ProviderIndexEntry] = []

    for outcome in sorted(outcomes, key=lambda o: o.provider):
        save_provider_state(state_dir / f"{outcome.provider}.json", outcome.state)
        pending_for_provider = [
            diff for diff in outcome.diffs if diff.status == "pending"
        ]
        new_pending.extend(pending_for_provider)
        # Skip initial baseline (no previous state) and staged/pending diffs.
        if outcome.had_previous and not outcome.staged:
            for diff in outcome.diffs:
                if diff.status == "auto_verified":
                    new_verified_events.append(candidate_diff_to_lifecycle_event(diff))

        catalog = ProviderCatalogOutput(
            provider=outcome.provider,
            generated_at=now,
            verified_at=outcome.state.last_verified_at,
            model_count=len(outcome.state.records),
            source_kinds=outcome.fetch.source_kinds,
            docs=outcome.state.docs,
            models=outcome.state.records,
            errors=outcome.fetch.errors,
            skipped_sources=outcome.fetch.skipped_sources,
        )
        write_model_json(output_dir / f"{outcome.provider}.json", catalog)

        status: Literal["ok", "staged", "partial", "error"]
        if outcome.staged:
            status = "staged"
        elif outcome.fetch.errors and not outcome.state.records:
            status = "error"
        elif outcome.fetch.errors:
            status = "partial"
        else:
            status = "ok"

        index_entries.append(
            ProviderIndexEntry(
                provider=outcome.provider,
                model_count=len(outcome.state.records),
                verified_at=outcome.state.last_verified_at,
                source_kinds=outcome.fetch.source_kinds,
                pending_candidates=len(pending_for_provider),
                status=status,
                errors=outcome.fetch.errors,
            ),
        )

    merged_candidates = merge_staging_candidates(all_candidates, new_pending)
    save_staging_queue(
        staging_path,
        ProviderStagingQueue(generated_at=now, candidates=merged_candidates),
    )
    index_output = ProviderIndexOutput(generated_at=now, providers=index_entries)
    write_model_json(output_dir / "index.json", index_output)

    cutoff = now - timedelta(days=FEED_LOOKBACK_DAYS)
    events_log_path = state_dir / "events.jsonl"
    prior_events = _load_provider_events_log(events_log_path, cutoff=cutoff)
    seen_events: set[tuple[str, str, str, str | None, str | None, str | None]] = set()
    persisted_events: list[LifecycleEventRecord] = []
    for event in [*prior_events, *new_verified_events]:
        if event.detected_at < cutoff:
            continue
        key = (
            event.detected_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            event.model_id,
            event.event,
            event.field,
            event.old_value,
            event.new_value,
        )
        if key in seen_events:
            continue
        seen_events.add(key)
        persisted_events.append(event)
    persisted_events.sort(
        key=lambda event: (
            -event.detected_at.timestamp(),
            event.model_id,
            event.event,
            event.field or "",
        ),
    )
    _save_provider_events_log(events_log_path, persisted_events)

    v1_events_dir = output_dir.parent / "events"
    if persisted_events and v1_events_dir.exists():
        merge_provider_events_into_v1_feed(
            v1_events_dir,
            persisted_events,
            generated_at=now,
        )
    return output_dir


async def run_providers(
    adapters: list[ProviderAdapter],
    *,
    state_dir: Path = DEFAULT_STATE_DIR,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    client: httpx.AsyncClient | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> list[ProviderRunOutcome]:
    started = now or datetime.now(UTC)

    async def _execute(http_client: httpx.AsyncClient) -> list[ProviderRunOutcome]:
        fetches = await asyncio.gather(
            *(adapter.fetch(http_client, now=started) for adapter in adapters),
        )
        outcomes: list[ProviderRunOutcome] = []
        for fetched in fetches:
            prev = load_provider_state(state_dir / f"{fetched.provider}.json")
            outcomes.append(evaluate_and_update_provider(fetched, prev))
        return outcomes

    if client is not None:
        outcomes = await _execute(client)
    else:
        async with httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT_SECONDS,
            follow_redirects=True,
        ) as owned_client:
            outcomes = await _execute(owned_client)

    if not dry_run:
        write_provider_artifacts(
            outcomes,
            state_dir=state_dir,
            output_dir=output_dir,
            generated_at=started,
        )
    return outcomes


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m modelwatch.providers.runner",
        description="Fetch direct provider catalogs and stage risky diffs.",
    )
    parser.add_argument(
        "--tier",
        choices=("1", "2", "3", "all"),
        default="all",
        help="Provider tier to run when --providers is omitted (default: all).",
    )
    parser.add_argument(
        "--providers",
        default=None,
        help="Comma-separated provider names (overrides --tier).",
    )
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUTPUT_DIR))
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.providers is not None:
        names = [
            part.strip().lower() for part in args.providers.split(",") if part.strip()
        ]
    elif args.tier == "1":
        names = sorted(TIER1_ADAPTERS)
    elif args.tier == "2":
        names = sorted(TIER2_ADAPTERS)
    elif args.tier == "3":
        names = sorted(TIER3_ADAPTERS)
    else:
        names = sorted(ALL_ADAPTERS)
    unknown = [name for name in names if name not in ALL_ADAPTERS]
    if unknown:
        print(f"error: unknown provider(s): {', '.join(unknown)}")
        return 2
    selected = [ALL_ADAPTERS[name] for name in names]
    outcomes = asyncio.run(
        run_providers(
            selected,
            state_dir=Path(args.state_dir),
            output_dir=Path(args.out_dir),
            dry_run=args.dry_run,
        ),
    )
    for outcome in outcomes:
        pending = sum(1 for d in outcome.diffs if d.status == "pending")
        print(
            f"{outcome.provider}: models={len(outcome.state.records)} "
            f"diffs={len(outcome.diffs)} pending={pending} "
            f"staged={outcome.staged} errors={len(outcome.fetch.errors)}",
        )
        for err in outcome.fetch.errors:
            print(f"  error: {err}")
        for skip in outcome.fetch.skipped_sources:
            print(f"  skipped: {skip}")
        for reason in outcome.sanity.reasons:
            print(f"  guard: {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
