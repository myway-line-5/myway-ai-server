# 지하철 AI 서비스 (조건 해석 서버)

사용자의 자연어 문장을 지하철 검색 조건(JSON)으로 바꿔 주는 서버입니다.
호출 방향은 **앱 → 메인 서버 → AI 서비스(이 저장소) → Gemini**입니다. 앱은 이 서버를 직접 부르지 않습니다.

- 이 저장소는 AI 담당이 관리합니다. 수정이 필요하면 직접 고치지 말고 issue로 알려 주세요.
- 기준 문서: `지하철_AI서버_상세설계서.md` v1.10, `AI서버_연동가이드.md` v1.4 (계약 규칙 v1.1, HTTP `/v1`)
- 지금 팀 연동은 **mock 모드**로 진행합니다. mock은 문장을 해석하지 않고 정해진 값만 돌려줍니다.
  Gemini 모드는 호환성 확인을 마쳤습니다(gemini-3.6-flash, 2026-11-12). 다만 Gemini 키와 호출 한도 설정이 필요하고
  무료 한도가 하루 20회라, 시연 구성은 AI 담당과 따로 정합니다. Gemini 키는 저장소에 없습니다.

## 1. 설치 (Windows, 처음 한 번)

필요한 것: Python 3.12, Windows PowerShell

```powershell
cd <내려받은 폴더>
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

## 2. 혼자 동작 확인 (인증 없음, 이 컴퓨터에서만)

```powershell
$env:AI_PROVIDER='mock'; $env:AI_AUTH_MODE='local_only'
.venv\Scripts\python -m app.main
```

다른 PowerShell 창에서:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
```

`ok`가 나오면 서버가 떠 있는 것입니다. 서버는 창에서 **Ctrl+C**로 끕니다.

## 3. 메인 서버와 연결 (내부 토큰 사용)

1. 내부 토큰(43자)은 AI 담당이 만들어 필요한 사람에게만 따로 전달합니다. 단체방·Git·issue에 올리지 않습니다.
2. AI 서버 시작: 토큰을 가림 입력으로 받습니다. 프롬프트에서 마우스 오른쪽 클릭으로 붙여넣으세요.
   ```powershell
   .\scripts\start-ai.ps1 -Provider mock
   ```
   시작 줄에 `bind_host=127.0.0.1 port=8000`이 나오면 이 컴퓨터 안에서만 열린 것입니다.
3. 메인 서버는 같은 토큰으로 호출합니다.
   ```
   POST http://127.0.0.1:8000/v1/conditions/interpret
   Content-Type: application/json; charset=utf-8
   Authorization: Bearer <내부 토큰>
   ```

주의:
- **AI 서버와 메인 서버는 서로 다른 PowerShell 창에서 실행하세요.** 메인 서버의 환경변수(`AI_SERVER_BASE_URL`, `AI_INTERPRET_TIMEOUT_SECONDS` 등)가 AI 서버 창에 있으면 AI 서버가 시작을 거부합니다. 같은 이유로 이 변수들을 Windows 시스템 환경변수에 넣지 마세요.
- 서버를 띄우는 창에 `AI_`로 시작하는 변수를 임의로 만들지 마세요. 정의되지 않은 `AI_` 변수가 있으면 서버가 시작을 거부합니다.
- `AI_BIND_HOST`를 `0.0.0.0`으로 바꾸지 마세요. 같은 와이파이의 다른 기기에서 접속할 수 있게 됩니다.
- 메인 서버가 다른 컴퓨터에 있으면 `127.0.0.1`로는 연결되지 않습니다. 주소·방화벽·암호화를 먼저 AI 담당과 정합니다.

## 4. 요청과 응답

### 요청

```json
{
  "current_conditions": null,
  "user_message": "강남역에서 잠실역까지 40분 이내"
}
```

- `current_conditions`: 최초 요청은 `null`. 수정 요청은 **마지막으로 성공한 조건 전체**를 그대로 보냅니다.
- 조건 안의 필드는 값이 null이어도 **생략하면 안 됩니다** (생략하면 422). Gson은 `serializeNulls`가 필요합니다.
- 본문은 **UTF-8**이어야 합니다. 다른 인코딩이면 정상 문장도 422가 됩니다.
- 문장 1~1000자, 역 이름 1~100자, 본문 16,384바이트 이하.
- 역 ID 같은 메인 전용 필드를 넣지 마세요 (422).

조건 객체 전체 모양:

```json
{
  "stations": {
    "origin": {"raw_name": "강남엮", "suggested_name": "강남역"},
    "destination": {"raw_name": "잠실역", "suggested_name": null}
  },
  "constraints": {"max_duration_minutes": 40, "max_transfers": 1, "max_fare_krw": null},
  "preference": {"mode": "weighted", "priority": ["duration", "transfers"],
                 "weights": {"duration": 0.8, "transfers": 0.2, "fare": 0}}
}
```

- `raw_name`은 사용자가 쓴 원문 그대로, `suggested_name`은 오타 교정 제안(없으면 null)입니다.
- 사용자가 역을 선택해 메인이 확인하면, 그 슬롯의 `raw_name`을 선택한 역 이름으로, `suggested_name`을 null로 바꿔 다음 요청에 보냅니다. 교정 제안을 사용자 선택 없이 확정하지 않습니다.

