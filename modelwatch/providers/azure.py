"""Azure OpenAI / Foundry Tier 2 provider adapter (Retail Prices API + Learn docs)."""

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
    schema_checksum_from_headers,
)
from modelwatch.providers.schemas import (
    CanonicalCapabilities,
    CanonicalModelRecord,
    CanonicalPricing,
    LifecycleStatus,
    ProviderDocsMeta,
    ProviderName,
    SourceKind,
)

AZURE_RETAIL_PRICES_URL = "https://prices.azure.com/api/retail/prices"
AZURE_RETIREMENTS_URL = (
    "https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirements"
)
AZURE_DEFAULT_REGIONS: tuple[str, ...] = (
    "eastus2",
    "westus3",
    "swedencentral",
)
AZURE_PARSER_VERSION = "azure-retail-v1"
AZURE_MAX_PAGES_PER_REGION = 5

_SKU_SPLIT_RE = re.compile(r"\s+")
_QUALIFIER_TOKENS = frozenset(
    {
        "inp",
        "in",
        "input",
        "opt",
        "out",
        "outp",
        "output",
        "cached",
        "cdrd",
        "cdwr",
        "cd",
        "wr",
        "batch",
        "std",
        "standard",
        "shortco",
        "loco",
        "longco",
        "gl",
        "glbl",
        "global",
        "dz",
        "datazone",
        "regnl",
        "regional",
        "pp",
        "fl",
        "flex",
        "priority",
        "5m",
        "30m",
        "1h",
        "12h",
        "12hr",
    }
)
_SKIP_SKU_TOKENS = frozenset({"pp", "fl", "flex", "priority", "loco", "longco"})
_DATE_SUFFIX_RE = re.compile(r"-\d{4}-\d{2}-\d{2}$")
_SLUG_RE = re.compile(r"[^a-z0-9.-]+")


def azure_regions_from_env() -> tuple[str, ...]:
    raw = os.environ.get("AZURE_REGIONS", "").strip()
    if not raw:
        return AZURE_DEFAULT_REGIONS
    parsed = tuple(part.strip().lower() for part in raw.split(",") if part.strip())
    return parsed or AZURE_DEFAULT_REGIONS


def azure_family_key(model_id: str) -> str:
    return _DATE_SUFFIX_RE.sub("", model_id.strip().lower())


def _normalize_azure_rate(price: object, unit: object) -> str | None:
    if not isinstance(price, (int, float)):
        return None
    dec = Decimal(str(price))
    if not dec.is_finite() or dec <= 0:
        return None
    if not isinstance(unit, str):
        return None
    unit_clean = unit.strip().upper()
    if unit_clean == "1M":
        return format_decimal_6(dec)
    if unit_clean == "1K":
        return format_decimal_6(dec * Decimal("1000"))
    return None


def _parse_azure_sku(
    product_name: str,
    sku_name: str,
) -> tuple[str, str, int] | None:
    """Return ``(model_id, slot_kind, tier_priority)`` or ``None`` to skip."""
    prod_low = product_name.lower()
    if "media" in prod_low:
        return None
    tokens = [tok for tok in _SKU_SPLIT_RE.split(sku_name.strip()) if tok]
    if not tokens:
        return None
    low_tokens = [tok.lower() for tok in tokens]
    if any(tok in _SKIP_SKU_TOKENS for tok in low_tokens):
        return None
    if any(tok.startswith("cdwr") for tok in low_tokens):
        return None
    if any(
        tok in {"aud", "img", "image", "audio", "vid", "video"} for tok in low_tokens
    ):
        return None

    is_batch = "batch" in low_tokens
    is_cached = "cached" in low_tokens or "cdrd" in low_tokens or "cd" in low_tokens
    if is_batch and is_cached:
        return None
    is_input = any(tok in {"inp", "input"} for tok in low_tokens)
    is_output = any(tok in {"opt", "out", "outp", "output"} for tok in low_tokens)

    if is_cached:
        slot_kind = "cache_read"
    elif is_batch and is_input:
        slot_kind = "batch_prompt"
    elif is_batch and is_output:
        slot_kind = "batch_completion"
    elif is_input:
        slot_kind = "prompt"
    elif is_output:
        slot_kind = "completion"
    else:
        return None

    # Prefer Global Standard > DataZone > Regional when merging duplicate meters.
    if "gl" in low_tokens or "glbl" in low_tokens or "global" in low_tokens:
        priority = 3
    elif "dz" in low_tokens or "datazone" in low_tokens:
        priority = 2
    else:
        priority = 1

    model_parts: list[str] = []
    for raw_tok, low_tok in zip(tokens, low_tokens, strict=True):
        if low_tok in _QUALIFIER_TOKENS or low_tok.startswith("cdwr"):
            break
        model_parts.append(raw_tok.lower())
    if not model_parts:
        return None

    model_slug = _SLUG_RE.sub("-", "-".join(model_parts)).strip("-")
    if not model_slug:
        return None
    if re.match(r"^\d", model_slug) and not model_slug.startswith("gpt-"):
        model_slug = f"gpt-{model_slug}"
    return model_slug, slot_kind, priority


