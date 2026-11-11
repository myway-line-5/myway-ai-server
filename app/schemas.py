"""기준 JSON Schema 로컬 registry (설계서 5장).

example.invalid 식별자는 네트워크 조회 대상이 아니다. 번들과 세 진입
스키마를 로컬 registry에 등록해 검증한다.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from .config import PROJECT_ROOT

CONFIG_DIR = PROJECT_ROOT / "config"
ENTRY_SCHEMAS = ("InterpretRequest", "InterpretResponse", "ModelResult")


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def registry() -> Registry:
    bundle = _load(CONFIG_DIR / "contract.schema.json")
    resources = [(bundle["$id"], Resource.from_contents(bundle, default_specification=DRAFT202012))]
    return Registry().with_resources(resources)


@lru_cache(maxsize=None)
def validator(entry: str) -> Draft202012Validator:
    if entry not in ENTRY_SCHEMAS:
        raise KeyError(entry)
    schema = _load(CONFIG_DIR / f"{entry}.schema.json")
    return Draft202012Validator(schema, registry=registry())
