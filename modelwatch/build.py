import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from pydantic import ValidationError

from modelwatch.aa_scores import summarize_artificial_analysis
from modelwatch.contract_api import write_v1_artifacts
from modelwatch.fetch import (
    fetch_all_benchmarks,
    fetch_all_effective_pricing,
    fetch_all_provider_endpoints,
    fetch_models_async,
)
from modelwatch.history import load_history, merge_build_into_history
from modelwatch.json_output import dump_model_line, write_model_json
from modelwatch.lifecycle import (
    append_lifecycle_events,
    build_lifecycle_snapshot,
    build_lifecycle_store,
    detect_lifecycle_events,
    endpoint_price_diversity,
    load_lifecycle_events,
    load_lifecycle_state,
    save_lifecycle_state,
    suppressed_new_model_ids,
)
from modelwatch.model_filters import is_latest_alias_model_id, is_variant_model_id
from modelwatch.new_models import (
    NEW_MODEL_LOOKBACK_HOURS,
    NewModelAddition,
    detect_new_models,
    load_new_model_events,
    models_in_last_hours,
)
from modelwatch.price_baselines import (
    canonicalize_points_for_standard,
    compute_moving_average_per_field,
)
from modelwatch.price_change_state import (
    PriceTrack,
    close_orphaned_active_changes,
    load_price_change_state,
    rebase_model_field_change_states,
    reconcile_price_change_state_with_catalog,
    save_price_change_state,
    update_model_field_change_states,
)
from modelwatch.price_changes import (
    CHANGE_LOOKBACK_HOURS,
    build_price_changes_output,
    episodes_to_event_records,
)
from modelwatch.pricing import DEFAULT_THRESHOLDS, TIER_OFFPEAK, track_key
from modelwatch.pricing_schedule import (
    discount_per_million,
    pricing_schedule_from_raw,
    standard_per_million,
    standard_pricing,
)
from modelwatch.provider_stats import build_benchmark_scores, build_provider_stats
from modelwatch.schemas import (
    BenchmarkFetchStatus,
    BuildMeta,
    DesignArenaBenchmarks,
    EnrichedModel,
    ModelBenchmarks,
    ModelSnapshot,
    ModelsOutput,
    NewModelEventRecord,
    NewModelsOutput,
    PreviousSnapshot,
    PriceChangeEventRecord,
    PriceChangeRecord,
    PriceChangesOutput,
    PriceChangeThresholdsOutput,
)
from modelwatch.stable_output import stabilize_enriched_models

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "web" / "public" / "data"
SNAPSHOT_PATH = ROOT / "data" / "snapshots" / "previous.json"
EVENTS_PATH = DATA_DIR / "price-change-events.jsonl"
NEW_MODEL_EVENTS_PATH = DATA_DIR / "new-model-events.jsonl"
MAX_EVENTS = 500
DESCRIPTION_MAX_LEN = 500
DEFAULT_BENCHMARK_REFRESH_HOURS = 24.0
BENCHMARK_REFRESH_HOURS_ENV = "MODELWATCH_BENCHMARK_REFRESH_HOURS"
logger = logging.getLogger(__name__)


def _trim_description(description: str | None) -> str | None:
    if description is None:
        return None
    if len(description) <= DESCRIPTION_MAX_LEN:
        return description
    return description[: DESCRIPTION_MAX_LEN - 3] + "..."


def _parse_model(raw: dict[str, object]) -> ModelSnapshot | None:
    trimmed = {**raw}
    description = trimmed.get("description")
    if isinstance(description, str):
        trimmed["description"] = _trim_description(description)
    try:
        snapshot = ModelSnapshot.model_validate(trimmed)
    except ValidationError as exc:
        model_id = trimmed.get("id", "<unknown>")
        logger.warning("Skipping invalid model %s: %s", model_id, exc)
        return None
    schedule = pricing_schedule_from_raw(trimmed.get("pricing"))
    if schedule is None:
        return snapshot
    return snapshot.model_copy(update={"pricing_schedule": schedule})


