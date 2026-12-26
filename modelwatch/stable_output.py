from modelwatch.provider_stats import stabilize_provider_stats
from modelwatch.schemas import (
    EnrichedModel,
    ModelBenchmarks,
    ModelSnapshot,
)


def stabilize_model_snapshot(model: ModelSnapshot) -> ModelSnapshot:
    if model.supported_parameters == sorted(model.supported_parameters):
        return model
    return model.model_copy(
        update={"supported_parameters": sorted(model.supported_parameters)},
    )


def stabilize_benchmarks(benchmarks: ModelBenchmarks) -> ModelBenchmarks:
    stabilized_scores = (
        sorted(
            benchmarks.benchmark_scores,
            key=lambda record: (
                record.provider_name.lower(),
                record.benchmark_type,
            ),
        )
        if benchmarks.benchmark_scores is not None
        else None
    )
    if benchmarks.benchmark_scores is stabilized_scores:
        return benchmarks
    return benchmarks.model_copy(
        update={"benchmark_scores": stabilized_scores},
    )


def stabilize_enriched_model(model: EnrichedModel) -> EnrichedModel:
    stabilized_model = stabilize_model_snapshot(model.model)
    stabilized_benchmarks = stabilize_benchmarks(model.benchmarks)
    stabilized_stats, stabilized_benchmarks = stabilize_provider_stats(
        model.provider_stats,
        stabilized_benchmarks,
    )
    if (
        stabilized_model is model.model
        and stabilized_benchmarks is model.benchmarks
        and stabilized_stats is model.provider_stats
    ):
        return model
    return EnrichedModel(
        model=stabilized_model,
        benchmarks=stabilized_benchmarks,
        provider_stats=stabilized_stats,
        benchmarks_fetched_at=model.benchmarks_fetched_at,
    )


def stabilize_enriched_models(models: list[EnrichedModel]) -> list[EnrichedModel]:
    stabilized = [stabilize_enriched_model(model) for model in models]
    return sorted(stabilized, key=lambda entry: entry.model.id)
