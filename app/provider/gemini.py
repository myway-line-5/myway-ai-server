"""Gemini 공급자 어댑터 (설계서 11.2·11.3·12.2·13, 채택 D2).

google-genai 3.0.0의 client.aio.models.generate_content를 비동기·비스트리밍
단일 요청으로 호출한다. 고정 설정:

- 함수 선언만 전달 (실행 가능한 Python 함수 없음), mode=ANY,
  allowed_function_names=[interpret_route_request], candidate_count=1
- automatic_function_calling.disable=True, automatic_continuation=False
- 재시도 0회: Client와 요청 모두 HttpRetryOptions(attempts=1)
  (요청 수준 retry_options가 있으면 SDK의 aiohttp 암묵 재시도 경로도 꺼진다)
- 요청별 GenerateContentConfig.http_options=HttpOptions(timeout=남은 ms),
  공유 Client 설정은 요청마다 수정하지 않는다
- 키는 생성자 인수로만 받는다 (SDK의 GEMINI_API_KEY·GOOGLE_API_KEY 자동 선택에
  의존하지 않음). vertexai=False와 api_version을 명시해 환경변수
  GOOGLE_GENAI_USE_VERTEXAI·GOOGLE_GENAI_API_VERSION의 영향을 받지 않게 한다.
- temperature는 넣지 않는다 (프로필 omitted). thinking은 프로필이 omitted면 넣지 않고,
  "level:<수준>"이면 ThinkingConfig(thinking_level=수준)만 넣는다 (thinking_budget·include_thoughts 미사용)

SDK 예외는 종류·HTTP 상태만 남기고 원문을 버린다 (`from None`).
SDK timeout은 httpx 단계별 timeout이며 전체 벽시계 마감과 같지 않으므로
service의 외부 단일 deadline이 계속 최종 기준이다.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from ..errors import (
    ProviderAuthError,
    ProviderConfigError,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)
from . import (
    FINISH_BLOCKED,
    FINISH_COMPLETED,
    FINISH_INCOMPLETE,
    FINISH_OTHER,
    FINISH_TRUNCATED,
    FUNCTION_NAME,
    Deadline,
    FunctionCall,
    ModelInput,
    ProviderResult,
    Usage,
)

# ---------------------------------------------------------------- 종료 상태 변환

# SDK FinishReason 값 → 공통 상태. 표에 없는 값은 FINISH_OTHER (거부).
_FINISH_MAP = {
    "STOP": FINISH_COMPLETED,
    "MAX_TOKENS": FINISH_TRUNCATED,
    "CONTINUATION": FINISH_INCOMPLETE,  # automatic_continuation=False에서 미완료
    "SAFETY": FINISH_BLOCKED,
    "RECITATION": FINISH_BLOCKED,
    "BLOCKLIST": FINISH_BLOCKED,
    "PROHIBITED_CONTENT": FINISH_BLOCKED,
    "SPII": FINISH_BLOCKED,
    "IMAGE_SAFETY": FINISH_BLOCKED,
    "IMAGE_PROHIBITED_CONTENT": FINISH_BLOCKED,
    "IMAGE_RECITATION": FINISH_BLOCKED,
}


def _enum_value(v: Any) -> str | None:
    if v is None:
        return None
    return str(getattr(v, "value", v))


def finish_status_of(reason: Any) -> str:
    value = _enum_value(reason)
    if value is None:
        return FINISH_INCOMPLETE  # 종료 이유 없음 = 생성이 끝나지 않음
    return _FINISH_MAP.get(value, FINISH_OTHER)


def _usage_of(resp: Any) -> Usage:
    um = getattr(resp, "usage_metadata", None)
    if um is None:
        return Usage()

    def num(name: str) -> int | None:
        v = getattr(um, name, None)
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    # 누락은 None (0 아님). 총량은 공급자 값 그대로 (구성항목을 다시 더하지 않음).
    return Usage(
        input_tokens=num("prompt_token_count"),
        output_tokens=num("candidates_token_count"),
        thinking_tokens=num("thoughts_token_count"),
        cached_tokens=num("cached_content_token_count"),
        total_tokens=num("total_token_count"),
    )


def to_provider_result(resp: Any) -> ProviderResult:
    """GenerateContentResponse → ProviderResult (미검증 인수 포함)."""
    usage = _usage_of(resp)
    feedback = getattr(resp, "prompt_feedback", None)
    prompt_blocked = feedback is not None and getattr(feedback, "block_reason", None) is not None
    candidates = list(getattr(resp, "candidates", None) or [])

    if prompt_blocked:
        return ProviderResult(FINISH_BLOCKED, blocked=True, usage=usage, provider_id="gemini")
    if len(candidates) != 1:
        # 0개는 미완료, 2개 이상은 candidate_count=1 위반
        status = FINISH_INCOMPLETE if not candidates else FINISH_OTHER
        return ProviderResult(status, usage=usage, provider_id="gemini")

    cand = candidates[0]
    status = finish_status_of(getattr(cand, "finish_reason", None))
    content = getattr(cand, "content", None)
    parts = list(getattr(content, "parts", None) or [])
    calls: list[FunctionCall] = []
    has_text = False
    for part in parts:
        fc = getattr(part, "function_call", None)
        if fc is not None:
            if getattr(fc, "will_continue", None) or getattr(fc, "partial_args", None):
                status = FINISH_INCOMPLETE  # 스트리밍 부분 인수는 완료가 아님
            calls.append(FunctionCall(getattr(fc, "name", None) or "", getattr(fc, "args", None)))
        elif getattr(part, "text", None) and not getattr(part, "thought", None):
            has_text = True
    return ProviderResult(
        finish_status=status,
        blocked=(status == FINISH_BLOCKED),
        function_calls=tuple(calls),
        has_text=has_text,
        usage=usage,
        provider_id="gemini",
    )


# ---------------------------------------------------------------- 오류 변환


def provider_error_for_status(code: int | None, sdk_error: str) -> ProviderError:
    """공급자 HTTP 상태 → 내부 예외 (8장 표). 5xx 전부 AI_UNAVAILABLE."""
    kw = {"http_status": code, "sdk_error": sdk_error}
    if code == 429:
        return ProviderRateLimited(**kw)
    if code in (401, 403):
        return ProviderAuthError(**kw)  # 호출자 401로 바꾸지 않음 → SERVICE_NOT_CONFIGURED
    if code in (400, 404):
        return ProviderConfigError(**kw)  # 잘못된 인수·스키마 미지원·모델 없음
    if code == 408:
        return ProviderTimeout(**kw)
    if code is not None and 500 <= code <= 599:
        return ProviderUnavailable(**kw)
    return ProviderError(**kw)  # 분류 불가 → INTERNAL_ERROR


def _transport_exception_types() -> tuple[tuple[type, ...], tuple[type, ...]]:
    timeouts: list[type] = []
    transports: list[type] = []
    for mod_name in ("httpx", "httpx2"):
        try:
            mod = __import__(mod_name)
        except ImportError:
            continue
        timeouts.append(mod.TimeoutException)
        transports.append(mod.TransportError)
    return tuple(timeouts), tuple(transports)


# ---------------------------------------------------------------- 스키마 변환

_KEY_MAP = {
    "type": "type",
    "properties": "properties",
    "required": "required",
    "items": "items",
    "enum": "enum",
    "nullable": "nullable",
    "minimum": "minimum",
    "maximum": "maximum",
    "minLength": "min_length",
    "maxLength": "max_length",
    "minItems": "min_items",
    "maxItems": "max_items",
    "pattern": "pattern",
    "description": "description",
}


class SchemaConversionError(ValueError):
    """투영본에 SDK Schema로 옮길 수 없는 키워드가 있음 (조용히 빼지 않는다)."""


def to_sdk_schema_dict(node: Mapping[str, Any], path: str = "$") -> dict:
    out: dict = {}
    for key, value in node.items():
        if key not in _KEY_MAP:
            raise SchemaConversionError(f"unsupported keyword at {path}: {key}")
        target = _KEY_MAP[key]
        if key == "properties":
            out[target] = {k: to_sdk_schema_dict(v, f"{path}.{k}") for k, v in value.items()}
        elif key == "items":
            out[target] = to_sdk_schema_dict(value, f"{path}[]")
        elif key == "type":
            out[target] = str(value).upper()
        else:
            out[target] = value
    return out


def build_sdk_function_declaration(declaration: Mapping[str, Any]) -> Any:
    from google.genai import types

    schema = types.Schema.model_validate(to_sdk_schema_dict(declaration["parameters"]))
    return types.FunctionDeclaration(
        name=declaration["name"],
        description=declaration.get("description"),
        parameters=schema,
    )


# ---------------------------------------------------------------- Provider


class GeminiProvider:
    name = "gemini"

    def __init__(
        self,
        *,
        api_key: str,
        model_id: str,
        api_version: str,
        max_output_tokens: int,
        http_async_client: Any = None,
        on_send: Callable[[], None] | None = None,
        thinking_level: str | None = None,
    ):
        """http_async_client: 시험용 모의 전송 객체 주입 (httpx/httpx2 AsyncClient).

        api_key는 이 생성자 인수로만 받으며 객체 속성으로 남기지 않는다.
        """
        if not api_key:
            raise ProviderConfigError()
        if not model_id or not api_version:
            raise ProviderConfigError()
        if thinking_level is not None and thinking_level not in ("MINIMAL", "LOW", "MEDIUM", "HIGH"):
            raise ProviderConfigError()
        self.thinking_level = thinking_level
        from google import genai
        from google.genai import types

        self._types = types
        self.model_id = model_id
        self.api_version = api_version
        self.max_output_tokens = max_output_tokens
        self.send_attempts = 0  # generate_content 진입 횟수 (재시도 0 확인용)
        self._on_send = on_send
        self._timeouts, self._transport_errors = _transport_exception_types()
        options = types.HttpOptions(
            api_version=api_version,
            retry_options=types.HttpRetryOptions(attempts=1),
            httpx_async_client=http_async_client,
        )
        self._client = genai.Client(vertexai=False, api_key=api_key, http_options=options)
        self._declaration_cache: dict[int, Any] = {}

    def _declaration(self, declaration: Mapping[str, Any]) -> Any:
        key = id(declaration)
        cached = self._declaration_cache.get(key)
        if cached is None or cached[0] is not declaration:
            cached = (declaration, build_sdk_function_declaration(declaration))
            self._declaration_cache[key] = cached
        return cached[1]

    def build_config(self, model_input: ModelInput, timeout_ms: int) -> Any:
        t = self._types
        extra: dict = {}
        if self.thinking_level is not None:
            extra["thinking_config"] = t.ThinkingConfig(thinking_level=t.ThinkingLevel(self.thinking_level))
        return t.GenerateContentConfig(
            **extra,
            system_instruction=model_input.system_instruction,
            candidate_count=1,
            max_output_tokens=self.max_output_tokens,
            tools=[t.Tool(function_declarations=[self._declaration(model_input.function_declaration)])],
            tool_config=t.ToolConfig(
                function_calling_config=t.FunctionCallingConfig(
                    mode=t.FunctionCallingConfigMode.ANY,
                    allowed_function_names=[FUNCTION_NAME],
                )
            ),
            automatic_function_calling=t.AutomaticFunctionCallingConfig(disable=True),
            automatic_continuation=False,
            http_options=t.HttpOptions(
                timeout=timeout_ms,
                retry_options=t.HttpRetryOptions(attempts=1),
            ),
        )

    async def generate(self, model_input: ModelInput, deadline: Deadline) -> ProviderResult:
        t = self._types
        contents = [t.Content(role="user", parts=[t.Part(text=model_input.user_data)])]
        # 전송 직전 남은 시간 재계산; 1ms 미만이면 보내지 않는다.
        left = deadline.remaining_ms()
        if left < 1:
            raise ProviderTimeout(sdk_error=None)
        config = self.build_config(model_input, left)
        self.send_attempts += 1
        if self._on_send is not None:
            self._on_send()
        try:
            resp = await self._client.aio.models.generate_content(
                model=self.model_id, contents=contents, config=config
            )
        except Exception as exc:  # noqa: BLE001 - 종류·상태만 남기고 원문 폐기
            raise self._map_exception(exc) from None
        return to_provider_result(resp)

    def _map_exception(self, exc: BaseException) -> BaseException:
        from google.genai import errors as genai_errors

        name = type(exc).__name__
        if isinstance(exc, genai_errors.APIError):
            code = exc.code if isinstance(exc.code, int) else None
            return provider_error_for_status(code, name)
        if self._timeouts and isinstance(exc, self._timeouts):
            return ProviderTimeout(sdk_error=name)
        if self._transport_errors and isinstance(exc, self._transport_errors):
            return ProviderUnavailable(sdk_error=name)
        return ProviderError(sdk_error=name)  # → INTERNAL_ERROR

    # ---- 진단 보조 (호환성 시험·진단 스크립트 전용; 서버 경로는 사용하지 않음) ----

    def attach_http_send_counter(self) -> Callable[[], int] | None:
        """SDK가 만든 비동기 HTTP 클라이언트에 요청 훅을 붙여 실제 HTTP 전송 수를 센다.

        SDK의 TLS·헤더 구성은 그대로 두고 관찰만 한다. 내부 속성을 쓰므로 SDK 버전이
        바뀌면 None을 반환할 수 있다 (그때는 전송 수 미확인으로 보고).
        """
        client = getattr(getattr(self._client, "_api_client", None), "_async_httpx_client", None)
        if client is None or not hasattr(client, "event_hooks"):
            return None
        count = [0]

        async def _on_request(_request: Any) -> None:
            count[0] += 1

        hooks = dict(client.event_hooks)
        hooks["request"] = list(hooks.get("request", [])) + [_on_request]
        client.event_hooks = hooks
        return lambda: count[0]

    def retry_settings_summary(self, model_input: ModelInput) -> dict:
        """재시도·자동 실행이 꺼져 있는지 실제로 보낼 설정 객체에서 읽는다 (비밀 없음)."""
        from google.genai import _api_client

        client_opts = self._client._api_client._http_options
        cfg = self.build_config(model_input, 1)
        afc = cfg.automatic_function_calling
        fcc = cfg.tool_config.function_calling_config
        return {
            "client_retry_attempts": getattr(client_opts.retry_options, "attempts", None),
            "request_retry_attempts": getattr(cfg.http_options.retry_options, "attempts", None),
            "aiohttp_installed": bool(getattr(_api_client, "has_aiohttp", False)),
            "automatic_function_calling_disable": getattr(afc, "disable", None),
            "automatic_continuation": cfg.automatic_continuation,
            "function_mode": _enum_value(fcc.mode),
            "allowed_function_names": list(fcc.allowed_function_names or []),
            "candidate_count": cfg.candidate_count,
            "thinking_level": _enum_value(getattr(cfg.thinking_config, "thinking_level", None)),
        }

    async def close(self) -> None:
        try:
            await self._client.aio.aclose()
        except Exception:  # noqa: BLE001 - 종료 중 오류는 무시 (원문 미기록)
            pass
