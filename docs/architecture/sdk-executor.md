# SDK Executor (다음 세대 실행기 골격 — 루프는 호스트, 도구는 `--network none` 컨테이너)

> 언제 읽나: `sdk_executor/` 를 고치기 전에. 그리고 "에이전트가 실행하는 명령을 어디서
> 돌릴 것인가"를 다시 정하기 전에 — 이 골격은 [sandbox-execution.md](sandbox-execution.md)
> 의 1단계와 정반대 분할이고, 둘의 차이가 이 문서의 요점이다.

## 왜 이 분할인가

1단계(`sandbox_runner`)는 **Claude CLI 통째**를 컨테이너에 넣는다. CLI 는 모델 호출과
도구 실행이 한 프로세스라, 컨테이너가 모델 API 에 닿아야 하고 그래서 `--network none`
이 불가능했다(허용 목록 프록시로 대신했다).

Agent SDK 는 그 루프를 우리 코드가 쥔다. 그래서 둘을 쪼갤 수 있다.

| | 모델 호출 | 도구 실행 (명령·파일) |
|---|---|---|
| 1단계 CLI 방식 | 컨테이너 안 (프록시로 API 만 허용) | 컨테이너 안 |
| **SDK 분리 방식 (이 골격)** | **호스트** (`claude-agent-sdk` `query()`) | **컨테이너, `--network none`** |

위험한 코드가 실제로 도는 곳(컨테이너)에는 네트워크가 아예 없다. 프록시도, 허용 목록도,
"모델 API 만 열기" 도 필요 없다. 컨테이너는 모델과 한 번도 통신하지 않는다.

```
host                                   container (--network none)
┌───────────────────────────┐          ┌──────────────────────────┐
│ sdk_executor.run_task     │ docker   │ <workspace> (bind mount) │
│  └ claude-agent-sdk query │  exec    │  sh -c "<command>"       │
│     tools=[] (no built-in)│ ───────▶ │  cat / write / edit      │
│     mcp: sandbox.*        │ ◀─────── │                          │
└───────────┬───────────────┘  stdout  └──────────────────────────┘
            │ HTTPS
            ▼
      api.anthropic.com
```

## 모델이 호스트에서 돌릴 수 있는 도구가 없다는 보장

`sdk_executor/executor.py::build_options` 세 줄이 전부다.

- `tools=[]` — SDK 문서: "빈 리스트 = 모든 내장 도구 비활성화". Bash/Read/Write/Edit/
  Glob/Grep/WebFetch/WebSearch/Task 가 모델의 컨텍스트에서 사라진다.
- `allowed_tools=[mcp__sandbox__run, read_file, write_file, edit_file, list_dir]` — 우리
  다섯 개만 자동 허용.
- `permission_mode="dontAsk"` — 그 밖의 호출은 묻지 않고 거부.

그리고 `setting_sources=None` 이라 호스트의 CLAUDE.md·훅·스킬을 디스크에서 읽지 않는다.
프롬프트는 우리가 조립한 것이 전부다(토큰 세금 문제도 구조적으로 없음).
`tests/test_sdk_executor.py::test_options_leave_the_model_no_host_tool` 이 이 세 줄을
고정한다.

## 컨테이너 (`sdk_executor/container.py`)

- 작업당 하나. `docker create … --network none --init --cap-drop ALL --security-opt
  no-new-privileges --memory/--cpus/--pids-limit -v <ws>:<ws> -w <ws> <image> sleep
  infinity` 후 `docker start`. 이미지는 1단계의 `factory-ticket-runner`(git/node/python,
  비루트)를 그대로 쓴다 — 이 컨테이너엔 claude 가 필요 없지만 런타임은 필요하다.
- 도구 호출마다 `docker exec -w <cwd> <name> timeout -s KILL <N> sh -c <cmd>`.
  **타임아웃은 컨테이너 안의 coreutils `timeout`** 이다. docker 클라이언트만 죽이면
  안의 프로세스는 계속 돌기 때문. 클라이언트 쪽 `wait_for` 는 그 뒤의 안전망.
- 파일 읽기 = `cat --`, 쓰기 = `sh -c 'mkdir -p … && cat > …'` 에 stdin. 모든 경로는
  `resolve_path` 가 워크스페이스 안으로 고정한다(`..`·절대경로 탈출은 ValueError →
  도구 결과 `is_error`).
- 출력은 head+tail 로 잘라 모델에 준다(`max_output_chars`, 기본 20,000).
- `async with` 로 수명 = `run_task` 호출. 그래서 프로세스가 kill -9·OOM 으로 죽으면
  `sleep infinity` 컨테이너가 티켓 클론을 마운트한 채 영영 남는다(2026-10-16 실측: kill -9
  실측 3건이 몇 시간째 떠 있었고, 재선점된 실행은 두 번째 컨테이너를 띄웠다). 컨테이너마다
  주인 라벨 `factory.sdk-sandbox.owner=<host>:<pid>` 를 달고, `sdk_phase.sweep_orphan_tool_containers()`
  가 **이 호스트에서 주인이 죽은 것만** 지운다 — 기동 시(모든 역할, `docker ps` 최대 15초)와
  CI 고아 정리 잡과 같은 주기(임대/4, 15~60초)로. 같은 호스트 형제 인스턴스의 살아 있는
  실행은 건드리지 않는다(SIGTERM·SIGINT 로 죽은 경우도 남았다 — 같이 정리된다).
  라벨 없는 옛 컨테이너는 그대로 둔다. `reap_all()`(라벨 전부 삭제)은 형제의 실행까지
  지우므로 호출하지 않는다.
  ⚠️ 주인 판정은 `<hostname>:<pid>` 의 `kill(pid, 0)` 이다 — hostname 이 바뀌면(macOS 네트워크
  전환) 그 컨테이너는 남는 쪽으로 틀린다. 반대로 hostname 이 같고 PID 네임스페이스가 다른
  인스턴스(컨테이너 안의 팩토리)나, 한 데몬을 공유하는 같은 hostname 의 두 호스트는 살아 있는
  실행을 지울 수 있다 — 그런 배치는 지금 없다(CI 정리와 같은 가정).
  ⚠️ 범위는 도구 컨테이너뿐이다. volume 전송(`FACTORY_SDK_WORKSPACE_TRANSPORT=volume`)에서 죽은
  실행의 볼륨과 시딩 중 죽어 남은 `-seed` 컨테이너는 여전히 남는다.

## 도구 (`sdk_executor/tools.py`)

`@tool` + `create_sdk_mcp_server("sandbox", …)`. 반환 계약은 SDK 의 것:
`{"content":[{"type":"text","text":…}], "is_error": bool}`. `run` 은 0 이 아닌 종료
코드를 `is_error=True` 로 올려 모델이 실패를 알아채게 한다. `edit_file` 은 Claude Code
의 Edit 과 같은 규칙(정확히 1회 일치, 아니면 `replace_all`).

## 실행 (`sdk_executor/executor.py`)

`run_task(prompt, workspace, model=…, max_turns=…)` → `ExecutionResult(success, summary,
num_turns, total_cost_usd, duration_ms, session_id, tool_calls[…], errors, stderr_tail)`.
`on_event` 콜백으로 tool_use / tool_result / assistant_text 를 받아 진행 로그를 만든다.

CLI: `python -m sdk_executor --workspace <clone> --prompt "<task>" [--model sonnet]
[--max-turns 60] [--max-budget-usd 2] [--json]`.

인증은 **호스트** 의 것이다. SDK 가 호스트의 `claude` CLI(또는 번들 CLI)를 띄우므로
키체인 로그인·`ANTHROPIC_API_KEY`·`CLAUDE_CODE_OAUTH_TOKEN` 중 호스트에 있는 것을 쓴다.
컨테이너엔 어떤 자격증명도 들어가지 않는다 — 넣을 이유가 없다.

## 실측 (2026-09-24, macOS Docker Desktop 4.92, claude-agent-sdk 0.2.159)

`tests/test_sdk_executor.py` 12건(가짜 컨테이너·가짜 docker) + 실제 실행 1건.

실제 실행: 빈 디렉터리(`mathlib.py`, `README.md`)에 "git init·커밋, `multiply` 추가,
unittest 작성·실행, `id -un`·hostname·`curl https://example.com` 보고, `git status`" 를
시켰다(sonnet, max_turns 40, 예산 $2).

| 항목 | 값 |
|---|---|
| 결과 | success, 10 turns, 도구 호출 9회 (list_dir → read_file ×2 → run → edit_file → write_file → run ×3) |
| 비용·시간 | $0.057, 23.3s (컨테이너 생성·삭제 포함) |
| 컨테이너 안 | `id -un`=node, hostname=컨테이너 id, `curl` 은 `Could not resolve host` 로 실패 (네트워크 없음 확인) |
| 호스트 | `mathlib.py` 수정본·`tests/test_mathlib.py`·`.git` 이 bind mount 로 그대로 생김 |
| 종료 후 | 라벨 `factory.sdk-sandbox=1` 컨테이너 0개 |

