"""Together AI Tier 3 provider adapter (optional API + official Markdown docs)."""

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
    extract_backtick_ids,
    normalize_table_header,
    parse_date_string,
    parse_markdown_tables,
    parse_usd_per_million,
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

TOGETHER_MODELS_API_URL = "https://api.together.xyz/v1/models"
TOGETHER_MODELS_MD_URL = "https://docs.together.ai/docs/serverless/models.md"
TOGETHER_DEPRECATIONS_MD_URL = "https://docs.together.ai/docs/deprecations.md"
TOGETHER_PARSER_VERSION = "together-md-v1"

_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_INT_RE = re.compile(r"^[0-9,]+$")
_NON_STANDARD_SUFFIXES = ("-fast", "-spot", "-flex", "-priority")


def together_family_key(model_id: str) -> str:
    cleaned = model_id.strip().lower()
    for suffix in _NON_STANDARD_SUFFIXES:
        if cleaned.endswith(suffix):
            return cleaned[: -len(suffix)]
    return cleaned


@dataclass
class TogetherApiModel:
    model_id: str
    display_name: str | None = None
    context_length: int | None = None
    prompt: str | None = None
    completion: str | None = None


@dataclass
class TogetherDocsModel:
    model_id: str
    display_name: str | None = None
    context_length: int | None = None
    prompt: str | None = None
    completion: str | None = None
    cache_read: str | None = None
    tools: bool | None = None
    structured_outputs: bool | None = None
    vision: bool | None = None


@dataclass
class TogetherDeprecationInfo:
    model_id: str
    lifecycle_status: LifecycleStatus
    sunset_date: str | None = None
    replacement_model_id: str | None = None


def _parse_yes_no(raw: str) -> bool | None:
    low = raw.strip().lower()
    if low == "yes":
        return True
    if low == "no":
        return False
    return None


def _parse_context_length(raw: str) -> int | None:
    cleaned = raw.strip().replace(",", "")
    if _INT_RE.match(cleaned):
        val = int(cleaned)
        return val if val > 0 else None
    return None


def _clean_model_id(raw: str) -> str | None:
    ids = extract_backtick_ids(raw)
    candidate = ids[0].strip() if ids else raw.replace("`", "").strip()
    if not candidate or "/" in candidate and candidate.startswith("/"):
        return None
    if _MODEL_ID_RE.match(candidate):
        return candidate
    return None


def parse_together_models_api(payload: object) -> list[TogetherApiModel]:
    items = (
        payload
        if isinstance(payload, list)
        else (payload.get("data") if isinstance(payload, dict) else None)
    )
    if not isinstance(items, list):
        return []
    models: dict[str, TogetherApiModel] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        mid = model_id.strip()
        display = item.get("display_name")
        ctx = item.get("context_length")
        pricing = item.get("pricing")
        prompt: str | None = None
        completion: str | None = None
        if isinstance(pricing, dict):
            raw_in = pricing.get("input")
            raw_out = pricing.get("output")
            if isinstance(raw_in, (int, float)) and raw_in >= 0:
                prompt = parse_usd_per_million(f"${raw_in}")
            if isinstance(raw_out, (int, float)) and raw_out >= 0:
                completion = parse_usd_per_million(f"${raw_out}")
        models[mid] = TogetherApiModel(
            model_id=mid,
            display_name=(
                display.strip()
                if isinstance(display, str) and display.strip()
                else None
            ),
            context_length=int(ctx) if isinstance(ctx, int) and ctx > 0 else None,
            prompt=prompt,
            completion=completion,
        )
    return [models[k] for k in sorted(models)]


