from dataclasses import dataclass

PROBE_MODEL_IDS = [
    "openai/gpt-5.6-sol",
    "anthropic/claude-opus-4.1",
]

# Per-build error sources: provider routing benchmark scores + effective pricing.
BENCHMARK_SOURCES_PER_MODEL = 2
MAX_BENCHMARK_ERROR_RATIO = 0.5
MAX_ENDPOINT_ERROR_RATIO = 0.5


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


def assert_build_meta_healthy(
    *,
    benchmark_errors: int,
    model_count: int,
    endpoint_errors: int = 0,
    max_error_ratio: float = MAX_BENCHMARK_ERROR_RATIO,
    max_endpoint_error_ratio: float = MAX_ENDPOINT_ERROR_RATIO,
) -> None:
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