@dataclass
class _AzureSlot:
    value: str
    priority: int


@dataclass
class _AzureEntry:
    region: str
    model_id: str
    slots: dict[str, _AzureSlot] = field(default_factory=dict)

    def update(self, kind: str, value: str, priority: int) -> None:
        existing = self.slots.get(kind)
        if existing is None or priority > existing.priority:
            self.slots[kind] = _AzureSlot(value=value, priority=priority)


@dataclass
class AzureRetirementInfo:
    model_id: str
    lifecycle_status: LifecycleStatus
    sunset_date: str | None = None


def parse_azure_retail_items(
    items: list[dict[str, object]],
    *,
    entries: dict[tuple[str, str], _AzureEntry] | None = None,
) -> dict[tuple[str, str], _AzureEntry]:
    target = entries if entries is not None else {}
    for item in items:
        if item.get("currencyCode") != "USD":
            continue
        product_name = item.get("productName")
        sku_name = item.get("skuName")
        region = item.get("armRegionName")
        if not (
            isinstance(product_name, str)
            and isinstance(sku_name, str)
            and isinstance(region, str)
            and region.strip()
        ):
            continue
        parsed = _parse_azure_sku(product_name, sku_name)
        if parsed is None:
            continue
        model_id, slot_kind, priority = parsed
        rate = _normalize_azure_rate(item.get("retailPrice"), item.get("unitOfMeasure"))
        if rate is None:
            continue
        key = (region.strip().lower(), model_id)
        entry = target.get(key)
        if entry is None:
            entry = _AzureEntry(region=key[0], model_id=model_id)
            target[key] = entry
        entry.update(slot_kind, rate, priority)
    return target


def parse_azure_retirements_html(
    html: str,
    *,
    today_iso: str | None = None,
) -> tuple[dict[str, AzureRetirementInfo], str]:
    tables = parse_html_tables(html)
    entries: dict[str, AzureRetirementInfo] = {}
    matched_headers: list[list[str]] = []

    for table in tables:
        if len(table) < 2:
            continue
        norm_headers = [normalize_table_header(h) for h in table[0]]
        if not norm_headers or norm_headers[0] != "model":
            continue
        if "deployment retirement date" not in norm_headers:
            continue
        matched_headers.append(table[0])
        header_idx = {name: idx for idx, name in enumerate(norm_headers)}
        ver_idx = header_idx.get("version")
        dep_idx = header_idx["deployment retirement date"]

        for row in table[1:]:
            if len(row) <= dep_idx:
                continue
            base_model = row[0].strip().lower()
            if not base_model or " " in base_model:
                continue
            version = (
                row[ver_idx].strip().lower()
                if ver_idx is not None and ver_idx < len(row)
                else ""
            )
            model_id = (
                f"{base_model}-{version}"
                if version and re.match(r"^\d{4}-\d{2}-\d{2}$", version)
                else base_model
            )
            sunset_date = parse_date_string(row[dep_idx])
            if (
                sunset_date is not None
                and today_iso is not None
                and sunset_date < today_iso
            ):
                status: LifecycleStatus = "delisted"
            elif sunset_date is not None:
                status = "sunset_scheduled"
            else:
                status = "deprecated"
            entries[model_id] = AzureRetirementInfo(
                model_id=model_id,
                lifecycle_status=status,
                sunset_date=sunset_date,
            )

    checksum = schema_checksum_from_headers(matched_headers)
    return entries, checksum


