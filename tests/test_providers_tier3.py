# ruff: noqa: E501
import asyncio
import json
from datetime import UTC, date, datetime
from pathlib import Path

import httpx

from modelwatch.policy import (
    ModelPolicy,
    PolicyConfig,
    evaluate_policy,
    parse_direct_provider_ref,
)
from modelwatch.providers.deepinfra import (
    DEEPINFRA_MODELS_API_URL,
    DeepInfraAdapter,
    parse_deepinfra_models,
)
from modelwatch.providers.fireworks import (
    FIREWORKS_PRICING_MD_URL,
    FireworksAdapter,
    parse_fireworks_pricing_md,
)
from modelwatch.providers.runner import ALL_ADAPTERS, TIER3_ADAPTERS
from modelwatch.providers.together import (
    TOGETHER_DEPRECATIONS_MD_URL,
    TOGETHER_MODELS_MD_URL,
    TogetherAdapter,
    merge_together_records,
    parse_together_deprecations_md,
    parse_together_models_md,
)

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)


def test_together_parsers_and_merge() -> None:
    models_md = """
## Chat models

| Organization | Model name | API model string | Context length | Input pricing (per 1M tokens) | Cached input pricing (per 1M tokens) | Output pricing (per 1M tokens) | Quantization | Function calling | Structured outputs |
| :- | :- | :- | :- | :- | :- | :- | :- | :- | :- |
| DeepSeek | DeepSeek V4.1 Flash | deepseek-ai/DeepSeek-V4.1-Flash | 1000000 | \\$0.30 | \\$0.006 | \\$1.20 | FP8 | Yes | Yes |
| DeepSeek | DeepSeek V4.1 Flash Fast | deepseek-ai/DeepSeek-V4.1-Flash-fast | 1000000 | \\$0.60 | \\$0.012 | \\$2.40 | FP8 | Yes | Yes |
| Prism ML | Ternary Bonsai 27B | Prism-ML/Ternary-Bonsai-27B | 262144 | Free | - | Free | - | Yes | Yes |

## Vision models

| Organization | Model name | API model string | Context length | Input pricing (per 1M tokens) | Output pricing (per 1M tokens) |
| :- | :- | :- | :- | :- | :- |
| Qwen | Qwen3.5 9B | Qwen/Qwen3.5-9B | 262144 | \\$0.17 | \\$0.25 |
"""
    dep_md = """
## Active model redirects

| Original model | Redirects to | Notes |
| :- | :- | :- |
| `DeepSeek-V3` | `DeepSeek-V3.1` | Upgraded |

## Scheduled deprecations

| Removal date | Model | Recommended replacement | Supported by on-demand dedicated endpoints |
| :- | :- | :- | :- |
| 2027-01-04 | `Qwen/Qwen3.8-Flash` | `Qwen/Qwen3.5-9B` | No |
| 2026-11-01 | `Old/Model` | | No |
"""
    docs_models, models_cs = parse_together_models_md(models_md)
    deps, dep_cs = parse_together_deprecations_md(dep_md, today_iso="2026-12-29")
    assert models_cs and dep_cs
    assert "deepseek-ai/DeepSeek-V4.1-Flash-fast" not in docs_models

    records = {
        r.model_id: r
        for r in merge_together_records(
            api_models=[],
            docs_models=docs_models,
            deprecations=deps,
            fetched_at=NOW,
        )
    }
    ds = records["deepseek-ai/DeepSeek-V4.1-Flash"]
    assert ds.pricing.prompt == "0.300000"
    assert ds.pricing.cache_read == "0.006000"
    assert ds.pricing.completion == "1.200000"
    assert ds.capabilities.tools is True
    assert ds.capabilities.structured_outputs is True
    assert ds.capabilities.context_length == 1_000_000
    assert records["Prism-ML/Ternary-Bonsai-27B"].pricing.prompt == "0.000000"
    assert records["Qwen/Qwen3.5-9B"].capabilities.vision is True
    assert records["Qwen/Qwen3.8-Flash"].lifecycle_status == "sunset_scheduled"
    assert records["Qwen/Qwen3.8-Flash"].replacement_model_id == "Qwen/Qwen3.5-9B"
    assert records["Old/Model"].lifecycle_status == "delisted"
    assert records["DeepSeek-V3"].lifecycle_status == "deprecated"