def _previous_per_million(
    previous: PreviousSnapshot | None,
    model_id: str,
) -> dict[str, Decimal] | None:
    if previous is None:
        return None
    snapshot = previous.models.get(model_id)
    if snapshot is None:
        return None
    result = standard_per_million(snapshot)
    return result or None


def _current_per_million(model: ModelSnapshot) -> dict[str, Decimal]:
    return standard_per_million(model)


def _previous_discount_per_million(
    previous: PreviousSnapshot | None,
    model_id: str,
) -> dict[str, Decimal] | None:
    if previous is None:
        return None
    snapshot = previous.models.get(model_id)
    if snapshot is None:
        return None
    result = discount_per_million(snapshot)
    return result or None


def _price_tracks(
    *,
    current: dict[str, Decimal],
    previous: dict[str, Decimal] | None,
    reference: dict[str, Decimal],
    discount: dict[str, Decimal],
    previous_discount: dict[str, Decimal] | None,
) -> list[PriceTrack]:
    """Price tracks to watch: the standard rate per field (gated by the 7-day
    moving average) plus the off-peak rate where a discount exists.

    Off-peak tracks have no history of their own, so they run without the MA
    gate — the two-build settlement is what filters noise there.
    """
    tracks = [
        PriceTrack(
            field=field,
            current=value,
            previous=previous.get(field) if previous else None,
            reference=reference[field],
        )
        for field, value in current.items()
        if field in reference
    ]
    tracks.extend(
        PriceTrack(
            field=field,
            current=value,
            previous=previous_discount.get(field) if previous_discount else None,
            reference=None,
            tier=TIER_OFFPEAK,
        )
        for field, value in discount.items()
    )
    return tracks


def _comparison_basis_changed(
    previous: PreviousSnapshot | None,
    model: ModelSnapshot,
) -> bool:
    """True when the model's price basis differs from the last snapshot.

    Snapshots taken before time-of-day schedules were recorded have no
    ``pricing_schedule``, so their price is a window price rather than the
    standard rate. Comparing the two directly would report a price change that
    never happened, so such models are re-anchored instead.
    """
    if previous is None:
        return False
    previous_model = previous.models.get(model.id)
    if previous_model is None:
        return False
    return (previous_model.pricing_schedule is None) != (model.pricing_schedule is None)


def _load_previous() -> PreviousSnapshot | None:
    if not SNAPSHOT_PATH.exists():
        return None
    payload = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    return PreviousSnapshot.model_validate(payload)


def _benchmark_refresh_hours() -> float:
    """How long fetched benchmark payloads stay valid before refetching.

    Benchmark data (Artificial Analysis, Design Arena, routing scores) changes
    far more slowly than prices, and the crawl that fetches it is the most
    expensive part of a build, so it refreshes at most once a day by default.
    Set ``MODELWATCH_BENCHMARK_REFRESH_HOURS=0`` to refresh on every build.
    """
    raw = os.environ.get(BENCHMARK_REFRESH_HOURS_ENV)
    if raw is None:
        return DEFAULT_BENCHMARK_REFRESH_HOURS
    try:
        return float(raw)
    except ValueError:
        logger.warning("Ignoring invalid %s=%r", BENCHMARK_REFRESH_HOURS_ENV, raw)
        return DEFAULT_BENCHMARK_REFRESH_HOURS


def _benchmarks_have_errors(benchmarks: dict[str, object]) -> bool:
    for key in (
        "design_arena_status",
        "artificial_analysis_status",
        "benchmark_scores_status",
    ):
        status = benchmarks.get(key)
        if isinstance(status, dict) and status.get("status") == "error":
            return True
    return False


