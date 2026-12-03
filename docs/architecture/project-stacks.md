# 프로젝트 스택 — 새 프로젝트를 무엇으로 만드나 (2026-10-08)

`project_type`(web / api / mobile)은 "무엇인가", `projects.stack` 은 "무엇으로 만드나"다
(`app/core/stacks.py`). 그 전에는 web 이 곧 Next.js 라서 코드가 `project_type == "web"` 으로
Next.js 전용 동작을 갈랐다. 이제 web 이 TypeScript SPA + API 일 수도 있으므로, **Next.js 전용
동작은 스택으로 가른다.**

| 생성 화면 | project_type | stack | 템플릿 | 구조 |
|---|---|---|---|---|
| 웹앱 | web | `nextjs` | `dasvador/project-default` | Next.js App Router 한 앱 |
| SPA + API | web | `ts_spa_api` | `dasvador/project-default-ts` | `api/` Fastify + `web/` Vite React |
| SPA + API + "웹 화면 제외" | api | `ts_api` | 같은 TS 템플릿에서 `web/` 삭제 | `api/` 만 |
| API 만 + 언어 Python | api | `py_api` | `dasvador/project-default-py` | FastAPI `app/`, 프로젝트 전용 `.venv` |

- **NULL 은 "타입의 옛 의미"** — `effective_stack`: web → `nextjs`, mobile → `flutter`, api →
  `api`(언어 미지정: 기존 저장소 등록, 팩토리 자신 같은 Python 포함). 그래서 컬럼 추가에 데이터
  마이그레이션이 없다(자동 마이그레이션이 nullable 컬럼만 더한다).
- 스택은 **새로 만들 때만** 고른다(`POST /api/projects/` 의 `stack`, `web_screens`,
  `auto_generate=true`). 고르는 곳은 두 군데 — 설정 화면 "프로젝트 추가" 모달의 "구성", 그리고 플래너
  "프로젝트 생성"(`POST /api/spec-gen/{id}/confirm-dev`, 2026-10-08~)의 구성 선택 모달(웹앱 / SPA + API /
  API 만 — 모바일은 없다: 그 경로는 Next.js 템플릿 브랜치를 만든다). 기획서 하나에 프로젝트 하나 —
  이미 만든 기획서는 409(두 번 클릭이 `_2` 프로젝트·브랜치·opus 티켓을 만들던 구멍). API 만이면 첫 티켓에
  "화면 없는 API 전용, 와이어프레임은 데이터 파악용"을 덧붙인다. 플래너 경로는 기획서·개발 스펙 문서를 `documents/` 에 넣고 "문서대로 구현" 첫 티켓을
  등록하므로, TS 를 고르면 그 문서를 `api/`·`web/` 구조로 구현하게 된다(실제 결과는 미실측).
  이미 만든 프로젝트의 스택은 바꿀 수 없다(코드 구조와 맞아야 하므로). 기존 저장소 등록은 지금처럼 스택 없음. mobile 은 고르지 않는다.
  새 api 프로젝트는 스택이 필수다(API 전용 템플릿이 TS 하나뿐).
- 새 프로젝트는 여전히 **템플릿 저장소의 `project_{id}` 브랜치**다 — TS 스택은 TS 템플릿의 브랜치.
  `repository_url` 에 그 템플릿 주소가 저장된다. `FACTORY_TS_TEMPLATE_REPO_URL` 로 바꿀 수 있다.
- **"웹 화면 제외"** = 생성 브랜치에 커밋 하나(`github_service.strip_web_screens`): `web/` 삭제,
  루트 `package.json` 의 workspaces·`-w web` 스크립트 제거, `package-lock.json` 삭제(웹 패키지를
  고정하고 있어 `npm ci` 가 거부한다 — 첫 설치가 다시 만든다). 템플릿 원본은 하나로 유지된다.

## TS 템플릿 (`dasvador/project-default-ts`)

- 배포 단위는 **프로세스 하나, 포트 하나**: 루트에서 `npm run build`(api `tsc` + web
  `tsc --noEmit && vite build`) → `npm start`(`node api/dist/server.js`). 모든 API 는 `/api` 아래,
  `/api` 가 아닌 GET 은 SPA 의 `index.html`(클라이언트 라우팅). web/ 이 없으면 그 부분이 꺼진다.
- `PORT`·`DB_*`·`DB_NAME` 을 기존 배포 규약 그대로 받는다. DB 는 Next.js 템플릿과 같은
  `api/src/lib/db.ts`(`initDb`/`ensureSchema`, DB_NAME 하드코딩 금지), `GET /api/health` 가 워밍업.
