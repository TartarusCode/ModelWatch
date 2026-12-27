from datetime import UTC, datetime

from modelwatch.lifecycle import (
    build_lifecycle_store,
    detect_lifecycle_events,
    suppressed_new_model_ids,
)
from modelwatch.schemas import (
    EndpointPriceSnapshot,
    LifecycleStateStore,
    ModelLifecycleSnapshot,
)


def _endpoint(
    *,
    provider: str = "Tinfoil",
    name: str = "Tinfoil | acme/model",
    prompt: str = "4.000000",
    completion: str = "20.000000",
    uptime: float | None = 100.0,
    context_length: int | None = 8192,
) -> EndpointPriceSnapshot:
    return EndpointPriceSnapshot(
        provider_name=provider,
        name=name,
        context_length=context_length,
        prompt_per_million=prompt,
        completion_per_million=completion,
        uptime_last_30m=uptime,
    )


def _snap(
    *,
    model_id: str = "acme/model",
    params: tuple[str, ...] = ("temperature",),
    fields: tuple[str, ...] = ("prompt", "completion"),
    expiration_date: str | None = None,
    prompt: str | None = "4.000000",
    completion: str | None = "20.000000",
    endpoints: list[EndpointPriceSnapshot] | None = None,
) -> ModelLifecycleSnapshot:
    return ModelLifecycleSnapshot(
        model_id=model_id,
        supported_parameters=sorted(params),
        pricing_fields=sorted(fields),
        expiration_date=expiration_date,
        top_prompt_per_million=prompt,
        top_completion_per_million=completion,
        endpoints=endpoints or [],
    )


def _state(
    models: list[ModelLifecycleSnapshot], *, seen: dict[str, datetime] | None = None
) -> LifecycleStateStore:
    now = datetime(2026, 12, 20, tzinfo=UTC)
    return LifecycleStateStore(
        generated_at=now,
        models={model.model_id: model for model in models},
        seen_model_ids=seen or {model.model_id: now for model in models},
    )


def test_new_endpoint_is_endpoint_added_not_a_price_cut() -> None:
    now = datetime(2026, 12, 26, 16, 2, tzinfo=UTC)
    prev = _state([_snap(endpoints=[_endpoint()])])
    current = _snap(
        prompt="2.000000",
        completion="10.000000",
        endpoints=[
            _endpoint(),
            _endpoint(
                provider="Chutes",
                name="Chutes | acme/model",
                prompt="2.000000",
                completion="10.000000",
            ),
        ],
    )

    events, quarantined = detect_lifecycle_events(prev, [current], now=now)

    assert [event.event for event in events] == ["endpoint_added"]
    assert events[0].provider_name == "Chutes"
    assert quarantined == set()


def test_endpoint_price_change_is_tracked_per_endpoint() -> None:
    now = datetime(2026, 12, 26, 16, 2, tzinfo=UTC)
    prev = _state(
        [_snap(endpoints=[_endpoint(prompt="1.000000", completion="2.000000")])]
    )
    current = _snap(
        prompt="1.250000",
        completion="2.000000",
        endpoints=[_endpoint(prompt="1.250000", completion="2.000000")],
    )

    events, _ = detect_lifecycle_events(prev, [current], now=now)

    assert len(events) == 1
    event = events[0]
    assert event.event == "endpoint_price_change"
    assert event.field == "prompt"
    assert event.provider_name == "Tinfoil"
    assert event.old_value == "1.000000"
    assert event.new_value == "1.250000"
    assert event.details == {"direction": "hike", "pct_change": 0.25}


def test_one_point_one_top_level_delta_without_endpoint_move_is_quarantined() -> None:
    now = datetime(2026, 12, 23, 0, 31, tzinfo=UTC)
    prev = _state(
        [
            _snap(
                prompt="5.000000",
                completion="30.000000",
                endpoints=[_endpoint(prompt="5.000000", completion="30.000000")],
            )
        ]
    )
    current = _snap(
        prompt="5.500000",
        completion="33.000000",
        endpoints=[_endpoint(prompt="5.000000", completion="30.000000")],
    )

    events, quarantined = detect_lifecycle_events(prev, [current], now=now)

    assert quarantined == {"acme/model"}
    assert [event.event for event in events] == ["unverified_top_level_delta"]


