"""함수 선언 투영 (설계서 11.2·11.3).

5장 ModelResult를 원천으로 $ref를 펼치고 title·$id·$schema를 제거하며,
oneOf/anyOf를 단일 object 구조로 투영한다. 결과는 공급자 중립 형태이다:
각 노드는 {"type", "nullable", ...}를 가진다. 공급자 SDK 타입으로의 최종
변환(지원 nullable 표현·미지원 키워드 처리)은 각 공급자 어댑터가 맡는다.

서버 전용으로 남기는 제약 (투영에서 제외): uniqueItems, oneOf 분기
상호배타, 모드별 weights 필수, 집합·합계 규칙, additionalProperties.
"""

from __future__ import annotations

import copy
import json
from functools import reduce
from pathlib import Path
from typing import Any

from ..config import PROJECT_ROOT
from . import FUNCTION_DESCRIPTION, FUNCTION_NAME

CONTRACT_PATH = PROJECT_ROOT / "config" / "contract.schema.json"
FUNCTION_SCHEMA_VERSION = "v2"

_KEPT_KEYWORDS = ("minLength", "maxLength", "pattern", "minimum", "maximum", "minItems", "maxItems")
_DROPPED = {"title", "$id", "$schema", "uniqueItems", "additionalProperties", "description", "$defs"}


class ProjectionError(Exception):
    """투영 불가 → 시작 구성 오류."""


def load_contract(path: Path = CONTRACT_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _infer_type(values: list) -> str:
    kinds = {type(v) for v in values}
    if kinds == {str}:
        return "string"
    raise ProjectionError("unsupported enum/const type")


def _project(node: dict, defs: dict) -> dict:
    if "$ref" in node:
        ref = node["$ref"]
        prefix = "#/$defs/"
        if not ref.startswith(prefix):
            raise ProjectionError("unsupported $ref")
        return _project(defs[ref[len(prefix):]], defs)
    for comb in ("oneOf", "anyOf"):
        if comb in node:
            parts = [_project(p, defs) for p in node[comb]]
            return reduce(_merge, parts)

    unknown = set(node) - _DROPPED - set(_KEPT_KEYWORDS) - {"type", "const", "enum", "properties", "required", "items"}
    if unknown:
        raise ProjectionError("unsupported keyword")

    out: dict[str, Any] = {}
    nullable = False
    t = node.get("type")
    if isinstance(t, list):
        nullable = "null" in t
        rest = [x for x in t if x != "null"]
        if len(rest) != 1:
            raise ProjectionError("unsupported type list")
        t = rest[0]
    if "const" in node:
        out["enum"] = [node["const"]]
        t = t or _infer_type(out["enum"])
    if "enum" in node:
        out["enum"] = list(node["enum"])
        t = t or _infer_type(out["enum"])
    if t is None:
        raise ProjectionError("missing type")
    out["type"] = t
    for k in _KEPT_KEYWORDS:
        if k in node:
            out[k] = node[k]
    if "properties" in node:
        out["properties"] = {name: _project(sub, defs) for name, sub in node["properties"].items()}
        out["required"] = list(node.get("required", []))
    if "items" in node:
        out["items"] = _project(node["items"], defs)
    out["nullable"] = nullable
    return out


def _merge(a: dict, b: dict) -> dict:
    if a["type"] == "null":
        return {**b, "nullable": True}
    if b["type"] == "null":
        return {**a, "nullable": True}
    if a["type"] != b["type"]:
        raise ProjectionError("incompatible union branches")
    out = copy.deepcopy(a)
    out["nullable"] = a["nullable"] or b["nullable"]
    if ("enum" in a) != ("enum" in b):
        raise ProjectionError("incompatible enum branches")
    if "enum" in a:
        out["enum"] = list(a["enum"]) + [v for v in b["enum"] if v not in a["enum"]]
    for k in _KEPT_KEYWORDS:
        if a.get(k) != b.get(k):
            raise ProjectionError("incompatible constraint branches")
    if a["type"] == "object":
        props: dict[str, Any] = {}
        for name in list(a.get("properties", {})) + [n for n in b.get("properties", {}) if n not in a.get("properties", {})]:
            pa = a.get("properties", {}).get(name)
            pb = b.get("properties", {}).get(name)
            props[name] = _merge(pa, pb) if pa is not None and pb is not None else copy.deepcopy(pa or pb)
        out["properties"] = props
        req_b = set(b.get("required", []))
        out["required"] = [r for r in a.get("required", []) if r in req_b]
    if a["type"] == "array":
        out["items"] = _merge(a["items"], b["items"])
    return out


def build_function_schema(contract: dict | None = None) -> dict:
    """기준 스키마 → 공급자 중립 함수 선언. 시작 시 1회 생성해 캐시한다."""
    contract = contract if contract is not None else load_contract()
    defs = contract["$defs"]
    parameters = _project(defs["ModelResult"], defs)
    if parameters["type"] != "object" or parameters["nullable"]:
        raise ProjectionError("ModelResult must project to a non-null object")
    return {
        "name": FUNCTION_NAME,
        "description": FUNCTION_DESCRIPTION,
        "schema_version": FUNCTION_SCHEMA_VERSION,
        "parameters": parameters,
    }
