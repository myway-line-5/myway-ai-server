"""시작 설정 (설계서 12장, 13.2.4).

설정 출처는 프로세스 환경변수뿐이며 .env 자동 로딩은 없다. 시작 시 한 번
읽어 불변 Settings로 만든다. 진단에는 변수 이름만 표시하고 값은 숨긴다.
단위시험은 환경을 수정하지 않고 Settings 객체를 직접 만든다.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Mapping

PROJECT_ROOT = Path(__file__).resolve().parent.parent

PROVIDERS = ("mock", "gemini")
AUTH_MODES = ("local_only", "bearer")
LOOPBACK_HOSTS = ("127.0.0.1", "::1")

# 계약 v1.1의 기준값 (스키마 maxLength와 동일)
CONTRACT_MAX_MESSAGE_CHARS = 1000
CONTRACT_MAX_STATION_NAME_CHARS = 100

KNOWN_VARS = frozenset(
    {
        "AI_PROVIDER",
        "AI_REQUEST_TIMEOUT_SECONDS",
        "AI_MAX_CONCURRENT_CALLS",
        "AI_MAX_REQUEST_BYTES",
        "AI_MAX_MESSAGE_CHARS",
        "AI_MAX_STATION_NAME_CHARS",
        "AI_MAX_CALLS_PER_MINUTE",
        "AI_MAX_CALLS_PER_DAY",
        "AI_GEMINI_API_KEY",
        "AI_GEMINI_MODEL",
        "AI_GEMINI_PROFILE_PATH",
        "AI_AUTH_MODE",
        "AI_SERVER_AUTH_TOKEN",
        "AI_BIND_HOST",
        "AI_PORT",
    }
)

_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
_INT_RE = re.compile(r"[0-9]+")
_DECIMAL_RE = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def is_valid_token_format(value: object) -> bool:
    """길이 43 + fullmatch. strip·보정 없음 (13.2.4)."""
    return isinstance(value, str) and len(value) == 43 and _TOKEN_RE.fullmatch(value) is not None


class ConfigError(Exception):
    """시작 구성 오류. 변수 이름(또는 고정 사유)만 담고 값은 담지 않는다."""

    def __init__(self, names: list[str], reason: str):
        self.names = list(names)
        self.reason = reason
        super().__init__(self.diagnostic())

    def diagnostic(self) -> str:
        shown = ", ".join(json.dumps(n) for n in self.names)
        return f"SERVICE_NOT_CONFIGURED: {self.reason}" + (f" [{shown}]" if shown else "")


@dataclass(frozen=True)
class Settings:
    provider: str
    auth_mode: str
    request_timeout_seconds: float = 20.0
    max_concurrent_calls: int = 2
    max_request_bytes: int = 16384
    max_message_chars: int = CONTRACT_MAX_MESSAGE_CHARS
    max_station_name_chars: int = CONTRACT_MAX_STATION_NAME_CHARS
    max_calls_per_minute: int | None = None
    max_calls_per_day: int | None = None
    gemini_api_key: str | None = field(default=None, repr=False)
    gemini_model: str | None = None
    gemini_profile_path: str = "config/gemini_profile.json"
    server_auth_token: str | None = field(default=None, repr=False)
    bind_host: str = "127.0.0.1"
    port: int = 8000
    gemini_profile: Mapping | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        # 직접 주입한 Settings도 같은 불변식을 지켜야 한다.
        validate_settings(self)


def validate_settings(s: Settings) -> None:
    if s.provider not in PROVIDERS:
        raise ConfigError(["AI_PROVIDER"], "missing or unsupported value")
    if s.auth_mode not in AUTH_MODES:
        raise ConfigError(["AI_AUTH_MODE"], "missing or unsupported value")
    if not (s.request_timeout_seconds > 0):
        raise ConfigError(["AI_REQUEST_TIMEOUT_SECONDS"], "must be positive")
    for name, value in (
        ("AI_MAX_CONCURRENT_CALLS", s.max_concurrent_calls),
        ("AI_MAX_REQUEST_BYTES", s.max_request_bytes),
        ("AI_MAX_MESSAGE_CHARS", s.max_message_chars),
        ("AI_MAX_STATION_NAME_CHARS", s.max_station_name_chars),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ConfigError([name], "must be a positive integer")
    if s.max_message_chars > CONTRACT_MAX_MESSAGE_CHARS:
        raise ConfigError(["AI_MAX_MESSAGE_CHARS"], "exceeds contract v1.1 limit")
    if s.max_station_name_chars > CONTRACT_MAX_STATION_NAME_CHARS:
        raise ConfigError(["AI_MAX_STATION_NAME_CHARS"], "exceeds contract v1.1 limit")
    for name, value in (
        ("AI_MAX_CALLS_PER_MINUTE", s.max_calls_per_minute),
        ("AI_MAX_CALLS_PER_DAY", s.max_calls_per_day),
    ):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
            raise ConfigError([name], "must be a positive integer")
    if isinstance(s.port, bool) or not isinstance(s.port, int) or not (1 <= s.port <= 65535):
        raise ConfigError(["AI_PORT"], "must be an integer in 1..65535")

    if s.auth_mode == "local_only":
        if s.server_auth_token is not None:
            raise ConfigError(["AI_SERVER_AUTH_TOKEN"], "must not be set when AI_AUTH_MODE=local_only")
        if s.bind_host not in LOOPBACK_HOSTS:
            raise ConfigError(["AI_BIND_HOST"], "local_only allows loopback only")
    else:
        if not is_valid_token_format(s.server_auth_token):
            raise ConfigError(["AI_SERVER_AUTH_TOKEN"], "missing or invalid format for bearer mode")

    if s.provider == "gemini":
        missing = [
            n
            for n, v in (
                ("AI_GEMINI_API_KEY", s.gemini_api_key),
                ("AI_GEMINI_MODEL", s.gemini_model),
                ("AI_MAX_CALLS_PER_MINUTE", s.max_calls_per_minute),
                ("AI_MAX_CALLS_PER_DAY", s.max_calls_per_day),
            )
            if v in (None, "")
        ]
        if missing:
            raise ConfigError(missing, "required for AI_PROVIDER=gemini")


def _parse_int(env: Mapping[str, str], name: str, default: int | None) -> int | None:
    if name not in env:
        return default
    raw = env[name]
    if not _INT_RE.fullmatch(raw):
        raise ConfigError([name], "must be a decimal integer string")
    return int(raw)


def _parse_seconds(env: Mapping[str, str], name: str, default: float) -> float:
    if name not in env:
        return default
    raw = env[name]
    if not _DECIMAL_RE.fullmatch(raw):
        raise ConfigError([name], "must be a positive finite decimal")
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise ConfigError([name], "must be a positive finite decimal") from None
    if not value.is_finite() or value <= 0:
        raise ConfigError([name], "must be a positive finite decimal")
    return float(value)


def load_settings(env: Mapping[str, str]) -> Settings:
    """환경 → 불변 Settings. 실패 시 ConfigError (이름만 포함)."""
    unknown = sorted(k for k in env if k.startswith("AI_") and k not in KNOWN_VARS)
    if unknown:
        raise ConfigError(unknown, "unknown AI_ variable; remove it from this process environment")

    provider = env.get("AI_PROVIDER")
    auth_mode = env.get("AI_AUTH_MODE")
    if provider is None or provider == "":
        raise ConfigError(["AI_PROVIDER"], "required (mock|gemini); no default")
    if auth_mode is None or auth_mode == "":
        raise ConfigError(["AI_AUTH_MODE"], "required (local_only|bearer); no default")

    # local_only에서는 변수 존재 자체가 충돌 (빈 값 포함)
    token = env["AI_SERVER_AUTH_TOKEN"] if "AI_SERVER_AUTH_TOKEN" in env else None

    def _opt_str(name: str) -> str | None:
        v = env.get(name)
        return v if v not in (None, "") else None

    settings = Settings(
        provider=provider,
        auth_mode=auth_mode,
        request_timeout_seconds=_parse_seconds(env, "AI_REQUEST_TIMEOUT_SECONDS", 20.0),
        max_concurrent_calls=_parse_int(env, "AI_MAX_CONCURRENT_CALLS", 2),
        max_request_bytes=_parse_int(env, "AI_MAX_REQUEST_BYTES", 16384),
        max_message_chars=_parse_int(env, "AI_MAX_MESSAGE_CHARS", CONTRACT_MAX_MESSAGE_CHARS),
        max_station_name_chars=_parse_int(env, "AI_MAX_STATION_NAME_CHARS", CONTRACT_MAX_STATION_NAME_CHARS),
        max_calls_per_minute=_parse_int(env, "AI_MAX_CALLS_PER_MINUTE", None),
        max_calls_per_day=_parse_int(env, "AI_MAX_CALLS_PER_DAY", None),
        gemini_api_key=_opt_str("AI_GEMINI_API_KEY"),
        gemini_model=_opt_str("AI_GEMINI_MODEL"),
        gemini_profile_path=env.get("AI_GEMINI_PROFILE_PATH") or "config/gemini_profile.json",
        server_auth_token=token,
        bind_host=env.get("AI_BIND_HOST") or "127.0.0.1",
        port=_parse_int(env, "AI_PORT", 8000),
    )
    if settings.provider == "gemini":
        profile = load_gemini_profile(settings)
        settings = Settings(**{**settings.__dict__, "gemini_profile": profile})
    return settings


# ---- 호환성 프로필 (12.2) ----

PROFILE_FIELDS = (
    "profile_version",
    "model_id",
    "sdk_package",
    "sdk_version",
    "api_version",
    "call_method",
    "function_name",
    "function_mode",
    "automatic_function_calling",
    "automatic_retries",
    "candidate_count",
    "function_schema_version",
    "max_output_tokens",
    "temperature_policy",
    "thinking_policy",
    "compatibility_status",
    "verified_at",
    "evidence_path",
)


# thinking_policy: "omitted"(요청에 넣지 않음, 초기 정책) 또는 "level:<수준>".
# 수준 지정은 설계서 11.2의 '측정 후 새 프로필로 변경'에 해당하며 temperature는 계속 omitted만 허용한다.
THINKING_LEVELS = ("MINIMAL", "LOW", "MEDIUM", "HIGH")
THINKING_POLICIES = ("omitted",) + tuple(f"level:{lv}" for lv in THINKING_LEVELS)


def thinking_level_from_policy(policy: str) -> str | None:
    """프로필 thinking_policy → GeminiProvider의 thinking_level (omitted면 None)."""
    if policy == "omitted":
        return None
    if policy in THINKING_POLICIES:
        return policy.split(":", 1)[1]
    raise ConfigError(["thinking_policy"], "profile value invalid")


def installed_sdk_version(package: str = "google-genai") -> str | None:
    from importlib import metadata

    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return None


def validate_profile(profile: object, *, require_passed: bool, model: str | None,
                     sdk_version: str | None, root: Path = PROJECT_ROOT) -> dict:
    """프로필 파일 계약 검사. 오류 시 ConfigError (필드 이름만)."""
    name = "AI_GEMINI_PROFILE_PATH"
    if not isinstance(profile, dict):
        raise ConfigError([name], "profile must be a JSON object")
    keys = set(profile)
    missing = [f for f in PROFILE_FIELDS if f not in keys]
    extra = sorted(keys - set(PROFILE_FIELDS))
    if missing or extra:
        raise ConfigError(missing + extra, "profile fields missing or not allowed")

    def bad(field_name: str) -> ConfigError:
        return ConfigError([field_name], "profile value invalid")

    def nonempty_str(v: object) -> bool:
        return isinstance(v, str) and v != ""

    p = profile
    fixed = {
        "profile_version": "v1",
        "sdk_package": "google-genai",
        "call_method": "aio.models.generate_content",
        "function_name": "interpret_route_request",
        "function_mode": "ANY",
        "function_schema_version": "v2",
        "temperature_policy": "omitted",
    }
    for k, v in fixed.items():
        if p[k] != v:
            raise bad(k)
    if p["thinking_policy"] not in THINKING_POLICIES:
        raise bad("thinking_policy")
    for k in ("model_id", "sdk_version"):
        if not nonempty_str(p[k]):
            raise bad(k)
    # api_version: 기본값 없음. 근거 확인 전(unverified)에만 빈 문자열을 허용하며,
    # 빈 값이면 호환성 시험 진입점도 호출하지 않는다. passed·failed는 비어 있으면 안 된다.
    if not isinstance(p["api_version"], str) or (
        p["api_version"] == "" and p["compatibility_status"] != "unverified"
    ):
        raise bad("api_version")
    if p["automatic_function_calling"] is not False:
        raise bad("automatic_function_calling")
    for k, v in (("automatic_retries", 0), ("candidate_count", 1)):
        if isinstance(p[k], bool) or p[k] != v or not isinstance(p[k], int):
            raise bad(k)
    mot = p["max_output_tokens"]
    if isinstance(mot, bool) or not isinstance(mot, int) or mot < 1:
        raise bad("max_output_tokens")
    if p["compatibility_status"] not in ("unverified", "passed", "failed"):
        raise bad("compatibility_status")
    if p["verified_at"] is not None:
        from datetime import datetime

        if not isinstance(p["verified_at"], str):
            raise bad("verified_at")
        try:
            datetime.fromisoformat(p["verified_at"])
        except ValueError:
            raise bad("verified_at") from None
    if p["evidence_path"] is not None and not nonempty_str(p["evidence_path"]):
        raise bad("evidence_path")

    if require_passed:
        if p["compatibility_status"] != "passed":
            raise ConfigError(["compatibility_status"], "gemini server start requires a passed profile")
        if p["verified_at"] is None:
            raise bad("verified_at")
        if p["evidence_path"] is None:
            raise bad("evidence_path")
        ev = Path(p["evidence_path"])
        if ev.is_absolute() or not (root / ev).is_file():
            raise bad("evidence_path")
        if model is None or p["model_id"] != model:
            raise ConfigError(["AI_GEMINI_MODEL", "model_id"], "model does not match profile")
        if sdk_version is None or p["sdk_version"] != sdk_version:
            raise ConfigError(["sdk_version"], "installed google-genai version does not match profile")
    return dict(p)


def load_gemini_profile(settings: Settings, root: Path = PROJECT_ROOT) -> dict:
    path = Path(settings.gemini_profile_path)
    if not path.is_absolute():
        path = root / path
    try:
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        raise ConfigError(["AI_GEMINI_PROFILE_PATH"], "profile file missing or unreadable") from None
    return validate_profile(
        data,
        require_passed=True,
        model=settings.gemini_model,
        sdk_version=installed_sdk_version(),
        root=root,
    )


# ---- 설정 지문 (12.2 "설정 지문이 보고서와 다르면 passed여도 서버 시작 거부") ----
# 문서에 형식이 정해져 있지 않아 구현상 정한 형식이다 (README '구현상 해석').
# 호출 결과에 영향을 주는 고정 설정만 포함하며 비밀·사용자 문장은 없다.

FINGERPRINT_PROFILE_FIELDS = (
    "profile_version",
    "model_id",
    "sdk_package",
    "sdk_version",
    "api_version",
    "call_method",
    "function_name",
    "function_mode",
    "automatic_function_calling",
    "automatic_retries",
    "candidate_count",
    "function_schema_version",
    "max_output_tokens",
    "temperature_policy",
    "thinking_policy",
)


def config_fingerprint(profile: Mapping, function_declaration: Mapping, prompt_version: str) -> dict:
    import hashlib

    decl = json.dumps(function_declaration, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    out = {k: profile[k] for k in FINGERPRINT_PROFILE_FIELDS}
    out["prompt_version"] = prompt_version
    out["function_declaration_sha256"] = hashlib.sha256(decl.encode("ascii")).hexdigest()
    return out


def check_evidence_fingerprint(profile: Mapping, function_declaration: Mapping, prompt_version: str,
                               root: Path | None = None) -> None:
    """passed 프로필의 보고서 지문과 현재 설정 지문 비교. 다르면 시작 거부."""
    path = (root if root is not None else PROJECT_ROOT) / str(profile["evidence_path"])
    try:
        report = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        raise ConfigError(["evidence_path"], "evidence report missing or unreadable") from None
    expected = config_fingerprint(profile, function_declaration, prompt_version)
    if not isinstance(report, dict) or report.get("result") != "passed" or report.get("fingerprint") != expected:
        raise ConfigError(["evidence_path"], "evidence report fingerprint does not match current settings")
