import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from modelwatch.cli import main as cli_main
from modelwatch.policy import (
    PolicyConfig,
    evaluate_policy,
    load_policy_config,
)


def _write_feed(tmp_path: Path) -> Path:
    feed = tmp_path / "v1"
    (feed / "contracts").mkdir(parents=True)
    (feed / "index.json").write_text(
        json.dumps({"schema_version": "1", "models": [{"id": "acme/demo"}]}),
        encoding="utf-8",
    )
    contract = {
        "schema_version": "1",
        "model": {
            "id": "acme/demo",
            "supported_parameters": ["temperature", "tools"],
            "expiration_date": "2099-01-01",
        },
        "pricing_per_million": {
            "standard": {"prompt": "2.000000", "completion": "4.000000"},
            "minimum": {},
        },
        "endpoints": [
            {"provider_name": "DeepInfra", "uptime_last_30m": 99.0},
        ],
        "active_changes": [],
        "recent_events": [
            {
                "detected_at": "2026-12-26T16:02:00Z",
                "event": "endpoint_added",
                "model_id": "acme/demo",
                "provider_name": "Chutes",
                "endpoint_name": "Chutes | acme/demo",
            }
        ],
    }
    (feed / "contracts" / "acme__demo.json").write_text(
        json.dumps(contract),
        encoding="utf-8",
    )
    return feed


def _write_config(path: Path, feed: Path, *, max_prompt: str = "1.0") -> Path:
    path.write_text(
        f"""
feed = "{feed}"
max_hike_pct = 15

[[models]]
id = "acme/demo"
max_prompt_per_m = {max_prompt}
require_parameters = ["tools"]
min_endpoints = 1
min_uptime_30m = 98.0
warn_expiration_days = 10
""",
        encoding="utf-8",
    )
    return path


def test_load_policy_config_and_price_ceiling_failure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    feed = _write_feed(tmp_path)
    config_path = _write_config(tmp_path / "modelwatch.toml", feed, max_prompt="1.0")

    config = load_policy_config(config_path)
    assert config.models[0].id == "acme/demo"

    exit_code = cli_main(["check", "--config", str(config_path)])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "FAIL acme/demo [price_ceiling]" in captured.out


