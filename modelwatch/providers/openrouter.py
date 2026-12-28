"""OpenRouter snapshot bridge into ``CanonicalModelRecord``."""

from __future__ import annotations

from datetime import datetime

from modelwatch.pricing_schedule import per_million_or_none
from modelwatch.providers.schemas import (
    CanonicalCapabilities,
    CanonicalModelRecord,
    CanonicalPricing,
    LifecycleStatus,
)
from modelwatch.schemas import ModelSnapshot

OPENROUTER_SOURCE_URL = "https://openrouter.ai/api/v1/models"


def _fmt_rate(raw: str | None) -> str | None:
    dec = per_million_or_none(raw)
    if dec is None:
        return None
    return f"{dec:.6f}"


def model_snapshot_to_canonical(
    snapshot: ModelSnapshot,
    *,
    fetched_at: datetime,
    source_url: str = OPENROUTER_SOURCE_URL,
) -> CanonicalModelRecord:
    """Convert an OpenRouter ``ModelSnapshot`` into ``CanonicalModelRecord``."""
    supported = set(snapshot.supported_parameters)
    input_modalities = {m.lower() for m in snapshot.architecture.input_modalities}
    status: LifecycleStatus = (
        "sunset_scheduled" if snapshot.expiration_date else "active"
    )
    time_windows = (
        list(snapshot.pricing_schedule.windows)
        if snapshot.pricing_schedule is not None
        else []
    )
    return CanonicalModelRecord(
        provider="openrouter",
        model_id=snapshot.id,
        family_key=snapshot.canonical_slug,
        display_name=snapshot.name,
        pricing=CanonicalPricing(
            prompt=_fmt_rate(snapshot.pricing.prompt),
            completion=_fmt_rate(snapshot.pricing.completion),
            cache_read=_fmt_rate(snapshot.pricing.input_cache_read),
            cache_write=_fmt_rate(snapshot.pricing.input_cache_write),
            reasoning=_fmt_rate(snapshot.pricing.internal_reasoning),
            time_windows=time_windows,
        ),
        capabilities=CanonicalCapabilities(
            tools="tools" in supported if snapshot.supported_parameters else None,
            structured_outputs=(
                "structured_outputs" in supported
                if snapshot.supported_parameters
                else None
            ),
            vision="image" in input_modalities if input_modalities else None,
            reasoning=(
                "reasoning" in supported or "include_reasoning" in supported
                if snapshot.supported_parameters
                else None
            ),
            context_length=snapshot.context_length,
            max_output_tokens=snapshot.top_provider.max_completion_tokens,
        ),
        lifecycle_status=status,
        sunset_date=snapshot.expiration_date,
        source_url=source_url,
        source_kind="public_api",
        fetched_at=fetched_at,
    )


def openrouter_snapshots_to_canonical(
    snapshots: list[ModelSnapshot],
    *,
    fetched_at: datetime,
) -> list[CanonicalModelRecord]:
    return sorted(
        (
            model_snapshot_to_canonical(snapshot, fetched_at=fetched_at)
            for snapshot in snapshots
        ),
        key=lambda record: record.canonical_key(),
    )
