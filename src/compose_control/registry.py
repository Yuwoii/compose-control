import re
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_core import ErrorDetails

from compose_control.errors import ConfigError

NAME = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
DOCKER_REF = r"[a-zA-Z0-9][a-zA-Z0-9_.-]+"
K8S_REF = rf"{NAME}/(?=.{{1,253}}\Z){NAME}(\.{NAME})*"


def _not_empty(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be empty")
    return value


Text = Annotated[str, AfterValidator(_not_empty)]


class ServiceEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    name: str
    kind: Literal["docker", "k8s"]
    ref: str
    label: Text = ""  # replaced by the name below
    group: Text = "other"

    @model_validator(mode="before")
    @classmethod
    def _default_label(cls, data: Any) -> Any:
        if isinstance(data, dict) and "label" not in data and data.get("name"):
            return {**data, "label": data["name"]} if isinstance(data["name"], str) else data
        return data

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not re.fullmatch(NAME, value):
            raise ValueError(
                "must be 1 to 63 lower-case letters, digits and '-', starting and ending with a letter or digit"
            )
        return value

    @field_validator("ref")
    @classmethod
    def _check_ref(cls, value: str, info: ValidationInfo) -> str:
        kind = info.data.get("kind")  # absent when it is itself invalid
        if kind == "docker" and not re.fullmatch(DOCKER_REF, value):
            raise ValueError("must be a container name")
        if kind == "k8s" and not re.fullmatch(K8S_REF, value):
            raise ValueError("must be namespace/deployment")
        return value


def load_registry(path: Path) -> tuple[ServiceEntry, ...]:
    document = _read(path)
    if not isinstance(document, list) or not document:
        raise ConfigError([f"{path.name}: must be a list with at least one entry"])

    problems: list[str] = []
    entries: list[ServiceEntry] = []
    first_use: dict[str, int] = {}
    for number, raw in enumerate(document, 1):
        where = f"{path.name}: entry {number}"
        if not isinstance(raw, dict):
            problems.append(f"{where}: must be a mapping with name, kind and ref")
            continue
        name = raw.get("name")
        if isinstance(name, str) and name:
            if name.isprintable():
                where += f" ({name})"
            if first_use.setdefault(name, number) != number:
                problems.append(f"{where}: name: already used by entry {first_use[name]}")
        try:
            entries.append(ServiceEntry.model_validate(raw))
        except ValidationError as exc:
            problems += [f"{where}: {_describe(error)}" for error in exc.errors()]
    if problems:
        raise ConfigError(problems)
    return tuple(entries)


def _read(path: Path) -> Any:
    if path.is_dir():
        raise ConfigError(
            [f"{path}: is a directory; Docker creates one when the mounted file does not exist on the host"]
        )
    try:
        return yaml.safe_load(path.read_bytes())
    except OSError as exc:
        raise ConfigError([f"{path}: cannot be read: {exc.strerror}"]) from exc
    except (yaml.YAMLError, ValueError) as exc:  # ValueError: a date such as 2026-13-01
        mark = getattr(exc, "problem_mark", None)
        place = f" (line {mark.line + 1}, column {mark.column + 1})" if mark else ""
        raise ConfigError([f"{path.name}: is not valid YAML{place}"]) from exc


def _describe(error: ErrorDetails) -> str:
    field = ".".join(repr(part)[1:-1] if isinstance(part, str) else str(part) for part in error["loc"])
    match error["type"]:
        case "missing":
            text = "is missing"
        case "extra_forbidden":
            text = "unknown field"
        case "string_type":
            text = "must be text; put numbers and words like yes or null in quotes"
        case "literal_error":
            text = 'must be "docker" or "k8s"'
        case "value_error":
            text = str(error["ctx"]["error"])
        case _:
            text = error["msg"]
    return f"{field}: {text}"