def test_fireworks_pricing_md_filters_variants_and_keeps_us_region() -> None:
    md = """
## Text and vision models

| Model | Standard | Priority | Spot |
| - | - | - | - |
| [Kimi K3](https://app.fireworks.ai/models/fireworks/kimi-k3) | \\$3.00 / \\$0.30 / \\$15.00 | \\$3.75 / \\$0.375 / \\$18.75 | \\$1.50 / \\$0.15 / \\$7.50 |
| [Kimi K3 Fast](https://app.fireworks.ai/models/fireworks/kimi-k3) | \\$4.50 / \\$0.45 / \\$22.50 | — | — |
| [Kimi K3 (US)](https://app.fireworks.ai/models/fireworks/kimi-k3) | \\$4.50 / \\$0.45 / \\$22.50 | \\$5.625 / \\$0.5625 / \\$28.125 | \\$2.25 / \\$0.225 / \\$11.25 |
"""
    entries, cs = parse_fireworks_pricing_md(md)
    assert cs
    assert len(entries) == 2
    default_entry = entries[(None, "accounts/fireworks/models/kimi-k3")]
    us_entry = entries[("us", "accounts/fireworks/models/kimi-k3")]
    assert default_entry.prompt == "3.000000"
    assert default_entry.cache_read == "0.300000"
    assert default_entry.completion == "15.000000"
    assert us_entry.prompt == "4.500000"
    assert us_entry.region == "us"


def test_deepinfra_models_parser() -> None:
    payload = [
        {
            "model_name": "anthropic/claude-opus-4-7",
            "type": "text-generation",
            "private": False,
            "max_tokens": 1_000_000,
            "deprecated": None,
            "replaced_by": None,
            "pricing": {
                "type": "tokens",
                "cents_per_input_token": 0.0005,
                "cents_per_output_token": 0.0025,
                "rate_per_input_token_cached": 0.1,
            },
            "tags": ["tools", "structured-output", "multimodal", "reasoning"],
        },
        {
            "model_name": "meta-llama/Meta-Llama-3-70B-Instruct",
            "type": "text-generation",
            "private": False,
            "max_tokens": 8192,
            "deprecated": 1_700_000_000,
            "replaced_by": "meta-llama/Llama-3.3-70B-Instruct-Turbo",
            "pricing": {
                "type": "tokens",
                "cents_per_input_token": 0.00003,
                "cents_per_output_token": 0.00004,
            },
            "tags": ["tools", "non-reasoning"],
        },
        {
            "model_name": "openai/whisper-large-v3",
            "type": "automatic-speech-recognition",
            "private": False,
            "pricing": {"type": "seconds"},
        },
    ]
    records = {r.model_id: r for r in parse_deepinfra_models(payload, fetched_at=NOW)}
    assert set(records) == {
        "anthropic/claude-opus-4-7",
        "meta-llama/Meta-Llama-3-70B-Instruct",
    }
    opus = records["anthropic/claude-opus-4-7"]
    assert opus.pricing.prompt == "5.000000"
    assert opus.pricing.completion == "25.000000"
    assert opus.pricing.cache_read == "0.500000"
    assert opus.capabilities.tools is True
    assert opus.capabilities.structured_outputs is True
    assert opus.capabilities.vision is True
    assert opus.capabilities.reasoning is True
    llama = records["meta-llama/Meta-Llama-3-70B-Instruct"]
    assert llama.lifecycle_status == "delisted"
    assert llama.capabilities.reasoning is False
    assert llama.replacement_model_id == "meta-llama/Llama-3.3-70B-Instruct-Turbo"


