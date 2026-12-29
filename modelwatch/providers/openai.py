"""OpenAI Tier 1 provider adapter (public models API + official Markdown docs)."""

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

OPENAI_MODELS_API_URL = "https://api.openai.com/v1/models"
OPENAI_DEPRECATIONS_URL = "https://developers.openai.com/api/docs/deprecations.md"
OPENAI_PRICING_URL = "https://developers.openai.com/api/docs/pricing.md"
OPENAI_PARSER_VERSION = "openai-md-v1"

_DATE_SUFFIX_RE = re.compile(r"-\d{4}-\d{2}-\d{2}$")
_MODEL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$", re.IGNORECASE)
_CONTEXT_NOTE_RE = re.compile(
    r"\s*\(\s*<\s*(\d+(?:\.\d+)?)\s*(k|m)\s+context\s+length\s*\)\s*$",
    re.IGNORECASE,
)


def openai_family_key(model_id: str) -> str:
    return _DATE_SUFFIX_RE.sub("", model_id.strip().lower())


def _clean_pricing_model_cell(raw: str) -> tuple[str, int | None]:
    cleaned = strip_markdown_links(raw).replace("`", "").strip()
    threshold: int | None = None
    match = _CONTEXT_NOTE_RE.search(cleaned)
    if match is not None:
        num = float(match.group(1))
        unit = match.group(2).lower()
        threshold = int(num * (1_000 if unit == "k" else 1_000_000))
        cleaned = cleaned[: match.start()].strip()
    return cleaned.lower(), threshold


@dataclass
class OpenAIApiModel:
    model_id: str
    shutdown_date: str | None = None


@dataclass
class OpenAIDeprecationInfo:
    model_id: str
    lifecycle_status: LifecycleStatus
    deprecation_date: str | None = None
    sunset_date: str | None = None
    replacement_model_id: str | None = None


@dataclass
class OpenAIPricingInfo:
    model_id: str
    prompt: str | None = None
    completion: str | None = None
    cache_read: str | None = None
    cache_write: str | None = None
    cache_write_1h: str | None = None
    batch_prompt: str | None = None
    batch_completion: str | None = None
    long_context_tiers: list[CanonicalLongContextTier] = field(default_factory=list)


def parse_openai_models_api(
    payload: dict[str, object],
) -> list[OpenAIApiModel]:
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    models: dict[str, OpenAIApiModel] = {}
    for item in data:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        raw_shutdown = item.get("shutdown_date")
        shutdown_date = (
            parse_date_string(raw_shutdown) if isinstance(raw_shutdown, str) else None
        )
        clean_id = model_id.strip()
        models[clean_id] = OpenAIApiModel(
            model_id=clean_id,
            shutdown_date=shutdown_date,
        )
    return [models[key] for key in sorted(models)]


def parse_openai_deprecations_md(
    markdown: str,
) -> tuple[dict[str, OpenAIDeprecationInfo], str]:
    tables = parse_markdown_tables(markdown)
    entries: dict[str, OpenAIDeprecationInfo] = {}
    matched_headers: list[list[str]] = []

    for table in tables:
        norm_headers = [normalize_table_header(h) for h in table.headers]
        if not norm_headers or "shutdown date" not in norm_headers[0]:
            continue
        heading_lower = table.heading.lower()
        is_upcoming = "upcoming" in heading_lower
        is_past = "past" in heading_lower
        if not (is_upcoming or is_past):
            continue
        target_col = norm_headers[1] if len(norm_headers) > 1 else ""
        if "model" not in target_col:
            continue
        matched_headers.append(table.headers)

        header_idx = {name: idx for idx, name in enumerate(norm_headers)}
        notice_idx = header_idx.get("notice date")
        repl_idx = header_idx.get("recommended replacement")
        if repl_idx is None:
            repl_idx = header_idx.get("listed replacement")

        for row in table.rows:
            if len(row) < 2:
                continue
            model_ids = [
                mid for mid in extract_backtick_ids(row[1]) if _MODEL_ID_RE.match(mid)
            ]
            if not model_ids:
                continue
            sunset_date = parse_date_string(row[0])
            notice_date = (
                parse_date_string(row[notice_idx])
                if notice_idx is not None and notice_idx < len(row)
                else None
            )
            replacement: str | None = None
            if repl_idx is not None and repl_idx < len(row):
                repl_ids = extract_backtick_ids(row[repl_idx])
                replacement = repl_ids[0] if repl_ids else None

            if is_past:
                status: LifecycleStatus = "delisted"
            elif sunset_date is not None:
                status = "sunset_scheduled"
            else:
                status = "deprecated"

            for model_id in model_ids:
                key = model_id.strip()
                if key in entries and is_past:
                    # Upcoming table wins over past table if an ID ever appears in both.
                    continue
                entries[key] = OpenAIDeprecationInfo(
                    model_id=key,
                    lifecycle_status=status,
                    deprecation_date=notice_date,
                    sunset_date=sunset_date,
                    replacement_model_id=replacement,
                )

    checksum = schema_checksum_from_headers(matched_headers)
    return entries, checksum


