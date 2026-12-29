# ruff: noqa: E501
import asyncio
from datetime import UTC, datetime

import httpx

from modelwatch.providers.anthropic import (
    anthropic_display_name_to_slug,
    anthropic_family_key,
    merge_anthropic_records,
    parse_anthropic_deprecations_md,
    parse_anthropic_models_api,
    parse_anthropic_pricing_md,
)
from modelwatch.providers.base import parse_date_string, parse_usd_per_million
from modelwatch.providers.google import (
    CLOUD_BILLING_GEMINI_SKUS_URL,
    GOOGLE_DEPRECATIONS_URL,
    GOOGLE_MODELS_API_URL,
    GOOGLE_PRICING_URL,
    GoogleAdapter,
    google_family_key,
    merge_google_records,
    parse_gemini_billing_skus,
    parse_google_deprecations_md,
    parse_google_models_api,
    parse_google_pricing_md,
)
from modelwatch.providers.openai import (
    merge_openai_records,
    openai_family_key,
    parse_openai_deprecations_md,
    parse_openai_models_api,
    parse_openai_pricing_md,
)
from modelwatch.providers.openrouter import model_snapshot_to_canonical
from modelwatch.schemas import (
    ModelArchitecture,
    ModelPricing,
    ModelSnapshot,
    TopProviderInfo,
)

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)


def test_base_parsers() -> None:
    assert parse_usd_per_million("$3.50 / MTok") == "3.500000"
    assert parse_usd_per_million("Free of charge") == "0.000000"
    assert parse_usd_per_million("Not available") is None
    assert parse_usd_per_million("-") is None
    assert parse_date_string("**Jan 14, 2027**") == "2027-01-14"
    assert parse_date_string("Not sooner than November 9, 2027") is None
    assert parse_date_string("2026-12-15") == "2026-12-15"


def test_openai_parsers_and_merge() -> None:
    dep_md = """
## Upcoming deprecations

| Shutdown date | Affected model | Status | Recommended replacement | Notice date |
| --- | --- | --- | --- | --- |
| **Jan 14, 2027** | `gpt-4.1`, `gpt-4.1-2025-04-14` | Deprecated | `gpt-6-luna` | Oct 14, 2026 |

## Past deprecations

| Shutdown date | Affected model or feature | Listed replacement | Notice date |
| --- | --- | --- | --- |
| Jan 4, 2024 | `/v1/edits` endpoint | `/v1/chat/completions` | Jul 6, 2023 |
| Jun 1, 2025 | `gpt-3.5-turbo-0301` | `gpt-4.1-mini` | Jan 1, 2025 |
"""
    price_md = """
### Standard pricing data

| Model | Short context input | Short context output | Short context cached input | Short context 30m write | Short context 12h write | Long context input | Long context output | Long context cached input | Long context 30m write | Long context 12h write |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| gpt-5.4 (<272K context length) | $2.50 | $15.00 | $0.25 | - | - | $5.00 | $22.50 | $0.50 | - | - |

| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-4.1 | $2.00 | $8.00 | $0.50 |

### Batch pricing data

#### Batch

| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-4.1 | $1.00 | $4.00 | $0.25 |
"""
    api_models = parse_openai_models_api(
        {
            "data": [
                {"id": "gpt-5.4", "shutdown_date": "2027-04-01"},
                {"id": "gpt-4.1"},
                {"id": "gpt-old", "shutdown_date": "2026-11-01"},
            ]
        }
    )
    deps, dep_checksum = parse_openai_deprecations_md(dep_md)
    pricing, price_checksum = parse_openai_pricing_md(price_md)
    assert dep_checksum and price_checksum
    assert "/v1/edits" not in deps
    assert "gpt-3.5-turbo-0301" in deps
    assert deps["gpt-3.5-turbo-0301"].lifecycle_status == "delisted"
    assert openai_family_key("gpt-4.1-2025-04-14") == "gpt-4.1"

    records = {
        r.model_id: r
        for r in merge_openai_records(
            api_models=api_models,
            deprecations=deps,
            pricing=pricing,
            fetched_at=NOW,
        )
    }
    assert records["gpt-4.1"].lifecycle_status == "sunset_scheduled"
    assert records["gpt-4.1"].sunset_date == "2027-01-14"
    assert records["gpt-4.1"].replacement_model_id == "gpt-6-luna"
    assert records["gpt-4.1"].pricing.batch_prompt == "1.000000"
    assert records["gpt-4.1-2025-04-14"].pricing.prompt == "2.000000"
    assert records["gpt-5.4"].pricing.long_context_tiers[0].min_prompt_tokens == 272_000
    assert records["gpt-5.4"].pricing.long_context_tiers[0].completion == "22.500000"
    assert records["gpt-5.4"].source_kind == "public_api"
    assert records["gpt-5.4"].lifecycle_status == "sunset_scheduled"
    assert records["gpt-5.4"].sunset_date == "2027-04-01"
    assert records["gpt-old"].lifecycle_status == "delisted"
    assert records["gpt-old"].sunset_date == "2026-11-01"


