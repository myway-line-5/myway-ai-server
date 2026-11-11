"""모의 공급자 (설계서 10장: 고정 결과·지연·예외 주입).

자연어를 해석하지 않는다. 지정된 결과를 반환할 뿐이다.

- 시험: responder(호출마다 ProviderResult 반환 또는 예외), delay, 취소 무시
  모드를 주입해 같은 generate/close 계약으로 동작시킨다.
- 서버 실행(AI_PROVIDER=mock)의 기본 동작: current_conditions가 있으면
  그대로(B → B), null이면 모든 값이 null인 상태 E를 반환한다. 메인 연동
  모의 시험(T55 등)용 고정 규칙이며 문장 내용은 보지 않는다.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable, Union

from . import FINISH_COMPLETED, FUNCTION_NAME, Deadline, FunctionCall, ModelInput, ProviderResult, Usage

Responder = Callable[[ModelInput, float], Union[ProviderResult, Awaitable[ProviderResult]]]

EMPTY_CONDITIONS: dict = {
    "stations": {"origin": None, "destination": None},
    "constraints": {"max_duration_minutes": None, "max_transfers": None, "max_fare_krw": None},
    "preference": None,
}


def success_result(conditions: Any) -> ProviderResult:
    return ProviderResult(
        finish_status=FINISH_COMPLETED,
        function_calls=(FunctionCall(FUNCTION_NAME, {"error_code": None, "conditions": conditions}),),
        provider_id="mock",
    )


def business_error_result(code: str) -> ProviderResult:
    return ProviderResult(
        finish_status=FINISH_COMPLETED,
        function_calls=(FunctionCall(FUNCTION_NAME, {"error_code": code, "conditions": None}),),
        provider_id="mock",
    )


def args_result(args: Any) -> ProviderResult:
    return ProviderResult(
        finish_status=FINISH_COMPLETED,
        function_calls=(FunctionCall(FUNCTION_NAME, args),),
        provider_id="mock",
    )


def _echo_responder(model_input: ModelInput, _remaining: float) -> ProviderResult:
    # 모의 사용자 데이터는 서버가 만든 JSON이며 float 변환을 피하려고 문자열 숫자를 그대로 둔다.
    from decimal import Decimal

    data = json.loads(model_input.user_data, parse_float=Decimal)
    cur = data["current_conditions"]
    return success_result(cur if cur is not None else json.loads(json.dumps(EMPTY_CONDITIONS)))


class MockProvider:
    name = "mock"

    def __init__(
        self,
        responder: Responder | ProviderResult | BaseException | None = None,
        *,
        delay: float = 0.0,
        ignore_cancel_until: asyncio.Event | None = None,
    ):
        self._responder = responder
        self.delay = delay
        self.ignore_cancel_until = ignore_cancel_until
        self.calls = 0
        self.received_timeouts_ms: list[int] = []
        self.inputs: list[ModelInput] = []
        self.closed = False

    async def generate(self, model_input: ModelInput, deadline: Deadline) -> ProviderResult:
        self.calls += 1
        self.inputs.append(model_input)
        left_ms = deadline.remaining_ms()  # 실제 Provider와 같이 진입 시 다시 계산
        self.received_timeouts_ms.append(left_ms)
        remaining_seconds = left_ms / 1000
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.ignore_cancel_until is not None:
            # 취소를 무시하는 외부 작업 흉내: 이벤트가 설정될 때까지 취소를 삼킨다.
            while not self.ignore_cancel_until.is_set():
                try:
                    await self.ignore_cancel_until.wait()
                except asyncio.CancelledError:
                    continue
        r = self._responder
        if r is None:
            return _echo_responder(model_input, remaining_seconds)
        if isinstance(r, BaseException):
            raise r
        if isinstance(r, ProviderResult):
            return r
        out = r(model_input, remaining_seconds)
        if asyncio.iscoroutine(out) or isinstance(out, Awaitable):
            out = await out  # type: ignore[misc]
        return out  # type: ignore[return-value]

    async def close(self) -> None:
        self.closed = True


def make_usage(**kw: int | None) -> Usage:
    return Usage(**kw)
