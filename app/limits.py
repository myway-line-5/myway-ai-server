"""단일 프로세스 제한기 (설계서 13장, 13.1).

하나의 asyncio.Lock으로 활성 슬롯·최근 60초 예약·당일 예약을 함께 보호한다.
대기열은 없다: 제한을 넘으면 즉시 RATE_LIMITED.

예약 상태: reserved → dispatched → finished.
- reserved 단계의 취소·마감·구성 실패: 횟수 예약과 슬롯을 모두 반환.
- dispatched 이후: 성공·실패·취소 모두 횟수 유지, 슬롯만 반환.
- release는 예약 ID와 released 플래그로 한 번만 슬롯을 반환한다.

메모리 상태이므로 프로세스 재시작 시 초기화된다 (재시작을 넘는 비용 상한 아님).
"""

from __future__ import annotations

import asyncio
import itertools
import time
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable
from zoneinfo import ZoneInfo

from .errors import AppError, ErrorCode

SEOUL = ZoneInfo("Asia/Seoul")
MINUTE_WINDOW_SECONDS = 60.0

RESERVED = "reserved"
DISPATCHED = "dispatched"
FINISHED = "finished"


def _seoul_today(wall: Callable[[], datetime]) -> date:
    return wall().astimezone(SEOUL).date()


@dataclass
class Reservation:
    id: int
    day: date
    minute_ts: float
    counted: bool  # 횟수 게이트에 기록되었는지
    state: str = RESERVED
    released: bool = False


class Limiter:
    def __init__(
        self,
        max_concurrent: int,
        per_minute: int | None,
        per_day: int | None,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = lambda: datetime.now(SEOUL),
    ):
        self.max_concurrent = max_concurrent
        self.per_minute = per_minute
        self.per_day = per_day
        self._monotonic = monotonic
        self._wall = wall
        self._lock = asyncio.Lock()
        self._ids = itertools.count(1)
        self._active: set[int] = set()
        self._minute: deque[tuple[float, int]] = deque()
        self._daily: dict[date, set[int]] = {}

    # -- 조회 (시험·운영 진단용; 비밀 없음)
    @property
    def active_count(self) -> int:
        return len(self._active)

    def minute_count(self) -> int:
        self._expire(self._monotonic())
        return len(self._minute)

    def day_count(self, day: date | None = None) -> int:
        return len(self._daily.get(day or _seoul_today(self._wall), ()))

    # -- 내부
    def _expire(self, now: float) -> None:
        # (현재-60초, 현재] 창. 정확히 60초 지난 기록은 제거.
        while self._minute and self._minute[0][0] <= now - MINUTE_WINDOW_SECONDS:
            self._minute.popleft()

    def _counting(self) -> bool:
        return self.per_minute is not None or self.per_day is not None

    async def acquire(self) -> Reservation:
        async with self._lock:
            now = self._monotonic()
            self._expire(now)
            today = _seoul_today(self._wall)
            if len(self._active) >= self.max_concurrent:
                raise AppError(ErrorCode.RATE_LIMITED)
            if self.per_minute is not None and len(self._minute) >= self.per_minute:
                raise AppError(ErrorCode.RATE_LIMITED)
            if self.per_day is not None and len(self._daily.get(today, ())) >= self.per_day:
                raise AppError(ErrorCode.RATE_LIMITED)
            res = Reservation(id=next(self._ids), day=today, minute_ts=now, counted=self._counting())
            self._active.add(res.id)
            if res.counted:
                self._minute.append((now, res.id))
                self._daily.setdefault(today, set()).add(res.id)
            return res

    async def mark_dispatched(self, res: Reservation) -> None:
        async with self._lock:
            if res.state == RESERVED and not res.released:
                res.state = DISPATCHED

    async def release(self, res: Reservation) -> None:
        """중복 호출 안전. reserved 상태면 횟수 예약도 반환한다."""
        async with self._lock:
            if res.released:
                return
            res.released = True
            self._active.discard(res.id)
            if res.state == RESERVED and res.counted:
                # 전송 전 실패: 횟수 예약 반환 (생성 당시 날짜 기록에서만 제거)
                try:
                    self._minute.remove((res.minute_ts, res.id))
                except ValueError:
                    pass  # 이미 창에서 만료됨
                day_set = self._daily.get(res.day)
                if day_set is not None:
                    day_set.discard(res.id)
            res.state = FINISHED
