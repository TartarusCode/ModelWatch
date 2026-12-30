"""Published v1 contract artifacts for CLI and machine consumers.

The SPA bundle is large; the v1 feed is deliberately compact and versioned:

- ``v1/index.json``: one-line summaries for every live model
- ``v1/contracts/<encoded-id>.json``: full contract for one model
- ``v1/events/recent.jsonl``: lifecycle + price events from the last 90 days
- ``v1/events/active.json``: active price changes + lifecycle events (24h)
- ``v1/events/feed.atom``: Atom feed over recent events
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape

from modelwatch.history import encode_model_id
from modelwatch.json_output import dump_model_line, dumps_json
from modelwatch.model_filters import is_latest_alias_model_id
from modelwatch.pricing_schedule import (
    discount_per_million,
    per_million_or_none,
    standard_per_million,
)
from modelwatch.schemas import (
    EnrichedModel,
    LifecycleEventRecord,
    PriceChangeRecord,
)

SCHEMA_VERSION = "1"
FEED_LOOKBACK_DAYS = 90
ACTIVE_LIFECYCLE_HOURS = 24
ATOM_ENTRY_LIMIT = 100
ATOM_NAMESPACE = "http://www.w3.org/2005/Atom"
FEED_SITE_URL = "https://tartaruscode.github.io/ModelWatch"


def _iso_z(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _fmt_million(value: Decimal | None) -> str | None:
    return f"{value:.6f}" if value is not None else None


def price_change_to_feed_event(episode: PriceChangeRecord) -> LifecycleEventRecord:
    details: dict[str, object] = {
        "direction": episode.direction,
        "pct_change": episode.pct_change,
        "delta_per_million_usd": episode.delta_per_million_usd,
        "status": episode.status,
        "tier": episode.tier,
        "episode_start_per_million_usd": episode.episode_start_per_million_usd,
    }
    if episode.recovered_at is not None:
        details["recovered_at"] = _iso_z(episode.recovered_at)
    if episode.recovered_per_million_usd is not None:
        details["recovered_per_million_usd"] = episode.recovered_per_million_usd
    if episode.settled_at is not None:
        details["settled_at"] = _iso_z(episode.settled_at)
    if episode.settled_per_million_usd is not None:
        details["settled_per_million_usd"] = episode.settled_per_million_usd
    return LifecycleEventRecord(
        detected_at=episode.detected_at,
        event="price_change",
        model_id=episode.model_id,
        field=episode.field,
        old_value=episode.old_per_million_usd,
        new_value=episode.new_per_million_usd,
        details=details,
    )


def build_feed_events(
    episodes: list[PriceChangeRecord],
    lifecycle_events: list[LifecycleEventRecord],
    *,
    now: datetime,
    lookback_days: int = FEED_LOOKBACK_DAYS,
) -> list[LifecycleEventRecord]:
    cutoff = now - timedelta(days=lookback_days)
    events: list[LifecycleEventRecord] = [
        price_change_to_feed_event(episode)
        for episode in episodes
        if episode.detected_at >= cutoff
        and not is_latest_alias_model_id(episode.model_id)
    ]
    events.extend(
        event
        for event in lifecycle_events
        if event.detected_at >= cutoff and not is_latest_alias_model_id(event.model_id)
    )
    events.sort(
        key=lambda event: (
            -event.detected_at.timestamp(),
            event.model_id,
            event.event,
            event.field or "",
        ),
    )
    return events


def _endpoint_records(entry: EnrichedModel) -> list[dict[str, object]]:
    endpoints = sorted(
        entry.provider_stats.provider_endpoints,
        key=lambda endpoint: (
            endpoint.provider_name.lower(),
            endpoint.name.lower(),
            endpoint.context_length or 0,
        ),
    )
    return [
        {
            "provider_name": endpoint.provider_name,
            "name": endpoint.name,
            "context_length": endpoint.context_length,
            "prompt_per_million": _fmt_million(
                per_million_or_none(endpoint.pricing.prompt),
            ),
            "completion_per_million": _fmt_million(
                per_million_or_none(endpoint.pricing.completion),
            ),
            "uptime_last_30m": endpoint.uptime_last_30m,
        }
        for endpoint in endpoints
    ]


def _model_summary(
    entry: EnrichedModel, *, active_change_count: int
) -> dict[str, object]:
    model = entry.model
    standard = standard_per_million(model)
    discount = discount_per_million(model)
    return {
        "id": model.id,
        "name": model.name,
        "canonical_slug": model.canonical_slug,
        "context_length": model.context_length,
        "expiration_date": model.expiration_date,
        "prompt_per_million": _fmt_million(standard.get("prompt")),
        "completion_per_million": _fmt_million(standard.get("completion")),
        "prompt_offpeak_per_million": _fmt_million(discount.get("prompt")),
        "completion_offpeak_per_million": _fmt_million(discount.get("completion")),
        "endpoint_count": len(entry.provider_stats.provider_endpoints),
        "active_change_count": active_change_count,
        "supported_parameters": model.supported_parameters,
        "status": "active",
    }


def build_contract_document(
    entry: EnrichedModel,
    *,
    generated_at: datetime,
    active_events: list[LifecycleEventRecord],
    recent_events: list[LifecycleEventRecord],
) -> dict[str, object]:
    model = entry.model
    standard = standard_per_million(model)
    discount = discount_per_million(model)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _iso_z(generated_at),
        "model": {
            "id": model.id,
            "canonical_slug": model.canonical_slug,
            "name": model.name,
            "created": model.created,
            "context_length": model.context_length,
            "expiration_date": model.expiration_date,
            "status": "active",
            "architecture": model.architecture.model_dump(mode="json"),
            "top_provider": model.top_provider.model_dump(mode="json"),
            "supported_parameters": model.supported_parameters,
            "pricing_schedule": (
                model.pricing_schedule.model_dump(mode="json")
                if model.pricing_schedule is not None
                else None
            ),
        },
        "pricing_per_million": {
            "standard": {
                field: _fmt_million(value) for field, value in sorted(standard.items())
            },
            "minimum": {
                field: _fmt_million(value) for field, value in sorted(discount.items())
            },
        },
        "endpoints": _endpoint_records(entry),
        "active_changes": [event.model_dump(mode="json") for event in active_events],
        "recent_events": [event.model_dump(mode="json") for event in recent_events],
    }


def _atom_feed(
    events: list[LifecycleEventRecord],
    *,
    generated_at: datetime,
    title: str = "ModelWatch events",
    feed_id: str = "urn:modelwatch:events",
    self_url: str | None = None,
    link_url: str | None = None,
) -> str:
    updated = _iso_z(generated_at)
    resolved_self = self_url or f"{FEED_SITE_URL}/data/v1/events/feed.atom"
    resolved_link = link_url or f"{FEED_SITE_URL}/data/v1/events/recent.jsonl"
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        f'<feed xmlns="{ATOM_NAMESPACE}">',
        f"  <title>{escape(title)}</title>",
        f"  <id>{escape(feed_id)}</id>",
        f"  <updated>{escape(updated)}</updated>",
        f'  <link rel="self" href="{escape(resolved_self)}"/>',
        "  <author><name>ModelWatch</name></author>",
    ]
    for event in events[:ATOM_ENTRY_LIMIT]:
        entry_title = f"{event.event}: {event.model_id}"
        if event.field:
            entry_title += f" ({event.field})"
        event_json = dump_model_line(event)
        event_id = hashlib.sha256(event_json.encode("utf-8")).hexdigest()
        lines.extend(
            [
                "  <entry>",
                f"    <title>{escape(entry_title)}</title>",
                f"    <id>urn:modelwatch:event:{event_id}</id>",
                f"    <updated>{escape(_iso_z(event.detected_at))}</updated>",
                f'    <link href="{escape(resolved_link)}"/>',
                f'    <content type="text">{escape(event_json)}</content>',
                "  </entry>",
            ],
        )
    lines.append("</feed>")
    return "\n".join(lines) + "\n"


_DIRECT_PROVIDER_PREFIXES: frozenset[str] = frozenset(
    {
        "openai",
        "anthropic",
        "google",
        "bedrock",
        "vertex",
        "azure",
        "together",
        "fireworks",
        "deepinfra",
    },
)


def _provider_key(model_id: str) -> str | None:
    if ":" in model_id:
        prefix = model_id.split(":", 1)[0].strip().lower()
        if prefix in _DIRECT_PROVIDER_PREFIXES:
            return prefix
    if "/" not in model_id:
        return None
    prefix = model_id.split("/", 1)[0].strip()
    return prefix or None


def _event_dedupe_key(
    event: LifecycleEventRecord,
) -> tuple[str, str, str, str | None, str | None, str | None]:
    return (
        _iso_z(event.detected_at),
        event.model_id,
        event.event,
        event.field,
        event.old_value,
        event.new_value,
    )


def merge_provider_events_into_v1_feed(
    events_dir: Path,
    provider_events: list[LifecycleEventRecord],
    *,
    generated_at: datetime,
    lookback_days: int = FEED_LOOKBACK_DAYS,
) -> int:
    """Merge verified direct-provider events into ``recent.jsonl`` and Atom feeds."""
    recent_path = events_dir / "recent.jsonl"
    cutoff = generated_at - timedelta(days=lookback_days)
    existing: list[LifecycleEventRecord] = []
    if recent_path.exists():
        for raw_line in recent_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            event = LifecycleEventRecord.model_validate_json(line)
            if event.detected_at >= cutoff:
                existing.append(event)

    seen: set[tuple[str, str, str, str | None, str | None, str | None]] = set()
    merged: list[LifecycleEventRecord] = []
    for event in [*existing, *provider_events]:
        if event.detected_at < cutoff:
            continue
        key = _event_dedupe_key(event)
        if key in seen:
            continue
        seen.add(key)
        merged.append(event)

    merged.sort(
        key=lambda event: (
            -event.detected_at.timestamp(),
            event.model_id,
            event.event,
            event.field or "",
        ),
    )

    events_dir.mkdir(parents=True, exist_ok=True)
    recent_path.write_text(
        "".join(dump_model_line(event) + "\n" for event in merged),
        encoding="utf-8",
    )
    (events_dir / "feed.atom").write_text(
        _atom_feed(merged, generated_at=generated_at),
        encoding="utf-8",
    )

    providers_dir = events_dir / "providers"
    providers_dir.mkdir(parents=True, exist_ok=True)
    touched_providers = sorted(
        {
            p
            for event in provider_events
            if (p := _provider_key(event.model_id)) is not None
        },
    )
    for provider in touched_providers:
        provider_events_all = [
            event for event in merged if _provider_key(event.model_id) == provider
        ]
        filename = f"{encode_model_id(provider)}.atom"
        (providers_dir / filename).write_text(
            _atom_feed(
                provider_events_all,
                generated_at=generated_at,
                title=f"ModelWatch events: {provider}",
                feed_id=f"urn:modelwatch:events:provider:{provider}",
                self_url=f"{FEED_SITE_URL}/data/v1/events/providers/{filename}",
            ),
            encoding="utf-8",
        )
    return len(merged)


def _write_scoped_atom_feeds(
    events_dir: Path,
    *,
    generated_at: datetime,
    model_ids: list[str],
    recent_events: list[LifecycleEventRecord],
    events_by_model: dict[str, list[LifecycleEventRecord]],
) -> None:
    providers_dir = events_dir / "providers"
    models_dir = events_dir / "models"
    providers_dir.mkdir(parents=True, exist_ok=True)
    models_dir.mkdir(parents=True, exist_ok=True)

    events_by_provider: dict[str, list[LifecycleEventRecord]] = defaultdict(list)
    provider_keys: set[str] = set()
    for model_id in model_ids:
        key = _provider_key(model_id)
        if key is not None:
            provider_keys.add(key)
    for event in recent_events:
        key = _provider_key(event.model_id)
        if key is not None:
            provider_keys.add(key)
            events_by_provider[key].append(event)

    keep_providers: set[str] = set()
    for provider in sorted(provider_keys):
        filename = f"{encode_model_id(provider)}.atom"
        keep_providers.add(filename)
        (providers_dir / filename).write_text(
            _atom_feed(
                events_by_provider.get(provider, []),
                generated_at=generated_at,
                title=f"ModelWatch events: {provider}",
                feed_id=f"urn:modelwatch:events:provider:{provider}",
                self_url=f"{FEED_SITE_URL}/data/v1/events/providers/{filename}",
            ),
            encoding="utf-8",
        )
    for stale in providers_dir.glob("*.atom"):
        if stale.name not in keep_providers:
            stale.unlink()

    keep_models: set[str] = set()
    for model_id in sorted(model_ids):
        encoded = encode_model_id(model_id)
        filename = f"{encoded}.atom"
        keep_models.add(filename)
        (models_dir / filename).write_text(
            _atom_feed(
                events_by_model.get(model_id, []),
                generated_at=generated_at,
                title=f"ModelWatch events: {model_id}",
                feed_id=f"urn:modelwatch:events:model:{model_id}",
                self_url=f"{FEED_SITE_URL}/data/v1/events/models/{filename}",
                link_url=f"{FEED_SITE_URL}/data/v1/contracts/{encoded}.json",
            ),
            encoding="utf-8",
        )
    for stale in models_dir.glob("*.atom"):
        if stale.name not in keep_models:
            stale.unlink()


def write_v1_artifacts(
    data_dir: Path,
    *,
    generated_at: datetime,
    enriched: list[EnrichedModel],
    active_changes: list[PriceChangeRecord],
    episodes: list[PriceChangeRecord],
    lifecycle_events_history: list[LifecycleEventRecord],
) -> Path:
    v1_dir = data_dir / "v1"
    contracts_dir = v1_dir / "contracts"
    events_dir = v1_dir / "events"
    contracts_dir.mkdir(parents=True, exist_ok=True)
    events_dir.mkdir(parents=True, exist_ok=True)

    recent_events = build_feed_events(
        episodes,
        lifecycle_events_history,
        now=generated_at,
    )
    events_by_model: dict[str, list[LifecycleEventRecord]] = defaultdict(list)
    for event in recent_events:
        events_by_model[event.model_id].append(event)
    active_events_by_model: dict[str, list[LifecycleEventRecord]] = defaultdict(list)
    for change in active_changes:
        active_events_by_model[change.model_id].append(
            price_change_to_feed_event(change),
        )

    entries = sorted(enriched, key=lambda entry: entry.model.id)
    index_models = [
        _model_summary(
            entry,
            active_change_count=len(active_events_by_model.get(entry.model.id, [])),
        )
        for entry in entries
    ]
    index_document: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _iso_z(generated_at),
        "model_count": len(entries),
        "models": index_models,
    }
    (v1_dir / "index.json").write_text(dumps_json(index_document), encoding="utf-8")

    keep_names: set[str] = set()
    for entry in entries:
        model_id = entry.model.id
        filename = f"{encode_model_id(model_id)}.json"
        keep_names.add(filename)
        document = build_contract_document(
            entry,
            generated_at=generated_at,
            active_events=active_events_by_model.get(model_id, []),
            recent_events=events_by_model.get(model_id, []),
        )
        (contracts_dir / filename).write_text(dumps_json(document), encoding="utf-8")

    for stale in contracts_dir.glob("*.json"):
        if stale.name not in keep_names:
            stale.unlink()

    (events_dir / "recent.jsonl").write_text(
        "".join(dump_model_line(event) + "\n" for event in recent_events),
        encoding="utf-8",
    )

    active_lifecycle = [
        event
        for event in lifecycle_events_history
        if event.detected_at >= generated_at - timedelta(hours=ACTIVE_LIFECYCLE_HOURS)
    ]
    active_document: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _iso_z(generated_at),
        "price_changes": [
            price_change_to_feed_event(change).model_dump(mode="json")
            for change in active_changes
        ],
        "lifecycle_events": [
            event.model_dump(mode="json") for event in active_lifecycle
        ],
    }
    (events_dir / "active.json").write_text(
        dumps_json(active_document),
        encoding="utf-8",
    )
    (events_dir / "feed.atom").write_text(
        _atom_feed(recent_events, generated_at=generated_at),
        encoding="utf-8",
    )
    _write_scoped_atom_feeds(
        events_dir,
        generated_at=generated_at,
        model_ids=[entry.model.id for entry in entries],
        recent_events=recent_events,
        events_by_model=events_by_model,
    )
    return v1_dir
