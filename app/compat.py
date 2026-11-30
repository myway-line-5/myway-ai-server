"""호환성 시험 전용 진입점 (설계서 12.2, 14.4). 사용자가 직접 실행할 때만 실호출한다.

    $env:AI_GEMINI_API_KEY = (가림 입력으로 설정)
    .venv\\Scripts\\python -m app.compat

- unverified 프로필과 명시 키(AI_GEMINI_API_KEY 한 곳)를 받아 Provider를 직접 시험한다.
  일반 서버의 passed 요구는 적용하지 않는다.
- 호출 상한은 코드에 고정: 케이스당 1회, 전체 MAX_TOTAL_CALLS회 이내.
  시작 전에 예정 호출 수를 출력하고 정확히 "y" 입력을 받아야 시작한다.
- 재시도 0회, 자동 모델 전환·mock 대체 없음. 실패한 케이스는 그 결과로 기록하고,
  다음 케이스로 넘어가기 전에 계속 여부를 묻는다 (기본은 중단).
- 보고서에는 키·사용자 문장·함수 인수·SDK 예외 본문을 넣지 않는다. 케이스 ID,
  공통 오류 코드, HTTP 상태, SDK 예외 종류, 종료 상태, 지연, 토큰 수만 남긴다.
- 프로필 갱신(passed/failed)은 보고서 작성 후 다시 "y"를 받은 경우에만 한다.

판정 (보고서 criteria_version v2, 2026-11-08 사용자 결정):
- 거부된 케이스는 분류한다.
  availability: 공급자 503·5xx·504·429·timeout (AI_UNAVAILABLE·RATE_LIMITED·AI_TIMEOUT)
  setup: 키·권한 401·403 (SERVICE_NOT_CONFIGURED이면서 HTTP 401/403)
  compatibility: 그 외 전부 (형식·함수 개수/이름·차단·잘림·400/404·서버 검증 실패·분류 불가)
- compatibility 거부가 하나라도 있거나 HTTP 전송이 1회가 아니면 failed.
- 한 실행 안에서 모든 케이스가 수용되고 토큰 총량이 제공되면 passed (여러 실행을 합치지 않음).
- 그 밖(availability·setup 거부, 미실행)은 inconclusive: 프로필을 변경하지 않는다.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .config import (
    PROJECT_ROOT,
    ConfigError,
    Settings,
    config_fingerprint,
    installed_sdk_version,
    thinking_level_from_policy,
    validate_profile,
)
from .errors import AppError, ErrorCode, ProviderError, map_exception
from .prompts import PROMPT_VERSION, build_model_input
from .provider import Deadline, extract_result
from .provider.schema import build_function_schema
from .validation import parse_request, validate_result

# 호출 상한 (하드코딩; 인수·환경으로 늘릴 수 없다)
MAX_CALLS_PER_CASE = 1
MAX_TOTAL_CALLS = 3
CASE_TIMEOUT_SECONDS = 20.0  # 12.1 AI_REQUEST_TIMEOUT_SECONDS 초기값과 동일

REPORT_DIR = "evaluation/compat_reports"
CRITERIA_VERSION = "v2"

_AVAILABILITY_CODES = frozenset({ErrorCode.AI_UNAVAILABLE.value, ErrorCode.RATE_LIMITED.value,
                                 ErrorCode.AI_TIMEOUT.value})


def failure_category(error_code: str | None, http_status: int | None) -> str:
    """거부 사유 → availability | setup | compatibility."""
    if error_code in _AVAILABILITY_CODES:
        return "availability"
    if error_code == ErrorCode.SERVICE_NOT_CONFIGURED.value and http_status in (401, 403):
        return "setup"
    return "compatibility"


def verdict(records: list) -> str:
    attempted = [r for r in records if r.attempted]
    if any(r.outcome == "rejected" and r.failure_category == "compatibility" for r in records):
        return "failed"
    if any(r.http_sends not in (None, 1) for r in attempted):
        return "failed"  # 재시도 0 위반
    accepted = [r for r in records if r.outcome == "accepted"]
    if len(accepted) == len(records) and all(r.usage.get("total_tokens") is not None for r in accepted):
        return "passed"
    return "inconclusive"
DEFAULT_PROFILE = "config/gemini_profile.json"

_B = {
    "stations": {
        "origin": {"raw_name": "서울역", "suggested_name": None},
        "destination": {"raw_name": "강남역", "suggested_name": None},
    },
    "constraints": {"max_duration_minutes": None, "max_transfers": None, "max_fare_krw": None},
    "preference": None,
}

# 작성한 비식별 시험 문장 (12.2: 짧은 최초·수정·최대 길이 근처)
_LONG_FILLER = "역 이름은 바꾸지 말고 조건만 정리해 주세요. "
CASES: tuple[dict, ...] = (
    {"case_id": "C01-initial-short", "current_conditions": None,
     "user_message": "서울역에서 강남역까지 환승 적게 가고 싶어"},
    {"case_id": "C02-modify", "current_conditions": _B,
     "user_message": "요금은 2000원 이하로 해줘"},
    {"case_id": "C03-near-max-length", "current_conditions": _B,
     "user_message": ("소요 시간을 가장 중요하게 봐 줘. " + _LONG_FILLER * 40)[:990]},
)
assert len(CASES) * MAX_CALLS_PER_CASE <= MAX_TOTAL_CALLS


@dataclass
class CaseRecord:
    case_id: str
    attempted: bool = False
    outcome: str = "not_run"  # accepted | rejected | not_run
    failure_category: str | None = None  # availability | setup | compatibility (거부일 때만)
    error_code: str | None = None
    http_status: int | None = None
    sdk_error: str | None = None
    finish_status: str | None = None
    function_call_count: int | None = None
    has_text: bool | None = None
    elapsed_ms: int | None = None
    http_sends: int | None = None
    usage: dict = field(default_factory=dict)


def _now_iso() -> str:
    return datetime.now(ZoneInfo("Asia/Seoul")).isoformat(timespec="seconds")


def _ask(prompt: str, reader: Callable[[str], str]) -> bool:
    try:
        return reader(prompt).strip() == "y"
    except EOFError:
        return False


async def _run_case(provider: Any, case: dict, settings: Settings, declaration: dict,
                    counter: Callable[[], int] | None) -> CaseRecord:
    rec = CaseRecord(case_id=case["case_id"])
    raw = json.dumps({"current_conditions": case["current_conditions"], "user_message": case["user_message"]},
                     ensure_ascii=False).encode("utf-8")
    parsed = parse_request(raw, "application/json", settings)
    model_input = build_model_input(parsed, declaration)
    before = counter() if counter else None
    start = time.monotonic()
    deadline = Deadline(start + CASE_TIMEOUT_SECONDS)
    rec.attempted = True
    task = asyncio.ensure_future(provider.generate(model_input, deadline))
    try:
        done, _ = await asyncio.wait({task}, timeout=CASE_TIMEOUT_SECONDS)
        if not done:
            task.cancel()
            raise AppError(ErrorCode.AI_TIMEOUT)
        result = task.result()
        rec.finish_status = result.finish_status
        rec.function_call_count = len(result.function_calls)
        rec.has_text = result.has_text
        rec.usage = asdict(result.usage)
        args = extract_result(result)
        validate_result(args, parsed, settings)  # 인수 내용은 기록하지 않는다
        rec.outcome = "accepted"
    except Exception as exc:  # noqa: BLE001 - 코드·상태·종류만 기록
        rec.outcome = "rejected"
        rec.error_code = map_exception(exc).code.value
        if isinstance(exc, ProviderError):
            rec.http_status = exc.http_status
            rec.sdk_error = exc.sdk_error
        rec.failure_category = failure_category(rec.error_code, rec.http_status)
    finally:
        rec.elapsed_ms = int((time.monotonic() - start) * 1000)
        if counter is not None and before is not None:
            rec.http_sends = counter() - before
    return rec


def _print_case(rec: CaseRecord, out: Callable[[str], None]) -> None:
    out(
        f"  {rec.case_id}: {rec.outcome} category={rec.failure_category} code={rec.error_code} http={rec.http_status} "
        f"sdk_error={rec.sdk_error} finish={rec.finish_status} calls={rec.function_call_count} "
        f"elapsed_ms={rec.elapsed_ms} http_sends={rec.http_sends} "
        f"tokens(in/out/think/total)={rec.usage.get('input_tokens')}/{rec.usage.get('output_tokens')}/"
        f"{rec.usage.get('thinking_tokens')}/{rec.usage.get('total_tokens')}"
    )


def run(env: dict | None = None, *, profile_path: str = DEFAULT_PROFILE, reader: Callable[[str], str] = input,
        out: Callable[[str], None] = print, provider_factory: Callable[..., Any] | None = None,
        root: Path = PROJECT_ROOT) -> int:
    env = dict(os.environ) if env is None else env
    path = Path(profile_path)
    if not path.is_absolute():
        path = root / path
    try:
        profile = json.loads(path.read_text(encoding="utf-8"))
        validate_profile(profile, require_passed=False, model=None, sdk_version=None, root=root)
    except ConfigError as exc:
        out(exc.diagnostic())
        return 2
    except (OSError, ValueError):
        out("SERVICE_NOT_CONFIGURED: profile file missing or unreadable")
        return 2
    if profile["api_version"] == "":
        out("api_version 미확인: 선정 모델의 공식 문서에서 API 버전을 확인해 프로필에 기록한 뒤 다시 실행하세요.")
        return 2
    sdk = installed_sdk_version()
    if sdk != profile["sdk_version"]:
        out("sdk_version 불일치: 설치된 google-genai와 프로필 값이 다릅니다.")
        return 2
    api_key = env.get("AI_GEMINI_API_KEY") or ""
    if not api_key:
        out("AI_GEMINI_API_KEY 없음: 키를 이 프로세스 환경에만 설정한 뒤 실행하세요.")
        return 2

    declaration = build_function_schema()
    settings = Settings(provider="gemini", auth_mode="local_only", gemini_api_key=api_key,
                        gemini_model=profile["model_id"], max_calls_per_minute=MAX_TOTAL_CALLS,
                        max_calls_per_day=MAX_TOTAL_CALLS)
    planned = len(CASES) * MAX_CALLS_PER_CASE
    out("호환성 시험 (실제 Gemini API 호출)")
    out(f"  model_id={profile['model_id']} api_version={profile['api_version']} sdk=google-genai {sdk}")
    out(f"  function_schema_version={profile['function_schema_version']} max_output_tokens={profile['max_output_tokens']} "
        f"prompt_version={PROMPT_VERSION} thinking_policy={profile['thinking_policy']}")
    out(f"  예정 호출: 케이스 {len(CASES)}개 × {MAX_CALLS_PER_CASE}회 = 최대 {planned}회 (재시도 0, 모델 자동 전환 없음)")
    if not _ask(f"실제 API를 최대 {planned}회 호출합니다. 진행하려면 y 입력: ", reader):
        out("취소: 호출하지 않았습니다.")
        return 1

    if provider_factory is None:
        from .provider.gemini import GeminiProvider

        provider_factory = GeminiProvider
    try:
        provider = provider_factory(api_key=api_key, model_id=profile["model_id"],
                                    api_version=profile["api_version"],
                                    max_output_tokens=profile["max_output_tokens"],
                                    thinking_level=thinking_level_from_policy(profile["thinking_policy"]))
    except Exception:  # noqa: BLE001
        out("SERVICE_NOT_CONFIGURED: gemini client could not be created")
        return 2
    del api_key
    counter = provider.attach_http_send_counter() if hasattr(provider, "attach_http_send_counter") else None
    first_input = build_model_input(
        parse_request(json.dumps({"current_conditions": None, "user_message": "x"}).encode(), "application/json",
                      settings), declaration)
    retry = provider.retry_settings_summary(first_input) if hasattr(provider, "retry_settings_summary") else {}
    out(f"  재시도 설정: {json.dumps(retry, ensure_ascii=False)}")

    records = [CaseRecord(case_id=c["case_id"]) for c in CASES]
    calls_made = 0
    stopped_by_user = False

    async def _all() -> None:
        nonlocal calls_made, stopped_by_user
        try:
            for i, case in enumerate(CASES):
                if calls_made >= MAX_TOTAL_CALLS:
                    break
                calls_made += 1
                rec = await _run_case(provider, case, settings, declaration, counter)
                records[i] = rec
                _print_case(rec, out)
                if rec.outcome != "accepted" and i + 1 < len(CASES):
                    if not _ask("이 케이스가 실패했습니다. 다음 케이스를 계속할까요? (y 입력 시 계속, 그 외 중단): ", reader):
                        stopped_by_user = True
                        break
        finally:
            await provider.close()

    asyncio.run(_all())

    attempted = sum(r.attempted for r in records)
    accepted = sum(r.outcome == "accepted" for r in records)
    result = verdict(records)

    run_id = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    report = {
        "report_version": "v1",
        "criteria_version": CRITERIA_VERSION,
        "rejected_by_category": {c: sum(r.failure_category == c for r in records)
                                 for c in ("availability", "setup", "compatibility")},
        "run_id": run_id,
        "created_at": _now_iso(),
        "result": result,
        "fingerprint": config_fingerprint(profile, declaration, PROMPT_VERSION),
        "planned_calls": planned,
        "attempted": attempted,
        "accepted": accepted,
        "not_run": len(CASES) - attempted,
        "stopped_by_user": stopped_by_user,
        "http_send_count_observed": counter is not None,
        "retry_settings": retry,
        "cases": [asdict(r) for r in records],
        "note": "mock 계약 시험과 별도의 최소 실호출 확인이며 의미 정확도 평가가 아니다. 사용자 문장·인수·키·SDK 예외 본문 미포함.",
    }
    report_dir = root / REPORT_DIR
    report_dir.mkdir(parents=True, exist_ok=True)
    report_rel = f"{REPORT_DIR}/compat-{run_id}.json"
    (root / report_rel).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    out(f"결과: {result} (시도 {attempted}/{planned}, 수용 {accepted}) 보고서: {report_rel}")

    if result in ("passed", "failed"):
        if _ask(f"프로필을 {result}로 갱신할까요? (y 입력 시 갱신): ", reader):
            updated = dict(profile, compatibility_status=result,
                           verified_at=_now_iso() if result == "passed" else None,
                           evidence_path=report_rel)
            validate_profile(updated, require_passed=False, model=None, sdk_version=None, root=root)
            path.write_text(json.dumps(updated, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            out(f"프로필 갱신: compatibility_status={result}")
        else:
            out("프로필은 변경하지 않았습니다.")
    else:
        out("판정 보류(inconclusive): 공급자 가용성·키 설정 문제이거나 미실행 케이스가 있어 프로필은 변경하지 않았습니다.")
    return 0 if result == "passed" else 1


def main() -> int:
    return run()


if __name__ == "__main__":
    sys.exit(main())
