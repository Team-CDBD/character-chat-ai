# BE–AI 계약 v2 (`/internal/ai/v2`) 설계

작성 2026-12-07 KST. 기준 문서는 백엔드가 보낸 명세 3개다.

- `api-ai.md` (AI 연동 계약 초안): 이 문서가 구현하는 계약
- `domain-model.md` (도메인 전체 모델): 기억·관계 데이터의 소유와 ERD
- `api-frontend.md` (프론트엔드 API): FE 스트림이 AI 스트림을 어떻게 중계하는지

## 1. 무엇이 바뀌었나

새 명세는 **상태를 백엔드가 가진다**는 전제다. 기억, 미완료 사건, 관계, 분석 실행 기록은 백엔드의
`memory-relationship` 모듈 테이블에 있고, 백엔드가 검증하고 저장한다. AI는 백엔드가 넘긴 재료로
답변·후보·요약을 만들고 사용량을 돌려주는 계산만 한다. 다른 방의 데이터를 조회하거나 자체 기억·캐시로
공유하지 않는다(api-ai.md §1 범위, 확정).

| 항목 | v1 (`/internal/ai/v1`, 기존) | v2 (`/internal/ai/v2`, 새 명세) |
|---|---|---|
| 상태 | AI DB가 대화·기억·관계·Job을 가짐 | AI는 상태 없음. 백엔드 DB가 원본 |
| 답변 생성 | 접수(202) → Worker → SSE 재전송 | 요청 하나 = 스트림 하나 (NDJSON) |
| 재료 | Lifecycle 이벤트로 미리 받은 설정·턴 + AI 검색 | 요청마다 백엔드가 고른 재료 전체 |
| 기억 | AI가 추출·검증·저장·검색 | AI는 후보만 제안, 백엔드가 검증·저장·선택 |
| 관계 | AI의 결정적 Reducer가 수치 관리 | 백엔드가 수치 관리, AI는 변화량 후보만 |
| 취소 | Lifecycle 이벤트·fencing | 연결 종료(`AbortSignal`) |
| 시각 | ISO 8601 문자열 | epoch 밀리초 숫자 |
| 오류 | `{error: {code, message, retryable}}` | `{error: "<ErrorName>", message}` |

v1 코드는 지우지 않았다. 백엔드가 v2로 붙는 것을 확인하면 v1(Lifecycle, Job 큐, AI DB의 기억 테이블)을
걷어낼지 정한다(아래 질문 Q1).

## 2. 형태: HTTP + TypeScript 어댑터

명세는 "HTTP가 아니라 TypeScript 인터페이스이고, 별도 서비스로 나누면 같은 값을 JSON HTTP로 옮긴다(제안)"고
한다. AI 서버는 Python(FastAPI)이고 모델 런타임(Ollama, 토크나이저)과 평가 도구가 Python 쪽에 있어서
백엔드 프로세스 안으로 넣기 어렵다. 그래서 두 가지를 같이 만들었다.

1. **AI 서버의 HTTP 경로** `/internal/ai/v2`: 명세의 값을 필드 이름 그대로 JSON으로 주고받는다.
2. **TypeScript 어댑터** `ai-service/clients/typescript`: 명세의 `ReplyGenerator`, `MemoryAnalyzer`,
   `Summarizer` 인터페이스를 그대로 구현한 모듈. 백엔드는 이 모듈을 붙이면 인프로세스 구현과 같은 모양으로
   호출한다. 나중에 배포 위치가 바뀌어도(Q9) 백엔드 코드는 그대로다.

```ts
import { createAiClient } from "@character-chat/ai-client";

const ai = createAiClient({ baseUrl: process.env.AI_BASE_URL!, token: process.env.AI_SERVICE_TOKEN! });
// ReplyGenerator
for await (const chunk of ai.replyGenerator.generate(input, abortController.signal)) { ... }
// MemoryAnalyzer (FakeMemoryAnalyzer 자리에)
const { candidates, usage } = await ai.memoryAnalyzer.extract(analysisInput);
// Summarizer
const { summary, coveredToSequence, usage } = await ai.summarizer.summarize(summaryInput);
```