def test_anthropic_parsers_and_merge() -> None:
    dep_md = """
## Model status

| API model name | Current state | Deprecated | Tentative retirement date |
| :--- | :--- | :--- | :--- |
| claude-opus-4-5-20251101 | Deprecated | November 23, 2026 | January 22, 2027 |
| claude-haiku-5-5 | Active | N/A | Not sooner than October 7, 2027 |
| claude-3-haiku-20240307 | Retired | February 19, 2026 | April 20, 2026 |

## Deprecation history

### 2026-11-23: Claude Opus 4.5 model

| Retirement date | Deprecated model | Recommended replacement |
| --- | --- | --- |
| January 22, 2027 | `claude-opus-4-5-20251101` | `claude-opus-5-6` or `claude-opus-5-5` |
"""
    price_md = """
## Model pricing

| Model | Base input tokens | 5m cache writes | 1h cache writes | Cache hits and refreshes | Output tokens |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Claude Opus 4.5 | $5 / MTok | $6.25 / MTok | $10 / MTok | $0.50 / MTok | $25 / MTok |
| Claude Haiku 5.5 (for prompts up to 100,000 tokens) | $0.10 / MTok | $0.125 / MTok | $0.20 / MTok | $0.01 / MTok | $0.50 / MTok |
| Claude Haiku 5.5 (for prompts over 100,000 tokens) | $0.50 / MTok | $0.625 / MTok | $1 / MTok | $0.05 / MTok | $2.50 / MTok |

## Feature-specific pricing

### Batch processing

| Model | Batch input | Batch output |
| :--- | :--- | :--- |
| Claude Opus 4.5 | $2.50 / MTok | $12.50 / MTok |
| Claude Haiku 5.5 (for prompts up to 100,000 tokens) | $0.05 / MTok | $0.25 / MTok |
| Claude Haiku 5.5 (for prompts over 100,000 tokens) | $0.25 / MTok | $1.25 / MTok |
"""
    assert anthropic_display_name_to_slug(
        "Claude Haiku 5.5 (for prompts over 100,000 tokens)"
    ) == ("claude-haiku-5-5", 100_000)
    assert anthropic_family_key("claude-opus-4-5-20251101") == "claude-opus-4-5"

    api_models = parse_anthropic_models_api(
        {
            "data": [
                {
                    "id": "claude-opus-4-5-20251101",
                    "display_name": "Claude Opus 4.5",
                    "lifecycle": "deprecated",
                    "deprecated_at": "2026-11-23T00:00:00Z",
                    "retires_at": "2027-01-22T00:00:00Z",
                    "max_input_tokens": 200_000,
                    "max_tokens": 64_000,
                    "capabilities": {
                        "structured_outputs": {"supported": True},
                        "image_input": {"supported": True},
                        "thinking": {"supported": True},
                    },
                },
                {
                    "id": "claude-3-haiku-20240307",
                    "display_name": "Claude 3 Haiku",
                    "lifecycle": "retired",
                },
            ],
        },
    )
    deps, dep_cs = parse_anthropic_deprecations_md(dep_md)
    pricing, price_cs = parse_anthropic_pricing_md(price_md)
    assert dep_cs and price_cs

    records = {
        r.model_id: r
        for r in merge_anthropic_records(
            api_models=api_models,
            deprecations=deps,
            pricing=pricing,
            fetched_at=NOW,
        )
    }
    opus = records["claude-opus-4-5-20251101"]
    assert opus.lifecycle_status == "sunset_scheduled"
    assert opus.deprecation_date == "2026-11-23"
    assert opus.sunset_date == "2027-01-22"
    assert opus.replacement_model_id == "claude-opus-5-6"
    assert opus.pricing.prompt == "5.000000"
    assert opus.pricing.cache_write_1h == "10.000000"
    assert opus.pricing.batch_prompt == "2.500000"
    assert opus.display_name == "Claude Opus 4.5"
    assert opus.capabilities.context_length == 200_000
    assert opus.capabilities.max_output_tokens == 64_000
    assert opus.capabilities.structured_outputs is True
    assert opus.capabilities.vision is True
    assert opus.capabilities.reasoning is True

    haiku = records["claude-haiku-5-5"]
    assert haiku.pricing.prompt == "0.100000"
    assert haiku.pricing.batch_prompt == "0.050000"
    assert haiku.pricing.long_context_tiers[0].min_prompt_tokens == 100_000
    assert haiku.pricing.long_context_tiers[0].completion == "2.500000"
    assert records["claude-3-haiku-20240307"].lifecycle_status == "delisted"


