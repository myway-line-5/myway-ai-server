"""해석 호출 순서와 deadline 조정 (설계서 9장, 10장 service.interpret, 13.1).

요청별 지역 상태(RequestContext)만 사용하며 사용자별 상태는 저장하지 않는다.
모든 유효한 해석 요청은 Provider.generate를 정확히 1회 호출한다
(그대로 해줘 우회 경로 없음). 자동 재시도는 0회이다.
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .config import Settings
from .errors import AppError, ErrorCode
from .limits import Limiter, Reservation
from .prompts import build_model_input
from .provider import AIProvider, Deadline, Usage, extract_result
from .validation import ParsedRequest, ValidatedResult, validate_result


@dataclass
class RequestContext:
    request_id: str
    deadline: float
    generation_count: int = 0
    usage: Usage = field(default_factory=Usage)


@dataclass
class Dependencies:
    settings: Settings
    provider: AIProvider
    limiter: Limiter
    function_declaration: Mapping[str, Any]
    clock: Callable[[], float] = time.monotonic
    _cleanup_tasks: set = field(default_factory=set)

    def release_when_finished(self, res: Reservation, task: asyncio.Task) -> None:
        """공급자 작업의 실제 종료를 관찰한 경로에서만 슬롯을 한 번 반환한다.

        요청 태스크와 독립된 정리 태스크로 실행해 클라이언트 취소에 의해
        정리가 중단되지 않게 한다.
        """
        if not task.cancelled():
            task.exception()  # 결과 조회 표시 (늦은 결과·예외는 폐기)
        cleanup = asyncio.get_running_loop().create_task(self.limiter.release(res))
        self._cleanup_tasks.add(cleanup)
        cleanup.add_done_callback(self._cleanup_tasks.discard)

    @property
    def pending_provider_tasks(self) -> int:
        return self.limiter.active_count


def remaining_ms(deadline: float, clock: Callable[[], float]) -> int:
    return math.floor((deadline - clock()) * 1000)


async def interpret(parsed: ParsedRequest, deps: Dependencies, ctx: RequestContext) -> ValidatedResult:
    model_input = build_model_input(parsed, deps.function_declaration)
    reservation = await deps.limiter.acquire()
    dispatched = False
    try:
        left = remaining_ms(ctx.deadline, deps.clock)
        if left < 1:
            raise AppError(ErrorCode.AI_TIMEOUT)
        await deps.limiter.mark_dispatched(reservation)
        dispatched = True
        ctx.generation_count += 1
        budget = left / 1000
        task = asyncio.get_running_loop().create_task(
            deps.provider.generate(model_input, Deadline(ctx.deadline, deps.clock))
        )
        task.add_done_callback(lambda t: deps.release_when_finished(reservation, t))
        try:
            done, _ = await asyncio.wait({task}, timeout=budget)
        except asyncio.CancelledError:
            task.cancel()
            raise
        if not done:
            task.cancel()  # 종료 대기 없이 응답; 늦은 결과는 폐기
            raise AppError(ErrorCode.AI_TIMEOUT)
        provider_result = task.result()
    finally:
        if not dispatched:
            await deps.limiter.release(reservation)

    ctx.usage = provider_result.usage
    args = extract_result(provider_result)
    result = validate_result(args, parsed, deps.settings)
    if deps.clock() >= ctx.deadline:
        raise AppError(ErrorCode.AI_TIMEOUT)
    return result