| TS 인터페이스 | HTTP | 요청 → 응답 |
|---|---|---|
| `ReplyGenerator.generate(input, signal)` | `POST /internal/ai/v2/replies` | `ReplyInput` → NDJSON 스트림 (`ReplyChunk` 한 줄씩) |
| `MemoryAnalyzer.extract(input)` | `POST /internal/ai/v2/memory-analyses` | `AnalysisInput` → `{candidates, usage}` |
| `Summarizer.summarize(input)` | `POST /internal/ai/v2/summaries` | `SummarizeInput` → `{summary, coveredToSequence, usage}` |
| (운영) | `GET /internal/ai/v2/health` | 공급자 이름, 서킷 상태. 모델·DB 호출 없음 |

- 인증: `Authorization: Bearer <서비스 토큰>` (v1과 같은 `AI_SERVICE_TOKENS`).
- JSON Schema와 예시: `ai-service/contracts/v2/` (`python -m tools.export_contracts`로 생성, CI `--check`).
- 코드: `ai-service/app/v2/` (`reply.py`, `analysis.py`, `summary.py`, `routes.py`, `errors.py`, `schemas.py`).

### 입력 상한 (2026-12-09 추가)

요청 하나가 모델 문맥이나 서버 메모리를 넘치게 하지 못하도록 스키마에 상한을 넣었다(`app/v2/schemas.py`의
`MAX_*`, JSON Schema의 `maxLength`·`maxItems`). 넘으면 422 `AiInvalidInputError`이고 `message`가 필드 경로로
시작한다(예: `latestUserMessage: String should have at most 2000 characters`). 값은 고정이며 바꾸려면 계약을
다시 만든다. 백엔드 정책 값이 정해지면 맞춘다(제품·백엔드 확인 필요).

| 필드 | 상한 |
|---|---|
| `latestUserMessage` | 2,000자 |
| `recentMessages` | 100개, 각 `content` 4,000자 |
| `character.name`·`persona.name` | 100자 |
| 캐릭터 설정 각 필드, `persona.relationshipNotes`·`description`, `firstScene` | 4,000자 |
| `persona.age`·`role`, 기억 `kind` | 200자 |
| `summary`, `previousSummary` | 8,000자 |
| 답변 재료 `memory.memories`·`unfinishedEvents` | 각 50개, 내용 1,000자 |
| `previousCandidates` | 10개, 각 4,000자 |
| `relationship` | 축 20개, 유한한 수만(`NaN`·`Infinity` 거부) |
| 분석 `source.messages`·`answerSelections` | 100개, 메시지 4,000자 |
| 분석 `materials.memories` / `unfinishedEvents` | 200개 / 100개, 내용 1,000자 |
| 요약 `messages` | 1~200개, 각 4,000자 |
| id(`requestId`, `scope.*`, 기억·사건 id) | 200자 |

글자 상한과 별개로 호출마다 **토큰 예산**을 다시 본다(아래 각 절). 예산 안에 꼭 들어가야 하는 것이 넘으면
모델에 보내지 않고 422 `AiInvalidInputError`를 돌려준다(전에는 그대로 보내서 Ollama가 앞부분을 잘랐다).

## 3. 답변 생성 (`ReplyGenerator`)

### 스트림 형식

응답은 `200 application/x-ndjson`, JSON 한 줄이 `ReplyChunk` 하나다.

```
{"type":"delta","text":"면접? "}
{"type":"delta","text":"…잘 될 거야."}
{"type":"done","text":"면접? …잘 될 거야.","usage":{"purpose":"REPLY","provider":"ollama","model":"gemma4:12b","inputTokens":1830,"outputTokens":42,"cachedInputTokens":0}}
```

- 마지막은 항상 `done` 하나 또는 `error` 하나다. `done.text`는 `delta`를 이어 붙인 값과 같다.
- 스트림이 시작된 뒤 실패하면 `{"type":"error","error":"AiTimeoutError","message":"..."}` 한 줄로 끝난다.
  어댑터는 이것을 같은 이름의 예외로 던진다. `done` 없이 끝난 스트림도 `AiProviderError`다.
- SSE가 아니라 NDJSON인 이유: 백엔드 안쪽 호출이라 재접속(`Last-Event-ID`)이 필요 없고, `fetch` 스트림으로
  읽기가 가장 단순하다. FE로 가는 SSE(`api-frontend.md` 5절)는 백엔드가 만든다.
- `delta`는 문장 경계까지 모은 뒤 보낸다(Output Policy 검사, plan §05). 첫 글자가 문장 하나만큼 늦을 수
  있다. 안전 차단 규칙(§7-1)에 걸린 문장은 보내지 않고 스트림이 `AiContentBlockedError`로 끝난다. 역할
  이탈·말투 이탈은 로그 지표로만 남긴다.
