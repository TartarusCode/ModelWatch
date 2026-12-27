import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from modelwatch.history import encode_model_id

PROBE_MODEL_IDS = [
    "openai/gpt-5.6-sol",
    "anthropic/claude-opus-4.1",
]

# Per-build error sources: provider routing benchmark scores + effective pricing.
BENCHMARK_SOURCES_PER_MODEL = 2
MAX_BENCHMARK_ERROR_RATIO = 0.5
MAX_ENDPOINT_ERROR_RATIO = 0.5
MAX_CATALOG_DROP_RATIO = 0.5
ATOM_FEED_TAGS = frozenset({"feed", "{http://www.w3.org/2005/Atom}feed"})


class BenchmarkHealthError(RuntimeError):
    pass


@dataclass(frozen=True)
class ProbeResult:
    endpoint: str
    slug: str
    status_code: int
    ok: bool


def endpoint_is_healthy(status_code: int, payload: dict[str, object]) -> bool:
    if status_code != 200:
        return False
    return "data" in payload


def probes_indicate_broken_endpoints(results: list[ProbeResult]) -> bool:
    if not results:
        return True
    return not any(result.ok for result in results)


def benchmark_error_ratio(benchmark_errors: int, model_count: int) -> float:
    if model_count <= 0:
        return 0.0
    total_checks = model_count * BENCHMARK_SOURCES_PER_MODEL
    if total_checks <= 0:
        return 0.0
    return benchmark_errors / total_checks


def endpoint_error_ratio(endpoint_errors: int, model_count: int) -> float:
    if model_count <= 0:
        return 0.0
    return endpoint_errors / model_count


def assert_catalog_delta_healthy(
    *,
    model_count: int,
    previous_model_count: int | None = None,
    max_drop_ratio: float = MAX_CATALOG_DROP_RATIO,
) -> None:
    if model_count <= 0:
        raise BenchmarkHealthError("Catalog unhealthy: 0 models fetched")
    if previous_model_count is not None and previous_model_count > 0:
        drop_ratio = (previous_model_count - model_count) / previous_model_count
        if drop_ratio > max_drop_ratio:
            raise BenchmarkHealthError(
                f"Catalog unhealthy: dropped from {previous_model_count} to "
                f"{model_count} models ({drop_ratio:.1%} drop, "
                f"threshold {max_drop_ratio:.0%})"
            )


def _read_json_object(path: Path, *, label: str) -> dict[str, object]:
    if not path.exists():
        raise BenchmarkHealthError(f"Published v1 feed missing {label}: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchmarkHealthError(f"Invalid {label}: {exc}") from exc
    if not isinstance(payload, dict):
        raise BenchmarkHealthError(f"Invalid {label}: expected JSON object")
    return payload


def assert_published_v1_healthy(
    v1_dir: Path,
    *,
    expected_model_count: int | None = None,
) -> None:
    index = _read_json_object(v1_dir / "index.json", label="v1/index.json")
    if index.get("schema_version") != "1":
        raise BenchmarkHealthError("Invalid v1/index.json: unexpected schema_version")
    models = index.get("models")
    if not isinstance(models, list) or not models:
        raise BenchmarkHealthError(
            "Invalid v1/index.json: models must be a non-empty list"
        )
    if index.get("model_count") != len(models):
        raise BenchmarkHealthError(
            "Invalid v1/index.json: model_count does not match len(models)"
        )
    if expected_model_count is not None and len(models) != expected_model_count:
        raise BenchmarkHealthError(
            f"Invalid v1/index.json: expected {expected_model_count} models, "
            f"found {len(models)}"
        )

    contracts_dir = v1_dir / "contracts"
    for item in models:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            raise BenchmarkHealthError("Invalid v1/index.json: model entry missing id")
        model_id = item["id"]
        contract = _read_json_object(
            contracts_dir / f"{encode_model_id(model_id)}.json",
            label=f"v1/contracts/{encode_model_id(model_id)}.json",
        )
        if contract.get("schema_version") != "1":
            raise BenchmarkHealthError(
                f"Invalid contract schema_version for {model_id}"
            )
        for key in ("model", "pricing_per_million", "endpoints"):
            if key not in contract:
                raise BenchmarkHealthError(
                    f"Invalid contract for {model_id}: missing {key}"
                )

    active = _read_json_object(
        v1_dir / "events" / "active.json", label="v1/events/active.json"
    )
    if active.get("schema_version") != "1":
        raise BenchmarkHealthError(
            "Invalid v1/events/active.json: unexpected schema_version"
        )
    if not isinstance(active.get("price_changes"), list) or not isinstance(
        active.get("lifecycle_events"), list
    ):
        raise BenchmarkHealthError(
            "Invalid v1/events/active.json: expected price_changes and "
            "lifecycle_events lists"
        )

    recent_path = v1_dir / "events" / "recent.jsonl"
    if not recent_path.exists():
        raise BenchmarkHealthError(
            f"Published v1 feed missing v1/events/recent.jsonl: {recent_path}"
        )
    for line_no, line in enumerate(
        recent_path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise BenchmarkHealthError(
                f"Invalid v1/events/recent.jsonl line {line_no}: {exc}"
            ) from exc
        if not isinstance(event, dict) or not all(
            key in event for key in ("detected_at", "event", "model_id")
        ):
            raise BenchmarkHealthError(
                f"Invalid v1/events/recent.jsonl line {line_no}: "
                "missing required fields"
            )

    atom_path = v1_dir / "events" / "feed.atom"
    if not atom_path.exists():
        raise BenchmarkHealthError(
            f"Published v1 feed missing v1/events/feed.atom: {atom_path}"
        )
    try:
        root = ET.fromstring(atom_path.read_text(encoding="utf-8"))
    except (OSError, ET.ParseError) as exc:
        raise BenchmarkHealthError(f"Invalid v1/events/feed.atom: {exc}") from exc
    if root.tag not in ATOM_FEED_TAGS:
        raise BenchmarkHealthError(
            f"Invalid v1/events/feed.atom: unexpected root tag {root.tag}"
        )


def assert_build_meta_healthy(
    *,
    benchmark_errors: int,
    model_count: int,
    endpoint_errors: int = 0,
    previous_model_count: int | None = None,
    max_error_ratio: float = MAX_BENCHMARK_ERROR_RATIO,
    max_endpoint_error_ratio: float = MAX_ENDPOINT_ERROR_RATIO,
    max_catalog_drop_ratio: float = MAX_CATALOG_DROP_RATIO,
) -> None:
    assert_catalog_delta_healthy(
        model_count=model_count,
        previous_model_count=previous_model_count,
        max_drop_ratio=max_catalog_drop_ratio,
    )
    ratio = benchmark_error_ratio(benchmark_errors, model_count)
    if ratio > max_error_ratio:
        raise BenchmarkHealthError(
            f"Benchmark fetch unhealthy: {benchmark_errors} errors for "
            f"{model_count} models ({ratio:.1%} error rate, "
            f"threshold {max_error_ratio:.0%})"
        )
    endpoint_ratio = endpoint_error_ratio(endpoint_errors, model_count)
    if endpoint_ratio > max_endpoint_error_ratio:
        raise BenchmarkHealthError(
            f"Provider endpoints unhealthy: {endpoint_errors} errors for "
            f"{model_count} models ({endpoint_ratio:.1%} error rate, "
            f"threshold {max_endpoint_error_ratio:.0%})"
        )
