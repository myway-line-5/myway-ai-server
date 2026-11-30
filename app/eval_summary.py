"""평가·호환성 보고서 → 버전 관리용 요약 (evaluation/results.md). 외부 호출 없음.

    .venv\\Scripts\\python -m app.eval_summary

evaluation/reports/eval-*.json(버전 관리 제외)과 evaluation/compat_reports/*.json을 읽어
사례별 결과 표를 만든다. 문장·모델 출력 조건·키는 넣지 않고 상태·실패 검사 이름·오류 코드만 쓴다.
실패를 성공으로 덮어쓰지 않도록 모든 시도를 실행별로 나열한다.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from .config import PROJECT_ROOT

OUT_PATH = "evaluation/results.md"


def _load(paths):
    out = []
    for p in sorted(paths):
        try:
            out.append((p.name, json.loads(p.read_text(encoding="utf-8"))))
        except (OSError, ValueError):
            continue
    return out


def _cell(item: dict) -> str:
    if item["status"] == "scored":
        return "통과" if item["passed"] else "의미 실패: " + ", ".join(item.get("failed_checks", []))
    if item["status"] == "tech_error":
        http = item.get("http_status")
        return f"기술 오류 {item.get('error_code')}" + (f" ({http})" if http else "") + f" [{item.get('failure_category')}]"
    return "미실시"


def build(root: Path = PROJECT_ROOT) -> str:
    evals = _load((root / "evaluation" / "reports").glob("eval-*.json"))
    compats = _load((root / "evaluation" / "compat_reports").glob("compat-*.json"))
    lines = [
        "# 실호출 결과 요약",
        "",
        "`python -m app.eval_summary`로 생성. 원본 보고서: `evaluation/reports/`(버전 관리 제외), `evaluation/compat_reports/`.",
        "개발용 공개 사례 결과이며 비공개 최종 의미 평가가 아니다. 문장·모델 출력·키는 넣지 않는다.",
        "",
        "## 호환성 시험",
        "",
        "| 보고서 | 판정 기준 | 결과 | 사례 |",
        "|---|---|---|---|",
    ]
    for name, r in compats:
        cases = "; ".join(
            f"{c['case_id'].split('-')[0]} {c['outcome']}"
            + (f" {c['error_code']}" if c.get("error_code") else "")
            for c in r.get("cases", []))
        lines.append(f"| {name} | {r.get('criteria_version', 'v1')} | {r.get('result')} | {cases} |")

    lines += ["", "## 개발용 의미 평가 실행", "", "| 실행 ID | 모델 | 호환성 상태 | 계획 | 시도 | 채점 | 통과 | 기술 오류 | 미실시 |",
              "|---|---|---|---|---|---|---|---|---|"]
    latest: dict[str, list[str]] = {}
    for _name, r in evals:
        s = r.get("summary", {})
        items = r.get("items", [])
        passed = sum(1 for i in items if i.get("status") == "scored" and i.get("passed"))
        tech = sum(1 for i in items if i.get("status") == "tech_error")
        model = r.get("fingerprint", {}).get("model_id")
        lines.append(f"| {r.get('run_id')} | {model} | {r.get('profile_compatibility_status')} | {s.get('planned')} | "
                     f"{s.get('attempted')} | {s.get('structure_valid')} | {passed} | {tech} | {s.get('not_run')} |")
        for i in items:
            if i["status"] != "not_run":
                latest.setdefault(i["case_id"], []).append(f"{r.get('run_id')}#{i['rep']}: {_cell(i)}")

    lines += ["", "## 사례별 시도 (실행 순서대로, 덮어쓰지 않음)", "", "| 사례 | 시도 |", "|---|---|"]
    for cid in sorted(latest):
        lines.append(f"| {cid} | " + "<br>".join(latest[cid]) + " |")
    scored_cases = {c for c, v in latest.items() if any("통과" in x or "의미 실패" in x for x in v)}
    passed_cases = {c for c, v in latest.items() if any(x.endswith(": 통과") for x in v)}
    failed_cases = {c for c, v in latest.items() if any("의미 실패" in x for x in v)}
    lines += ["", "## 집계", "",
              f"- 채점된 사례 {len(scored_cases)}개 (통과 기록이 있는 사례 {len(passed_cases)}, 의미 실패 기록이 있는 사례 {len(failed_cases)})",
              f"- 의미 실패 기록이 있는 사례: {', '.join(sorted(failed_cases)) or '없음'}",
              f"- 시도했지만 기술 오류만 있는 사례: {', '.join(sorted(set(latest) - scored_cases)) or '없음'}",
              ""]
    return "\n".join(lines)


def main(root: Path = PROJECT_ROOT) -> int:
    text = build(root)
    (root / OUT_PATH).write_text(text, encoding="utf-8")
    print(f"작성: {OUT_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