- Next.js 템플릿의 자기완결 보일러플레이트(password·breached-password·logger)를 옮겨 두었고,
  CSRF 확인은 Fastify 판(`assertSameOrigin(req)`)이다. 웹은 CSS Modules + `globals.css` 토큰,
  CJK 폰트는 런타임 `<link>`(빌드 호스트에 외부 네트워크 없음) — 기존 가이드 규칙과 같다.
- 실측(2026-10-08): 두 형태 모두 실제 생성 브랜치를 받아 설치·빌드·테스트 통과(SPA + API 11건,
  API 만 8건), SPA + API 는 실제 기동해 `/api/health`(스키마 생성)·SPA 폴백·`/api` 404 확인.

## 가이드

`guide_config.json` 의 `conditions.stacks`(`_is_guide_applicable`)로 좁힌다.

| 스택 | 실리는 가이드 |
|---|---|
| `nextjs` | 지금과 같음(`web_dev_guide`, 키워드 가이드 5종, `tech_stack_guide`) |
| `ts_spa_api` | `ts_api_guide` + `spa_guide` (+ 항상 실리는 것) |
| `ts_api` | `ts_api_guide` |
| `py_api` | `py_api_guide` |
| `api`(미지정) | `api_dev_guide`(Python 중심) — 지금과 같음 |

- 항상 실리는 `unit_test_writing_guide` 는 Jest(Next.js) 중심이라, 표에 TS 행(Vitest)을 넣고
  두 TS 가이드에 "Jest 를 더하지 말 것"을 적었다. 디자인 규칙은 `web/src/styles/globals.css` 도
  토큰 정본으로 찾는다(`design_rules_service`).
- 가이드는 자동으로 학습하지 않는다(야간 가이드 크론은 은퇴). 티켓에서 배운 것은 교훈 저장소에
  프로젝트 범위로 쌓이고, 같은 스택 프로젝트끼리만 스택 범위로 공유된다([lessons.md](lessons.md)).

⚠️ 로그인·결제·이미지·배치·캠페인 메일 가이드는 Next.js(NextAuth 등) 구현이라 TS 스택에는
**아직 대응 가이드가 없다** — 그런 티켓은 `ts_api_guide` 의 일반 규칙(인증 절 포함)만 받는다.
보일러플레이트 주입(`boilerplate_injection_service`)도 Next.js 에만 한다(TS 템플릿은 자기 사본이 있다).

## CI·로컬 배포 (2단계, 2026-10-08)

- **CI 명령 세트 `ts_app`**(`post_commit_pipeline.FRAMEWORK_COMMANDS`): 루트에서 `npm install` →
  `npm test`(워크스페이스별 vitest) → `npm run build`. 스택이 TS 면 `_detect_framework` 가 파일보다
  먼저 이것을 고른다. `node_api` 와 달리 **빌드 단계가 있다** — 없으면 TS 오류가 배포 기동에서야 터진다.
  CI 컨테이너(`ci_sandbox.NODE_FRAMEWORKS`)가 덮는다.
- 테스트 감지는 Node 규칙(`scripts.test`)을 쓰되 `ts_app` 은 `_NODE_FRAMEWORKS` 에 넣지 않았다 — 그
  집합은 "jest 출력으로 실패 스위트를 파싱한다"는 뜻도 겸해서, vitest 출력을 jest 로 읽으면 엉뚱한
  기준선이 생긴다. vitest 는 전용 해석기(`test_baseline._vitest_failing_files`, 2026-11-06)가 **stdout 의
  파일 목록**을 읽는다 — 워크스페이스마다 `> <패키지>@<버전> test` 머리줄로 나누고 `❯ <파일> (N tests | M
  failed)` 를 `<패키지>/<파일>` 로 모아 `Test Files  N failed` 와 수를 맞춘다. 요약이 없거나, 수가 안 맞거나,
  `Errors` 줄이 있거나, `> vitest …` 워크스페이스가 `RUN` 전에 죽었거나, 워크스페이스가 vitest 가 아닌 것을
  돌리면(`jest`, `npm run test:unit` …) None(= 통과/실패만). 실행은 실패(rc≠0)했는데 실패 파일이 0개로
  읽히면 파이프라인도 None 으로 돌린다 — 해석이 무언가 놓친 것이니 통과로 만들지 않는다. ⚠️ 해석기는
  `StepResult.raw_output`(stdout + stderr 원본)을 읽는다 — 실패 경로의 `output` 은 stdout 의 키워드 줄만
  남겨 머리줄·`RUN` 줄을 잃는다(`FAIL <파일> > <테스트>` 상세는 stderr). 처음 구현은 셸 `2>&1` 로 섞은
  출력으로만 시험해 통과했지만 실제 파이프라인에선 늘 None 이었다(리뷰 재현) — 시험 자료는 stdout·stderr 를
  따로 동결했다(`tests/fixtures/vitest_runner_output/`). 그 전엔 매번 "output not parseable" 이라 기준선이
  없어, 이미 실패하던 테스트가 있으면 티켓마다 새 실패로 읽혔다.
