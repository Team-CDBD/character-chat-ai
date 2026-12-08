# 출시 전 AI 서버 점검 (2026-12-09 KST)

기준: PR #12 브랜치(`claude/project-thread-msbb6o`, `f47a543`) = main + 계약 v2. 점검 범위는 `ai-service` 전체(v2 경로 중심), TS 어댑터, Docker·CI, 문서.

검증: Python 154 통과(실DB 포함), ruff·`export_contracts --check` 통과, TS 어댑터 7 통과 + 3 건너뜀(E2E). 아래 "재현"은 샌드박스에서 직접 돌려 본 것이고, 나머지는 코드 읽기로 판단했다.

## P0 — 출시 전에 반드시

### 1. 안전 정책이 비어 있다 (제품·법무 결정 필요)
- `prompts/chat-v1.policy.txt`에는 캐릭터 유지 규칙만 있고 성적 콘텐츠, 미성년자, 자해·자살, 불법 행위에 대한 규칙이 없다.
- `app/knowledge/output_policy.py`의 차단 규칙은 0개다(`ROLE_BREAK`, 말투는 로그 플래그만).
- 기본 공급자 Ollama(Gemma)에는 콘텐츠 필터가 없어서 `AiContentBlockedError`는 OpenAI를 쓸 때만 나온다. 입력(사용자 말) 검사도 없다.
- 캐릭터 설정은 사용자가 만든 글인데 시스템 메시지에 "최우선 규칙"으로 들어간다. 캐릭터 설정 안에 지시문을 넣어 정책을 우회할 수 있다.
- 필요한 결정: 금지 범위, 연령 정책, 위기 대응 문구(Q15). 그 뒤 정책 프롬프트 + 입력·출력 차단 규칙 + 안전 평가셋을 넣는다.

### 2. 동시 사용자 2명부터 답변이 타임아웃난다 (재현)
- Ollama 기본값 `provider_max_concurrency=1`이고, API 프로세스 하나의 세마포어를 답변·기억 분석·요약이 같이 쓴다.
- 세마포어 대기 시간이 답변 첫 글자 기한(30초)에 포함된다. mock 공급자, 동시성 1, 동시 요청 6개 → 5개가 `AiTimeoutError`.
- 이 대기 타임아웃이 서킷 브레이커 실패로 집계된다. 5번 쌓이면 30초 동안 모든 요청이 즉시 `AiProviderError`로 끝난다.
- 기억 분석·요약(`complete_json`)은 대기 상한이 없어서, 대기가 길어지면 BE 쪽 60초 타임아웃에 걸린다.
- 조치안: 대기 시간과 모델 시간을 나누고 대기 초과는 브레이커에서 빼기, 답변을 분석·요약보다 먼저 처리(우선순위 또는 별도 슬롯), Ollama `OLLAMA_NUM_PARALLEL`과 함께 `AI_PROVIDER_MAX_CONCURRENCY`를 실측해 정하기.

### 3. 운영에서 개발용 토큰으로 뜰 수 있었다 → 이번에 수정
- `AI_SERVICE_TOKENS`를 안 넣으면 저장소에 적힌 `local-dev-token`으로 인증이 열렸고, `AI_ENV` 값은 어디서도 쓰이지 않았다.
- 수정: `AI_ENV`가 `local`/`test`가 아니면 토큰이 비었거나 `local-dev-token`이거나 24자 미만일 때 시작을 거부한다(`app/config.py`). `.env.example`에 `AI_ENV` 추가.
- 배포 시 `AI_ENV=prod`를 꼭 넣어야 이 검사가 켜진다.

### 4. 입력 크기 상한이 없다
- v2 스키마(`app/v2/schemas.py`)에 글자 수·개수 상한이 없다. 요청 본문 크기 제한도 없다.
- 답변: 줄여도 예산(입력 7,260토큰)을 넘으면 경고 로그만 남기고 그대로 모델에 보낸다. Ollama `num_ctx 8192`를 넘으면 앞부분이 잘리거나 실패한다.
- 기억 분석: 예산 검사 자체가 없다.
- 요약: 첫 메시지 하나가 예산보다 커도 넣고, `previousSummary` 길이는 확인하지 않는다.
- 조치안: 스키마에 `max_length`/`max_items`(예: `latestUserMessage` 2,000자, 메시지 수 상한), 고정 계층만으로 예산을 넘으면 `AiInvalidInputError`, 분석·요약에도 예산 검사.

## P1 — 베타 전에 권장

### 5. 답변이 길면 글자를 흘린 뒤 실패한다
- Ollama `done_reason="length"`, OpenAI `finish_reason="length"`를 오류로 본다(`app/providers/ollama.py::_check_terminal`, `openai.py`). 답변 스트림에서는 사용자가 이미 글자를 받은 뒤 `error` 줄이 오고, 브레이커 실패로도 집계된다. 출력 상한은 600토큰.
- 조치안: 답변에서는 `length`를 정상 종료로 받고 마지막 문장 경계에서 자르기(분석·요약 JSON은 지금처럼 오류).

