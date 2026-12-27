import json
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

from modelwatch.contract_api import (
    build_contract_document,
    build_feed_events,
    price_change_to_feed_event,
    write_v1_artifacts,
)
from modelwatch.history import encode_model_id
from modelwatch.schemas import (
    BenchmarkFetchStatus,
    EnrichedModel,
    LifecycleEventRecord,
    ModelArchitecture,
    ModelBenchmarks,
    ModelPricing,
    ModelProviderStats,
    ModelSnapshot,
    PriceChangeRecord,
    ProviderEndpoint,
    ProviderEndpointPricing,
    TopProviderInfo,
)


def _enriched() -> EnrichedModel:
    model = ModelSnapshot(
        id="acme/demo",
        canonical_slug="acme/demo",
        name="Demo",
        created=1,
        architecture=ModelArchitecture(
            input_modalities=["text"],
            output_modalities=["text"],
        ),
        pricing=ModelPricing(prompt="0.000001", completion="0.000002"),
        top_provider=TopProviderInfo(is_moderated=False),
        supported_parameters=["temperature", "tools"],
        expiration_date="2027-01-05",
    )
    status = BenchmarkFetchStatus(status="empty")
    return EnrichedModel(
        model=model,
        benchmarks=ModelBenchmarks(
            benchmark_scores=None,
            benchmark_scores_status=status,
        ),
        provider_stats=ModelProviderStats(
            effective_pricing=None,
            effective_pricing_status=status,
            provider_endpoints=[
                ProviderEndpoint(
                    provider_name="DeepInfra",
                    name="DeepInfra | acme/demo",
                    pricing=ProviderEndpointPricing(
                        prompt="0.000001",
                        completion="0.000002",
                    ),
                    uptime_last_30m=99.5,
                    context_length=8192,
                )
            ],
            provider_endpoints_status=BenchmarkFetchStatus(status="ok"),
        ),
        benchmarks_fetched_at=None,
    )


def _price_change(*, detected_at: datetime) -> PriceChangeRecord:
    return PriceChangeRecord(
        detected_at=detected_at,
        model_id="acme/demo",
        field="prompt",
        direction="hike",
        episode_start_per_million_usd="1.000000",
        old_per_million_usd="1.000000",
        new_per_million_usd="1.250000",
        pct_change=0.25,
        delta_per_million_usd="0.250000",
        status="active",
    )


def test_write_v1_artifacts_emits_index_contracts_events_and_atom(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 26, 22, 31, tzinfo=UTC)
    lifecycle_event = LifecycleEventRecord(
        detected_at=now,
        event="endpoint_added",
        model_id="acme/demo",
        provider_name="Chutes",
        endpoint_name="Chutes | acme/demo",
        new_value="2.000000/10.000000",
    )
    active = _price_change(detected_at=now)
    v1_dir = write_v1_artifacts(
        tmp_path,
        generated_at=now,
        enriched=[_enriched()],
        active_changes=[active],
        episodes=[active],
        lifecycle_events_history=[lifecycle_event],
    )

    index = json.loads((v1_dir / "index.json").read_text(encoding="utf-8"))
    assert index["schema_version"] == "1"
    assert index["model_count"] == 1
    summary = index["models"][0]
    assert summary["id"] == "acme/demo"
    assert summary["prompt_per_million"] == "1.000000"
    assert summary["completion_per_million"] == "2.000000"
    assert summary["active_change_count"] == 1
    assert summary["expiration_date"] == "2027-01-05"

    contract_path = v1_dir / "contracts" / f"{encode_model_id('acme/demo')}.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    assert contract["model"]["supported_parameters"] == ["temperature", "tools"]
    assert contract["pricing_per_million"]["standard"]["prompt"] == "1.000000"
    assert contract["endpoints"][0]["provider_name"] == "DeepInfra"
    assert contract["active_changes"][0]["event"] == "price_change"
    assert {event["event"] for event in contract["recent_events"]} == {
        "endpoint_added",
        "price_change",
    }

    recent_lines = (
        (v1_dir / "events" / "recent.jsonl")
        .read_text(
            encoding="utf-8",
        )
        .splitlines()
    )
    recent = [json.loads(line) for line in recent_lines]
    assert {event["event"] for event in recent} == {"endpoint_added", "price_change"}

    active_payload = json.loads(
        (v1_dir / "events" / "active.json").read_text(encoding="utf-8"),
    )
    assert len(active_payload["price_changes"]) == 1
    assert len(active_payload["lifecycle_events"]) == 1

    atom = (v1_dir / "events" / "feed.atom").read_text(encoding="utf-8")
    assert '<feed xmlns="http://www.w3.org/2005/Atom">' in atom
    assert "endpoint_added" in atom
    assert "acme/demo" in atom
    ET.fromstring(atom)

    provider_atom = (v1_dir / "events" / "providers" / "acme.atom").read_text(
        encoding="utf-8",
    )
    assert "ModelWatch events: acme" in provider_atom
    assert "endpoint_added" in provider_atom
    ET.fromstring(provider_atom)

    model_atom = (
        v1_dir / "events" / "models" / f"{encode_model_id('acme/demo')}.atom"
    ).read_text(encoding="utf-8")
    assert "ModelWatch events: acme/demo" in model_atom
    assert "endpoint_added" in model_atom
    ET.fromstring(model_atom)

    # Stale scoped atom feeds are pruned on subsequent writes.
    stale_provider = v1_dir / "events" / "providers" / "old.atom"
    stale_model = v1_dir / "events" / "models" / "old__model.atom"
    stale_provider.write_text("<feed/>", encoding="utf-8")
    stale_model.write_text("<feed/>", encoding="utf-8")
    write_v1_artifacts(
        tmp_path,
        generated_at=now,
        enriched=[_enriched()],
        active_changes=[active],
        episodes=[active],
        lifecycle_events_history=[lifecycle_event],
    )
    assert not stale_provider.exists()
    assert not stale_model.exists()


def test_build_feed_events_filters_old_events_and_sorts_newest_first() -> None:
    now = datetime(2026, 12, 26, 22, 31, tzinfo=UTC)
    old = _price_change(
        detected_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    new = _price_change(detected_at=now)
    lifecycle_old = LifecycleEventRecord(
        detected_at=datetime(2026, 1, 1, tzinfo=UTC),
        event="params_removed",
        model_id="acme/old",
    )
    lifecycle_new = LifecycleEventRecord(
        detected_at=now,
        event="params_removed",
        model_id="acme/new",
    )

    events = build_feed_events(
        [old, new],
        [lifecycle_old, lifecycle_new],
        now=now,
        lookback_days=90,
    )

    assert [event.model_id for event in events] == ["acme/demo", "acme/new"]
    assert events[0].detected_at == now


def test_price_change_to_feed_event_keeps_details() -> None:
    now = datetime(2026, 12, 26, tzinfo=UTC)
    event = price_change_to_feed_event(_price_change(detected_at=now))
    assert event.event == "price_change"
    assert event.field == "prompt"
    assert event.old_value == "1.000000"
    assert event.new_value == "1.250000"
    assert event.details["direction"] == "hike"
    assert event.details["pct_change"] == 0.25


def test_build_contract_document_handles_no_schedule() -> None:
    doc = build_contract_document(
        _enriched(),
        generated_at=datetime(2026, 12, 26, tzinfo=UTC),
        active_events=[],
        recent_events=[],
    )
    assert doc["model"]["pricing_schedule"] is None  # type: ignore[index]
    assert doc["pricing_per_million"]["standard"] == {  # type: ignore[index]
        "completion": "2.000000",
        "prompt": "1.000000",
    }
