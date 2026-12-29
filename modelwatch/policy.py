"""Policy loading and evaluation for ``modelwatch check``."""

from __future__ import annotations

import hashlib
import json
import os
import tomllib
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from modelwatch.history import encode_model_id

DEFAULT_FEED = "https://tartaruscode.github.io/ModelWatch/data/v1"
CACHE_DIR_ENV = "MODELWATCH_CACHE_DIR"
SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
SARIF_TOOL_URL = "https://github.com/TartarusCode/ModelWatch"
DEFAULT_FAIL_ON: tuple[str, ...] = (
    "model_missing",
    "expired",
    "price_ceiling",
    "missing_parameter",
    "insufficient_endpoints",
)
DEFAULT_WARN_ON: tuple[str, ...] = (
    "expiration_soon",
    "low_uptime",
    "price_hike_pct",
)
DIRECT_PROVIDERS: frozenset[str] = frozenset(
    {
        "openai",
        "anthropic",
        "google",
        "bedrock",
        "vertex",
        "azure",
        "together",
        "fireworks",
        "deepinfra",
    },
)
_CAPABILITY_FIELDS: frozenset[str] = frozenset(
    {"tools", "structured_outputs", "vision", "reasoning"},
)

Severity = Literal["fail", "warn"]


class PolicyConfigError(ValueError):
    """Raised when ``modelwatch.toml`` is missing or invalid."""


class FeedError(RuntimeError):
    """Raised when the feed cannot be fetched or parsed."""


class ContractMissingError(FeedError):
    """Raised when the requested model is not present in the feed."""