모델은 `git commit` 을 지시된 init 한 번만 했고 이후 변경은 미커밋으로 남겼다(시스템
프롬프트 규칙). 인증은 호스트 키체인의 것이 그대로 쓰였고 컨테이너엔 아무 자격증명도
없었다.

## 팩토리 연결 (`FACTORY_EXECUTOR_MODE=sdk`)

`claude_service.execute_ticket` / `execute_ticket_with_constraints` 는 phase 를
`_run_execute_phase` 한 곳으로 부른다. 기본(`cli`)은 종전의 `_run_phase_via_pty`
(1단계 Docker 샌드박스 포함), `sdk` 면 `app/services/sdk_phase.py` 가 이 골격의
`run_task` 를 부른다. 호출부는 어느 쪽이 돌았는지 모른다 — 둘 다 `PTYPhaseResult` 를
돌려주기 때문이다.

| PTYPhaseResult 필드 | sdk 모드에서의 뜻 |
|---|---|
| `status` / `exit_code` | `ExecutionResult.success` → success/0, 아니면 failed/1. 타임아웃은 `timeout`+`timed_out`, 취소는 `canceled` |
| `output_text` | `ExecutionResult.summary` — 그대로 `ticket.solution` 이 된다 |
| `raw_output_text` | SDK 의 `errors` + stderr tail + 실패 사유 — `_detect_persistent_error` 가 여기서 rate limit/auth 를 읽는다 |
| `marker_payload` | 없음(`marker_found=False`). 완료 마커 규약은 CLI 경로 전용 |
| `cli_result` | `num_turns`, `total_cost_usd`, SDK `session_id`, `tool_calls` 수, 컨테이너 이름 |
| 로그 | `ai_outputs/pty_sessions/ticket_<id>/<phase>_<sid>/{prompt.txt,events.jsonl,raw.log}` — PTY 경로와 같은 자리, events 는 tool_use/tool_result 단위 |

- **마운트** = `sandbox_runner.mount_root_for(cwd)` = 그 티켓의 `ticket_<id>/` 전체.
  connected 클론이 프롬프트에 절대경로로 박혀 있어도 컨테이너 안에서 그대로 보인다
  (`run_task(mount_root=…)`, 작업 디렉터리는 여전히 메인 클론).
- **취소·종료**: `SdkPhaseHandle` 이 `_active_sessions` 에 들어가 `cancel_ticket_execution`
  과 서비스 shutdown 이 그대로 작동한다. 취소는 asyncio task 취소 → `run_task` 의
  `async with SandboxContainer` 가 풀리며 컨테이너 `rm -f`.
- **타임아웃**: `_get_phase_watchdog(phase)` 의 값(execute_ticket 5400s)을 `wait_for` 로.
- **모델**: `_get_model_args` 와 같은 `resolve_model_alias(model or "sonnet")`.
- **턴 상한**: `FACTORY_SDK_MAX_TURNS`(기본 300 — 골격의 60 은 30분짜리 티켓엔 모자란다),
  `FACTORY_SDK_MAX_BUDGET_USD`(기본 없음).
- **세션·스냅샷 훅** (`run_task(session_id=, resume=, after_change=)`): 세션 id 를 미리 정하거나
  이어 갈 세션을 넘기고, `after_change` 는 `run`·`write_file`·`edit_file` 뒤 **결과를 돌려주기 전에**
  부른다(예외는 삼킨다). 팩토리는 이것으로 끊긴 실행을 이어 간다 — [ticket-execution-flow.md](ticket-execution-flow.md)
  「끊긴 실행 이어 가기」.
- 아직 `sdk` 모드에 **없는** 것: CLI 경로의 완료 마커(`changed_files`·`tests_passed`).
  ticket_executor 는 작업 트리 상태로 변경을 판정하므로 실행엔 영향 없다.

## 온디맨드 기억 도구 (`search_guide` · `similar_cases`)

`app/services/sdk_memory_tools.py`. SDK 모드에서 모델의 도구가 샌드박스 다섯 개 외에 두 개
더 생긴다. 둘 다 **호스트에서** 돈다 — 팩토리 프로세스 안이라 `guide_relevance`(BM25),
`lesson_service`, 가이드 파일에 함수 호출로 닿는다. MCP 서버도, 컨테이너
네트워크도 필요 없다(컨테이너는 이 도구를 모른다. 결과 텍스트만 모델에게 돌아간다).

| 도구 | 하는 일 |
|---|---|
| `mcp__sandbox__search_guide(query, guide?, top_k?)` | 모든 가이드의 **학습 Part(비핵심)** 를 BM25 + 시맨틱 검색(`semantic_search.py`, 0.3·BM25 + 0.7·벡터, 색인이 없으면 BM25)으로 찾아 본문을 돌려준다. `_archive/` 도 포함 — 회전으로 밀려난 Part 가 바로 온디맨드 검색이 필요한 지식이다. 검색 가능 Part 197개(2026-09-25, web_dev_guide 기준 live 65 + archive 132) |
| `mcp__sandbox__similar_cases(query, top_k?)` | 교훈 저장소의 교훈 — 이 프로젝트 → 같은 스택 → 공통 순, 프로젝트는 코드가 묶는다([lessons.md](lessons.md)). `FACTORY_LESSONS_READ=off` 면 아무것도 돌려주지 않는다(예전 `ticket_knowledge.json` 경로는 2026-10-15 은퇴) |

프롬프트 쪽이 같이 바뀐다(`sdk_phase.memory_tools_enabled()` 가 양쪽을 한 값으로 묶는다):

- `_maybe_select_parts`: 핵심 Part 는 그대로 통째로, **학습 Part 는 본문 대신 한 줄 목차**
  (`guide_index_section`). haiku 선택 호출도 없어진다.
- 8.7 유사 사례 주입은 하지 않는다 — 모델이 실제로 본 에러 문구로 `similar_cases` 를 부르는
  편이 티켓 제목보다 나은 질의다.
- 시스템 프롬프트에 두 도구의 용도와 "낯선 에러·인증·결제·날짜/타임존·스키마·빌드 설정을
  건드리기 전엔 먼저 search_guide" 를 넣는다(`MEMORY_TOOLS_PROMPT`).
- 킬 스위치 `FACTORY_SDK_MEMORY_TOOLS=off` → SDK 모드에서도 종전 밀어넣기. cli 모드는 무관.

### 실측 (2026-09-25)

**크기** — 실제 `web_dev_guide.md`(635,756자) 로 "오늘 날짜가 자정 전후에 전날로 표시" 티켓을 조립했을 때:

| | chars |
|---|---|
| 핵심 Part (그대로) | 452,076 |
| 밀어넣기: 핵심 + BM25 선택 규칙 (≤60K) | 511,683 |
| 끌어오기: 핵심 + 목차 | 465,034 (목차 12,958) |

즉 이 전환이 덜어내는 것은 **규칙 Part 최대 60K 와 haiku 호출 1회**였다. 핵심 452K 는 그대로였고,
그것은 아래 "핵심 재편" 절에서 다룬다(같은 날 후속 PR).

**동작** — `execute_ticket` 을 SDK 모드로 직접 호출. 가이드 자리에 작은 핵심 + 실제 규칙
목차(65줄, 13K)만 넣고, `src/lib/today.ts` 가 `new Date().toISOString().slice(0, 10)` 을
쓰는 저장소에 위 티켓을 시켰다.

- 도구 순서: **`search_guide` → list_dir → read_file → write_file**. 첫 호출이 검색이었고
  질의는 목차의 Part 171 제목이었다. 결과로 Part 171 본문을 받았다.
- 수정: `Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Seoul' })` — Part 171 이 요구하는 형태.
  요약에 "참고 가이드: Part 171" 을 명시.
- 4 tool calls, 17.7s, $0.44. 프롬프트 35,441자, "과거 유사 사례" 섹션 없음. 잔여 컨테이너 0.
- 같은 티켓을 도구 없이 BM25 검색만 돌려도 top-1 이 Part 171 이었다(`search_guides`).

### 다음

- 모델이 검색을 **안 하고** 넘어가는 비율을 실제 티켓에서 세어야 한다(`events.jsonl` 의
  `tool_use` 이름). 그 숫자가 이 설계의 판단 기준이다.

## 핵심 재편 — 핵심 Part 는 제목 다이제스트로, 본문은 섹션 단위 검색으로

`app/services/guide_digest.py`. 위의 "핵심 452K 는 그대로" 를 푸는 조각이다.