### 응답 (항상 세 필드)

```
성공      200  {"exception": false, "error_code": null, "conditions": {…전체 조건…}}
업무 오류  200  {"exception": true,  "error_code": "AMBIGUOUS_REQUEST", "conditions": null}
기술 오류  4xx/5xx {"exception": true, "error_code": "AI_UNAVAILABLE", "conditions": null}
```

- **HTTP 200이면서 `exception=false`일 때만** 현재 조건을 바꿉니다. 그 밖의 모든 경우(업무 오류, 4xx·5xx, 연결 실패, 형식이 이상한 응답)는 기존 조건을 그대로 둡니다. 실패 응답의 `conditions: null`로 조건을 지우지 마세요.
- 응답 헤더 `X-AI-Provider`는 `mock` 또는 `gemini`입니다. 실제 연동에서 기대와 다르면 반영하지 않습니다.
- `GET /health`의 `{"status":"ok"}`는 서버가 살아 있다는 뜻일 뿐, 인증이나 Gemini 연결의 증거가 아닙니다.

| 코드 | HTTP | 뜻 | 처리 제안 |
|---|---|---|---|
| `UNSUPPORTED_CONDITION` | 200 | 표현할 수 없는 조건 (계단 없이 등) | 안내 후 새 문장 |
| `UNSUPPORTED_REQUEST` | 200 | 지하철 검색과 무관한 문장 | 안내 후 새 문장 |
| `INVALID_CONDITION` | 200 | 모순·범위 오류 (0분 이내 등) | 안내 후 새 문장 |
| `AMBIGUOUS_REQUEST` | 200 | 무엇을 바꿀지 불명확 | 안내 후 새 문장 |
| `ADJUSTMENT_LIMIT_REACHED` | 200 | 이미 최대로 강화됨 | 안내 |
| `INVALID_REQUEST` | 422 | 메인이 보낸 JSON 오류 | 메인 쪽 오류로 기록 |
| `INPUT_LIMIT_EXCEEDED` | 413 / 422 | 본문 크기 / 문장 길이 초과 | 짧게 다시 입력 |
| `UNAUTHORIZED` | 401 | 내부 토큰 불일치 (앱 로그인과 무관) | 서버 설정 오류로 기록 |
| `RATE_LIMITED` | 429 | 호출 한도 초과 | 잠시 후 다시 시도 |
| `AI_TIMEOUT` | 504 | 20초 처리 마감 초과 | 잠시 후 다시 시도 |
| `AI_UNAVAILABLE` | 503 | 공급자 장애 | 잠시 후 다시 시도 |
| `AI_RESPONSE_REJECTED` | 502 | 공급자 안전 차단 | 다른 표현으로 입력 |
| `INVALID_AI_RESPONSE` | 502 | 모델 출력이 검증 실패 | 다시 시도 |
| `SERVICE_NOT_CONFIGURED` | 503 | AI 서버 설정 오류 | AI 담당에게 알림 |
| `INTERNAL_ERROR` | 500 | 분류되지 않은 오류 | AI 담당에게 알림 |

## 5. 메인·앱이 지켜 줄 것

- **자동 재시도 금지**: 앱→메인, 메인→AI 모두. 재전송하면 무료 호출 한도를 쓰고 결과가 달라질 수 있습니다.
- **대기 시간**: AI 서버는 요청 하나를 최대 20초 안에 끝냅니다. 메인의 읽기 제한이 그보다 먼저 끝나면 안 됩니다. 정확한 값은 팀이 정합니다.
- **요청 순서**: 같은 사용자의 수정 요청은 한 번에 하나씩 보내고, 늦게 도착한 이전 응답은 버립니다.
- **선호가 없을 때**: 메인이 기본 정렬을 쓰더라도 AI에 보내는 `preference`는 null로 둡니다.

## 6. 설정 (환경변수)

| 이름 | 기본값 | 설명 |
|---|---|---|
| `AI_PROVIDER` | 없음 (필수) | `mock` 또는 `gemini` |
| `AI_AUTH_MODE` | 없음 (필수) | `local_only`(혼자 확인) 또는 `bearer`(메인 연동) |
| `AI_SERVER_AUTH_TOKEN` | 없음 | bearer에서 필수. 43자. `start-ai.ps1`이 가림 입력으로 넣어 줌 |
| `AI_BIND_HOST` | `127.0.0.1` | 바꾸지 마세요 |
| `AI_PORT` | `8000` | 바꾸면 메인의 호출 주소도 같이 바꿈 |
| `AI_REQUEST_TIMEOUT_SECONDS` | `20` | 요청 하나의 전체 처리 마감 |
| `AI_MAX_CONCURRENT_CALLS` | `2` | 동시에 처리하는 AI 호출 수. 넘으면 429 |

Gemini 관련 설정(`AI_GEMINI_*`, 호출 한도)은 AI 담당만 사용합니다. `.env` 파일은 읽지 않습니다.

## 7. 문제가 생기면

issue에 다음을 적어 주세요: 실행한 명령, 받은 HTTP 상태와 `error_code`, 응답 헤더의 `X-Request-ID`.
**토큰, 키, 사용자 문장 원문은 issue에 붙이지 마세요.**

---
배포 기준: 2026-11-12 · 개발 저장소 커밋 `4bd51f5`