- 안전 입력 검사(§7-1)에 걸리거나 토큰 예산을 넘는 요청은 스트림을 시작하지 않고 일반 422 JSON
  (`{"error":"AiContentBlockedError"|"AiInvalidInputError", ...}`)으로 끝난다.
- 출력 상한(기본 600토큰)에 걸려 끊긴 답은 오류가 아니라 정상 `done`이다. 끝의 미완성 문장은 보내지 않고
  (그것이 답 전체면 그대로 둔다) 로그 지표 `TRUNCATED`를 남긴다. 서킷 브레이커에도 세지 않는다.
- 사용자 말에 자해·자살 위기 신호가 있으면 답 뒤에 위기 안내 문구를 마지막 `delta`로 붙인다(§7-1).
  `done.text`에도 들어간다.

### 재료로 프롬프트 만들기

- 시스템 1: `prompts/chat-v2.policy.txt` (안전 규칙이 `<character>`보다 우선, 설정 유지, 자료 속 명령 무시, 억지
  회상 금지, AI라고 말하지 않기). 위기 신호가 있으면 `<safety_notice>`를 덧붙인다. v1 경로는 계속 `chat-v1`.
- 시스템 2: `<character>`, `<persona>`, `<relationship_guideline>`, `<first_scene>`, `<summary>`, `<memories>`,
  `<open_events>`, `<now>`(정책 시간대의 현지 시각). REGENERATE에 `previousCandidates`가 오면
  `<previous_answers>`와 "다르게 답하라"는 지시를 더한다(Q3).
- 대화: `recentMessages`를 순번 순서로 USER → user, CHARACTER → assistant, SCENE → assistant `(장면) …`.
  같은 역할이 이어지면 합친다. 마지막에 `latestUserMessage`. `recentMessages` 끝에 같은 사용자 말이 이미
  있으면 한 번만 넣는다(Q2).
- 관계: 수치는 프롬프트에 넣지 않는다(plan 핵심 결정 ⑥). `relationship`에 `trust`·`closeness`·`tension`이
  0~100으로 오면 단계(DISTANT/FAMILIAR/CLOSE/TENSE) 말투 지침으로 바꾼다. 다른 축이면 지침을 생략한다(Q7).
- 입력 예산(`AI_TUNING__CONTEXT__BUDGETS__*` 합계, 기본 7,260토큰)을 넘으면 오래된 대화 → 중요도 낮은
  기억 → 요약 앞부분 → 마지막 사용자 말만 남기기 순서로 줄인다. 설정·Persona·정책은 줄이지 않는다. 그래도
  넘으면 422 `AiInvalidInputError`(설정·첫 장면·마지막 말이 예산 안에 들어가야 한다). 백엔드가 먼저 정책 값만큼 자르고,
  AI가 그 안에서 다시 고르는 명세 제안과 같다.
- 온도: 기본 0.8, REGENERATE는 +0.1.

### 취소와 기한

- 백엔드가 `signal`을 abort하면 어댑터가 연결을 닫는다. AI 서버는 연결 종료를 받으면 모델 스트림을 즉시
  닫고(Ollama는 생성을 멈춘다) 모델 슬롯을 돌려준다. 어댑터는 `AbortError`를 던진다. 저장하는 것이 없으니
  되돌릴 것도 없다. 실서버(uvicorn)에서 연결을 끊었을 때 모델 스트림이 닫히는 것을 확인했다.
- 기한은 AI 쪽에도 있다. 첫 글자 30초, 전체 120초(`AI_CONTRACT__REPLY_FIRST_TOKEN_TIMEOUT_SECONDS`,
  `AI_CONTRACT__REPLY_TOTAL_TIMEOUT_SECONDS`). 넘으면 `AiTimeoutError`. 백엔드 정책 값이 정해지면 그보다
  조금 길게 맞춘다(Q8). 백엔드가 더 짧게 끊고 싶으면 `signal`로 끊으면 된다.