**먼저 바로잡을 사실.** cli 경로에서 티켓은 핵심 452K 를 그대로 받은 적이 없다. 핵심 + 선택 규칙
511K 슬라이스를 `_summarize_one_guide` 가 sonnet 한 번으로 **약 4~9K 로 요약**한 것을 받는다
(로컬 캐시 실측: 12개 변형, 3,789~8,658자). 그 요약은 슬라이스 서명이 바뀔 때마다 입력 약 13만
토큰짜리 호출이고, 요약 과정에서 MUST/NEVER 줄이 사라진다(`GUIDE_SECTION_BUDGET` 주석의
`DUMMY_HASH`·`trustHost` 실측). 핵심 Part 는 108K·90K·84K·79K 짜리 **참고 자료**(코드 예시)이지
체크리스트가 아니라서, "통째로 넣기"도 "요약하기"도 맞지 않았다.

그래서 핵심에 모양을 두 개 준다.

| 모양 | 무엇 | 크기 (live web_dev_guide) |
|---|---|---|
| `core_digest(parts)` — 프롬프트에 **그대로** | 제목 블록(이미 번호 매긴 MANDATORY 체크리스트) + 핵심 Part 의 `#`/`##`/`###` 제목 전부. 본문 없음. 모델이 손대지 않으니 손실 0 | 20,220자 (체크리스트 4.7K + 제목 209줄) |
| `split_sections(parts)` — `search_guide` 색인 | 핵심 Part 를 `##`/`###` 에서 잘라 섹션으로(209개, 중앙값 1.9K, 최대 21K). 규칙 Part 는 한 개가 한 단위 | 검색 결과 = 108K Part 가 아니라 섹션 하나 |

프롬프트 쪽: `_maybe_select_parts` 의 memtools 분기가 `core_digest + 규칙 목차` 를 만들고,
`analyze_and_summarize_guides` 는 서명이 `memtools:` 인 슬라이스를 **요약기에 넣지 않고 그대로**
싣는다(요약하면 모델이 검색할 제목 자체가 사라진다). `search_guide` 는 이제 핵심 섹션도 찾고
`[CORE] Part 7 › …` 로 표시한다. 다이제스트 첫 줄이 "제목만 보고 규칙을 추측하지 말고 본문을
가져오라"고 못박는다. cli 모드는 무변경(테스트로 고정).

### 실측 (2026-09-25)

| | cli 모드 (오늘) | sdk + 기억 도구 |
|---|---|---|
| 가이드 섹션 크기 | 요약 3.8~8.7K | **33,175자** (다이제스트 20,220 + 규칙 목차 12,955) |
| 모델 호출 | 슬라이스 변형마다 sonnet 요약 1회(입력 ~130K 토큰) + haiku 선택 | **0** |
| 규칙 손실 | 요약이 MUST/NEVER 를 깎음(실측) | 없음 — 제목은 전부, 본문은 검색 |

즉 티켓당 약 +25K자(≈7K 토큰)를 내고, 슬라이스가 바뀔 때마다 나가던 13만 토큰 호출과 규칙
손실을 없앤다. `GUIDE_SECTION_BUDGET`(26K) 경고는 이 모드에서 상시 울린다 — 그 상수의 주석대로
"규칙을 깎아 맞추지 말 것". `[GUIDE-CORE][WARN]` 의 "core is injected whole" 문구는 cli 모드에만 맞다.

**동작** — `analyze_and_summarize_guides` 실제 경로로 가이드 섹션을 만들고(요약기 호출 0), `scripts/seed.js`
가 hex 문자열 salt 를 `scryptSync` 에 넘기는 저장소에 "시드 admin 계정으로 로그인 안 됨" 티켓을
시켰다. 정답은 **핵심** Part 7 › "Password Hash — Salt Encoding MUST Match" — 본문은 프롬프트에 없고
제목만 있다.

- 도구 순서: list_dir ×3 → read_file → list_dir → read_file → **search_guide** → edit_file → read_file → run.
  코드를 먼저 읽고, 다이제스트의 제목 그대로 검색해 `[CORE] Part 7 › Password Hash …` 섹션 본문을 받았다.
- 수정: `seed.js` 의 salt 를 Buffer 로(가이드가 요구하는 형태), 요약에 참고 규칙 명시, 크로스 검증 실행.
- 10 tool calls, 54.6s, $0.42. 프롬프트 55,496자. 잔여 컨테이너 0.

## 의존성 준비 (`sdk_executor/deps.py`) — `node_modules`·`.venv` 는 Linux 컨테이너가 설치한다

작업 컨테이너는 네트워크가 없어 `npm install` 이 불가능하고, 호스트 선설치(#375)는
macOS 에선 darwin 바이너리(esbuild, @next/swc …)라 컨테이너에서 못 쓴다. 그래서 작업
컨테이너를 띄우기 **전에**, 같은 런너 이미지로 네트워크가 있는 일회용 컨테이너를 띄워
워크스페이스에 `npm ci`/`npm install` 을 한다(`prepare_node_modules`, `sdk_phase` 가 부름).

```
host ─docker run(bridge | 프록시)─▶ npm ci ─▶ <workspace>/node_modules  ─bind mount─▶ 작업 컨테이너(--network none)
```

- **판정** `needs_install()`: `package.json` 없음 → 안 함. `node_modules` 없음 → 설치.
  마커(`node_modules/.factory-sdk-deps.json`: platform·lockfile 해시)가 있고 lockfile 이 그대로면
  → 건너뜀. 마커 없이 `node_modules` 가 있으면 호스트가 Linux 면 그대로(이미 네이티브),
  아니면 설치(darwin 모듈 위에 `npm install` 이 linux optionalDependency 를 얹는다).
- **명령**: lockfile 있으면 `npm ci`, 없으면 `npm install`; `--no-audit --no-fund`, `CI=1`.
- **캐시**: 이름 있는 볼륨 `factory-npm-cache` 를 `/home/node/.npm` 에 마운트. ⚠️ Docker 는 볼륨을
  root 소유로 만들어 비루트 `node` 가 `EACCES` 를 맞는다(실측 2026-09-25, 첫 e2e 가 그렇게
  실패). 그래서 설치 전에 **캐시 볼륨만 마운트한 root 컨테이너**(`--network none`,
  `--cap-drop ALL --cap-add CHOWN`)가 마운트 지점을 `chown` 한다 — 워크스페이스는 그 컨테이너에
  절대 마운트하지 않는다.
- **네트워크**: 기본 `bridge`(일반 egress — 패키지 설치는 모델이 만든 코드가 아니라 빌드 단계다).
  허용 목록 규율을 유지하려면 `FACTORY_SDK_DEPS_NETWORK=factory-sandbox`,
  `FACTORY_SDK_DEPS_PROXY=http://factory-egress:3128` 에 프록시 `EGRESS_ALLOW` 에 `registry.npmjs.org:443`
  을 더한다.
- **최선 노력**: 실패·타임아웃(`FACTORY_SDK_DEPS_TIMEOUT`, 기본 600s)은 이벤트 `deps_prepare` 로
  기록하고 티켓은 그대로 돈다 — 대신 **시스템 프롬프트에 "의존성 준비 실패, 설치 시도하지 말고
  한계를 보고하라"** 를 넣는다. 실측: 그 한 줄이 없을 때 모델은 `run` 12회, $0.50 를 쓰고서야
  포기했다.
- `ticket_executor` 는 sdk 모드(컨테이너 백엔드)에선 호스트 선설치를 하지 않는다.
  `FACTORY_SDK_DEPS_PREP=off` 면 **아무 데서도 설치하지 않는다**(2026-10-02 변경 — 예전엔 호스트로
  내려갔지만, 그건 모델이 쓴 postinstall 을 격리 밖에서 실행하는 길이었다). 백엔드가 `local` 로
  해석되면(도커 없음 포함) 호스트 선설치. ticket-execution-flow.md "의존성 선설치" 절.

### Python — `.venv` 도 같은 모양으로 (`prepare_python_venv`, 2026-11-06)

`requirements.txt` 가 있는 저장소(`py_api` 스택, 팩토리 자신)는 그동안 준비가 전혀 없었다. 작업 컨테이너의
이미지에는 python3 만 있고 venv·pip 가 없으며 네트워크도 없어서, 모델이 **`pytest` 조차 돌릴 수 없었다**
(실측: `python3 -m venv` → `ensurepip` 없음, `pip3: not found`). node 다음에 같은 단계를 하나 더 돈다.

- **이미지**: `docker/ticket-runner` 에 `python3-venv` 를 더했다(Debian python3 만으로는 venv 를 못 만든다).
  ⚠️ **venv 는 반드시 이 이미지의 `python3` 로 만든다** — `.venv/bin/python` 은 `/usr/bin/python3` 를
  가리키므로, CI 이미지(`python:3.12-slim`, `/usr/local/bin`)나 호스트가 만든 `.venv` 는 작업 컨테이너에서
  돌지 않는다. 그래서 node 와 달리 호스트가 만든 `.venv` 는 Linux 호스트라도 **언제나 다시 만든다**(`--clear`).
- **명령**: CI(`post_commit_pipeline._py_install_cmd`)와 같은 꼴 — `python3 -m venv --clear .venv` →
  `.venv/bin/pip install -r requirements.txt [-r requirements-dev.txt]`, `TMPDIR=.venv/tmp`(512m tmpfs 가
  큰 휠 묶음에서 ENOSPC 였다, CI 리뷰).
- **캐시**: 이름 있는 볼륨 `factory-pip-cache` → `/home/node/.cache/pip`(`PIP_CACHE_DIR`), npm 캐시와 같은
  root `chown` 초기화. `FACTORY_SDK_DEPS_PIP_CACHE_VOLUME` 로 바꾼다.
- **판정** `needs_py_install()`: `requirements.txt` 없음 → 안 함. 마커(`.venv/.factory-sdk-deps.json`:
  platform·요구사항 해시·`has_pytest`)가 맞으면 건너뜀. 해시는 `requirements.txt`·`requirements-dev.txt` 와
  그 안의 `-r`/`-c` 로 끌어오는 파일까지 따라간다(`base.txt` 만 바뀌어도 다시 설치).
- **커밋에 섞이지 않게**: 티켓은 `git add -A` 로 커밋하고, volume 전송은 **볼륨 안에서** `git add -A` 로 패치를
  모은다. `.gitignore` 에 `.venv/` 가 없는 저장소 — **팩토리 자신이 그렇다**(`venv/` 만 있음) — 면 venv 통째가
  실린다. 그래서 설치 명령의 **첫 단계로, 설치 컨테이너 안에서** 클론의 `.git/info/exclude` 에 `/.venv/` 를
  넣는다(커밋되지 않는 로컬 규칙). ⚠️ 호스트에서 쓰면 안 된다 — volume 전송은 이 단계보다 **먼저** 볼륨을
  시딩하므로 호스트 exclude 가 볼륨에 닿지 않았다(리뷰 재현: 볼륨 쪽 `git add -A` 에 `.venv/lib/x.so`).
- **모델에게 알림**(`sdk_phase.deps_prompt_note`): venv 가 있으면 "`.venv/bin/python` 으로 실행하라". 테스트
  예시(`.venv/bin/python -m pytest -q`)는 **pytest 가 venv 에 실제로 있을 때만** 준다 — 설치 명령 끝에서
  `import pytest` 를 시험해 `FACTORY_VENV_HAS_PYTEST=0|1` 을 찍고(마커에도 남는다), 없으면 "pytest 가 없어 테스트를
  못 돌린다고 보고하라"고 한다. 팩토리 자신의 `requirements.txt` 에는 pytest 가 없다(리뷰 지적 — 예시를 무조건
  주면 모델이 `No module named pytest` 로 헛수고한다). 실패는 생태계마다 따로 적는다(node 실패가 venv 안내를
  가리지 않는다).
