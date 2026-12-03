# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 🔴 이 파일을 읽는 방법 — 상세는 `docs/architecture/` 에 있다

이 파일은 **Claude CLI 가 매 실행마다 메모리로 자동 로드**한다. 그래서 여기 있는
모든 글자는 그 프로젝트의 모든 티켓·요약·리뷰가 **자기 프롬프트를 조립하기 전에**
치르는 비용이다. 실측(2026-08-31, alpha, `--print --model opus 'say OK'`):

    빈 디렉터리                = 36,407 토큰
    CLAUDE.md(222,067자)만 둠  = 156,704 토큰   → 이 파일 값 = 120,297 (200k 창의 60%)

그래서 서브시스템 상세는 `docs/architecture/` 로 옮겼고 **여기엔 지도만 남긴다.**
각 절의 포인터에 「언제 읽어야 하는가」가 적혀 있으니, **그 조건에 해당하면 먼저
Read 하고 고칠 것.** 값의 근거(실측·사고 이력)가 거기 있어서, 모르고 고치면 되돌린다.

| 무엇을 고치나 | 먼저 읽을 것 |
|---|---|
| `app/services/` 아무거나 | [services-layer.md](docs/architecture/services-layer.md) |
| 티켓 실행·파이프라인 | [ticket-execution-flow.md](docs/architecture/ticket-execution-flow.md) |
| 배포·도메인·Coolify | [deployment.md](docs/architecture/deployment.md) |
| `app/api/` 엔드포인트 | [api-structure.md](docs/architecture/api-structure.md) |
| `app/models/` 컬럼·테이블 | [database-models.md](docs/architecture/database-models.md) |
| 대화하기 | [conversational-ai.md](docs/architecture/conversational-ai.md) |
| 사양서 | [project-spec.md](docs/architecture/project-spec.md) |
| 가이드 템플릿·요약 | [prompt-templates.md](docs/architecture/prompt-templates.md) |
| 지식베이스(RAG) | [rag.md](docs/architecture/rag.md) |
| 디자인 생성·디자인 규율 | [ui-design-generation.md](docs/architecture/ui-design-generation.md) |
| 어드민 프로젝트·스키마 동기화 | [admin-projects.md](docs/architecture/admin-projects.md) |
| dev DB 직접 조작 티켓 | [db-operation-tickets.md](docs/architecture/db-operation-tickets.md) |
| 워크스페이스 경로·클론 | [isolated-workspaces.md](docs/architecture/isolated-workspaces.md) |
| 프로젝트 등록·스택 감지 | [project-intake.md](docs/architecture/project-intake.md) |
| 새 프로젝트 스택(웹앱 / SPA + API / API 만) | [project-stacks.md](docs/architecture/project-stacks.md) |
| 티켓 실행 Docker 격리 | [sandbox-execution.md](docs/architecture/sandbox-execution.md) |
| SDK 분리 실행기 골격 (`sdk_executor/`) | [sdk-executor.md](docs/architecture/sdk-executor.md) |
| 교훈 저장소 (`lessons` 테이블) | [lessons.md](docs/architecture/lessons.md) |
| 브랜치 흐름 (기존 저장소 등록, `ticket/{id}` 브랜치 + PR) | [branch-flow.md](docs/architecture/branch-flow.md) |

🔴 **포인터는 반드시 평범한 마크다운 링크여야 한다. `@docs/…` 를 쓰지 말 것** —
CLI 가 그 구문을 따라가 본문을 통째로 창에 넣는다. 실측: 같은 내용을 `@` 로 가리키면
**160,790 토큰**, 마크다운 링크로 가리키면 **36,985 토큰**이다. `@` 를 쓰면 이 분할이
**아무 일도 하지 않으면서 초록**이 된다.

## Project Overview

Dev Factory is an automated ticket processing system with multi-project support. It uses AI (Claude) to process tickets in isolated git workspaces and manages multiple frontend and backend projects.

**Key Features:**
- **Multi-Project Architecture**: Manage multiple projects (Web/Mobile/API), each with its own repository
- **Project Selector**: Filter tickets and logs by selected project via navbar dropdown
- **Isolated Workspaces**: Each ticket executes in its own git clone to prevent conflicts
- **AI-Powered Execution**: Automated ticket processing with Claude

## Development Commands

### Setup
```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### Running the Server

**Scripts (Recommended)**:
```bash
./start.sh      # Start server in background, logs to file
./stop.sh       # Stop server
./restart.sh    # Restart server
./status.sh     # Check status and recent logs
```

**Manual Run**:
```bash
source venv/bin/activate
python run.py                              # Basic run
uvicorn app.main:app --reload              # Development with hot reload
```

Access the UI at: http://localhost:8888

### Testing
```bash
pytest -q                  # Run all tests
pytest tests/api/          # Run specific test directory
```

### Logs
- **System Log**: `logs/dev_factory.log` (daily rotation, 7-day retention)
- **AI Outputs**: `ai_outputs/` (per-ticket JSON logs)
- **Additional Logs**: `app_logs/` (supplementary application logs)

View logs: `tail -f logs/dev_factory.log`

See [Logging Architecture](#logging-architecture) section for details.

### Maintenance Scripts

야간 가이드 덧붙이기 크론(`update_prompt_templates_from_bugs.py`)은 **은퇴했다** — 가이드는 사람이 관리하고, 티켓에서 배운 것은 교훈 저장소에만 쌓인다([lessons.md](docs/architecture/lessons.md)).

### Directory Structure

```
dev-factory/
├── app/                          # Main application
│   ├── api/                      # API routers (7 files)
│   ├── core/                     # Settings & logging config
│   ├── models/                   # Database models (4 models)
│   ├── services/                 # Business logic (15+ services)
│   ├── prompt_templates/         # AI prompt templates (11 templates)
│   ├── static/                   # Static files (CSS, JS)
│   └── templates/                # Jinja2 HTML templates
├── scripts/                      # Maintenance scripts
├── data/                         # File-based storage
│   ├── admin_locks.json          # Executor lock states
│   └── app_settings.json         # Application settings
├── attachments/                  # Uploaded ticket attachments
├── ai_outputs/                   # AI execution result JSON
├── logs/                         # System logs (rotation)
├── app_logs/                     # Additional application logs
├── tests/                        # Test suite
├── venv/                         # Python virtual environment
├── run.py                        # CLI entry point
└── start.sh, stop.sh, restart.sh # Server management scripts