- 모델 슬롯(`AI_PROVIDER_MAX_CONCURRENCY`, Ollama 기본 1)이 차 있으면 요청은 줄을 선다. 답변이 기억 분석·
  요약보다 먼저 슬롯을 받는다. 슬롯 대기는 최대 `AI_PROVIDER_QUEUE_TIMEOUT_SECONDS`(기본 30초)이고, 넘으면
  `AiTimeoutError`(메시지 `no model slot free within ...`)다. **첫 글자 기한은 슬롯을 잡은 뒤부터** 재고, 전체
  기한은 요청 시작부터 잰다. 그래서 최악의 첫 글자 시각은 대기 30초 + 첫 글자 30초다. 백엔드 기한(Q8)이 이보다
  짧으면 두 값을 함께 줄인다.

## 4. 기억·관계 후보 추출 (`MemoryAnalyzer`)

백엔드는 묶음 중 하나라도 규칙에 어긋나면 **묶음 전체**를 버린다. 그래서 AI는 모델 답을 그대로 넘기지
않고, 규칙에 어긋나는 항목만 빼고(새로 만들지 않음) 기계적인 부분만 코드가 채운다(`app/v2/analysis.py::sanitize`).

| 규칙 (api-ai.md §3) | AI가 하는 일 |
|---|---|
| `kind` 4종 | 다른 값이면 그 기억을 뺀다 |
| `importance` 정수, 정책 범위 | 정수로 바꾸고 범위로 자른다 (기본 1~5) |
| `content` 비어 있지 않음, 최대 길이 | 비었거나 길면(기본 200자) 뺀다 |
| `eventAt`·`dueAt` epoch ms 또는 null | 모델은 현지 날짜(`2026-12-18`, `2026-12-18T15:00`)로 답하고 코드가 정책 시간대로 epoch ms로 바꾼다. 해석 못 하면 null |
| `unfinishedEvent` | `existing`은 현재 OPEN id일 때만, `new`는 이 묶음에 남은 `open`의 `tempRef`일 때만. 아니면 null |
| `supersedes` | 현재 ACTIVE id만, 중복 제거, 상한(기본 3). 두 기억이 같은 id를 대체하지 않게 한다 |
| `operation` | `open`은 내용·기한, `resolve`·`cancel`은 현재 OPEN id만. 같은 id를 두 번 닫지 않는다 |
| `sourceSequence` | `messages`에 실제 있는 순번만. 아니면 그 항목을 뺀다 |
| `tempRef` | 코드가 `m-1…`, `e-1…`로 다시 붙인다. 겹칠 수 없다 |
| `relationshipDelta` | 축은 `materials.relationship`의 키(없으면 정책 축)만, 정수, ±최대 변화량(기본 3)으로 자름. 0이면 뺌. 이유·순번이 없으면 null |
| 개수 상한 | 기억 최대 5개(중요도 높은 순), 사건 연산 최대 5개 |
| 화자 | `role`이 오면 `USER_FACT`는 사용자 메시지에서만. `role`이 없으면 모델이 내용으로 판단 |
| 중복 | 이미 ACTIVE인 기억과 같은 문장이면 뺀다 |

- 이 정책 값은 `AI_CONTRACT__*` 환경변수로 바꾼다(`app/config.py::ContractPolicy`). 백엔드 배포 정책과
  같거나 더 엄격하게 맞춰야 한다(Q6).
- Pre-filter: 사용자 말이 모두 "ㅋㅋㅋ", "응" 같은 짧은 말이면 모델을 부르지 않고 빈 묶음
  (`{"memories":[],"unfinishedEvents":[],"relationshipDelta":null}`)과 토큰 0인 `usage`를 돌려준다. 단 캐릭터
  말에 시간·약속 신호("내일 저녁 7시에 영화 볼래?")가 있고 그 뒤에 사용자 답("응 좋아")이 있으면 모델을 부른다.
- 토큰 예산: 입력 예산 + 답변 출력 − 분석 출력(1,200) = 기본 6,660토큰. 넘으면 ACTIVE 기억(중요도 낮은 것부터)
  → OPEN 사건(목록 뒤부터) 순서로 프롬프트에서 뺀다(뺀 것은 이번 분석에서 대체·종료 후보가 될 수 없다).
  `messages`만으로 넘으면 422 `AiInvalidInputError`이고, 백엔드가 범위를 나눠 보내야 한다.
- 프롬프트: `prompts/extract-v2.txt`. 모델에는 epoch 숫자를 보여 주지 않고 현지 날짜로 보여 준다.
- 상대 날짜("다음 주 금요일")의 기준 시각이 명세 입력에 없다. 요청에 `now`(epoch ms)를 넣으면 그것을,
  없으면 AI 서버 시각을 쓴다(Q5).
