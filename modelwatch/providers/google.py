"""Google Gemini Tier 1 provider adapter (public API + official Markdown/HTML docs)."""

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
    parse_html_tables,
    parse_threshold_tokens,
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
from modelwatch.providers.vertex import extract_sku_rate_1m

GOOGLE_MODELS_API_URL = "https://generativelanguage.googleapis.com/v1beta/models"
GOOGLE_DEPRECATIONS_URL = "https://aistudio.google.com/docs/deprecations.md"
GOOGLE_PRICING_URL = "https://aistudio.google.com/docs/pricing.md"
GEMINI_BILLING_SERVICE_NAME = "services/AEFD-7695-64FA"
CLOUD_BILLING_GEMINI_SKUS_URL = (
    f"https://cloudbilling.googleapis.com/v1/{GEMINI_BILLING_SERVICE_NAME}/skus"
)
GOOGLE_PARSER_VERSION = "google-md-v1"
_GEMINI_BILLING_MAX_PAGES = 10

_GEM_BILLING_SKIP_TOKENS = (
    "priority",
    "flex",
    "contributor",
    "non-thinking",
    "tts",
    "live",
    "nano banana",
    "transcribe",
    "robotics",
    "omni",
    "genie",
    "imagen",
    "veo",
    "lyria",
    "embed",
    "search query",
    "storage",
    "native image",
    "mmgen",
    "bidi",
    "audio",
    "image",
    "video",
)
_GEM_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9.]+")
_GEM_MODEL_SPLIT_RE = re.compile(
    r"\b(?:for\s+)?(?P<model>gemini[\s_-]+[a-z0-9._-]+(?:\s+[a-z0-9._-]+){0,4})",
    re.IGNORECASE,
)
_GEM_TRAILING_QUAL_RE = re.compile(
    r"(?:\s+(?:short|long|input|output|text|batch|batching|caching|preview))+$",
    re.IGNORECASE,
)
_GEM_15_WINDOW_RE = re.compile(
    r"\bwhen\s+input\s+is\s+(?P<cmp>up\s+to|over|longer\s+than)\s+"
    r"(?P<thresh>[0-9,]+\s*k?)\s+tokens?",
    re.IGNORECASE,
)

_SECTION_RE = re.compile(r"^(#{2,3})\s+(.+)$", re.MULTILINE)
_MODEL_LINK_RE = re.compile(r"`([a-z0-9][a-z0-9._-]*)`", re.IGNORECASE)
_VERSION_SUFFIX_RE = re.compile(r"-\d{3}$")
_TABLE_BLOCK_RE = re.compile(r"<table\b[^>]*>.*?</table>", re.DOTALL | re.IGNORECASE)
_OVER_TIER_RE = re.compile(
    r"\$\s*([0-9]+(?:\.[0-9]+)?)\s*,\s*prompts?\s*>\s*([0-9,]+\s*[km]?)",
    re.IGNORECASE,
)
_LE_TIER_RE = re.compile(
    r"\$\s*([0-9]+(?:\.[0-9]+)?)\s*,\s*prompts?\s*<=\s*([0-9,]+\s*[km]?)",
    re.IGNORECASE,
)


def google_family_key(model_id: str) -> str:
    cleaned = model_id.strip().lower()
    if cleaned.startswith("models/"):
        cleaned = cleaned[len("models/") :]
    return _VERSION_SUFFIX_RE.sub("", cleaned)


@dataclass
class GoogleApiModel:
    model_id: str
    display_name: str | None = None
    context_length: int | None = None
    max_output_tokens: int | None = None
    reasoning: bool | None = None


@dataclass
class GoogleDeprecationInfo:
    model_id: str
    lifecycle_status: LifecycleStatus
    sunset_date: str | None = None
    replacement_model_id: str | None = None


@dataclass
class GooglePricingInfo:
    model_id: str
    prompt: str | None = None
    completion: str | None = None
    cache_read: str | None = None
    batch_prompt: str | None = None
    batch_completion: str | None = None
    long_context_tiers: list[CanonicalLongContextTier] = field(default_factory=list)


