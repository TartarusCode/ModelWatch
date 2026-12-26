from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ModelArchitecture(BaseModel):
    model_config = ConfigDict(frozen=True)

    input_modalities: list[str]
    output_modalities: list[str]
    modality: str | None = None
    instruct_type: str | None = None
    tokenizer: str | None = None


class TopProviderInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    context_length: int | None = None
    is_moderated: bool
    max_completion_tokens: int | None = None


class ModelPricing(BaseModel):
    model_config = ConfigDict(frozen=True)

    prompt: str
    completion: str
    image: str | None = None
    request: str | None = None
    internal_reasoning: str | None = None
    input_cache_read: str | None = None
    input_cache_write: str | None = None
    web_search: str | None = None


class PricingScheduleWindow(BaseModel):
    """One time-of-day pricing window from OpenRouter's ``pricing.overrides``.

    ``utc_start``/``utc_end`` are HHMM clock values (``100`` = 01:00 UTC,
    ``1630`` = 16:30 UTC); a window whose end is not greater than its start
    wraps past midnight (OpenRouter sends ``0`` for "end of day", i.e. 24:00).
    """

    model_config = ConfigDict(frozen=True)

    label: str
    utc_days: list[str] | None = None
    utc_start: int | None = None
    utc_end: int | None = None
    rates: dict[str, str] = Field(default_factory=dict)


class PricingSchedule(BaseModel):
    """Derived view of a model's time-of-day pricing schedule.

    ``rates`` lists every distinct rate the field can be charged at (the
    model's own top-level price plus every window). ``standard`` is the highest
    of those (the rate card's headline rate, excluding discounts) and
    ``minimum`` the cheapest. Change detection compares ``standard`` so that a
    model flipping between its peak and off-peak window is not reported as a
    price change.
    """

    model_config = ConfigDict(frozen=True)

    standard: dict[str, str] = Field(default_factory=dict)
    minimum: dict[str, str] = Field(default_factory=dict)
    rates: dict[str, list[str]] = Field(default_factory=dict)
    windows: list[PricingScheduleWindow] = Field(default_factory=list)


class ModelSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    canonical_slug: str
    name: str
    created: int
    description: str | None = None
    context_length: int | None = None
    architecture: ModelArchitecture
    pricing: ModelPricing
    pricing_schedule: PricingSchedule | None = None
    top_provider: TopProviderInfo
    supported_parameters: list[str]
    default_parameters: dict[str, float | int | None] | None = None
    expiration_date: str | None = None


class BenchmarkFetchStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: Literal["ok", "error", "empty"]
    error: str | None = None


class DesignArenaBenchmarks(BaseModel):
    model_config = ConfigDict(frozen=True)

    records: list[dict[str, object]]
    elo_bounds: dict[str, int] | None = None


class ArtificialAnalysisSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    # Artificial Analysis publishes a model with only some of the three indices
    # (new or specialised models often carry just the intelligence index), so a
    # summary exists whenever at least one index is available.
    intelligence_index: float | None = None
    coding_index: float | None = None
    agentic_index: float | None = None
    intelligence_percentile: int | None = None
    coding_percentile: int | None = None
    agentic_percentile: int | None = None
    variant_name: str | None = None
    aa_slug: str | None = None


class BenchmarkScoreRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider_name: str
    benchmark_type: str
    score: float
    run_count: int


class EffectivePricingProviderSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider_name: str
    provider_slug: str
    effective_input_price: float
    effective_output_price: float
    cache_hit_rate: float
    total_tokens: int


class EffectivePricing(BaseModel):
    model_config = ConfigDict(frozen=True)

    weighted_input_price: float | None = None
    weighted_output_price: float | None = None
    weighted_cache_hit_rate: float | None = None
    provider_summaries: list[EffectivePricingProviderSummary] = Field(
        default_factory=list,
    )


class ProviderEndpointPricing(BaseModel):
    model_config = ConfigDict(frozen=True)

    prompt: str
    completion: str