def _apply_standard_row(
    pricing_by_id: dict[str, OpenAIPricingInfo],
    norm_headers: list[str],
    row: list[str],
) -> None:
    if len(row) < 3:
        return
    model_id, threshold = _clean_pricing_model_cell(row[0])
    if not model_id or " " in model_id:
        return
    prompt = parse_usd_per_million(row[1])
    completion = parse_usd_per_million(row[2])
    cache_read = parse_usd_per_million(row[3]) if len(row) > 3 else None

    cache_write: str | None = None
    cache_write_1h: str | None = None
    tiers: list[CanonicalLongContextTier] = []

    if len(norm_headers) >= 8 and "long context input" in norm_headers[6]:
        cache_write = parse_usd_per_million(row[4]) if len(row) > 4 else None
        cache_write_1h = parse_usd_per_million(row[5]) if len(row) > 5 else None
        lc_prompt = parse_usd_per_million(row[6]) if len(row) > 6 else None
        lc_completion = parse_usd_per_million(row[7]) if len(row) > 7 else None
        lc_cache_read = parse_usd_per_million(row[8]) if len(row) > 8 else None
        lc_cache_write = parse_usd_per_million(row[9]) if len(row) > 9 else None
        if any(
            val is not None
            for val in (lc_prompt, lc_completion, lc_cache_read, lc_cache_write)
        ):
            tiers.append(
                CanonicalLongContextTier(
                    min_prompt_tokens=threshold or 272_000,
                    prompt=lc_prompt,
                    completion=lc_completion,
                    cache_read=lc_cache_read,
                    cache_write=lc_cache_write,
                ),
            )

    existing = pricing_by_id.get(model_id)
    if existing is None:
        pricing_by_id[model_id] = OpenAIPricingInfo(
            model_id=model_id,
            prompt=prompt,
            completion=completion,
            cache_read=cache_read,
            cache_write=cache_write,
            cache_write_1h=cache_write_1h,
            long_context_tiers=tiers,
        )
    else:
        existing.prompt = prompt or existing.prompt
        existing.completion = completion or existing.completion
        existing.cache_read = cache_read or existing.cache_read
        existing.cache_write = cache_write or existing.cache_write
        existing.cache_write_1h = cache_write_1h or existing.cache_write_1h
        if tiers:
            existing.long_context_tiers = tiers


def _apply_batch_row(
    pricing_by_id: dict[str, OpenAIPricingInfo],
    row: list[str],
) -> None:
    if len(row) < 3:
        return
    model_id, _ = _clean_pricing_model_cell(row[0])
    if not model_id or " " in model_id:
        return
    batch_prompt = parse_usd_per_million(row[1])
    batch_completion = parse_usd_per_million(row[2])
    existing = pricing_by_id.get(model_id)
    if existing is None:
        pricing_by_id[model_id] = OpenAIPricingInfo(
            model_id=model_id,
            batch_prompt=batch_prompt,
            batch_completion=batch_completion,
        )
    else:
        existing.batch_prompt = batch_prompt or existing.batch_prompt
        existing.batch_completion = batch_completion or existing.batch_completion


def parse_openai_pricing_md(
    markdown: str,
) -> tuple[dict[str, OpenAIPricingInfo], str]:
    tables = parse_markdown_tables(markdown)
    pricing_by_id: dict[str, OpenAIPricingInfo] = {}
    matched_headers: list[list[str]] = []

    for table in tables:
        norm_headers = [normalize_table_header(h) for h in table.headers]
        if not norm_headers or norm_headers[0] != "model":
            continue
        sub_lower = table.subheading.lower()
        if "standard pricing data" in sub_lower:
            matched_headers.append(table.headers)
            for row in table.rows:
                _apply_standard_row(pricing_by_id, norm_headers, row)
        elif sub_lower == "batch":
            matched_headers.append(table.headers)
            for row in table.rows:
                _apply_batch_row(pricing_by_id, row)

    checksum = schema_checksum_from_headers(matched_headers)
    return pricing_by_id, checksum