- ensureSchema 검사는 `api/src/lib/db.ts`·`api/src/routes/health.ts` 도 찾는다(API 만도 포함).
  jest 기반 배치 E2E 와 코드 위생 검사(knip)는 **Next.js 만**.
- **로컬 배포**: `deploy(..., stack=)` — TS 스택은 컨테이너 백엔드 대상(API 만 포함, 타입이 api 라도)이고
  컨테이너·호스트 모두 `npm run build` 후 `app_start_argv` = `npm start`(템플릿의 `node api/dist/server.js`,
  `PORT` 를 읽음). Next.js 는 종전대로 `npx next start`. (헬스 체크 경로는 3단계에서 `/api/health` 로 바뀜.)
- 선설치(prewarm)와 첫 티켓 빌드 게이트도 TS 스택(API 만 포함)에 걸린다 — 스택을 넘겨 타입 대신 판정.
- 실측(2026-10-08, 로컬 Docker): TS 템플릿 main 을 `local_deploy_service.deploy(stack="ts_spa_api")` 로
  실제 배포 — 백엔드 container, 컨테이너 안 install·build 후 `npm start`, `/api/health` 200(최소 권한
  `factory_app` 으로 `p{id}_db` 생성), `/`·`/settings/profile` SPA, `/api/nope` 404 JSON. 시험 기록·DB 는 지웠다.

## 검수·연결 (3단계, 2026-10-08)

- **배포 헬스 체크는 TS 스택이면 `GET /api/health`**(`local_deploy_service.health_url`) — 템플릿의 그
  라우트는 DB init 을 돌리고 실패하면 500 이라, 배포가 DB 까지 확인한다. API 만 프로젝트는 `/` 가 404 라
  `/` 로는 아무것도 증명하지 못했다. Next.js 는 종전대로 `GET /`(오래된 프로젝트엔 그 라우트가 없을 수 있다).
  ⚠️ 바뀐 동작: DB 접속 변수가 주입되지 않으면(`local_app_db.setup()` 실패) 모든 TS 배포가 헬스 체크
  시간 초과로 실패하고, 모델이 `_doInit` 에 재실행 시 실패하는 DDL 을 넣으면 두 번째 배포부터 실패한다 —
  배포는 기존 앱을 먼저 내리므로 그때는 앱이 꺼진 채 남는다. 실패 원인은 헬스 체크 경고 로그의
  `last:`(마지막 응답의 상태·본문)에 남는다. 모델이 `/api/health` 를 지우면 404 라 통과한다(DB 확인은 빠진다).
- **Flutter → SPA + API 연결**: mobile 은 "백엔드"에 연결한다 — type api, 또는 `ts_spa_api`(그 `api/` 가
  앱의 API 이기도 하다). 백엔드 쪽은 지금처럼 스스로 연결을 바꾸지 못한다(`projects._is_backend`).
  모바일 티켓은 연결된 SPA + API 를 **API 로** 안내받는다(`ticket_executor`), 그리고 연결된 저장소에
  `api/src/routes/` 가 있으면 "서버는 `api/`, `web/` 은 그 백엔드의 화면" 안내가 붙는다
  (`claude_service._ts_backend_note` — API 만 프로젝트도 같다). 연결되면 **SPA + API 쪽 티켓도 모바일 저장소를 읽기 전용
  참조로 클론하고 그 구조 문서(최대 80,000자)를 받는다** — API 프로젝트와 같은 비용이다.
- **브라우저 검수**: SPA + API 는 type web 이라 원래 대상이다. 바뀐 파일 → 화면 매핑에 SPA 구조
  (`web/src/pages/*` → `web/src/App.tsx` 의 라우트, `api/src/routes/*` → 그것을 부르는 화면)를 더했다.
- **정기 코드 리뷰**: 파일 위험도 순서에 `api/src/routes/`(API 라우트, 티어 1)·`api/src/lib/`·`web/src/lib/`
  (티어 2)를 더했다 — 앞에 `/` 가 없어 Next.js 의 `/api/` 규칙에 걸리지 않았다.

## API 언어 — Python (FastAPI, 2026-10-09)