def parse_together_models_md(
    markdown: str,
) -> tuple[dict[str, TogetherDocsModel], str]:
    models: dict[str, TogetherDocsModel] = {}
    matched_headers: list[list[str]] = []

    for table in parse_markdown_tables(markdown):
        if not table.rows:
            continue
        headers = table.headers
        norm = [normalize_table_header(h) for h in headers]
        if "api model string" not in norm:
            continue
        is_vision = "vision" in f"{table.heading} {table.subheading}".lower()

        matched_headers.append(headers)
        idx = {name: i for i, name in enumerate(norm)}
        model_idx = idx["api model string"]
        name_idx = idx.get("model name")
        ctx_idx = idx.get("context length")
        in_idx = next(
            (i for i, h in enumerate(norm) if h.startswith("input pricing")), None
        )
        cache_idx = next(
            (i for i, h in enumerate(norm) if h.startswith("cached input pricing")),
            None,
        )
        out_idx = next(
            (i for i, h in enumerate(norm) if h.startswith("output pricing")),
            None,
        )
        tools_idx = idx.get("function calling")
        so_idx = idx.get("structured outputs")

        for row in table.rows:
            if len(row) <= model_idx:
                continue
            model_id = _clean_model_id(row[model_idx])
            if model_id is None:
                continue
            if model_id.lower().endswith(_NON_STANDARD_SUFFIXES):
                continue
            existing = models.get(model_id)
            display = (
                row[name_idx].strip()
                if name_idx is not None
                and name_idx < len(row)
                and row[name_idx].strip()
                else None
            )
            prompt = (
                parse_usd_per_million(row[in_idx])
                if in_idx is not None and in_idx < len(row)
                else None
            )
            cache_read = (
                parse_usd_per_million(row[cache_idx])
                if cache_idx is not None and cache_idx < len(row)
                else None
            )
            completion = (
                parse_usd_per_million(row[out_idx])
                if out_idx is not None and out_idx < len(row)
                else None
            )
            ctx_len = (
                _parse_context_length(row[ctx_idx])
                if ctx_idx is not None and ctx_idx < len(row)
                else None
            )
            tools = (
                _parse_yes_no(row[tools_idx])
                if tools_idx is not None and tools_idx < len(row)
                else None
            )
            structured_outputs = (
                _parse_yes_no(row[so_idx])
                if so_idx is not None and so_idx < len(row)
                else None
            )
            if existing is None:
                models[model_id] = TogetherDocsModel(
                    model_id=model_id,
                    display_name=display,
                    context_length=ctx_len,
                    prompt=prompt,
                    completion=completion,
                    cache_read=cache_read,
                    tools=tools,
                    structured_outputs=structured_outputs,
                    vision=True if is_vision else None,
                )
            else:
                if existing.vision is None and is_vision:
                    existing.vision = True
                existing.prompt = existing.prompt or prompt
                existing.completion = existing.completion or completion
                existing.cache_read = existing.cache_read or cache_read
                existing.context_length = existing.context_length or ctx_len
                if existing.tools is None:
                    existing.tools = tools
                if existing.structured_outputs is None:
                    existing.structured_outputs = structured_outputs

    checksum = schema_checksum_from_headers(matched_headers)
    return models, checksum


def parse_together_deprecations_md(
    markdown: str,
    *,
    today_iso: str,
) -> tuple[dict[str, TogetherDeprecationInfo], str]:
    entries: dict[str, TogetherDeprecationInfo] = {}
    matched_headers: list[list[str]] = []

    for table in parse_markdown_tables(markdown):
        if not table.rows:
            continue
        headers = table.headers
        norm = [normalize_table_header(h) for h in headers]
        if "removal date" in norm and "model" in norm:
            matched_headers.append(headers)
            date_idx = norm.index("removal date")
            model_idx = norm.index("model")
            repl_idx = next(
                (i for i, h in enumerate(norm) if "replacement" in h),
                None,
            )
            for row in table.rows:
                if len(row) <= max(date_idx, model_idx):
                    continue
                model_id = _clean_model_id(row[model_idx])
                if model_id is None:
                    continue
                sunset = parse_date_string(row[date_idx])
                repl: str | None = None
                if repl_idx is not None and repl_idx < len(row):
                    repl = _clean_model_id(row[repl_idx])
                if sunset is not None and sunset < today_iso:
                    status: LifecycleStatus = "delisted"
                elif sunset is not None:
                    status = "sunset_scheduled"
                else:
                    status = "deprecated"
                entries[model_id] = TogetherDeprecationInfo(
                    model_id=model_id,
                    lifecycle_status=status,
                    sunset_date=sunset,
                    replacement_model_id=repl,
                )
        elif "original model" in norm and "redirects to" in norm:
            matched_headers.append(headers)
            orig_idx = norm.index("original model")
            redir_idx = norm.index("redirects to")
            for row in table.rows:
                if len(row) <= max(orig_idx, redir_idx):
                    continue
                model_id = _clean_model_id(row[orig_idx])
                if model_id is None or model_id in entries:
                    continue
                repl = _clean_model_id(row[redir_idx])
                entries[model_id] = TogetherDeprecationInfo(
                    model_id=model_id,
                    lifecycle_status="deprecated",
                    replacement_model_id=repl,
                )

    checksum = schema_checksum_from_headers(matched_headers)
    return entries, checksum