def parse_google_models_api(
    payload: dict[str, object],
) -> list[GoogleApiModel]:
    raw_models = payload.get("models")
    if not isinstance(raw_models, list):
        return []
    models: dict[str, GoogleApiModel] = {}
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        model_id = name.strip()
        if model_id.startswith("models/"):
            model_id = model_id[len("models/") :]
        display_name = item.get("displayName")
        in_limit = item.get("inputTokenLimit")
        out_limit = item.get("outputTokenLimit")
        thinking = item.get("thinking")
        models[model_id] = GoogleApiModel(
            model_id=model_id,
            display_name=(
                display_name.strip()
                if isinstance(display_name, str) and display_name.strip()
                else None
            ),
            context_length=int(in_limit) if isinstance(in_limit, int) else None,
            max_output_tokens=int(out_limit) if isinstance(out_limit, int) else None,
            reasoning=thinking if isinstance(thinking, bool) else None,
        )
    return [models[key] for key in sorted(models)]


def _parse_tier_cell(raw: str) -> tuple[str | None, str | None, int | None]:
    """Return ``(base_price, long_context_price, threshold_tokens)`` from a cell."""
    le_match = _LE_TIER_RE.search(raw)
    over_match = _OVER_TIER_RE.search(raw)
    if le_match is not None and over_match is not None:
        base = parse_usd_per_million(f"${le_match.group(1)}")
        over_price = parse_usd_per_million(f"${over_match.group(1)}")
        threshold = parse_threshold_tokens(f"{over_match.group(2)} tokens")
        return base, over_price, threshold
    return parse_usd_per_million(raw), None, None


def parse_google_deprecations_md(
    markdown: str,
) -> tuple[dict[str, GoogleDeprecationInfo], str]:
    entries: dict[str, GoogleDeprecationInfo] = {}
    matched_headers: list[list[str]] = []
    sections = list(_SECTION_RE.finditer(markdown))

    for match in _TABLE_BLOCK_RE.finditer(markdown):
        pos = match.start()
        heading = ""
        for sec in sections:
            if sec.start() < pos:
                heading = sec.group(2).strip().lower()
            else:
                break
        is_deprecated_section = "deprecated" in heading
        tables = parse_html_tables(match.group(0))
        if not tables:
            continue
        table = tables[0]
        if len(table) < 2:
            continue
        headers = table[0]
        norm_headers = [normalize_table_header(h) for h in headers]
        if not norm_headers or norm_headers[0] != "model":
            continue
        if "shutdown date" not in norm_headers:
            continue
        matched_headers.append(headers)
        header_idx = {name: idx for idx, name in enumerate(norm_headers)}
        shutdown_idx = header_idx["shutdown date"]
        repl_idx = header_idx.get("recommended replacement")

        for row in table[1:]:
            if len(row) <= shutdown_idx:
                continue
            model_ids = extract_backtick_ids(row[0])
            if not model_ids:
                model_match = _MODEL_LINK_RE.search(row[0])
                if model_match is not None:
                    model_ids = [model_match.group(1)]
                else:
                    candidate = row[0].replace("`", "").strip()
                    if candidate and " " not in candidate:
                        model_ids = [candidate]
            if not model_ids:
                continue
            model_id = model_ids[0].strip()
            sunset_date = parse_date_string(row[shutdown_idx])
            replacement: str | None = None
            if repl_idx is not None and repl_idx < len(row):
                repl_ids = extract_backtick_ids(row[repl_idx])
                replacement = repl_ids[0] if repl_ids else None
            if is_deprecated_section:
                status: LifecycleStatus = (
                    "sunset_scheduled" if sunset_date is not None else "deprecated"
                )
            elif sunset_date is not None:
                status = "sunset_scheduled"
            else:
                status = "active"
            entries[model_id] = GoogleDeprecationInfo(
                model_id=model_id,
                lifecycle_status=status,
                sunset_date=sunset_date,
                replacement_model_id=replacement,
            )

    checksum = schema_checksum_from_headers(matched_headers)
    return entries, checksum


