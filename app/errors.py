"""오류 코드·HTTP 상태 매핑 (설계서 8장).

원문 메시지·입력값은 응답이나 로그로 내보내지 않는다. 모든 내부 예외는
ErrorCode 하나로만 변환된다.
"""

from __future__ import annotations

from enum import Enum


class ErrorCode(str, Enum):
    # 업무 오류 (HTTP 200)
    UNSUPPORTED_CONDITION = "UNSUPPORTED_CONDITION"
    UNSUPPORTED_REQUEST = "UNSUPPORTED_REQUEST"
    INVALID_CONDITION = "INVALID_CONDITION"
    AMBIGUOUS_REQUEST = "AMBIGUOUS_REQUEST"
    ADJUSTMENT_LIMIT_REACHED = "ADJUSTMENT_LIMIT_REACHED"
    # 기술 오류
    INVALID_REQUEST = "INVALID_REQUEST"
    INPUT_LIMIT_EXCEEDED = "INPUT_LIMIT_EXCEEDED"
    UNAUTHORIZED = "UNAUTHORIZED"
    RATE_LIMITED = "RATE_LIMITED"
    AI_TIMEOUT = "AI_TIMEOUT"
    AI_UNAVAILABLE = "AI_UNAVAILABLE"
    AI_RESPONSE_REJECTED = "AI_RESPONSE_REJECTED"
    INVALID_AI_RESPONSE = "INVALID_AI_RESPONSE"
    SERVICE_NOT_CONFIGURED = "SERVICE_NOT_CONFIGURED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


BUSINESS_ERRORS = frozenset(
    {
        ErrorCode.UNSUPPORTED_CONDITION,
        ErrorCode.UNSUPPORTED_REQUEST,
        ErrorCode.INVALID_CONDITION,
        ErrorCode.AMBIGUOUS_REQUEST,
        ErrorCode.ADJUSTMENT_LIMIT_REACHED,
    }
)

# INPUT_LIMIT_EXCEEDED는 413(본문 바이트)과 422(문장 길이) 두 상태가 있으므로
# AppError가 상태를 명시한다. 아래 표는 기본값이다.
_DEFAULT_STATUS = {
    ErrorCode.INVALID_REQUEST: 422,
    ErrorCode.INPUT_LIMIT_EXCEEDED: 422,
    ErrorCode.UNAUTHORIZED: 401,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.AI_TIMEOUT: 504,
    ErrorCode.AI_UNAVAILABLE: 503,
    ErrorCode.AI_RESPONSE_REJECTED: 502,
    ErrorCode.INVALID_AI_RESPONSE: 502,
    ErrorCode.SERVICE_NOT_CONFIGURED: 503,
    ErrorCode.INTERNAL_ERROR: 500,
}


def http_status_for(code: ErrorCode) -> int:
    if code in BUSINESS_ERRORS:
        return 200
    return _DEFAULT_STATUS[code]


class AppError(Exception):
    """처리 중 확정된 실패. 메시지에 사용자 입력을 넣지 않는다."""

    def __init__(self, code: ErrorCode, status: int | None = None):
        super().__init__(code.value)
        self.code = code
        self.status = status if status is not None else http_status_for(code)


def body_too_large() -> AppError:
    return AppError(ErrorCode.INPUT_LIMIT_EXCEEDED, 413)


def message_too_long() -> AppError:
    return AppError(ErrorCode.INPUT_LIMIT_EXCEEDED, 422)


# ---- 공급자 내부 예외 (provider.generate가 던짐) ----


class ProviderError(Exception):
    """공급자 공통 내부 예외. 원문 메시지는 응답·로그에 쓰지 않는다.

    진단용으로 비밀이 아닌 두 값만 보관한다: 공급자 HTTP 상태 코드(있으면)와
    원래 SDK 예외의 클래스 이름. SDK 예외 본문·헤더는 보관하지 않는다.
    """

    def __init__(self, *_discarded: object, http_status: int | None = None, sdk_error: str | None = None):
        # 위치 인수(원문 메시지)는 받더라도 저장하지 않는다.
        super().__init__(type(self).__name__)
        self.http_status = http_status
        self.sdk_error = sdk_error


class ProviderTimeout(ProviderError):
    pass


class ProviderRateLimited(ProviderError):
    pass


class ProviderAuthError(ProviderError):
    pass


class ProviderConfigError(ProviderError):
    pass


class ProviderUnavailable(ProviderError):
    """통신 실패·공급자 5xx."""


_PROVIDER_MAP = {
    ProviderTimeout: ErrorCode.AI_TIMEOUT,
    ProviderRateLimited: ErrorCode.RATE_LIMITED,
    ProviderAuthError: ErrorCode.SERVICE_NOT_CONFIGURED,
    ProviderConfigError: ErrorCode.SERVICE_NOT_CONFIGURED,
    ProviderUnavailable: ErrorCode.AI_UNAVAILABLE,
}


def map_exception(exc: BaseException) -> AppError:
    """내부 오류 종류 → 코드·HTTP. 원문 메시지는 폐기한다."""
    if isinstance(exc, AppError):
        return exc
    for kind, code in _PROVIDER_MAP.items():
        if isinstance(exc, kind):
            return AppError(code)
    return AppError(ErrorCode.INTERNAL_ERROR)
