# ruff: noqa: E501
import asyncio
from datetime import UTC, datetime
from pathlib import Path

import httpx

from modelwatch.providers.aws_sigv4 import sign_aws_request
from modelwatch.providers.azure import (
    AZURE_RETAIL_PRICES_URL,
    AZURE_RETIREMENTS_URL,
    AzureAdapter,
    merge_azure_records,
    parse_azure_retail_items,
    parse_azure_retirements_html,
)
from modelwatch.providers.bedrock import (
    BEDROCK_PRICING_BASE_URL,
    BedrockAdapter,
    bedrock_model_id,
    entries_to_bedrock_records,
    parse_bedrock_foundation_models,
    parse_bedrock_region_offer,
)
from modelwatch.providers.runner import (
    TIER2_ADAPTERS,
    run_providers,
)
from modelwatch.providers.staging import evaluate_scrape_sanity
from modelwatch.providers.vertex import (
    CLOUD_BILLING_SERVICES_URL,
    VERTEX_PRICING_URL,
    VERTEX_VERSIONS_URL,
    VertexAdapter,
    find_vertex_billing_service_name,
    merge_vertex_records,
    parse_vertex_billing_skus,
    parse_vertex_pricing_html,
    parse_vertex_versions_html,
)

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)


def test_bedrock_prefers_regional_standard_and_normalizes_1k_tokens() -> None:
    payload: dict[str, object] = {
        "products": {
            "sku-global": {
                "attributes": {
                    "model": "Amazon Ergo 1.0",
                    "provider": "Amazon",
                    "inferenceType": "Input tokens global",
                    "usagetype": "USE1-amazon.ergo-1.0-mantle-input-tokens-global-standard",
                }
            },
            "sku-regional": {
                "attributes": {
                    "model": "Amazon Ergo 1.0",
                    "provider": "Amazon",
                    "inferenceType": "Input tokens",
                    "usagetype": "USE1-amazon.ergo-1.0-mantle-input-tokens-standard",
                }
            },
            "sku-out": {
                "attributes": {
                    "model": "Amazon Ergo 1.0",
                    "provider": "Amazon",
                    "inferenceType": "Output tokens",
                    "usagetype": "USE1-amazon.ergo-1.0-mantle-output-tokens-standard",
                }
            },
            "sku-skip-res": {
                "attributes": {
                    "model": "Amazon Ergo 1.0",
                    "provider": "Amazon",
                    "inferenceType": "Input tokens",
                    "usagetype": "USE1-MP:USE1_Reserved_1Month_InputTPM_Global-Units",
                }
            },
            "sku-lc": {
                "attributes": {
                    "model": "OpenAI GPT-5.4",
                    "provider": "OpenAI",
                    "feature": "On-demand Inference",
                    "inferenceType": "Input tokens",
                    "usagetype": "USE1-MP:USE1_input_tokens_long_ctx_standard-Units",
                }
            },
        },
        "terms": {
            "OnDemand": {
                "sku-global": {
                    "t": {
                        "priceDimensions": {
                            "d": {
                                "unit": "1K tokens",
                                "pricePerUnit": {"USD": "0.0010"},
                            }
                        }
                    }
                },
                "sku-regional": {
                    "t": {
                        "priceDimensions": {
                            "d": {
                                "unit": "1K tokens",
                                "pricePerUnit": {"USD": "0.0011"},
                            }
                        }
                    }
                },
                "sku-out": {
                    "t": {
                        "priceDimensions": {
                            "d": {
                                "unit": "1K tokens",
                                "pricePerUnit": {"USD": "0.0033"},
                            }
                        }
                    }
                },
                "sku-skip-res": {
                    "t": {
                        "priceDimensions": {
                            "d": {"unit": "1M tokens", "pricePerUnit": {"USD": "0.18"}}
                        }
                    }
                },
                "sku-lc": {
                    "t": {
                        "priceDimensions": {
                            "d": {"unit": "1M tokens", "pricePerUnit": {"USD": "5.00"}}
                        }
                    }
                },
            }
        },
    }
    entries = parse_bedrock_region_offer(payload, region="us-east-1")
    records = {
        r.canonical_key(): r
        for r in entries_to_bedrock_records(entries, fetched_at=NOW)
    }
    assert (
        bedrock_model_id("Anthropic", "Claude Sonnet 4.6")
        == "anthropic.claude-sonnet-4.6"
    )
    ergo = records["bedrock:us-east-1:amazon.ergo-1.0"]
    assert ergo.pricing.prompt == "1.100000"
    assert ergo.pricing.completion == "3.300000"
    assert ergo.region == "us-east-1"

    gpt = records["bedrock:us-east-1:openai.gpt-5.4"]
    assert gpt.pricing.long_context_tiers[0].prompt == "5.000000"


