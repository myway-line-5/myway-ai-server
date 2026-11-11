"""HTTP 경계 (설계서 3·8·9장, 13.2.4).

검사 우선순위: 본문 바이트 제한 → 인증 → 미디어 형식·명시 JSON 파싱 →
Cs·Cc → NFC → 수치 범위·정수 변환·구조 → 문장 길이 → 현재 조건 추가 규칙.
FastAPI 자동 본문 파싱을 쓰지 않고 ASGI 본문 청크를 직접 누적한다.
"""

from __future__ import annotations

import asyncio
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Callable, Iterable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from .config import Settings, is_valid_token_format
from .errors import AppError, ErrorCode, body_too_large, map_exception
from .limits import Limiter
from .prompts import PROMPT_VERSION
from .provider import AIProvider
from .provider.schema import build_function_schema
from .schemas import validator
from .service import Dependencies, RequestContext, interpret
from .telemetry import Sink, UsageEvent, default_sink, record_usage
from .validation import ValidatedResult, parse_request, to_json_bytes

INTERPRET_PATH = "/v1/conditions/interpret"
DEADLINE_SCOPE_KEY = "ai.deadline"


class DeadlineMiddleware:
    """ASGI scope 수신 시점에 단일 monotonic deadline을 한 번만 정한다."""

    def __init__(self, app: Any, timeout_seconds: float, clock: Callable[[], float]):
        self.app = app
        self.timeout = timeout_seconds
        self.clock = clock

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            scope[DEADLINE_SCOPE_KEY] = self.clock() + self.timeout
        await self.app(scope, receive, send)


# ---------------------------------------------------------------- 인증


def authorize_request(raw_headers: Iterable[tuple[bytes, bytes]], settings: Settings) -> None:
    """local_only는 통과. bearer는 Authorization 정확히 1개 + 형식 + compare_digest."""
    if settings.auth_mode == "local_only":
        return
    values = [v for (k, v) in raw_headers if k.lower() == b"authorization"]
    if len(values) != 1:
        raise AppError(ErrorCode.UNAUTHORIZED)
    parts = values[0].split(b" ", 1)
    if len(parts) != 2 or parts[0].lower() != b"bearer":
        raise AppError(ErrorCode.UNAUTHORIZED)
    try:
        token = parts[1].decode("ascii")
    except UnicodeDecodeError:
        raise AppError(ErrorCode.UNAUTHORIZED) from None
    if not is_valid_token_format(token):
        raise AppError(ErrorCode.UNAUTHORIZED)
    expected = settings.server_auth_token or ""
    if not secrets.compare_digest(token.encode("ascii"), expected.encode("ascii")):
        raise AppError(ErrorCode.UNAUTHORIZED)


# ---------------------------------------------------------------- 본문 수신


async def read_body_limited(request: Request, limit: int, deadline: float, clock: Callable[[], float]) -> bytes:
    """실제 수신 바이트를 누적해 제한. 상한 초과 청크에서 즉시 413, 수신 중에도 마감 적용."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isascii() and declared.isdigit() and int(declared) > limit:
        raise body_too_large()
    buf = bytearray()
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise AppError(ErrorCode.AI_TIMEOUT)
        try:
            message = await asyncio.wait_for(request.receive(), timeout=remaining)
        except TimeoutError:
            raise AppError(ErrorCode.AI_TIMEOUT) from None
        if message["type"] == "http.disconnect":
            raise AppError(ErrorCode.INVALID_REQUEST)
        chunk = message.get("body", b"")
        if len(buf) + len(chunk) > limit:
            raise body_too_large()
        buf.extend(chunk)
        if not message.get("more_body", False):
            return bytes(buf)


# ---------------------------------------------------------------- 응답


def build_response(result: ValidatedResult) -> dict:
    """검증 결과 → 3필드 본문. 불변식·전체 스키마 재검증 실패는 INTERNAL_ERROR."""
    if result.error_code is None:
        body = {"exception": False, "error_code": None, "conditions": result.conditions}
    else:
        body = {"exception": True, "error_code": result.error_code.value, "conditions": None}
    if not validator("InterpretResponse").is_valid(body):
        raise AppError(ErrorCode.INTERNAL_ERROR)
    return body


def error_body(code: ErrorCode) -> dict:
    return {"exception": True, "error_code": code.value, "conditions": None}


# ---------------------------------------------------------------- 앱 생성


def create_app(
    settings: Settings,
    provider: AIProvider,
    *,
    clock: Callable[[], float] = time.monotonic,
    limiter: Limiter | None = None,
    telemetry_sink: Sink = default_sink,
    function_declaration: dict | None = None,
) -> Any:
    """Settings·Provider를 주입받아 ASGI 앱 생성. 함수 선언은 시작 시 1회 생성."""
    deps = Dependencies(
        settings=settings,
        provider=provider,
        limiter=limiter
        or Limiter(settings.max_concurrent_calls, settings.max_calls_per_minute, settings.max_calls_per_day),
        function_declaration=function_declaration or build_function_schema(),
        clock=clock,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        await provider.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.deps = deps

    @app.get("/health")
    async def health() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @app.post(INTERPRET_PATH)
    async def interpret_endpoint(request: Request) -> Response:
        request_id = uuid.uuid4().hex
        deadline = request.scope.get(DEADLINE_SCOPE_KEY) or (clock() + settings.request_timeout_seconds)
        ctx = RequestContext(request_id=request_id, deadline=deadline)
        started = clock()
        status = 500
        code: ErrorCode | None = ErrorCode.INTERNAL_ERROR
        try:
            raw = await read_body_limited(request, settings.max_request_bytes, deadline, clock)
            authorize_request(request.scope.get("headers", []), settings)
            parsed = parse_request(raw, request.headers.get("content-type"), settings)
            result = await interpret(parsed, deps, ctx)
            payload = to_json_bytes(build_response(result))
            if clock() >= deadline:
                raise AppError(ErrorCode.AI_TIMEOUT)
            status, code = 200, result.error_code
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 모든 실패를 표준 오류로 매핑, 원문 폐기
            err = map_exception(exc)
            status, code = err.status, err.code
            payload = to_json_bytes(error_body(err.code))
        finally:
            record_usage(
                UsageEvent(
                    request_id=request_id,
                    provider=settings.provider,
                    http_status=status,
                    error_code=code.value if code is not None else None,
                    generation_count=ctx.generation_count,
                    elapsed_ms=int((clock() - started) * 1000),
                    prompt_version=PROMPT_VERSION,
                    model=settings.gemini_model if settings.provider == "gemini" else None,
                    usage=ctx.usage,
                ),
                telemetry_sink,
            )
        return Response(
            content=payload,
            status_code=status,
            media_type="application/json",
            headers={"X-Request-ID": request_id, "X-AI-Provider": settings.provider},
        )

    wrapped = DeadlineMiddleware(app, settings.request_timeout_seconds, clock)
    wrapped.deps = deps  # type: ignore[attr-defined]  # 시험·진단용 참조
    wrapped.fastapi = app  # type: ignore[attr-defined]
    return wrapped