def test_check_passes_under_ceiling(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    feed = _write_feed(tmp_path)
    config_path = _write_config(tmp_path / "modelwatch.toml", feed, max_prompt="3.0")

    exit_code = cli_main(["check", "--config", str(config_path)])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "OK: 1 model(s) checked" in captured.out


def test_check_missing_model_and_bad_config_return_expected_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    feed = _write_feed(tmp_path)
    config_path = tmp_path / "modelwatch.toml"
    config_path.write_text(
        f"""
feed = "{feed}"
[[models]]
id = "acme/missing"
""",
        encoding="utf-8",
    )

    assert cli_main(["check", "--config", str(config_path)]) == 1
    assert "model_missing" in capsys.readouterr().out
    assert cli_main(["check", "--config", str(tmp_path / "nope.toml")]) == 2
    assert "config file not found" in capsys.readouterr().err


def test_policy_warns_on_expiration_and_active_hike(tmp_path: Path) -> None:
    feed = _write_feed(tmp_path)
    contract_path = feed / "contracts" / "acme__demo.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["model"]["expiration_date"] = "2026-12-31"
    contract["active_changes"] = [
        {
            "detected_at": "2026-12-26T00:31:00Z",
            "event": "price_change",
            "model_id": "acme/demo",
            "field": "completion",
            "details": {"direction": "hike", "pct_change": 0.2},
        }
    ]
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    config = PolicyConfig.model_validate(
        {
            "feed": str(feed),
            "max_hike_pct": 15,
            "models": [
                {
                    "id": "acme/demo",
                    "warn_expiration_days": 10,
                }
            ],
        },
    )

    findings = evaluate_policy(config, today=date(2026, 12, 26))

    codes = {(finding.severity, finding.code) for finding in findings}
    assert ("warn", "expiration_soon") in codes
    assert ("warn", "price_hike_pct") in codes


def test_init_scans_repo_for_known_model_ids(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    feed = _write_feed(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text(
        'MODEL = "acme/demo"\n',
        encoding="utf-8",
    )

    exit_code = cli_main(
        [
            "init",
            "--feed",
            str(feed),
            "--path",
            str(repo),
            "--output",
            "modelwatch.toml",
        ],
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "acme/demo" in captured.out
    written = (repo / "modelwatch.toml").read_text(encoding="utf-8")
    assert 'id = "acme/demo"' in written


def test_diff_prints_recent_events(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    feed = _write_feed(tmp_path)

    exit_code = cli_main(
        ["diff", "--model", "acme/demo", "--feed", str(feed)],
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "endpoint_added" in captured.out
    assert "Chutes" in captured.out


def test_cli_diff_missing_model_returns_1(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    feed = _write_feed(tmp_path)
    assert cli_main(["diff", "--model", "acme/nope", "--feed", str(feed)]) == 1
    assert "model not found" in capsys.readouterr().err


def test_policy_contract_dates_are_timezone_agnostic(tmp_path: Path) -> None:
    feed = _write_feed(tmp_path)
    config = PolicyConfig.model_validate(
        {"feed": str(feed), "models": [{"id": "acme/demo"}]},
    )
    findings = evaluate_policy(
        config,
        today=datetime(2026, 12, 26, tzinfo=UTC).date(),
    )
    assert findings == []


def test_check_sarif_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    feed = _write_feed(tmp_path)
    config_path = _write_config(tmp_path / "modelwatch.toml", feed, max_prompt="1.0")

    exit_code = cli_main(
        ["check", "--config", str(config_path), "--format", "sarif"],
    )
    captured = capsys.readouterr()

    assert exit_code == 1
    sarif = json.loads(captured.out)
    assert sarif["version"] == "2.1.0"
    run = sarif["runs"][0]
    assert run["tool"]["driver"]["name"] == "modelwatch"
    result = run["results"][0]
    assert result["ruleId"] == "price_ceiling"
    assert result["level"] == "error"
    assert result["locations"][0]["physicalLocation"]["region"]["startLine"] == 6


def test_http_etag_cache_and_offline_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    contract_json = json.dumps(
        {
            "schema_version": "1",
            "model": {
                "id": "acme/demo",
                "supported_parameters": ["tools"],
                "expiration_date": "2099-01-01",
            },
            "pricing_per_million": {
                "standard": {"prompt": "1.000000", "completion": "2.000000"},
                "minimum": {},
            },
            "endpoints": [{"provider_name": "DeepInfra", "uptime_last_30m": 99.0}],
            "active_changes": [],
            "recent_events": [],
        },
    )
    calls: list[dict[str, str] | None] = []

    class FakeResponse:
        def __init__(
            self,
            status_code: int,
            text: str,
            headers: dict[str, str],
        ) -> None:
            self.status_code = status_code
            self.text = text
            self.headers = headers

    def fake_get(
        url: str,
        *,
        timeout: float = 15.0,
        follow_redirects: bool = True,
        headers: dict[str, str] | None = None,
    ) -> FakeResponse:
        del url, timeout, follow_redirects
        calls.append(headers)
        if headers and headers.get("If-None-Match") == '"v1"':
            return FakeResponse(304, "", {"ETag": '"v1"'})
        return FakeResponse(200, contract_json, {"ETag": '"v1"'})

    monkeypatch.setattr("modelwatch.policy.httpx.get", fake_get)
    cache_dir = tmp_path / "cache"
    config_path = tmp_path / "modelwatch.toml"
    config_path.write_text(
        """
feed = "https://example.test/v1"

[[models]]
id = "acme/demo"
max_prompt_per_m = 2.0
""",
        encoding="utf-8",
    )

    # First call populates cache.
    assert (
        cli_main(
            ["check", "--config", str(config_path), "--cache-dir", str(cache_dir)],
        )
        == 0
    )
    assert calls[-1] is None

    # Second call sends If-None-Match and reuses body on 304.
    assert (
        cli_main(
            ["check", "--config", str(config_path), "--cache-dir", str(cache_dir)],
        )
        == 0
    )
    assert calls[-1] == {"If-None-Match": '"v1"'}

    # Offline mode serves cache without hitting network.
    count_before = len(calls)
    assert (
        cli_main(
            [
                "check",
                "--config",
                str(config_path),
                "--cache-dir",
                str(cache_dir),
                "--offline",
            ],
        )
        == 0
    )
    assert len(calls) == count_before

    # --no-cache bypasses conditional headers.
    assert (
        cli_main(
            [
                "check",
                "--config",
                str(config_path),
                "--cache-dir",
                str(cache_dir),
                "--no-cache",
            ],
        )
        == 0
    )
    assert calls[-1] is None

    # Empty offline cache fails cleanly with exit code 2.
    capsys.readouterr()
    assert (
        cli_main(
            [
                "check",
                "--config",
                str(config_path),
                "--cache-dir",
                str(tmp_path / "empty-cache"),
                "--offline",
            ],
        )
        == 2
    )
    assert "offline cache miss" in capsys.readouterr().err