def test_google_parsers_skip_priority_tier_and_mark_past_sunset_delisted() -> None:
    dep_md = """
## Gemini 4 models {#gemini-4}

<table>
<thead><tr><th>Model</th><th>Release date</th><th>Shutdown date</th><th>Recommended replacement</th></tr></thead>
<tbody>
<tr><td>`gemini-4-carbon`</td><td>Nov 1, 2026</td><td>No earlier than Nov 1, 2027</td><td>-</td></tr>
</tbody>
</table>

### Deprecated models {#gemini-4-deprecated}

<table>
<thead><tr><th>Model</th><th>Release date</th><th>Shutdown date</th><th>Recommended replacement</th></tr></thead>
<tbody>
<tr><td>`gemini-4-argon`</td><td>Oct 13, 2026</td><td>December 15, 2026</td><td>`gemini-4-carbon`</td></tr>
<tr><td>`gemini-future`</td><td>Oct 13, 2026</td><td>March 15, 2027</td><td>`gemini-4-carbon`</td></tr>
</tbody>
</table>
"""
    price_md = """
## Gemini 3.1 Pro Preview {#gemini-3.1-pro-preview}

*[`gemini-3.1-pro-preview`](/docs/models/gemini-3.1-pro-preview)*

Standard
<table>
<thead><tr><th>Feature</th><th>Free Tier</th><th>Paid Tier, per 1M tokens in USD</th></tr></thead>
<tbody>
<tr><td>Input price</td><td>Not available</td><td>$2.00, prompts <= 200k tokens $4.00, prompts > 200k tokens</td></tr>
<tr><td>Output price (including thinking tokens)</td><td>Not available</td><td>$12.00, prompts <= 200k tokens $18.00, prompts > 200k</td></tr>
<tr><td>Context caching price</td><td>Not available</td><td>$0.20, prompts <= 200k tokens $0.40, prompts > 200k</td></tr>
</tbody>
</table>

Batch
<table>
<thead><tr><th>Feature</th><th>Free Tier</th><th>Paid Tier, per 1M tokens in USD</th></tr></thead>
<tbody>
<tr><td>Input price</td><td>Not available</td><td>$1.00, prompts <= 200k tokens $2.00, prompts > 200k tokens</td></tr>
<tr><td>Output price</td><td>Not available</td><td>$6.00, prompts <= 200k tokens $9.00, prompts > 200k</td></tr>
</tbody>
</table>

Priority
<table>
<thead><tr><th>Feature</th><th>Free Tier</th><th>Paid Tier, per 1M tokens in USD</th></tr></thead>
<tbody>
<tr><td>Input price</td><td>Not available</td><td>$3.60, prompts <= 200k tokens $7.20, prompts > 200k tokens</td></tr>
<tr><td>Output price</td><td>Not available</td><td>$21.60, prompts <= 200k tokens $32.40, prompts > 200k</td></tr>
</tbody>
</table>
"""
    api_models = parse_google_models_api(
        {
            "models": [
                {
                    "name": "models/gemini-3.1-pro-preview",
                    "displayName": "Gemini 3.1 Pro Preview",
                    "inputTokenLimit": 1_048_576,
                    "outputTokenLimit": 65_536,
                    "thinking": True,
                },
            ],
        },
    )
    assert google_family_key("models/gemini-2.5-pro-001") == "gemini-2.5-pro"

    deps, dep_cs = parse_google_deprecations_md(dep_md)
    pricing, price_cs = parse_google_pricing_md(price_md)
    assert dep_cs and price_cs

    records = {
        r.model_id: r
        for r in merge_google_records(
            api_models=api_models,
            deprecations=deps,
            pricing=pricing,
            fetched_at=NOW,
        )
    }
    pro = records["gemini-3.1-pro-preview"]
    assert pro.pricing.prompt == "2.000000"
    assert pro.pricing.completion == "12.000000"
    assert pro.pricing.cache_read == "0.200000"
    assert pro.pricing.batch_prompt == "1.000000"
    assert pro.pricing.batch_completion == "6.000000"
    assert pro.pricing.long_context_tiers[0].min_prompt_tokens == 200_000
    assert pro.pricing.long_context_tiers[0].prompt == "4.000000"
    assert pro.capabilities.context_length == 1_048_576
    assert pro.capabilities.max_output_tokens == 65_536
    assert pro.capabilities.reasoning is True

    assert records["gemini-4-argon"].lifecycle_status == "delisted"
    assert records["gemini-future"].lifecycle_status == "sunset_scheduled"