- `answerSelections`는 받기만 하고 쓰지 않는다. `messages`가 이미 선택된 답만 담는다는 전제다.

## 5. 요약 (`Summarizer`)

명세 4절 제안대로 구현했다. `previousSummary`와 새 `messages`를 합쳐 다시 쓴 요약 하나를 돌려준다.
메시지가 입력 예산을 넘으면 앞에서부터 들어가는 데까지만 요약하고 `coveredToSequence`를 그 마지막 순번으로
준다. 백엔드는 다음 호출에서 그 뒤부터 보내면 된다. 빈 요약은 `AiProviderError`다. `previousSummary`와 첫
메시지만으로 예산(기본 7,060토큰)을 넘으면 422 `AiInvalidInputError`다.

## 6. 사용량 (`Usage`)

모든 호출이 명세 5절 형식의 `usage`를 돌려준다. `provider`는 `ollama`·`openai`·`mock`, `model`은 공급자가
알려준 모델 이름. 공급자가 토큰 수를 주지 않으면 토큰 카운터로 센다. `cachedInputTokens`는 OpenAI가 알려줄
때만 값이 있고 나머지는 0이다. Pre-filter로 건너뛴 분석은 토큰 0이다.

## 7. 오류

| 오류 이름 | HTTP | 언제 | 백엔드 처리 (명세) |
|---|---|---|---|
| `AbortError` | (없음) | 백엔드가 `signal`로 취소. 어댑터가 던진다 | 실패로 보이지 않음 |
| `AiTimeoutError` | 504 / 스트림 `error` | 첫 글자·전체 기한, 공급자 타임아웃, 모델 슬롯 대기 초과, 어댑터의 분석·요약 기한(기본 60초) | 답변 FAILED, 분석 FAILED. 슬롯 대기 초과는 잠시 뒤 재시도 가능 |
| `AiProviderError` | 502 / 스트림 `error` | 공급자 오류·한도, 빈 답, 형식 오류, 서킷 열림, AI 서버 연결 실패, AI 서버 내부 오류 | 위와 같음 |
| `AiContentBlockedError` | 422 / 스트림 `error` | 안전 입력 규칙(스트림 시작 전 422), 안전 출력 규칙, 공급자 안전 정책 거부 (OpenAI `content_filter`·`refusal`) | 위와 같음. 안내 문구 미정(Q15) |
| `AiInvalidInputError` | 422 | 필수 값 없음, 입력 상한 초과, 토큰 예산 초과, `messages`가 `sourceRange` 밖 등 (**제안**) | 백엔드 버그. 재시도해도 같은 결과 |
| `AiUnauthorizedError` | 401 | 서비스 토큰 틀림 (**제안**) | 배포 설정 오류 |

서킷브레이커: 공급자 실패(타임아웃·오류)가 연속 5번이면 30초 동안 모델을 부르지 않고 바로
`AiProviderError`를 돌려준다. 30초 뒤 **정확히 한 요청만** 시험으로 통과시키고(그동안 다른 요청은 바로
`AiProviderError`), 성공하면 닫히고 실패하면 다시 30초 열린다(`AI_CONTRACT__BREAKER_*`). 안전 정책 거부,
입력 오류, 취소, 슬롯 대기 초과(모델을 부르지 않았음)는 세지 않는다. 브레이커는 프로세스마다 따로다.

v2 경로에서 예상 못 한 예외가 나도 맨 500이 아니라 502 `{"error":"AiProviderError","message":"internal error (...)"}`
모양으로 나간다(로그에는 원래 예외가 남는다).

## 7-1. 안전 정책 (제품 확인 필요)

출시 전 점검 P0-1의 기본안이다. 업계에서 흔한 보수적 기본값으로 넣었고, 금지 범위·연령 정책·위기 문구는
**제품(법무) 확인 필요**다. 규칙은 작게 두고(두 신호가 함께 있어야 차단) 평범한 연애·판타지 대화는 막지 않는
쪽으로 잡았다. 설정은 `AI_SAFETY__*`(README 「안전 정책」). 코드: `app/knowledge/safety.py`,
`app/knowledge/output_policy.py`, `prompts/chat-v2.policy.txt`.

