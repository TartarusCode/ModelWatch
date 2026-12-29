"""Anthropic Tier 1 provider adapter (public models API + official Markdown docs)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from modelwatch.providers.base import (
    USER_AGENT,
    ProviderFetchResult,
    content_sha256,
    extract_backtick_ids,
    normalize_table_header,
    parse_date_string,
    parse_markdown_tables,
    parse_threshold_tokens,
    parse_usd_per_million,
    schema_checksum_from_headers,
    strip_markdown_links,
)
from modelwatch.providers.schemas import (
    CanonicalCapabilities,
    CanonicalLongContextTier,
    CanonicalModelRecord,
    CanonicalPricing,
    LifecycleStatus,
    ProviderDocsMeta,
    ProviderName,
    SourceKind,
)

ANTHROPIC_MODELS_API_URL = "https://api.anthropic.com/v1/models"
ANTHROPIC_API_VERSION = "2023-06-01"
ANTHROPIC_DEPRECATIONS_URL = (
    "https://platform.claude.com/docs/en/about-claude/model-deprecations.md"
)
ANTHROPIC_PRICING_URL = "https://platform.claude.com/docs/en/about-claude/pricing.md"
ANTHROPIC_PARSER_VERSION = "anthropic-md-v1"

_DATE_SUFFIX_RE = re.compile(r"-\d{8}$")
_OVER_PROMPT_RE = re.compile(r"for prompts over\s+([0-9,]+\s*[km]?\s*tokens?)", re.I)
_UP_TO_PROMPT_RE = re.compile(r"\(\s*for prompts up to[^)]+\)", re.I)
_PARENS_RE = re.compile(r"\([^)]*\)")
_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")


def anthropic_family_key(model_id: str) -> str:
    return _DATE_SUFFIX_RE.sub("", model_id.strip().lower())


def anthropic_display_name_to_slug(display_name: str) -> tuple[str, int | None]:
    """Map ``'Claude Haiku 5.5 (for prompts over 100,000 tokens)'`` to slug + tier."""
    cleaned = strip_markdown_links(display_name)
    over_threshold: int | None = None
    over_match = _OVER_PROMPT_RE.search(cleaned)
    if over_match is not None:
        over_threshold = parse_threshold_tokens(over_match.group(1))
    cleaned = _UP_TO_PROMPT_RE.sub("", cleaned)
    cleaned = _PARENS_RE.sub("", cleaned)
    slug = _NON_SLUG_RE.sub("-", cleaned.strip().lower()).strip("-")
    return slug, over_threshold


@dataclass
class AnthropicApiModel:
    model_id: str
    display_name: str | None = None
    lifecycle_status: LifecycleStatus | None = None
    deprecation_date: str | None = None
    sunset_date: str | None = None
    context_length: int | None = None
    max_output_tokens: int | None = None
    structured_outputs: bool | None = None
    vision: bool | None = None
    reasoning: bool | None = None


@dataclass
class AnthropicDeprecationInfo:
    model_id: str
    lifecycle_status: LifecycleStatus
    deprecation_date: str | None = None
    sunset_date: str | None = None
    replacement_model_id: str | None = None


@dataclass
class AnthropicPricingInfo:
    slug: str
    prompt: str | None = None
    completion: str | None = None
    cache_read: str | None = None
    cache_write: str | None = None
    cache_write_1h: str | None = None
    batch_prompt: str | None = None
    batch_completion: str | None = None
    long_context_tiers: list[CanonicalLongContextTier] = field(default_factory=list)


def _capability_supported(caps: object, key: str) -> bool | None:
    if not isinstance(caps, dict):
        return None
    entry = caps.get(key)
    if not isinstance(entry, dict):
        return None
    supported = entry.get("supported")
    return supported if isinstance(supported, bool) else None


def parse_anthropic_models_api(
    payload: dict[str, object],
) -> list[AnthropicApiModel]:
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    models: dict[str, AnthropicApiModel] = {}
    for item in data:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        display_name = item.get("display_name")
        raw_dep = item.get("deprecated_at")
        raw_ret = item.get("retires_at")
        dep_date = parse_date_string(raw_dep) if isinstance(raw_dep, str) else None
        sunset_date = parse_date_string(raw_ret) if isinstance(raw_ret, str) else None
        raw_lifecycle = item.get("lifecycle")
        lifecycle_status: LifecycleStatus | None = None
        if isinstance(raw_lifecycle, str):
            lc_low = raw_lifecycle.strip().lower()
            if lc_low == "retired":
                lifecycle_status = "delisted"
            elif lc_low == "deprecated":
                lifecycle_status = "sunset_scheduled" if sunset_date else "deprecated"
            elif lc_low == "active":
                lifecycle_status = "active"
        max_in = item.get("max_input_tokens")
        max_out = item.get("max_tokens")
        caps = item.get("capabilities")
        models[model_id.strip()] = AnthropicApiModel(
            model_id=model_id.strip(),
            display_name=(
                display_name.strip()
                if isinstance(display_name, str) and display_name.strip()
                else None
            ),
            lifecycle_status=lifecycle_status,
            deprecation_date=dep_date,
            sunset_date=sunset_date,
            context_length=(
                int(max_in)
                if isinstance(max_in, int) and not isinstance(max_in, bool)
                else None
            ),
            max_output_tokens=(
                int(max_out)
                if isinstance(max_out, int) and not isinstance(max_out, bool)
                else None
            ),
            structured_outputs=_capability_supported(caps, "structured_outputs"),
            vision=_capability_supported(caps, "image_input"),
            reasoning=_capability_supported(caps, "thinking"),
        )
    return [models[key] for key in sorted(models)]


def parse_anthropic_deprecations_md(
    markdown: str,
) -> tuple[dict[str, AnthropicDeprecationInfo], str]:
    tables = parse_markdown_tables(markdown)
    entries: dict[str, AnthropicDeprecationInfo] = {}
    replacements: dict[str, str] = {}
    matched_headers: list[list[str]] = []

    for table in tables:
        norm_headers = [normalize_table_header(h) for h in table.headers]
        heading_lower = table.heading.lower()
        if "model status" in heading_lower and norm_headers[:2] == [
            "api model name",
            "current state",
        ]:
            matched_headers.append(table.headers)
            for row in table.rows:
                if len(row) < 4:
                    continue
                model_id = strip_markdown_links(row[0]).replace("`", "").strip()
                if not model_id:
                    continue
                state = strip_markdown_links(row[1]).lower()
                deprecation_date = parse_date_string(row[2])
                sunset_date = parse_date_string(row[3])
                if "retired" in state:
                    status: LifecycleStatus = "delisted"
                elif "deprecated" in state:
                    status = "sunset_scheduled" if sunset_date else "deprecated"
                else:
                    status = "active"
                entries[model_id] = AnthropicDeprecationInfo(
                    model_id=model_id,
                    lifecycle_status=status,
                    deprecation_date=deprecation_date,
                    sunset_date=sunset_date,
                )
        elif "deprecation history" in heading_lower and len(norm_headers) >= 3:
            if (
                "deprecated model" in norm_headers[1]
                and "replacement" in norm_headers[2]
            ):
                matched_headers.append(table.headers)
                for row in table.rows:
                    if len(row) < 3:
                        continue
                    dep_ids = extract_backtick_ids(row[1])
                    repl_ids = extract_backtick_ids(row[2])
                    if not dep_ids or not repl_ids:
                        continue
                    replacements.setdefault(dep_ids[0], repl_ids[0])

    for model_id, repl_id in replacements.items():
        if model_id in entries:
            entries[model_id].replacement_model_id = repl_id

    checksum = schema_checksum_from_headers(matched_headers)
    return entries, checksum


def parse_anthropic_pricing_md(
    markdown: str,
) -> tuple[dict[str, AnthropicPricingInfo], str]:
    tables = parse_markdown_tables(markdown)
    pricing_by_slug: dict[str, AnthropicPricingInfo] = {}
    matched_headers: list[list[str]] = []

    for table in tables:
        norm_headers = [normalize_table_header(h) for h in table.headers]
        if not norm_headers or norm_headers[0] != "model":
            continue
        heading_lower = table.heading.lower()
        sub_lower = table.subheading.lower()

        if "model pricing" in heading_lower and len(norm_headers) >= 6:
            matched_headers.append(table.headers)
            for row in table.rows:
                if len(row) < 6:
                    continue
                slug, over_threshold = anthropic_display_name_to_slug(row[0])
                if not slug or not slug.startswith("claude-"):
                    continue
                prompt = parse_usd_per_million(row[1])
                cache_write = parse_usd_per_million(row[2])
                cache_write_1h = parse_usd_per_million(row[3])
                cache_read = parse_usd_per_million(row[4])
                completion = parse_usd_per_million(row[5])
                existing = pricing_by_slug.setdefault(
                    slug, AnthropicPricingInfo(slug=slug)
                )
                if over_threshold is not None:
                    existing.long_context_tiers.append(
                        CanonicalLongContextTier(
                            min_prompt_tokens=over_threshold,
                            prompt=prompt,
                            completion=completion,
                            cache_read=cache_read,
                            cache_write=cache_write,
                        ),
                    )
                else:
                    existing.prompt = prompt or existing.prompt
                    existing.completion = completion or existing.completion
                    existing.cache_read = cache_read or existing.cache_read
                    existing.cache_write = cache_write or existing.cache_write
                    existing.cache_write_1h = cache_write_1h or existing.cache_write_1h

        elif "batch processing" in sub_lower and len(norm_headers) >= 3:
            matched_headers.append(table.headers)
            for row in table.rows:
                if len(row) < 3:
                    continue
                slug, over_threshold = anthropic_display_name_to_slug(row[0])
                if not slug or not slug.startswith("claude-") or over_threshold:
                    continue
                existing = pricing_by_slug.setdefault(
                    slug, AnthropicPricingInfo(slug=slug)
                )
                batch_prompt = parse_usd_per_million(row[1])
                batch_completion = parse_usd_per_million(row[2])
                existing.batch_prompt = batch_prompt or existing.batch_prompt
                existing.batch_completion = (
                    batch_completion or existing.batch_completion
                )

    checksum = schema_checksum_from_headers(matched_headers)
    return pricing_by_slug, checksum


def merge_anthropic_records(
    *,
    api_models: list[AnthropicApiModel],
    deprecations: dict[str, AnthropicDeprecationInfo],
    pricing: dict[str, AnthropicPricingInfo],
    fetched_at: datetime,
) -> list[CanonicalModelRecord]:
    api_by_id = {item.model_id: item for item in api_models}
    all_ids = sorted(set(api_by_id) | set(deprecations))
    represented_families = {anthropic_family_key(mid) for mid in all_ids}
    # Add pricing-only families only if no concrete model ID represents them.
    for slug in sorted(pricing):
        if slug not in represented_families:
            all_ids.append(slug)

    records: list[CanonicalModelRecord] = []
    for model_id in sorted(set(all_ids)):
        family = anthropic_family_key(model_id)
        api_item = api_by_id.get(model_id)
        dep = deprecations.get(model_id)
        price = pricing.get(family) or pricing.get(model_id)

        source_kind: SourceKind = (
            "public_api" if api_item is not None else "official_docs_page"
        )
        if api_item is not None:
            source_url = ANTHROPIC_MODELS_API_URL
        elif dep is not None:
            source_url = ANTHROPIC_DEPRECATIONS_URL
        else:
            source_url = ANTHROPIC_PRICING_URL

        pricing_obj = (
            CanonicalPricing(
                prompt=price.prompt,
                completion=price.completion,
                cache_read=price.cache_read,
                cache_write=price.cache_write,
                cache_write_1h=price.cache_write_1h,
                batch_prompt=price.batch_prompt,
                batch_completion=price.batch_completion,
                long_context_tiers=list(price.long_context_tiers),
            )
            if price is not None
            else CanonicalPricing()
        )
        lifecycle_status: LifecycleStatus = (
            api_item.lifecycle_status
            if api_item is not None and api_item.lifecycle_status is not None
            else (dep.lifecycle_status if dep is not None else "active")
        )
        deprecation_date = (
            api_item.deprecation_date
            if api_item is not None and api_item.deprecation_date is not None
            else (dep.deprecation_date if dep is not None else None)
        )
        sunset_date = (
            api_item.sunset_date
            if api_item is not None and api_item.sunset_date is not None
            else (dep.sunset_date if dep is not None else None)
        )
        records.append(
            CanonicalModelRecord(
                provider="anthropic",
                model_id=model_id,
                family_key=family,
                display_name=api_item.display_name if api_item is not None else None,
                pricing=pricing_obj,
                capabilities=CanonicalCapabilities(
                    structured_outputs=(
                        api_item.structured_outputs if api_item is not None else None
                    ),
                    vision=api_item.vision if api_item is not None else None,
                    reasoning=api_item.reasoning if api_item is not None else None,
                    context_length=(
                        api_item.context_length if api_item is not None else None
                    ),
                    max_output_tokens=(
                        api_item.max_output_tokens if api_item is not None else None
                    ),
                ),
                lifecycle_status=lifecycle_status,
                deprecation_date=deprecation_date,
                sunset_date=sunset_date,
                replacement_model_id=(
                    dep.replacement_model_id if dep is not None else None
                ),
                source_url=source_url,
                source_kind=source_kind,
                fetched_at=fetched_at,
            ),
        )
    return records


class AnthropicAdapter:
    name: ProviderName = "anthropic"
    tier = 1
    parser_version = ANTHROPIC_PARSER_VERSION

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        api_key: str | None = None,
        now: datetime | None = None,
    ) -> ProviderFetchResult:
        fetched_at = now or datetime.now(UTC)
        resolved_key = (
            api_key if api_key is not None else os.environ.get("ANTHROPIC_API_KEY")
        )
        headers = {"User-Agent": USER_AGENT}
        errors: list[str] = []
        skipped: list[str] = []
        source_kinds: list[SourceKind] = []
        docs: list[ProviderDocsMeta] = []
        api_models: list[AnthropicApiModel] = []
        deprecations: dict[str, AnthropicDeprecationInfo] = {}
        pricing: dict[str, AnthropicPricingInfo] = {}
        checksum_parts: list[str] = []

        if resolved_key:
            try:
                api_by_id: dict[str, AnthropicApiModel] = {}
                after_id: str | None = None
                for _ in range(10):
                    params: list[tuple[str, str | int | float | bool | None]] = [
                        ("lifecycle[]", "active"),
                        ("lifecycle[]", "deprecated"),
                        ("lifecycle[]", "retired"),
                        ("limit", "100"),
                    ]
                    if after_id is not None:
                        params.append(("after_id", after_id))
                    resp = await client.get(
                        ANTHROPIC_MODELS_API_URL,
                        params=params,
                        headers={
                            **headers,
                            "x-api-key": resolved_key,
                            "anthropic-version": ANTHROPIC_API_VERSION,
                        },
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    if not isinstance(payload, dict):
                        errors.append("anthropic_api: unexpected non-object response")
                        break
                    for parsed_model in parse_anthropic_models_api(payload):
                        api_by_id[parsed_model.model_id] = parsed_model
                    if not payload.get("has_more"):
                        break
                    last_id = payload.get("last_id")
                    if not isinstance(last_id, str) or not last_id:
                        break
                    after_id = last_id
                api_models = [api_by_id[k] for k in sorted(api_by_id)]
                source_kinds.append("public_api")
            except Exception as exc:
                errors.append(f"anthropic_api: {exc}")
        else:
            skipped.append("anthropic_api: ANTHROPIC_API_KEY not set")

        try:
            dep_resp = await client.get(ANTHROPIC_DEPRECATIONS_URL, headers=headers)
            dep_resp.raise_for_status()
            dep_text = dep_resp.text
            deprecations, dep_checksum = parse_anthropic_deprecations_md(dep_text)
            docs.append(
                ProviderDocsMeta(
                    url=ANTHROPIC_DEPRECATIONS_URL,
                    content_sha256=content_sha256(dep_text),
                    schema_checksum=dep_checksum,
                    parser_version=self.parser_version,
                ),
            )
            checksum_parts.append(f"dep={dep_checksum}")
            if "official_docs_page" not in source_kinds:
                source_kinds.append("official_docs_page")
        except Exception as exc:
            errors.append(f"anthropic_deprecations: {exc}")

        try:
            price_resp = await client.get(ANTHROPIC_PRICING_URL, headers=headers)
            price_resp.raise_for_status()
            price_text = price_resp.text
            pricing, price_checksum = parse_anthropic_pricing_md(price_text)
            docs.append(
                ProviderDocsMeta(
                    url=ANTHROPIC_PRICING_URL,
                    content_sha256=content_sha256(price_text),
                    schema_checksum=price_checksum,
                    parser_version=self.parser_version,
                ),
            )
            checksum_parts.append(f"price={price_checksum}")
            if "official_docs_page" not in source_kinds:
                source_kinds.append("official_docs_page")
        except Exception as exc:
            errors.append(f"anthropic_pricing: {exc}")

        records = merge_anthropic_records(
            api_models=api_models,
            deprecations=deprecations,
            pricing=pricing,
            fetched_at=fetched_at,
        )
        return ProviderFetchResult(
            provider="anthropic",
            parser_version=self.parser_version,
            fetched_at=fetched_at,
            records=records,
            docs=docs,
            errors=errors,
            skipped_sources=skipped,
            source_kinds=source_kinds,
            schema_checksum=";".join(sorted(checksum_parts)),
        )