def merge_together_records(
    *,
    api_models: list[TogetherApiModel],
    docs_models: dict[str, TogetherDocsModel],
    deprecations: dict[str, TogetherDeprecationInfo],
    fetched_at: datetime,
) -> list[CanonicalModelRecord]:
    api_by_id = {item.model_id: item for item in api_models}
    all_ids = sorted(set(api_by_id) | set(docs_models) | set(deprecations))
    records: list[CanonicalModelRecord] = []

    for model_id in all_ids:
        api_item = api_by_id.get(model_id)
        doc_item = docs_models.get(model_id)
        dep = deprecations.get(model_id)
        source_kind: SourceKind = (
            "public_api" if api_item is not None else "official_docs_page"
        )
        if api_item is not None:
            source_url = TOGETHER_MODELS_API_URL
        elif doc_item is not None:
            source_url = TOGETHER_MODELS_MD_URL
        else:
            source_url = TOGETHER_DEPRECATIONS_MD_URL
        records.append(
            CanonicalModelRecord(
                provider="together",
                model_id=model_id,
                family_key=together_family_key(model_id),
                display_name=(
                    (api_item.display_name if api_item is not None else None)
                    or (doc_item.display_name if doc_item is not None else None)
                ),
                pricing=CanonicalPricing(
                    prompt=(
                        (api_item.prompt if api_item is not None else None)
                        or (doc_item.prompt if doc_item is not None else None)
                    ),
                    completion=(
                        (api_item.completion if api_item is not None else None)
                        or (doc_item.completion if doc_item is not None else None)
                    ),
                    cache_read=doc_item.cache_read if doc_item is not None else None,
                ),
                capabilities=CanonicalCapabilities(
                    tools=doc_item.tools if doc_item is not None else None,
                    structured_outputs=(
                        doc_item.structured_outputs if doc_item is not None else None
                    ),
                    vision=doc_item.vision if doc_item is not None else None,
                    context_length=(
                        (api_item.context_length if api_item is not None else None)
                        or (doc_item.context_length if doc_item is not None else None)
                    ),
                ),
                lifecycle_status=dep.lifecycle_status if dep is not None else "active",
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


class TogetherAdapter:
    name: ProviderName = "together"
    tier = 3
    parser_version = TOGETHER_PARSER_VERSION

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
            api_key if api_key is not None else os.environ.get("TOGETHER_API_KEY")
        )
        headers = {"User-Agent": USER_AGENT}
        errors: list[str] = []
        skipped: list[str] = []
        source_kinds: list[SourceKind] = []
        docs: list[ProviderDocsMeta] = []
        api_models: list[TogetherApiModel] = []
        docs_models: dict[str, TogetherDocsModel] = {}
        deprecations: dict[str, TogetherDeprecationInfo] = {}
        checksum_parts: list[str] = []

        if resolved_key:
            try:
                resp = await client.get(
                    TOGETHER_MODELS_API_URL,
                    headers={**headers, "Authorization": f"Bearer {resolved_key}"},
                )
                resp.raise_for_status()
                api_models = parse_together_models_api(resp.json())
                source_kinds.append("public_api")
            except Exception as exc:
                errors.append(f"together_api: {exc}")
        else:
            skipped.append("together_api: TOGETHER_API_KEY not set")

        try:
            models_resp = await client.get(TOGETHER_MODELS_MD_URL, headers=headers)
            models_resp.raise_for_status()
            models_text = models_resp.text
            docs_models, models_cs = parse_together_models_md(models_text)
            docs.append(
                ProviderDocsMeta(
                    url=TOGETHER_MODELS_MD_URL,
                    content_sha256=content_sha256(models_text),
                    schema_checksum=models_cs,
                    parser_version=self.parser_version,
                ),
            )
            checksum_parts.append(f"models={models_cs}")
            if "official_docs_page" not in source_kinds:
                source_kinds.append("official_docs_page")
        except Exception as exc:
            errors.append(f"together_models_md: {exc}")

        try:
            dep_resp = await client.get(TOGETHER_DEPRECATIONS_MD_URL, headers=headers)
            dep_resp.raise_for_status()
            dep_text = dep_resp.text
            deprecations, dep_cs = parse_together_deprecations_md(
                dep_text,
                today_iso=today_iso,
            )
            docs.append(
                ProviderDocsMeta(
                    url=TOGETHER_DEPRECATIONS_MD_URL,
                    content_sha256=content_sha256(dep_text),
                    schema_checksum=dep_cs,
                    parser_version=self.parser_version,
                ),
            )
            checksum_parts.append(f"dep={dep_cs}")
            if "official_docs_page" not in source_kinds:
                source_kinds.append("official_docs_page")
        except Exception as exc:
            errors.append(f"together_deprecations_md: {exc}")

        records = merge_together_records(
            api_models=api_models,
            docs_models=docs_models,
            deprecations=deprecations,
            fetched_at=fetched_at,
        )
        return ProviderFetchResult(
            provider="together",
            parser_version=self.parser_version,
            fetched_at=fetched_at,
            records=records,
            docs=docs,
            errors=errors,
            skipped_sources=skipped,
            source_kinds=source_kinds,
            schema_checksum=";".join(sorted(checksum_parts)),
        )