def merge_openai_records(
    *,
    api_models: list[OpenAIApiModel],
    deprecations: dict[str, OpenAIDeprecationInfo],
    pricing: dict[str, OpenAIPricingInfo],
    fetched_at: datetime,
) -> list[CanonicalModelRecord]:
    today_iso = fetched_at.date().isoformat()
    api_by_id = {item.model_id: item for item in api_models}
    all_ids = sorted(set(api_by_id) | set(deprecations) | set(pricing))
    records: list[CanonicalModelRecord] = []

    for model_id in all_ids:
        family = openai_family_key(model_id)
        api_item = api_by_id.get(model_id)
        dep = deprecations.get(model_id)
        price = pricing.get(model_id) or pricing.get(family)

        source_kind: SourceKind = (
            "public_api" if api_item is not None else "official_docs_page"
        )
        if api_item is not None:
            source_url = OPENAI_MODELS_API_URL
        elif model_id in pricing:
            source_url = OPENAI_PRICING_URL
        else:
            source_url = OPENAI_DEPRECATIONS_URL

        sunset_date = (
            api_item.shutdown_date
            if api_item is not None and api_item.shutdown_date is not None
            else (dep.sunset_date if dep is not None else None)
        )
        if api_item is not None and api_item.shutdown_date is not None:
            lifecycle_status: LifecycleStatus = (
                "delisted" if api_item.shutdown_date < today_iso else "sunset_scheduled"
            )
        elif dep is not None:
            lifecycle_status = dep.lifecycle_status
        else:
            lifecycle_status = "active"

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
        records.append(
            CanonicalModelRecord(
                provider="openai",
                model_id=model_id,
                family_key=family,
                pricing=pricing_obj,
                capabilities=CanonicalCapabilities(),
                lifecycle_status=lifecycle_status,
                deprecation_date=dep.deprecation_date if dep is not None else None,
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


class OpenAIAdapter:
    name: ProviderName = "openai"
    tier = 1
    parser_version = OPENAI_PARSER_VERSION

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        api_key: str | None = None,
        now: datetime | None = None,
    ) -> ProviderFetchResult:
        fetched_at = now or datetime.now(UTC)
        resolved_key = (
            api_key if api_key is not None else os.environ.get("OPENAI_API_KEY")
        )
        headers = {"User-Agent": USER_AGENT}
        errors: list[str] = []
        skipped: list[str] = []
        source_kinds: list[SourceKind] = []
        docs: list[ProviderDocsMeta] = []
        api_models: list[OpenAIApiModel] = []
        deprecations: dict[str, OpenAIDeprecationInfo] = {}
        pricing: dict[str, OpenAIPricingInfo] = {}
        checksum_parts: list[str] = []

        if resolved_key:
            try:
                resp = await client.get(
                    OPENAI_MODELS_API_URL,
                    headers={**headers, "Authorization": f"Bearer {resolved_key}"},
                )
                resp.raise_for_status()
                payload = resp.json()
                if isinstance(payload, dict):
                    api_models = parse_openai_models_api(payload)
                    source_kinds.append("public_api")
                else:
                    errors.append("openai_api: unexpected non-object response")
            except Exception as exc:
                errors.append(f"openai_api: {exc}")
        else:
            skipped.append("openai_api: OPENAI_API_KEY not set")

        try:
            dep_resp = await client.get(OPENAI_DEPRECATIONS_URL, headers=headers)
            dep_resp.raise_for_status()
            dep_text = dep_resp.text
            deprecations, dep_checksum = parse_openai_deprecations_md(dep_text)
            docs.append(
                ProviderDocsMeta(
                    url=OPENAI_DEPRECATIONS_URL,
                    content_sha256=content_sha256(dep_text),
                    schema_checksum=dep_checksum,
                    parser_version=self.parser_version,
                ),
            )
            checksum_parts.append(f"dep={dep_checksum}")
            if "official_docs_page" not in source_kinds:
                source_kinds.append("official_docs_page")
        except Exception as exc:
            errors.append(f"openai_deprecations: {exc}")

        try:
            price_resp = await client.get(OPENAI_PRICING_URL, headers=headers)
            price_resp.raise_for_status()
            price_text = price_resp.text
            pricing, price_checksum = parse_openai_pricing_md(price_text)
            docs.append(
                ProviderDocsMeta(
                    url=OPENAI_PRICING_URL,
                    content_sha256=content_sha256(price_text),
                    schema_checksum=price_checksum,
                    parser_version=self.parser_version,
                ),
            )
            checksum_parts.append(f"price={price_checksum}")
            if "official_docs_page" not in source_kinds:
                source_kinds.append("official_docs_page")
        except Exception as exc:
            errors.append(f"openai_pricing: {exc}")

        records = merge_openai_records(
            api_models=api_models,
            deprecations=deprecations,
            pricing=pricing,
            fetched_at=fetched_at,
        )
        return ProviderFetchResult(
            provider="openai",
            parser_version=self.parser_version,
            fetched_at=fetched_at,
            records=records,
            docs=docs,
            errors=errors,
            skipped_sources=skipped,
            source_kinds=source_kinds,
            schema_checksum=";".join(sorted(checksum_parts)),
        )