def test_vertex_tabpanel_parsing_skips_priority_and_strips_batch_region() -> None:
    versions_html = """
<table>
  <thead><tr><th>Model ID</th><th>Release date</th><th>Retirement date</th><th>Replacement model ID</th></tr></thead>
  <tbody>
    <tr><td>gemini-4-neon</td><td>Oct 13, 2026</td><td>October 13, 2027 or later</td><td></td></tr>
    <tr><td>gemini-old</td><td>Jan 1, 2025</td><td>December 1, 2026</td><td>gemini-4-neon</td></tr>
  </tbody>
</table>
<table>
  <thead><tr><th>Model ID</th><th>Release date</th><th>Retirement date</th><th>Recommended upgrade</th></tr></thead>
  <tbody>
    <tr><td>veo-3.0-generate-001</td><td>Jul 29, 2025</td><td>Jun 30, 2026</td><td>veo-3.1-generate-001</td></tr>
  </tbody>
</table>
"""
    pricing_html = """
<button role="tab" id="t0" track-metadata-eventdetail="Standard Model">Standard</button>
<button role="tab" id="t1" track-metadata-eventdetail="Priority">Priority</button>
<button role="tab" id="t2" track-metadata-eventdetail="Batch / Deferred">Batch</button>
<div role="tabpanel" aria-labelledby="t0">
  <table>
    <thead><tr><th>Model</th><th>Type</th><th>Region</th><th>Price (/1M tokens)</th><th>Price (/1M tokens) *Cache read</th><th>Price (/1M tokens)Cache write</th></tr></thead>
    <tbody>
      <tr><td>Gemini 4 Neon</td><td>Input (text, image, video, audio)</td><td>Global</td><td>$3.00</td><td>$0.15</td><td>$3.75</td></tr>
      <tr><td></td><td>Output (text)</td><td>Global</td><td>$15.00</td><td>N/A</td><td>N/A</td></tr>
    </tbody>
  </table>
</div>
<div role="tabpanel" aria-labelledby="t1">
  <table>
    <thead><tr><th>Model</th><th>Type</th><th>Region</th><th>Price (/1M tokens)</th><th>Price (/1M tokens) *Cache read</th><th>Price (/1M tokens)Cache write</th></tr></thead>
    <tbody>
      <tr><td>Gemini 4 Neon</td><td>Input (text, image, video, audio)</td><td>Global</td><td>$5.40</td><td>$0.27</td><td>$6.75</td></tr>
    </tbody>
  </table>
</div>
<div role="tabpanel" aria-labelledby="t2">
  <table>
    <thead><tr><th>Model</th><th>Type</th><th>Region</th><th>Price (/1M tokens)</th><th>Price (/1M tokens) *Cache read</th><th>Price (/1M tokens)Cache write</th></tr></thead>
    <tbody>
      <tr><td>Gemini 4 Neon</td><td>Input (text, image, video, audio)</td><td>Global (Batch)</td><td>$1.50</td><td>$0.075</td><td>$1.875</td></tr>
      <tr><td></td><td>Output (text)</td><td>Global (Batch)</td><td>$7.50</td><td>N/A</td><td>N/A</td></tr>
    </tbody>
  </table>
</div>
"""
    versions, ver_cs = parse_vertex_versions_html(
        versions_html,
        today_iso=NOW.date().isoformat(),
    )
    pricing, price_cs = parse_vertex_pricing_html(pricing_html)
    assert ver_cs and price_cs
    records = {
        r.canonical_key(): r
        for r in merge_vertex_records(
            versions=versions,
            pricing=pricing,
            fetched_at=NOW,
        )
    }
    neon = records["vertex:global:gemini-4-neon"]
    assert neon.pricing.prompt == "3.000000"
    assert neon.pricing.completion == "15.000000"
    assert neon.pricing.cache_read == "0.150000"
    assert neon.pricing.batch_prompt == "1.500000"
    assert neon.pricing.batch_completion == "7.500000"
    assert neon.lifecycle_status == "active"
    assert neon.sunset_date is None

    assert records["vertex:global:gemini-old"].lifecycle_status == "delisted"
    assert records["vertex:global:veo-3.0-generate-001"].lifecycle_status == "delisted"
    assert "vertex:global-batch:gemini-4-neon" not in records


