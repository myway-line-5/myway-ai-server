"""허용 수치 기록 (설계서 13장 '허용 로그').

허용: request_id, 계약·프롬프트·모델·SDK 버전, 시간, HTTP·오류 코드, 실제
생성 횟수, 제공된 토큰 수치(누락은 null), 제한 발생 원인.
금지: 문장·역명·조건·원시 응답·키·인증 토큰·헤더·전체 설정.
기록 실패는 최소 경고만 남기고 결과를 바꾸거나 재호출하지 않는다.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from typing import Callable

from .provider import Usage

logger = logging.getLogger("app.telemetry")

CONTRACT_VERSION = "v1.1"


@dataclass(frozen=True)
class UsageEvent:
    request_id: str
    provider: str
    http_status: int
    error_code: str | None
    generation_count: int
    elapsed_ms: int
    prompt_version: str | None = None
    model: str | None = None
    sdk_version: str | None = None
    contract_version: str = CONTRACT_VERSION
    usage: Usage = field(default_factory=Usage)


Sink = Callable[[UsageEvent], None]


def default_sink(event: UsageEvent) -> None:
    logger.info("usage %s", json.dumps(asdict(event), ensure_ascii=True, sort_keys=True))


def record_usage(event: UsageEvent, sink: Sink = default_sink) -> bool:
    try:
        sink(event)
        return True
    except Exception:  # noqa: BLE001 - 기록 실패는 결과에 영향 없음
        try:
            logger.warning("telemetry record failed")
        except Exception:  # noqa: BLE001
            pass
        return False
