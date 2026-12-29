"""Google Vertex AI Tier 2 provider adapter (official Cloud docs + regional pricing)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

import httpx

from modelwatch.providers.base import (
    USER_AGENT,
    ProviderFetchResult,
    content_sha256,
    format_decimal_6,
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
CLOUD_BILLING_SERVICES_URL = "https://cloudbilling.googleapis.com/v1/services"
VERTEX_BILLING_SERVICE_NAME = "services/C7E2-9256-1C43"
VERTEX_PARSER_VERSION = "vertex-html-v1"
_CLOUD_BILLING_MAX_PAGES = 10
_GCP_GEMINI_DESC_RE = re.compile(
    r"^(?P<model>Gemini\s+.+?)"
    r"(?:\s+(?P<scope>Global|Regional))?"
    r"\s+(?P<modality>Text|Image|Video|Audio)"
    r"\s+(?P<kind>Input\s+Caching|Input|Output)"
    r"(?:\s+(?P<qualifier>Priority|Flex|Batch|Off-Peak|Long\s+Context))?"
    r"(?:\s*-\s*(?P<suffix>.+))?$",
    re.IGNORECASE,
)
_GCP_CLAUDE_DESC_RE = re.compile(
    r"^(?P<model>Claude\s+[^—]+?)\s*—\s*(?P<metric>[^—]+?)"
    r"\s*—\s*(?P<scope>global|us|eu|regional)\b"
    r"(?:\s*—\s*(?P<tail>.+))?$",
    re.IGNORECASE,
)
_GCP_CTX_RANGE_RE = re.compile(r"from\s+([\d,]+)\s+to\s+([\d,]+)", re.IGNORECASE)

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


def find_vertex_billing_service_name(payload: dict[str, object]) -> str | None:
    """Return the Cloud Billing ``services/<id>`` resource name for Vertex AI."""
    services = payload.get("services")
    if not isinstance(services, list):
        return None
    for service in services:
        if not isinstance(service, dict):
            continue
        display_name = service.get("displayName")
        name = service.get("name")
        if (
            isinstance(display_name, str)
            and isinstance(name, str)
            and display_name.strip().lower() == "vertex ai"
        ):
            return name
    return None


def _money_to_decimal(money: object) -> Decimal | None:
    if not isinstance(money, dict):
        return None
    units_raw = money.get("units", "0")
    nanos_raw = money.get("nanos", 0)
    try:
        units = Decimal(str(units_raw))
        nanos = Decimal(str(nanos_raw)) / Decimal("1000000000")
    except Exception:
        return None
    total = units + nanos
    if not total.is_finite() or total <= 0:
        return None
    return total


def _scale_billing_rate_to_1m(price: Decimal, usage_desc: str) -> str | None:
    low = usage_desc.lower()
    if "hour" in low or "second" in low or "minute" in low or "byte" in low:
        return None
    if "million" in low or "1m" in low or "1000000" in low.replace(",", ""):
        return format_decimal_6(price)
    if "thousand" in low or "1k" in low or "1000" in low.replace(",", ""):
        return format_decimal_6(price * Decimal("1000"))
    if "count" in low or "token" in low:
        return format_decimal_6(price * Decimal("1000000"))
    return None


def extract_sku_rate_1m(sku: dict[str, object]) -> str | None:
    pricing_info = sku.get("pricingInfo")
    if not isinstance(pricing_info, list) or not pricing_info:
        return None
    first_info = pricing_info[0]
    if not isinstance(first_info, dict):
        return None
    expr = first_info.get("pricingExpression")
    if not isinstance(expr, dict):
        return None
    tiered = expr.get("tieredRates")
    if not isinstance(tiered, list) or not tiered:
        return None
    # Use the first positive tier rate (tieredRates[0] can be $0 free tier).
    unit_price: Decimal | None = None
    for rate_entry in tiered:
        if isinstance(rate_entry, dict):
            candidate = _money_to_decimal(rate_entry.get("unitPrice"))
            if candidate is not None:
                unit_price = candidate
                break
    if unit_price is None:
        return None
    usage_desc = str(expr.get("usageUnitDescription") or expr.get("usageUnit") or "")
    return _scale_billing_rate_to_1m(unit_price, usage_desc)


_extract_sku_rate_1m = extract_sku_rate_1m


def _set_vertex_slot(
    info: VertexPricingInfo,
    *,
    slot: str,
    rate: str,
    long_threshold: int | None = None,
) -> None:
    if long_threshold is not None and slot in {"prompt", "completion"}:
        for idx, tier in enumerate(info.long_context_tiers):
            if tier.min_prompt_tokens == long_threshold:
                if slot == "prompt" and tier.prompt is None:
                    info.long_context_tiers[idx] = tier.model_copy(
                        update={"prompt": rate}
                    )
                elif slot == "completion" and tier.completion is None:
                    info.long_context_tiers[idx] = tier.model_copy(
                        update={"completion": rate}
                    )
                return
        info.long_context_tiers.append(
            CanonicalLongContextTier(
                min_prompt_tokens=long_threshold,
                prompt=rate if slot == "prompt" else None,
                completion=rate if slot == "completion" else None,
            )
        )
        return
    if slot == "cache_read" and info.cache_read is None:
        info.cache_read = rate
    elif slot == "cache_write" and info.cache_write is None:
        info.cache_write = rate
    elif slot == "prompt" and info.prompt is None:
        info.prompt = rate
    elif slot == "completion" and info.completion is None:
        info.completion = rate
    elif slot == "batch_prompt" and info.batch_prompt is None:
        info.batch_prompt = rate
    elif slot == "batch_completion" and info.batch_completion is None:
        info.batch_completion = rate


def parse_vertex_billing_skus(
    skus: list[dict[str, object]],
    *,
    target: dict[tuple[str, str], VertexPricingInfo] | None = None,
) -> dict[tuple[str, str], VertexPricingInfo]:
    """Parse Cloud Billing Catalog ``Sku`` records into ``VertexPricingInfo``."""
    pricing_by_key = target if target is not None else {}
    for sku in skus:
        category = sku.get("category")
        if not isinstance(category, dict):
            continue
        usage_type = str(category.get("usageType", "")).lower()
        if usage_type and usage_type not in {"ondemand", "on_demand"}:
            continue
        raw_desc = sku.get("description")
        if not isinstance(raw_desc, str) or not raw_desc.strip():
            continue
        desc = raw_desc.strip()
        desc_low = desc.lower()
        if any(
            skip in desc_low
            for skip in (
                "priority",
                "provisioned",
                "training",
                "cache storage",
                "flex",
                "off-peak",
                "tuned",
                "codemender",
                "(fast)",
                "grounding",
                "search",
            )
        ):
            continue

        # 1) Claude em-dash SKU format on Vertex AI.
        claude_match = _GCP_CLAUDE_DESC_RE.match(desc)
        if claude_match is not None:
            rate = _extract_sku_rate_1m(sku)
            if rate is None:
                continue
            model_name = claude_match.group("model").strip()
            # Normalize "Claude Opus 5 5" -> "claude-opus-5-5".
            model_slug = vertex_model_slug(model_name)
            metric_low = claude_match.group("metric").strip().lower()
            scope = _normalize_region(claude_match.group("scope"))
            tail = (claude_match.group("tail") or "").strip()
            long_threshold: int | None = None
            range_match = _GCP_CTX_RANGE_RE.search(tail)
            if range_match is not None:
                low_bound = int(range_match.group(1).replace(",", ""))
                if low_bound > 0:
                    long_threshold = low_bound - 1
            if "ttl 3600" in metric_low:
                continue
            is_batch = "batch" in metric_low
            if "cache read" in metric_low:
                if is_batch:
                    continue
                slot = "cache_read"
            elif "cache write" in metric_low:
                if is_batch:
                    continue
                slot = "cache_write"
            elif "input" in metric_low:
                slot = "batch_prompt" if is_batch else "prompt"
            elif "output" in metric_low:
                slot = "batch_completion" if is_batch else "completion"
            else:
                continue
            key = (scope, model_slug)
            info = pricing_by_key.get(key)
            if info is None:
                info = VertexPricingInfo(
                    model_id=model_slug,
                    display_name=model_name,
                    region=scope,
                )
                pricing_by_key[key] = info
            _set_vertex_slot(
                info,
                slot=slot,
                rate=rate,
                long_threshold=long_threshold,
            )
            continue

        # 2) Gemini SKU format on Vertex AI.
        gem_match = _GCP_GEMINI_DESC_RE.match(desc)
        if gem_match is None:
            continue
        modality = gem_match.group("modality").lower()
        if modality != "text":
            continue
        suffix = (gem_match.group("suffix") or "").strip()
        qualifier = (gem_match.group("qualifier") or "").strip().lower()
        rate = _extract_sku_rate_1m(sku)
        if rate is None:
            continue
        model_name = gem_match.group("model").strip()
        model_slug = vertex_model_slug(model_name)
        if not model_slug:
            continue
        scope_raw = (gem_match.group("scope") or "global").strip().lower()
        region = (
            "non-global" if scope_raw == "regional" else _normalize_region(scope_raw)
        )
        kind_low = " ".join(gem_match.group("kind").strip().lower().split())
        is_batch = qualifier == "batch" or "batch" in suffix.lower()
        gem_long_threshold: int | None = None
        if qualifier == "long context" or "long" in suffix.lower():
            gem_long_threshold = 200_000
        if "caching" in kind_low:
            if is_batch:
                continue
            slot = "cache_read"
        elif kind_low == "input":
            slot = "batch_prompt" if is_batch else "prompt"
        elif kind_low == "output":
            slot = "batch_completion" if is_batch else "completion"
        else:
            continue
        key = (region, model_slug)
        info = pricing_by_key.get(key)
        if info is None:
            info = VertexPricingInfo(
                model_id=model_slug,
                display_name=model_name,
                region=region,
            )
            pricing_by_key[key] = info
        _set_vertex_slot(
            info,
            slot=slot,
            rate=rate,
            long_threshold=gem_long_threshold,
        )
    return pricing_by_key


def merge_vertex_records(
    *,
    versions: dict[str, VertexLifecycleInfo],
    pricing: dict[tuple[str, str], VertexPricingInfo],
    fetched_at: datetime,
    pricing_source_url: str = VERTEX_PRICING_URL,
    pricing_source_kind: SourceKind = "official_docs_page",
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
                source_url=pricing_source_url,
                source_kind=pricing_source_kind,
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

    async def _fetch_billing_pricing(
        self,
        client: httpx.AsyncClient,
        *,
        billing_key: str,
        headers: dict[str, str],
    ) -> tuple[dict[tuple[str, str], VertexPricingInfo], str]:
        req_headers = {**headers, "x-goog-api-key": billing_key}
        service_name: str | None = VERTEX_BILLING_SERVICE_NAME
        skus_url = f"https://cloudbilling.googleapis.com/v1/{service_name}/skus"
        pricing: dict[tuple[str, str], VertexPricingInfo] = {}
        sku_probe = await client.get(
            skus_url,
            params={"currencyCode": "USD", "pageSize": "5000"},
            headers=req_headers,
        )
        if sku_probe.status_code == 404:
            service_name = None
            svc_token: str | None = None
            for _ in range(_CLOUD_BILLING_MAX_PAGES):
                svc_params: dict[str, str] = {"pageSize": "5000"}
                if svc_token is not None:
                    svc_params["pageToken"] = svc_token
                svc_resp = await client.get(
                    CLOUD_BILLING_SERVICES_URL,
                    params=svc_params,
                    headers=req_headers,
                )
                svc_resp.raise_for_status()
                svc_payload = svc_resp.json()
                if not isinstance(svc_payload, dict):
                    break
                found = find_vertex_billing_service_name(svc_payload)
                if found is not None:
                    service_name = found
                    break
                raw_svc_next = svc_payload.get("nextPageToken")
                if not isinstance(raw_svc_next, str) or not raw_svc_next:
                    break
                svc_token = raw_svc_next
            if service_name is None:
                raise ValueError("Vertex AI service not found in Cloud Billing catalog")
            skus_url = f"https://cloudbilling.googleapis.com/v1/{service_name}/skus"
            sku_resp = await client.get(
                skus_url,
                params={"currencyCode": "USD", "pageSize": "5000"},
                headers=req_headers,
            )
            sku_resp.raise_for_status()
            first_payload = sku_resp.json()
        else:
            sku_probe.raise_for_status()
            first_payload = sku_probe.json()

        page_payload: object = first_payload
        page_token: str | None = None
        for page_idx in range(_CLOUD_BILLING_MAX_PAGES):
            if page_idx > 0:
                if not isinstance(page_token, str) or not page_token:
                    break
                sku_resp = await client.get(
                    skus_url,
                    params={
                        "currencyCode": "USD",
                        "pageSize": "5000",
                        "pageToken": page_token,
                    },
                    headers=req_headers,
                )
                sku_resp.raise_for_status()
                page_payload = sku_resp.json()
            if not isinstance(page_payload, dict):
                break
            raw_skus = page_payload.get("skus")
            if isinstance(raw_skus, list):
                parse_vertex_billing_skus(
                    [item for item in raw_skus if isinstance(item, dict)],
                    target=pricing,
                )
            raw_next = page_payload.get("nextPageToken")
            page_token = raw_next if isinstance(raw_next, str) and raw_next else None
            if page_token is None:
                break
        return pricing, skus_url

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        api_key: str | None = None,
        now: datetime | None = None,
    ) -> ProviderFetchResult:
        fetched_at = now or datetime.now(UTC)
        today_iso = fetched_at.date().isoformat()
        resolved_key = (
            api_key if api_key is not None else os.environ.get("GCP_BILLING_API_KEY")
        )
        headers = {"User-Agent": USER_AGENT}
        errors: list[str] = []
        skipped: list[str] = []
        docs: list[ProviderDocsMeta] = []
        versions: dict[str, VertexLifecycleInfo] = {}
        pricing: dict[tuple[str, str], VertexPricingInfo] = {}
        source_kinds: list[SourceKind] = []
        checksum_parts: list[str] = []
        pricing_source_url = VERTEX_PRICING_URL
        pricing_source_kind: SourceKind = "official_docs_page"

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
            source_kinds.append("official_docs_page")
        except Exception as exc:
            errors.append(f"vertex_versions: {exc}")

        if resolved_key:
            try:
                api_pricing, skus_url = await self._fetch_billing_pricing(
                    client,
                    billing_key=resolved_key,
                    headers=headers,
                )
                if api_pricing:
                    pricing = api_pricing
                    pricing_source_url = skus_url
                    pricing_source_kind = "public_api"
                    source_kinds.append("public_api")
                else:
                    errors.append(
                        "vertex_billing_api: returned 0 matched generative SKUs; "
                        "falling back to HTML pricing"
                    )
            except Exception as exc:
                errors.append(f"vertex_billing_api: {exc}")
        else:
            skipped.append("vertex_billing_api: GCP_BILLING_API_KEY not set")

        if not pricing:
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
                if "official_docs_page" not in source_kinds:
                    source_kinds.append("official_docs_page")
            except Exception as exc:
                errors.append(f"vertex_pricing: {exc}")

        records = merge_vertex_records(
            versions=versions,
            pricing=pricing,
            fetched_at=fetched_at,
            pricing_source_url=pricing_source_url,
            pricing_source_kind=pricing_source_kind,
        )
        return ProviderFetchResult(
            provider="vertex",
            parser_version=self.parser_version,
            fetched_at=fetched_at,
            records=records,
            docs=docs,
            errors=errors,
            skipped_sources=skipped,
            source_kinds=source_kinds,
            schema_checksum=";".join(sorted(checksum_parts)),
        )