- 이벤트는 생태계마다 `deps_prepare` 하나씩(node 먼저, `ecosystem` 필드). `prepare_workspace_deps` 는 결과
  목록을 돌려준다. `scripts/sdk_ticket_metrics.py` 의 `deps` 는 가장 나쁜 상태, `deps_s` 는 합계다.
- **시간 상한은 둘이 함께 쓴다**: `FACTORY_SDK_DEPS_TIMEOUT`(기본 600초)은 node·Python 합계다 — 준비는 모델
  타임아웃 바깥에서 돌기 때문에 생태계마다 따로 걸면 티켓이 모델 시작 전에 20분을 쓸 수 있었다.
- 허용 목록 프록시(`FACTORY_SDK_DEPS_PROXY`)를 쓰면 `EGRESS_ALLOW` 에 `pypi.org:443`·`files.pythonhosted.org:443`
  도 넣어야 한다 — 없으면 Python 준비는 늘 실패한다.
- 보안: 네트워크가 있는 준비 컨테이너에서 `pip install -r` 는 모델이 고친 요구사항(로컬 경로 `-e .`, sdist
  빌드)의 코드를 실행할 수 있다. `npm ci` 의 postinstall 과 같은 종류·같은 경계다(같은 이미지, `--cap-drop ALL`,
  호스트 env 없음, 워크스페이스만 마운트).
- ⚠️ 작업 이미지의 python 은 **3.11**(bookworm)이고 CI 이미지는 3.12 다. 3.12 전용 문법을 쓴 코드는
  컨테이너 안 자가 검증에서만 깨진다 — 지금 템플릿(`project-default-py`)은 3.11 에서 통과한다(아래 실측).
- **Flutter 는 하지 않는다.** 작업 이미지에 Flutter SDK 자체가 없고(수 GB), Flutter CI 는 macOS 호스트에서
  돈다(`flutter_host_ci.py`). 컨테이너 안에서 `flutter` 를 쓰게 하는 건 이미지 설계부터 다시 정할 일이다.

실측(2026-11-06, macOS arm64, `dasvador/project-default-py` 클론, 이 변경의 이미지):
- 첫 준비 `installed` 15.9s(빈 pip 캐시), 두 번째 `skipped`(마커). 작업 컨테이너와 같은 조건(`--network none`,
  `--read-only`, `--cap-drop ALL`)에서 `.venv/bin/python -m pytest -q` → **4 passed**, `import fastapi, aiomysql` 성공.
- `.gitignore` 를 비운 같은 클론에서 다시 준비 → `installed` 10.5s, `has_pytest: true`, `git status` 에 `.venv`
  없음(컨테이너 안에서 쓴 exclude). pytest 없는 저장소(`httpx` 만) → `has_pytest: false`.
- 팩토리 자신의 `requirements.txt`(chromadb·fastembed 등) 첫 설치 시간은 재지 않았다 — 600초 안에 못 끝나면
  `timeout` 으로 기록되고 모델은 실패 안내를 받는다.

### 실측 (2026-09-25, macOS arm64)

`esbuild` 를 devDependency 로 둔 저장소에 "`npm run build` 통과시키고 `npx esbuild --version`,
`node dist/out.js` 출력 보고" 티켓.

| 항목 | 값 |
|---|---|
| `deps_prepare` | installed, `npm install`, **1.1s**(캐시 볼륨 적중) |
| 호스트에 생긴 것 | `node_modules/@esbuild/linux-arm64`(darwin 아님), 마커, `dist/out.js` |
| 컨테이너 안 | `npm run build` 8ms 성공, esbuild 0.21.5, `node dist/out.js` → `hi sandbox` |
| 티켓 | 6 tool calls, 30.3s, $0.11, 잔여 컨테이너 0 (작업·준비 모두) |

캐시 볼륨 초기화 전 첫 실행: `deps_prepare` failed(EACCES) → 모델이 의존성 없이 `run` 12회, 121s,
$0.50 후 "node_modules 가 없다"고 정직하게 보고. 위의 chown 초기화와 프롬프트 한 줄이 그 결과다.

## 실측 — 실제 티켓 6건을 SDK 모드 파이프라인 끝까지 (2026-09-25)