"API 만"에 언어 선택: TypeScript(`ts_api`) / **Python(`py_api`)** — 설정 화면은 "웹 화면 제외" 아래
"API 언어", 플래너는 "API만 (Python)". SPA + API 는 TypeScript 만(Python 웹 화면 없음 — `resolve_creation`
이 `web + py_api` 를 거절).

- 템플릿 `dasvador/project-default-py`(`FACTORY_PY_TEMPLATE_REPO_URL`): FastAPI `app/main.py`(모든 라우터
  `/api`), `app/db.py`(aiomysql, `init_db`/`ensure_schema`, DB_NAME 하드코딩 금지), 공개
  `GET /api/health`(DB init, 실패 시 500), scrypt 비밀번호, pytest, `start.sh`(uvicorn, `PORT`·`PYTHON`).
- 가이드 `py_api_guide`(Python 중심인 기존 `api_dev_guide` 는 스택 미지정 api 만 그대로).
- **CI**(`py_app`)·**로컬 배포** 모두 **프로젝트 전용 venv**(`.venv`)에서 설치·테스트·기동 — 호스트의 맨
  `pip install` 은 PATH 첫 python 인 팩토리 자신의 venv 에 모델이 쓴 `requirements.txt` 를 설치한다.
  "빌드" = `compileall`. 헬스 체크 `/api/health`, ensureSchema 검사는 `app/db.py`·`app/routes/health.py`.
- **CI 는 자기 이미지**(2026-10-09, `factory-ci-python:latest` = `docker/ci-python`, `scripts/sandbox.sh build`,
  `FACTORY_CI_PYTHON_IMAGE`): `python:3.12-slim` + uid 1000, 루트 읽기 전용·`--cap-drop ALL` 은 Node 와 같다.
  install 만 의존성 네트워크, 테스트·compileall 은 `--network none`. 컨테이너 안 venv 는 **이미지의 `python3`**
  로 만든다(`_py_install_cmd(in_container=True)`, 백엔드가 정해진 **뒤** 고른다 — 호스트 경로의 base python 은
  컨테이너에 없다). 그 `.venv` 는 리눅스용이라 호스트에서 못 쓰지만, 배포는 자기 디렉터리에 새로 클론하므로 겹치지
  않는다. 실측(macOS, 템플릿): install 9초, pytest 4 통과, compileall 성공.
- ⚠️ **배포는 여전히 호스트**(`.venv` + `start.sh`) — 모델이 쓴 Python 앱이 팩토리 호스트에서 돈다. 이미지가
  없거나 도커가 없으면(`FACTORY_CI_BACKEND=auto`) CI 도 호스트로 간다. 호스트에서 돌 때는 **환경변수 허용 목록**(호스트 배포와 같은 `local_deploy_service.host_env_allowlisted` — PATH·HOME·
  로캘·프록시·CA, 인증 단어가 든 키 제외 — + `CI=1`, `post_commit_pipeline._HOST_ENV_MINIMAL`)만 넘긴다 — 팩토리 env 전체를 받던 호스트 CI 에서 `conftest.py` 가
  `GOOGLE_CLIENT_SECRET`·`MYSQL_PASSWORD` 등을 읽는 것이 재현됐다(리뷰). 배포는 원래 허용 목록(`_build_env`).
  `FACTORY_CI_BACKEND=container` 면 도커·이미지가 없을 때 호스트로 가지 않고 CI 가 실패한다.
- 프로젝트 venv 는 팩토리 venv 의 **기본 인터프리터**(`stacks.base_python`, `sys.base_prefix`)로 만든다 — 팩토리
  venv 의 python 으로 만들면 그것을 가리켜, 팩토리 venv 를 다시 만들 때 배포된 앱이 죽는다.
- `.venv` 를 만들지 못하면(CI 호스트·이미지 문제) 이어지는 `.venv/bin/...` 단계가 "명령 없음 = 건너뜀"이 아니라 **인프라
  오류**다 — 파이프라인이 멈추고 버그 티켓은 만들지 않는다(모델이 고칠 수 없다). 전엔 테스트·빌드가 성공으로
  넘어가 배포됐다. 단계 실행 **전에** `os.path.lexists` 로 본다(컨테이너에선 없는 실행 파일이 FileNotFoundError 가
  아니라 rc 127 이라 버그 티켓이 됐다, 리뷰). `pip install` 실패는 `.venv` 가 남아 테스트가 import 오류로 실패 →
  코드 쪽 버그 티켓.
