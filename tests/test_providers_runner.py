import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx

from modelwatch.providers.google import (
    GOOGLE_MODELS_API_URL,
    GoogleAdapter,
)
from modelwatch.providers.openai import (
    OPENAI_DEPRECATIONS_URL,
    OPENAI_PRICING_URL,
    OpenAIAdapter,
)
from modelwatch.providers.runner import run_providers

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)

OPENAI_DEP_V1 = """
## Upcoming deprecations

| Shutdown date | Affected model | Status | Recommended replacement | Notice date |
| --- | --- | --- | --- | --- |
| **Jan 14, 2027** | `gpt-4.1` | Deprecated | `gpt-6-luna` | Oct 14, 2026 |
"""

OPENAI_PRICE_V1 = """
### Standard pricing data

| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-4.1 | $2.00 | $8.00 | $0.50 |
| gpt-5.4 | $2.50 | $15.00 | $0.25 |
"""

OPENAI_PRICE_DRIFTED_SCHEMA = """
### Standard pricing data

| Model Name | Prompt USD | Completion USD | Cache |
| --- | --- | --- | --- |
| gpt-4.1 | $9.00 | $18.00 | $1.00 |
"""


def test_runner_verifies_initial_and_stages_on_schema_drift(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    out_dir = tmp_path / "out"
    mode = {"drift": False}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == OPENAI_DEPRECATIONS_URL:
            return httpx.Response(200, text=OPENAI_DEP_V1)
        if url == OPENAI_PRICING_URL:
            body = OPENAI_PRICE_DRIFTED_SCHEMA if mode["drift"] else OPENAI_PRICE_V1
            return httpx.Response(200, text=body)
        return httpx.Response(404)

    async def _run() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            first = await run_providers(
                [OpenAIAdapter()],
                state_dir=state_dir,
                output_dir=out_dir,
                client=client,
                now=NOW,
            )
            assert len(first) == 1
            assert not first[0].staged
            assert len(first[0].state.records) == 2

            mode["drift"] = True
            second = await run_providers(
                [OpenAIAdapter()],
                state_dir=state_dir,
                output_dir=out_dir,
                client=client,
                now=NOW,
            )
            assert second[0].staged
            assert any(
                "schema_checksum_mismatch" in reason
                for reason in second[0].sanity.reasons
            )
            assert all(diff.status == "pending" for diff in second[0].diffs)
            # Verified baseline stays at the 2 previous records.
            assert len(second[0].state.records) == 2

    asyncio.run(_run())

    index = json.loads((out_dir / "index.json").read_text(encoding="utf-8"))
    assert index["providers"][0]["provider"] == "openai"
    assert index["providers"][0]["status"] == "staged"
    assert index["providers"][0]["model_count"] == 2
    assert index["providers"][0]["pending_candidates"] > 0

    staging = json.loads((out_dir / "staging.json").read_text(encoding="utf-8"))
    assert staging["candidates"]
    assert all(item["status"] == "pending" for item in staging["candidates"])


def test_google_adapter_sends_api_key_in_header_not_query() -> None:
    seen_urls: list[str] = []
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if str(request.url).startswith(GOOGLE_MODELS_API_URL):
            seen_headers.update(dict(request.headers))
            return httpx.Response(
                200,
                json={"models": [{"name": "models/gemini-2.5-flash"}]},
            )
        return httpx.Response(200, text="# empty")

    async def _run() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            result = await GoogleAdapter().fetch(
                client,
                api_key="super-secret-key",
                now=NOW,
            )
            assert any(r.model_id == "gemini-2.5-flash" for r in result.records)

    asyncio.run(_run())
    assert all("super-secret-key" not in url for url in seen_urls)
    assert seen_headers.get("x-goog-api-key") == "super-secret-key"
