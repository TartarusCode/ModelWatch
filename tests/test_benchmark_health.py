import json
from pathlib import Path

import pytest

from modelwatch.benchmark_health import (
    BenchmarkHealthError,
    ProbeResult,
    assert_build_meta_healthy,
    assert_catalog_delta_healthy,
    assert_published_v1_healthy,
    benchmark_error_ratio,
    endpoint_is_healthy,
    probes_indicate_broken_endpoints,
)


def test_endpoint_is_healthy_on_200_with_data_key() -> None:
    assert endpoint_is_healthy(200, {"data": []}) is True
    assert endpoint_is_healthy(200, {"data": {"records": []}}) is True


def test_endpoint_is_unhealthy_on_non_200() -> None:
    assert endpoint_is_healthy(404, {"data": []}) is False
    assert endpoint_is_healthy(500, {"error": "fail"}) is False


def test_endpoint_is_unhealthy_when_data_key_missing() -> None:
    assert endpoint_is_healthy(200, {"error": "fail"}) is False


def test_probes_indicate_broken_when_all_fail() -> None:
    results = [
        ProbeResult(endpoint="design", slug="a/b", status_code=404, ok=False),
        ProbeResult(endpoint="aa", slug="a/b", status_code=404, ok=False),
    ]
    assert probes_indicate_broken_endpoints(results) is True


def test_probes_ok_when_at_least_one_succeeds() -> None:
    results = [
        ProbeResult(endpoint="design", slug="a/b", status_code=404, ok=False),
        ProbeResult(endpoint="aa", slug="a/b", status_code=200, ok=True),
    ]
    assert probes_indicate_broken_endpoints(results) is False


def test_probes_indicate_broken_when_results_empty() -> None:
    assert probes_indicate_broken_endpoints([]) is True


def test_benchmark_error_ratio() -> None:
    assert benchmark_error_ratio(676, 338) == 1.0
    assert benchmark_error_ratio(0, 338) == 0.0
    assert benchmark_error_ratio(100, 338) == 100 / 676


def test_assert_build_meta_healthy_passes_below_threshold() -> None:
    assert_build_meta_healthy(benchmark_errors=10, model_count=338)


def test_assert_build_meta_healthy_fails_above_threshold() -> None:
    try:
        assert_build_meta_healthy(benchmark_errors=676, model_count=338)
    except BenchmarkHealthError as exc:
        assert "676" in str(exc)
        assert "338" in str(exc)
    else:
        raise AssertionError("expected BenchmarkHealthError")


def test_assert_build_meta_healthy_fails_on_endpoint_error_ratio() -> None:
    try:
        assert_build_meta_healthy(
            benchmark_errors=0,
            model_count=100,
            endpoint_errors=60,
        )
    except BenchmarkHealthError as exc:
        assert "Provider endpoints unhealthy" in str(exc)
    else:
        raise AssertionError("expected BenchmarkHealthError")


def test_assert_catalog_delta_healthy_rejects_empty_and_large_drop() -> None:
    with pytest.raises(BenchmarkHealthError, match="0 models"):
        assert_catalog_delta_healthy(model_count=0, previous_model_count=100)
    with pytest.raises(BenchmarkHealthError, match="dropped from 100 to 40"):
        assert_catalog_delta_healthy(model_count=40, previous_model_count=100)
    assert_catalog_delta_healthy(model_count=60, previous_model_count=100)
    assert_catalog_delta_healthy(model_count=10, previous_model_count=None)


def _write_valid_v1(tmp_path: Path) -> Path:
    v1_dir = tmp_path / "v1"
    (v1_dir / "contracts").mkdir(parents=True)
    (v1_dir / "events").mkdir(parents=True)
    (v1_dir / "index.json").write_text(
        json.dumps(
            {
                "schema_version": "1",
                "generated_at": "2026-12-26T00:00:00Z",
                "model_count": 1,
                "models": [{"id": "acme/demo"}],
            },
        ),
        encoding="utf-8",
    )
    (v1_dir / "contracts" / "acme__demo.json").write_text(
        json.dumps(
            {
                "schema_version": "1",
                "model": {"id": "acme/demo"},
                "pricing_per_million": {"standard": {}, "minimum": {}},
                "endpoints": [],
            },
        ),
        encoding="utf-8",
    )
    (v1_dir / "events" / "active.json").write_text(
        json.dumps(
            {
                "schema_version": "1",
                "price_changes": [],
                "lifecycle_events": [],
            },
        ),
        encoding="utf-8",
    )
    (v1_dir / "events" / "recent.jsonl").write_text(
        json.dumps(
            {
                "detected_at": "2026-12-26T00:00:00Z",
                "event": "endpoint_added",
                "model_id": "acme/demo",
            },
        )
        + "\n",
        encoding="utf-8",
    )
    (v1_dir / "events" / "feed.atom").write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom"><title>ok</title></feed>',
        encoding="utf-8",
    )
    return v1_dir


def test_assert_published_v1_healthy_passes_and_catches_corruption(
    tmp_path: Path,
) -> None:
    v1_dir = _write_valid_v1(tmp_path)
    assert_published_v1_healthy(v1_dir, expected_model_count=1)

    with pytest.raises(BenchmarkHealthError, match="expected 2 models"):
        assert_published_v1_healthy(v1_dir, expected_model_count=2)

    (v1_dir / "events" / "feed.atom").write_text("<feed><broken>", encoding="utf-8")
    with pytest.raises(BenchmarkHealthError, match="feed.atom"):
        assert_published_v1_healthy(v1_dir, expected_model_count=1)

    (v1_dir / "events" / "feed.atom").write_text(
        '<feed xmlns="http://www.w3.org/2005/Atom"/>',
        encoding="utf-8",
    )
    (v1_dir / "events" / "recent.jsonl").write_text("{not-json\n", encoding="utf-8")
    with pytest.raises(BenchmarkHealthError, match="recent.jsonl"):
        assert_published_v1_healthy(v1_dir, expected_model_count=1)

    (v1_dir / "events" / "recent.jsonl").write_text("", encoding="utf-8")
    (v1_dir / "contracts" / "acme__demo.json").unlink()
    with pytest.raises(BenchmarkHealthError, match="acme__demo.json"):
        assert_published_v1_healthy(v1_dir, expected_model_count=1)
