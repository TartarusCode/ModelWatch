"""Lifecycle, endpoint and capability drift detection.

The top-level OpenRouter ``pricing`` field mirrors one (often the cheapest or
first) endpoint and rotates whenever a provider joins or leaves, so a naive
top-level diff is mostly routing churn. This module records a compact lifecycle
snapshot per model and emits typed events that developers can act on:

- model addition / relisting / delisting
- supported-parameter and pricing-field removals/additions
- expiration dates being set, approaching, or passing
- per-endpoint additions, removals, price changes and uptime degradation
- exact 1.10x top-level deltas with no endpoint movement, quarantined as
  ``unverified_top_level_delta`` instead of raising a false price alert
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from modelwatch.json_output import dump_model_line, write_model_json
from modelwatch.model_filters import is_latest_alias_model_id, is_variant_model_id
from modelwatch.price_parsing import is_known_price, parse_per_token
from modelwatch.pricing import (
    DEFAULT_THRESHOLDS,
    PRICING_FIELDS,
    PriceChangeThresholds,
)
from modelwatch.schemas import (
    EndpointPriceSnapshot,
    LifecycleEventRecord,
    LifecycleStateStore,
    ModelLifecycleSnapshot,
    ModelSnapshot,
    ProviderEndpoint,
)

MAX_LIFECYCLE_EVENTS = 500
DEFAULT_EXPIRY_WARN_DAYS = 30
TOP_LEVEL_SURCHARGE_RATIO = Decimal("1.10")
SURCHARGE_TOLERANCE = Decimal("0.005")
UPTIME_DEGRADE_POINTS = 20.0


def _per_million(value: str | None) -> Decimal | None:
    if value is None:
        return None
    token = parse_per_token(value)
    if token is None or not is_known_price(token):
        return None
    return token * Decimal(1_000_000)


def _format_price(value: Decimal | None) -> str | None:
    return f"{value:.6f}" if value is not None else None


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def build_lifecycle_snapshot(
    model: ModelSnapshot,
    endpoints: list[ProviderEndpoint],
) -> ModelLifecycleSnapshot:
    raw_pricing = model.pricing.model_dump()
    pricing_fields = [
        field
        for field in PRICING_FIELDS
        if isinstance(raw_pricing.get(field), str)
        and _per_million(raw_pricing.get(field)) is not None
    ]
    endpoint_snapshots = [
        EndpointPriceSnapshot(
            provider_name=endpoint.provider_name,
            name=endpoint.name,
            context_length=endpoint.context_length,
            prompt_per_million=_format_price(_per_million(endpoint.pricing.prompt)),
            completion_per_million=_format_price(
                _per_million(endpoint.pricing.completion),
            ),
            uptime_last_30m=endpoint.uptime_last_30m,
        )
        for endpoint in endpoints
    ]
    return ModelLifecycleSnapshot(
        model_id=model.id,
        supported_parameters=sorted(set(model.supported_parameters)),
        pricing_fields=pricing_fields,
        expiration_date=model.expiration_date,
        top_prompt_per_million=_format_price(_per_million(model.pricing.prompt)),
        top_completion_per_million=_format_price(
            _per_million(model.pricing.completion)
        ),
        endpoints=endpoint_snapshots,
    )


def load_lifecycle_state(path: Path) -> LifecycleStateStore | None:
    import json

    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    try:
        return LifecycleStateStore.model_validate(payload)
    except ValueError:
        return None


def save_lifecycle_state(path: Path, store: LifecycleStateStore) -> None:
    write_model_json(path, store)


def build_lifecycle_store(
    current: list[ModelLifecycleSnapshot],
    *,
    previous: LifecycleStateStore | None,
    now: datetime,
) -> LifecycleStateStore:
    seen = dict(previous.seen_model_ids) if previous is not None else {}
    for snapshot in current:
        seen.setdefault(snapshot.model_id, now)
    return LifecycleStateStore(
        generated_at=now,
        models={snapshot.model_id: snapshot for snapshot in current},
        seen_model_ids=seen,
    )


def suppressed_new_model_ids(
    previous: LifecycleStateStore | None,
    *,
    now: datetime,
    suppress_days: int = 30,
) -> set[str]:
    """Model IDs seen recently that should not re-emit a "new model" event."""
    if previous is None:
        return set()
    cutoff = now - timedelta(days=suppress_days)
    return {
        model_id
        for model_id, first_seen in previous.seen_model_ids.items()
        if first_seen >= cutoff
    }


def _decimal_or_none(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(value)
    except (ArithmeticError, ValueError):
        return None


def _change_exceeds_thresholds(
    *,
    old: Decimal | None,
    new: Decimal | None,
    thresholds: PriceChangeThresholds,
) -> bool:
    if old is None or new is None or old <= 0 or new <= 0:
        return False
    if old == new:
        return False
    delta = abs(new - old)
    if delta < thresholds.min_delta_per_million_usd:
        return False
    return (delta / old) >= thresholds.min_pct


def _endpoint_groups(
    endpoints: list[EndpointPriceSnapshot],
) -> dict[tuple[str, str, int | None], list[EndpointPriceSnapshot]]:
    groups: dict[tuple[str, str, int | None], list[EndpointPriceSnapshot]] = (
        defaultdict(list)
    )
    for endpoint in endpoints:
        groups[(endpoint.provider_name, endpoint.name, endpoint.context_length)].append(
            endpoint,
        )
    for group in groups.values():
        group.sort(
            key=lambda item: (
                Decimal(item.prompt_per_million or "0"),
                Decimal(item.completion_per_million or "0"),
                item.uptime_last_30m if item.uptime_last_30m is not None else -1.0,
            ),
        )
    return dict(groups)


def _event(
    *,
    now: datetime,
    event: str,
    model_id: str,
    field: str | None = None,
    provider_name: str | None = None,
    endpoint_name: str | None = None,
    old_value: str | None = None,
    new_value: str | None = None,
    details: dict[str, object] | None = None,
) -> LifecycleEventRecord:
    return LifecycleEventRecord(
        detected_at=now,
        event=event,
        model_id=model_id,
        field=field,
        provider_name=provider_name,
        endpoint_name=endpoint_name,
        old_value=old_value,
        new_value=new_value,
        details=details or {},
    )


def _detect_endpoint_events(
    *,
    model_id: str,
    previous: ModelLifecycleSnapshot,
    current: ModelLifecycleSnapshot,
    now: datetime,
    thresholds: PriceChangeThresholds,
) -> tuple[list[LifecycleEventRecord], bool]:
    events: list[LifecycleEventRecord] = []
    moved = False
    prev_groups = _endpoint_groups(previous.endpoints)
    cur_groups = _endpoint_groups(current.endpoints)

    for key in sorted(set(prev_groups) | set(cur_groups), key=str):
        prev_list = prev_groups.get(key, [])
        cur_list = cur_groups.get(key, [])
        provider_name, name, _ = key
        paired = min(len(prev_list), len(cur_list))

        for item in cur_list[paired:]:
            moved = True
            events.append(
                _event(
                    now=now,
                    event="endpoint_added",
                    model_id=model_id,
                    provider_name=item.provider_name,
                    endpoint_name=item.name,
                    new_value=f"{item.prompt_per_million}/{item.completion_per_million}",
                ),
            )
        for item in prev_list[paired:]:
            moved = True
            events.append(
                _event(
                    now=now,
                    event="endpoint_removed",
                    model_id=model_id,
                    provider_name=item.provider_name,
                    endpoint_name=item.name,
                    old_value=f"{item.prompt_per_million}/{item.completion_per_million}",
                ),
            )

        for old_ep, new_ep in zip(prev_list[:paired], cur_list[:paired], strict=True):
            for field, old_raw, new_raw in (
                ("prompt", old_ep.prompt_per_million, new_ep.prompt_per_million),
                (
                    "completion",
                    old_ep.completion_per_million,
                    new_ep.completion_per_million,
                ),
            ):
                old = _decimal_or_none(old_raw)
                new = _decimal_or_none(new_raw)
                if not _change_exceeds_thresholds(
                    old=old,
                    new=new,
                    thresholds=thresholds,
                ):
                    continue
                assert old is not None and new is not None
                moved = True
                delta = new - old
                events.append(
                    _event(
                        now=now,
                        event="endpoint_price_change",
                        model_id=model_id,
                        field=field,
                        provider_name=new_ep.provider_name,
                        endpoint_name=new_ep.name,
                        old_value=_format_price(old),
                        new_value=_format_price(new),
                        details={
                            "direction": "hike" if delta > 0 else "cut",
                            "pct_change": round(float(delta / old), 6),
                        },
                    ),
                )

            old_uptime = old_ep.uptime_last_30m
            new_uptime = new_ep.uptime_last_30m
            if (
                old_uptime is not None
                and new_uptime is not None
                and old_uptime >= 90.0
                and old_uptime - new_uptime >= UPTIME_DEGRADE_POINTS
            ):
                moved = True
                events.append(
                    _event(
                        now=now,
                        event="endpoint_uptime_degraded",
                        model_id=model_id,
                        provider_name=new_ep.provider_name,
                        endpoint_name=new_ep.name,
                        old_value=f"{old_uptime:.2f}",
                        new_value=f"{new_uptime:.2f}",
                    ),
                )
    return events, moved


def _endpoint_price_floor(
    endpoints: list[EndpointPriceSnapshot],
    attr: str,
) -> Decimal | None:
    prices: list[Decimal] = []
    for endpoint in endpoints:
        value = _decimal_or_none(getattr(endpoint, attr))
        if value is not None and value > 0:
            prices.append(value)
    return min(prices) if prices else None


def _detect_effective_floor_events(
    *,
    model_id: str,
    previous: ModelLifecycleSnapshot,
    current: ModelLifecycleSnapshot,
    now: datetime,
    thresholds: PriceChangeThresholds,
) -> list[LifecycleEventRecord]:
    events: list[LifecycleEventRecord] = []
    for field, attr in (
        ("prompt", "prompt_per_million"),
        ("completion", "completion_per_million"),
    ):
        old_floor = _endpoint_price_floor(previous.endpoints, attr)
        new_floor = _endpoint_price_floor(current.endpoints, attr)
        if not _change_exceeds_thresholds(
            old=old_floor,
            new=new_floor,
            thresholds=thresholds,
        ):
            continue
        assert old_floor is not None and new_floor is not None
        delta = new_floor - old_floor
        events.append(
            _event(
                now=now,
                event="effective_floor_change",
                model_id=model_id,
                field=field,
                old_value=_format_price(old_floor),
                new_value=_format_price(new_floor),
                details={
                    "direction": "hike" if delta > 0 else "cut",
                    "pct_change": round(float(delta / old_floor), 6),
                    "endpoint_count_old": len(previous.endpoints),
                    "endpoint_count_new": len(current.endpoints),
                },
            ),
        )
    return events


def _top_level_surcharge_ratio(
    old_prompt: Decimal | None,
    new_prompt: Decimal | None,
    old_completion: Decimal | None,
    new_completion: Decimal | None,
) -> bool:
    ratios: list[Decimal] = []
    for old, new in ((old_prompt, new_prompt), (old_completion, new_completion)):
        if old is None or new is None or old <= 0:
            continue
        ratios.append(new / old)
    if not ratios:
        return False
    return all(
        abs(ratio - TOP_LEVEL_SURCHARGE_RATIO) <= SURCHARGE_TOLERANCE
        for ratio in ratios
    )


def detect_lifecycle_events(
    previous: LifecycleStateStore | None,
    current: list[ModelLifecycleSnapshot],
    *,
    now: datetime,
    expiry_warn_days: int = DEFAULT_EXPIRY_WARN_DAYS,
    thresholds: PriceChangeThresholds = DEFAULT_THRESHOLDS,
    include_variants: bool = False,
    include_effective_floor_change: bool = False,
) -> tuple[list[LifecycleEventRecord], set[str]]:
    """Return lifecycle events and the set of models with quarantined top deltas."""
    if previous is None:
        return [], set()

    def included(model_id: str) -> bool:
        if is_latest_alias_model_id(model_id):
            return False
        return include_variants or not is_variant_model_id(model_id)

    def is_latest_alias(model_id: str) -> bool:
        return is_latest_alias_model_id(model_id)

    prev_by_id = previous.models
    cur_by_id = {snapshot.model_id: snapshot for snapshot in current}
    events: list[LifecycleEventRecord] = []
    quarantined: set[str] = set()

    for model_id in sorted(set(prev_by_id) - set(cur_by_id)):
        if is_latest_alias(model_id) or not included(model_id):
            continue
        events.append(
            _event(
                now=now,
                event="model_delisted",
                model_id=model_id,
                details={"last_expiration_date": prev_by_id[model_id].expiration_date},
            ),
        )

    for model_id in sorted(set(cur_by_id) - set(prev_by_id)):
        if is_latest_alias(model_id) or not included(model_id):
            continue
        event_name = (
            "model_relisted" if model_id in previous.seen_model_ids else "model_added"
        )
        events.append(_event(now=now, event=event_name, model_id=model_id))

    for model_id in sorted(set(prev_by_id) & set(cur_by_id)):
        if is_latest_alias(model_id) or not included(model_id):
            continue
        prev = prev_by_id[model_id]
        cur = cur_by_id[model_id]

        removed_params = sorted(
            set(prev.supported_parameters) - set(cur.supported_parameters),
        )
        added_params = sorted(
            set(cur.supported_parameters) - set(prev.supported_parameters),
        )
        if removed_params:
            events.append(
                _event(
                    now=now,
                    event="params_removed",
                    model_id=model_id,
                    details={"params": removed_params},
                ),
            )
        if added_params:
            events.append(
                _event(
                    now=now,
                    event="params_added",
                    model_id=model_id,
                    details={"params": added_params},
                ),
            )

        removed_fields = sorted(set(prev.pricing_fields) - set(cur.pricing_fields))
        added_fields = sorted(set(cur.pricing_fields) - set(prev.pricing_fields))
        for field in removed_fields:
            events.append(
                _event(
                    now=now,
                    event="field_removed",
                    model_id=model_id,
                    field=field,
                    old_value=field,
                ),
            )
        for field in added_fields:
            events.append(
                _event(
                    now=now,
                    event="field_added",
                    model_id=model_id,
                    field=field,
                    new_value=field,
                ),
            )

        cur_expiry = _parse_date(cur.expiration_date)
        prev_expiry = _parse_date(prev.expiration_date)
        if cur.expiration_date != prev.expiration_date:
            if cur.expiration_date is not None:
                events.append(
                    _event(
                        now=now,
                        event="expiration_set",
                        model_id=model_id,
                        old_value=prev.expiration_date,
                        new_value=cur.expiration_date,
                    ),
                )
            else:
                events.append(
                    _event(
                        now=now,
                        event="expiration_cleared",
                        model_id=model_id,
                        old_value=prev.expiration_date,
                    ),
                )
        if cur_expiry is not None:
            days_left = (cur_expiry - now.date()).days
            prev_days_left = (
                (prev_expiry - now.date()).days if prev_expiry is not None else None
            )
            if days_left < 0 and (
                cur.expiration_date != prev.expiration_date
                or prev_days_left is None
                or prev_days_left >= 0
            ):
                events.append(
                    _event(
                        now=now,
                        event="expiration_passed",
                        model_id=model_id,
                        new_value=cur.expiration_date,
                        details={"days_overdue": -days_left},
                    ),
                )
            elif 0 <= days_left <= expiry_warn_days and (
                cur.expiration_date != prev.expiration_date
                or prev_days_left is None
                or prev_days_left > expiry_warn_days
            ):
                events.append(
                    _event(
                        now=now,
                        event="expiration_approaching",
                        model_id=model_id,
                        new_value=cur.expiration_date,
                        details={"days_remaining": days_left},
                    ),
                )

        endpoint_events, endpoints_moved = _detect_endpoint_events(
            model_id=model_id,
            previous=prev,
            current=cur,
            now=now,
            thresholds=thresholds,
        )
        events.extend(endpoint_events)
        if include_effective_floor_change:
            events.extend(
                _detect_effective_floor_events(
                    model_id=model_id,
                    previous=prev,
                    current=cur,
                    now=now,
                    thresholds=thresholds,
                ),
            )

        if not endpoints_moved and (
            prev.top_prompt_per_million != cur.top_prompt_per_million
            or prev.top_completion_per_million != cur.top_completion_per_million
        ):
            surcharge = _top_level_surcharge_ratio(
                _decimal_or_none(prev.top_prompt_per_million),
                _decimal_or_none(cur.top_prompt_per_million),
                _decimal_or_none(prev.top_completion_per_million),
                _decimal_or_none(cur.top_completion_per_million),
            )
            if surcharge:
                quarantined.add(model_id)
                events.append(
                    _event(
                        now=now,
                        event="unverified_top_level_delta",
                        model_id=model_id,
                        old_value=prev.top_prompt_per_million,
                        new_value=cur.top_prompt_per_million,
                        details={
                            "ratio": str(TOP_LEVEL_SURCHARGE_RATIO),
                            "top_completion_old": prev.top_completion_per_million,
                            "top_completion_new": cur.top_completion_per_million,
                        },
                    ),
                )

    events.sort(
        key=lambda event: (
            event.model_id,
            event.event,
            event.field or "",
            event.provider_name or "",
            event.endpoint_name or "",
        ),
    )
    return events, quarantined


def append_lifecycle_events(
    path: Path,
    events: list[LifecycleEventRecord],
    *,
    max_events: int = MAX_LIFECYCLE_EVENTS,
) -> None:
    if not events:
        return
    existing: list[str] = []
    if path.exists():
        existing = [
            line
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    new_lines = [dump_model_line(event) for event in events]
    combined = existing + new_lines
    trimmed = combined[-max_events:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(trimmed) + "\n", encoding="utf-8")


def load_lifecycle_events(path: Path) -> list[LifecycleEventRecord]:
    if not path.exists():
        return []
    events: list[LifecycleEventRecord] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            events.append(LifecycleEventRecord.model_validate_json(line))
    return events


def endpoint_price_diversity(endpoints: list[ProviderEndpoint]) -> int:
    """Number of distinct (prompt, completion) prices across listed endpoints."""
    prices: set[tuple[str, str]] = set()
    for endpoint in endpoints:
        prices.add((endpoint.pricing.prompt, endpoint.pricing.completion))
    return len(prices)


def model_million_prices(model: ModelSnapshot) -> tuple[Decimal | None, Decimal | None]:
    return (
        _per_million(model.pricing.prompt),
        _per_million(model.pricing.completion),
    )


# Kept for callers that want the raw per-token conversion helper.
__all__ = [
    "MAX_LIFECYCLE_EVENTS",
    "append_lifecycle_events",
    "build_lifecycle_snapshot",
    "build_lifecycle_store",
    "detect_lifecycle_events",
    "endpoint_price_diversity",
    "load_lifecycle_events",
    "load_lifecycle_state",
    "model_million_prices",
    "save_lifecycle_state",
    "suppressed_new_model_ids",
]
