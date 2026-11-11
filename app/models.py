"""구현 자료형 모델 (Pydantic, strict + extra=forbid).

규격 원천은 config/contract.schema.json이다. 이 모델은 그 공통 구조를
같은 판정으로 검사하기 위한 구현체이며, 시험(T49)에서 기준 스키마와
판정 일치를 확인한다.

입력 전처리 규약: 모델 검증 전에 validation 모듈이 모든 JSON 숫자를
Decimal로 보존하고, 정수 필드는 범위 확인 후 int로 변환한다. 따라서
정수 필드는 StrictInt, 가중치는 Decimal(strict)로 받는다. bool은 수치로
받지 않는다.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Annotated, Literal, Union

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictInt, StrictStr, TypeAdapter

Criterion = Literal["duration", "transfers", "fare"]
CRITERIA_ORDER: tuple[str, ...] = ("duration", "transfers", "fare")

BusinessErrorCode = Literal[
    "UNSUPPORTED_CONDITION",
    "UNSUPPORTED_REQUEST",
    "INVALID_CONDITION",
    "AMBIGUOUS_REQUEST",
    "ADJUSTMENT_LIMIT_REACHED",
]

_NON_SPACE = re.compile(r"\S")


def _has_non_space(v: str) -> str:
    if _NON_SPACE.search(v) is None:
        raise ValueError("blank")
    return v


def _unique(v: list) -> list:
    if len(set(v)) != len(v):
        raise ValueError("not unique")
    return v


StationName = Annotated[StrictStr, Field(min_length=1, max_length=100), AfterValidator(_has_non_space)]
Priority = Annotated[list[Criterion], Field(min_length=1, max_length=3), AfterValidator(_unique)]
WeightValue = Annotated[Decimal, Field(strict=True, ge=0, le=1)]


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class StationMention(_Strict):
    raw_name: StationName
    suggested_name: StationName | None


class Stations(_Strict):
    origin: StationMention | None
    destination: StationMention | None


class Constraints(_Strict):
    max_duration_minutes: Annotated[StrictInt, Field(ge=1, le=1440)] | None
    max_transfers: Annotated[StrictInt, Field(ge=0, le=50)] | None
    max_fare_krw: Annotated[StrictInt, Field(ge=0, le=1000000)] | None


class Weights(_Strict):
    duration: WeightValue
    transfers: WeightValue
    fare: WeightValue


class WeightedPreference(_Strict):
    mode: Literal["weighted"]
    priority: Priority
    weights: Weights


class LexicographicPreference(_Strict):
    mode: Literal["lexicographic"]
    priority: Priority
    weights: Weights | None


Preference = Annotated[Union[WeightedPreference, LexicographicPreference], Field(discriminator="mode")]


class SearchConditions(_Strict):
    stations: Stations
    constraints: Constraints
    preference: Preference | None


class InterpretRequest(_Strict):
    current_conditions: SearchConditions | None
    # 최대 길이는 구조 검사 뒤 NFC 기준으로 별도 판정한다 (8장 우선순위).
    user_message: Annotated[StrictStr, Field(min_length=1), AfterValidator(_has_non_space)]


class ModelSuccess(_Strict):
    error_code: None
    conditions: SearchConditions


class ModelBusinessFailure(_Strict):
    error_code: BusinessErrorCode
    conditions: None


ModelResultAdapter: TypeAdapter = TypeAdapter(Union[ModelSuccess, ModelBusinessFailure])
InterpretRequestAdapter: TypeAdapter = TypeAdapter(InterpretRequest)
SearchConditionsAdapter: TypeAdapter = TypeAdapter(SearchConditions)