def test_openrouter_snapshot_to_canonical_handles_router_variable_pricing() -> None:
    snapshot = ModelSnapshot(
        id="openrouter/auto",
        canonical_slug="openrouter/auto",
        name="Auto Router",
        created=1_700_000_000,
        context_length=128_000,
        architecture=ModelArchitecture(
            input_modalities=["text", "image"],
            output_modalities=["text"],
        ),
        pricing=ModelPricing(prompt="-1", completion="-1"),
        top_provider=TopProviderInfo(
            context_length=128_000,
            is_moderated=False,
            max_completion_tokens=16_384,
        ),
        supported_parameters=["tools", "structured_outputs"],
        expiration_date="2027-03-01",
    )
    record = model_snapshot_to_canonical(snapshot, fetched_at=NOW)
    assert record.provider == "openrouter"
    assert record.pricing.prompt is None
    assert record.pricing.completion is None
    assert record.capabilities.tools is True
    assert record.capabilities.vision is True
    assert record.lifecycle_status == "sunset_scheduled"
    assert record.sunset_date == "2027-03-01"


def test_google_cloud_billing_api_skips_docs_pricing(monkeypatch: object) -> None:
    skus: list[dict[str, object]] = [
        {
            "description": "Generate content input token count gemini 4 argon text",
            "category": {"usageType": "OnDemand"},
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnitDescription": "count",
                        "tieredRates": [{"unitPrice": {"units": "0", "nanos": 4000}}],
                    }
                }
            ],
        },
        {
            "description": "Generate content input token count gemini 4 argon text priority",
            "category": {"usageType": "OnDemand"},
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnitDescription": "count",
                        "tieredRates": [{"unitPrice": {"units": "0", "nanos": 7200}}],
                    }
                }
            ],
        },
        {
            "description": "Generate content input token count gemini 4 argon text batch",
            "category": {"usageType": "OnDemand"},
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnitDescription": "count",
                        "tieredRates": [{"unitPrice": {"units": "0", "nanos": 2000}}],
                    }
                }
            ],
        },
        {
            "description": "Generate content input token count gemini 4 argon text batch caching",
            "category": {"usageType": "OnDemand"},
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnitDescription": "count",
                        "tieredRates": [{"unitPrice": {"units": "0", "nanos": 100}}],
                    }
                }
            ],
        },
        {
            "description": "Generate content cached input token count gemini 4 argon text",
            "category": {"usageType": "OnDemand"},
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnitDescription": "count",
                        "tieredRates": [{"unitPrice": {"units": "0", "nanos": 200}}],
                    }
                }
            ],
        },
        {
            "description": "BatchGenerate_content text output token count for gemini 3 pro long",
            "category": {"usageType": "OnDemand"},
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnitDescription": "count",
                        "tieredRates": [{"unitPrice": {"units": "0", "nanos": 9000}}],
                    }
                }
            ],
        },
        {
            "description": "BatchGenerate_content_output_token_count_gemini_3_pro_short_text",
            "category": {"usageType": "OnDemand"},
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnitDescription": "count",
                        "tieredRates": [{"unitPrice": {"units": "0", "nanos": 6000}}],
                    }
                }
            ],
        },
        {
            "description": "Generate_content text input token count for gemini 3 pro short",
            "category": {"usageType": "OnDemand"},
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnitDescription": "count",
                        "tieredRates": [{"unitPrice": {"units": "0", "nanos": 2000}}],
                    }
                }
            ],
        },
        {
            "description": "GenerateContent input token count for Gemini 1.5 Pro when input is up to 128k tokens",
            "category": {"usageType": "OnDemand"},
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnitDescription": "count",
                        "tieredRates": [{"unitPrice": {"units": "0", "nanos": 1250}}],
                    }
                }
            ],
        },
        {
            "description": "GenerateContent input token count for Gemini 1.5 Pro when input is longer than 128k tokens",
            "category": {"usageType": "OnDemand"},
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnitDescription": "count",
                        "tieredRates": [{"unitPrice": {"units": "0", "nanos": 2500}}],
                    }
                }
            ],
        },
    ]
    parsed = parse_gemini_billing_skus(skus)
    assert parsed["gemini-4-argon"].prompt == "4.000000"
    assert parsed["gemini-4-argon"].batch_prompt == "2.000000"
    assert parsed["gemini-4-argon"].cache_read == "0.200000"
    assert parsed["gemini-3-pro"].prompt == "2.000000"
    assert parsed["gemini-3-pro"].batch_completion == "6.000000"
    assert parsed["gemini-1.5-pro"].prompt == "1.250000"
    assert parsed["gemini-1.5-pro"].long_context_tiers[0].min_prompt_tokens == 128_000
    assert parsed["gemini-1.5-pro"].long_context_tiers[0].prompt == "2.500000"

    monkeypatch.setenv("GCP_BILLING_API_KEY", "gcp-key")  # type: ignore[attr-defined]
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        if url.startswith(GOOGLE_MODELS_API_URL):
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "models/gemini-3-pro-preview",
                            "displayName": "Gemini 3 Pro Preview",
                        }
                    ]
                },
            )
        if url.startswith(CLOUD_BILLING_GEMINI_SKUS_URL):
            assert request.headers.get("x-goog-api-key") == "gcp-key"
            return httpx.Response(200, json={"skus": skus})
        if url == GOOGLE_DEPRECATIONS_URL:
            return httpx.Response(200, text="# Deprecations\n")
        if url == GOOGLE_PRICING_URL:
            raise AssertionError(
                "pricing.md should be skipped when Billing API succeeds"
            )
        return httpx.Response(404)

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await GoogleAdapter().fetch(client, api_key="gem-key", now=NOW)
            assert result.errors == []
            by_id = {r.model_id: r for r in result.records}
            assert by_id["gemini-3-pro-preview"].pricing.prompt == "2.000000"
            assert by_id["gemini-3-pro-preview"].pricing.batch_completion == "6.000000"
            assert by_id["gemini-4-argon"].source_kind == "public_api"

    asyncio.run(_run())
    assert GOOGLE_PRICING_URL not in seen_urls
