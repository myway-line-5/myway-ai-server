"""의미 평가 실행 도구 (설계서 14장·14.4, evaluation/scoring_rules.md). 사용자가 직접 실행한다.

    .venv\\Scripts\\python -m app.evaluate --set final              # 최종 평가 세트: 몇 건 할지 물어봄
    .venv\\Scripts\\python -m app.evaluate --set final --count 150  # 150건 (8유형에 고르게)
    .venv\\Scripts\\python -m app.evaluate                       # dev_cases 전체 1회씩
    .venv\\Scripts\\python -m app.evaluate --group preference --repeat 5
    .venv\\Scripts\\python -m app.evaluate --ids T01,T09 --max-calls 2
    .venv\\Scripts\\python -m app.evaluate --resume 20261108-201500-ab12cd   # 미실시 항목만 이어서

- Provider를 직접 호출한다 (서버 경유 아님). 호환성 passed 전이면 결과는 개발용으로만 표시한다.
- 시작 전 예정 호출 수를 출력하고 정확히 "y" 입력을 받는다. 실행당 상한 HARD_MAX_CALLS_PER_RUN.
- 순차 실행, 호출 사이 간격(--delay, 기본 1초)은 평가 도구의 간격이며 AI 서버 대기열이 아니다.
- --set final: 최종 평가 세트(evaluation/final_cases.json, 8유형). --count N은 유형별로 고르게 N건을 뽑는다
  (--seed가 같으면 같은 N건). 결과에 유형별·필드별(출발·도착·제한·선호) 정확도를 함께 낸다.
- 재시도 0. 실패는 원래 시도의 결과로 남기고 덮어쓰지 않는다. 이어하기는 not_run 항목만 실행한다.
- 자동 중단: 429(한도)·401/403(설정)은 즉시, 공급자 가용성 실패 3회 연속이면 중단.
- 보고서: evaluation/reports/eval-<run_id>.json (버전 관리 제외 폴더). 키·사용자 문장·SDK 예외 본문은
  넣지 않는다. 개발용 공개 사례의 모델 출력 조건은 분석용으로 기록한다(--no-output으로 끔).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import time
import uuid
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .compat import failure_category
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
from .eval_scoring import score_case, validate_checks_file
from .prompts import PROMPT_VERSION, build_model_input
from .provider import Deadline, extract_result
from .provider.schema import build_function_schema
from .validation import parse_request, to_json_bytes, validate_result

# 2026-11-08 무료 티어(RPM 5, RPD 20)에 맞춰 20회·13초였음. 결제 후 최종 평가 150건 이상을 한 번에
# 돌릴 수 있게 상한을 올리고 간격을 줄였다. 시작 전 y 확인·재시도 0·429 즉시 중단은 그대로.
HARD_MAX_CALLS_PER_RUN = 300
MAX_REPEAT = 5
CASE_TIMEOUT_SECONDS = 20.0
DEFAULT_DELAY_SECONDS = 1.0  # 결제 티어 기준. 무료 티어로 돌릴 때는 --delay 13
MAX_CONSECUTIVE_AVAILABILITY_FAILURES = 3

# 평가 세트: 이름 → (사례 파일, 보조 규칙 파일)
SETS = {
    "dev": ("evaluation/dev_cases.json", "evaluation/dev_checks.json"),
    "final": ("evaluation/final_cases.json", "evaluation/final_checks.json"),
}
CASES_PATH, CHECKS_PATH = SETS["dev"]
REPORT_DIR = "evaluation/reports"
PROFILE_PATH = "config/gemini_profile.json"


def _now() -> str:
    return datetime.now(ZoneInfo("Asia/Seoul")).isoformat(timespec="seconds")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ask(prompt: str, reader: Callable[[str], str]) -> bool:
    try:
        return reader(prompt).strip() == "y"
    except EOFError:
        return False


def _json_safe(obj: Any) -> Any:
    return json.loads(to_json_bytes(obj).decode("utf-8"))


def _new_item(case_id: str, rep: int) -> dict:
    return {"case_id": case_id, "rep": rep, "status": "not_run"}


async def _run_item(provider: Any, case: dict, checks: dict, settings: Settings, declaration: dict,
                    counter: Callable[[], int] | None, include_output: bool) -> dict:
    item: dict = {"attempted_at": _now()}
    raw = json.dumps({"current_conditions": case["current_conditions"], "user_message": case["user_message"]},
                     ensure_ascii=False).encode("utf-8")
    parsed = parse_request(raw, "application/json", settings)
    model_input = build_model_input(parsed, declaration)
    before = counter() if counter else None
    start = time.monotonic()
    task = asyncio.ensure_future(provider.generate(model_input, Deadline(start + CASE_TIMEOUT_SECONDS)))
    try:
        done, _ = await asyncio.wait({task}, timeout=CASE_TIMEOUT_SECONDS)
        if not done:
            task.cancel()
            raise AppError(ErrorCode.AI_TIMEOUT)
        res = task.result()
        item.update(finish_status=res.finish_status, usage=asdict(res.usage))
        validated = validate_result(extract_result(res), parsed, settings)
        code = validated.error_code.value if validated.error_code else None
        checks_result = score_case(case, checks, code, validated.conditions)
        failed = [name for name, ok in checks_result if not ok]
        item.update(status="scored", passed=not failed, failed_checks=failed, checks_total=len(checks_result))
        if include_output:
            item["output"] = {"error_code": code,
                              "conditions": _json_safe(validated.conditions) if validated.conditions else None}
    except Exception as exc:  # noqa: BLE001 - 코드·상태·종류만 기록
        err = map_exception(exc)
        item.update(status="tech_error", passed=False, error_code=err.code.value)
        if isinstance(exc, ProviderError):
            item.update(http_status=exc.http_status, sdk_error=exc.sdk_error)
        item["failure_category"] = failure_category(item["error_code"], item.get("http_status"))
    finally:
        item["elapsed_ms"] = int((time.monotonic() - start) * 1000)
        if counter is not None and before is not None:
            item["http_sends"] = counter() - before
    return item


def pick_stratified(ids: list[str], cases_by_id: dict, count: int, seed: int) -> list[str]:
    """유형(type)별로 번갈아 하나씩 뽑아 count건. 유형 안 순서는 seed로 섞는다 (같은 seed면 같은 결과)."""
    import random

    by_type: dict[str, list[str]] = {}
    for cid in ids:
        by_type.setdefault(cases_by_id[cid].get("type", "-"), []).append(cid)
    rng = random.Random(seed)
    for v in by_type.values():
        rng.shuffle(v)
    picked: list[str] = []
    while len(picked) < count and any(by_type.values()):
        for t in sorted(by_type):
            if by_type[t] and len(picked) < count:
                picked.append(by_type[t].pop(0))
    return picked


def _field_of(check: str) -> str:
    """검사 이름 → 필드 (출발·도착·제한·선호)."""
    if check.startswith("stations.origin"):
        return "origin"
    if check.startswith("stations.destination"):
        return "destination"
    if check.startswith("constraints"):
        return "constraints"
    if check.startswith("preference"):
        return "preference"
    return check  # kind_success, error_code


def summarize(items: list[dict], cases_by_id: dict) -> dict:
    scored = [i for i in items if i["status"] == "scored"]
    tech = [i for i in items if i["status"] == "tech_error"]
    business = [i for i in scored if cases_by_id[i["case_id"]]["expect"]["kind"] == "business_error"]
    success = [i for i in scored if cases_by_id[i["case_id"]]["expect"]["kind"] == "success"]
    by_case: dict[str, dict] = {}
    for i in items:
        c = by_case.setdefault(i["case_id"], {"scored": 0, "passed": 0, "tech_error": 0, "not_run": 0})
        if i["status"] == "scored":
            c["scored"] += 1
            c["passed"] += int(i["passed"])
        else:
            c[i["status"]] += 1
    weight_ranges: dict[str, dict] = {}
    for i in success:
        pref = ((i.get("output") or {}).get("conditions") or {}).get("preference")
        if pref and pref.get("mode") == "weighted" and pref.get("weights"):
            r = weight_ranges.setdefault(i["case_id"], {})
            for k, v in pref["weights"].items():
                lo, hi = r.get(k, [v, v])
                r[k] = [min(lo, v), max(hi, v)]
    failed_checks: dict[str, int] = {}
    for i in scored:
        for name in i.get("failed_checks", []):
            failed_checks[name] = failed_checks.get(name, 0) + 1

    # 유형별: 채점된 항목의 통과율 (기술 오류는 따로 셈)
    by_type: dict[str, dict] = {}
    for i in items:
        t = cases_by_id[i["case_id"]].get("type", "-")
        b = by_type.setdefault(t, {"planned": 0, "scored": 0, "passed": 0, "tech_error": 0})
        b["planned"] += 1
        if i["status"] == "scored":
            b["scored"] += 1
            b["passed"] += int(i["passed"])
        elif i["status"] == "tech_error":
            b["tech_error"] += 1
    for b in by_type.values():
        b["pass_rate"] = None if not b["scored"] else round(b["passed"] / b["scored"], 4)

    # 필드별 추출 정확도: 성공 사례에서 필드 안 검사가 모두 맞으면 정답. 성공 형태가 아니면(업무 오류로 답함) 모두 오답
    field_acc: dict[str, dict] = {}
    for i in success:
        failed = {_field_of(n) for n in i.get("failed_checks", [])}
        for f in ("origin", "destination", "constraints", "preference"):
            d = field_acc.setdefault(f, {"total": 0, "correct": 0})
            d["total"] += 1
            d["correct"] += int("kind_success" not in failed and f not in failed)
    for d in field_acc.values():
        d["accuracy"] = None if not d["total"] else round(d["correct"] / d["total"], 4)

    def rate(xs):
        return None if not xs else round(sum(int(x["passed"]) for x in xs) / len(xs), 4)

    return {
        "planned": len(items),
        "attempted": len(scored) + len(tech),
        "not_run": sum(i["status"] == "not_run" for i in items),
        "structure_valid": len(scored),
        "tech_error_by_category": {c: sum(i.get("failure_category") == c for i in tech)
                                   for c in ("availability", "setup", "compatibility")},
        "semantic_pass_rate_all_scored": rate(scored),
        "business_code_accuracy": rate(business),
        "success_case_pass_rate": rate(success),
        "failed_checks": dict(sorted(failed_checks.items())),
        "overall_accuracy_incl_tech_errors": (None if not (len(scored) + len(tech)) else
                                              round(sum(int(x["passed"]) for x in scored) / (len(scored) + len(tech)), 4)),
        "by_type": dict(sorted(by_type.items())),
        "field_accuracy": field_acc,
        "by_case": by_case,
        "weight_ranges_by_case": weight_ranges,
        "note": "semantic_pass_rate_all_scored = 채점된 항목 중 통과 비율, overall_accuracy_incl_tech_errors = 기술 오류도 "
                "실패로 센 비율. dev 세트는 개발용 공개 사례이며 최종 평가가 아니다.",
    }


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="의미 평가 (실제 Gemini 호출; 사용자 실행)")
    ap.add_argument("--set", choices=sorted(SETS), default="dev", help="평가 세트: dev(개발용 54건) | final(최종 평가)")
    ap.add_argument("--count", type=int, default=None, help="실행할 사례 수 (유형별로 고르게 뽑음)")
    ap.add_argument("--seed", type=int, default=0, help="--count로 뽑을 때 섞는 기준 (같으면 같은 사례)")
    sel = ap.add_mutually_exclusive_group()
    sel.add_argument("--ids", help="쉼표로 구분한 사례 ID")
    sel.add_argument("--group", help="dev_checks.json의 그룹 이름 (예: preference)")
    sel.add_argument("--resume", help="이전 실행 ID: not_run 항목만 이어서 실행")
    ap.add_argument("--exclude", help="새 실행에서 뺄 사례 ID (쉼표 구분; 이미 채점된 사례 등)")
    ap.add_argument("--repeat", type=int, default=1, help=f"사례별 반복 횟수 (1~{MAX_REPEAT})")
    ap.add_argument("--max-calls", type=int, default=None, help=f"이번 실행 호출 상한 (최대 {HARD_MAX_CALLS_PER_RUN})")
    ap.add_argument("--delay", type=float, default=DEFAULT_DELAY_SECONDS, help="호출 사이 간격(초)")
    ap.add_argument("--no-output", action="store_true", help="보고서에 모델 출력 조건을 기록하지 않음")
    return ap.parse_args(argv)


def run(argv: list[str] | None = None, *, env: dict | None = None, reader: Callable[[str], str] = input,
        out: Callable[[str], None] = print, provider_factory: Callable[..., Any] | None = None,
        root: Path = PROJECT_ROOT, sleep: Callable[[float], Any] = asyncio.sleep) -> int:
    args = _parse_args(argv)
    env = dict(os.environ) if env is None else env
    if not (1 <= args.repeat <= MAX_REPEAT):
        out(f"--repeat는 1~{MAX_REPEAT}만 허용합니다.")
        return 2
    if args.resume and args.exclude:
        out("--exclude는 새 실행에만 쓸 수 있습니다 (이어하기는 원래 계획을 유지).")
        return 2
    if args.delay < 0:
        out("--delay는 0 이상이어야 합니다.")
        return 2

    set_name = args.set
    if args.resume:  # 이어하기는 원래 실행의 세트를 쓴다
        try:
            prev = json.loads((root / REPORT_DIR / f"eval-{args.resume}.json").read_text(encoding="utf-8"))
            set_name = prev.get("set", "dev")
        except (OSError, ValueError):
            out("이어할 보고서를 찾을 수 없습니다.")
            return 2
    cases_path, checks_path = SETS[set_name]
    try:
        profile = json.loads((root / PROFILE_PATH).read_text(encoding="utf-8"))
        validate_profile(profile, require_passed=False, model=None, sdk_version=None, root=root)
        cases_doc = json.loads((root / cases_path).read_text(encoding="utf-8"))
        checks = json.loads((root / checks_path).read_text(encoding="utf-8"))
    except ConfigError as exc:
        out(exc.diagnostic())
        return 2
    except (OSError, ValueError):
        out("프로필 또는 평가 사례 파일을 읽을 수 없습니다.")
        return 2
    cases_by_id = {c["id"]: c for c in cases_doc["cases"]}
    validate_checks_file(checks, set(cases_by_id))
    if profile["api_version"] == "":
        out("api_version 미확인: 프로필에 기록한 뒤 다시 실행하세요.")
        return 2
    if installed_sdk_version() != profile["sdk_version"]:
        out("sdk_version 불일치: 설치된 google-genai와 프로필 값이 다릅니다.")
        return 2
    api_key = env.get("AI_GEMINI_API_KEY") or ""
    if not api_key:
        out("AI_GEMINI_API_KEY 없음: 키를 이 프로세스 환경에만 설정한 뒤 실행하세요.")
        return 2

    declaration = build_function_schema()
    fingerprint = config_fingerprint(profile, declaration, PROMPT_VERSION)
    cases_sha, checks_sha = _sha(root / cases_path), _sha(root / checks_path)
    report_dir = root / REPORT_DIR

    if args.resume:
        report_path = report_dir / f"eval-{args.resume}.json"
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            out("이어할 보고서를 찾을 수 없습니다.")
            return 2
        if (report.get("fingerprint") != fingerprint or report.get("cases_sha256") != cases_sha
                or report.get("checks_sha256") != checks_sha):
            out("설정·사례·채점 규칙이 원래 실행과 달라 이어할 수 없습니다. 새 실행으로 분리하세요.")
            return 2
        include_output = report.get("include_output", True)
    else:
        if args.ids:
            ids = [s.strip() for s in args.ids.split(",") if s.strip()]
        elif args.group:
            group = checks.get("groups", {}).get(args.group)
            if group is None:
                out("알 수 없는 그룹입니다.")
                return 2
            ids = list(group["cases"])
        else:
            ids = list(cases_by_id)
        excluded = [s.strip() for s in (args.exclude or "").split(",") if s.strip()]
        unknown = [i for i in ids + excluded if i not in cases_by_id]
        if unknown:
            out(f"알 수 없는 사례 ID: {', '.join(unknown)}")
            return 2
        ids = [i for i in ids if i not in set(excluded)]
        if not ids:
            out("제외 후 실행할 사례가 없습니다.")
            return 2
        count = args.count
        if count is None and set_name == "final" and not args.ids and not args.group:
            # 숫자만 넣으면 그만큼: 유형별로 고르게 뽑음
            try:
                ans = reader(f"몇 건 테스트할까요? (1~{len(ids)}, Enter = 전체 {len(ids)}건): ").strip()
            except EOFError:
                ans = ""
            if ans:
                if not ans.isdigit():
                    out("숫자를 입력하세요.")
                    return 2
                count = int(ans)
        if count is not None:
            if not (1 <= count <= len(ids)):
                out(f"--count는 1~{len(ids)}만 허용합니다.")
                return 2
            ids = pick_stratified(ids, cases_by_id, count, args.seed)
        run_id = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        include_output = not args.no_output
        report = {
            "report_version": "v1",
            "kind": "final_semantic_eval" if set_name == "final" else "dev_semantic_eval",
            "set": set_name,
            "count": len(ids),
            "seed": args.seed,
            "run_id": run_id,
            "created_at": _now(),
            "profile_compatibility_status": profile["compatibility_status"],
            "fingerprint": fingerprint,
            "cases_sha256": cases_sha,
            "checks_sha256": checks_sha,
            "include_output": include_output,
            "repeat": args.repeat,
            "excluded": excluded,
            "items": [_new_item(cid, r) for r in range(1, args.repeat + 1) for cid in ids],
            "sessions": [],
        }
        report_path = report_dir / f"eval-{run_id}.json"

    pending = [i for i in report["items"] if i["status"] == "not_run"]
    cap = HARD_MAX_CALLS_PER_RUN if args.max_calls is None else min(args.max_calls, HARD_MAX_CALLS_PER_RUN)
    if cap < 1:
        out("--max-calls는 1 이상이어야 합니다.")
        return 2
    to_run = pending[:cap]
    if not to_run:
        out("실행할 미실시 항목이 없습니다.")
        return 0

    out(f"의미 평가 [{set_name}] (실제 Gemini API 호출)")
    out(f"  model_id={profile['model_id']} api_version={profile['api_version']} sdk=google-genai {profile['sdk_version']} "
        f"prompt_version={PROMPT_VERSION} thinking_policy={profile['thinking_policy']}")
    if profile["compatibility_status"] != "passed":
        out(f"  주의: 호환성 {profile['compatibility_status']} 상태 — 결과는 설정 동결 전 개발용으로만 해석하세요.")
    out(f"  실행 ID={report['run_id']} 전체 {len(report['items'])}건 중 미실시 {len(pending)}건, "
        f"이번 실행 {len(to_run)}회 호출 예정 (간격 {args.delay:g}초, 재시도 0, 모델 자동 전환 없음)")
    if len(pending) > len(to_run):
        out(f"  남은 {len(pending) - len(to_run)}건은 not_run으로 남아 --resume으로 이어갈 수 있습니다.")
    if not _ask(f"실제 API를 최대 {len(to_run)}회 호출합니다. 진행하려면 y 입력: ", reader):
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
    settings = Settings(provider="gemini", auth_mode="local_only", gemini_api_key="unused-by-eval",
                        gemini_model=profile["model_id"], max_calls_per_minute=HARD_MAX_CALLS_PER_RUN,
                        max_calls_per_day=HARD_MAX_CALLS_PER_RUN)
    session = {"started_at": _now(), "attempted": 0, "stop_reason": None}
    report["sessions"].append(session)
    report_dir.mkdir(parents=True, exist_ok=True)

    def save() -> None:
        report["summary"] = summarize(report["items"], cases_by_id)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    async def _all() -> None:
        consecutive = 0
        try:
            for n, item in enumerate(to_run):
                if n > 0 and args.delay:
                    await sleep(args.delay)
                result = await _run_item(provider, cases_by_id[item["case_id"]], checks, settings, declaration,
                                         counter, include_output)
                item.update(result)
                session["attempted"] += 1
                save()  # 중간 종료에도 진행 기록 보존
                mark = "PASS" if item.get("passed") else ("FAIL" if item["status"] == "scored" else "ERROR")
                detail = (",".join(item.get("failed_checks", [])) if item["status"] == "scored"
                          else f"{item['error_code']} http={item.get('http_status')} category={item.get('failure_category')}")
                out(f"  [{n + 1}/{len(to_run)}] {item['case_id']}#{item['rep']}: {mark} {detail} "
                    f"elapsed_ms={item['elapsed_ms']} http_sends={item.get('http_sends')}")
                cat = item.get("failure_category")
                if cat == "availability":
                    consecutive += 1
                else:
                    consecutive = 0
                if item.get("error_code") == ErrorCode.RATE_LIMITED.value:
                    session["stop_reason"] = "rate_limited"
                elif cat == "setup":
                    session["stop_reason"] = "setup"
                elif consecutive >= MAX_CONSECUTIVE_AVAILABILITY_FAILURES:
                    session["stop_reason"] = "availability"
                if session["stop_reason"]:
                    out(f"  자동 중단: {session['stop_reason']} — 남은 항목은 not_run으로 남습니다.")
                    break
        finally:
            await provider.close()

    try:
        asyncio.run(_all())
    finally:
        session["ended_at"] = _now()
        save()
    s = report["summary"]
    out(f"결과: 시도 {s['attempted']}/{s['planned']}, 미실시 {s['not_run']}, 구조 통과 {s['structure_valid']}, "
        f"의미 통과율 {s['semantic_pass_rate_all_scored']}, 업무 코드 정확도 {s['business_code_accuracy']}, "
        f"성공 사례 통과율 {s['success_case_pass_rate']}")
    out(f"  기술 오류: {json.dumps(s['tech_error_by_category'])} "
        f"(기술 오류도 실패로 센 전체 정확도 {s['overall_accuracy_incl_tech_errors']})")
    types = cases_doc.get("types", {})
    for t, b in s["by_type"].items():
        out(f"  유형 {t} {types.get(t, '')}: {b['passed']}/{b['scored']} 통과 (통과율 {b['pass_rate']}, 기술 오류 {b['tech_error']})")
    for f, d in s["field_accuracy"].items():
        out(f"  필드 {f}: {d['correct']}/{d['total']} (정확도 {d['accuracy']})")
    if s["failed_checks"]:
        out(f"  실패 검사 항목: {json.dumps(s['failed_checks'], ensure_ascii=False)}")
    out(f"보고서: {report_path.relative_to(root).as_posix()}")
    if s["not_run"]:
        out(f"이어하기: .venv\\Scripts\\python -m app.evaluate --resume {report['run_id']}")
    return 0


def main() -> int:
    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
