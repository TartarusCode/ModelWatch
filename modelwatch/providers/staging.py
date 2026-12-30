"""Deterministic sanity checks and candidate-diff staging for provider scrapers.

Every non-API (docs-page) scrape is checked against deterministic invariants:
- No schema/header checksum drift
- No parser version change since the last verified state
- No >80% catalog drop relative to the previous verified snapshot
- All parsed USD/1M prices within valid finite bounds
- No duplicate canonical keys

If any check fails, emitted diffs are written to the staging queue with
``status="pending"`` and the verified provider baseline is NOT overwritten.
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from modelwatch.json_output import write_model_json
from modelwatch.providers.schemas import (
    CandidateDiff,
    CandidateDiffStatus,
    CanonicalModelRecord,
    ProviderName,
    ProviderSnapshotState,
    ProviderStagingQueue,
    SanityCheckResult,
    SourceKind,
)

DEFAULT_MAX_DROP_RATIO = 0.80
DEFAULT_MIN_PRICE_PER_M = Decimal("0")
# Frontier reasoning models (e.g. Azure o1-pro output at $600/M) exceed $500/M.
DEFAULT_MAX_PRICE_PER_M = Decimal("1000")
MAX_STAGING_CANDIDATES = 1000

_TRACKED_PRICE_FIELDS = (
    "prompt",
    "completion",
    "cache_read",
    "cache_write",
    "cache_write_1h",
    "reasoning",
    "batch_prompt",
    "batch_completion",
)


def _check_price_value(
    value: str | None,
    *,
    label: str,
    min_price: Decimal,
    max_price: Decimal,
) -> str | None:
    if value is None:
        return None
    try:
        dec = Decimal(value)
    except InvalidOperation:
        return f"invalid_price:{label}={value}"
    if not dec.is_finite():
        return f"non_finite_price:{label}={value}"
    if dec < min_price or dec > max_price:
        return f"price_out_of_bounds:{label}={value}"
    return None


def evaluate_scrape_sanity(
    previous: list[CanonicalModelRecord],
    current: list[CanonicalModelRecord],
    *,
    expected_schema_checksum: str | None = None,
    actual_schema_checksum: str | None = None,
    previous_parser_version: str | None = None,
    current_parser_version: str | None = None,
    fetch_errors: list[str] | None = None,
    max_drop_ratio: float = DEFAULT_MAX_DROP_RATIO,
    min_price_per_m: Decimal = DEFAULT_MIN_PRICE_PER_M,
    max_price_per_m: Decimal = DEFAULT_MAX_PRICE_PER_M,
) -> SanityCheckResult:
    """Validate a provider scrape against deterministic alert-safety guards."""
    reasons: list[str] = []

    if fetch_errors:
        sample = "; ".join(fetch_errors[:3])
        reasons.append(f"fetch_errors:{len(fetch_errors)}:{sample}"[:300])

    if (
        previous_parser_version is not None
        and current_parser_version is not None
        and previous_parser_version != current_parser_version
    ):
        reasons.append(
            f"parser_version_changed:{previous_parser_version}->{current_parser_version}"
        )

    if (
        expected_schema_checksum
        and actual_schema_checksum is not None
        and actual_schema_checksum != expected_schema_checksum
    ):
        reasons.append(
            f"schema_checksum_mismatch:{expected_schema_checksum}->{actual_schema_checksum}"
        )

    if previous and not current:
        reasons.append("empty_catalog")
    elif previous:
        drop_ratio = (len(previous) - len(current)) / len(previous)
        if drop_ratio > max_drop_ratio:
            reasons.append(
                f"catalog_drop_exceeds_limit:{drop_ratio:.2%}>{max_drop_ratio:.0%}"
            )

    seen_keys: set[str] = set()
    duplicates: list[str] = []
    for record in current:
        key = record.canonical_key()
        if key in seen_keys:
            duplicates.append(key)
        seen_keys.add(key)
        for field_name in _TRACKED_PRICE_FIELDS:
            raw_value = getattr(record.pricing, field_name)
            err = _check_price_value(
                raw_value,
                label=f"{key}.{field_name}",
                min_price=min_price_per_m,
                max_price=max_price_per_m,
            )
            if err is not None:
                reasons.append(err)
        for idx, tier in enumerate(record.pricing.long_context_tiers):
            for field_name in ("prompt", "completion", "cache_read", "cache_write"):
                err = _check_price_value(
                    getattr(tier, field_name),
                    label=f"{key}.long_context[{idx}].{field_name}",
                    min_price=min_price_per_m,
                    max_price=max_price_per_m,
                )
                if err is not None:
                    reasons.append(err)

    if duplicates:
        sample = ",".join(sorted(set(duplicates))[:5])
        reasons.append(f"duplicate_model_keys:{sample}")

    return SanityCheckResult(ok=not reasons, reasons=reasons)


def compute_candidate_diffs(
    provider: ProviderName,
    previous: list[CanonicalModelRecord],
    current: list[CanonicalModelRecord],
    *,
    source_url: str,
    source_kind: SourceKind,
    content_hash: str | None,
    parser_version: str,
    detected_at: datetime,
    sanity: SanityCheckResult,
    force_stage_docs: bool = False,
) -> list[CandidateDiff]:
    """Compute field-level diffs marked ``auto_verified`` or ``pending``."""
    should_stage = not sanity.ok or (force_stage_docs and source_kind != "public_api")
    status: CandidateDiffStatus = "pending" if should_stage else "auto_verified"
    prev_by_key = {record.canonical_key(): record for record in previous}
    curr_by_key = {record.canonical_key(): record for record in current}
    diffs: list[CandidateDiff] = []

    def _emit(
        *,
        record: CanonicalModelRecord,
        kind: str,
        field_name: str | None = None,
        old_value: str | None = None,
        new_value: str | None = None,
    ) -> None:
        diffs.append(
            CandidateDiff(
                detected_at=detected_at,
                provider=provider,
                model_id=record.model_id,
                canonical_key=record.canonical_key(),
                kind=kind,  # type: ignore[arg-type]
                field=field_name,
                old_value=old_value,
                new_value=new_value,
                status=status,
                reasons=list(sanity.reasons),
                source_url=source_url,
                source_kind=source_kind,
                content_sha256=content_hash,
                parser_version=parser_version,
            ),
        )

    for key in sorted(set(curr_by_key) - set(prev_by_key)):
        _emit(record=curr_by_key[key], kind="model_added", new_value=key)

    for key in sorted(set(prev_by_key) - set(curr_by_key)):
        _emit(record=prev_by_key[key], kind="model_removed", old_value=key)

    for key in sorted(set(prev_by_key) & set(curr_by_key)):
        before = prev_by_key[key]
        after = curr_by_key[key]
        for field_name in _TRACKED_PRICE_FIELDS:
            old_val = getattr(before.pricing, field_name)
            new_val = getattr(after.pricing, field_name)
            if old_val != new_val:
                _emit(
                    record=after,
                    kind="price_changed",
                    field_name=field_name,
                    old_value=old_val,
                    new_value=new_val,
                )
        if before.lifecycle_status != after.lifecycle_status:
            _emit(
                record=after,
                kind="status_changed",
                field_name="lifecycle_status",
                old_value=before.lifecycle_status,
                new_value=after.lifecycle_status,
            )
        if before.deprecation_date != after.deprecation_date:
            _emit(
                record=after,
                kind="deprecation_changed",
                field_name="deprecation_date",
                old_value=before.deprecation_date,
                new_value=after.deprecation_date,
            )
        if before.sunset_date != after.sunset_date:
            _emit(
                record=after,
                kind="sunset_changed",
                field_name="sunset_date",
                old_value=before.sunset_date,
                new_value=after.sunset_date,
            )

    return diffs


def load_provider_state(path: Path) -> ProviderSnapshotState | None:
    if not path.exists():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    return ProviderSnapshotState.model_validate(payload)


def save_provider_state(path: Path, state: ProviderSnapshotState) -> None:
    write_model_json(path, state)


def load_staging_queue(path: Path) -> ProviderStagingQueue | None:
    if not path.exists():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    return ProviderStagingQueue.model_validate(payload)


def save_staging_queue(path: Path, queue: ProviderStagingQueue) -> None:
    write_model_json(path, queue)


def merge_staging_candidates(
    existing: list[CandidateDiff],
    new_candidates: list[CandidateDiff],
    *,
    max_candidates: int = MAX_STAGING_CANDIDATES,
) -> list[CandidateDiff]:
    """Append new pending candidates while keeping newest bounded history."""
    pending = [item for item in new_candidates if item.status == "pending"]
    if not pending:
        return existing[-max_candidates:]
    combined = [*existing, *pending]
    return combined[-max_candidates:]
