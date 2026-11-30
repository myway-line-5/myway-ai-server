"""개발용 의미 평가 채점 (evaluation/scoring_rules.md, 설계서 14장).

입력: 사례 기대값(dev_cases.json의 expect) + 보조 규칙(dev_checks.json) + 서버 검증을 통과한 결과.
출력: 검사 항목별 통과 여부. 구조 통과(서버 검증)와 의미 통과를 분리해 집계한다 (T38).

- 업무 오류 사례: 기대 코드와 정확히 일치.
- 성공 사례: 역·제약·선호를 필드별로 비교. 가중치는 기본 수치 비교(허용 오차 0.000001),
  dev_checks.json의 weight_relations가 있는 사례만 관계 규칙으로 판정한다.
- suggested_name 허용 집합이 있는 사례는 그 집합 안이면 통과 (raw_name은 항상 정확 일치).
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Iterable

WEIGHT_TOLERANCE = Decimal("0.000001")
CRITERIA = ("duration", "transfers", "fare")
_RULE_RE = re.compile(r"^(duration|transfers|fare)(>=|<=|==|>|<)(duration|transfers|fare|[0-9]+(?:\.[0-9]+)?)$")


class RuleError(ValueError):
    pass


def _num(v: Any) -> Decimal | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, Decimal)):
        return Decimal(v)
    if isinstance(v, float):
        return Decimal(repr(v))
    return None


def parse_rule(rule: str) -> tuple[str, str, str]:
    m = _RULE_RE.match(rule.replace(" ", ""))
    if not m:
        raise RuleError(rule)
    return m.group(1), m.group(2), m.group(3)


def eval_rule(rule: str, weights: dict) -> bool:
    lhs, op, rhs = parse_rule(rule)
    a = _num(weights.get(lhs))
    b = _num(weights.get(rhs)) if rhs in CRITERIA else Decimal(rhs)
    if a is None or b is None:
        return False
    if op == "==":
        return abs(a - b) <= WEIGHT_TOLERANCE
    if op == ">":
        return a > b
    if op == "<":
        return a < b
    if op == ">=":
        return a >= b
    return a <= b


def _weights_equal(got: Any, exp: Any) -> bool:
    if exp is None or got is None:
        return got is None and exp is None
    if not isinstance(got, dict) or not isinstance(exp, dict):
        return False
    for k in CRITERIA:
        a, b = _num(got.get(k)), _num(exp.get(k))
        if a is None or b is None or abs(a - b) > WEIGHT_TOLERANCE:
            return False
    return True


def _station_checks(name: str, got: Any, exp: Any, allowed: Iterable[Any] | None) -> list[tuple[str, bool]]:
    if exp is None or got is None:
        return [(f"stations.{name}", got is None and exp is None)]
    out = [(f"stations.{name}.raw_name", isinstance(got, dict) and got.get("raw_name") == exp.get("raw_name"))]
    sug = got.get("suggested_name") if isinstance(got, dict) else object()
    if allowed is not None:
        out.append((f"stations.{name}.suggested_name", sug in list(allowed)))
    else:
        out.append((f"stations.{name}.suggested_name", sug == exp.get("suggested_name")))
    return out


def score_case(case: dict, checks: dict, error_code: str | None, conditions: dict | None) -> list[tuple[str, bool]]:
    """검증된 결과 하나를 채점. [(검사 이름, 통과)]."""
    expect = case["expect"]
    cid = case["id"]
    if expect["kind"] == "business_error":
        return [("error_code", error_code == expect["error_code"])]
    if error_code is not None or conditions is None:
        return [("kind_success", False)]

    exp = expect["conditions_example"]
    results: list[tuple[str, bool]] = [("kind_success", True)]
    allowed = checks.get("suggested_name_allowed", {}).get(cid, {})
    for st in ("origin", "destination"):
        results += _station_checks(st, conditions["stations"][st], exp["stations"][st], allowed.get(st))
    for k in ("max_duration_minutes", "max_transfers", "max_fare_krw"):
        results.append((f"constraints.{k}", conditions["constraints"][k] == exp["constraints"][k]))

    gp, ep = conditions["preference"], exp["preference"]
    if ep is None or gp is None:
        results.append(("preference", gp is None and ep is None))
        return results
    results.append(("preference.mode", gp["mode"] == ep["mode"]))
    results.append(("preference.priority", list(gp["priority"]) == list(ep["priority"])))
    relation = checks.get("weight_relations", {}).get(cid)
    if relation is None:
        results.append(("preference.weights", _weights_equal(gp["weights"], ep["weights"])))
    else:
        w = gp["weights"]
        for rule in relation["rules"]:
            results.append((f"preference.weights[{rule}]", isinstance(w, dict) and eval_rule(rule, w)))
    return results


def validate_checks_file(checks: dict, case_ids: set[str]) -> None:
    """보조 규칙 파일 자체 검사 (오타·없는 사례 ID 방지)."""
    for cid, rel in checks.get("weight_relations", {}).items():
        if cid not in case_ids:
            raise RuleError(f"unknown case id {cid}")
        for r in rel["rules"]:
            parse_rule(r)
    for cid in checks.get("suggested_name_allowed", {}):
        if cid not in case_ids:
            raise RuleError(f"unknown case id {cid}")
    for g in checks.get("groups", {}).values():
        for cid in g["cases"]:
            if cid not in case_ids:
                raise RuleError(f"unknown case id {cid}")
