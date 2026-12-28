"""Normalized cross-provider contract and staging schemas for Phase 2."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from modelwatch.schemas import PricingScheduleWindow

ProviderName = Literal[
    "openai",
    "anthropic",
    "google",
    "bedrock",
    "vertex",
    "azure",
    "fireworks",
    "together",
    "deepinfra",
    "openrouter",
]

LifecycleStatus = Literal[
    "active",
    "deprecated",
    "sunset_scheduled",
    "delisted",
]

SourceKind = Literal[
    "public_api",
    "official_docs_page",
    "official_feed",
]

CandidateDiffKind = Literal[
    "model_added",
    "model_removed",
    "price_changed",
    "status_changed",
    "deprecation_changed",
    "sunset_changed",
]

CandidateDiffStatus = Literal[
    "pending",
    "auto_verified",
    "rejected",
]


class CanonicalLongContextTier(BaseModel):
    """Per-million USD rates that apply above ``min_prompt_tokens``."""

    model_config = ConfigDict(frozen=True)

    min_prompt_tokens: int
    prompt: str | None = None
    completion: str | None = None
    cache_read: str | None = None
    cache_write: str | None = None


class CanonicalPricing(BaseModel):
    """Normalized USD-per-1M-token rates stored as fixed-scale decimal strings."""

    model_config = ConfigDict(frozen=True)

    prompt: str | None = None
    completion: str | None = None
    cache_read: str | None = None
    cache_write: str | None = None
    cache_write_1h: str | None = None
    reasoning: str | None = None
    batch_prompt: str | None = None
    batch_completion: str | None = None
    long_context_tiers: list[CanonicalLongContextTier] = Field(default_factory=list)
    time_windows: list[PricingScheduleWindow] = Field(default_factory=list)


class CanonicalCapabilities(BaseModel):
    model_config = ConfigDict(frozen=True)

    tools: bool | None = None
    structured_outputs: bool | None = None
    vision: bool | None = None
    reasoning: bool | None = None
    context_length: int | None = None
    max_output_tokens: int | None = None


class CanonicalModelRecord(BaseModel):
    """Single normalized model contract independent of any aggregator."""

    model_config = ConfigDict(frozen=True)

    provider: ProviderName
    model_id: str
    family_key: str | None = None
    display_name: str | None = None
    region: str | None = None
    pricing: CanonicalPricing = Field(default_factory=CanonicalPricing)
    capabilities: CanonicalCapabilities = Field(default_factory=CanonicalCapabilities)
    lifecycle_status: LifecycleStatus = "active"
    deprecation_date: str | None = None
    sunset_date: str | None = None
    replacement_model_id: str | None = None
    source_url: str
    source_kind: SourceKind
    fetched_at: datetime

    def canonical_key(self) -> str:
        if self.region:
            return f"{self.provider}:{self.region}:{self.model_id}"
        return f"{self.provider}:{self.model_id}"


class SanityCheckResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    ok: bool
    reasons: list[str] = Field(default_factory=list)


class CandidateDiff(BaseModel):
    """A diff produced by a provider collector (staged when review is needed)."""

    model_config = ConfigDict(frozen=True)

    detected_at: datetime
    provider: ProviderName
    model_id: str
    canonical_key: str
    kind: CandidateDiffKind
    field: str | None = None
    old_value: str | None = None
    new_value: str | None = None
    status: CandidateDiffStatus
    reasons: list[str] = Field(default_factory=list)
    source_url: str
    source_kind: SourceKind
    content_sha256: str | None = None
    parser_version: str


class ProviderDocsMeta(BaseModel):
    """Hash/schema fingerprint for one watched docs page."""

    model_config = ConfigDict(frozen=True)

    url: str
    content_sha256: str
    schema_checksum: str
    parser_version: str


class ProviderSnapshotState(BaseModel):
    """Persisted verified baseline for one provider adapter."""

    model_config = ConfigDict(frozen=True)

    provider: ProviderName
    parser_version: str
    last_fetched_at: datetime
    last_verified_at: datetime | None = None
    docs: list[ProviderDocsMeta] = Field(default_factory=list)
    records: list[CanonicalModelRecord] = Field(default_factory=list)


class ProviderCatalogOutput(BaseModel):
    """Published ``v1/providers/<provider>.json`` catalog artifact."""

    model_config = ConfigDict(frozen=True)

    schema_version: str = "1"
    provider: ProviderName
    generated_at: datetime
    verified_at: datetime | None = None
    model_count: int
    source_kinds: list[SourceKind] = Field(default_factory=list)
    docs: list[ProviderDocsMeta] = Field(default_factory=list)
    models: list[CanonicalModelRecord] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    skipped_sources: list[str] = Field(default_factory=list)


class ProviderStagingQueue(BaseModel):
    """Persisted candidate-diff queue awaiting human review."""

    model_config = ConfigDict(frozen=True)

    schema_version: str = "1"
    generated_at: datetime
    candidates: list[CandidateDiff] = Field(default_factory=list)


class ProviderIndexEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: ProviderName
    model_count: int
    verified_at: datetime | None = None
    source_kinds: list[SourceKind] = Field(default_factory=list)
    pending_candidates: int = 0
    status: Literal["ok", "staged", "partial", "error"]
    errors: list[str] = Field(default_factory=list)


class ProviderIndexOutput(BaseModel):
    """Published ``v1/providers/index.json`` summary."""

    model_config = ConfigDict(frozen=True)

    schema_version: str = "1"
    generated_at: datetime
    providers: list[ProviderIndexEntry] = Field(default_factory=list)
