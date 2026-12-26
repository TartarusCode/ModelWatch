import asyncio

import httpx

from modelwatch.api_health import ApiHealthReport, probe_public_endpoints
from modelwatch.benchmark_health import PROBE_MODEL_IDS
from modelwatch.fetch import MODELS_URL


def _mock_transport(
    *,
    endpoints_status: int = 200,
    models_status: int = 200,
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == MODELS_URL:
            return httpx.Response(
                models_status,
                json={"data": [{"id": "test/model"}]},
            )
        if request.url.path.endswith("/endpoints"):
            return httpx.Response(
                endpoints_status,
                json={"data": {"endpoints": []}},
            )
        return httpx.Response(404, json={"error": "not found"})

    return httpx.MockTransport(handler)


async def _probe(
    *,
    endpoints_status: int = 200,
    models_status: int = 200,
) -> ApiHealthReport:
    async with httpx.AsyncClient(
        transport=_mock_transport(
            endpoints_status=endpoints_status,
            models_status=models_status,
        ),
    ) as client:
        return await probe_public_endpoints(client=client, model_ids=["a/b"])


def test_probe_public_endpoints_all_healthy() -> None:
    report = asyncio.run(_probe())
    assert report.models_ok is True
    assert report.broken is False
    assert all(result.ok for result in report.results)


def test_probe_public_endpoints_broken_when_endpoints_404() -> None:
    report = asyncio.run(_probe(endpoints_status=404, models_status=200))
    assert report.broken is True
    assert not any(result.ok for result in report.results)


def test_probe_uses_default_model_ids_when_none_provided() -> None:
    requested_ids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/endpoints"):
            requested_ids.append(request.url.path)
            return httpx.Response(200, json={"data": {"endpoints": []}})
        return httpx.Response(200, json={"data": [{"id": "test/model"}]})

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await probe_public_endpoints(client=client)

    asyncio.run(run())

    assert len(requested_ids) == len(PROBE_MODEL_IDS)
    for model_id in PROBE_MODEL_IDS:
        assert any(model_id.split("/")[1] in path for path in requested_ids)
