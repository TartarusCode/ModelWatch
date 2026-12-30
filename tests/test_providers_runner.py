import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from modelwatch.contract_api import _atom_feed
from modelwatch.json_output import dump_model_line
from modelwatch.providers.base import ProviderFetchResult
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
from modelwatch.providers.schemas import (
    CanonicalCapabilities,
    CanonicalModelRecord,
    CanonicalPricing,
    ProviderName,
)
from modelwatch.schemas import LifecycleEventRecord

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


def test_partial_fetch_errors_stage_and_keep_verified_baseline(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    out_dir = tmp_path / "out"
    mode = {"partial": False, "n": 3}

    class _StubAdapter:
        name: ProviderName = "azure"
        tier = 2
        parser_version = "stub-v1"

        async def fetch(
            self,
            client: httpx.AsyncClient,
            *,
            api_key: str | None = None,
            now: datetime | None = None,
        ) -> ProviderFetchResult:
            del client, api_key
            fetched = now or NOW
            records = [
                CanonicalModelRecord(
                    provider="azure",
                    model_id=f"az-gpt-{i}",
                    region="eastus2",
                    pricing=CanonicalPricing(prompt="1.000000", completion="2.000000"),
                    capabilities=CanonicalCapabilities(),
                    lifecycle_status="active",
                    source_url="https://example.test/azure",
                    source_kind="public_api",
                    fetched_at=fetched,
                )
                for i in range(mode["n"])
            ]
            return ProviderFetchResult(
                provider="azure",
                parser_version=self.parser_version,
                fetched_at=fetched,
                records=records,
                errors=(
                    ["azure_region_westus3: 503 Service Unavailable"]
                    if mode["partial"]
                    else []
                ),
                source_kinds=["public_api"],
            )

    async def _run() -> None:
        async with httpx.AsyncClient() as client:
            # Baseline run: 3 verified records.
            first = await run_providers(
                [_StubAdapter()],
                state_dir=state_dir,
                output_dir=out_dir,
                client=client,
                now=NOW,
            )
            assert not first[0].staged
            assert len(first[0].state.records) == 3

            # Partial regional failure: 1 record + 1 error must stage, not verify.
            mode["partial"] = True
            mode["n"] = 1
            t2 = NOW + timedelta(minutes=30)
            second = await run_providers(
                [_StubAdapter()],
                state_dir=state_dir,
                output_dir=out_dir,
                client=client,
                now=t2,
            )
            assert second[0].staged
            assert any("fetch_errors:1:" in r for r in second[0].sanity.reasons)
            assert all(diff.status == "pending" for diff in second[0].diffs)
            # Verified baseline stays at the 3 previous records.
            assert len(second[0].state.records) == 3

            # Recovery: both expected records return → no bogus diffs/events.
            mode["partial"] = False
            mode["n"] = 3
            t3 = NOW + timedelta(minutes=60)
            third = await run_providers(
                [_StubAdapter()],
                state_dir=state_dir,
                output_dir=out_dir,
                client=client,
                now=t3,
            )
            assert not third[0].staged
            assert third[0].diffs == []
            events_log = state_dir / "events.jsonl"
            if events_log.exists():
                assert not events_log.read_text(encoding="utf-8").strip()
            events_dir = out_dir.parent / "events"
            assert not events_dir.exists()

    asyncio.run(_run())

    index = json.loads((out_dir / "index.json").read_text(encoding="utf-8"))
    assert index["providers"][0]["status"] == "ok"
    assert index["providers"][0]["model_count"] == 3
    # The partial run's pending diffs remain queued for review.
    staging = json.loads((out_dir / "staging.json").read_text(encoding="utf-8"))
    assert staging["candidates"]
    assert all(item["status"] == "pending" for item in staging["candidates"])


def test_runner_merges_verified_diffs_into_recent_jsonl_and_feed_atom(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    v1_dir = tmp_path / "v1"
    events_dir = v1_dir / "events"
    events_dir.mkdir(parents=True)
    out_dir = v1_dir / "providers"

    openrouter_event = LifecycleEventRecord(
        detected_at=NOW,
        event="price_change",
        model_id="openai/gpt-4o",
        field="prompt",
        old_value="2.500000",
        new_value="3.000000",
    )
    (events_dir / "recent.jsonl").write_text(
        dump_model_line(openrouter_event) + "\n",
        encoding="utf-8",
    )
    (events_dir / "feed.atom").write_text(
        _atom_feed([openrouter_event], generated_at=NOW),
        encoding="utf-8",
    )

    price_v2 = OPENAI_PRICE_V1.replace("$2.50", "$3.25")
    mode = {"v2": False, "drift": False}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == OPENAI_DEPRECATIONS_URL:
            return httpx.Response(200, text=OPENAI_DEP_V1)
        if url == OPENAI_PRICING_URL:
            if mode["drift"]:
                return httpx.Response(200, text=OPENAI_PRICE_DRIFTED_SCHEMA)
            return httpx.Response(200, text=price_v2 if mode["v2"] else OPENAI_PRICE_V1)
        return httpx.Response(404)

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            # Run 1: baseline — must NOT emit initial model_added flood.
            await run_providers(
                [OpenAIAdapter()],
                state_dir=state_dir,
                output_dir=out_dir,
                client=client,
                now=NOW,
            )
            assert not (state_dir / "events.jsonl").read_text(encoding="utf-8").strip()

            # Run 2: real verified price change — emitted & merged.
            mode["v2"] = True
            t2 = NOW + timedelta(minutes=30)
            await run_providers(
                [OpenAIAdapter()],
                state_dir=state_dir,
                output_dir=out_dir,
                client=client,
                now=t2,
            )

            # Run 3: schema drift (staged) — must NOT leak into recent.jsonl / Atom.
            mode["drift"] = True
            t3 = NOW + timedelta(minutes=60)
            await run_providers(
                [OpenAIAdapter()],
                state_dir=state_dir,
                output_dir=out_dir,
                client=client,
                now=t3,
            )

            # Run 4: replay identical verified run — idempotent, no duplicates.
            mode["drift"] = False
            await run_providers(
                [OpenAIAdapter()],
                state_dir=state_dir,
                output_dir=out_dir,
                client=client,
                now=t3,
            )

    asyncio.run(_run())

    recent_text = (events_dir / "recent.jsonl").read_text(encoding="utf-8")
    recent_lines = [
        json.loads(line) for line in recent_text.splitlines() if line.strip()
    ]
    assert len(recent_lines) == 2
    ids = {row["model_id"] for row in recent_lines}
    assert ids == {"openai/gpt-4o", "openai:gpt-5.4"}
    direct = next(row for row in recent_lines if row["model_id"] == "openai:gpt-5.4")
    assert direct["event"] == "price_change"
    assert direct["old_value"] == "2.500000"
    assert direct["new_value"] == "3.250000"
    assert direct["details"]["provider"] == "openai"

    atom_xml = (events_dir / "feed.atom").read_text(encoding="utf-8")
    assert "openai:gpt-5.4" in atom_xml
    assert "openai/gpt-4o" in atom_xml

    provider_atom = (events_dir / "providers" / "openai.atom").read_text(
        encoding="utf-8"
    )
    assert "openai:gpt-5.4" in provider_atom
    assert "openai/gpt-4o" in provider_atom
