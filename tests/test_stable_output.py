from modelwatch.schemas import (
    BenchmarkFetchStatus,
    BenchmarkScoreRecord,
    EnrichedModel,
    ModelArchitecture,
    ModelBenchmarks,
    ModelPricing,
    ModelProviderStats,
    ModelSnapshot,
    TopProviderInfo,
)
from modelwatch.stable_output import stabilize_enriched_models


def _empty_provider_stats() -> ModelProviderStats:
    empty = BenchmarkFetchStatus(status="empty")
    return ModelProviderStats(
        effective_pricing=None,
        effective_pricing_status=empty,
        provider_endpoints=[],
        provider_endpoints_status=empty,
    )


def _empty_benchmarks() -> ModelBenchmarks:
    empty = BenchmarkFetchStatus(status="empty")
    return ModelBenchmarks(benchmark_scores_status=empty)


def _minimal_model(*, model_id: str = "zeta/model") -> ModelSnapshot:
    return ModelSnapshot(
        id=model_id,
        canonical_slug=model_id,
        name="Zeta",
        created=1,
        architecture=ModelArchitecture(
            input_modalities=["text"],
            output_modalities=["text"],
        ),
        pricing=ModelPricing(prompt="0.000001", completion="0.000002"),
        top_provider=TopProviderInfo(is_moderated=False),
        supported_parameters=["temperature", "max_tokens"],
    )


def test_stabilize_enriched_models_sorts_by_model_id() -> None:
    alpha = EnrichedModel(
        model=_minimal_model(model_id="alpha/model"),
        benchmarks=_empty_benchmarks(),
        provider_stats=_empty_provider_stats(),
    )
    zeta = EnrichedModel(
        model=_minimal_model(model_id="zeta/model"),
        benchmarks=_empty_benchmarks(),
        provider_stats=_empty_provider_stats(),
    )

    stabilized = stabilize_enriched_models([zeta, alpha])

    assert [entry.model.id for entry in stabilized] == ["alpha/model", "zeta/model"]


def test_stabilize_enriched_models_sorts_benchmark_scores() -> None:
    benchmarks = ModelBenchmarks(
        benchmark_scores=[
            BenchmarkScoreRecord(
                provider_name="Z",
                benchmark_type="gpqa_diamond",
                score=0.5,
                run_count=1,
            ),
            BenchmarkScoreRecord(
                provider_name="A",
                benchmark_type="gpqa_diamond",
                score=0.6,
                run_count=2,
            ),
        ],
        benchmark_scores_status=BenchmarkFetchStatus(status="ok"),
    )
    enriched = EnrichedModel(
        model=_minimal_model(),
        benchmarks=benchmarks,
        provider_stats=_empty_provider_stats(),
    )

    stabilized = stabilize_enriched_models([enriched])[0]
    scores = stabilized.benchmarks.benchmark_scores
    assert scores is not None
    assert [record.provider_name for record in scores] == ["A", "Z"]


def test_stabilize_enriched_models_sorts_supported_parameters() -> None:
    enriched = EnrichedModel(
        model=_minimal_model(),
        benchmarks=_empty_benchmarks(),
        provider_stats=_empty_provider_stats(),
    )

    stabilized = stabilize_enriched_models([enriched])[0]

    assert stabilized.model.supported_parameters == ["max_tokens", "temperature"]