def _load_cached_benchmarks() -> dict[str, tuple[ModelBenchmarks, datetime]]:
    """Reusable benchmark payloads from the last build, keyed by canonical slug.

    The previous ``models.json`` is the cache: it already carries every
    enriched model, so nothing is stored twice. Entries that recorded a failed
    fetch are skipped so the next build retries them.
    """
    path = DATA_DIR / "models.json"
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Ignoring unreadable benchmark cache: %s", exc)
        return {}
    cached: dict[str, tuple[ModelBenchmarks, datetime]] = {}
    for entry in payload.get("models", []):
        if not isinstance(entry, dict):
            continue
        raw_benchmarks = entry.get("benchmarks")
        raw_model = entry.get("model")
        raw_fetched_at = entry.get("benchmarks_fetched_at")
        if (
            not isinstance(raw_benchmarks, dict)
            or not isinstance(raw_model, dict)
            or not isinstance(raw_fetched_at, str)
        ):
            continue
        slug = raw_model.get("canonical_slug")
        if not isinstance(slug, str) or _benchmarks_have_errors(raw_benchmarks):
            continue
        try:
            fetched_at = datetime.fromisoformat(raw_fetched_at)
            benchmarks = ModelBenchmarks.model_validate(raw_benchmarks)
        except (ValidationError, ValueError):
            continue
        cached[slug] = (benchmarks, fetched_at)
    return cached


def _addition_to_event(
    addition: NewModelAddition,
    detected_at: datetime,
) -> NewModelEventRecord:
    return NewModelEventRecord(
        detected_at=detected_at,
        model_id=addition.model_id,
        name=addition.name,
        canonical_slug=addition.canonical_slug,
        created=addition.created,
    )


def _sync_price_change_events_jsonl(episodes: list[PriceChangeRecord]) -> None:
    lines = [dump_model_line(event) for event in episodes_to_event_records(episodes)]
    trimmed = lines[-MAX_EVENTS:]
    EVENTS_PATH.write_text(
        "\n".join(trimmed) + ("\n" if trimmed else ""),
        encoding="utf-8",
    )


