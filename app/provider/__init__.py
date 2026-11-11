"""공급자 공통 인터페이스 (설계서 2.1 '객체지향 공급자 교체', 10장).

service는 구체 SDK를 알지 않는다. AIProvider 구현체는
generate(ModelInput, Deadline) → ProviderResult 와 close()만 제공한다.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from ..errors import AppError, ErrorCode

FUNCTION_NAME = "interpret_route_request"
FUNCTION_DESCRIPTION = "지하철 검색 조건 해석 결과를 반환한다"

# 공통 종료 상태 (어댑터가 SDK 표현을 변환)
FINISH_COMPLETED = "completed"
FINISH_BLOCKED = "blocked"
FINISH_TRUNCATED = "truncated"
FINISH_INCOMPLETE = "incomplete"
FINISH_OTHER = "other"


@dataclass(frozen=True)
class ModelInput:
    system_instruction: str
    user_data: str  # 요청 객체 JSON만 (불신 데이터)
    function_declaration: Mapping[str, Any]
    prompt_version: str


@dataclass(frozen=True)
class FunctionCall:
    name: str
    args: Any


@dataclass(frozen=True)
class Usage:
    """공급자가 제공한 수치만. 누락은 None (0 아님)."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    thinking_tokens: int | None = None
    cached_tokens: int | None = None
    total_tokens: int | None = None


@dataclass(frozen=True)
class ProviderResult:
    finish_status: str
    blocked: bool = False
    function_calls: tuple[FunctionCall, ...] = ()
    has_text: bool = False
    usage: Usage = field(default_factory=Usage)
    provider_id: str = ""


@dataclass(frozen=True)
class Deadline:
    """요청의 단일 monotonic 마감. Provider가 전송 직전 남은 시간을 다시 계산한다 (11.2)."""

    at: float
    clock: Callable[[], float] = time.monotonic

    def remaining_ms(self) -> int:
        return math.floor((self.at - self.clock()) * 1000)


@runtime_checkable
class AIProvider(Protocol):
    name: str  # "mock" | "gemini"

    async def generate(self, model_input: ModelInput, deadline: Deadline) -> ProviderResult: ...

    async def close(self) -> None: ...


def extract_result(result: ProviderResult) -> Any:
    """ProviderResult → 함수 인수(미검증). 차단·종료·개수·명칭 오류를 거른다."""
    if result.blocked or result.finish_status == FINISH_BLOCKED:
        raise AppError(ErrorCode.AI_RESPONSE_REJECTED)
    if result.finish_status != FINISH_COMPLETED:
        # 잘림이면 완성처럼 보이는 JSON도 거부한다.
        raise AppError(ErrorCode.INVALID_AI_RESPONSE)
    calls = result.function_calls
    if len(calls) != 1:
        raise AppError(ErrorCode.INVALID_AI_RESPONSE)
    call = calls[0]
    if call.name != FUNCTION_NAME:
        raise AppError(ErrorCode.INVALID_AI_RESPONSE)
    if not isinstance(call.args, dict):
        raise AppError(ErrorCode.INVALID_AI_RESPONSE)
    return call.args