`scripts/sdk_ticket_metrics.py` 가 `events.jsonl` 에서 뽑는다. 대상은 로컬 팩토리(`CD_MODE=local`,
`FACTORY_EXECUTOR_MODE=sdk`)에 등록한 테스트 프로젝트 **memo-sandbox**(#245, 보일러플레이트 +
localStorage 메모 페이지, 저장소는 로컬 bare repo)에 **과거 memo-app 실제 티켓 문구를 그대로**
등록한 6건 + CI 워커가 만든 자동 버그 티켓 1건(#99066, jest "No tests found"). 파이프라인 전 구간
(클론 → 가이드 다이제스트 → 컨테이너 의존성 → SDK 실행 → 커밋·푸시 → post-commit 빌드)을 탔다.
같은 저장소라 직렬 실행, 6건 약 25분.

| 티켓 | 종류 | 결과 | turns | tools | search_guide | similar_cases | cost $ | SDK phase | 프롬프트 |
|---|---|---|---|---|---|---|---|---|---|
| 99060 전체 메모 개수 표시 | spec | 완료 | 20 | 19 | 0 | 0 | 0.585 | 87.6s | 91K |
| 99061 빈 제목 메모 카드 깨짐 | bug | 완료 | 21 | 20 | 1 | 1 | 0.474 | 81.4s | 93K |
| 99062 카드 UI 개선(반응형·날짜) | spec | 완료 | 26 | 25 | 1 | 0 | 0.547 | 96.2s | 94K |
| 99063 공통 푸터 | spec | 완료 | 23 | 22 | 0 | 0 | 0.431 | 75.5s | 89K |
| 99064 태그 기능 | spec | 완료 | 30 | 29 | 0 | 1 | 0.674 | 176.9s | 89K |
| 99065 작성일 자정 전후 하루 전 | bug | 완료 | 19 | 18 | 1 (첫 호출) | 0 | 0.501 | 110.2s | 93K |
| 99066 [Auto-Bug] 단위 테스트 | bug | 완료 | 5 | 4 | 0 | 0 | 0.541 | 39.2s | 89K |

- **7/7 완료**, post-commit 빌드 전부 통과, 의존성 준비 7/7 installed(첫 8.0s, 이후 캐시).
- **`search_guide` 사용 3/6 (실제 티켓), 건너뜀 3/6.** 검색한 질의는 셋 다 도메인 규칙이었다:
  `next/jest config setup app directory moduleNameMapper`(테스트 설정), `human readable date
  format Korean 년 월 일`(날짜 포맷), 그리고 #99065 는 **첫 도구 호출**로 다이제스트의 Part 171
  제목 그대로 검색했다. 건너뛴 셋(개수 표시·푸터·태그)은 모델이 "일반 UI 작업"으로 본 것들이다.
- `similar_cases` 2/6.
- 평균 $0.54 / 95s / 19.6 tool calls. 프롬프트 89~94K자(가이드 다이제스트 33K 포함).
- 재미있는 상호작용: #99062 가 날짜 헬퍼를 `Intl.DateTimeFormat(…, timeZone: 'Asia/Seoul')` 로
  만들어 두어, 뒤에 온 #99065(자정 버그)는 검색으로 Part 171 을 확인한 뒤 "이미 규칙대로 되어
  있다"고 판정했다.

**해석.** 건너뛴 50% 가 문제인지는 이 숫자만으로 모른다 — 다이제스트의 제목이 충분해서 안 찾은
것과, 찾아야 했는데 안 찾은 것을 구분하려면 산출물을 핵심 규칙(data-testid·반응형·ARIA·logger)에
대조하는 리뷰가 필요하다. 요약문 기준으로는 여섯 건 모두 data-testid 와 반응형을 언급한다.
도메인 규칙(날짜·타임존·테스트 설정)에는 예외 없이 검색했다는 것이 이번 실측의 핵심이다.
다음 단계는 이 스크립트를 주기적으로 돌려 건너뜀 비율과 리뷰 결과를 같이 쌓는 것이다.

**곁들여 발견·수정**: 로컬 모드 인테이크가 빌드 통과 후 Coolify 배포 트리거에서 `error` 로 끝났다
(PR #5 의 구멍). 이제 `CD_MODE=local` 이면 `built` 상태(배포 가능)로 끝난다.

## 규칙 대조 리뷰 — 건너뜀이 "괜찮은 건너뜀"이었나 (2026-09-25)

`scripts/sdk_ticket_review.py`. 위 실측의 물음("건너뛴 50% 가 문제인가")에 답하는 두 번째 스크립트다.
티켓의 커밋 diff(잡음 파일 `project_structure.md`·lockfile 제외, 60K 상한)를 **핵심 규칙 다이제스트**와
함께 리뷰어 모델에게 주고, 리뷰어는 실행기와 같은 `search_guide`/`similar_cases` 도구(호스트, 샌드박스
없음)로 규칙 본문을 읽은 뒤 규칙별로 `violated / ok / na` 를 JSON 으로 낸다. 결과는
`ai_outputs/sdk_reviews/ticket_<id>.json`; `sdk_ticket_metrics.py` 가 `viol` 열로 조인해
**"검색을 건너뛰고 규칙을 어긴 티켓"** 을 센다. 티켓→커밋은 `db_config.json` 으로 팩토리 DB 에서
읽거나 `--commit <id>=<sha>` 로 고정.

### 결과 (같은 7건, 리뷰어 sonnet, 총 $2.18 / 평균 3~5 turns / 리뷰어도 티켓당 search_guide 2~4회)

| 티켓 | 실행기 search_guide | 위반 | 무엇 |
|---|---|---|---|
| 99060 개수 표시 | 0 | **1** | 모듈 CSS 의 `font-size: 0.95rem` 하드코딩 — "디자인 토큰만" 규칙 |
| 99061 빈 제목 카드 | 1 | 0 | — |
| 99062 카드 UI | 1 | 1 | 모바일에서 column 으로 바뀌는 flex 안 버튼의 `align-self` |
| 99063 푸터 | 0 | **2** | 미디어 쿼리 1개(최소 2개 규칙), `font-size` 하드코딩 |
| 99064 태그 | 0 | **2** | `font-size` 하드코딩 ×2, 새 `<input>` 에 보이는 `<label>` 없음(ARIA) |
| 99065 자정 버그 | 1 (첫 호출) | 1* | *diff 가 테스트만 — 구현은 #99062 가 이미 규칙대로 해 둔 상태. 리뷰어가 "구현 변경 없음"을 위반으로 셈 (논쟁 여지) |
| 99066 자동 버그 | 0 | 0 | — |

- **건너뛴 실제 티켓 3/3 이 규칙을 어겼다**(위반 5건). 검색한 3건은 2건 위반(그중 1건은 위 별표).
- 위반의 **대부분이 CSS·접근성 규칙**이고, 3건이 같은 규칙("모듈 CSS 의 font-size 는 디자인 토큰만").
  이 규칙들은 핵심 섹션 **제목**으로 다이제스트에 있지만, 모델은 자기가 의심하지 않는 규칙을 검색하지
  않는다 — 날짜·타임존·테스트 설정처럼 "이건 규칙이 있겠다" 싶은 것만 찾는다.

### 판정

온디맨드는 **모델이 규칙의 존재를 의심하는 영역**(도메인 규칙)에선 잘 작동하고, **의심하지 않는
영역**(CSS 값·접근성 같은 일상 규율)에선 제목만으로는 부족하다. 즉 "제목 다이제스트 + 검색" 은 절반의
답이다. 나머지 절반의 후보:

1. 가장 자주 어기는 규칙(디자인 토큰, 미디어 쿼리 ≥2, 보이는 label, flex 버튼 align-self)을 **제목 블록의
   번호 매긴 MANDATORY 체크리스트에 한 줄씩 승격**한다. 그 블록은 이미 그대로 주입되므로 비용은 몇백 자다.
   가이드 본문은 지우지 않는다(승격 = 한 줄 추가).
2. 이 리뷰어를 티켓 파이프라인의 post-commit 단계에 붙여 위반을 즉시 되돌려 보낸다(지금은 스크립트).
3. 시스템 프롬프트의 "먼저 search_guide" 목록에 CSS/접근성을 추가한다 — 가장 싸지만 모델이 지킬지는
   다시 재야 한다.

리뷰어 자체의 오판(99065)도 셈에 넣어야 한다: "diff 가 구현을 안 바꿨다"는 관찰이지 위반이 아니다.
리뷰 프롬프트에 "이미 규칙대로인 코드를 손대지 않은 것은 na" 를 넣는 것이 다음 손질이다.

**→ 1번(체크리스트 승격)을 실제로 하고 같은 6건을 다시 돌린 결과가 다음 절이다.**

## 핵심 규칙 승격 — 같은 6건 재실행 (2026-09-25 밤, run 2)

앞 절의 후보 1번을 실행하고 **같은 티켓 6건을 같은 시작 커밋에서 다시 돌려** 위반이 줄었는지 쟀다.
바꾼 것은 `web_dev_guide.md` **제목 블록의 MANDATORY 체크리스트 한 군데뿐**이다(+848자, 제목 블록
4,757 → 5,605자, 다이제스트 20,220 → 21,040자). 가이드 본문은 한 줄도 지우지 않았다 —
승격 = 체크리스트에 한 줄 추가. 지킨 것을 `tests/test_guide_mandatory_checklist.py` 가 고정한다.

| # | 승격한 한 줄 | 원래 있던 곳 |
|---|---|---|
| 1 (수정) | 최소 2개 미디어 쿼리를 **새 `*.module.css` 파일 각각이** 가져야 한다 | 이미 #1 이었지만 "min 2 media queries" 뿐이라 파일 단위인지 불분명 |
| 7 (수정) | 모든 `<input>` 은 `htmlFor`/`id` 로 묶인 **보이는** `<label>` — `aria-label`·placeholder 로 대체 불가 | Part 8 본문 |
| 18 (신규) | `*.module.css` 에 `font-size` 리터럴 금지, `--text-*` 토큰만 | Part 2 `###` 제목 |
| 19 (신규) | column-flex 컨테이너 안 버튼은 `align-self: flex-start` | Part 2 Key Rules |

**절차**: bare repo 의 `main` 을 run 1 직전 커밋(`6fd11db`)으로 되돌리고(run 1 결과는 `run1` 브랜치로
보존) 같은 제목·본문의 티켓 6건을 API 로 새로 등록(#99067~#99072). 팩토리는 이 워크트리 코드로,
`FACTORY_EXECUTOR_MODE=sdk`·`CD_MODE=local` 로 띄웠다. 프롬프트에 네 줄이 실제로 들어간 것을 세션
`prompt.txt` 에서 확인했다(91,930자).

### 결과

| 티켓 | run 1 위반 | run 2 위반 | 무엇이 달라졌나 |
|---|---|---|---|
| 개수 표시 | 1 (font 토큰) | 1 (font 토큰) | 그대로 |
| 빈 제목 카드 | 0 | 0 | — |
| 카드 UI | 1 (`align-self`) | 1 (font 토큰) | **`align-self: flex-start` 들어감** |
| 푸터 | 2 (미디어 쿼리 1개, font) | 1 (font 토큰) | **미디어 쿼리 2개 — 리뷰어가 `ok` 판정** |
| 태그 | 2 (font ×2, 보이는 label 없음) | 1 (font 토큰) | **`<label htmlFor>` 들어감 — 리뷰어 `ok`** |
| 자정 버그 | 1 (리뷰어 오판) | 0 | 구현까지 고쳐 오판 사라짐 |
| **합계** | **7 (5/6 티켓)** | **4 (4/6 티켓)** | 승격한 3개 규칙 → 위반 0 |

- **승격한 네 규칙 중 셋은 위반이 사라졌다.** 리뷰어가 그 규칙들을 `ok` 로 명시했다(푸터의 "min 2
  media queries", 태그의 "visible label for all inputs (Rule 7)").
- **남은 4건은 전부 같은 규칙 — `font-size` 리터럴** 이고, 리뷰어는 "Rule 18" 을 인용하며 지적한다.
  즉 모델이 그 줄을 **못 본 것이 아니다.**
- 부수 효과: `search_guide` 호출이 3/6 → 2/6 으로 **줄었다**. 체크리스트가 답을 주면 모델은 덜 찾는다.
  비용은 평균 $0.54 → $0.615, 소요 95s → 100s (6건 15분, run 1 은 25분 — npm 캐시가 더워진 탓).
- 6/6 완료, 단위 테스트·빌드 전부 PASS, 자동 버그 티켓 0건(run 1 은 jest 실패로 1건).

### 남은 규칙이 안 지켜지는 진짜 이유 (계측의 부산물)

`memo-sandbox` 에는 **`globals.css` 자체가 없다** — `:root` 도, `--text-*` 토큰도 없다. Rule 18 은
"프로젝트의 기존 `--text-*` 토큰을 쓰라"고 말하는데 그 토큰 집합이 존재하지 않으니, 모델이 규칙을
지키려면 먼저 토큰 파일을 만들어 레이아웃에 연결해야 한다. 어느 티켓도 그걸 요구하지 않았다.

그래서 이 4건은 **"규칙을 안 읽어서"가 아니라 "규칙이 전제하는 것이 이 저장소에 없어서"** 남은
것이고, run 1 의 "위반 대부분이 font-size" 라는 숫자도 같은 만큼 **테스트 프로젝트의 아티팩트**다
(실제 프로젝트는 `jang2su-prototype` 템플릿에서 시작하므로 `globals.css` 가 있다). 다음 계측에서
갈라야 할 것은 둘 중 하나다:

1. `memo-sandbox` 에 `globals.css`(토큰 5개 남짓)를 넣어 규칙을 **지킬 수 있게 만든 뒤** 같은 4건 재실행
   — 그러면 "제목 블록에 있으면 지킨다"가 네 규칙 모두에서 검증된다.
2. Rule 18 에 "토큰 집합이 없으면 먼저 `:root` 에 만들라"를 한 줄 더 붙이고 재실행 — 더 싸지만,
   보일러플레이트가 없는 저장소에서만 의미가 있다.

### 방법론 주의

- 리뷰어는 run 1 과 같은 모델·프롬프트지만 **다이제스트가 바뀐 상태**로 돌았다(승격한 네 줄 포함).
  판정 대상 규칙의 본문은 그대로이므로 비교는 유효하지만, 리뷰어 판정 자체에 편차가 있다는 점은
  run 1 의 #99065 오판이 이미 보여 줬다.
- 한 번씩 돌린 6건이다. "3개 규칙이 0이 됐다"는 방향은 분명하지만 표본은 작다.

## 승격의 나머지 절반 — 규칙을 지킬 수 있게 만든 뒤 재실행 (2026-09-29, run 3)

PR #12 는 네 규칙을 MANDATORY 체크리스트로 승격해 셋의 위반을 0으로 만들었지만, 네 번째
("모듈 CSS 의 `font-size` 는 `--text-*` 토큰만")는 4건이 계속 어겼다. 그때 찾은 원인은 모델이 아니라
**픽스처**였다 — `memo-sandbox` 에는 `globals.css` 가 아예 없어 참조할 토큰 집합이 존재하지 않았다.
즉 그 규칙은 이 저장소에서 **지킬 수가 없었고**, run 1·2 의 그 위반 통계는 그만큼 아티팩트였다.

### 무엇을 바꿨나

1. **픽스처**(팩토리 저장소 밖, `memo-sandbox` 커밋 `7e09bb7`): 보일러플레이트 기준선 위에
   `globals.css` 에 토큰 5개(`--text-caption/body/sub/title/display`)를 두고 `layout.tsx` 에서 불러오고,
   **기존 `page.module.css` 의 리터럴 3개를 그 토큰으로 바꿨다.** 토큰만 정의하고 기존 코드는 리터럴로
   두면 "가이드를 따를까, 주변 코드를 따를까"라는 다른 질문이 되므로 픽스처를 **일관되게** 만든 것이다.
   이전 상태는 `run2plus` 브랜치로 보존.
2. **리뷰어 프롬프트**(`scripts/sdk_ticket_review.py`): "diff 가 없는 것을 판정하지 말라" 는 두 줄.
   이미 규칙대로인 채 손대지 않은 코드와 테스트만 바꾼 diff 는 `violated` 가 아니라 `na` 다. PR #11 의
   #99065 오판(테스트만 바뀐 커밋을 날짜 규칙 위반으로 신고)이 그 근거다.

### 결과 — 같은 4건, 위반 0

| 티켓 | run 1 (검색만) | run 2 (체크리스트 승격) | run 3 (+토큰 존재) |
|---|---|---|---|
| 개수 표시 | 1 (font) | 1 (font) | **0** |
| 카드 UI | 1 (`align-self`) | 1 (font) | **0** |
| 푸터 | 2 (미디어 쿼리 1개, font) | 1 (font) | **0** |
| 태그 | 2 (font ×2, 보이는 label) | 1 (font) | **0** |
| **합계** | **6** | **4** | **0** |

- 리뷰어가 **네 건 모두에서 "Font Size = Design Token" 을 `ok`** 로 판정했다. 함께 `ok` 로 나온 것들:
  "미디어 쿼리 최소 2개"(카드 UI·푸터), "모든 input 에 보이는 label"(태그), data-testid, CSS 순수 선택자.
- `search_guide` 는 **1/4**(개수 표시만 1회). 나머지 셋은 검색 없이 지켰다 — 주입된 체크리스트 한 줄이
  실제로 행동을 바꾼다는 뜻이고, PR #12 의 "체크리스트는 검색을 유도하는 목차가 아니라 검색을
  대체하는 답" 이라는 관찰과 같은 방향이다.
- 4/4 완료, 평균 $0.96 / 109s / 19 tool calls. 자체 CI 요청을 받은 두 건(#99084·#99085)은 단위 테스트·
  빌드 PASS.

### 판정

**"자주 어기는 규칙을 항상 주입되는 체크리스트에 한 줄 올린다"는 네 규칙 모두에서 확인됐다.** 남아
있던 한 칸은 모델의 실패가 아니라 규칙이 전제하는 것이 저장소에 없던 문제였고, 그 전제를 만들자
같은 티켓이 같은 프롬프트로 규칙을 지켰다.

여기서 얻은 일반 교훈: **규칙이 참조하는 대상(토큰 파일·공용 헬퍼·설정)이 저장소에 없으면 그 규칙은
프롬프트를 아무리 손봐도 지켜지지 않는다.** 규칙을 추가할 때는 그것이 가리키는 것이 프로젝트
템플릿에 있는지 같이 확인해야 한다 — 실제 프로젝트는 `jang2su-prototype` 에서 시작해 `globals.css` 가
있으므로 이 문제가 안 보였다.

⚠️ 한 번씩 돌린 4건이고 모델 변동성은 남는다. 방향은 세 런에 걸쳐 단조롭게(6 → 4 → 0) 줄었다.

## 워크스페이스 전송 — 실행기를 다른 인스턴스로 옮길 수 있게 하는 한 가지 (2026-09-28)

**왜.** 지금까지 컨테이너는 호스트의 클론을 **같은 절대 경로로** 바인드 마운트했다
(`-v /Users/…/ticket_12/main:/Users/…/ticket_12/main`). 로컬에서는 가장 싸고 빠르지만,
바인드 마운트는 그 디렉터리가 있는 기계에만 존재하므로 **도커 데몬이 로컬이어야 한다.**
즉 동시 실행 수는 그 한 대의 자원에 갇힌다. 개발자 100명이 각자 프로젝트를 돌리는 형태로
가려면 컨테이너가 임의의 인스턴스에서 떠야 하고, 그 전제가 이 절이다.

`sdk_executor/workspace.py` 의 `WorkspaceTransport` 가 두 가지를 같은 코드 경로로 처리한다.

| | `bind` (기본 · 로컬) | `volume` (플리트) |
|---|---|---|
| 컨테이너가 보는 경로 | 호스트 경로 그대로 | `/workspace` 고정 |
| 워크스페이스 전달 | 바인드 마운트(복사 없음) | 이름 있는 볼륨에 `docker cp` 로 시딩 |
| 결과 회수 | 없음 — 호스트 파일이 이미 그것 | `git diff --cached --binary` **패치 한 장** |
| `node_modules` | 호스트 디렉터리에 | 볼륨 안에 남고 오가지 않음 |
| 도커 데몬 | 로컬이어야 함 | **어디든** (`FACTORY_SDK_SANDBOX_DOCKER_HOST` → 모든 호출에 `-H`) |

로컬 기본값은 `bind` 라 프로젝트 두세 개짜리 개발 환경의 동작은 한 글자도 바뀌지 않는다.
`FACTORY_SDK_WORKSPACE_TRANSPORT=volume` 이 프로덕션 분기다.

### 경계를 넘는 것은 패치뿐

컨테이너에서 나오는 것은 패치 텍스트이고, 들어가는 것은 클론과 `npm` 캐시뿐이다. 그래서

- **자격증명이 워커에 없다.** 커밋·푸시는 컨트롤 플레인(팩토리)이 계속 자기 클론에서 한다.
  워커 인스턴스에 저장소 푸시 권한을 주지 않아도 된다 — 100대로 늘릴 때 가장 중요한 성질이다.
- **호스트 경로가 컨테이너에 새지 않는다.** 모델이 보는 경로는 항상 `/workspace/…`.
  모델이 호스트 경로를 되돌려 말하면 `resolve_path` 가 번역해 준다(관용).
- **잡음이 돌아오지 않는다.** `git add -A` 가 `.gitignore` 를 지키므로 `node_modules`·`.next` 는
  패치에 들어가지 않는다. 상한(`FACTORY_SDK_WORKSPACE_MAX_PATCH`, 기본 4M자)을 넘으면 실패시킨다 —
  그 크기는 티켓이 아니라 생성 데이터가 추적되고 있다는 신호다.

### 두 가지 함정 (둘 다 실측으로 밟았다)

1. **소유권.** `docker cp` 는 호스트의 uid 를 숫자로 보존한다. macOS 에서 501 로 들어간 파일을
   이미지의 `node`(1000) 가 쓰려 하면 첫 쓰기에서 EACCES 다. 그래서 시딩 컨테이너가 복사 후
   root(`--cap-add CHOWN`)로 `chown -R` 을 돌린다 — `node_modules` 가 아직 없어 트리가 작은 그 시점에.
2. **볼륨의 주인.** 의존성 설치 컨테이너가 **태스크 컨테이너보다 먼저** 같은 볼륨을 마운트해야
   하므로, 볼륨 수명은 `SandboxContainer` 가 아니라 **호출자**(`app/services/sdk_phase.py`)가 쥔다.
   시딩 실패는 phase 실패로 보고한다 — 빈 워크스페이스에서 돌면 모델 실패와 구분되지 않는다.

또 `volume` 모드에서는 호스트의 `node_modules` 상태가 아무 의미가 없다(볼륨은 매번 새로 시작한다).
그래서 `needs_install(volume_mode=True)` 는 항상 설치한다. `npm` 캐시 볼륨이 그 비용을 흡수한다
(실측 첫 설치 8s, 이후 캐시).

### 실측 (2026-09-28, 로컬 도커)

- 플럼빙 e2e(모델 없음): 볼륨 시딩 → 컨테이너 안에서 `id -un`=`node`, DNS 없음(`NO-DNS`) →
  추적 파일 수정·새 파일·`node_modules` 쓰기 → 패치 **392자 1장** 회수(무시 파일 없음) →
  호스트 클론에 적용(`M page.tsx`, `?? components/`) → 볼륨 삭제 확인.
- 실제 티켓 1건(#99073, memo-sandbox): `volume` 모드로 파이프라인 끝까지 — 볼륨 시딩 **0.3s**,
  볼륨 안 `npm ci` **6.4s**, 모델 14턴/13 도구/105.7s, 패치 **6,271자 1장** 적용(실패 0),
  커밋 `0d28ee7f` 푸시, post-commit 단위 테스트·빌드 PASS, 로컬 배포 PASS, 볼륨·컨테이너 잔여 0.
- ⚠️ `volume` 모드에서는 호스트 클론에 `node_modules` 가 없다. post-commit 파이프라인이 자기 설치
  단계를 갖고 있어 그대로 통과하지만(실측 5s), 그 설치는 `bind` 모드에는 없던 **추가 비용**이다.
  파이프라인까지 컨테이너로 옮기면 사라진다.

### 남은 것 (이 PR 범위 아님)

- **원격 데몬 실증**: `-H` 경로는 argv 단위로 테스트했지만 실제 다른 인스턴스로 띄운 실측은 없다.
- **티켓 선점 원자화**: 워커를 여러 대 두려면 컨트롤 플레인이 `UPDATE … WHERE status=REGISTERED`
  같은 원자적 클레임을 써야 한다. 지금은 SELECT 후 커밋이라 두 인스턴스가 같은 티켓을 집는다.
  스케줄러가 프로세스에 묶여 있는 것(잡 중복)도 같은 층의 문제다.
- 프로젝트별 영구 볼륨으로 `node_modules` 를 티켓 간에 재사용하는 것.

## 규칙 리뷰를 파이프라인 단계로 — 보고 전용, 기본 off (2026-09-29)

PR #11 의 리뷰어는 스크립트로만 돌았다. 그 스크립트로 세 번 계측했고(run 1~3), 그 결론이 가이드
승격(#12)과 픽스처 수정(#17)을 낳았다. 이제 **같은 판정**을 티켓 파이프라인에서도 한다.

### 판정은 한 곳에만 있다

`app/services/rule_review.py` 로 본체를 옮기고 `scripts/sdk_ticket_review.py` 는 그 CLI 가 됐다.
이유는 하나다 — **파이프라인이 계측과 다르게 판정하면 docs 의 숫자가 돌아가는 시스템을 설명하지
못한다.** `tests/test_rule_review_pipeline.py` 의 마지막 테스트가 두 모듈의 함수 객체가 **같은
것**인지(복사본이 아닌지)까지 확인한다.

⚠️ 그래서 몽키패치는 서비스 모듈에 걸어야 한다. 스크립트가 재수출한 이름에 걸면 서비스 내부 호출은
원본을 그대로 쓴다(PR #6 의 싱글턴 재수출과 같은 함정 — 실제로 이 이관에서 테스트 2건이 그걸로 깨졌다).

### 두 가지 결정

- **기본 off** (`FACTORY_RULE_REVIEW=on` 으로 켠다). 티켓당 모델 호출 한 번이고 실측 $0.3~0.4 이므로
  상시 비용을 기본값으로 만들지 않는다. 모델은 `FACTORY_RULE_REVIEW_MODEL`(기본 sonnet).
- **보고 전용.** Code Hygiene 과 같은 급으로, 파이프라인을 실패시키지 않고 배포를 미루지 않고 티켓을
  만들지 않는다. 근거: #11 에서 리뷰어가 **테스트만 바뀐 diff 를 위반으로 신고**하는 것을 실측했다
  (#17 이 프롬프트로 고쳤지만 변동성은 남는다). 틀린 차단 게이트는 놓친 지적보다 비싸다.
  리뷰 실패(SDK 미설치·모델 오류·타임아웃)는 전부 `SKIP` 으로 떨어지고 티켓에 영향이 없다.

diff 기준은 Code Hygiene 과 같이 **티켓의 작업 커밋**이다 — 파이프라인은 자동 "Update project
structure" 커밋 뒤에 도므로 HEAD 의 단일 커밋 diff 는 그 캐시 파일뿐이다. 결과는 계측 스크립트와 같은
자리(`ai_outputs/sdk_reviews/ticket_<id>.json`)에 쓰여서 `sdk_ticket_metrics.py` 가 그대로 조인한다.

### 요약 줄

```
- Rule Review: clean (5 rule(s) checked)
- Rule Review: 2 violation(s) — Font Size = Design Token; Responsive Design
```

## 도구 실행 백엔드 — 도커가 없어도 SDK 를 쓴다 (2026-10-01)

여태 SDK 경로는 **도커를 요구**했다. 그래서 저장소 기본값이 `cli` 였고, 도커가 없는 호스트에서는
실행기 전체가 CLI 로 돌았다. 그게 과잉이었다 — 컨테이너가 주는 것은 **격리 하나**이고, SDK 가 주는
나머지는 도커와 아무 상관이 없다:

- 모델이 쓸 수 있는 도구가 **이 저장소에 적힌 다섯 개**뿐이라는 것(내장 도구 전면 차단)
- 온디맨드 기억 도구(`search_guide`/`similar_cases`) — 가이드 60만 자 문제의 해법 자체
- **도구 호출 단위 계측**(이름·입력·오류·비용·턴) — 이 문서의 모든 실측이 여기서 나왔다
- 턴·예산 상한, 그리고 디스크의 조상 `CLAUDE.md` 를 읽지 않는 프롬프트(실측 6.4만 토큰 세금 제거)

그래서 도커가 없으면 **백엔드만** 내려가고 실행기는 그대로 SDK 다.

| | 컨테이너 백엔드 | 호스트 백엔드 |
|---|---|---|
| 도구 실행 위치 | `docker exec`(네트워크 0, 읽기 전용 루트) | 팩토리와 같은 기계 |
| 격리 | 있음 | **없음** (CLI 경로와 동일한 수준) |
| 경로 차단 | `resolve_path` | `resolve_path`(동일) |
| 타임아웃 | 컨테이너 안 `timeout -s KILL` | 프로세스 그룹 `killpg` |
| 출력 상한 | 동일 | 동일 |
| `node_modules` | 의존성 컨테이너가 설치 | **호스트 prewarm**(기존 경로) — 해석된 백엔드 기준(`auto`+도커 없음 포함), ticket-execution-flow.md "의존성 선설치" 절 |
| 모델이 보는 것 | 도구 5개 | 도구 5개(`run` 설명만 다름) |

선택은 `FACTORY_SDK_BACKEND`: `auto`(기본, 도커가 응답하면 컨테이너) / `container`(격리 필수 — 도커가
없으면 **실패**) / `local`(항상 호스트).

판정은 **데몬에 물어서** 한다(`docker version --format {{.Server.Version}}`, 60초 캐시). 바이너리
존재 여부로는 안 된다 — Docker Desktop 이 설치돼 있지만 꺼져 있는 경우가 흔하고, 그건 `docker create`
에서야 터져서 티켓이 이미 몇 분 진행된 뒤다.

⚠️ **거짓말을 하지 않는 것이 요구사항이다.** 호스트 백엔드에서는 네트워크가 **있다**. 그래서 `run`
도구 설명이 백엔드에 따라 바뀐다 — 컨테이너에서는 "네트워크 없음", 호스트에서는 "네트워크는 있지만
패키지 설치는 금지(package.json 만 수정)". 모델에게 없는 제약을 말하면 실패 원인을 잘못 보고한다.
격리 없음은 기동 경고 로그와 이벤트 로그의 `isolated: false` 에도 남는다.

### 기본값이 `sdk` 로 바뀌었다

`FACTORY_EXECUTOR_MODE` 기본값이 `cli` → **`sdk`**. 도커 유무로 실행기가 갈리지 않으므로 더 이상 보수적일
이유가 없다. `cli` 는 명시적으로 지정할 때만 쓴다(티켓 실행 외 phase 31개는 그대로 CLI 경로다 —
가이드 요약, 티켓 생성, 사양서, 브라우저 테스트, 코드 리뷰, 대화하기 등).

### 실측 (2026-10-01)

- 플럼빙 e2e(모델 없음, 호스트 백엔드): 경로 차단(절대·상대 모두), write→read, `list_dir`,
  `exec`, 출력 절단(2,026자로 잘림), 타임아웃 2초에 종료 + **프로세스 그룹까지 정리**(`sleep 30` 잔여 0),
  `git commit` — 전부 통과.
- 실제 티켓 1건(#99088, `FACTORY_SDK_BACKEND=local`, `FACTORY_EXECUTOR_MODE` 미지정): **컨테이너 0개**로
  26턴 / 25 도구 호출 / 116.6s / $0.95 에 완주, 커밋 `3104969`. 이벤트 로그에 `mode=sdk`,
  `backend=local`, `isolated=false` 가 기록됐고, 의존성은 **호스트 prewarm 3.2초**로 처리됐다
  (컨테이너 설치 분기가 꺼지고 기존 경로가 돌았다는 확인).
- 도구 오류 1건은 `grep` 이 일치 없음으로 exit 1 을 낸 것 — 기존 동작(비정상 종료를 오류로 보고)이고
  백엔드와 무관하다.

## 하드닝 — 읽기 전용 루트 + tmpfs, 그리고 gVisor 훅 (2026-09-29)

컨테이너는 이미 네트워크가 없고(`--network none`), 능력이 없고(`--cap-drop ALL`), 권한 상승이 막혀
있고, 비루트로 돌고, 마운트가 하나였다. 남아 있던 쓰기 가능 표면은 **이미지 자신**이다 — 모델이
`/usr/local/lib` 나 `/etc` 에 무엇이든 쓸 수 있었고, 그 변경은 같은 컨테이너의 다음 도구 호출에
그대로 남는다(컨테이너 수명 = 티켓 수명이므로 티켓 내내).

### 무엇을

- `--read-only` 루트 파일시스템 (기본 **on**, `FACTORY_SDK_SANDBOX_READONLY=off` 로 되돌림)
- 도구 체인이 워크스페이스 밖에 써야 하는 곳만 **tmpfs**: `/tmp`, `/home/node`
  (`FACTORY_SDK_SANDBOX_TMPFS`, 크기 `FACTORY_SDK_SANDBOX_TMPFS_SIZE`, 기본 512m). 컨테이너와 함께 사라진다.
- `FACTORY_SDK_SANDBOX_RUNTIME=runsc` → `--runtime runsc`. 남은 공유 자원인 **커널**을 gVisor 로 넘기는
  훅이다.
- 태스크 컨테이너와 **의존성 컨테이너 둘 다** 같은 스위치를 읽는다 — 한쪽만 하드닝하면 약한 쪽이
  실효 수준이 된다. 의존성 컨테이너는 네트워크(bridge)가 필요하지만 그것과 읽기 전용 루트는 무관하다.

⚠️ **두 개가 함께 가야 한다.** 읽기 전용만 걸면 `npm ci` 와 jest 가 깨진다 — npm 은
`/home/node/.npm/_logs` 에, jest 는 `/tmp` 에 쓴다. 마운트(워크스페이스, npm 캐시 볼륨)는 읽기 전용
루트와 별개라 계속 쓰인다.

### 실측 (2026-09-29, 로컬 도커, 모델 없는 플럼빙 + 실제 티켓 1건)

실제 흐름 순서 그대로: 의존성 컨테이너(bridge, 읽기 전용) → 태스크 컨테이너(`--network none`,
읽기 전용).

| 검사 | 결과 |
|---|---|
| `touch /usr/local/lib/evil` | `Read-only file system` (거부) |
| `touch /etc/evil` | `Read-only file system` (거부) |
| 워크스페이스 쓰기 | 가능 |
| `/tmp`, `$HOME` 쓰기 | 가능, 둘 다 **tmpfs** 로 마운트 확인 |
| `npm ci` (의존성 컨테이너) | installed, 8.0s |
| `npx tsc --noEmit` | 통과 |
| `npm test`(jest) | 통과 |
| `npm run build`(next) | 통과 |
| `git commit` | 통과 |

⚠️ **gVisor 는 여기서 실증할 수 없다** — macOS Docker Desktop 에는 `runsc` 런타임이 없다. 그래서
`--runtime` 은 argv 수준으로만 고정했고(테스트), Linux 호스트에서 켜 보는 것은 남은 일이다. #13 의
`FACTORY_SDK_SANDBOX_DOCKER_HOST`(`-H`)와 같은 상태다.

### 이 하드닝이 **안** 들어간 곳

1단계 CLI 격리(`app/services/sandbox_runner.py`)는 그대로다. 그 컨테이너 안에서는 Claude CLI 가
`$HOME/.claude` 에 세션 상태를 쓰므로 tmpfs 홈과 함께 별도 실증이 필요하고, 그 경로는 기본 off 인
1단계다. `sandbox_runner` 의 주석이 이제 그 사실과 SDK 경로를 가리킨다.

## 아는 한계 / 다음

- 의존성 준비는 npm 과 Python(pip, `.venv`)을 다룬다. Flutter(pub)는 작업 이미지에 Flutter 가 없어
  다루지 않는다("Python" 절).
- 온디맨드 기억(가이드 검색·유사 사례)은 이제 MCP 서버가 아니라 `tools.py` 에 함수 하나
  더 붙이는 일이다 — 호스트에서 돌므로 팩토리 DB 에 바로 닿는다.
- 3단계 하드닝(gVisor, `--read-only` + tmpfs)은 컨테이너 argv 한 곳(`build_create_args`)
  에만 손대면 된다.
