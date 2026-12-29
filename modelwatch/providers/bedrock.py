"""AWS Bedrock Tier 2 provider adapter (official AWS Price List Bulk JSON API)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

import httpx

from modelwatch.providers.aws_sigv4 import sign_aws_request
from modelwatch.providers.base import (
    USER_AGENT,
    ProviderFetchResult,
    format_decimal_6,
)
from modelwatch.providers.schemas import (
    CanonicalCapabilities,
    CanonicalLongContextTier,
    CanonicalModelRecord,
    CanonicalPricing,
    LifecycleStatus,
    ProviderName,
)

BEDROCK_PRICING_BASE_URL = "https://pricing.us-east-1.amazonaws.com"
BEDROCK_OFFERS = (
    "AmazonBedrock",
    "AmazonBedrockFoundationModels",
)
BEDROCK_DEFAULT_REGIONS: tuple[str, ...] = (
    "us-east-1",
    "us-west-2",
    "eu-central-1",
)
BEDROCK_PARSER_VERSION = "bedrock-pricelist-v1"
DEFAULT_LONG_CTX_THRESHOLD = 200_000

_SLUG_RE = re.compile(r"[^a-z0-9.]+")
_SKIP_USAGE_TOKENS = (
    "reserved",
    "provisioned",
    "ultrafast",
    "priority",
    "flex",
    "modelunits",
    "tpm",
    "customization",
    "training",
    "storage",
)


def bedrock_regions_from_env() -> tuple[str, ...]:
    raw = os.environ.get("BEDROCK_REGIONS", "").strip()
    if not raw:
        return BEDROCK_DEFAULT_REGIONS
    parsed = tuple(part.strip() for part in raw.split(",") if part.strip())
    return parsed or BEDROCK_DEFAULT_REGIONS


def bedrock_model_id(provider_label: str | None, model_label: str) -> str:
    """Build a deterministic Bedrock model key from AWS pricing attributes."""
    clean_model = _SLUG_RE.sub("-", model_label.strip().lower()).strip("-")
    if not provider_label:
        return clean_model
    clean_provider = _SLUG_RE.sub("-", provider_label.strip().lower()).strip("-")
    if not clean_provider:
        return clean_model
    clean_provider = clean_provider.replace("-", "")
    if clean_model.startswith(f"{clean_provider}."):
        return clean_model
    if clean_model.startswith(f"{clean_provider}-"):
        clean_model = clean_model[len(clean_provider) + 1 :]
    return f"{clean_provider}.{clean_model}"


def bedrock_family_key(model_id: str) -> str:
    return model_id.split(".", 1)[-1] if "." in model_id else model_id


def _normalize_rate_to_1m(usd_str: str, unit: str) -> str | None:
    try:
        price = Decimal(usd_str)
    except InvalidOperation:
        return None
    if not price.is_finite() or price < 0:
        return None
    unit_lower = unit.strip().lower()
    if "1m token" in unit_lower:
        return format_decimal_6(price)
    if "1k token" in unit_lower:
        return format_decimal_6(price * Decimal("1000"))
    return None


def _is_global_or_geo(usage_lower: str) -> bool:
    return any(
        marker in usage_lower
        for marker in (
            "_global",
            "-global",
            "cross-region-global",
            "_geo",
            "-geo",
            "cross-region-geo",
        )
    )


def _classify_token_kind(inference_type: str, usage_lower: str) -> str | None:
    inf = inference_type.strip().lower()
    if any(tok in usage_lower for tok in _SKIP_USAGE_TOKENS):
        return None
    if any(
        tok in inf for tok in ("image", "video", "audio", "model unit", "ultrafast")
    ):
        return None
    is_batch = "batch" in inf or "batch" in usage_lower
    is_long_ctx = "long_ctx" in usage_lower or "long context" in inf
    if "cache read" in inf or "cache_read" in usage_lower or "cacheread" in usage_lower:
        return "cache_read"
    if (
        "cache write" in inf
        or "cache_write" in usage_lower
        or "cachewrite" in usage_lower
    ):
        return "cache_write"
    if (
        "input token" in inf
        or "inputtoken" in usage_lower
        or "input-token" in usage_lower
    ):
        if is_batch:
            return "batch_prompt"
        if is_long_ctx:
            return "long_prompt"
        return "prompt"
    if (
        "output token" in inf
        or "outputtoken" in usage_lower
        or "output-token" in usage_lower
    ):
        if is_batch:
            return "batch_completion"
        if is_long_ctx:
            return "long_completion"
        return "completion"
    return None


@dataclass
class _RatedSlot:
    value: str
    is_regional: bool


@dataclass
class _BedrockEntry:
    region: str
    model_id: str
    display_name: str
    slots: dict[str, _RatedSlot] = field(default_factory=dict)

    def update_slot(self, kind: str, value: str, *, is_regional: bool) -> None:
        existing = self.slots.get(kind)
        if existing is None:
            self.slots[kind] = _RatedSlot(value=value, is_regional=is_regional)
            return
        # Regional standard rate always beats cross-region global/geo fallback.
        if is_regional and not existing.is_regional:
            self.slots[kind] = _RatedSlot(value=value, is_regional=True)


def _extract_on_demand_price(
    sku_terms: dict[str, object],
) -> tuple[str, str] | None:
    for term in sku_terms.values():
        if not isinstance(term, dict):
            continue
        dims = term.get("priceDimensions")
        if not isinstance(dims, dict):
            continue
        for dim in dims.values():
            if not isinstance(dim, dict):
                continue
            unit = dim.get("unit")
            ppu = dim.get("pricePerUnit")
            if not isinstance(unit, str) or not isinstance(ppu, dict):
                continue
            usd = ppu.get("USD")
            if isinstance(usd, str):
                return usd, unit
    return None


def parse_bedrock_region_offer(
    payload: dict[str, object],
    *,
    region: str,
    entries: dict[tuple[str, str], _BedrockEntry] | None = None,
) -> dict[tuple[str, str], _BedrockEntry]:
    """Parse one AWS Bedrock regional price-list JSON payload into entries."""
    target = entries if entries is not None else {}
    products = payload.get("products")
    terms_root = payload.get("terms")
    if not isinstance(products, dict) or not isinstance(terms_root, dict):
        return target
    on_demand = terms_root.get("OnDemand")
    if not isinstance(on_demand, dict):
        return target

    for sku, product in products.items():
        if not isinstance(product, dict):
            continue
        attrs = product.get("attributes")
        if not isinstance(attrs, dict):
            continue
        model_label = attrs.get("model")
        if not isinstance(model_label, str) or not model_label.strip():
            continue
        provider_label = attrs.get("provider")
        provider_str = provider_label if isinstance(provider_label, str) else None
        feature = attrs.get("feature")
        if isinstance(feature, str) and "provisioned" in feature.lower():
            continue
        inference_type = attrs.get("inferenceType")
        if not isinstance(inference_type, str):
            continue
        usage_type = attrs.get("usagetype")
        usage_lower = usage_type.lower() if isinstance(usage_type, str) else ""
        kind = _classify_token_kind(inference_type, usage_lower)
        if kind is None:
            continue
        sku_terms = on_demand.get(sku)
        if not isinstance(sku_terms, dict):
            continue
        price_pair = _extract_on_demand_price(sku_terms)
        if price_pair is None:
            continue
        normalized_rate = _normalize_rate_to_1m(price_pair[0], price_pair[1])
        if normalized_rate is None:
            continue
        # Ignore $0 placeholder rows when building list rates.
        if Decimal(normalized_rate) == 0:
            continue

        model_id = bedrock_model_id(provider_str, model_label)
        key = (region, model_id)
        entry = target.get(key)
        if entry is None:
            entry = _BedrockEntry(
                region=region,
                model_id=model_id,
                display_name=model_label.strip(),
            )
            target[key] = entry
        entry.update_slot(
            kind,
            normalized_rate,
            is_regional=not _is_global_or_geo(usage_lower),
        )
    return target


@dataclass
class BedrockLifecycleInfo:
    region: str
    model_id: str
    display_name: str
    lifecycle_status: LifecycleStatus
    provider_label: str | None = None
    canonical_model_id: str | None = None


def parse_bedrock_foundation_models(
    payload: dict[str, object],
    *,
    region: str,
) -> list[BedrockLifecycleInfo]:
    """Parse AWS Bedrock ``GET /foundation-models`` ``modelSummaries`` payload."""
    summaries = payload.get("modelSummaries")
    if not isinstance(summaries, list):
        return []
    out: list[BedrockLifecycleInfo] = []
    for item in summaries:
        if not isinstance(item, dict):
            continue
        model_id = item.get("modelId")
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        model_name = item.get("modelName")
        provider_name = item.get("providerName")
        display = (
            model_name.strip()
            if isinstance(model_name, str) and model_name.strip()
            else model_id.strip()
        )
        provider_str = (
            provider_name.strip()
            if isinstance(provider_name, str) and provider_name.strip()
            else None
        )
        lifecycle_obj = item.get("modelLifecycle")
        raw_status = (
            lifecycle_obj.get("status") if isinstance(lifecycle_obj, dict) else None
        )
        status: LifecycleStatus = "active"
        if isinstance(raw_status, str):
            norm = raw_status.strip().upper()
            if norm == "LEGACY":
                status = "deprecated"
            elif norm in {"EOL", "END_OF_LIFE", "DEPRECATED", "RETIRED"}:
                status = "delisted"
        out.append(
            BedrockLifecycleInfo(
                region=region,
                model_id=model_id.strip(),
                display_name=display,
                lifecycle_status=status,
                provider_label=provider_str,
                canonical_model_id=bedrock_model_id(provider_str, display),
            ),
        )
    return out


def entries_to_bedrock_records(
    entries: dict[tuple[str, str], _BedrockEntry],
    *,
    fetched_at: datetime,
    lifecycles: list[BedrockLifecycleInfo] | None = None,
) -> list[CanonicalModelRecord]:
    lifecycle_by_key: dict[tuple[str, str], BedrockLifecycleInfo] = {}
    for lc in lifecycles or ():
        lifecycle_by_key[(lc.region, lc.model_id.lower())] = lc
        if lc.canonical_model_id:
            lifecycle_by_key.setdefault((lc.region, lc.canonical_model_id), lc)

    records: list[CanonicalModelRecord] = []
    matched_lc_keys: set[tuple[str, str]] = set()
    for key in sorted(entries):
        entry = entries[key]
        slots = entry.slots
        lifecycle = lifecycle_by_key.get(key)
        if lifecycle is not None:
            matched_lc_keys.add((lifecycle.region, lifecycle.model_id.lower()))
        long_tiers: list[CanonicalLongContextTier] = []
        if "long_prompt" in slots or "long_completion" in slots:
            long_tiers.append(
                CanonicalLongContextTier(
                    min_prompt_tokens=DEFAULT_LONG_CTX_THRESHOLD,
                    prompt=slots["long_prompt"].value
                    if "long_prompt" in slots
                    else None,
                    completion=(
                        slots["long_completion"].value
                        if "long_completion" in slots
                        else None
                    ),
                ),
            )
        source_url = (
            f"{BEDROCK_PRICING_BASE_URL}/offers/v1.0/aws/"
            "AmazonBedrockFoundationModels/current/region_index.json"
        )
        records.append(
            CanonicalModelRecord(
                provider="bedrock",
                model_id=entry.model_id,
                family_key=bedrock_family_key(entry.model_id),
                display_name=entry.display_name,
                region=entry.region,
                pricing=CanonicalPricing(
                    prompt=slots["prompt"].value if "prompt" in slots else None,
                    completion=(
                        slots["completion"].value if "completion" in slots else None
                    ),
                    cache_read=(
                        slots["cache_read"].value if "cache_read" in slots else None
                    ),
                    cache_write=(
                        slots["cache_write"].value if "cache_write" in slots else None
                    ),
                    batch_prompt=(
                        slots["batch_prompt"].value if "batch_prompt" in slots else None
                    ),
                    batch_completion=(
                        slots["batch_completion"].value
                        if "batch_completion" in slots
                        else None
                    ),
                    long_context_tiers=long_tiers,
                ),
                capabilities=CanonicalCapabilities(),
                lifecycle_status=(
                    lifecycle.lifecycle_status if lifecycle is not None else "active"
                ),
                source_url=source_url,
                source_kind="public_api",
                fetched_at=fetched_at,
            ),
        )

    existing_keys = set(entries)
    for lc in lifecycles or ():
        lc_id_key = (lc.region, lc.model_id.lower())
        if lc_id_key in matched_lc_keys or lc_id_key in existing_keys:
            continue
        if (
            lc.canonical_model_id
            and (lc.region, lc.canonical_model_id) in existing_keys
        ):
            continue
        records.append(
            CanonicalModelRecord(
                provider="bedrock",
                model_id=lc.model_id,
                family_key=bedrock_family_key(lc.model_id),
                display_name=lc.display_name,
                region=lc.region,
                pricing=CanonicalPricing(),
                capabilities=CanonicalCapabilities(),
                lifecycle_status=lc.lifecycle_status,
                source_url=f"https://bedrock.{lc.region}.amazonaws.com/foundation-models",
                source_kind="public_api",
                fetched_at=fetched_at,
            ),
        )
    return sorted(records, key=lambda r: r.canonical_key())


class BedrockAdapter:
    name: ProviderName = "bedrock"
    tier = 2
    parser_version = BEDROCK_PARSER_VERSION

    def __init__(self, *, regions: tuple[str, ...] | None = None) -> None:
        self._regions = regions

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        api_key: str | None = None,
        now: datetime | None = None,
    ) -> ProviderFetchResult:
        del api_key
        fetched_at = now or datetime.now(UTC)
        regions = (
            self._regions if self._regions is not None else bedrock_regions_from_env()
        )
        headers = {"User-Agent": USER_AGENT}
        errors: list[str] = []
        skipped: list[str] = []
        entries: dict[tuple[str, str], _BedrockEntry] = {}
        lifecycles: list[BedrockLifecycleInfo] = []

        aws_access_key = os.environ.get("AWS_ACCESS_KEY_ID", "").strip()
        aws_secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip()
        aws_session_token = os.environ.get("AWS_SESSION_TOKEN", "").strip() or None
        if aws_access_key and aws_secret_key:
            for region in regions:
                fm_url = f"https://bedrock.{region}.amazonaws.com/foundation-models"
                try:
                    sig_headers = sign_aws_request(
                        method="GET",
                        url=fm_url,
                        region=region,
                        service="bedrock",
                        access_key=aws_access_key,
                        secret_key=aws_secret_key,
                        session_token=aws_session_token,
                        now=fetched_at,
                    )
                    fm_resp = await client.get(
                        fm_url,
                        headers={**headers, **sig_headers},
                    )
                    fm_resp.raise_for_status()
                    fm_payload = fm_resp.json()
                    if isinstance(fm_payload, dict):
                        lifecycles.extend(
                            parse_bedrock_foundation_models(
                                fm_payload,
                                region=region,
                            )
                        )
                except Exception as exc:
                    errors.append(f"bedrock_list_foundation_models_{region}: {exc}")
        else:
            skipped.append(
                "bedrock_lifecycle: AWS credentials not set (set OIDC role or AWS keys)"
            )

        for offer in BEDROCK_OFFERS:
            idx_url = (
                f"{BEDROCK_PRICING_BASE_URL}/offers/v1.0/aws/"
                f"{offer}/current/region_index.json"
            )
            try:
                idx_resp = await client.get(idx_url, headers=headers)
                idx_resp.raise_for_status()
                idx_payload = idx_resp.json()
            except Exception as exc:
                errors.append(f"bedrock_{offer}_index: {exc}")
                continue
            region_map = (
                idx_payload.get("regions") if isinstance(idx_payload, dict) else None
            )
            if not isinstance(region_map, dict):
                errors.append(f"bedrock_{offer}_index: missing regions map")
                continue

            for region in regions:
                region_meta = region_map.get(region)
                if not isinstance(region_meta, dict):
                    continue
                rel_url = region_meta.get("currentVersionUrl")
                if not isinstance(rel_url, str) or not rel_url:
                    continue
                try:
                    offer_resp = await client.get(
                        f"{BEDROCK_PRICING_BASE_URL}{rel_url}",
                        headers=headers,
                    )
                    offer_resp.raise_for_status()
                    payload = offer_resp.json()
                    if isinstance(payload, dict):
                        parse_bedrock_region_offer(
                            payload,
                            region=region,
                            entries=entries,
                        )
                except Exception as exc:
                    errors.append(f"bedrock_{offer}_{region}: {exc}")

        records = entries_to_bedrock_records(
            entries,
            fetched_at=fetched_at,
            lifecycles=lifecycles,
        )
        return ProviderFetchResult(
            provider="bedrock",
            parser_version=self.parser_version,
            fetched_at=fetched_at,
            records=records,
            errors=errors,
            skipped_sources=skipped,
            source_kinds=["public_api"] if records else [],
        )
