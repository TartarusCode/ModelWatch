import json
import sys
from pathlib import Path

from modelwatch.benchmark_health import (
    BenchmarkHealthError,
    assert_build_meta_healthy,
    assert_published_v1_healthy,
)

META_PATH = (
    Path(__file__).resolve().parent.parent / "web" / "public" / "data" / "meta.json"
)


def check_build_meta_file(path: Path, *, v1_dir: Path | None = None) -> None:
    payload = json.loads(path.read_text(encoding="utf-8"))
    benchmark_errors = int(payload["benchmark_errors"])
    model_count = int(payload["model_count"])
    endpoint_errors = int(payload.get("endpoint_errors", 0))
    raw_previous = payload.get("previous_model_count")
    previous_model_count = int(raw_previous) if raw_previous is not None else None
    resolved_v1 = v1_dir if v1_dir is not None else path.parent / "v1"
    try:
        assert_build_meta_healthy(
            benchmark_errors=benchmark_errors,
            model_count=model_count,
            endpoint_errors=endpoint_errors,
            previous_model_count=previous_model_count,
        )
        if resolved_v1.exists():
            assert_published_v1_healthy(
                resolved_v1,
                expected_model_count=model_count,
            )
    except BenchmarkHealthError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc


def main() -> None:
    check_build_meta_file(META_PATH)


if __name__ == "__main__":
    main()
