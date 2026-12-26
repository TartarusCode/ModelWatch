import json
from pathlib import Path

from pydantic import BaseModel


def dumps_json(data: object, *, indent: int | None = None) -> str:
    return json.dumps(
        data,
        indent=indent,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":") if indent is None else None,
    )


def dump_model(model: BaseModel, *, indent: int | None = None) -> str:
    return dumps_json(model.model_dump(mode="json"), indent=indent)


def dump_model_line(model: BaseModel) -> str:
    return json.dumps(
        model.model_dump(mode="json"),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )


def write_model_json(path: Path | str, model: BaseModel) -> None:
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(dump_model(model), encoding="utf-8")