def test_azure_sku_parsing_handles_cached_cd_and_o1_pro_bounds() -> None:
    items: list[dict[str, object]] = [
        {
            "currencyCode": "USD",
            "productName": "Azure OpenAI GPT5",
            "skuName": "GPT 5.1 inp Gl",
            "armRegionName": "eastus2",
            "retailPrice": 1.25,
            "unitOfMeasure": "1M",
        },
        {
            "currencyCode": "USD",
            "productName": "Azure OpenAI GPT5",
            "skuName": "GPT 5.1 cd inp Gl",
            "armRegionName": "eastus2",
            "retailPrice": 0.125,
            "unitOfMeasure": "1M",
        },
        {
            "currencyCode": "USD",
            "productName": "Azure OpenAI GPT5",
            "skuName": "GPT 5.1 Batch cd Inp Dz",
            "armRegionName": "eastus2",
            "retailPrice": 0.0625,
            "unitOfMeasure": "1M",
        },
        {
            "currencyCode": "USD",
            "productName": "Azure OpenAI GPT5",
            "skuName": "GPT 5.1 Batch inp Dz",
            "armRegionName": "eastus2",
            "retailPrice": 0.625,
            "unitOfMeasure": "1M",
        },
        {
            "currencyCode": "USD",
            "productName": "Azure OpenAI",
            "skuName": "o1-pro opt Gl",
            "armRegionName": "eastus2",
            "retailPrice": 600.0,
            "unitOfMeasure": "1M",
        },
        {
            "currencyCode": "USD",
            "productName": "Azure OpenAI",
            "skuName": "o3 mini 0131 cached input regnl",
            "armRegionName": "eastus2",
            "retailPrice": 0.00055,
            "unitOfMeasure": "1K",
        },
        {
            "currencyCode": "USD",
            "productName": "Azure OpenAI GPT5",
            "skuName": "GPT 5.1 pp inp Gl",
            "armRegionName": "eastus2",
            "retailPrice": 2.5,
            "unitOfMeasure": "1M",
        },
    ]
    ret_html = """
<table>
  <thead><tr><th>Model</th><th>Version</th><th>Training retirement date</th><th>Deployment retirement date</th></tr></thead>
  <tbody>
    <tr><td>gpt-4o</td><td>2024-08-06</td><td>No earlier than 2027-04-01</td><td>2027-10-01</td></tr>
    <tr><td>gpt-35-turbo</td><td>0301</td><td>2024-01-01</td><td>2025-01-01</td></tr>
  </tbody>
</table>
"""
    entries = parse_azure_retail_items(items)
    retirements, ret_cs = parse_azure_retirements_html(
        ret_html,
        today_iso=NOW.date().isoformat(),
    )
    assert ret_cs
    records = merge_azure_records(
        entries=entries,
        retirements=retirements,
        fetched_at=NOW,
    )
    by_key = {r.canonical_key(): r for r in records}
    gpt51 = by_key["azure:eastus2:gpt-5.1"]
    assert gpt51.pricing.prompt == "1.250000"
    assert gpt51.pricing.cache_read == "0.125000"
    assert gpt51.pricing.batch_prompt == "0.625000"
    assert by_key["azure:eastus2:o3-mini-0131"].pricing.cache_read == "0.550000"
    assert (
        by_key["azure:global:gpt-4o-2024-08-06"].lifecycle_status == "sunset_scheduled"
    )
    assert by_key["azure:global:gpt-35-turbo"].lifecycle_status == "delisted"
    assert evaluate_scrape_sanity([], records).ok


