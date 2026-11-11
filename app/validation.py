"""입력·AI 결과 검증 (설계서 3·5·6·7·8장, 10장 validation.*).

처리 원칙
- 원본 객체는 수정하지 않고 항상 새 객체를 만든다.
- 숫자는 원시 JSON에서 Decimal로 보존 → 유한성 → 필드 범위 비교 →
  수학적 정수 여부 → int 변환 순서로 다룬다 (범위 확인 전 int 변환 금지).
- 문자열 비교는 NFC, 가중치 합계는 Decimal로 계산한다.
- 오류에는 입력 원문을 담지 않는다.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

from pydantic import ValidationError

from .config import Settings
from .errors import AppError, ErrorCode, message_too_long
from .models import (
    CRITERIA_ORDER,
    InterpretRequestAdapter,
    ModelResultAdapter,
    SearchConditionsAdapter,
)

STAGE_INPUT = "input"
STAGE_AI = "ai"

WEIGHT_SUM_TOLERANCE = Decimal("0.000001")

INT_FIELD_RANGES: dict[str, tuple[int, int]] = {
    "max_duration_minutes": (1, 1440),
    "max_transfers": (0, 50),
    "max_fare_krw": (0, 1000000),
}
WEIGHT_KEYS = ("duration", "transfers", "fare")

_ALLOWED_MESSAGE_CONTROLS = frozenset({"\t", "\n", "\r"})
_MEDIA_TYPE_RE = re.compile(r"\s*application/json\s*(?:;\s*charset\s*=\s*\"?utf-8\"?\s*)?", re.IGNORECASE)


class _Invalid(Exception):
    """내부 검증 실패 표식. 단계(stage)에 따라 코드로 변환된다."""


def _error_for(stage: str) -> AppError:
    if stage == STAGE_INPUT:
        return AppError(ErrorCode.INVALID_REQUEST)
    return AppError(ErrorCode.INVALID_AI_RESPONSE)


# ---------------------------------------------------------------- JSON 입출력


def _reject_constant(_name: str) -> Any:
    raise _Invalid()


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise _Invalid()
        result[key] = value
    return result


def strict_json_loads(text: str) -> Any:
    """중복 키·NaN·Infinity 거부, 모든 숫자를 Decimal로 보존."""
    return json.loads(
        text,
        object_pairs_hook=_no_duplicates,
        parse_float=Decimal,
        parse_int=Decimal,
        parse_constant=_reject_constant,
    )


def to_json_bytes(obj: Any) -> bytes:
    """Decimal을 정확한 십진수 표기로 직렬화 (반올림·문자열화 없음)."""
    return _dump(obj).encode("utf-8")


def _dump(obj: Any) -> str:
    if obj is None:
        return "null"
    if obj is True:
        return "true"
    if obj is False:
        return "false"
    if isinstance(obj, str):
        return json.dumps(obj, ensure_ascii=False)
    if isinstance(obj, int):
        return str(obj)
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError("non-finite")
        return str(obj)
    if isinstance(obj, dict):
        return "{" + ",".join(f"{json.dumps(k, ensure_ascii=False)}:{_dump(v)}" for k, v in obj.items()) + "}"
    if isinstance(obj, list):
        return "[" + ",".join(_dump(v) for v in obj) + "]"
    raise TypeError("unsupported type")


def check_media_type(content_type: str | None) -> None:
    if content_type is None or not _MEDIA_TYPE_RE.fullmatch(content_type):
        raise AppError(ErrorCode.INVALID_REQUEST)


# ---------------------------------------------------------------- 문자 검사


def _bad_char(ch: str, allow_controls: bool) -> bool:
    cp = ord(ch)
    if 0xD800 <= cp <= 0xDFFF:  # Cs
        return True
    if cp <= 0x1F or 0x7F <= cp <= 0x9F:  # Cc
        return not (allow_controls and ch in _ALLOWED_MESSAGE_CONTROLS)
    return False


def _check_string(s: str, allow_controls: bool = False) -> None:
    for ch in s:
        if _bad_char(ch, allow_controls):
            raise _Invalid()


def check_chars(obj: Any, *, message_key_at_root: bool) -> None:
    """모든 문자열 값과 키의 Cs·Cc 검사. HT/LF/CR은 루트 user_message 값에서만 허용."""

    def walk(o: Any, allow: bool) -> None:
        if isinstance(o, str):
            _check_string(o, allow)
        elif isinstance(o, dict):
            for k, v in o.items():
                _check_string(k)
                walk(v, False)
        elif isinstance(o, list):
            for v in o:
                walk(v, False)

    if isinstance(obj, dict):
        for k, v in obj.items():
            _check_string(k)
            walk(v, message_key_at_root and k == "user_message")
    else:
        walk(obj, False)


# ---------------------------------------------------------------- 정규화


def _nfc(s: Any) -> Any:
    return unicodedata.normalize("NFC", s) if isinstance(s, str) else s


def _deep_copy(o: Any) -> Any:
    if isinstance(o, dict):
        return {k: _deep_copy(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_deep_copy(v) for v in o]
    return o


def _nfc_conditions(cond: Any) -> None:
    """새 객체(복사본) 안의 역 문자열을 NFC로 바꾼다. 구조가 다르면 손대지 않는다."""
    if not isinstance(cond, dict):
        return
    stations = cond.get("stations")
    if not isinstance(stations, dict):
        return
    for slot in ("origin", "destination"):
        st = stations.get(slot)
        if isinstance(st, dict):
            for key in ("raw_name", "suggested_name"):
                if key in st:
                    st[key] = _nfc(st[key])


def _integral_to_int(value: Decimal) -> int:
    """범위 확인을 마친 값만 받는다: 수학적 정수 여부 확인 후 int 변환."""
    if value != value.to_integral_value():
        raise _Invalid()
    return int(value)


def _normalize_numbers(cond: Any) -> None:
    """정수 필드: 범위 비교 → 정수 여부 → int. 가중치: 유한성·0~1 확인 후 Decimal 유지."""
    if not isinstance(cond, dict):
        return
    constraints = cond.get("constraints")
    if isinstance(constraints, dict):
        for key, (lo, hi) in INT_FIELD_RANGES.items():
            value = constraints.get(key)
            if isinstance(value, Decimal):
                if not value.is_finite() or value < lo or value > hi:
                    raise _Invalid()
                constraints[key] = _integral_to_int(value)
    pref = cond.get("preference")
    if isinstance(pref, dict):
        weights = pref.get("weights")
        if isinstance(weights, dict):
            for key in WEIGHT_KEYS:
                value = weights.get(key)
                if isinstance(value, Decimal):
                    if not value.is_finite() or value < 0 or value > 1:
                        raise _Invalid()


# ---------------------------------------------------------------- 요청 파싱


@dataclass(frozen=True)
class ParsedRequest:
    current_conditions: dict | None
    user_message: str

    def as_dict(self) -> dict:
        return {"current_conditions": _deep_copy(self.current_conditions), "user_message": self.user_message}


def parse_request(raw: bytes, content_type: str | None, settings: Settings) -> ParsedRequest:
    """제한 내 원시 바이트 → 검증된 요청 (새 객체). 8장 검사 순서를 따른다."""
    check_media_type(content_type)
    try:
        text = raw.decode("utf-8", errors="strict")
        data = strict_json_loads(text)
        check_chars(data, message_key_at_root=True)
        data = _deep_copy(data)
        if isinstance(data, dict):
            if "user_message" in data:
                data["user_message"] = _nfc(data["user_message"])
            _nfc_conditions(data.get("current_conditions"))
            _normalize_numbers(data.get("current_conditions"))
        InterpretRequestAdapter.validate_python(data)
    except (_Invalid, ValidationError, UnicodeDecodeError, ValueError, InvalidOperation,
            OverflowError, RecursionError, TypeError):
        raise AppError(ErrorCode.INVALID_REQUEST) from None

    cond = data["current_conditions"]
    message: str = data["user_message"]
    if cond is not None:
        _check_station_lengths(cond, settings, STAGE_INPUT)
    # 문장 길이는 구조 검사 뒤에 판정 (역명 101자 + 문장 1001자 → 역명 오류 우선)
    if len(message) > settings.max_message_chars:
        raise message_too_long()
    if cond is not None:
        validate_conditions(cond, STAGE_INPUT, settings)
    return ParsedRequest(current_conditions=cond, user_message=message)


# ---------------------------------------------------------------- 조건 추가 규칙


def _check_station_lengths(cond: dict, settings: Settings, stage: str) -> None:
    for slot in ("origin", "destination"):
        st = cond["stations"][slot]
        if st is None:
            continue
        for key in ("raw_name", "suggested_name"):
            v = st[key]
            if v is not None and len(v) > settings.max_station_name_chars:
                raise _error_for(stage)


def _weights_sum_ok(weights: dict) -> bool:
    with localcontext() as ctx:
        ctx.prec = 60000  # 16KB 입력의 모든 자릿수를 담을 수 있는 정밀도
        total = sum((weights[k] for k in WEIGHT_KEYS), Decimal(0))
        return abs(total - 1) <= WEIGHT_SUM_TOLERANCE


def expected_weighted_priority(weights: dict) -> list[str]:
    positive = [k for k in CRITERIA_ORDER if weights[k] > 0]
    # 내림차순, 정확한 동률은 duration·transfers·fare 순 (합계 오차를 동률에 쓰지 않음)
    return sorted(positive, key=lambda k: (-weights[k], CRITERIA_ORDER.index(k)))


def validate_conditions(cond: dict, stage: str, settings: Settings) -> dict:
    """스키마 밖 추가 규칙. 입력은 INVALID_REQUEST, AI는 INVALID_AI_RESPONSE.

    weighted priority의 순서만 다른 경우: 입력은 거부, AI는 통과시켜
    finalize_conditions에서 정렬한다.
    """
    try:
        SearchConditionsAdapter.validate_python(cond)
    except ValidationError:
        raise _error_for(stage) from None
    _check_station_lengths(cond, settings, stage)
    for slot in ("origin", "destination"):
        st = cond["stations"][slot]
        if st is not None and st["suggested_name"] is not None and st["suggested_name"] == st["raw_name"]:
            raise _error_for(stage)

    pref = cond["preference"]
    if pref is None:
        return cond
    weights = pref["weights"]
    priority = pref["priority"]
    if pref["mode"] == "weighted":
        if weights is None or not _weights_sum_ok(weights):
            raise _error_for(stage)
        expected = expected_weighted_priority(weights)
        if set(priority) != set(expected):
            raise _error_for(stage)
        if stage == STAGE_INPUT and list(priority) != expected:
            raise _error_for(stage)
    else:
        if weights is not None:
            if not _weights_sum_ok(weights):
                raise _error_for(stage)
            positive = {k for k in WEIGHT_KEYS if weights[k] > 0}
            if positive != set(priority):
                raise _error_for(stage)
    return cond


def finalize_conditions(cond: dict) -> dict:
    """weighted 표시 순위 정렬만 허용. 병합·보정 없음. 새 객체 반환."""
    out = _deep_copy(cond)
    pref = out["preference"]
    if pref is not None and pref["mode"] == "weighted":
        pref["priority"] = expected_weighted_priority(pref["weights"])
    return out


# ---------------------------------------------------------------- AI 결과 검증


@dataclass(frozen=True)
class ValidatedResult:
    error_code: ErrorCode | None
    conditions: dict | None


def _coerce_ai_value(o: Any) -> Any:
    """SDK/모의 인수 → JSON 값. float는 최단 십진 문자열로 Decimal 변환."""
    if o is None or isinstance(o, (bool, str)):
        return o
    if isinstance(o, int):
        return Decimal(o)
    if isinstance(o, float):
        d = Decimal(repr(o))
        if not d.is_finite():
            raise _Invalid()
        return d
    if isinstance(o, Decimal):
        if not o.is_finite():
            raise _Invalid()
        return o
    if isinstance(o, dict):
        if not all(isinstance(k, str) for k in o):
            raise _Invalid()
        return {k: _coerce_ai_value(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_coerce_ai_value(v) for v in o]
    raise _Invalid()


def _station_source_ok(raw: str, request: ParsedRequest) -> bool:
    if raw in request.user_message:
        return True
    cur = request.current_conditions
    if cur is None:
        return False
    for slot in ("origin", "destination"):
        st = cur["stations"][slot]
        if st is not None and st["raw_name"] == raw:
            return True
    return False


def validate_result(args: Any, request: ParsedRequest, settings: Settings) -> ValidatedResult:
    """함수 인수 → 검증 결과. 잘못된 AI 값은 INVALID_AI_RESPONSE. 의미 정확성은 보장하지 않는다."""
    try:
        if not isinstance(args, dict):
            raise _Invalid()
        data = _coerce_ai_value(args)
        check_chars(data, message_key_at_root=False)
        _nfc_conditions(data.get("conditions"))
        _normalize_numbers(data.get("conditions"))
        ModelResultAdapter.validate_python(data)
    except (_Invalid, ValidationError, ValueError, InvalidOperation, OverflowError, RecursionError, TypeError):
        raise AppError(ErrorCode.INVALID_AI_RESPONSE) from None

    if data["error_code"] is not None:
        return ValidatedResult(ErrorCode(data["error_code"]), None)

    cond = validate_conditions(data["conditions"], STAGE_AI, settings)
    for slot in ("origin", "destination"):
        st = cond["stations"][slot]
        if st is not None and not _station_source_ok(st["raw_name"], request):
            raise AppError(ErrorCode.INVALID_AI_RESPONSE)
    return ValidatedResult(None, finalize_conditions(cond))
