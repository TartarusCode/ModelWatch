"""Fireworks AI Tier 3 provider adapter (optional API + official Markdown docs)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from modelwatch.providers.base import (
    USER_AGENT,
    ProviderFetchResult,
    content_sha256,
    normalize_table_header,
    parse_markdown_tables,
    parse_usd_per_million,
    schema_checksum_from_headers,
)
from modelwatch.providers.schemas import (
    CanonicalCapabilities,
    CanonicalModelRecord,
    CanonicalPricing,
    ProviderDocsMeta,
    ProviderName,
    SourceKind,
)

FIREWORKS_MODELS_API_URL = "https://api.fireworks.ai/inference/v1/models"
FIREWORKS_PRICING_MD_URL = "https://docs.fireworks.ai/serverless/pricing.md"
FIREWORKS_PARSER_VERSION = "fireworks-md-v1"

_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_FW_SLUG_RE = re.compile(r"/models/([a-z0-9._-]+/[a-z0-9._-]+)", re.IGNORECASE)
_SKIP_LABEL_MARKERS = ("ultra-fast", "ultrafast", " flex", " fast", "spot")


def fireworks_family_key(model_id: str) -> str:
    cleaned = model_id.strip().lower()
    if cleaned.startswith("accounts/fireworks/models/"):
        return cleaned[len("accounts/fireworks/models/") :]
    if "/" in cleaned:
        return cleaned.split("/", 1)[1]
    return cleaned


@dataclass
class FireworksApiModel:
    model_id: str
    display_name: str | None = None
    context_length: int | None = None


@dataclass
class FireworksPricingEntry:
    model_id: str
    display_name: str
    region: str | None = None
    prompt: str | None = None
    cache_read: str | None = None
    completion: str | None = None


def _parse_triple_prices(cell: str) -> tuple[str | None, str | None, str | None]:
    parts = [part.strip() for part in cell.split("/")]
    if len(parts) == 3:
        return (
            parse_usd_per_million(parts[0]),
            parse_usd_per_million(parts[1]),
            parse_usd_per_million(parts[2]),
        )
    if len(parts) == 2:
        return (
            parse_usd_per_million(parts[0]),
            None,
            parse_usd_per_million(parts[1]),
        )
    return parse_usd_per_million(cell), None, None


def parse_fireworks_models_api(
    payload: dict[str, object],
) -> list[FireworksApiModel]:
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    models: dict[str, FireworksApiModel] = {}
    for item in data:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        mid = model_id.strip()
        ctx = item.get("context_length")
        models[mid] = FireworksApiModel(
            model_id=mid,
            context_length=int(ctx) if isinstance(ctx, int) and ctx > 0 else None,
        )
    return [models[k] for k in sorted(models)]


def parse_fireworks_pricing_md(
    markdown: str,
) -> tuple[dict[tuple[str | None, str], FireworksPricingEntry], str]:
    entries: dict[tuple[str | None, str], FireworksPricingEntry] = {}
    matched_headers: list[list[str]] = []

    for table in parse_markdown_tables(markdown):
        if not table.rows:
            continue
        headers = table.headers
        norm = [normalize_table_header(h) for h in headers]
        if not norm or norm[0] != "model" or "standard" not in norm:
            continue
        matched_headers.append(headers)
        std_idx = norm.index("standard")

        for row in table.rows:
            if len(row) <= std_idx:
                continue
            model_cell = row[0].strip()
            link_match = _LINK_RE.search(model_cell)
            if link_match is None:
                continue
            label = link_match.group(1).strip()
            url = link_match.group(2).strip()
            label_low = f" {label.lower()}"
            if any(marker in label_low for marker in _SKIP_LABEL_MARKERS):
                continue
            slug_match = _FW_SLUG_RE.search(url)
            if slug_match is None:
                continue
            model_id = f"accounts/fireworks/models/{slug_match.group(1).split('/')[-1]}"
            region: str | None = "us" if "(us)" in label.lower() else None
            prompt, cache_read, completion = _parse_triple_prices(row[std_idx])
            if prompt is None and completion is None:
                continue
            key = (region, model_id)
            if key not in entries:
                entries[key] = FireworksPricingEntry(
                    model_id=model_id,
                    display_name=label,
                    region=region,
                    prompt=prompt,
                    cache_read=cache_read,
                    completion=completion,
                )

    checksum = schema_checksum_from_headers(matched_headers)
    return entries, checksum


def merge_fireworks_records(
    *,
    api_models: list[FireworksApiModel],
    pricing: dict[tuple[str | None, str], FireworksPricingEntry],
    fetched_at: datetime,
) -> list[CanonicalModelRecord]:
    api_by_id = {item.model_id: item for item in api_models}
    records: list[CanonicalModelRecord] = []
    priced_ids: set[str] = set()

    for key in sorted(pricing, key=lambda k: (k[0] or "", k[1])):
        entry = pricing[key]
        priced_ids.add(entry.model_id)
        api_item = api_by_id.get(entry.model_id)
        records.append(
            CanonicalModelRecord(
                provider="fireworks",
                model_id=entry.model_id,
                family_key=fireworks_family_key(entry.model_id),
                display_name=entry.display_name,
                region=entry.region,
                pricing=CanonicalPricing(
                    prompt=entry.prompt,
                    cache_read=entry.cache_read,
                    completion=entry.completion,
                ),
                capabilities=CanonicalCapabilities(
                    context_length=(
                        api_item.context_length if api_item is not None else None
                    ),
                ),
                lifecycle_status="active",
                source_url=(
                    FIREWORKS_MODELS_API_URL
                    if api_item is not None
                    else FIREWORKS_PRICING_MD_URL
                ),
                source_kind=(
                    "public_api" if api_item is not None else "official_docs_page"
                ),
                fetched_at=fetched_at,
            ),
        )

    for model_id in sorted(api_by_id):
        if model_id in priced_ids:
            continue
        api_item = api_by_id[model_id]
        records.append(
            CanonicalModelRecord(
                provider="fireworks",
                model_id=model_id,
                family_key=fireworks_family_key(model_id),
                display_name=api_item.display_name,
                pricing=CanonicalPricing(),
                capabilities=CanonicalCapabilities(
                    context_length=api_item.context_length,
                ),
                lifecycle_status="active",
                source_url=FIREWORKS_MODELS_API_URL,
                source_kind="public_api",
                fetched_at=fetched_at,
            ),
        )
    return sorted(records, key=lambda r: r.canonical_key())


class FireworksAdapter:
    name: ProviderName = "fireworks"
    tier = 3
    parser_version = FIREWORKS_PARSER_VERSION

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        api_key: str | None = None,
        now: datetime | None = None,
    ) -> ProviderFetchResult:
        fetched_at = now or datetime.now(UTC)
        resolved_key = (
            api_key if api_key is not None else os.environ.get("FIREWORKS_API_KEY")
        )
        headers = {"User-Agent": USER_AGENT}
        errors: list[str] = []
        skipped: list[str] = []
        source_kinds: list[SourceKind] = []
        docs: list[ProviderDocsMeta] = []
        api_models: list[FireworksApiModel] = []
        pricing: dict[tuple[str | None, str], FireworksPricingEntry] = {}
        checksum_parts: list[str] = []

        if resolved_key:
            try:
                resp = await client.get(
                    FIREWORKS_MODELS_API_URL,
                    headers={**headers, "Authorization": f"Bearer {resolved_key}"},
                )
                resp.raise_for_status()
                payload = resp.json()
                if isinstance(payload, dict):
                    api_models = parse_fireworks_models_api(payload)
                    source_kinds.append("public_api")
                else:
                    errors.append("fireworks_api: unexpected non-object response")
            except Exception as exc:
                errors.append(f"fireworks_api: {exc}")
        else:
            skipped.append("fireworks_api: FIREWORKS_API_KEY not set")

        try:
            price_resp = await client.get(FIREWORKS_PRICING_MD_URL, headers=headers)
            price_resp.raise_for_status()
            price_text = price_resp.text
            pricing, price_cs = parse_fireworks_pricing_md(price_text)
            docs.append(
                ProviderDocsMeta(
                    url=FIREWORKS_PRICING_MD_URL,
                    content_sha256=content_sha256(price_text),
                    schema_checksum=price_cs,
                    parser_version=self.parser_version,
                ),
            )
            checksum_parts.append(f"pricing={price_cs}")
            if "official_docs_page" not in source_kinds:
                source_kinds.append("official_docs_page")
        except Exception as exc:
            errors.append(f"fireworks_pricing_md: {exc}")

        records = merge_fireworks_records(
            api_models=api_models,
            pricing=pricing,
            fetched_at=fetched_at,
        )
        return ProviderFetchResult(
            provider="fireworks",
            parser_version=self.parser_version,
            fetched_at=fetched_at,
            records=records,
            docs=docs,
            errors=errors,
            skipped_sources=skipped,
            source_kinds=source_kinds,
            schema_checksum=";".join(sorted(checksum_parts)),
        )
