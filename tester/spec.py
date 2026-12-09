"""Checks JSON against the schemas in our copies of system-openapi.yaml and tester-openapi.yaml."""

import hashlib
import json
import re
from collections.abc import Iterator
from datetime import date, datetime
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml
from jsonschema import Draft202012Validator, FormatChecker, ValidationError, validators
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

SPEC = Path(__file__).resolve().parents[1] / "system-openapi.yaml"
TESTER_SPEC = SPEC.with_name("tester-openapi.yaml")

DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
DATE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})")

FORMATS = FormatChecker(formats=())


@FORMATS.checks("date", raises=ValueError)
def _is_date(value: object) -> bool:
    # The spec's dates are YYYY-MM-DD; fromisoformat alone also takes forms like 20261005.
    if not isinstance(value, str):
        return True
    return DATE.fullmatch(value) is not None and bool(date.fromisoformat(value))


@FORMATS.checks("date-time", raises=ValueError)
def _is_date_time(value: object) -> bool:
    if not isinstance(value, str):
        return True
    return DATE_TIME.fullmatch(value) is not None and bool(datetime.fromisoformat(value.upper()))


_ITEMS = Draft202012Validator.VALIDATORS["items"]
# Items already found valid, as (id of the items schema, digest of the item). Bounded, since a
# warm instance keeps it across runs.
_valid_items: set[tuple[int, bytes]] = set()
MAX_VALID_ITEMS = 50_000


def _items(validator: Any, items: Any, instance: Any, schema: dict[str, Any]
           ) -> Iterator[ValidationError]:
    """The items keyword, skipping an item already found valid against the same schema.

    An item's validity doesn't depend on the array around it, and successive snapshots repeat
    most of their incidents and audit entries, so each is checked once. An invalid item is
    checked again each time, with the same errors and paths.
    """
    if items is False or "prefixItems" in schema or not validator.is_type(instance, "array"):
        yield from _ITEMS(validator, items, instance, schema)
        return
    for index, item in enumerate(instance):
        # The spec's schema dicts live as long as the cached spec, so their ids stay unique.
        encoded = json.dumps(item, sort_keys=True, separators=(",", ":")).encode()
        key = (id(items), hashlib.blake2b(encoded, digest_size=16).digest())
        if key in _valid_items:
            continue
        errors = list(validator.descend(instance=item, schema=items, path=index))
        if errors:
            yield from errors
            continue
        if len(_valid_items) >= MAX_VALID_ITEMS:
            _valid_items.clear()
        _valid_items.add(key)


_Validator = validators.extend(Draft202012Validator, {"items": _items})


@cache
def _spec(path: Path = SPEC) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


@cache
def _validator(pointer: str, path: Path = SPEC) -> Draft202012Validator:
    # Each spec is one resource, so its internal #/components/... refs resolve against it.
    uri = f"urn:tracer:{path.stem}"
    registry = Registry().with_resource(uri, Resource(_spec(path), DRAFT202012))
    return _Validator(
        {"$ref": f"{uri}#{quote(pointer, safe='/~')}"},
        registry=registry,
        format_checker=FORMATS,
    )


def _escape(segment: str) -> str:
    return segment.replace("~", "~0").replace("/", "~1")


def _errors(pointer: str, instance: Any, path: Path = SPEC) -> list[str]:
    validator = _validator(pointer, path)
    errors = sorted(validator.iter_errors(instance), key=lambda e: list(e.absolute_path))
    return [f"{e.json_path}: {e.message}" for e in errors]


def schema_errors(name: str, instance: Any) -> list[str]:
    """Problems with `instance` against components.schemas[name]; empty when it's valid."""
    return _errors(f"/components/schemas/{_escape(name)}", instance)


def declared_fields(name: str, instance: dict[str, Any]) -> dict[str, Any]:
    """Shared response fields only; implementations may return additional metadata."""
    return {key: instance.get(key) for key in _spec()["components"]["schemas"][name]["properties"]}


def report_errors(report: Any) -> list[str]:
    """Shared SuiteReport plus the class's model measure, without editing the pod's copy."""
    errors = _errors("/components/schemas/SuiteReport", report, TESTER_SPEC)
    coverage = report.get("coverage") if isinstance(report, dict) else None
    if isinstance(coverage, dict) and "model" in coverage:
        errors += [error.replace("$", "$.coverage.model", 1)
                   for error in _errors("/components/schemas/CoverageMeasure", coverage["model"],
                                        TESTER_SPEC)]
    return errors


def tags() -> list[str]:
    """The system spec's tags, in its order: one per component."""
    return [tag["name"] for tag in _spec()["tags"]]


def operation_tags(method: str, template: str) -> list[str]:
    """The tags of one operation in the system spec; empty when the spec doesn't define it."""
    return _spec()["paths"].get(template, {}).get(method.lower(), {}).get("tags", [])


def response_errors(method: str, template: str, status: int, body: Any) -> list[str]:
    """Problems with a response body against the spec's schema for its operation and status.

    Empty when the body is valid or the spec gives no JSON schema for that status.
    """
    operation = _spec()["paths"].get(template, {}).get(method.lower(), {})
    responses = operation.get("responses", {})
    key = str(status) if str(status) in responses else "default"
    if key not in responses:
        return []
    response = responses[key]
    pointer = f"/paths/{_escape(template)}/{method.lower()}/responses/{key}"
    if "$ref" in response:
        pointer = response["$ref"].removeprefix("#")
        response = _spec()["components"]["responses"][pointer.rsplit("/", 1)[1]]
    if "application/json" not in response.get("content", {}):
        return []
    return _errors(f"{pointer}/content/application~1json/schema", body)