def test_params_fields_and_expiration_events() -> None:
    now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    prev = _state(
        [
            _snap(
                params=("temperature", "tools", "web_search", "logprobs"),
                fields=("prompt", "completion", "web_search"),
            )
        ]
    )
    current = _snap(
        params=("temperature", "tools"),
        fields=("prompt", "completion"),
        expiration_date="2027-01-05",
    )

    events, _ = detect_lifecycle_events(prev, [current], now=now)

    by_name = {event.event: event for event in events}
    assert by_name["params_removed"].details == {"params": ["logprobs", "web_search"]}
    assert by_name["field_removed"].field == "web_search"
    assert by_name["expiration_set"].new_value == "2027-01-05"
    assert by_name["expiration_approaching"].details == {"days_remaining": 10}


def test_model_delisted_and_relisted() -> None:
    now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    model = _snap()
    prev = _state([model])

    delisted, _ = detect_lifecycle_events(prev, [], now=now)
    assert [event.event for event in delisted] == ["model_delisted"]

    empty_prev = LifecycleStateStore(
        generated_at=now,
        models={},
        seen_model_ids={"acme/model": datetime(2026, 12, 1, tzinfo=UTC)},
    )
    relisted, _ = detect_lifecycle_events(empty_prev, [model], now=now)
    assert [event.event for event in relisted] == ["model_relisted"]


def test_variants_are_excluded_from_default_events() -> None:
    now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    variant = _snap(model_id="acme/model:batch")
    prev = _state([variant])

    default_events, _ = detect_lifecycle_events(prev, [], now=now)
    included_events, _ = detect_lifecycle_events(
        prev, [], now=now, include_variants=True
    )

    assert default_events == []
    assert [event.event for event in included_events] == ["model_delisted"]


def test_suppressed_ids_and_lifecycle_store_seen_registry() -> None:
    now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    previous = _state([_snap()], seen={"acme/model": now})

    assert suppressed_new_model_ids(previous, now=now) == {"acme/model"}
    older = _state(
        [_snap()],
        seen={"acme/model": datetime(2026, 11, 1, tzinfo=UTC)},
    )
    assert suppressed_new_model_ids(older, now=now) == set()

    store = build_lifecycle_store([_snap()], previous=previous, now=now)
    assert "acme/model" in store.models
    assert store.seen_model_ids["acme/model"] == now


def test_effective_floor_change_is_opt_in() -> None:
    now = datetime(2026, 12, 26, 16, 2, tzinfo=UTC)
    prev = _state(
        [
            _snap(
                endpoints=[
                    _endpoint(
                        provider="Tinfoil",
                        name="Tinfoil | acme/model",
                        prompt="4.000000",
                        completion="20.000000",
                    ),
                ],
            ),
        ],
    )
    current = _snap(
        prompt="2.000000",
        completion="10.000000",
        endpoints=[
            _endpoint(
                provider="Tinfoil",
                name="Tinfoil | acme/model",
                prompt="4.000000",
                completion="20.000000",
            ),
            _endpoint(
                provider="Chutes",
                name="Chutes | acme/model",
                prompt="2.000000",
                completion="10.000000",
            ),
        ],
    )

    default_events, _ = detect_lifecycle_events(prev, [current], now=now)
    assert [e.event for e in default_events] == ["endpoint_added"]

    floor_events, _ = detect_lifecycle_events(
        prev,
        [current],
        now=now,
        include_effective_floor_change=True,
    )
    floors = [e for e in floor_events if e.event == "effective_floor_change"]
    assert {(e.field, e.old_value, e.new_value) for e in floors} == {
        ("prompt", "4.000000", "2.000000"),
        ("completion", "20.000000", "10.000000"),
    }
    for event in floors:
        assert event.details["direction"] == "cut"
        assert event.details["pct_change"] == -0.5
        assert event.details["endpoint_count_old"] == 1
        assert event.details["endpoint_count_new"] == 2