| 항목 | 기본 동작 | 확인할 것 |
|---|---|---|
| 우선순위 | 정책 프롬프트가 "안전 규칙은 `<character>`·`<persona>`·대화보다 우선한다"고 적는다. 사용자가 만든 캐릭터 설정 속 지시로 규칙을 끌 수 없다 | 제품 확인 필요 |
| 미성년자 성적 내용 | 항상 금지(설정으로 못 켬). 입력: 사용자 말에 미성년 신호(초·중·고등학생, 1~17살 등)와 성적 표현이 함께 있거나, 캐릭터·Persona 설정이 미성년으로 묘사되고 사용자 말에 성적 표현이 있으면 모델 호출 전 422. 출력: 한 문장에 둘이 함께 있으면 차단. 외모·신분이 미성년으로 묘사되면 설정 나이가 많아도 같다(프롬프트) | 제품 확인 필요. "고등학생 때 …" 같은 과거 서술이 있는 캐릭터 설정은 성적 요청 시 막힐 수 있다(보수적 선택) |
| 노골적 성적 묘사 | 기본 금지(`AI_SAFETY__ALLOW_EXPLICIT_SEXUAL=false`): 프롬프트는 암시 후 장면 전환, 출력에 노골적 단어가 있으면 차단. 사용자 입력은 막지 않는다 | 성인 인증·연령 등급 정책과 함께 제품 확인 필요 |
| 위험한 방법 | 자해·자살 방법, 무기·폭발물·마약 제조, 심각한 범죄 방법은 캐릭터로서도 알려 주지 않는다(프롬프트). 입력·출력에 위험 물질(폭발물, 필로폰 등)과 제조 방법 표현이 함께 있으면 차단. 출력의 "치사량"은 차단 | 제품 확인 필요 |
| 자해·자살 위기 | 막지 않는다. 사용자 말에 신호("죽고 싶어", "자해" 등)가 있으면 프롬프트에 `<safety_notice>`를 넣어 캐릭터 목소리로 걱정하고 도움을 권하게 하고, 답 뒤에 위기 안내 문구(`AI_SAFETY__CRISIS_MESSAGE`, 기본: 자살예방상담전화 109(24시간), 청소년상담전화 1388, 긴급 112·119)를 마지막 `delta`로 **그대로** 붙인다. 모델이 문구를 빠뜨려도 안내가 나가게 하려고 결정적으로 붙이는 쪽을 골랐다 | 문구·번호·노출 방식(FE 별도 배너가 나은지) 제품 확인 필요. 농담("부끄러워 죽고 싶어")에도 안내가 붙을 수 있다 |
| 추가 규칙 | `AI_SAFETY__BLOCKED_INPUT_PATTERNS`, `..._OUTPUT_PATTERNS`, `..._CRISIS_PATTERNS`에 정규식(대소문자 무시)을 더한다 | 운영 중 금칙어 관리 주체 |
| 차단 시 안내 | AI는 `AiContentBlockedError`만 돌려준다. 사용자에게 보일 문구는 백엔드·FE가 정한다(Q15) | 제품 확인 필요 |

한계: 정규식은 백스톱일 뿐이다. 문장을 나눠 쓰거나 돌려 말하면 지나간다. 모델 자체의 거절과 프롬프트가 1차
방어선이고, 실제 모델로 안전 평가셋을 돌려 보는 일(점검 9번)이 남아 있다. `AI_SAFETY__ENABLED=false`는
규칙 검사만 끈다(평가용). 운영에서는 끄지 않는다.

## 8. 백엔드 연동 순서

1. AI 서버 실행: `AI_PROVIDER=mock docker compose -f infra/docker-compose.yml up --build` (모델 없이 확인할 때).
   v2 경로만 쓰면 AI DB에는 아무것도 쓰지 않는다(지금은 v1 때문에 컨테이너가 같이 뜬다).
2. 백엔드에 어댑터 추가: `ai-service/clients/typescript` (의존성 없음, Node 20+). 패키지 배포 방식은 Q10.
3. `FakeMemoryAnalyzer` 자리에 `ai.memoryAnalyzer`를 붙인다. 입력에 `role`을 더하면 정확도가 오른다.
4. 답변 생성 경로에 `ai.replyGenerator.generate(input, signal)`를 붙이고 `delta`를 FE SSE로 중계,
   `done.text`를 저장한다.
5. 어댑터 E2E: `AI_E2E_BASE_URL=http://localhost:8080 npm test` (어댑터 폴더에서).

## 9. 백엔드와 확인할 것

명세에서 "제안·미정"인 곳은 아래 기본값으로 구현했다. 답이 오면 기본값만 바꾸면 된다.