def merge_azure_records(
    *,
    entries: dict[tuple[str, str], _AzureEntry],
    retirements: dict[str, AzureRetirementInfo],
    fetched_at: datetime,
) -> list[CanonicalModelRecord]:
    records: list[CanonicalModelRecord] = []
    seen_models: set[str] = set()

    for key in sorted(entries):
        region, model_id = key
        entry = entries[key]
        seen_models.add(model_id)
        seen_models.add(azure_family_key(model_id))
        ret = retirements.get(model_id) or retirements.get(azure_family_key(model_id))
        slots = entry.slots
        records.append(
            CanonicalModelRecord(
                provider="azure",
                model_id=model_id,
                family_key=azure_family_key(model_id),
                region=region,
                pricing=CanonicalPricing(
                    prompt=slots["prompt"].value if "prompt" in slots else None,
                    completion=(
                        slots["completion"].value if "completion" in slots else None
                    ),
                    cache_read=(
                        slots["cache_read"].value if "cache_read" in slots else None
                    ),
                    batch_prompt=(
                        slots["batch_prompt"].value if "batch_prompt" in slots else None
                    ),
                    batch_completion=(
                        slots["batch_completion"].value
                        if "batch_completion" in slots
                        else None
                    ),
                ),
                capabilities=CanonicalCapabilities(),
                lifecycle_status=ret.lifecycle_status if ret is not None else "active",
                sunset_date=ret.sunset_date if ret is not None else None,
                source_url=AZURE_RETAIL_PRICES_URL,
                source_kind="public_api",
                fetched_at=fetched_at,
            ),
        )

    for model_id in sorted(set(retirements) - seen_models):
        ret = retirements[model_id]
        records.append(
            CanonicalModelRecord(
                provider="azure",
                model_id=model_id,
                family_key=azure_family_key(model_id),
                region="global",
                pricing=CanonicalPricing(),
                capabilities=CanonicalCapabilities(),
                lifecycle_status=ret.lifecycle_status,
                sunset_date=ret.sunset_date,
                source_url=AZURE_RETIREMENTS_URL,
                source_kind="official_docs_page",
                fetched_at=fetched_at,
            ),
        )
    return sorted(records, key=lambda r: r.canonical_key())


class AzureAdapter:
    name: ProviderName = "azure"
    tier = 2
    parser_version = AZURE_PARSER_VERSION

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
        today_iso = fetched_at.date().isoformat()
        regions = (
            self._regions if self._regions is not None else azure_regions_from_env()
        )
        headers = {"User-Agent": USER_AGENT}
        errors: list[str] = []
        source_kinds: list[SourceKind] = []
        docs: list[ProviderDocsMeta] = []
        entries: dict[tuple[str, str], _AzureEntry] = {}
        retirements: dict[str, AzureRetirementInfo] = {}
        checksum_parts: list[str] = []

        for region in regions:
            flt = (
                "serviceName eq 'Foundry Models' "
                f"and armRegionName eq '{region}' "
                "and contains(productName, 'OpenAI')"
            )
            next_url: str | None = AZURE_RETAIL_PRICES_URL
            params: dict[str, str] | None = {"$filter": flt}
            pages = 0
            while next_url is not None and pages < AZURE_MAX_PAGES_PER_REGION:
                try:
                    resp = await client.get(
                        next_url,
                        params=params,
                        headers=headers,
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    if not isinstance(payload, dict):
                        errors.append(f"azure_prices_{region}: non-object response")
                        break
                    items = payload.get("Items")
                    if isinstance(items, list):
                        parse_azure_retail_items(
                            [item for item in items if isinstance(item, dict)],
                            entries=entries,
                        )
                    raw_next = payload.get("NextPageLink")
                    next_url = (
                        raw_next if isinstance(raw_next, str) and raw_next else None
                    )
                    params = None
                    pages += 1
                except Exception as exc:
                    errors.append(f"azure_prices_{region}: {exc}")
                    break

        if entries:
            source_kinds.append("public_api")

        try:
            ret_resp = await client.get(AZURE_RETIREMENTS_URL, headers=headers)
            ret_resp.raise_for_status()
            ret_text = ret_resp.text
            retirements, ret_checksum = parse_azure_retirements_html(
                ret_text,
                today_iso=today_iso,
            )
            docs.append(
                ProviderDocsMeta(
                    url=AZURE_RETIREMENTS_URL,
                    content_sha256=content_sha256(ret_text),
                    schema_checksum=ret_checksum,
                    parser_version=self.parser_version,
                ),
            )
            checksum_parts.append(f"retirements={ret_checksum}")
            source_kinds.append("official_docs_page")
        except Exception as exc:
            errors.append(f"azure_retirements: {exc}")

        records = merge_azure_records(
            entries=entries,
            retirements=retirements,
            fetched_at=fetched_at,
        )
        return ProviderFetchResult(
            provider="azure",
            parser_version=self.parser_version,
            fetched_at=fetched_at,
            records=records,
            docs=docs,
            errors=errors,
            source_kinds=source_kinds,
            schema_checksum=";".join(sorted(checksum_parts)),
        )
