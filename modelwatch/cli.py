"""ModelWatch command line interface (``modelwatch check|init|diff``)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

from modelwatch.policy import (
    DEFAULT_FEED,
    ContractMissingError,
    FeedError,
    PolicyConfigError,
    evaluate_policy,
    format_findings,
    format_findings_sarif,
    load_contract,
    load_feed_index,
    load_policy_config,
)

SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "dist",
        "build",
        "__pycache__",
        ".next",
        ".turbo",
        "coverage",
    },
)
SCAN_EXTENSIONS = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".json",
        ".toml",
        ".yaml",
        ".yml",
        ".md",
        ".txt",
        ".env",
        ".example",
        ".sh",
    },
)
MAX_SCAN_BYTES = 2_000_000
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9_.~-]+/[A-Za-z0-9_.:~-]+$")


def _feed_option(config_feed: str, override: str | None) -> str:
    return override if override else config_feed


def _cmd_check(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    cache_dir = Path(args.cache_dir) if args.cache_dir else None
    try:
        config = load_policy_config(config_path)
        if args.feed:
            config = config.model_copy(update={"feed": args.feed})
        findings = evaluate_policy(
            config,
            cache_dir=cache_dir,
            offline=args.offline,
            no_cache=args.no_cache,
        )
    except (PolicyConfigError, FeedError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        payload = [
            {
                "severity": finding.severity,
                "code": finding.code,
                "model_id": finding.model_id,
                "message": finding.message,
            }
            for finding in findings
        ]
        print(json.dumps(payload, sort_keys=True))
    elif args.format == "sarif":
        sarif = format_findings_sarif(findings, config_path=config_path)
        print(json.dumps(sarif, indent=2, sort_keys=True))
    else:
        print(format_findings(findings, checked=len(config.models)))
    return 1 if any(finding.severity == "fail" for finding in findings) else 0


def _scan_files(root: Path, known_ids: list[str]) -> list[str]:
    found: set[str] = set()
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.parts):
            continue
        if path.suffix.lower() not in SCAN_EXTENSIONS and path.name not in {
            "Dockerfile",
            "Makefile",
        }:
            continue
        try:
            if path.stat().st_size > MAX_SCAN_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for model_id in known_ids:
            if model_id in text:
                found.add(model_id)
    return sorted(found)


def _render_policy_toml(feed: str, model_ids: list[str]) -> str:
    lines = [
        f"feed = {json.dumps(feed)}",
        "max_hike_pct = 15",
        "",
    ]
    for model_id in model_ids:
        lines.extend(
            [
                "[[models]]",
                f"id = {json.dumps(model_id)}",
                "",
            ],
        )
    return "\n".join(lines).rstrip() + "\n"


def _cmd_init(args: argparse.Namespace) -> int:
    root = Path(args.path).resolve()
    cache_dir = Path(args.cache_dir) if args.cache_dir else None
    try:
        index_models = load_feed_index(
            args.feed,
            cache_dir=cache_dir,
            offline=args.offline,
            no_cache=args.no_cache,
        )
    except FeedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    known_ids = sorted(
        {
            str(item["id"])
            for item in index_models
            if isinstance(item.get("id"), str) and MODEL_ID_RE.match(str(item["id"]))
        },
    )
    found = _scan_files(root, known_ids)
    output = Path(args.output)
    if not output.is_absolute():
        output = root / output
    output.write_text(_render_policy_toml(args.feed, found), encoding="utf-8")
    print(f"wrote {output} with {len(found)} model(s)")
    for model_id in found:
        print(f"  {model_id}")
    return 0


def _format_event(event: dict[str, object]) -> str:
    detected = str(event.get("detected_at", ""))
    name = str(event.get("event", "event"))
    model_id = str(event.get("model_id", ""))
    parts = [detected[:19], name, model_id]
    if event.get("field"):
        parts.append(f"field={event['field']}")
    if event.get("provider_name"):
        provider = str(event["provider_name"])
        if event.get("endpoint_name"):
            provider = f"{provider}|{event['endpoint_name']}"
        parts.append(f"provider={provider}")
    if event.get("old_value") is not None or event.get("new_value") is not None:
        parts.append(f"{event.get('old_value')} -> {event.get('new_value')}")
    return "  ".join(parts)


def _cmd_diff(args: argparse.Namespace) -> int:
    cache_dir = Path(args.cache_dir) if args.cache_dir else None
    try:
        contract = load_contract(
            args.feed,
            args.model,
            cache_dir=cache_dir,
            offline=args.offline,
            no_cache=args.no_cache,
        )
    except ContractMissingError:
        print(f"error: model not found in feed: {args.model}", file=sys.stderr)
        return 1
    except FeedError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    recent = contract.get("recent_events")
    events = (
        [item for item in recent if isinstance(item, dict)]
        if isinstance(recent, list)
        else []
    )
    if args.json:
        print(json.dumps(events, sort_keys=True))
        return 0
    print(f"{args.model}: {len(events)} recent event(s)")
    for event in events[: args.limit]:
        print(f"  {_format_event(event)}")
    return 0


def _add_cache_args(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "--cache-dir",
        default=None,
        help="HTTP feed cache directory (default: XDG cache / MODELWATCH_CACHE_DIR)",
    )
    subparser.add_argument(
        "--offline",
        action="store_true",
        help="read HTTP feeds only from the local cache without network requests",
    )
    subparser.add_argument(
        "--no-cache",
        action="store_true",
        help="bypass the HTTP ETag cache for this command",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="modelwatch",
        description="Check pinned LLM models for lifecycle and pricing drift.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    check = subparsers.add_parser("check", help="evaluate modelwatch.toml policy")
    check.add_argument("--config", "-c", default="modelwatch.toml")
    check.add_argument("--feed", default=None)
    check.add_argument(
        "--format",
        choices=["text", "json", "sarif"],
        default="text",
    )
    _add_cache_args(check)
    check.set_defaults(func=_cmd_check)

    init = subparsers.add_parser("init", help="scan a repo and write modelwatch.toml")
    init.add_argument("--feed", default=DEFAULT_FEED)
    init.add_argument("--path", default=".")
    init.add_argument("--output", default="modelwatch.toml")
    _add_cache_args(init)
    init.set_defaults(func=_cmd_init)

    diff = subparsers.add_parser("diff", help="show recent events for one model")
    diff.add_argument("--model", "-m", required=True)
    diff.add_argument("--feed", default=DEFAULT_FEED)
    diff.add_argument("--limit", type=int, default=20)
    diff.add_argument("--json", action="store_true")
    _add_cache_args(diff)
    diff.set_defaults(func=_cmd_diff)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())


# Referenced by docs / tests to make the current date injectable in future.
def _utc_today() -> str:
    return datetime.now(UTC).date().isoformat()