- 컨테이너 install 은 `PIP_NO_CACHE_DIR=1`·`TMPDIR=<cwd>/.venv/tmp`(512m tmpfs 대신 디스크 — 큰 휠 묶음이 ENOSPC 로
  실패했다, 리뷰). `TMPDIR` 은 단계의 `cwd` 아래다(`.venv` 가 생기는 곳 — 마운트 루트 기준이면 하위 디렉터리
  프로젝트에서 없는 경로가 돼 tmpfs 로 조용히 돌아갔다, 리뷰).

## 아직 안 된 것

- **원격(Coolify) 배포는 스택을 모른다** — nixpacks + 포트 3000 규약이라 `npm run build`/`npm start` 로
  돌 가능성은 있지만 미실측이고, RC 의 `lib/db.ts` sed 패치는 Next.js 경로 전제다. 지금은 로컬 모드만 운영한다.
- 결제·이미지·캠페인 메일의 TS 판 가이드(아래 실측에서 로그인·배치는 가이드 없이 동작했다).
- 배치를 팩토리가 관제하는 `/api/cron/{job}` + manifest 규약(Next.js `batch_jobs_guide`)의 TS 판 — 그
  관제(`batch_scheduler_service`)는 개발 서버 주소를 Coolify 시절 공식(`dev_server_ip` + 포트)으로 잡아
  로컬 모드에서 맞는지부터 확인이 필요하다.

## 실측 — 실제 티켓으로 SPA + API 끝까지 (2026-11-06)

로컬 팩토리(`CD_MODE=local`, SDK 실행기, 컨테이너 백엔드)에 SPA + API 프로젝트 `ts-trial-notes`(#99787)를
**만들기부터** 하고, 사람처럼 자동 등록(AI 분석)으로 세 건을 넣었다 — 메모 목록·추가·삭제, 이메일·비밀번호
회원가입·로그인(TS 가이드 없음), 30일 지난 메모를 지우는 매일 새벽 3시 배치(TS 가이드 없음).

| 티켓 | 모델 | 턴 | 비용(API 환산) | 시간 | 결과 |
|---|---|---|---|---|---|
| #99156 메모 | sonnet | 46 | $2.15 | 5.3분 | 완료 |
| #99157 로그인 | opus | 87 | $11.46 | 15.5분 | 완료(가이드 검색 3회 — 세션 쿠키·세션 테이블·SPA 보호 라우트) |
| #99158 배치 | sonnet | 23 | $1.12 | 2.9분 | 완료(앱 안 `setTimeout` 스케줄러, KST 3시) |
| #99159 자동 버그(단위 테스트) | — | 31 | $3.31 | 4.0분 | 완료 |

- **배포·검수는 통과**: 마지막 커밋이 컨테이너로 배포(`localhost:4001`, 23초)되고, 배포 직후 브라우저
  검수가 **VERIFIED** — `/` → `/login` 이동, 회원가입(첫 시도는 유출 비밀번호라 400, 의도된 동작), 메모
  추가·삭제까지 실제 화면으로 확인했다. "SPA 를 브라우저 검수가 다루는가"는 이것으로 확인.
- **단위 테스트는 배포를 막지 않는다**(빌드 통과 → 배포, 검증은 배포 후 검수 — Next.js 와 같은 정책).
  세 티켓의 배포가 "SKIP" 이었던 건 남은 티켓이 있어 미룬 것이고, 마지막에 한 번 배포됐다.
- **발견 1 — 템플릿과 가이드가 어긋났다**: `ts_api_guide` 는 스키마에 없는 필드를 400 으로 거절하라는데,
  Fastify 의 ajv 기본값 `removeAdditional: true` 는 그 필드를 **조용히 지우고 통과**시킨다. 모델이 가이드대로
  "추가 필드 → 400" 테스트를 쓰면 500 이 나와 실패했고 자동 버그 티켓(#99159)이 `buildApp` 에
  `ajv: { customOptions: { removeAdditional: false } }` 를 넣어 고쳤다. → 템플릿(`dasvador/project-default-ts`)에
  같은 설정을 넣었다.
- **발견 2 — 모델이 테스트를 돌려 보지 못한다**: 공통 지침(`base_ticket_execution.md`)은 "테스트 명령 실행
  금지(CI 가 한다)"이고 TS 가이드는 "`npm test` 통과 필수"라 서로 어긋난다. 모델은 공통 지침을 따라
  `tsc`·빌드만 돌렸고, 로그인 티켓이 쓴 `auth.test.ts` 는 DB 모의 응답 순서가 한 칸씩 밀려 11건이 실패한 채
  남았다(앱 동작은 검수가 확인). 바꾸지 않았다 — 테스트를 돌리지 않는 것은 사이클 길이 때문에 정한 정책이다.
- **발견 3 — vitest 기준선이 없었다**: 위 "테스트 감지" 항목의 해석기를 더한 이유.