../factory-workspaces/               # ⚠️ OUTSIDE the repo, on purpose — see below
├── isolated_workspaces/          # Ticket / chat / spec-verify clones
│   └── .structure_cache/         # Project structure cache
└── ci_workspace/                 # CI worker clones
```

**Why the workspaces are not in the repo** (`app/core/workspace_paths.py`): the Claude CLI walks up from its `cwd` and auto-loads every ancestor `CLAUDE.md` as memory. While the clones sat at `<repo>/isolated_workspaces/…`, that walk reached **this file** (154 KB), so every CLI phase — every ticket, of every project — paid ~64k tokens before its own prompt was assembled. Measured on alpha with an empty dir and a one-call `say OK`: `/home/ec2-user/factory-workspaces/_probe` = **48,919** tokens vs `/home/ec2-user/dev-factory/isolated_workspaces/_probe` = **112,838**. That 63,919-token tax (~32% of a 200k window) is what pushed #2834 past the window into `Prompt is too long` while its assembled prompt was well inside every cap.

Root is `<repo parent>/factory-workspaces`, overridable with `FACTORY_WORKSPACES_ROOT`. **Anything that runs the CLI with `cwd=` a clone must anchor there** — `tests/test_workspace_paths.py` asserts the roots are outside the repo, that all four services (`isolated_git_service`, `conversation_service`, `spec_code_verifier`, `ci_worker_service`) share them, and that no `Path("isolated_workspaces")`-style CWD-relative path creeps back in. Paths from `tempfile.mkdtemp()` (browser test, code review, intake, schema registry) are already fine — `/tmp` has no ancestor `CLAUDE.md`. Clones left in the old in-repo location are swept once at startup by `cleanup_legacy_workspaces()` (kept separate from `cleanup_all_workspaces()`, which tests monkeypatch to a tmp dir).

⚠️ **Moving the clones is only half the fix** — a phase that needs no repo at all was running at `os.getcwd()`, which `start.sh` pins to the repo root, so it paid the same tax. `workspace_paths.prompt_only_cwd()` (an empty `<root>/_prompt_only`) is the cwd for every prompt-in/text-out phase: guide + document summaries, recent-ticket summary, ticket generation, DB-op SQL, spec MAP/REDUCE, browser test, RCA classification, health ping. (**Code review no longer belongs here** — it now runs with a repo clone as cwd so the reviewer can Grep/Read real code; see [Code Review](docs/architecture/services-layer.md). The clone is `tempfile.mkdtemp()` = `/tmp`, which has no ancestor `CLAUDE.md`, so there is no token tax.) These carry the **largest prompts in the system** (a 200k-char review diff, a hierarchical spec fold, a 300k-char guide slice), and a guide summary that overflows is the worst of them — it falls back to up to 120k chars of raw guide and hands that to the ticket, which then overflows too. `test_no_cli_phase_runs_at_the_repo_root` fails on any new `cwd=os.getcwd()` in `app/` unless the 3 lines above it explain why with `_ALLOW_REPO_CWD` (today: `analyze_logs_for_issues`, which Reads a factory-relative log path and has no live caller, plus the legacy Stitch design engine).

## Architecture

### Core Application Flow

1. **FastAPI Server** (`app/main.py`): Entry point that wires routers, templates, and scheduler lifecycle. `run.py` is CLI entry.

2. **Lifespan Events**:
   - Startup: Initialize DB → Load settings → Recover stuck tickets → Clean isolated workspaces → Start scheduler
   - Shutdown: Stop scheduler → Clean isolated workspaces

3. **Scheduler** (`app/services/scheduler.py`): APScheduler manages several recurring jobs:
   - **Ticket Executor**: Processes pending tickets every 5 seconds (configurable)
   - **CI Worker**: Every 10 seconds — runs post-commit pipeline steps for completed tickets
   - **Claude CLI Health Check**: Runs every hour (minute=1) via CronTrigger
     - Sends a real prompt to Claude CLI (`ping()`) to verify responsiveness (not just `--version`)
     - On success: Automatically re-registers all FAILED tickets back to REGISTERED
     - On failure: Logs warning and retries next hour — except an **expired login** (`auth`): all instances pause via a 24 h `auth:` gateway cooldown (ended by the next good ping) and Telegram/Slack are told once; the job runs a missed hour on wake (`cli_auth_watch.py`, [ticket-execution-flow.md](docs/architecture/ticket-execution-flow.md) 「프로브」)
   - **Factory PR Apply**: Every 2 min — a merged `factory/t…` PR drains the fleet and restarts the factory on it via `scripts/factory_apply.sh`, rolling back + opening a revert PR if it comes up unhealthy (`factory_apply.py`; replaced the dormant evolution canary; `FACTORY_APPLY=off`)
   - **Immune System Monitor**: Every 30 minutes — L5 system health check
     - ⚠️ **A long queue is not a stalled queue** (`evolution_immune._count_stuck_registered`). The `stale_registered_tickets` alarm used to count `REGISTERED AND created_time < now-30min`, which is wrong twice over: `created_time` never moves when a ticket is re-registered (startup recovery, the hourly FAILED→REGISTERED sweep, conflict retries, WAITING unblock), so one sweep manufactured an instant "N tickets stuck"; and waiting is **normal** — `max_concurrent_executors` (3) caps parallelism and `_busy_repo_keys` serializes same-(repo, branch) tickets, while a single ticket may run the full 30-minute `ai_timeout`, so 6 tickets on one project necessarily leave 5 past the threshold at full throughput. Measured on #3156: "6 tickets stuck in REGISTERED for 30+ minutes" filed against a **100% 1h success rate (6C/0F)** — and the resulting `[Immune]` ticket runs against the factory's own repo, taking a 4th slot to diagnose the backlog it was reporting (the #2834/#2835 → #2837 self-feeding shape). Dwell is now measured from `updated_time`, and the count is 0 unless the executor is unlocked, has a free slot, has had **no ticket start or finish in the window** (the real discriminator), and the ticket's repo is unoccupied. Repo keys come from `TicketExecutor._repo_key` rather than a copy, so the two judgements can't diverge.
   - **Browser Test**: Every 10 minutes — automated E2E verification on deployed dev apps (see Browser Test section)
   - **Code Review**: Every 20 minutes — reviews E2E-verified-but-unreviewed web projects on their **current diff** and files `[CODE REVIEW]` tickets, but **only during the off-peak window 00:00–03:00 KST** and drip-paced by free executor slots (see Code Review section)
   - **Semantic Index Sync**: 60 s after start, then every 10 min — embeds only changed guide units / lessons into the Chroma index beside BM25 (`semantic_search.py`; model bge-m3 — first build takes hours of 2 cores, BM25 until then; `FACTORY_SEMANTIC_SEARCH=off` → BM25 only)
   - **Review Retrospective** (off by default — `FACTORY_REVIEW_RETRO=on` + `FACTORY_REVIEW_RETRO_REPO`): Daily at 04:23 KST — learns from `[CODE REVIEW]` findings the fixer disputed and opens a PR that changes only `code_review_learned.md` (see [services-layer.md](docs/architecture/services-layer.md) 「야간 리뷰 회고」)
   - **Question Attachment Cleanup**: Daily at 03:07 KST — deletes attachment files for questions older than 30 days (Q&A row preserved)
   - **Chat Attachment Cleanup**: Daily at 03:11 KST — deletes persisted 대화하기 attachment files older than 30 days by file mtime (conversation/message rows preserved); attachments are now up to 500 MB each, so this TTL sweep reclaims disk

### Isolated Workspace System

티켓별 격리 클론과 프로젝트 구조 문서 → **[docs/architecture/isolated-workspaces.md](docs/architecture/isolated-workspaces.md)**

⚠️ `isolated_git_service.py` 나 워크스페이스 경로를 고치기 전에.

### Sandbox Execution (티켓 실행기의 Docker 격리)

`FACTORY_SANDBOX_MODE=docker` 면 티켓 실행 phase 가 티켓별 일회용 컨테이너(워크스페이스 하나만 마운트, egress 는 모델 API 허용 목록 프록시뿐, 자격증명 env 허용 목록) 안에서 돈다 → **[docs/architecture/sandbox-execution.md](docs/architecture/sandbox-execution.md)**

⚠️ `sandbox_runner.py`·`docker/`·`scripts/sandbox.sh` 나 `_run_phase_via_pty` 의 command/env 조립을 고치기 전에. 대화하기·Q&A CLI 는 별도 스위치 `FACTORY_SANDBOX_CHAT=docker`(전용 네트워크, DB 는 `factory_ro_p{id}` 만 통과시키는 MySQL 중계기로만). ⚠️ `--network none` 으로 "시작"할 수 없는 이유가 거기 있다 — CLI 는 모델 API 에 닿아야 한다.

### SDK Executor (다음 세대 실행기 골격 — 루프는 호스트, 도구는 `--network none` 컨테이너)

`sdk_executor/` 는 Claude Agent SDK 로 모델 루프를 호스트에서 돌리고, 모델의 모든 도구 호출(명령·파일)을 네트워크가 전혀 없는 컨테이너에서 실행한다. 1단계 CLI 격리와 정반대 분할이라 프록시 없이 리터럴 `--network none` 이 성립한다 → **[docs/architecture/sdk-executor.md](docs/architecture/sdk-executor.md)**

⚠️ `sdk_executor/`·`app/services/sdk_phase.py` 를 고치기 전에. `execute_ticket` 은 **기본으로 이 경로**로 돈다(`FACTORY_EXECUTOR_MODE=cli` 로 되돌림). 도구 실행 백엔드는 `FACTORY_SDK_BACKEND`(기본 auto) — 도커가 응답하면 격리 컨테이너, 없으면 **호스트에서 실행**(격리 없음, CLI 경로와 같은 수준)이고 실행기는 그대로 SDK 다. `container` 로 지정하면 도커가 없을 때 실패한다. 두 경로 모두 `_run_execute_phase` 한 곳을 지나 `PTYPhaseResult` 를 돌려준다. 워크스페이스는 기본 `bind`(호스트 클론을 그대로 마운트, 로컬)이고 `FACTORY_SDK_WORKSPACE_TRANSPORT=volume` 이면 볼륨에 시딩하고 패치만 돌려받는다 — 그때만 도커 데몬이 다른 인스턴스여도 된다(`FACTORY_SDK_SANDBOX_DOCKER_HOST`).

### Project Stacks (새 프로젝트를 무엇으로 만드나)

새로 만들 때 웹앱(Next.js) / SPA + API(TS: Fastify + Vite React) / API 만(SPA + API 에서 "웹 화면 제외", 언어 TS 또는 Python/FastAPI — Python CI 는 자기 이미지, 배포는 호스트 venv)을 고르고 `projects.stack` 에 남긴다 — Next.js 전용 동작(가이드·보일러플레이트)은 `project_type` 이 아니라 스택으로 가른다 → **[docs/architecture/project-stacks.md](docs/architecture/project-stacks.md)**

⚠️ `app/core/stacks.py`·`guide_config.json` 의 `stacks` 조건·`github_service.create_branch_from_template` 을 고치기 전에. NULL 스택 = 타입의 옛 의미(web = nextjs).

### Project Registration Intake (등록 저장소 검사 → 0티켓 Next.js 배포)

프로젝트 등록 시 스택 감지·빌드 검사·이관 티켓 생성 → **[docs/architecture/project-intake.md](docs/architecture/project-intake.md)**

⚠️ `project_intake_service.py`·`stack_detector.py` 를 고치기 전에.

### Deployment Architecture (Dev vs RC vs Prod)

dev/rc/prod 3단 배포, 도메인·DB 매핑, 배포 실패 복구 → **[docs/architecture/deployment.md](docs/architecture/deployment.md)**

⚠️ `cd_client_service.py`·`coolify_service.py`·`deploy_failure.py` 를 고치기 전에. ⚠️ RC 는 PROD RDS 를 쓴다 — DROP 경로를 만지면 특히. ⚠️ `CD_MODE=local` 이면 Coolify 에 닿는 모든 진입점(스케줄러 잡·warm-up·배포 키·삭제 정리)이 `deploy_mode.coolify_enabled()` 로 꺼진다 — 브라우저 검수는 꺼지지 않고 로컬 배포를 검수한다(`browser_test_target()`) — AWS 없는 로컬에서 필수(문서의 "로컬 모드" 절).

### Ticket Execution Flow

티켓 실행 전 과정 — 프롬프트 조립, 실패 분류, 커밋·푸시, post-commit 파이프라인 → **[docs/architecture/ticket-execution-flow.md](docs/architecture/ticket-execution-flow.md)**

⚠️ `ticket_executor.py`·`claude_service.py`·`post_commit_pipeline.py` 를 고치기 전에. ⚠️ 팩토리 자신(`FACTORY_PROJECT_ID`, `identity.is_factory_project` 하나뿐)의 티켓은 **PR 로만** 끝난다(`factory_pr.py`) — 실행 중인 브랜치 푸시·CI·배포(pull+재시작) 없음. 열린 팩토리 PR 은 `factory_verify.py` 가 격리 컨테이너(내부망+일회용 MySQL)에서 테스트·기동·도구 없는 리뷰 후 PR 코멘트로 판정한다(이미지: `scripts/sandbox.sh build`). 사람이 머지한 팩토리 PR(검증 ✅·"사람 필수 확인" 라벨 없음)은 `factory_apply.py` 가 함대 드레인(강행 없음, 시간 초과면 미룸) 뒤 `scripts/factory_apply.sh` 로 재기동해 적용하고, 헬스·스모크 실패면 이전 커밋으로 되돌리고 그 커밋을 막은 뒤 revert PR 을 연다 — 앞쪽에 연속된 팩토리 PR 머지만, 사람 커밋이 끼면 거기서 멈춘다. ⚠️ **모든 모델 호출은 LLM 게이트웨이(`llm_gateway.py`)를 지난다** — CLI phase 는 `PTYPhaseSession.run()`, SDK 는 `sdk_phase`·`rule_review`, 대화하기 턴은 `stream_turn` 이 직접 `llm_gateway.call()`, 일회성 `claude --print` 는 `llm_gateway.oneshot_text()`. 호출 원장(`llm_calls`), 함대 공유 레이트리밋 쿨다운(티켓 선점도 멈춤), 전역 동시 호출 상한(`FACTORY_LLM_MAX_INFLIGHT`, 기본 off). 호출마다 Langfuse span 하나(`llm_trace.py`, `LANGFUSE_*` 가 있을 때만, 티켓별 한 트레이스 — `scripts/langfuse_local.sh`; 키는 저장소 밖 `~/.factory/langfuse.env`, 모델이 도는 자식 env 에서는 `strip_trace_env`; CLI 자신의 도구·모델 요청 span 은 `handle.cli_env()` 의 TRACEPARENT 로 그 아래에 붙고, 호출마다 발급한 토큰(쓰기 범위 = 그 티켓 trace)으로 팩토리 수신기 `/internal/otel/v1/traces` 를 거쳐 간다 — CLI 가 Langfuse 로 직접 보내지 않고, 수신기는 보내는 쪽을 적대적이라 가정해 루프 밖에서 파싱한다; Docker 샌드박스 안 CLI 는 그 한 경로만 넘기는 span 중계기 `factory-otel-relay` 를 거친다). 새 호출 경로는 `tests/test_llm_gateway.py` 커버리지 테스트가 막는다(함수 단위 — 명령에 `claude` 가 든 프로세스 실행은 목록에 있어야 한다; `scripts/` 도 검사, 예외 없음). ⚠️ 규칙 대조 리뷰(`rule_review.py`)는 파이프라인 단계이면서 계측 스크립트와 **같은 판정**을 쓴다 — 기본 off(`FACTORY_RULE_REVIEW=on`, 티켓당 약 $0.3~0.4)이고 보고 전용이다. ⚠️ 선점마다 `run_generation` 이 올라 옛 실행의 커밋·push·부수효과를 막는다(`run_fence.py`), 끊긴 실행은 일지·스냅샷(기본 `~/.factory/snapshots.git`, `FACTORY_SNAPSHOT_STORE`)·대화로 이어 간다(`ticket_resume.py`, 기본 off `FACTORY_TICKET_RESUME=on`) → 같은 문서. ⚠️ 티켓 선점은 **조건부 UPDATE + 임대**다(`ticket_claim.py`) — 실행기 인스턴스를 둘 이상 띄울 수 있게 한 장치이므로, 선택 루프의 상태 변경 순서를 되돌리지 말 것. 스케줄러 중복은 `FACTORY_ROLE`(기본 `all`)로 나눈다 — `scheduler` 는 싱글턴 잡(CI 워커·검수·모니터·정리)만, `worker` 는 공유 큐(티켓 + CI 워커)만 등록한다(`instance_role.py`). CI 요청도 티켓과 같은 조건부 UPDATE + 임대로 선점하므로(`ci_claim.py`) 파이프라인은 워커 수만큼 퍼진다. 같은 호스트에 여러 인스턴스면 기동 청소가 형제의 살아 있는 워크스페이스·컨테이너를 지우지 않게 살아 있는 클레임/워커 라벨로 건너뛴다.

post-commit 의 install/test/build·knip·Batch E2E 는 Node 프로젝트면 `ci_sandbox.py` 컨테이너에서 돈다(**Flutter 는 격리 없이 macOS 호스트** — `flutter_host_ci.py`, 툴체인 없으면 인프라 오류)(`FACTORY_CI_BACKEND` auto|container|local; 테스트·빌드 `--network none`, 호스트 env 미전달, `.git` 읽기 전용) → 같은 문서의 "CI 샌드박스" 절. ⚠️ install 컨테이너가 쓴 `node_modules` 에서 실행하는 단계를 호스트로 되돌리지 말 것 — postinstall 이 심은 바이너리가 팩토리 env 로 실행된다(실측 재현). 티켓 실행 전 prewarm 도 같은 원칙 — **모델 도구가 도는 곳에서** 설치한다(`dependency_prewarm_service.install_location`, 해석된 백엔드 기준).

큐 길이 기준 자동 확장(`autoscaler.py`, 기본 off — `FACTORY_AUTOSCALE=on`, 싱글턴 잡)은 모든 인스턴스의 하트비트 레지스트리(`worker_registry.py`, `worker_instances`)를 보고 워커를 띄우거나 **드레인**(클레임 중단 → 끝나면 스스로 종료)한다 → 같은 문서의 "큐 길이 기준 자동 확장" 절. ⚠️ 수요는 행 수가 아니라 **서로 다른 비점유 (저장소, 브랜치) 수** / 슬롯이다. ⚠️ 로컬 배포(`CD_MODE=local`)는 `local_deployments` 테이블의 **호스트 서비스**다 — (host, port) 유니크가 포트 예약, 같은 호스트의 어느 인스턴스든 중지·교체, 어떤 인스턴스의 종료도 앱을 내리지 않는다 — 팩토리 재기동과 무관하게 유지(deployment.md). ⚠️ 배포된 앱은 모델이 쓴 코드다 — web 은 컨테이너에서 돌고(`FACTORY_DEPLOY_BACKEND`, 기본 auto) 호스트 백엔드도 env 허용 목록만 받는다. `os.environ.copy()` 로 되돌리지 말 것. ⚠️ 로컬 모드의 dev DB 는 팩토리 MySQL 의 최소 권한 사용자 `factory_app`(`p%\_db`·`p%\_t%\_test` 만) — 비밀번호는 팩토리 DB(`platform_secrets`)에 공유(체크아웃별 파일은 서로 비밀번호를 뒤집었다), 기동 시 `local_app_db.setup()` 이 `CDClient.ENV_CONFIG["dev"]` 를 교체하고 앱에 `DB_*`/`DB_NAME` 을 주입한다(deployment.md). 대화·질문 코드 모드는 프로젝트별 계정 `factory_ro_p{id}`(그 `p{id}_db` 의 SELECT/SHOW VIEW 만, 사용마다 자기 `SHOW GRANTS` 로 검증·수리)만 받고, CLI env 는 허용 목록(`model_cli_env`)이다 — 단 호스트 CLI 라 디스크의 비밀 파일은 여전히 읽히므로 경계가 아니다. ⚠️ 호스트 전체 복구·스윕(기동·종료)은 호스트 주인(scheduler/all)만 — 워커가 하면 형제의 클론·스케줄러의 작업을 지운다. ⚠️ `ticket_claim.claim_lock` 은 **전용 커넥션**에서 잡고 푼다 — 세션으로 잡으면 commit 뒤 다른 커넥션에서 RELEASE 가 돌아 락이 한 워커에 영구히 붙는다(실측).

### DB Operation Tickets (system-side dev-DB execution)

`category=db_operation` 티켓이 dev DB 를 직접 조작하는 경로와 가드레일 → **[docs/architecture/db-operation-tickets.md](docs/architecture/db-operation-tickets.md)**

⚠️ `db_ops_service.py` 를 고치기 전에.

### Data Migration (테이블 단위 데이터 복사)

**Purpose**: copy a **single table's data** between two `p{id}_db` schemas via an UPSERT, from the project settings page. Two directions are supported (both surfaced in the **마이그레이션** tab of `/project/settings/{name}`, above Logs):

1. **같은 프로젝트 dev → prod** (PR #104): 이 프로젝트의 dev(BETA RDS) 테이블을 prod(PROD RDS)의 같은 테이블로 복사. dev 개발 데이터를 prod로 올릴 때.
2. **다른 프로젝트 dev → dev** (PR #110): **같은 `repository_url`을 공유하는 서로 다른 프로젝트**끼리(예: 템플릿 `jang2su-prototype` 파생 프로젝트들) dev DB의 같은 테이블을 복사. prod는 개입하지 않음. 같은 코드베이스를 공유하는 프로젝트 간 데이터 이관·시드용.

- **Service**: `app/services/db_migration_service.py` (`DbMigrationService.migrate_table`) · **API**: `app/api/db_migration.py` · **UI**: `project_settings.html` 마이그레이션 탭 · **Tests**: `tests/test_db_migration_service.py`. 접속/스키마 규약은 `DbOpsService`와 동일(`CDClient.ENV_CONFIG` + `p{id}_db`); env(dev/prod)와 project_id를 인자로 받는다는 점만 다름.
- **UPSERT**: `INSERT ... ON DUPLICATE KEY UPDATE` — 같은 PK는 출처 값으로 갱신, **대상-only row는 보존**. `ON DUPLICATE KEY UPDATE`의 SET 절에서 유니크키 컬럼은 제외(다른 유니크키로 매칭된 row의 1062 충돌 방지). 적재 중 `FOREIGN_KEY_CHECKS=0`(대상 세션 한정), 실패 시 롤백. before/after count를 결과로 반환.
- **방향 가드** (`migrate_table`): `(dev→prod, 같은 pid)` **또는** `(dev→dev, 다른 pid)` 만 허용. prod를 출처로 쓰거나, dev→dev를 같은 pid로 하거나, dev→prod를 다른 pid로 하는 것은 거부(ValueError). **dev→dev는 API 레이어에서 두 프로젝트의 `repository_url` 동일성을 서버측 재검증**(`_assert_same_repo`, UI 필터만 믿지 않음 → 불일치 400).
- **스키마 드리프트 방어 (DML-only, no DDL)**: 공통 컬럼만 복사하고 대상에 없는 컬럼은 skip(결과에 `skipped_columns`). **대상에 테이블 자체가 없으면 거부**(에러) — 이 기능은 데이터만 옮기고 **테이블을 만들지 않음**(스키마 생성은 각 프로젝트 앱 배포의 `lib/db.ts` `ensureSchema()`로만; `DbOpsService`와 동일 원칙). UI는 대상에 없는 출처 테이블 버튼을 **비활성화 + "대상에 없음" 안내**해 클릭 전에 차단.
- **API**: `GET /api/db-migration/tables/{pid}`(dev/prod 양쪽 테이블+row수), `GET /api/db-migration/sibling-projects/{pid}`(같은 repo·active·self 제외 = dev→dev 대상 후보), `POST /api/db-migration/migrate`(`source_project_id`/`dest_project_id` 미지정 시 그 프로젝트 dev→prod 하위호환).
- **UI 모델**: 마이그레이션 탭 상단 "복사 대상" 라디오(`이 프로젝트 prod` / `다른 프로젝트 dev`). **좌측 = 항상 현재 프로젝트 dev(출처, 클릭)**, 우측 = 대상(prod 또는 드롭다운으로 고른 형제 프로젝트 dev, 읽기전용). 즉 현재 프로젝트가 언제나 **출처(export)** 이고, dev→dev에선 드롭다운으로 **대상(import)** 프로젝트를 고른다.

### Admin Projects (DB-reference: managing another project's data)

어드민 프로젝트(타 프로젝트 DB 참조)와 스키마 동기화 → **[docs/architecture/admin-projects.md](docs/architecture/admin-projects.md)**

⚠️ `db_source_project_id` 관련이나 `[Admin Sync]`·`[Source Schema]` 경로를 고치기 전에.

### Conversational AI (대화하기)

대화하기 — SSE 스트리밍, 무음 구간 하트비트, 티켓 등록 게이트 → **[docs/architecture/conversational-ai.md](docs/architecture/conversational-ai.md)**

⚠️ `conversation_service.py`·`app/api/conversations.py`·`chat.js` 를 고치기 전에. 특히 무음 구간(beat)은 지우면 60초 프록시 절단이 재현된다.

### Project Spec (사양서 작성기능)

사양서 생성(v1 티켓 기반 / v2 화면 기반)과 코드 대조 검증 → **[docs/architecture/project-spec.md](docs/architecture/project-spec.md)**

⚠️ `project_spec_service.py`·`spec_screen_service.py`·`spec_code_verifier.py` 를 고치기 전에.

### RAG (Retrieval-Augmented Generation)

지식베이스 인제스트·리트리벌과 컬렉션 모델 → **[docs/architecture/rag.md](docs/architecture/rag.md)**

⚠️ `rag_ingest_service.py`·`rag_retrieval_service.py` 를 고치기 전에.

### Lessons (교훈 저장소 — 과거 사례를 대체했고, 가이드는 사람이 관리)

끝난 티켓의 교훈을 haiku 가 구조화해 `lessons` 테이블에 **그 프로젝트 범위의 candidate** 로 쓰고, `similar_cases`·CLI 사례 주입이 그것을 이 프로젝트 → 같은 스택 → 공통 순으로 읽고, 야간 배치가 같은 교훈을 병합해 근거 수 = 반복 횟수로 만들고(3a), 그 프로젝트 티켓 300건·90일 동안 안 쓰인 후보는 보관하고(3b, 지우지 않고 병합이 되살린다), 다른 프로젝트에서도 반복된 교훈은 승격 파일(`app/lessons_promoted/stack_lessons.json`)을 바꾸는 PR 로 제안해 사람이 머지하면 스택 교훈이 된다(3c; 가이드 경로는 그대로) → **[docs/architecture/lessons.md](docs/architecture/lessons.md)**

⚠️ `lesson_service.py`·`_record_ticket_knowledge` 를 고치기 전에. JSON 사례(`ticket_knowledge.json`)는 은퇴했다 — 티켓 종료는 교훈 저장소에만 기록한다. 교훈은 승격(PR) 없이 프로젝트 밖으로 나가지 않는다 — 프로젝트는 코드가 도구에 묶고, 모델 인자가 아니다. `FACTORY_LESSONS=off`(쓰기)·`FACTORY_LESSONS_READ=off`(읽기)·`FACTORY_LESSON_MERGE=off`(병합)·`FACTORY_LESSON_ARCHIVE=off`(보관)·`FACTORY_LESSON_PROMOTE=on`+`_REPO`(승격 제안, 기본 off).

### Branch Flow (기존 저장소를 그 스택 그대로 — 티켓은 `ticket/{id}` 브랜치 + PR)

`projects.branch_flow` 가 켜진 프로젝트의 티켓은 기본 브랜치에 push 하지 않는다 — 클론 직후(모델 실행 전) `ticket/{id}` 로 전환해 그 브랜치를 push 하고 PR 을 연다(`ticket_branch.py`). 다시 돌면 그 브랜치를 클론해 이어 가고(`tickets.work_branch` 는 push 성공 뒤 기록), 같은 프로젝트의 티켓이 브랜치별로 병렬로 돈다. `guide_mode=repo` 면 팩토리 가이드·보일러플레이트 대신 저장소의 `AGENTS.md`/`CLAUDE.md` 를 따른다(`repo_ticket_execution.md`). 등록 인테이크·post-commit 파이프라인·문서 캐시 커밋은 건너뛴다 → **[docs/architecture/branch-flow.md](docs/architecture/branch-flow.md)**

⚠️ `ticket_branch.py`·`_publish_commit`·`_repo_key`·`ABANDONED_UNPUSHED_SQL` 을 고치기 전에. 2단계(`ticket_pr_watch.py`)가 PR 검사 결과로 같은 브랜치 수정 티켓·머지(`merge_policy=factory` 일 때)를 한다.

### UI 디자인 생성 (planner '디자인' 탭)

디자인 생성 엔진과 티켓 실행에 걸리는 디자인 규율 → **[docs/architecture/ui-design-generation.md](docs/architecture/ui-design-generation.md)**

⚠️ `app/design_guide/`·`design_rules_service.py` 를 고치기 전에.

### Database Models

모델별 컬럼과 그 의미 → **[docs/architecture/database-models.md](docs/architecture/database-models.md)**

⚠️ `app/models/` 에 컬럼·테이블을 더하기 전에. ⚠️ ENUM 은 이름(대문자)으로 저장된다.

### File-Based Storage

**Location**: `data/` directory

Some configuration data is stored in JSON files instead of database for simplicity:
- **AdminLock** (`data/admin_locks.json`): Lock executors via admin UI
  - Structure: `{"ticket_executor": {"is_locked": false, "locked_reason": null}, ...}`
  - Managed by: `FileStorageService.get_lock()`, `set_lock()` methods
- **AppSettings** (`data/app_settings.json`): Key-value settings store (AI provider settings)
  - Structure: `{"ai_primary_provider": "claude", "ai_fallback_provider": "claude", ...}`
  - Managed by: `FileStorageService.load_settings()`, `save_settings()` methods

**Why File-Based Storage?**
- Simpler than database for key-value configuration
- No need for complex queries or relationships
- Easy to inspect and edit manually if needed
- Thread-safe with file locking mechanism

### Logging Architecture

**File-Based Logging System**: All execution logs are written to files, not database.

**Components**:
- **ExecutionLogger Service** (`app/services/execution_logger.py`):
  - Provides structured logging methods for ticket and system events
  - Methods: `log_ticket_info()`, `log_ticket_error()`, `log_ticket_warning()`, `log_system_info()`, etc.
  - Formats: `[TICKET][Ticket#123] message | Details: {...}`
- **Log Configuration** (`app/core/logging.py`):
  - Daily log rotation at midnight (KST timezone) — ⚠️ **`when='midnight'` 이어야 한다. `'D'` 로 바꾸지 말 것.** 둘 다 "하루에 한 번"으로 읽히지만 `'D'` 의 기준점은 자정이 아니라 **핸들러 init 시점의 파일 mtime + 24시간**이고, `TimedRotatingFileHandler` 는 **기동할 때마다** 살아 있는 로그의 mtime 을 다시 읽어 `rolloverAt` 을 재계산한다. 그래서 `'D'` 에서는 **재시작이 회전을 24시간 뒤로 밀고, 하루에 한 번 이상 재시작하는 서버에서는 회전이 영영 일어나지 않는다.** 실측(2026-08-20 규명): 회전 시각이 `14:41→14:41→20:20→20:20→20:20` 으로 **재시작 시각에 물려** 있었고 08-17 20:20 이후 회전 0회, 한 파일에 사흘치 14MB. 서버 TZ 가 `Asia/Seoul` 이라 `'midnight'` 이 그대로 KST 자정이다. ⚠️ **7일 보존은 이 버그의 피해가 아니다** — `_cleanup_old_logs()` 를 `setup_logging()` 이 **기동 시에도 직접** 부르므로 회전이 멈춰도 오래된 회전본은 정상 삭제된다(조사 중에 "보존도 같이 멈춘다"고 잘못 적었다가 코드를 보고 정정했다). 피해는 살아 있는 파일이 계속 커지는 것 하나다. ⚠️ **회전본 날짜 접미사의 의미가 바뀐다** — `'D'` 는 내용의 **시작일**, `'midnight'` 은 **끝난 그 하루**다(`doRollover` 가 `rolloverAt - interval` 을 쓴다). 그래서 전환 후 **첫 회전본 하나가 여러 날치를 담은 채 마지막 날짜로 굳는다** — 날짜로 grep 하면 "그날 로그가 없다"로 보이지만 없는 게 아니라 뒷날짜 파일 안에 있다. 이후로는 하루 = 한 파일. Tests: `tests/test_logging_rotation.py`
  - Automatic cleanup: Deletes logs older than 7 days
  - Dual output: File (`logs/dev_factory.log`) + Console

**Log Locations**:
1. **System Log**: `logs/dev_factory.log`
   - All ticket processing events, system events, errors
   - AI stdout responses (work summaries)
   - Rotated daily: `dev_factory.log.YYYY-MM-DD`
   - View: `tail -f logs/dev_factory.log`
2. **Additional Logs**: `app_logs/`
   - Supplementary application logs
   - Additional debug and operational logs

**AI Work Summary Storage**:
- AI's work summary (stdout response) is saved to `ticket.solution` field in database
- Accessible via ticket detail API: `GET /api/tickets/{id}`
- No separate log files are created for AI outputs

### API Structure

라우터별 엔드포인트 목록과 각 파라미터의 의미 → **[docs/architecture/api-structure.md](docs/architecture/api-structure.md)**

⚠️ `app/api/` 에 엔드포인트를 더하거나 고치기 전에.

### Prompt Templates

가이드 템플릿 로딩·요약·예산과 그 캐시 오염 이력 → **[docs/architecture/prompt-templates.md](docs/architecture/prompt-templates.md)**

⚠️ `app/prompt_templates/` 나 가이드 요약·주입 경로를 고치기 전에. ⚠️ 텍스트 전용 보조 단계(가이드·문서·최근 티켓 요약)는 `--tools "" --strict-mcp-config --exclude-dynamic-system-prompt-sections` 로 돈다(`TEXT_ONLY_PHASES`, 허용 목록) — 도구를 쓰는 단계를 넣지 말 것. ⚠️ 워크스페이스 루트가 다른 저장소의 `CLAUDE.md` 아래면(워크트리) 기동 경고가 뜨고, 그 상태의 비용 실측은 무효다(호출당 ~27K 토큰 세금).

### Frontend

**Location**: `app/templates/` (Jinja2) and `app/static/` (CSS/JS)

Pages:
- `/`: Dashboard overview
- `/tickets`: Ticket management (filtered by selected project)
- `/settings`: Project management and AI configuration
- `/admin`: Admin control panel (includes log viewer, executor locks, statistics)
- `/auth-test` ("대화하기"): Google-login-gated Conversational AI chat (streaming, per-user, in-chat project picker). See [Conversational AI](#conversational-ai-대화하기)

UI Components:
- **Navbar**:
  - **Project Selector**: Dropdown to filter tickets/logs by project (stores selection in localStorage)
    - "All Projects" (default): Shows all tickets
    - Individual projects: Filters tickets where `fe_project_id` or `be_project_id` matches
    - JavaScript: `loadProjects()`, `selectProject(id)`, `getSelectedProjectId()`
  - "티켓 자동 등록": Auto-register tickets from free text (modal: `#autoRegisterModal`)
- **Settings Page** (`settings.html`):
  - **Projects Management**: Table with CRUD operations
    - Columns: Name, Type (Web/Mobile/API), Repository URL, Branch, Status (Active/Inactive), Actions
    - Add Project modal: Name, Type (web/mobile/api), Repository URL, Branch (optional), Active checkbox
    - Edit/Delete buttons per project
  - **AI Provider Settings**: Primary/Fallback provider selection

## Configuration

### Settings (`app/core/config.py`)

**Hardcoded** (not UI-configurable):
- Server: `0.0.0.0:8888`
- Scheduler intervals: 5s (ticket)
- Max concurrent executors: 3
- Max retry count: 3 (automatic retry limit for timeout/conflict)

**Database Configuration** (`db_config.json`):
- **MySQL-only**
- **Configuration file**: `db_config.json` in project root
  - `host`: MySQL hostname (default: localhost)
  - `port`: MySQL port (default: 3306)
  - `username`: MySQL username (default: root)
  - `password`: Base64-encoded password (empty string for no password)
  - `database`: Database name (default: dev_factory)
- **Environment variables**: Falls back to `MYSQL_*` environment variables if `db_config.json` not found

**Stored in Files/DB** (UI-configurable via Settings page):
- **Projects**: Managed via `/settings` page
  - Each project has its own repository URL and branch
  - Stored in MySQL `projects` table
- **AI Settings** (in `data/app_settings.json` file):
  - AI provider selection (primary/fallback)
  - AI timeout (default: 1800s / 30 min)
  - Claude model selection
  - Managed via `FileStorageService`

### Services Layer

서비스 15개+ 의 역할·계약과 각 상수의 실측 근거 → **[docs/architecture/services-layer.md](docs/architecture/services-layer.md)**

⚠️ `app/services/` 아래를 고치기 전에 해당 서비스 절을 먼저 읽을 것 — 임계값·상한이 전부 사고 실측에서 나온 값이라, 모르고 고치면 되돌린다.

## Key Implementation Patterns

### Async Session Management
```python
async with async_session_maker() as db:
    # Database operations
    await db.commit()
```

### AI Service Invocation
Claude service follows this pattern:
- Accept workspace path, ticket details, and timeout
- Run AI CLI subprocess with prompts
- Return AI's work summary from stdout as plain text (no JSON parsing for ticket execution)
- Track active processes for cancellation support

### Per-Method Model Selection

Claude CLI calls use different models based on task complexity:

**Model Assignment**:
| Method/Area | Model | Reason |
|------------|-------|--------|
| `_run_claude()` (default) | **Sonnet** | All helper methods (summarize, analyze, extract) |
| `execute_ticket()` | **Per-ticket** | Uses `ticket.recommended_model` → `settings.claude_model` → sonnet fallback |
| `validate_and_fix_code_against_guides()` | **Opus** | Requires deep code analysis + modification |
| All other subprocess calls | **Sonnet** | Structure/document updates, prompt execution |

**Ticket Model Assignment Flow**:
- **Auto-register with AI analysis**: AI determines `recommended_model` (sonnet/opus) based on ticket complexity
- **Auto-register without AI** (`use_ai_analysis=false`): Always **sonnet** (direct bug tickets)
- **Project creation with documents**: Always **opus** (complex initial implementation)
- **Manual ticket creation** (POST /api/tickets/): No model set → falls back to `settings.claude_model` or sonnet
- **Request-level override**: `TicketAutoCreateRequest.recommended_model` overrides AI recommendation

**Implementation**:
- `_get_model_args(model=None)`: Returns CLI args, defaults to "sonnet" if no model specified
- `_run_claude(prompt, model=None)`: Passes model to `_get_model_args`
- `Ticket.recommended_model`: Nullable VARCHAR(20) column storing "sonnet" or "opus"

### Executor Locking
Executors check `data/admin_locks.json` before running, allowing manual pause via UI. Locks are managed by `FileStorageService`.

### Ticket Status Flow
```
REGISTERED → PROCESSING → COMPLETED/FAILED
    ↑              ↓              ↓
WAITING       CANCELED      REGISTERED (auto-recovery via hourly health check
(missing API credentials      or manual re-registration)
 → auto-unblocked when
 credentials saved)
```

## Development Guidelines

### Adding New Executors

1. Create service in `app/services/`
2. Add to scheduler in `app/services/scheduler.py`
3. Add lock entry to `data/admin_locks.json` via `FileStorageService`
4. Wire controls in `app/api/admin.py`

### Adding New Ticket Types

Update enums in `app/models/ticket.py`:
- `TicketType`: fe, be, fullstack
- `TicketCategory`: spec, bug, db_operation (`db_operation` = system-side dev-DB execution, see [DB Operation Tickets](#db-operation-tickets-system-side-dev-db-execution))
- `TicketStatus`: registered, processing, completed, failed, waiting, canceled

**Note**: `status`/`category` are native MySQL ENUM columns stored by member **NAME** (uppercase, e.g. `SPEC`/`REGISTERED`). When adding an enum member, widen the column via `_ensure_enum_values()` in `database.py` using member **names** (not lowercase `.value`) — a lowercase `MODIFY COLUMN` relabels existing rows' ENUM indexes and breaks SQLAlchemy's name-based lookup.

### Testing AI Integration

Mock external AI CLI calls using pytest. See `tests/` for examples.

### Updating CLAUDE.md

**IMPORTANT**: This file (CLAUDE.md) must be kept up-to-date with architectural and functional changes.

**When to update CLAUDE.md**:
- ✅ **Architectural changes**: New design patterns, system flow modifications, component interactions
- ✅ **New core features**: Major functionality additions that affect multiple files or system behavior
- ✅ **Directory structure changes**: New directories, cache systems, workspace layouts
- ✅ **Configuration changes**: New settings, environment variables, database schema
- ✅ **API changes**: New routers, significant endpoint modifications, authentication changes
- ✅ **Development workflow changes**: New commands, testing approaches, deployment procedures
- ✅ **Important patterns**: Reusable code patterns that appear across the codebase

**When NOT to update CLAUDE.md**:
- ❌ Bug fixes that don't change architecture
- ❌ Minor UI tweaks or styling changes
- ❌ Simple refactoring that maintains existing patterns
- ❌ Adding individual functions/methods that follow existing patterns
- ❌ Dependency version updates

**Update process**:
1. Make your code changes
2. Identify which sections of CLAUDE.md are affected
3. Update relevant sections with clear, concise explanations
4. Add new sections if introducing fundamentally new concepts
5. Include code examples for complex patterns
6. Test that the documentation accurately reflects the implementation

**Remember**: Future Claude Code instances rely on this file to understand the "big picture" that isn't obvious from reading individual files. Keep it comprehensive but focused on architectural understanding, not implementation details.

### 🔴 상세는 여기가 아니라 `docs/architecture/` 에 쓴다

이 파일은 **모든 실행이 자기 프롬프트 전에 치르는 고정비**다(맨 위 실측 참조).
그래서 「어디를 봐야 하는지」만 여기 남기고, **한 서브시스템을 실제로 고칠 때만
필요한 상세는 `docs/architecture/<subsystem>.md` 에 쓴다.**

- 기존 서브시스템의 상세·근거·사고 이력 → **그 서브시스템의 `docs/architecture/*.md`**
- 새 서브시스템 → `docs/architecture/` 에 새 파일 + 여기엔 **포인터 3줄**
  (한 줄 요약 → 링크 → `⚠️ 언제 읽어야 하는가`) + 맨 위 지도 표에 한 줄
- 저장소 전체에 걸리는 규약(디렉터리 구조·금지 목록·기동 명령) → 여기

🔴 **`@docs/…` import 구문을 쓰지 말 것.** CLI 가 따라가 본문을 통째로 창에 넣어
분할이 무의미해진다(실측 160,790 vs 36,985 토큰). 평범한 마크다운 링크만 쓴다.

⚠️ **크기는 테스트로 강제된다** — `tests/test_claude_md_size.py`. 이 파일이 상한을
넘으면 빨개진다. 그때 할 일은 **상한을 올리는 것이 아니라 상세를
`docs/architecture/` 로 옮기는 것**이다. 이 파일은 2026-06-01 62KB 에서 08-31
226KB 로 자랐고(하루 약 4.5KB), 그 사이 아무도 그 성장을 보지 못해 p76 티켓이
**4주간 한 건도 실행되지 못했다**. 상한은 그 침묵을 막는 장치다.

분할 도구: `scripts/split_claude_md.py` (절을 옮기고 본문 동일성을 스스로 검증한다).

## Common Issues

### Stuck Tickets
On server restart, tickets stuck in PROCESSING are automatically reset to REGISTERED.

### Failed Tickets (Rate Limit Recovery)
When Claude CLI becomes temporarily unavailable (e.g., rate limit), tickets may exhaust retries and become FAILED. The hourly health check (every XX:01) automatically pings Claude CLI and re-registers all FAILED tickets once the CLI is responsive again. Manual re-registration is also available via the UI.

### Workspace Cleanup
Isolated workspaces are cleaned up on:
- Ticket completion/failure
- Server startup (leftover workspaces from crashes)
- Server shutdown

## Template Repository Boilerplate

**Repository**: `dasvador/project-default` (main branch; `FACTORY_TEMPLATE_REPO_URL`, `app/core/repo_defaults.py` — moved from WooDangTT 2026-10-03)

(Next.js 스택. TypeScript SPA + API / API 만 스택은 `dasvador/project-default-ts` — `FACTORY_TS_TEMPLATE_REPO_URL`, docs/architecture/project-stacks.md.)

New web projects are created by cloning this template. The template includes **pre-built boilerplate files** that AI should import and use instead of recreating from scratch:

| File | Purpose | AI Should |
|------|---------|-----------|
| `src/utils/logger.ts` | Logger with ISO timestamps, 4 levels (debug/info/warn/error) | `import { logger } from '@/utils/logger'` |
| `src/lib/db.ts` | MySQL pool + `initDb()`/`ensureSchema()` | `import { getPool, initDb } from '@/lib/db'` |
| `src/app/api/health/route.ts` | Public `initDb()` warm-up/health endpoint (#2015) | Keep; do not modify/remove |
| `src/lib/password.ts` | scrypt `hashPassword`/`verifyPassword` (Buffer salt, #1848) | `import { hashPassword, verifyPassword } from '@/lib/password'` |
| `src/lib/auth/csrf.ts` | `assertSameOrigin` for password POSTs (fail-closed) | `import { assertSameOrigin } from '@/lib/auth/csrf'` |
| `src/lib/auth/breached-password.ts` | HIBP k-anonymity breach check (fail-open, #2169) | `import { isBreachedPassword } from '@/lib/auth/breached-password'` |
| `package.json` | Baseline deps (next/react/mysql2 + test tooling) + `nodemailer` for §11 mail (#2168 — so AI's guide-generated `email.ts` never hits a missing-dep silent failure) | Extend, keep existing deps |
| `.gitignore` | Standard Next.js ignores including `node_modules/` | Do not modify |

**Why**: These files address common recurring bug patterns (node_modules commit, missing logging, scrypt Buffer-salt #1848, silent mail failure from a missing `nodemailer` dep #2168, breached-password policy #2169). Pre-building them eliminates entire categories of bugs that occurred when AI recreated these from guides. The email/password set (`password.ts`, `csrf.ts`, `breached-password.ts` + the `nodemailer` dep) is the **self-contained, project-agnostic** subset of §11 — the coupled parts (`db.ts` `_doInit()` ALTER/`auth_tokens`, `email.ts` (per-project branding/locale), `password-session.ts`, the `/api/auth/password/*` routes, `authOptions.cookies`) intentionally stay guide-only because they bind to each project's adapter/schema/branding.

**Guide references**: `web_dev_guide.md` (logger/db/health) and `social_login_guide.md` §11 (password/csrf/breached-password) include "PRE-BUILT" notices directing AI to use existing files. If files don't exist (older projects), AI falls back to creating them from guide patterns.

**Maintenance**: When guide patterns change significantly, update the template files via `scripts/push_boilerplate_to_template.py`.

## Important Notes

- **Never commit** these files/directories (in `.gitignore`):
  - Configuration files (`data/admin_locks.json`, `data/app_settings.json`)
  - Database connection file (`db_config.json`) - contains credentials
  - `.env` files
  - `../factory-workspaces/` (workspace clones — outside the repo by design)
  - `attachments/` directory (user-uploaded ticket files)
  - `question_attachments/` directory (user-uploaded question images)
  - `ai_outputs/` directory
  - `logs/` directory
- **Multi-Project Architecture**:
  - Each project = 1 repository with type: **web** (Next.js web), **mobile** (Flutter/React Native), or **api** (backend)
  - Each ticket belongs to exactly one project (single `project_id`)
  - Ticket type is **derived** from `project.project_type` via `@property` (no `type` column in DB)
  - **Project Connection**: Mobile and API projects can be linked via `connected_project_id` (1:1 relationship)
    - Mobile projects: Select connected API project in settings UI
    - API projects: Display connected mobile project (read-only, cannot modify)
    - Automatic bidirectional linking: mobile→API connection automatically creates API→mobile link
    - Settings page shows connected project with type badge in project table
  - No FK constraints in database (managed at application level via SQLAlchemy viewonly relationships)
  - Project selector in navbar filters tickets by selected project (stored in localStorage)
  - Tickets API: `?project_id=X` filters tickets by project_id
- **AI timeouts** default to 30 minutes; adjust via admin UI if needed
- **Concurrent executors** limit prevents resource exhaustion; increase with caution
- **Isolated workspaces** consume disk space; automatic cleanup is critical
- **AI CLI dependencies**: Requires `claude` CLI in PATH
- **Git operations** in isolated workspaces use shallow clones (depth=1) for speed
- **Project Structure Caching**:
  - **Enabled**: Project structure stored in git repository as `project_structure.md`
  - Loaded from git repository on ticket execution (if exists)
  - Maintained by the ticket AI inside the ticket's own commit — the post-commit regeneration phase was removed (see [Project Structure Caching](docs/architecture/isolated-workspaces.md#project-structure-caching))
  - Reduces AI token usage by avoiding repeated structure analysis
  - Version-controlled alongside project code
- **Other Caching DISABLED**:
  - Template cache: Templates loaded from disk on every use
  - JavaScript project cache: Fetches from API on every selection
- **Prompt templates**:
  - Stored in `app/prompt_templates/` directory (committed to git)
  - Templates are markdown files for easy editing and version control
  - Modifications to templates take effect immediately (no code restart required)
  - Templates loaded from disk on every use (no caching)
  - Add new templates by creating `.md` files and using `_load_template(template_name)` in AI services
- **File-based storage**:
  - AdminLock and AppSettings use JSON files instead of database (`data/` directory)
  - Simpler for key-value configuration, no complex queries needed
  - Thread-safe with file locking via `FileStorageService`
- **Attachment system**:
  - Ticket attachments stored in `attachments/` directory (organized by ticket ID)
  - Database stores metadata only (`TicketAttachment` model)
  - Images automatically compressed to FHD resolution via `ImageProcessor`
  - API endpoints: `POST /api/attachments/upload`, `GET /api/attachments/{id}`

## Testing Strategy

- Use MySQL test database or in-memory databases for tests
- Reset DB state per test to avoid cross-test pollution
- Mock AI CLI subprocess calls
- Cover scheduler timing, ticket recovery, and workspace cleanup
- Test API routing and service orchestration