class ProviderEndpoint(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider_name: str
    name: str
    pricing: ProviderEndpointPricing
    uptime_last_30m: float | None = None
    context_length: int | None = None


class ModelProviderStats(BaseModel):
    model_config = ConfigDict(frozen=True)

    effective_pricing: EffectivePricing | None = None
    effective_pricing_status: BenchmarkFetchStatus
    provider_endpoints: list[ProviderEndpoint] = Field(default_factory=list)
    provider_endpoints_status: BenchmarkFetchStatus


class ModelBenchmarks(BaseModel):
    model_config = ConfigDict(frozen=True)

    design_arena: DesignArenaBenchmarks | None = None
    design_arena_status: BenchmarkFetchStatus
    artificial_analysis: list[dict[str, object]]
    artificial_analysis_status: BenchmarkFetchStatus
    artificial_analysis_summary: ArtificialAnalysisSummary | None = None
    benchmark_scores: list[BenchmarkScoreRecord] | None = None
    benchmark_scores_status: BenchmarkFetchStatus


class EnrichedModel(BaseModel):
    model_config = ConfigDict(frozen=True)

    model: ModelSnapshot
    benchmarks: ModelBenchmarks
    provider_stats: ModelProviderStats
    # When the benchmark payloads above were fetched; they are reused across
    # builds until they age past the refresh window.
    benchmarks_fetched_at: datetime | None = None


ChangeDirection = Literal["cut", "hike"]
ChangeStatus = Literal["active", "recovered", "settled"]


class PriceChangeRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    detected_at: datetime
    model_id: str
    field: str
    direction: ChangeDirection
    episode_start_per_million_usd: str
    old_per_million_usd: str
    new_per_million_usd: str
    pct_change: float
    delta_per_million_usd: str
    status: ChangeStatus = "active"
    # None = the standard rate; "offpeak" = the cheapest scheduled rate.
    tier: str | None = None
    recovered_at: datetime | None = None
    recovered_per_million_usd: str | None = None
    settled_at: datetime | None = None
    settled_per_million_usd: str | None = None


class PriceChangeThresholdsOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    min_pct: float
    min_delta_per_million_usd: float


class PriceChangesOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    generated_at: datetime
    window_hours: int = 24
    thresholds: PriceChangeThresholdsOutput
    active_changes: list[PriceChangeRecord]
    recovered_changes: list[PriceChangeRecord]
    settled_changes: list[PriceChangeRecord] = Field(default_factory=list)
    episodes: list[PriceChangeRecord]


class PriceChangeEventRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    detected_at: datetime
    model_id: str
    field: str
    direction: ChangeDirection
    episode_start_per_million_usd: str
    old_per_million_usd: str
    new_per_million_usd: str
    pct_change: float
    delta_per_million_usd: str
    status: ChangeStatus = "active"
    # None = the standard rate; "offpeak" = the cheapest scheduled rate.
    tier: str | None = None
    recovered_at: datetime | None = None
    recovered_per_million_usd: str | None = None
    settled_at: datetime | None = None
    settled_per_million_usd: str | None = None


class NewModelRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    detected_at: datetime | None = None
    model_id: str
    name: str
    canonical_slug: str
    created: int


class NewModelEventRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    detected_at: datetime
    model_id: str
    name: str
    canonical_slug: str
    created: int


class NewModelsOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    generated_at: datetime
    window_hours: int = 24
    models: list[NewModelRecord]


class BuildMeta(BaseModel):
    model_config = ConfigDict(frozen=True)

    generated_at: datetime
    model_count: int
    build_duration_seconds: float
    benchmark_errors: int
    benchmark_empty: int


class ModelsOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    generated_at: datetime
    models: list[EnrichedModel]


class PreviousSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    generated_at: datetime
    models: dict[str, ModelSnapshot]


# --- Lifecycle / endpoint contract tracking (Phase 1) -----------------------


class EndpointPriceSnapshot(BaseModel):
    """Per-endpoint pricing captured at build time for change detection."""

    model_config = ConfigDict(frozen=True)

    provider_name: str
    name: str
    context_length: int | None = None
    prompt_per_million: str | None = None
    completion_per_million: str | None = None
    uptime_last_30m: float | None = None


class ModelLifecycleSnapshot(BaseModel):
    """The lifecycle-relevant facts for one model at one build."""

    model_config = ConfigDict(frozen=True)

    model_id: str
    supported_parameters: list[str] = Field(default_factory=list)
    pricing_fields: list[str] = Field(default_factory=list)
    expiration_date: str | None = None
    top_prompt_per_million: str | None = None
    top_completion_per_million: str | None = None
    endpoints: list[EndpointPriceSnapshot] = Field(default_factory=list)


class LifecycleStateStore(BaseModel):
    model_config = ConfigDict(frozen=True)

    generated_at: datetime
    models: dict[str, ModelLifecycleSnapshot] = Field(default_factory=dict)
    # First UTC timestamp each model id was observed; used to suppress
    # transient catalog drop/readd flapping from "new model" events.
    seen_model_ids: dict[str, datetime] = Field(default_factory=dict)


class LifecycleEventRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    detected_at: datetime
    event: str
    model_id: str
    field: str | None = None
    provider_name: str | None = None
    endpoint_name: str | None = None
    old_value: str | None = None
    new_value: str | None = None
    details: dict[str, object] = Field(default_factory=dict)
