from datetime import UTC, datetime
from decimal import Decimal

from modelwatch.providers.schemas import (
    CanonicalLongContextTier,
    CanonicalModelRecord,
    CanonicalPricing,
    LifecycleStatus,
)
from modelwatch.providers.staging import (
    compute_candidate_diffs,
    evaluate_scrape_sanity,
    merge_staging_candidates,
)

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)


def _record(
    provider: str = "openai",
    model_id: str = "gpt-5",
    *,
    prompt: str | None = "2.000000",
    completion: str | None = "10.000000",
    status: LifecycleStatus = "active",
    deprecation_date: str | None = None,
    sunset_date: str | None = None,
    region: str | None = None,
    tiers: list[CanonicalLongContextTier] | None = None,
) -> CanonicalModelRecord:
    return CanonicalModelRecord(
        provider=provider,  # type: ignore[arg-type]
        model_id=model_id,
        region=region,
        pricing=CanonicalPricing(
            prompt=prompt,
            completion=completion,
            long_context_tiers=tiers or [],
        ),
        lifecycle_status=status,
        deprecation_date=deprecation_date,
        sunset_date=sunset_date,
        source_url="https://example.com/pricing",
        source_kind="official_docs_page",
        fetched_at=NOW,
    )


def test_canonical_key_includes_region_when_present() -> None:
    global_rec = _record(provider="openai", model_id="gpt-5")
    regional_rec = _record(
        provider="bedrock",
        model_id="anthropic.claude-sonnet-4",
        region="us-east-1",
    )
    assert global_rec.canonical_key() == "openai:gpt-5"
    assert regional_rec.canonical_key() == "bedrock:us-east-1:anthropic.claude-sonnet-4"


def test_sanity_passes_for_normal_update() -> None:
    prev = [_record(model_id=f"m{i}") for i in range(10)]
    curr = [_record(model_id=f"m{i}") for i in range(9)]
    result = evaluate_scrape_sanity(
        prev,
        curr,
        expected_schema_checksum="abc",
        actual_schema_checksum="abc",
        previous_parser_version="v1",
        current_parser_version="v1",
    )
    assert result.ok
    assert result.reasons == []


def test_sanity_flags_catalog_drop_over_80_pct() -> None:
    prev = [_record(model_id=f"m{i}") for i in range(10)]
    curr = [_record(model_id="m0")]
    result = evaluate_scrape_sanity(prev, curr)
    assert not result.ok
    assert any("catalog_drop_exceeds_limit" in r for r in result.reasons)


def test_sanity_flags_fetch_errors() -> None:
    prev = [_record(model_id=f"m{i}") for i in range(3)]
    curr = [_record(model_id="m0")]
    result = evaluate_scrape_sanity(
        prev,
        curr,
        fetch_errors=["azure_region_westus3: 503 Service Unavailable"],
    )
    assert not result.ok
    assert any(r.startswith("fetch_errors:1:") for r in result.reasons)

    ok_result = evaluate_scrape_sanity(prev, prev, fetch_errors=[])
    assert ok_result.ok


def test_sanity_flags_empty_catalog() -> None:
    prev = [_record(model_id="m0")]
    result = evaluate_scrape_sanity(prev, [])
    assert not result.ok
    assert "empty_catalog" in result.reasons


def test_sanity_flags_checksum_and_parser_version_drift() -> None:
    rec = [_record()]
    result = evaluate_scrape_sanity(
        rec,
        rec,
        expected_schema_checksum="oldhash",
        actual_schema_checksum="newhash",
        previous_parser_version="openai-md-v1",
        current_parser_version="openai-md-v2",
    )
    assert not result.ok
    assert any("schema_checksum_mismatch" in r for r in result.reasons)
    assert any("parser_version_changed" in r for r in result.reasons)


def test_sanity_flags_out_of_bounds_prices_and_tiers() -> None:
    curr = [
        _record(model_id="bad-high", prompt="999.000000"),
        _record(model_id="bad-neg", completion="-1.000000"),
        _record(
            model_id="bad-tier",
            tiers=[
                CanonicalLongContextTier(
                    min_prompt_tokens=200_000,
                    prompt="750.000000",
                ),
            ],
        ),
    ]
    result = evaluate_scrape_sanity([], curr, max_price_per_m=Decimal("500"))
    assert not result.ok
    assert any("bad-high.prompt" in r for r in result.reasons)
    assert any("bad-neg.completion" in r for r in result.reasons)
    assert any("bad-tier.long_context[0].prompt" in r for r in result.reasons)


def test_sanity_flags_duplicate_keys() -> None:
    result = evaluate_scrape_sanity(
        [],
        [_record(model_id="dup"), _record(model_id="dup")],
    )
    assert not result.ok
    assert any("duplicate_model_keys:openai:dup" in r for r in result.reasons)


def test_compute_candidate_diffs_detects_all_changes_and_stages_on_failure() -> None:
    prev = [
        _record(model_id="removed"),
        _record(
            model_id="changed",
            prompt="2.000000",
            status="active",
            deprecation_date=None,
            sunset_date=None,
        ),
    ]
    curr = [
        _record(model_id="added"),
        _record(
            model_id="changed",
            prompt="3.000000",
            status="sunset_scheduled",
            deprecation_date="2026-12-01",
            sunset_date="2027-02-01",
        ),
    ]
    bad_sanity = evaluate_scrape_sanity(
        prev,
        curr,
        expected_schema_checksum="a",
        actual_schema_checksum="b",
    )
    diffs = compute_candidate_diffs(
        "openai",
        prev,
        curr,
        source_url="https://developers.openai.com/api/docs/pricing.md",
        source_kind="official_docs_page",
        content_hash="sha256:test",
        parser_version="openai-md-v1",
        detected_at=NOW,
        sanity=bad_sanity,
    )
    kinds = {(d.model_id, d.kind, d.field) for d in diffs}
    assert ("added", "model_added", None) in kinds
    assert ("removed", "model_removed", None) in kinds
    assert ("changed", "price_changed", "prompt") in kinds
    assert ("changed", "status_changed", "lifecycle_status") in kinds
    assert ("changed", "deprecation_changed", "deprecation_date") in kinds
    assert ("changed", "sunset_changed", "sunset_date") in kinds
    assert all(d.status == "pending" for d in diffs)

    merged = merge_staging_candidates([], diffs, max_candidates=3)
    assert len(merged) == 3


def test_compute_candidate_diffs_force_stage_docs_only_stages_non_api() -> None:
    ok_sanity = evaluate_scrape_sanity([], [_record()])
    doc_diffs = compute_candidate_diffs(
        "openai",
        [],
        [_record()],
        source_url="https://example.com",
        source_kind="official_docs_page",
        content_hash="h",
        parser_version="v1",
        detected_at=NOW,
        sanity=ok_sanity,
        force_stage_docs=True,
    )
    api_diffs = compute_candidate_diffs(
        "openai",
        [],
        [_record()],
        source_url="https://example.com",
        source_kind="public_api",
        content_hash=None,
        parser_version="v1",
        detected_at=NOW,
        sanity=ok_sanity,
        force_stage_docs=True,
    )
    assert doc_diffs[0].status == "pending"
    assert api_diffs[0].status == "auto_verified"