def test_tier3_adapters_registered_and_mock_fetch() -> None:
    assert set(TIER3_ADAPTERS) == {"together", "fireworks", "deepinfra"}
    assert set(TIER3_ADAPTERS).issubset(ALL_ADAPTERS)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == TOGETHER_MODELS_MD_URL:
            return httpx.Response(
                200,
                text="## Chat models\n| Model name | API model string |\n| :- | :- |\n| A | `a/b` |\n",
            )
        if url == TOGETHER_DEPRECATIONS_MD_URL:
            return httpx.Response(200, text="")
        if url == FIREWORKS_PRICING_MD_URL:
            return httpx.Response(
                200,
                text="| Model | Standard |\n| - | - |\n| [X](https://app.fireworks.ai/models/fireworks/x) | $1 / $0.1 / $2 |\n",
            )
        if url == DEEPINFRA_MODELS_API_URL:
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            t_res = await TogetherAdapter().fetch(client, now=NOW)
            f_res = await FireworksAdapter().fetch(client, now=NOW)
            d_res = await DeepInfraAdapter().fetch(client, now=NOW)
            assert t_res.errors == [] and len(t_res.records) == 1
            assert f_res.errors == [] and len(f_res.records) == 1
            assert d_res.errors == []

    asyncio.run(_run())


def test_modelwatch_check_evaluates_direct_providers_and_region_parity(
    tmp_path: Path,
) -> None:
    assert parse_direct_provider_ref("anthropic/claude-sonnet-4") is None
    assert parse_direct_provider_ref("openai/gpt-4o:free") is None
    assert parse_direct_provider_ref("openai:gpt-5.4") == ("openai", "gpt-5.4")
    assert parse_direct_provider_ref(
        "bedrock:us-east-1:anthropic.claude-3-sonnet-20240229-v1:0"
    ) == ("bedrock", "us-east-1:anthropic.claude-3-sonnet-20240229-v1:0")

    providers_dir = tmp_path / "providers"
    providers_dir.mkdir()
    (providers_dir / "openai.json").write_text(
        json.dumps(
            {
                "provider": "openai",
                "models": [
                    {
                        "provider": "openai",
                        "model_id": "gpt-5.4",
                        "pricing": {"prompt": "5.000000", "completion": "20.000000"},
                        "capabilities": {"tools": True, "vision": False},
                        "lifecycle_status": "sunset_scheduled",
                        "sunset_date": "2027-01-10",
                        "replacement_model_id": "gpt-5.5",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (providers_dir / "bedrock.json").write_text(
        json.dumps(
            {
                "provider": "bedrock",
                "models": [
                    {
                        "provider": "bedrock",
                        "model_id": "anthropic.claude-3-sonnet-20240229-v1:0",
                        "region": "us-east-1",
                        "pricing": {"prompt": "3.000000", "completion": "15.000000"},
                        "capabilities": {},
                        "lifecycle_status": "delisted",
                        "sunset_date": "2026-12-01",
                    },
                    {
                        "provider": "bedrock",
                        "model_id": "anthropic.claude-3-sonnet-20240229-v1:0",
                        "region": "eu-central-1",
                        "pricing": {"prompt": "3.300000", "completion": "16.500000"},
                        "capabilities": {},
                        "lifecycle_status": "active",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    config = PolicyConfig(
        feed=str(tmp_path),
        models=[
            ModelPolicy(
                id="openai:gpt-5.4",
                max_prompt_per_m="3.00",  # type: ignore[arg-type]
                require_parameters=["tools", "vision"],
                warn_expiration_days=30,
            ),
            ModelPolicy(
                id="bedrock:us-east-1:anthropic.claude-3-sonnet-20240229-v1:0",
            ),
            ModelPolicy(id="openai:does-not-exist"),
            ModelPolicy(id="together:missing-catalog"),
        ],
    )
    findings = evaluate_policy(config, today=date(2026, 12, 29), no_cache=True)
    by_code = {(f.model_id, f.code): f for f in findings}

    assert ("openai:gpt-5.4", "price_ceiling") in by_code
    assert ("openai:gpt-5.4", "missing_parameter") in by_code
    assert "vision" in by_code[("openai:gpt-5.4", "missing_parameter")].message
    assert ("openai:gpt-5.4", "expiration_soon") in by_code
    assert "gpt-5.5" in by_code[("openai:gpt-5.4", "expiration_soon")].message

    bedrock_key = (
        "bedrock:us-east-1:anthropic.claude-3-sonnet-20240229-v1:0",
        "expired",
    )
    assert bedrock_key in by_code
    assert "eu-central-1" in by_code[bedrock_key].message

    assert ("openai:does-not-exist", "model_missing") in by_code
    assert ("together:missing-catalog", "model_missing") in by_code
