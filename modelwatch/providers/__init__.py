"""Phase 2 multi-provider adapters and normalized contract schemas."""

from modelwatch.providers.anthropic import AnthropicAdapter
from modelwatch.providers.base import ProviderAdapter, ProviderFetchResult
from modelwatch.providers.google import GoogleAdapter
from modelwatch.providers.openai import OpenAIAdapter
from modelwatch.providers.openrouter import (
    model_snapshot_to_canonical,
    openrouter_snapshots_to_canonical,
)
from modelwatch.providers.schemas import (
    CandidateDiff,
    CanonicalCapabilities,
    CanonicalLongContextTier,
    CanonicalModelRecord,
    CanonicalPricing,
    LifecycleStatus,
    ProviderCatalogOutput,
    ProviderDocsMeta,
    ProviderIndexEntry,
    ProviderIndexOutput,
    ProviderName,
    ProviderSnapshotState,
    ProviderStagingQueue,
    SanityCheckResult,
    SourceKind,
)

__all__ = [
    "AnthropicAdapter",
    "CandidateDiff",
    "CanonicalCapabilities",
    "CanonicalLongContextTier",
    "CanonicalModelRecord",
    "CanonicalPricing",
    "GoogleAdapter",
    "LifecycleStatus",
    "OpenAIAdapter",
    "ProviderAdapter",
    "ProviderCatalogOutput",
    "ProviderDocsMeta",
    "ProviderFetchResult",
    "ProviderIndexEntry",
    "ProviderIndexOutput",
    "ProviderName",
    "ProviderSnapshotState",
    "ProviderStagingQueue",
    "SanityCheckResult",
    "SourceKind",
    "model_snapshot_to_canonical",
    "openrouter_snapshots_to_canonical",
]