def _append_jsonl_events(
    path: Path,
    events: list[PriceChangeEventRecord] | list[NewModelEventRecord],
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
    trimmed = combined[-MAX_EVENTS:]
    path.write_text("\n".join(trimmed) + "\n", encoding="utf-8")


def _append_new_model_events(events: list[NewModelEventRecord]) -> None:
    _append_jsonl_events(NEW_MODEL_EVENTS_PATH, events)


def _build_benchmarks(raw: dict[str, object]) -> ModelBenchmarks:
    design_raw = raw.get("design_arena")
    design_error = raw.get("design_arena_error")
    aa_raw = raw.get("artificial_analysis")
    aa_error = raw.get("artificial_analysis_error")

    design_status: BenchmarkFetchStatus
    design_parsed: DesignArenaBenchmarks | None = None
    if design_error is not None:
        design_status = BenchmarkFetchStatus(status="error", error=str(design_error))
    elif isinstance(design_raw, dict):
        records = design_raw.get("records")
        if isinstance(records, list) and len(records) > 0:
            elo_bounds = design_raw.get("eloBounds")
            bounds = elo_bounds if isinstance(elo_bounds, dict) else None
            design_parsed = DesignArenaBenchmarks(
                records=[r for r in records if isinstance(r, dict)],
                elo_bounds={
                    str(k): int(v)
                    for k, v in bounds.items()
                    if isinstance(v, (int, float))
                }
                if bounds
                else None,
            )
            design_status = BenchmarkFetchStatus(status="ok")
        else:
            design_status = BenchmarkFetchStatus(status="empty")
    else:
        design_status = BenchmarkFetchStatus(status="error", error="missing data")

    aa_status: BenchmarkFetchStatus
    aa_records: list[dict[str, object]] = []
    if aa_error is not None:
        aa_status = BenchmarkFetchStatus(status="error", error=str(aa_error))
    elif isinstance(aa_raw, list):
        aa_records = [item for item in aa_raw if isinstance(item, dict)]
        aa_status = (
            BenchmarkFetchStatus(status="ok")
            if aa_records
            else BenchmarkFetchStatus(status="empty")
        )
    else:
        aa_status = BenchmarkFetchStatus(status="error", error="missing data")

    benchmark_scores_raw = raw.get("benchmark_scores")
    benchmark_scores_error = raw.get("benchmark_scores_error")
    benchmark_scores, benchmark_scores_status = build_benchmark_scores(
        benchmark_scores_raw if isinstance(benchmark_scores_raw, dict) else None,
        error=str(benchmark_scores_error)
        if benchmark_scores_error is not None
        else None,
    )

    return ModelBenchmarks(
        design_arena=design_parsed,
        design_arena_status=design_status,
        artificial_analysis=aa_records,
        artificial_analysis_status=aa_status,
        artificial_analysis_summary=None,
        benchmark_scores=benchmark_scores,
        benchmark_scores_status=benchmark_scores_status,
    )


def _attach_aa_summary(
    benchmarks: ModelBenchmarks,
    *,
    model_id: str,
) -> ModelBenchmarks:
    if benchmarks.artificial_analysis_status.status != "ok":
        return benchmarks
    summary = summarize_artificial_analysis(
        benchmarks.artificial_analysis,
        model_id=model_id,
    )
    if summary is None:
        return benchmarks
    return benchmarks.model_copy(
        update={"artificial_analysis_summary": summary},
    )


async def run_build() -> None:
    started = datetime.now(UTC)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)

    raw_models = await fetch_models_async()
    snapshots: list[ModelSnapshot] = []
    for raw in raw_models:
        parsed = _parse_model(raw)
        if parsed is not None and not is_latest_alias_model_id(parsed.id):
            snapshots.append(parsed)

    canonical_slugs = sorted({model.canonical_slug for model in snapshots})
    model_ids = [model.id for model in snapshots]

    refresh_hours = _benchmark_refresh_hours()
    cached_benchmarks: dict[str, tuple[ModelBenchmarks, datetime]] = {}
    refresh_slugs: list[str] = []
    benchmark_cache = _load_cached_benchmarks()
    for slug in canonical_slugs:
        cached = benchmark_cache.get(slug)
        if cached is not None and started - cached[1] < timedelta(hours=refresh_hours):
            cached_benchmarks[slug] = cached
        else:
            refresh_slugs.append(slug)
    logger.info(
        "Benchmarks: %s of %s slugs refreshed (refresh window %sh), %s reused",
        len(refresh_slugs),
        len(canonical_slugs),
        refresh_hours,
        len(cached_benchmarks),
    )

    benchmark_raw, effective_pricing_records, endpoints_raw = await asyncio.gather(
        fetch_all_benchmarks(refresh_slugs),
        fetch_all_effective_pricing(sorted(cached_benchmarks)),
        fetch_all_provider_endpoints(model_ids),
    )
    benchmark_by_canonical = {
        str(item["canonical_slug"]): item
        for item in [*benchmark_raw, *effective_pricing_records]
        if isinstance(item.get("canonical_slug"), str)
    }
    endpoints_by_model = {
        str(item["model_id"]): item
        for item in endpoints_raw
        if isinstance(item.get("model_id"), str)
    }

    enriched: list[EnrichedModel] = []
    benchmark_errors = 0
    benchmark_empty = 0
    for model in snapshots:
        raw_bench = benchmark_by_canonical.get(model.canonical_slug, {})
        effective_pricing_raw = raw_bench.get("effective_pricing")
        endpoints_payload = endpoints_by_model.get(model.id, {})
        provider_endpoints_raw = endpoints_payload.get("endpoints")
        reused = cached_benchmarks.get(model.canonical_slug)
        if reused is None:
            benchmarks = _attach_aa_summary(
                _build_benchmarks(raw_bench),
                model_id=model.id,
            )
            benchmarks_fetched_at = started
        else:
            benchmarks, benchmarks_fetched_at = reused
        provider_stats = build_provider_stats(
            effective_pricing_raw=effective_pricing_raw
            if isinstance(effective_pricing_raw, dict)
            else None,
            effective_pricing_error=str(raw_bench["effective_pricing_error"])
            if raw_bench.get("effective_pricing_error") is not None
            else None,
            endpoints_raw=provider_endpoints_raw
            if isinstance(provider_endpoints_raw, dict)
            else None,
            endpoints_error=str(endpoints_payload["endpoints_error"])
            if endpoints_payload.get("endpoints_error") is not None
            else None,
        )
        for status in (
            benchmarks.design_arena_status,
            benchmarks.artificial_analysis_status,
            benchmarks.benchmark_scores_status,
            provider_stats.effective_pricing_status,
        ):
            if status.status == "error":
                benchmark_errors += 1
            elif status.status == "empty":
                benchmark_empty += 1
        enriched.append(
            EnrichedModel(
                model=model,
                benchmarks=benchmarks,
                provider_stats=provider_stats,
                benchmarks_fetched_at=benchmarks_fetched_at,
            )
        )

    enriched = stabilize_enriched_models(enriched)

    lifecycle_state_path = SNAPSHOT_PATH.parent / "lifecycle-state.json"
    lifecycle_events_path = DATA_DIR / "lifecycle-events.jsonl"
    endpoints_by_model_id = {
        entry.model.id: entry.provider_stats.provider_endpoints for entry in enriched
    }
    lifecycle_snapshots = [
        build_lifecycle_snapshot(model, endpoints_by_model_id.get(model.id, []))
        for model in snapshots
    ]
    previous_lifecycle = load_lifecycle_state(lifecycle_state_path)
    lifecycle_events, quarantined_models = detect_lifecycle_events(
        previous_lifecycle,
        lifecycle_snapshots,
        now=started,
    )
    append_lifecycle_events(lifecycle_events_path, lifecycle_events)

    previous = _load_previous()
    new_additions = detect_new_models(
        snapshots,
        previous=previous,
        suppress_model_ids=suppressed_new_model_ids(previous_lifecycle, now=started),
    )
    history = load_history()
    change_state = load_price_change_state()
    current_per_million_by_model: dict[str, dict[str, Decimal]] = {}
    live_model_ids = {
        model.id for model in snapshots if not is_latest_alias_model_id(model.id)
    }
    for model in snapshots:
        if is_latest_alias_model_id(model.id):
            continue
        current_per_million = _current_per_million(model)
        if not current_per_million:
            continue
        discount_per_million_now = discount_per_million(model)
        combined_per_million = {
            **current_per_million,
            **{
                track_key(field, TIER_OFFPEAK): value
                for field, value in discount_per_million_now.items()
            },
        }
        current_per_million_by_model[model.id] = combined_per_million
        endpoint_prices = endpoint_price_diversity(
            endpoints_by_model_id.get(model.id, []),
        )

        # Top-level pricing rotates with the selected endpoint, and variant
        # IDs (:batch/:tee/:free) multiply every base event. Quarantine these
        # from the top-level price state machine; per-endpoint lifecycle events
        # are emitted separately.
        if is_variant_model_id(model.id) or endpoint_prices > 1:
            if model.id in change_state.models:
                change_state = rebase_model_field_change_states(
                    change_state,
                    model_id=model.id,
                    current_per_million=combined_per_million,
                    now=started,
                )
            continue
        if model.id in quarantined_models:
            change_state = rebase_model_field_change_states(
                change_state,
                model_id=model.id,
                current_per_million=combined_per_million,
                now=started,
            )
            continue

        if _comparison_basis_changed(previous, model):
            logger.info(
                "Re-anchoring %s: time-of-day pricing schedule changed the "
                "comparison basis",
                model.id,
            )
            change_state = rebase_model_field_change_states(
                change_state,
                model_id=model.id,
                current_per_million=current_per_million,
                now=started,
            )
            continue

        history_points = canonicalize_points_for_standard(
            history.models.get(model.id, []),
            model.pricing_schedule,
        )
        moving_average = compute_moving_average_per_field(
            history_points,
            now=started,
        )
        if not moving_average:
            continue
        change_state, _, _, _ = update_model_field_change_states(
            change_state,
            model_id=model.id,
            tracks=_price_tracks(
                current=current_per_million,
                previous=_previous_per_million(previous, model.id),
                reference=moving_average,
                discount=discount_per_million_now,
                previous_discount=_previous_discount_per_million(previous, model.id),
            ),
            thresholds=DEFAULT_THRESHOLDS,
            now=started,
        )

    finished = datetime.now(UTC)
    change_state = reconcile_price_change_state_with_catalog(
        change_state,
        live_model_ids=live_model_ids,
        current_per_million_by_model=current_per_million_by_model,
        now=finished,
    )
    change_state = change_state.model_copy(
        update={
            "generated_at": finished,
            "episodes": close_orphaned_active_changes(
                change_state.episodes,
                change_state.models,
                now=finished,
                current_per_million_by_model=current_per_million_by_model,
            ),
        },
    )

    save_price_change_state(change_state)
    _sync_price_change_events_jsonl(change_state.episodes)
    save_lifecycle_state(
        lifecycle_state_path,
        build_lifecycle_store(
            lifecycle_snapshots,
            previous=previous_lifecycle,
            now=finished,
        ),
    )

    new_model_event_records = [
        _addition_to_event(addition, started) for addition in new_additions
    ]
    _append_new_model_events(new_model_event_records)

    active_changes, recovered_changes, settled_changes, episodes = (
        build_price_changes_output(
            change_state,
            now=finished,
            window_hours=CHANGE_LOOKBACK_HOURS,
            live_model_ids=live_model_ids,
        )
    )

    all_new_model_events = load_new_model_events(NEW_MODEL_EVENTS_PATH)
    new_model_records = models_in_last_hours(
        all_new_model_events,
        NEW_MODEL_LOOKBACK_HOURS,
        now=finished,
    )

    models_output = ModelsOutput(generated_at=started, models=enriched)
    new_models_output = NewModelsOutput(
        generated_at=finished,
        window_hours=NEW_MODEL_LOOKBACK_HOURS,
        models=new_model_records,
    )
    changes_output = PriceChangesOutput(
        generated_at=finished,
        window_hours=CHANGE_LOOKBACK_HOURS,
        thresholds=PriceChangeThresholdsOutput(
            min_pct=float(DEFAULT_THRESHOLDS.min_pct),
            min_delta_per_million_usd=float(
                DEFAULT_THRESHOLDS.min_delta_per_million_usd
            ),
        ),
        active_changes=active_changes,
        recovered_changes=recovered_changes,
        settled_changes=settled_changes,
        episodes=episodes,
    )
    meta = BuildMeta(
        generated_at=finished,
        model_count=len(enriched),
        build_duration_seconds=(finished - started).total_seconds(),
        benchmark_errors=benchmark_errors,
        benchmark_empty=benchmark_empty,
    )

    write_model_json(DATA_DIR / "models.json", models_output)
    write_model_json(DATA_DIR / "price-changes.json", changes_output)
    write_model_json(DATA_DIR / "new-models.json", new_models_output)
    write_model_json(DATA_DIR / "meta.json", meta)
    write_v1_artifacts(
        DATA_DIR,
        generated_at=finished,
        enriched=enriched,
        active_changes=active_changes,
        episodes=episodes,
        lifecycle_events_history=load_lifecycle_events(lifecycle_events_path),
    )

    previous_output = PreviousSnapshot(
        generated_at=finished,
        models={model.id: model for model in snapshots},
    )
    write_model_json(SNAPSHOT_PATH, previous_output)

    merge_build_into_history(
        [(model.id, standard_pricing(model)) for model in snapshots],
        recorded_at=finished,
    )


def main() -> None:
    asyncio.run(run_build())


if __name__ == "__main__":
    main()