def parse_google_pricing_md(
    markdown: str,
) -> tuple[dict[str, GooglePricingInfo], str]:
    pricing_by_id: dict[str, GooglePricingInfo] = {}
    matched_headers: list[list[str]] = []

    h2_matches = list(re.finditer(r"^##\s+(.+)$", markdown, re.MULTILINE))
    for idx, sec_match in enumerate(h2_matches):
        start = sec_match.end()
        end = (
            h2_matches[idx + 1].start() if idx + 1 < len(h2_matches) else len(markdown)
        )
        body = markdown[start:end]
        # Model IDs appear below the heading as *[`gemini-...`](/docs/models/...)*.
        lead = body[:600]
        id_match = re.search(
            r"\*\[`([a-z0-9][a-z0-9._-]*)`\]\(/docs/models/",
            lead,
            re.IGNORECASE,
        )
        if id_match is None:
            continue
        model_id = id_match.group(1).strip()
        info = GooglePricingInfo(model_id=model_id)
        lc_by_threshold: dict[int, dict[str, str | None]] = {}

        for tmatch in _TABLE_BLOCK_RE.finditer(body):
            prefix = body[max(0, tmatch.start() - 80) : tmatch.start()].strip().lower()
            last_label = prefix.splitlines()[-1].strip() if prefix else ""
            if last_label not in {"standard", "batch"}:
                # Skip Flex / Priority / other service-tier tables so they
                # never overwrite Standard list rates.
                continue
            is_batch = last_label == "batch"
            tables = parse_html_tables(tmatch.group(0))
            if not tables or len(tables[0]) < 2:
                continue
            table = tables[0]
            headers = table[0]
            norm_headers = [normalize_table_header(h) for h in headers]
            if not norm_headers or norm_headers[0] != "feature":
                continue
            if not any("paid tier" in h for h in norm_headers):
                continue
            matched_headers.append(headers)
            paid_idx = next(i for i, h in enumerate(norm_headers) if "paid tier" in h)

            for row in table[1:]:
                if len(row) <= paid_idx:
                    continue
                feature = row[0].strip().lower()
                raw_paid = row[paid_idx]
                base, over_price, threshold = _parse_tier_cell(raw_paid)
                if feature.startswith("input price"):
                    if is_batch:
                        info.batch_prompt = base or info.batch_prompt
                    else:
                        info.prompt = base or info.prompt
                        if threshold is not None and over_price is not None:
                            lc_by_threshold.setdefault(threshold, {})["prompt"] = (
                                over_price
                            )
                elif feature.startswith("output price"):
                    if is_batch:
                        info.batch_completion = base or info.batch_completion
                    else:
                        info.completion = base or info.completion
                        if threshold is not None and over_price is not None:
                            lc_by_threshold.setdefault(threshold, {})["completion"] = (
                                over_price
                            )
                elif feature.startswith("context caching price") and not is_batch:
                    info.cache_read = base or info.cache_read
                    if threshold is not None and over_price is not None:
                        lc_by_threshold.setdefault(threshold, {})["cache_read"] = (
                            over_price
                        )

        for threshold in sorted(lc_by_threshold):
            tier_vals = lc_by_threshold[threshold]
            info.long_context_tiers.append(
                CanonicalLongContextTier(
                    min_prompt_tokens=threshold,
                    prompt=tier_vals.get("prompt"),
                    completion=tier_vals.get("completion"),
                    cache_read=tier_vals.get("cache_read"),
                ),
            )
        if any(
            v is not None
            for v in (
                info.prompt,
                info.completion,
                info.cache_read,
                info.batch_prompt,
                info.batch_completion,
            )
        ):
            pricing_by_id[model_id] = info

    checksum = schema_checksum_from_headers(matched_headers)
    return pricing_by_id, checksum


def _gemini_billing_model_slug(raw: str) -> str | None:
    cleaned = raw.strip().lower().replace("_", " ")
    # Strip trailing qualifiers like "short input text", "long", "batch".
    cleaned = _GEM_TRAILING_QUAL_RE.sub("", cleaned).strip()
    cleaned = _GEM_15_WINDOW_RE.sub("", cleaned).strip()
    slug = _GEM_SLUG_CLEAN_RE.sub("-", cleaned).strip("-")
    if not slug.startswith("gemini-"):
        return None
    return slug