### 6. 캐릭터가 제안하고 사용자가 "응"으로 받은 약속을 놓친다 (재현)
- `app/v2/analysis.py::needs_model`은 role이 있으면 USER 줄만 본다. "내일 저녁 7시에 같이 영화 보러 갈래?"(캐릭터) + "응 좋아"(사용자) → 모델을 부르지 않는다.
- 조치안: CHARACTER 줄에 시간·약속 신호가 있고 사용자가 동의한 경우도 모델 호출.

### 7. PR #12 미머지, 백엔드 답변 대기
- PR #12는 충돌 없이 머지 가능 상태. 출시 전에 꼭 필요한 답: Q2(최근 메시지 중복), Q6·Q7(정책 값·관계 축), Q8(기한), Q9(인증 방식), Q10(어댑터 배포 방법). Q1(v1 제거 여부)에 따라 8번이 정해진다.

### 8. v2만 쓰면 남는 공개 면
- v1 경로와 워커가 같이 켜진다. v2만 쓰기로 하면 v1 라우트를 끄는 설정이 필요하다.
- FastAPI `/docs`, `/openapi.json`이 인증 없이 열려 있다. 운영에서는 끄기 권장.
- `GET /internal/ai/v2/health`는 인증 없이 공급자 이름·브레이커 상태를 보여 준다(내부망이면 문제 작음).

### 9. 테스트·검증 공백
- 실제 모델(Gemma)로 `extract-v2`·`summary-v2` 정확도, 답변 품질을 본 적이 없다.
- 부하 테스트(동시 사용자 N명, 첫 글자 지연) 없음 → 2번 조치 후 필요.
- 실제 BE와의 E2E 없음(BE `FakeMemoryAnalyzer` 교체 후).
- 안전 평가셋 없음(1번).

## P2 — 여유 있을 때

- 서킷 브레이커 half-open이 "한 번만 통과"라고 적혀 있지만 실제로는 그동안 들어온 모든 요청을 통과시킨다(`app/v2/errors.py`). 또 프로세스마다 따로라서 uvicorn 워커를 늘리면 기준이 흐려진다.
- 모델이 관계 변화량에 `NaN`을 주면 `round()`가 `ValueError`를 내서 계약 오류 대신 500이 난다(재현). v2 경로에 예상 못 한 예외용 핸들러를 두면 항상 `{error, message}` 모양으로 나간다.
- Docker: root로 실행, `ollama/ollama:latest` 버전 고정 없음, api 컨테이너 healthcheck 없음.
- 배포 문서: 운영 환경변수 목록(`AI_ENV`, 토큰, 공급자, 시간대, 슬롯), 장애 대응(브레이커 열림, Ollama 다운) 런북이 없다.

## 이번에 같이 고친 것 (TS 어댑터)
- 스트림에 JSON이 아닌 줄이 오면 `SyntaxError` 대신 `AiProviderError`를 던진다. 테스트 추가.
- `AbortSignal.any`를 쓰므로 `engines`를 `node >=20.3`으로 올렸다.

## 조치 현황 (후속 작업, 커밋 전)

| 항목 | 조치 | 남은 것 |
|---|---|---|
| P0-1 안전 정책 | `prompts/chat-v2.policy.txt`(안전 규칙이 `<character>`보다 우선, v2 답변만 사용), `AI_SAFETY__*` 설정, 입력 규칙(미성년자+성적 표현, 위험 물질+제조 방법 → 스트림 전 422 `AiContentBlockedError`), 출력 차단 규칙(`ChunkPolicy` 실제 차단), 자해·자살 신호 시 돌봄 지시 + 위기 문구(109) 덧붙이기 | 범위·문구 **제품 확인 필요**(be-contract-v2.md §7-1), 실제 모델 안전 평가셋 |
| P0-2 동시성 | 슬롯 대기와 모델 시간 분리(`AI_PROVIDER_QUEUE_TIMEOUT_SECONDS`, 대기 초과는 `AiTimeoutError`이지만 브레이커 미집계), 첫 글자 기한은 슬롯 잡은 뒤부터, 답변이 분석·요약보다 먼저 슬롯을 받음, half-open 시험 호출 1개만. 재현 조건(동시성 1, 첫 글자 0.3초, 동시 6개) 테스트 통과 | `OLLAMA_NUM_PARALLEL`·`AI_PROVIDER_MAX_CONCURRENCY` 실측, 부하 테스트 |
| P0-4 입력 상한 | v2 스키마 상한(be-contract-v2.md 「입력 상한」), 답변·분석·요약 토큰 예산 초과 시 `AiInvalidInputError`(분석은 기억·사건부터 덜어 냄), v2 경로 예상 못 한 예외 → 502 `AiProviderError` 모양, 관계 변화량 `NaN`·`inf` 처리 | 요청 본문 바이트 상한(리버스 프록시에서) |
| P1-5 길이 종료 | 답변 스트림에서 `length`는 정상 종료(미완성 마지막 문장 제거, 지표 `TRUNCATED`), 브레이커 미집계. JSON 호출은 계속 오류 | — |
| P1-6 캐릭터 제안 약속 | 캐릭터 말에 시간·약속 신호가 있고 뒤에 사용자 답이 있으면 모델 호출 | 실제 모델로 추출 정확도 확인 |
| P1-8 docs | `AI_ENV`가 `local`/`test`가 아니면 `/docs`·`/redoc`·`/openapi.json` 끔 | v1 라우트 끄는 설정, health 공개 범위 |