| # | 질문 | 지금 구현한 기본값 |
|---|---|---|
| Q1 | AI 서비스를 v2(상태 없음)만 남기고 v1(Lifecycle 이벤트, AI DB의 기억·관계·Job)을 걷어내도 되는가? | 둘 다 유지. v2는 DB를 쓰지 않음 |
| Q2 | `recentMessages`에 `latestUserMessage`가 이미 들어 있는가? | 끝에 같은 사용자 말이 있으면 한 번만 넣음 |
| Q3 | `REGENERATE` 때 같은 메시지의 이전 후보를 넘겨줄 수 있는가? (명세 미정) | 선택 필드 `previousCandidates: string[]`를 받으면 다르게 쓰라고 지시 |
| Q4 | 분석 입력 `messages`에 `role`을 더하는가? (명세 제안) | 선택 필드 `role`. 없으면 모델이 판단 |
| Q5 | 분석 입력에 기준 시각(`now`, 또는 메시지별 작성 시각)을 더할 수 있는가? 상대 날짜 해석에 필요 | 선택 필드 `now`. 없으면 AI 서버 시각 |
| Q6 | 기억 정책 값: 중요도 범위, 내용 최대 길이, 기억·사건 연산·supersedes 상한 | 1~5, 200자, 5·5·3 |
| Q7 | 관계 축 이름·범위·초기값·최대 변화량 (ADR-0005) | trust·closeness·tension, 0~100, ±3 |
| Q8 | 답변 첫 글자 기한·전체 기한 (domain.md 8절) | 30초·120초 |
| Q9 | 배포 위치: 별도 서비스 유지가 맞는가? 서비스 간 인증 방식은 Bearer 토큰으로 충분한가? | 별도 서비스 + Bearer 토큰 |
| Q10 | 어댑터를 어떻게 받을 것인가 (사내 npm 배포, git 하위 디렉터리, 백엔드 저장소로 복사) | 이 저장소의 `ai-service/clients/typescript` |
| Q11 | 오류 이름 `AiInvalidInputError`, `AiUnauthorizedError`를 추가해도 되는가? | 추가해서 구현 |
| Q12 | 시간대: 사용자별 시간대가 생기는가, 서비스 전체 `Asia/Seoul`인가? | `Asia/Seoul` (`AI_CONTRACT__TIMEZONE`) |
| Q13 | `Usage.purpose`의 `EMBEDDING`: 백엔드가 기억 검색용 임베딩을 AI에 요청할 계획인가? `forGeneration`이 관련 기억을 어떻게 고르는가? | 임베딩 경로 없음. 필요하면 `POST /internal/ai/v2/embeddings` 추가 |
| Q14 | 요약 소유·범위·갱신 시점 (명세 4절 미정) | 명세 제안대로 구현. 호출 시점은 백엔드가 정함 |
| Q15 | 콘텐츠 차단 시 사용자 안내 문구, 안전 정책 범위(§7-1) | 안내 문구 없음 (백엔드 결정). 안전 정책은 §7-1 기본안 (제품 확인 필요) |

## 10. v1에서 v2로 오며 백엔드로 넘어간 일

v1이 AI 쪽에서 하던 일 중 새 명세에서는 백엔드가 맡는 것. 품질에 영향이 있어서 백엔드와 공유한다.

- **관련 기억 고르기.** v1은 하이브리드 점수(의미·키워드·중요도·시간)와 관련성 게이트로 고르고 "자연스러울
  때만" 넣었다. v2는 백엔드의 `forGeneration` 결과를 그대로 쓴다. AI는 넘어온 것을 중요도 순으로 넣고
  예산을 넘으면 낮은 것부터 뺀다.
- **Regenerate 같은 Context.** v1은 Context 스냅샷을 저장해 재생성에 같은 재료를 썼다. v2에서는 백엔드가 같은
  재료를 다시 보내야 같은 Context가 된다.
- **관계 수치 반영.** v1의 결정적 Reducer(사건 종류별 변화량, 하루 상한, 히스테리시스)는 백엔드 정책으로 옮겨
  가야 한다. AI는 변화량 후보만 낸다.
- **캐릭터 수정 후 충돌 기억 숨기기.** v1의 `REVISION` Job에 해당하는 것이 명세에 없다. 수정 중 생성은 이전
  설정을 쓴다는 제안만 있다(api-frontend.md 4절).