class ModelPolicy(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    max_prompt_per_m: Decimal | None = None
    max_completion_per_m: Decimal | None = None
    require_parameters: list[str] = Field(default_factory=list)
    min_endpoints: int | None = None
    min_uptime_30m: float | None = None
    warn_expiration_days: int = 30


class PolicyConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    feed: str = DEFAULT_FEED
    fail_on: list[str] = Field(default_factory=lambda: list(DEFAULT_FAIL_ON))
    warn_on: list[str] = Field(default_factory=lambda: list(DEFAULT_WARN_ON))
    max_hike_pct: float | None = None
    models: list[ModelPolicy] = Field(default_factory=list)


@dataclass(frozen=True)
class Finding:
    severity: Severity
    code: str
    model_id: str
    message: str


def load_policy_config(path: Path) -> PolicyConfig:
    if not path.exists():
        raise PolicyConfigError(f"config file not found: {path}")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise PolicyConfigError(f"cannot read config {path}: {exc}") from exc
    try:
        return PolicyConfig.model_validate(raw)
    except ValidationError as exc:
        raise PolicyConfigError(f"invalid config {path}: {exc}") from exc


def default_cache_dir() -> Path:
    override = os.environ.get(CACHE_DIR_ENV)
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "modelwatch" / "feed-cache"


def _cache_paths(cache_dir: Path, url: str) -> tuple[Path, Path]:
    key = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return cache_dir / f"{key}.body", cache_dir / f"{key}.meta.json"


def _load_cache_entry(
    cache_dir: Path,
    url: str,
) -> tuple[str | None, dict[str, str]]:
    body_path, meta_path = _cache_paths(cache_dir, url)
    if not body_path.exists():
        return None, {}
    try:
        body = body_path.read_text(encoding="utf-8")
    except OSError:
        return None, {}
    meta: dict[str, str] = {}
    if meta_path.exists():
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key in ("etag", "last_modified", "fetched_at"):
                    val = raw.get(key)
                    if isinstance(val, str) and val:
                        meta[key] = val
        except (OSError, json.JSONDecodeError):
            pass
    return body, meta


def _store_cache_entry(
    cache_dir: Path,
    url: str,
    *,
    body: str,
    etag: str | None,
    last_modified: str | None,
) -> None:
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        body_path, meta_path = _cache_paths(cache_dir, url)
        body_path.write_text(body, encoding="utf-8")
        meta: dict[str, str] = {
            "url": url,
            "fetched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        if etag:
            meta["etag"] = etag
        if last_modified:
            meta["last_modified"] = last_modified
        meta_path.write_text(json.dumps(meta, sort_keys=True), encoding="utf-8")
    except OSError:
        # Cache writes are best-effort; never fail a check on read-only $HOME.
        pass


def _read_feed_text(
    feed: str,
    relative: str,
    *,
    timeout: float = 15.0,
    cache_dir: Path | None = None,
    offline: bool = False,
    no_cache: bool = False,
) -> str:
    base = feed.rstrip("/")
    if base.startswith(("http://", "https://")):
        url = f"{base}/{relative}"
        use_cache = not no_cache
        resolved_cache = (
            cache_dir
            if cache_dir is not None
            else (default_cache_dir() if use_cache else None)
        )
        cached_body: str | None = None
        cached_meta: dict[str, str] = {}
        if resolved_cache is not None and (use_cache or offline):
            cached_body, cached_meta = _load_cache_entry(resolved_cache, url)
        if offline:
            if cached_body is not None:
                return cached_body
            raise FeedError(f"offline cache miss for {url}")
        headers: dict[str, str] = {}
        if use_cache and cached_body is not None:
            if "etag" in cached_meta:
                headers["If-None-Match"] = cached_meta["etag"]
            if "last_modified" in cached_meta:
                headers["If-Modified-Since"] = cached_meta["last_modified"]
        try:
            if headers:
                response = httpx.get(
                    url,
                    timeout=timeout,
                    follow_redirects=True,
                    headers=headers,
                )
            else:
                response = httpx.get(
                    url,
                    timeout=timeout,
                    follow_redirects=True,
                )
        except httpx.HTTPError as exc:
            raise FeedError(f"cannot fetch {url}: {exc}") from exc
        if response.status_code == 304 and cached_body is not None:
            return cached_body
        if response.status_code == 404:
            raise ContractMissingError(relative)
        if response.status_code >= 400:
            raise FeedError(
                f"feed returned HTTP {response.status_code} for {url}",
            )
        if use_cache and resolved_cache is not None:
            _store_cache_entry(
                resolved_cache,
                url,
                body=response.text,
                etag=response.headers.get("ETag"),
                last_modified=response.headers.get("Last-Modified"),
            )
        return response.text
    path = Path(base) / relative
    if not path.exists():
        raise ContractMissingError(relative)
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FeedError(f"cannot read {path}: {exc}") from exc


def load_feed_index(
    feed: str,
    *,
    cache_dir: Path | None = None,
    offline: bool = False,
    no_cache: bool = False,
) -> list[dict[str, object]]:
    text = _read_feed_text(
        feed,
        "index.json",
        cache_dir=cache_dir,
        offline=offline,
        no_cache=no_cache,
    )
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise FeedError(f"invalid index.json: {exc}") from exc
    if not isinstance(payload, dict):
        raise FeedError("invalid index.json: expected object")
    models = payload.get("models")
    if not isinstance(models, list):
        raise FeedError("invalid index.json: missing models list")
    return [item for item in models if isinstance(item, dict)]


def load_contract(
    feed: str,
    model_id: str,
    *,
    cache_dir: Path | None = None,
    offline: bool = False,
    no_cache: bool = False,
) -> dict[str, object]:
    relative = f"contracts/{encode_model_id(model_id)}.json"
    text = _read_feed_text(
        feed,
        relative,
        cache_dir=cache_dir,
        offline=offline,
        no_cache=no_cache,
    )
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise FeedError(f"invalid contract for {model_id}: {exc}") from exc
    if not isinstance(payload, dict):
        raise FeedError(f"invalid contract for {model_id}: expected object")
    return payload


def _parse_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _parse_date(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def _severity_for(code: str, config: PolicyConfig) -> Severity:
    if code in config.fail_on:
        return "fail"
    if code in config.warn_on:
        return "warn"
    return "fail" if code in DEFAULT_FAIL_ON else "warn"


def _finding(
    config: PolicyConfig,
    *,
    code: str,
    model_id: str,
    message: str,
) -> Finding:
    return Finding(
        severity=_severity_for(code, config),
        code=code,
        model_id=model_id,
        message=message,
    )


def _check_pricing(
    config: PolicyConfig,
    policy: ModelPolicy,
    contract: dict[str, object],
) -> list[Finding]:
    findings: list[Finding] = []
    pricing = contract.get("pricing_per_million")
    standard = pricing.get("standard") if isinstance(pricing, dict) else None
    if not isinstance(standard, dict):
        return findings
    prompt = _parse_decimal(standard.get("prompt"))
    completion = _parse_decimal(standard.get("completion"))
    if (
        policy.max_prompt_per_m is not None
        and prompt is not None
        and prompt > policy.max_prompt_per_m
    ):
        findings.append(
            _finding(
                config,
                code="price_ceiling",
                model_id=policy.id,
                message=(
                    f"prompt ${prompt}/M exceeds ceiling ${policy.max_prompt_per_m}/M"
                ),
            ),
        )
    if (
        policy.max_completion_per_m is not None
        and completion is not None
        and completion > policy.max_completion_per_m
    ):
        findings.append(
            _finding(
                config,
                code="price_ceiling",
                model_id=policy.id,
                message=(
                    f"completion ${completion}/M exceeds ceiling "
                    f"${policy.max_completion_per_m}/M"
                ),
            ),
        )
    return findings


def _check_contract(
    config: PolicyConfig,
    policy: ModelPolicy,
    contract: dict[str, object],
    *,
    today: date,
) -> list[Finding]:
    findings: list[Finding] = []
    model = contract.get("model")
    if not isinstance(model, dict):
        return [
            _finding(
                config,
                code="model_missing",
                model_id=policy.id,
                message="contract has no model object",
            ),
        ]

    supported_raw = model.get("supported_parameters")
    supported = (
        {str(item) for item in supported_raw}
        if isinstance(supported_raw, list)
        else set()
    )
    missing = sorted(set(policy.require_parameters) - supported)
    if missing:
        findings.append(
            _finding(
                config,
                code="missing_parameter",
                model_id=policy.id,
                message=f"missing required parameters: {', '.join(missing)}",
            ),
        )

    findings.extend(_check_pricing(config, policy, contract))

    endpoints_raw = contract.get("endpoints")
    endpoints = (
        [item for item in endpoints_raw if isinstance(item, dict)]
        if isinstance(endpoints_raw, list)
        else []
    )
    if policy.min_endpoints is not None and len(endpoints) < policy.min_endpoints:
        findings.append(
            _finding(
                config,
                code="insufficient_endpoints",
                model_id=policy.id,
                message=f"{len(endpoints)} endpoints, need {policy.min_endpoints}",
            ),
        )
    if policy.min_uptime_30m is not None:
        uptimes: list[tuple[str, float]] = []
        for item in endpoints:
            raw_uptime = item.get("uptime_last_30m")
            if isinstance(raw_uptime, (int, float)):
                uptimes.append(
                    (
                        str(
                            item.get("provider_name") or item.get("name") or "unknown",
                        ),
                        float(raw_uptime),
                    ),
                )
        if uptimes:
            worst_provider, worst_uptime = min(
                uptimes,
                key=lambda pair: pair[1],
            )
            if worst_uptime < policy.min_uptime_30m:
                findings.append(
                    _finding(
                        config,
                        code="low_uptime",
                        model_id=policy.id,
                        message=(
                            f"{worst_provider} uptime {worst_uptime:.2f}% < "
                            f"{policy.min_uptime_30m:.2f}%"
                        ),
                    ),
                )

    expiration = _parse_date(model.get("expiration_date"))
    if expiration is not None:
        if expiration < today:
            findings.append(
                _finding(
                    config,
                    code="expired",
                    model_id=policy.id,
                    message=f"expired on {expiration.isoformat()}",
                ),
            )
        elif expiration <= today + timedelta(days=policy.warn_expiration_days):
            findings.append(
                _finding(
                    config,
                    code="expiration_soon",
                    model_id=policy.id,
                    message=(
                        f"expires on {expiration.isoformat()} "
                        f"({(expiration - today).days} days)"
                    ),
                ),
            )

    if config.max_hike_pct is not None:
        active_raw = contract.get("active_changes")
        if isinstance(active_raw, list):
            for item in active_raw:
                if not isinstance(item, dict) or item.get("event") != "price_change":
                    continue
                details = item.get("details")
                if not isinstance(details, dict):
                    continue
                if details.get("direction") != "hike":
                    continue
                pct = details.get("pct_change")
                if isinstance(pct, (int, float)) and pct * 100 >= config.max_hike_pct:
                    findings.append(
                        _finding(
                            config,
                            code="price_hike_pct",
                            model_id=policy.id,
                            message=(
                                f"active {item.get('field', 'price')} hike "
                                f"{pct * 100:+.1f}%"
                            ),
                        ),
                    )
    return findings


def load_provider_catalog(
    feed: str,
    provider: str,
    *,
    cache_dir: Path | None = None,
    offline: bool = False,
    no_cache: bool = False,
) -> list[dict[str, object]]:
    relative = f"providers/{provider}.json"
    text = _read_feed_text(
        feed,
        relative,
        cache_dir=cache_dir,
        offline=offline,
        no_cache=no_cache,
    )
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise FeedError(f"invalid provider catalog for {provider}: {exc}") from exc
    if not isinstance(payload, dict):
        raise FeedError(f"invalid provider catalog for {provider}: expected object")
    models = payload.get("models")
    if not isinstance(models, list):
        raise FeedError(f"invalid provider catalog for {provider}: missing models")
    return [item for item in models if isinstance(item, dict)]


def parse_direct_provider_ref(model_id: str) -> tuple[str, str] | None:
    """Return ``(provider, rest)`` for ``<provider>:<id>`` refs, else ``None``."""
    if ":" not in model_id:
        return None
    provider, rest = model_id.split(":", 1)
    norm_provider = provider.strip().lower()
    if norm_provider not in DIRECT_PROVIDERS or not rest.strip():
        return None
    return norm_provider, rest.strip()


def _provider_canonical_key(record: dict[str, object]) -> str:
    provider = str(record.get("provider") or "").strip().lower()
    model_id = str(record.get("model_id") or "").strip()
    region = record.get("region")
    if isinstance(region, str) and region.strip():
        return f"{provider}:{region.strip()}:{model_id}"
    return f"{provider}:{model_id}"


def _match_provider_records(
    policy_id: str,
    rest: str,
    models: list[dict[str, object]],
) -> list[dict[str, object]]:
    # 1) Exact canonical key match (supports region-qualified & colon-bearing IDs).
    exact = [m for m in models if _provider_canonical_key(m) == policy_id]
    if exact:
        return exact
    # 2) Match bare model_id across regions when caller omitted region.
    by_id = [m for m in models if str(m.get("model_id") or "").strip() == rest]
    if by_id:
        return by_id
    return []


def _check_provider_record(
    config: PolicyConfig,
    policy: ModelPolicy,
    record: dict[str, object],
    *,
    all_models: list[dict[str, object]],
    today: date,
    label_prefix: str = "",
) -> list[Finding]:
    findings: list[Finding] = []
    prefix = f"{label_prefix}: " if label_prefix else ""

    pricing = record.get("pricing")
    if isinstance(pricing, dict):
        prompt = _parse_decimal(pricing.get("prompt"))
        completion = _parse_decimal(pricing.get("completion"))
        if (
            policy.max_prompt_per_m is not None
            and prompt is not None
            and prompt > policy.max_prompt_per_m
        ):
            findings.append(
                _finding(
                    config,
                    code="price_ceiling",
                    model_id=policy.id,
                    message=(
                        f"{prefix}prompt ${prompt}/M exceeds ceiling "
                        f"${policy.max_prompt_per_m}/M"
                    ),
                ),
            )
        if (
            policy.max_completion_per_m is not None
            and completion is not None
            and completion > policy.max_completion_per_m
        ):
            findings.append(
                _finding(
                    config,
                    code="price_ceiling",
                    model_id=policy.id,
                    message=(
                        f"{prefix}completion ${completion}/M exceeds ceiling "
                        f"${policy.max_completion_per_m}/M"
                    ),
                ),
            )

    if policy.require_parameters:
        caps = record.get("capabilities")
        caps_dict = caps if isinstance(caps, dict) else {}
        missing: list[str] = []
        for param in sorted(set(policy.require_parameters)):
            if param in _CAPABILITY_FIELDS:
                if caps_dict.get(param) is not True:
                    missing.append(param)
            else:
                missing.append(param)
        if missing:
            findings.append(
                _finding(
                    config,
                    code="missing_parameter",
                    model_id=policy.id,
                    message=(
                        f"{prefix}missing required capabilities: {', '.join(missing)}"
                    ),
                ),
            )

    status = str(record.get("lifecycle_status") or "active").lower()
    sunset = _parse_date(record.get("sunset_date"))
    replacement = record.get("replacement_model_id")
    repl_note = (
        f" (replacement: {replacement})"
        if isinstance(replacement, str) and replacement.strip()
        else ""
    )
    region = record.get("region")
    model_id_val = str(record.get("model_id") or "")
    parity_note = ""
    if (
        isinstance(region, str)
        and region.strip()
        and status in {"delisted", "sunset_scheduled", "deprecated"}
    ):
        active_regions = sorted(
            {
                str(other.get("region")).strip()
                for other in all_models
                if str(other.get("model_id") or "") == model_id_val
                and isinstance(other.get("region"), str)
                and str(other.get("region")).strip() != region.strip()
                and str(other.get("lifecycle_status") or "active").lower() == "active"
            },
        )
        if active_regions:
            parity_note = f"; still active in: {', '.join(active_regions)}"

    if status == "delisted" or (sunset is not None and sunset < today):
        when = f" on {sunset.isoformat()}" if sunset is not None else ""
        findings.append(
            _finding(
                config,
                code="expired",
                model_id=policy.id,
                message=f"{prefix}delisted{when}{repl_note}{parity_note}",
            ),
        )
    elif sunset is not None and sunset <= today + timedelta(
        days=policy.warn_expiration_days
    ):
        findings.append(
            _finding(
                config,
                code="expiration_soon",
                model_id=policy.id,
                message=(
                    f"{prefix}sunset scheduled on {sunset.isoformat()} "
                    f"({(sunset - today).days} days){repl_note}{parity_note}"
                ),
            ),
        )
    elif status in {"deprecated", "sunset_scheduled"}:
        detail = (
            f"sunset on {sunset.isoformat()}"
            if sunset is not None
            else f"status={status}"
        )
        findings.append(
            _finding(
                config,
                code="expiration_soon",
                model_id=policy.id,
                message=f"{prefix}{detail}{repl_note}{parity_note}",
            ),
        )
    return findings


def evaluate_policy(
    config: PolicyConfig,
    *,
    today: date | None = None,
    cache_dir: Path | None = None,
    offline: bool = False,
    no_cache: bool = False,
) -> list[Finding]:
    current_day = today or datetime.now(UTC).date()
    findings: list[Finding] = []
    provider_cache: dict[str, list[dict[str, object]] | None] = {}

    for policy in config.models:
        direct_ref = parse_direct_provider_ref(policy.id)
        if direct_ref is not None:
            provider, rest = direct_ref
            if provider not in provider_cache:
                try:
                    provider_cache[provider] = load_provider_catalog(
                        config.feed,
                        provider,
                        cache_dir=cache_dir,
                        offline=offline,
                        no_cache=no_cache,
                    )
                except ContractMissingError:
                    provider_cache[provider] = None
            models = provider_cache[provider]
            if models is None:
                findings.append(
                    _finding(
                        config,
                        code="model_missing",
                        model_id=policy.id,
                        message=(
                            f"provider catalog not found: providers/{provider}.json"
                        ),
                    ),
                )
                continue
            matched = _match_provider_records(policy.id, rest, models)
            if not matched:
                findings.append(
                    _finding(
                        config,
                        code="model_missing",
                        model_id=policy.id,
                        message=f"not present in providers/{provider}.json",
                    ),
                )
                continue
            multi_region = len(matched) > 1
            for record in matched:
                region = record.get("region")
                prefix = (
                    f"region={region}"
                    if multi_region and isinstance(region, str) and region.strip()
                    else ""
                )
                findings.extend(
                    _check_provider_record(
                        config,
                        policy,
                        record,
                        all_models=models,
                        today=current_day,
                        label_prefix=prefix,
                    ),
                )
            continue

        try:
            contract = load_contract(
                config.feed,
                policy.id,
                cache_dir=cache_dir,
                offline=offline,
                no_cache=no_cache,
            )
        except ContractMissingError:
            findings.append(
                _finding(
                    config,
                    code="model_missing",
                    model_id=policy.id,
                    message="not present in feed (delisted or unknown)",
                ),
            )
            continue
        findings.extend(
            _check_contract(config, policy, contract, today=current_day),
        )
    return findings


def _find_model_line(config_path: Path | None, model_id: str) -> int:
    if config_path is None or not config_path.exists():
        return 1
    try:
        for line_no, line in enumerate(
            config_path.read_text(encoding="utf-8").splitlines(),
            start=1,
        ):
            if model_id in line:
                return line_no
    except OSError:
        return 1
    return 1


def _sarif_artifact_uri(config_path: Path | None) -> str:
    if config_path is None:
        return "modelwatch.toml"
    try:
        return config_path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return config_path.as_posix()


def format_findings_sarif(
    findings: list[Finding],
    *,
    config_path: Path | None = None,
    tool_version: str = "0.1.0",
) -> dict[str, object]:
    uri = _sarif_artifact_uri(config_path)
    rule_ids = sorted({finding.code for finding in findings})
    rules = [
        {
            "id": rule_id,
            "name": rule_id,
            "shortDescription": {"text": f"ModelWatch policy rule: {rule_id}"},
        }
        for rule_id in rule_ids
    ]
    results = [
        {
            "ruleId": finding.code,
            "level": "error" if finding.severity == "fail" else "warning",
            "message": {"text": f"{finding.model_id}: {finding.message}"},
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": uri},
                        "region": {
                            "startLine": _find_model_line(
                                config_path,
                                finding.model_id,
                            ),
                        },
                    },
                },
            ],
        }
        for finding in findings
    ]
    return {
        "$schema": SARIF_SCHEMA,
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "modelwatch",
                        "version": tool_version,
                        "informationUri": SARIF_TOOL_URL,
                        "rules": rules,
                    },
                },
                "results": results,
            },
        ],
    }


def format_findings(findings: list[Finding], *, checked: int) -> str:
    if not findings:
        return f"OK: {checked} model(s) checked"
    lines = [
        f"{finding.severity.upper()} {finding.model_id} "
        f"[{finding.code}]: {finding.message}"
        for finding in findings
    ]
    fails = sum(1 for finding in findings if finding.severity == "fail")
    warns = len(findings) - fails
    lines.append(f"summary: {fails} failure(s), {warns} warning(s), {checked} checked")
    return "\n".join(lines)
