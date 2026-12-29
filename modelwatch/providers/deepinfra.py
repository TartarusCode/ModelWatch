"""DeepInfra Tier 3 provider adapter (public zero-auth catalog API)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import httpx

from modelwatch.providers.base import (
    USER_AGENT,
    ProviderFetchResult,
    format_decimal_6,
)
from modelwatch.providers.schemas import (
    CanonicalCapabilities,
    CanonicalModelRecord,
    CanonicalPricing,
    LifecycleStatus,
    ProviderName,
)

DEEPINFRA_MODELS_API_URL = "https://api.deepinfra.com/models/list"
DEEPINFRA_PARSER_VERSION = "deepinfra-api-v1"
_CENTS_PER_TOKEN_TO_USD_PER_1M = Decimal("10000")


def _cents_per_token_to_usd_1m(value: object) -> Decimal | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    dec = Decimal(str(value))
    if not dec.is_finite() or dec < 0:
        return None
    return dec * _CENTS_PER_TOKEN_TO_USD_PER_1M


def parse_deepinfra_models(
    payload: object,
    *,
    fetched_at: datetime,
) -> list[CanonicalModelRecord]:
    """Parse ``GET https://api.deepinfra.com/models/list`` JSON payload."""
    if not isinstance(payload, list):
        return []
    now_ts = fetched_at.timestamp()
    records: dict[str, CanonicalModelRecord] = {}

    for item in payload:
        if not isinstance(item, dict):
            continue
        if item.get("private"):
            continue
        if item.get("type") != "text-generation":
            continue
        model_id = item.get("model_name")
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        mid = model_id.strip()

        pricing_raw = item.get("pricing")
        prompt_dec: Decimal | None = None
        completion_dec: Decimal | None = None
        cache_read: str | None = None
        cache_write: str | None = None
        if isinstance(pricing_raw, dict) and pricing_raw.get("type") == "tokens":
            prompt_dec = _cents_per_token_to_usd_1m(
                pricing_raw.get("cents_per_input_token")
            )
            completion_dec = _cents_per_token_to_usd_1m(
                pricing_raw.get("cents_per_output_token")
            )
            cached_frac = pricing_raw.get("rate_per_input_token_cached")
            if (
                prompt_dec is not None
                and isinstance(cached_frac, (int, float))
                and not isinstance(cached_frac, bool)
                and cached_frac >= 0
            ):
                cache_read = format_decimal_6(prompt_dec * Decimal(str(cached_frac)))
            cw_frac = pricing_raw.get("rate_per_input_token_cache_write")
            if (
                prompt_dec is not None
                and isinstance(cw_frac, (int, float))
                and not isinstance(cw_frac, bool)
                and cw_frac >= 0
            ):
                cache_write = format_decimal_6(prompt_dec * Decimal(str(cw_frac)))

        tags_raw = item.get("tags")
        tags = (
            {str(t).strip().lower() for t in tags_raw if isinstance(t, str)}
            if isinstance(tags_raw, list)
            else set()
        )
        max_tokens = item.get("max_tokens")
        reasoning: bool | None = None
        if "reasoning" in tags:
            reasoning = True
        elif "non-reasoning" in tags:
            reasoning = False

        raw_dep = item.get("deprecated")
        lifecycle_status: LifecycleStatus = "active"
        deprecation_date: str | None = None
        sunset_date: str | None = None
        if (
            isinstance(raw_dep, (int, float))
            and not isinstance(raw_dep, bool)
            and raw_dep > 0
        ):
            dep_dt = datetime.fromtimestamp(float(raw_dep), tz=UTC)
            dep_iso = dep_dt.date().isoformat()
            deprecation_date = dep_iso
            if float(raw_dep) <= now_ts:
                lifecycle_status = "delisted"
                sunset_date = dep_iso
            else:
                lifecycle_status = "sunset_scheduled"
                sunset_date = dep_iso
        elif raw_dep is True:
            lifecycle_status = "deprecated"

        replaced_by = item.get("replaced_by")
        replacement_id = (
            replaced_by.strip()
            if isinstance(replaced_by, str) and replaced_by.strip()
            else None
        )

        records[mid] = CanonicalModelRecord(
            provider="deepinfra",
            model_id=mid,
            family_key=mid.lower(),
            pricing=CanonicalPricing(
                prompt=format_decimal_6(prompt_dec) if prompt_dec is not None else None,
                completion=(
                    format_decimal_6(completion_dec)
                    if completion_dec is not None
                    else None
                ),
                cache_read=cache_read,
                cache_write=cache_write,
            ),
            capabilities=CanonicalCapabilities(
                tools=True if "tools" in tags else None,
                structured_outputs=True if "structured-output" in tags else None,
                vision=True if "multimodal" in tags else None,
                reasoning=reasoning,
                context_length=(
                    int(max_tokens)
                    if isinstance(max_tokens, int)
                    and not isinstance(max_tokens, bool)
                    and max_tokens > 0
                    else None
                ),
            ),
            lifecycle_status=lifecycle_status,
            deprecation_date=deprecation_date,
            sunset_date=sunset_date,
            replacement_model_id=replacement_id,
            source_url=DEEPINFRA_MODELS_API_URL,
            source_kind="public_api",
            fetched_at=fetched_at,
        )
    return [records[k] for k in sorted(records)]


class DeepInfraAdapter:
    name: ProviderName = "deepinfra"
    tier = 3
    parser_version = DEEPINFRA_PARSER_VERSION

    async def fetch(
        self,
        client: httpx.AsyncClient,
        *,
        api_key: str | None = None,
        now: datetime | None = None,
    ) -> ProviderFetchResult:
        del api_key
        fetched_at = now or datetime.now(UTC)
        errors: list[str] = []
        records: list[CanonicalModelRecord] = []

        try:
            resp = await client.get(
                DEEPINFRA_MODELS_API_URL,
                headers={"User-Agent": USER_AGENT},
            )
            resp.raise_for_status()
            records = parse_deepinfra_models(resp.json(), fetched_at=fetched_at)
        except Exception as exc:
            errors.append(f"deepinfra_api: {exc}")

        return ProviderFetchResult(
            provider="deepinfra",
            parser_version=self.parser_version,
            fetched_at=fetched_at,
            records=records,
            errors=errors,
            source_kinds=["public_api"] if records else [],
        )