def test_tier2_runner_stages_azure_retirements_schema_drift(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    out_dir = tmp_path / "out"
    mode = {"drift": False}

    ret_v1 = """
<table>
  <thead><tr><th>Model</th><th>Version</th><th>Training retirement date</th><th>Deployment retirement date</th></tr></thead>
  <tbody><tr><td>gpt-4o</td><td>2024-08-06</td><td>2027-04-01</td><td>2027-10-01</td></tr></tbody>
</table>
"""
    ret_v2 = """
<table>
  <thead><tr><th>Model Name</th><th>Release</th><th>Training EOL</th><th>Deployment EOL</th></tr></thead>
  <tbody><tr><td>gpt-4o</td><td>2024-08-06</td><td>2027-04-01</td><td>2027-10-01</td></tr></tbody>
</table>
"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(AZURE_RETAIL_PRICES_URL):
            return httpx.Response(200, json={"Items": [], "NextPageLink": None})
        if url == AZURE_RETIREMENTS_URL:
            return httpx.Response(200, text=ret_v2 if mode["drift"] else ret_v1)
        if url.startswith(BEDROCK_PRICING_BASE_URL):
            return httpx.Response(200, json={"regions": {}})
        return httpx.Response(404)

    async def _run() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            first = await run_providers(
                [AzureAdapter(regions=("eastus2",))],
                state_dir=state_dir,
                output_dir=out_dir,
                client=client,
                now=NOW,
            )
            assert not first[0].staged
            mode["drift"] = True
            second = await run_providers(
                [AzureAdapter(regions=("eastus2",))],
                state_dir=state_dir,
                output_dir=out_dir,
                client=client,
                now=NOW,
            )
            assert second[0].staged
            assert any(
                "schema_checksum_mismatch" in r for r in second[0].sanity.reasons
            )

    asyncio.run(_run())
    assert set(TIER2_ADAPTERS) == {"bedrock", "vertex", "azure"}
    assert BedrockAdapter().tier == 2


def test_bedrock_lifecycle_and_sigv4_headers() -> None:
    sig = sign_aws_request(
        method="GET",
        url="https://bedrock.us-east-1.amazonaws.com/foundation-models",
        region="us-east-1",
        service="bedrock",
        access_key="AKIAEXAMPLE",
        secret_key="secret",
        session_token="token123",
        now=NOW,
    )
    assert sig["Authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=AKIAEXAMPLE/20261228/us-east-1/bedrock/aws4_request"
    )
    assert sig["x-amz-security-token"] == "token123"
    assert "x-amz-content-sha256" in sig

    lifecycles = parse_bedrock_foundation_models(
        {
            "modelSummaries": [
                {
                    "modelId": "anthropic.claude-3-sonnet-20240229-v1:0",
                    "modelName": "Claude 3 Sonnet",
                    "providerName": "Anthropic",
                    "modelLifecycle": {"status": "LEGACY"},
                },
                {
                    "modelId": "amazon.titan-text-express-v1",
                    "modelName": "Titan Text Express",
                    "providerName": "Amazon",
                    "modelLifecycle": {"status": "EOL"},
                },
            ]
        },
        region="us-east-1",
    )
    entries = parse_bedrock_region_offer(
        {
            "products": {
                "sku-c3": {
                    "attributes": {
                        "model": "Claude 3 Sonnet",
                        "provider": "Anthropic",
                        "inferenceType": "Input tokens",
                        "usagetype": "USE1-input-tokens",
                    }
                }
            },
            "terms": {
                "OnDemand": {
                    "sku-c3": {
                        "t": {
                            "priceDimensions": {
                                "d": {
                                    "unit": "1M tokens",
                                    "pricePerUnit": {"USD": "3.00"},
                                }
                            }
                        }
                    }
                }
            },
        },
        region="us-east-1",
    )
    records = {
        r.canonical_key(): r
        for r in entries_to_bedrock_records(
            entries,
            fetched_at=NOW,
            lifecycles=lifecycles,
        )
    }
    assert (
        records["bedrock:us-east-1:anthropic.claude-3-sonnet"].lifecycle_status
        == "deprecated"
    )
    assert (
        records["bedrock:us-east-1:amazon.titan-text-express-v1"].lifecycle_status
        == "delisted"
    )


def test_vertex_cloud_billing_api_skips_html_pricing() -> None:
    svc_payload: dict[str, object] = {
        "services": [
            {"name": "services/C7E2-9256-1C43", "displayName": "Vertex AI"},
            {"name": "services/OTHER", "displayName": "Cloud Storage"},
        ]
    }
    assert find_vertex_billing_service_name(svc_payload) == "services/C7E2-9256-1C43"

    skus: list[dict[str, object]] = [
        {
            "description": "Gemini 2.5 Pro Global Text Input - Online Predictions",
            "category": {"usageType": "OnDemand"},
            "serviceRegions": ["global"],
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
            "description": "Gemini 2.5 Pro Global Text Output - Online Predictions",
            "category": {"usageType": "OnDemand"},
            "serviceRegions": ["global"],
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnitDescription": "count",
                        "tieredRates": [{"unitPrice": {"units": "0", "nanos": 10000}}],
                    }
                }
            ],
        },
        {
            "description": "Gemini 2.5 Pro Global Text Input Priority - Predictions",
            "category": {"usageType": "OnDemand"},
            "serviceRegions": ["global"],
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnitDescription": "count",
                        "tieredRates": [{"unitPrice": {"units": "0", "nanos": 99000}}],
                    }
                }
            ],
        },
        {
            "description": (
                "Claude Opus 5 5 — Output Tokens — global — "
                "Context Window Size from 200001 to 1000000 Tokens"
            ),
            "category": {"usageType": "OnDemand"},
            "serviceRegions": ["global"],
            "pricingInfo": [
                {
                    "pricingExpression": {
                        "usageUnitDescription": "count",
                        "tieredRates": [{"unitPrice": {"units": "0", "nanos": 40000}}],
                    }
                }
            ],
        },
    ]
    skus_payload: dict[str, object] = {"skus": skus}
    parsed = parse_vertex_billing_skus(skus)
    pro = parsed[("global", "gemini-2.5-pro")]
    assert pro.prompt == "1.250000"
    assert pro.completion == "10.000000"
    opus = parsed[("global", "claude-opus-5-5")]
    assert opus.long_context_tiers[0].min_prompt_tokens == 200_000
    assert opus.long_context_tiers[0].completion == "40.000000"

    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_urls.append(url)
        if url.startswith(CLOUD_BILLING_SERVICES_URL) and "/skus" not in url:
            assert request.headers.get("x-goog-api-key") == "gcp-key"
            return httpx.Response(200, json=svc_payload)
        if "/skus" in url:
            return httpx.Response(200, json=skus_payload)
        if url == VERTEX_VERSIONS_URL:
            return httpx.Response(200, text="<html></html>")
        if url == VERTEX_PRICING_URL:
            raise AssertionError(
                "HTML pricing should be skipped when Billing API succeeds"
            )
        return httpx.Response(404)

    async def _run() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            result = await VertexAdapter().fetch(client, api_key="gcp-key", now=NOW)
            assert result.errors == []
            assert "public_api" in result.source_kinds
            by_key = {r.canonical_key(): r for r in result.records}
            assert by_key["vertex:global:gemini-2.5-pro"].pricing.prompt == "1.250000"
            assert by_key["vertex:global:gemini-2.5-pro"].source_kind == "public_api"
            assert (
                by_key["vertex:global:claude-opus-5-5"]
                .pricing.long_context_tiers[0]
                .completion
                == "40.000000"
            )

    asyncio.run(_run())
    assert all(VERTEX_PRICING_URL not in u for u in seen_urls)