def _set_google_slot(
    info: GooglePricingInfo,
    *,
    slot: str,
    rate: str,
    long_threshold: int | None = None,
) -> None:
    if long_threshold is not None and slot in {"prompt", "completion", "cache_read"}:
        for idx, tier in enumerate(info.long_context_tiers):
            if tier.min_prompt_tokens == long_threshold:
                current = getattr(tier, slot)
                if current is None:
                    info.long_context_tiers[idx] = tier.model_copy(update={slot: rate})
                return
        info.long_context_tiers.append(
            CanonicalLongContextTier(
                min_prompt_tokens=long_threshold,
                prompt=rate if slot == "prompt" else None,
                completion=rate if slot == "completion" else None,
                cache_read=rate if slot == "cache_read" else None,
            )
        )
        return
    if slot == "prompt" and info.prompt is None:
        info.prompt = rate
    elif slot == "completion" and info.completion is None:
        info.completion = rate
    elif slot == "cache_read" and info.cache_read is None:
        info.cache_read = rate
    elif slot == "batch_prompt" and info.batch_prompt is None:
        info.batch_prompt = rate
    elif slot == "batch_completion" and info.batch_completion is None:
        info.batch_completion = rate


def parse_gemini_billing_skus(
    skus: list[dict[str, object]],
    *,
    target: dict[str, GooglePricingInfo] | None = None,
) -> dict[str, GooglePricingInfo]:
    """Parse Cloud Billing Catalog SKUs from ``services/AEFD-7695-64FA``."""
    pricing_by_id = target if target is not None else {}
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
        # Normalize underscores in legacy names like
        # "BatchGenerate_content_output_token_count_gemini_3_pro_short_text".
        desc_norm = " ".join(desc.replace("_", " ").split())
        low = desc_norm.lower()
        if any(skip in low for skip in _GEM_BILLING_SKIP_TOKENS):
            continue
        if "gemini" not in low:
            continue
        if not low.startswith(
            (
                "generate content",
                "batchgenerate content",
                "batchgeneratecontent",
                "generatecontent",
            )
        ):
            continue

        # Exclude batch+caching combinations so they don't overwrite cache_read.
        is_cached = "cached" in low or "caching" in low
        is_batch = low.startswith(("batchgenerate", "batch generate")) or bool(
            re.search(r"\bbatch(?:ing|ed)?\b", low)
        )
        if is_batch and is_cached:
            continue

        # Determine direction (input vs output).
        is_output = bool(
            re.search(r"\boutput\s+(?:text\s+)?token\b|\boutput\s+token\b", low)
        )
        is_input = bool(
            re.search(
                r"\b(?:cached\s+)?(?:text\s+)?input\s+(?:text\s+)?token\b|\bcached\s+input\b|\binput\s+token\b",
                low,
            )
        )
        if is_output == is_input:
            continue
        if is_cached and is_output:
            continue

        # Require text modality, untyped cached input, or legacy 1.5 window SKUs.
        win_match = _GEM_15_WINDOW_RE.search(desc_norm)
        if not is_cached and "text" not in low and win_match is None:
            continue

        rate = extract_sku_rate_1m(sku)
        if rate is None:
            continue

        # Extract model name starting at "gemini".
        model_match = _GEM_MODEL_SPLIT_RE.search(desc_norm)
        if model_match is None:
            continue
        model_raw = model_match.group("model")
        # Stop before window markers if captured.
        model_raw = re.split(
            r"\b(?:when|short|long|text|input|output|batch|caching)\b",
            model_raw,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
        model_id = _gemini_billing_model_slug(model_raw)
        if model_id is None:
            continue

        # Detect long-context tiers.
        long_threshold: int | None = None
        if win_match is not None:
            cmp_low = win_match.group("cmp").lower()
            if cmp_low in {"over", "longer than"}:
                long_threshold = parse_threshold_tokens(
                    f"{win_match.group('thresh')} tokens"
                )
        elif re.search(r"\blong\b", low):
            long_threshold = 200_000

        # Skip long-context batch SKUs so they don't overwrite base batch rates.
        if is_batch and long_threshold is not None:
            continue

        if is_cached:
            slot = "cache_read"
        elif is_output:
            slot = "batch_completion" if is_batch else "completion"
        else:
            slot = "batch_prompt" if is_batch else "prompt"

        info = pricing_by_id.get(model_id)
        if info is None:
            info = GooglePricingInfo(model_id=model_id)
            pricing_by_id[model_id] = info
        _set_google_slot(info, slot=slot, rate=rate, long_threshold=long_threshold)
    return pricing_by_id


def merge_google_records(
    *,
    api_models: list[GoogleApiModel],
    deprecations: dict[str, GoogleDeprecationInfo],
    pricing: dict[str, GooglePricingInfo],
    fetched_at: datetime,
    pricing_source_url: str = GOOGLE_PRICING_URL,
    pricing_source_kind: SourceKind = "official_docs_page",
) -> list[CanonicalModelRecord]:
    today_iso = fetched_at.date().isoformat()
    api_by_id = {item.model_id: item for item in api_models}
    all_ids = sorted(set(api_by_id) | set(deprecations) | set(pricing))
    records: list[CanonicalModelRecord] = []

    for model_id in all_ids:
        family = google_family_key(model_id)
        api_item = api_by_id.get(model_id)
        dep = deprecations.get(model_id) or deprecations.get(family)
        price = (
            pricing.get(model_id)
            or pricing.get(family)
            or pricing.get(family.removesuffix("-preview"))
        )
        lifecycle_status: LifecycleStatus = (
            dep.lifecycle_status if dep is not None else "active"
        )
        if dep is not None and dep.sunset_date and dep.sunset_date < today_iso:
            lifecycle_status = "delisted"

        if api_item is not None:
            source_kind: SourceKind = "public_api"
            source_url = GOOGLE_MODELS_API_URL
        elif model_id in pricing:
            source_kind = pricing_source_kind
            source_url = pricing_source_url
        else:
            source_kind = "official_docs_page"
            source_url = GOOGLE_DEPRECATIONS_URL

        pricing_obj = (
            CanonicalPricing(
                prompt=price.prompt,
                completion=price.completion,
                cache_read=price.cache_read,
                batch_prompt=price.batch_prompt,
                batch_completion=price.batch_completion,
                long_context_tiers=list(price.long_context_tiers),
            )
            if price is not None
            else CanonicalPricing()
        )
        records.append(
            CanonicalModelRecord(
                provider="google",
                model_id=model_id,
                family_key=family,
                display_name=api_item.display_name if api_item is not None else None,
                pricing=pricing_obj,
                capabilities=CanonicalCapabilities(
                    reasoning=api_item.reasoning if api_item is not None else None,
                    context_length=(
                        api_item.context_length if api_item is not None else None
                    ),
                    max_output_tokens=(
                        api_item.max_output_tokens if api_item is not None else None
                    ),
                ),
                lifecycle_status=lifecycle_status,
                sunset_date=dep.sunset_date if dep is not None else None,
                replacement_model_id=(
                    dep.replacement_model_id if dep is not None else None
                ),
                source_url=source_url,
                source_kind=source_kind,
                fetched_at=fetched_at,
            ),
        )
    return records


class GoogleAdapter:
    name: ProviderName = "google"
    tier = 1
    parser_version = GOOGLE_PARSER_VERSION

    async def _fetch_billing_pricing(
        self,
        client: httpx.AsyncClient,
        *,
        billing_key: str,
        headers: dict[str, str],
    ) -> dict[str, GooglePricingInfo]:
        req_headers = {**headers, "x-goog-api-key": billing_key}
        pricing: dict[str, GooglePricingInfo] = {}
        page_token: str | None = None
        for _ in range(_GEMINI_BILLING_MAX_PAGES):
            params: dict[str, str] = {"currencyCode": "USD", "pageSize": "5000"}
            if page_token is not None:
                params["pageToken"] = page_token
            resp = await client.get(
                CLOUD_BILLING_GEMINI_SKUS_URL,
                params=params,
                headers=req_headers,
            )
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                break
            raw_skus = payload.get("skus")
            if isinstance(raw_skus, list):
                parse_gemini_billing_skus(
                    [item for item in raw_skus if isinstance(item, dict)],
                    target=pricing,
                )
            raw_next = payload.get("nextPageToken")
            if not isinstance(raw_next, str) or not raw_next:
                break
            page_token = raw_next
        return pricing

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        api_key: str | None = None,
        now: datetime | None = None,
    ) -> ProviderFetchResult:
        fetched_at = now or datetime.now(UTC)
        resolved_key = (
            api_key
            if api_key is not None
            else (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
        )
        billing_key = os.environ.get("GCP_BILLING_API_KEY")
        headers = {"User-Agent": USER_AGENT}
        errors: list[str] = []
        skipped: list[str] = []
        source_kinds: list[SourceKind] = []
        docs: list[ProviderDocsMeta] = []
        api_models: list[GoogleApiModel] = []
        deprecations: dict[str, GoogleDeprecationInfo] = {}
        pricing: dict[str, GooglePricingInfo] = {}
        checksum_parts: list[str] = []
        pricing_source_url = GOOGLE_PRICING_URL
        pricing_source_kind: SourceKind = "official_docs_page"

        if resolved_key:
            try:
                api_by_id: dict[str, GoogleApiModel] = {}
                page_token: str | None = None
                for _ in range(10):
                    params = {"pageToken": page_token} if page_token else None
                    # Pass key in header so it never leaks into URLs or error logs.
                    resp = await client.get(
                        GOOGLE_MODELS_API_URL,
                        params=params,
                        headers={**headers, "x-goog-api-key": resolved_key},
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    if not isinstance(payload, dict):
                        errors.append("google_api: unexpected non-object response")
                        break
                    for parsed_model in parse_google_models_api(payload):
                        api_by_id[parsed_model.model_id] = parsed_model
                    raw_next = payload.get("nextPageToken")
                    if not isinstance(raw_next, str) or not raw_next:
                        break
                    page_token = raw_next
                api_models = [api_by_id[k] for k in sorted(api_by_id)]
                source_kinds.append("public_api")
            except Exception as exc:
                errors.append(f"google_api: {exc}")
        else:
            skipped.append("google_api: GEMINI_API_KEY / GOOGLE_API_KEY not set")

        try:
            dep_resp = await client.get(GOOGLE_DEPRECATIONS_URL, headers=headers)
            dep_resp.raise_for_status()
            dep_text = dep_resp.text
            deprecations, dep_checksum = parse_google_deprecations_md(dep_text)
            docs.append(
                ProviderDocsMeta(
                    url=GOOGLE_DEPRECATIONS_URL,
                    content_sha256=content_sha256(dep_text),
                    schema_checksum=dep_checksum,
                    parser_version=self.parser_version,
                ),
            )
            checksum_parts.append(f"dep={dep_checksum}")
            if "official_docs_page" not in source_kinds:
                source_kinds.append("official_docs_page")
        except Exception as exc:
            errors.append(f"google_deprecations: {exc}")

        if billing_key:
            try:
                api_pricing = await self._fetch_billing_pricing(
                    client,
                    billing_key=billing_key,
                    headers=headers,
                )
                if api_pricing:
                    pricing = api_pricing
                    pricing_source_url = CLOUD_BILLING_GEMINI_SKUS_URL
                    pricing_source_kind = "public_api"
                    if "public_api" not in source_kinds:
                        source_kinds.append("public_api")
                else:
                    errors.append(
                        "google_billing_api: returned 0 matched Gemini SKUs; "
                        "falling back to docs pricing"
                    )
            except Exception as exc:
                errors.append(f"google_billing_api: {exc}")
        else:
            skipped.append("google_billing_api: GCP_BILLING_API_KEY not set")

        if not pricing:
            try:
                price_resp = await client.get(GOOGLE_PRICING_URL, headers=headers)
                price_resp.raise_for_status()
                price_text = price_resp.text
                pricing, price_checksum = parse_google_pricing_md(price_text)
                docs.append(
                    ProviderDocsMeta(
                        url=GOOGLE_PRICING_URL,
                        content_sha256=content_sha256(price_text),
                        schema_checksum=price_checksum,
                        parser_version=self.parser_version,
                    ),
                )
                checksum_parts.append(f"price={price_checksum}")
                if "official_docs_page" not in source_kinds:
                    source_kinds.append("official_docs_page")
            except Exception as exc:
                errors.append(f"google_pricing: {exc}")

        records = merge_google_records(
            api_models=api_models,
            deprecations=deprecations,
            pricing=pricing,
            fetched_at=fetched_at,
            pricing_source_url=pricing_source_url,
            pricing_source_kind=pricing_source_kind,
        )
        return ProviderFetchResult(
            provider="google",
            parser_version=self.parser_version,
            fetched_at=fetched_at,
            records=records,
            docs=docs,
            errors=errors,
            skipped_sources=skipped,
            source_kinds=source_kinds,
            schema_checksum=";".join(sorted(checksum_parts)),
        )
