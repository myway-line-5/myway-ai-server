"""시작·종료 (설계서 9장 '시작', 10장 main.start/close).

python -m app.main : 환경 → 불변 Settings → 스키마·프롬프트 로딩 → Provider
생성 → 단일 worker Uvicorn. 설정 오류는 비밀 없는 진단과 비정상 종료로
보고하며 HTTP를 열지 않는다. 시작 시 외부 AI를 호출하지 않는다.
"""

from __future__ import annotations

import logging
import os
import sys
from typing import Any, Mapping

from .api import create_app
from .config import ConfigError, Settings, check_evidence_fingerprint, load_settings, thinking_level_from_policy
from .prompts import PROMPT_VERSION
from .provider import AIProvider
from .provider.mock import MockProvider
from .provider.schema import ProjectionError, build_function_schema

logger = logging.getLogger("app.main")

EXIT_CONFIG_ERROR = 2


def build_provider(settings: Settings, declaration: Mapping[str, Any]) -> AIProvider:
    if settings.provider == "mock":
        return MockProvider()
    # gemini: load_settings가 passed 프로필·모델·SDK 일치를 이미 확인했다.
    # 여기서는 보고서 지문을 현재 설정과 비교한다. mock으로 자동 대체하지 않는다.
    profile = settings.gemini_profile
    if profile is None:
        raise ConfigError(["AI_GEMINI_PROFILE_PATH"], "gemini profile not loaded")
    check_evidence_fingerprint(profile, declaration, PROMPT_VERSION)
    from .provider.gemini import GeminiProvider

    try:
        return GeminiProvider(
            api_key=settings.gemini_api_key or "",
            model_id=profile["model_id"],
            api_version=profile["api_version"],
            max_output_tokens=profile["max_output_tokens"],
            thinking_level=thinking_level_from_policy(profile["thinking_policy"]),
        )
    except Exception:  # noqa: BLE001 - SDK 생성 오류 원문은 출력하지 않는다
        raise ConfigError(["AI_GEMINI_API_KEY", "AI_GEMINI_MODEL"], "gemini client could not be created") from None


def start(env: Mapping[str, str]) -> tuple[Settings, Any]:
    settings = load_settings(env)
    try:
        declaration = build_function_schema()
    except (ProjectionError, OSError, ValueError, KeyError):
        raise ConfigError([], "function schema projection failed") from None
    provider = build_provider(settings, declaration)
    app = create_app(settings, provider, function_declaration=declaration)
    return settings, app


def main(env: Mapping[str, str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings, app = start(os.environ if env is None else env)
    except ConfigError as exc:
        print(exc.diagnostic(), file=sys.stderr)
        return EXIT_CONFIG_ERROR
    # 시작 로그 한 건: 비밀·전체 설정·사용자 입력 없음
    logger.info(
        "start provider=%s auth_mode=%s bind_host=%s port=%d",
        settings.provider,
        settings.auth_mode,
        settings.bind_host,
        settings.port,
    )
    import uvicorn

    uvicorn.run(app, host=settings.bind_host, port=settings.port, workers=1, log_config=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
