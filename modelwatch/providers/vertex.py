"""Google Vertex AI Tier 2 provider adapter (official Cloud docs + regional pricing)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

from modelwatch.providers.base import (
    USER_AGENT,
    ProviderFetchResult,
    content_sha256,
    normalize_table_header,
    parse_date_string,
    parse_html_tables,
    parse_usd_per_million,
    schema_checksum_from_headers,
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

VERTEX_VERSIONS_URL = (
    "https://docs.cloud.google.com/gemini/platform/models/model-versions"
)
VERTEX_PRICING_URL = "https://cloud.google.com/model-garden/pricing"
VERTEX_PARSER_VERSION = "vertex-html-v1"

_TAB_LABEL_RE = re.compile(
    r'role="tab"[^>]*\bid="([^"]+)"[^>]*track-metadata-eventdetail="([^"]+)"',
    re.IGNORECASE,
)
_TABPANEL_RE = re.compile(
    r'<div[^>]*role="tabpanel"[^>]*aria-labelledby="([^"]+)"[^>]*>(.*?)(?=<div[^>]*role="tabpanel"|\Z)',
    re.DOTALL | re.IGNORECASE,
)
_TABLE_RE = re.compile(r"<table\b[^>]*>.*?</table>", re.DOTALL | re.IGNORECASE)
_SLUG_RE = re.compile(r"[^a-z0-9.]+")
_VERSION_SUFFIX_RE = re.compile(r"-\d{3}$")


def vertex_model_slug(display_name: str) -> str:
    cleaned = re.sub(r"\s*\([^)]*\)", "", display_name).strip().lower()
    return _SLUG_RE.sub("-", cleaned).strip("-")


def vertex_family_key(model_id: str) -> str:
    return _VERSION_SUFFIX_RE.sub("", model_id.strip().lower())


def _normalize_region(raw: str) -> str:
    cleaned = re.sub(r"\s*\((?:batch|deferred)\)\s*$", "", raw.strip(), flags=re.I)
    cleaned = cleaned.strip().lower()
    if not cleaned or cleaned in {"-", "—", "all"}:
        return "global"
    return _SLUG_RE.sub("-", cleaned).strip("-") or "global"


@dataclass
class VertexLifecycleInfo:
    model_id: str
    lifecycle_status: LifecycleStatus
    sunset_date: str | None = None
    replacement_model_id: str | None = None


@dataclass
class VertexPricingInfo:
    model_id: str
    display_name: str
    region: str
    prompt: str | None = None
    completion: str | None = None
    cache_read: str | None = None
    cache_write: str | None = None
    batch_prompt: str | None = None
    batch_completion: str | None = None
    long_context_tiers: list[CanonicalLongContextTier] = field(default_factory=list)


def parse_vertex_versions_html(
    html: str,
    *,
    today_iso: str | None = None,
) -> tuple[dict[str, VertexLifecycleInfo], str]:
    """Parse Vertex AI model-versions HTML tables (active + retired)."""
    tables = parse_html_tables(html)
    entries: dict[str, VertexLifecycleInfo] = {}
    matched_headers: list[list[str]] = []

    for table in tables:
        if len(table) < 2:
            continue
        norm_headers = [normalize_table_header(h) for h in table[0]]
        if not norm_headers or norm_headers[0] != "model id":
            continue
        if "retirement date" not in norm_headers:
            continue
        matched_headers.append(table[0])
        header_idx = {name: idx for idx, name in enumerate(norm_headers)}
        retire_idx = header_idx["retirement date"]
        is_retired_table = "recommended upgrade" in norm_headers
        repl_idx = header_idx.get("replacement model id")
        if repl_idx is None:
            repl_idx = header_idx.get("recommended upgrade")

        for row in table[1:]:
            if len(row) <= retire_idx:
                continue
            model_id = row[0].strip().lower()
            if not model_id or " " in model_id:
                continue
            raw_retire = row[retire_idx].strip()
            # "October 13, 2027 or later" is a floor, not a confirmed sunset date.
            sunset_date = (
                None
                if "or later" in raw_retire.lower()
                else parse_date_string(raw_retire)
            )
            replacement: str | None = None
            if repl_idx is not None and repl_idx < len(row):
                candidate = row[repl_idx].strip()
                if candidate and " " not in candidate:
                    replacement = candidate.lower()

            if is_retired_table or (
                sunset_date is not None
                and today_iso is not None
                and sunset_date < today_iso
            ):
                status: LifecycleStatus = "delisted"
            elif sunset_date is not None:
                status = "sunset_scheduled"
            else:
                status = "active"
            entries[model_id] = VertexLifecycleInfo(
                model_id=model_id,
                lifecycle_status=status,
                sunset_date=sunset_date,
                replacement_model_id=replacement,
            )

    checksum = schema_checksum_from_headers(matched_headers)
    return entries, checksum


def _classify_pricing_tab(tab_label: str, norm_headers: list[str]) -> str | None:
    label_lower = tab_label.lower()
    joined_headers = " ".join(norm_headers)
    if "priority" in label_lower or "with priority" in joined_headers:
        return None
    if (
        "batch" in label_lower
        or "deferred" in label_lower
        or "flex/batch" in joined_headers
        or "with batch" in joined_headers
    ):
        return "batch"
    if "standard" in label_lower or (
        "<= 200k input tokens" in joined_headers and "with " not in joined_headers
    ):
        return "standard"
    return None


def _row_rate_kind(row_type: str) -> str | None:
    low = row_type.strip().lower()
    if "output" in low:
        return "output"
    if "input" in low and ("text" in low or low == "input"):
        return "input"
    return None


def parse_vertex_pricing_html(
    html: str,
) -> tuple[dict[tuple[str, str], VertexPricingInfo], str]:
    """Parse Vertex Model Garden pricing tabpanels preserving Standard vs Batch."""
    tab_labels = {
        match.group(1): match.group(2).strip() for match in _TAB_LABEL_RE.finditer(html)
    }
    pricing_by_key: dict[tuple[str, str], VertexPricingInfo] = {}
    matched_headers: list[list[str]] = []

    for panel_match in _TABPANEL_RE.finditer(html):
        tab_id = panel_match.group(1)
        tab_label = tab_labels.get(tab_id, "")
        panel_body = panel_match.group(2)

        for tmatch in _TABLE_RE.finditer(panel_body):
            tables = parse_html_tables(tmatch.group(0))
            if not tables or len(tables[0]) < 2:
                continue
            table = tables[0]
            headers = table[0]
            norm_headers = [normalize_table_header(h) for h in headers]
            if len(norm_headers) < 4 or norm_headers[:3] != ["model", "type", "region"]:
                continue
            tier_mode = _classify_pricing_tab(tab_label, norm_headers)
            if tier_mode is None:
                continue
            matched_headers.append(headers)

            has_lc_cols = any("> 200k" in h for h in norm_headers)
            cache_read_idx = next(
                (i for i, h in enumerate(norm_headers) if "cache read" in h),
                None,
            )
            cache_write_idx = next(
                (i for i, h in enumerate(norm_headers) if "cache write" in h),
                None,
            )
            if cache_read_idx is None:
                cache_read_idx = next(
                    (i for i, h in enumerate(norm_headers) if "<= 200k cached" in h),
                    None,
                )

            current_model_name = ""
            for row in table[1:]:
                if len(row) < 4:
                    continue
                if row[0].strip():
                    current_model_name = row[0].strip()
                if not current_model_name:
                    continue
                rate_kind = _row_rate_kind(row[1])
                if rate_kind is None:
                    continue
                region = _normalize_region(row[2])
                model_slug = vertex_model_slug(current_model_name)
                if not model_slug:
                    continue
                base_rate = parse_usd_per_million(row[3])
                if base_rate is None:
                    continue

                key = (region, model_slug)
                info = pricing_by_key.get(key)
                if info is None:
                    info = VertexPricingInfo(
                        model_id=model_slug,
                        display_name=current_model_name,
                        region=region,
                    )
                    pricing_by_key[key] = info

                if tier_mode == "batch":
                    if rate_kind == "input":
                        info.batch_prompt = base_rate
                    elif rate_kind == "output":
                        info.batch_completion = base_rate
                    continue

                if rate_kind == "input":
                    info.prompt = base_rate
                    if cache_read_idx is not None and cache_read_idx < len(row):
                        info.cache_read = parse_usd_per_million(
                            row[cache_read_idx]
                        ) or (info.cache_read)
                    if cache_write_idx is not None and cache_write_idx < len(row):
                        info.cache_write = (
                            parse_usd_per_million(row[cache_write_idx])
                            or info.cache_write
                        )
                elif rate_kind == "output":
                    info.completion = base_rate

                if has_lc_cols and len(row) > 4:
                    lc_rate = parse_usd_per_million(row[4])
                    if lc_rate is not None:
                        existing_tier = (
                            info.long_context_tiers[0]
                            if info.long_context_tiers
                            else CanonicalLongContextTier(min_prompt_tokens=200_000)
                        )
                        updated = (
                            existing_tier.model_copy(update={"prompt": lc_rate})
                            if rate_kind == "input"
                            else existing_tier.model_copy(
                                update={"completion": lc_rate}
                            )
                        )
                        info.long_context_tiers = [updated]

    checksum = schema_checksum_from_headers(matched_headers)
    return pricing_by_key, checksum


def merge_vertex_records(
    *,
    versions: dict[str, VertexLifecycleInfo],
    pricing: dict[tuple[str, str], VertexPricingInfo],
    fetched_at: datetime,
) -> list[CanonicalModelRecord]:
    records: list[CanonicalModelRecord] = []
    priced_ids: set[str] = set()

    for key in sorted(pricing):
        region, model_id = key
        price = pricing[key]
        priced_ids.add(model_id)
        dep = versions.get(model_id) or versions.get(vertex_family_key(model_id))
        records.append(
            CanonicalModelRecord(
                provider="vertex",
                model_id=model_id,
                family_key=vertex_family_key(model_id),
                display_name=price.display_name,
                region=region,
                pricing=CanonicalPricing(
                    prompt=price.prompt,
                    completion=price.completion,
                    cache_read=price.cache_read,
                    cache_write=price.cache_write,
                    batch_prompt=price.batch_prompt,
                    batch_completion=price.batch_completion,
                    long_context_tiers=list(price.long_context_tiers),
                ),
                capabilities=CanonicalCapabilities(),
                lifecycle_status=dep.lifecycle_status if dep is not None else "active",
                sunset_date=dep.sunset_date if dep is not None else None,
                replacement_model_id=(
                    dep.replacement_model_id if dep is not None else None
                ),
                source_url=VERTEX_PRICING_URL,
                source_kind="official_docs_page",
                fetched_at=fetched_at,
            ),
        )

    for model_id in sorted(set(versions) - priced_ids):
        dep = versions[model_id]
        records.append(
            CanonicalModelRecord(
                provider="vertex",
                model_id=model_id,
                family_key=vertex_family_key(model_id),
                region="global",
                pricing=CanonicalPricing(),
                capabilities=CanonicalCapabilities(),
                lifecycle_status=dep.lifecycle_status,
                sunset_date=dep.sunset_date,
                replacement_model_id=dep.replacement_model_id,
                source_url=VERTEX_VERSIONS_URL,
                source_kind="official_docs_page",
                fetched_at=fetched_at,
            ),
        )
    return sorted(records, key=lambda r: r.canonical_key())


class VertexAdapter:
    name: ProviderName = "vertex"
    tier = 2
    parser_version = VERTEX_PARSER_VERSION

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        api_key: str | None = None,
        now: datetime | None = None,
    ) -> ProviderFetchResult:
        del api_key
        fetched_at = now or datetime.now(UTC)
        today_iso = fetched_at.date().isoformat()
        headers = {"User-Agent": USER_AGENT}
        errors: list[str] = []
        docs: list[ProviderDocsMeta] = []
        versions: dict[str, VertexLifecycleInfo] = {}
        pricing: dict[tuple[str, str], VertexPricingInfo] = {}
        checksum_parts: list[str] = []

        try:
            ver_resp = await client.get(VERTEX_VERSIONS_URL, headers=headers)
            ver_resp.raise_for_status()
            ver_text = ver_resp.text
            versions, ver_checksum = parse_vertex_versions_html(
                ver_text,
                today_iso=today_iso,
            )
            docs.append(
                ProviderDocsMeta(
                    url=VERTEX_VERSIONS_URL,
                    content_sha256=content_sha256(ver_text),
                    schema_checksum=ver_checksum,
                    parser_version=self.parser_version,
                ),
            )
            checksum_parts.append(f"versions={ver_checksum}")
        except Exception as exc:
            errors.append(f"vertex_versions: {exc}")

        try:
            price_resp = await client.get(VERTEX_PRICING_URL, headers=headers)
            price_resp.raise_for_status()
            price_text = price_resp.text
            pricing, price_checksum = parse_vertex_pricing_html(price_text)
            docs.append(
                ProviderDocsMeta(
                    url=VERTEX_PRICING_URL,
                    content_sha256=content_sha256(price_text),
                    schema_checksum=price_checksum,
                    parser_version=self.parser_version,
                ),
            )
            checksum_parts.append(f"pricing={price_checksum}")
        except Exception as exc:
            errors.append(f"vertex_pricing: {exc}")

        records = merge_vertex_records(
            versions=versions,
            pricing=pricing,
            fetched_at=fetched_at,
        )
        source_kinds: list[SourceKind] = ["official_docs_page"] if docs else []
        return ProviderFetchResult(
            provider="vertex",
            parser_version=self.parser_version,
            fetched_at=fetched_at,
            records=records,
            docs=docs,
            errors=errors,
            source_kinds=source_kinds,
            schema_checksum=";".join(sorted(checksum_parts)),
        )
