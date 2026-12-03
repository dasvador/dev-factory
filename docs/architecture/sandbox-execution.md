# Sandbox Execution (티켓 실행기의 Docker 격리 — 1단계)

> 언제 읽나: `app/services/sandbox_runner.py`, `docker/`, `scripts/sandbox.sh` 를 고치기 전에.
> 그리고 `claude_service._run_phase_via_pty` 의 command/env 조립을 건드리기 전에 —
> 샌드박스는 그 한 지점을 감싼다.

## 무엇을 격리하나

티켓 실행 phase(`execute_ticket`, `execute_ticket_with_constraints`)의 `claude --print …`
를 팩토리 호스트 프로세스가 아니라 **티켓마다 새로 뜨는 일회용 Docker 컨테이너** 안에서
돌린다. 목표는 "모델이 만든 명령이 잘못돼도 피해가 컨테이너 안에서 끝나게" 하는 것이다.
"읽기 전용" 같은 프롬프트 지시는 벽이 아니라는 것이 대화하기 conv 28 사고의 교훈이고,
이 문서의 모든 항목은 그 지시를 **코드가 강제하는 벽**으로 바꾼 것이다.

| 경계 | 1단계에서 강제되는 것 | 아직 아닌 것 |
|---|---|---|
| 파일시스템 | 컨테이너가 보는 호스트 경로는 **그 티켓의 `ticket_<id>` 디렉터리 하나**. 팩토리 코드·`db_config.json`·다른 티켓 클론·호스트 `~/.claude` 는 존재하지 않는다 | 루트 FS 읽기전용(`--read-only` + tmpfs 홈) — CLI 가 `$HOME/.claude` 에 세션을 써서 3단계로 미룸 |
| 프로세스·자원 | `--memory 4g --cpus 2 --pids-limit 512`, `--cap-drop ALL`, `no-new-privileges`, `--init`, 비루트 사용자 | gVisor(`--runtime runsc`) |
| 네트워크 | `--internal` 도커 네트워크 = 바깥 경로 없음. 유일한 출구는 같은 네트워크의 **CONNECT 허용 목록 프록시**(`api.anthropic.com:443` 만). dev DB·Coolify·GitHub·npm 은 연결 자체가 실패 | npm 레지스트리 등 허용 목록 확장(2단계) |
| 자격증명 | 컨테이너 env 는 **허용 목록만**(`NO_COLOR/LANG/LC_ALL/TERM`, `ANTHROPIC_*`, `CLAUDE_CODE_*`). phase 가 `extra_env` 로 넣은 `DB_*` 같은 값도 걸러진다. 값은 argv 가 아니라 docker 클라이언트 env 에서 읽히도록 `-e KEY` 형태만 쓴다 | 티켓별 단명 토큰 + 도구 게이트웨이 |

## 왜 `--network none` 이 아닌가

Claude CLI 는 모델 API 에 닿아야 한 글자라도 낸다. `--network none` 은 loopback 뿐이라
**모든 티켓이 즉시 실패**한다. "모델 API 하나만 열린 네트워크"가 그 의도의 실행 가능한
형태이고, 그것이 `--internal` 네트워크 + 허용 목록 프록시다. 리터럴 `--network none`
은 `FACTORY_SANDBOX_NETWORK=none` 으로 여전히 고를 수 있다(가짜 CLI 테스트, 또는 나중에
호스트 unix-socket 게이트웨이로 API 를 넣어 줄 때 — Linux 호스트에선 bind-mount 한
unix socket 이 `--network none` 컨테이너에서도 동작하지만 Docker Desktop(macOS)에선
안 되므로 1단계에서 채택하지 않았다).

프록시(`docker/egress-proxy/proxy.py`)는 표준 라이브러리만 쓰는 CONNECT 프록시다.
TLS 를 종단하지 않고 바이트만 옮기므로 컨테이너 안 CLI 의 인증서 검증은 그대로다.
CONNECT 외 메서드는 405, 목록 밖 `host:port` 는 403, 모든 판정을 stdout 에 남긴다.
`tests/test_egress_proxy.py` 가 실제 소켓으로 허용·거부·405 를 검증한다.

## 흐름

```
ticket_executor ─ create_isolated_workspace ─▶ <root>/isolated_workspaces/ticket_<id>/<repo>
claude_service._run_phase_via_pty
   command = [claude, --print, --output-format json, --dangerously-skip-permissions, --model …]
   env     = 호스트 env + extra_env
   spec    = sandbox_runner.wrap_phase(command, cwd, env, phase_name, ticket_id)   ← 순수 함수
             ├ off / 대상 phase 아님 → 그대로
             └ docker → command = [docker run --rm -i --init --name factory-sandbox-t<id>-<rand>
                                    --label factory.sandbox=1 … --network factory-sandbox
                                    -v <ticket_dir>:<ticket_dir> -w <cwd> -e KEY … <image>
                                    claude --print …]
                        env     = 클라이언트용(호스트 env + 우리 프록시 값)
PTYPhaseSession.run()  ─ stdin 으로 프롬프트, stdout 에서 JSON envelope   (변경 없음)
finally: reap_container(name)   ← --rm 이 못 지운 컨테이너(클라이언트 SIGKILL) 정리
```

- **마운트 경로 = 호스트 경로.** 프롬프트에는 작업 클론과 connected 클론이 절대경로로
  박혀 있다(`working_directory`, `connected_working_directory`). 같은 경로에 마운트하면
  프롬프트를 한 글자도 바꾸지 않아도 되고, 마운트 위 조상 디렉터리는 존재하지 않으므로
  CLI 의 조상 `CLAUDE.md` 자동 로드(토큰 세금, CLAUDE.md 맨 위 실측)도 구조적으로 사라진다.
- **cwd 가 `ticket_<n>` 아래가 아니면** cwd 자체만 마운트한다(`mount_root_for`).
- **git 소유권.** 클론은 호스트 계정 소유라 컨테이너 사용자에겐 "dubious ownership" 이다.
  `GIT_CONFIG_*` env 로 `safe.directory=*` 를 넣는다. Linux 호스트에서 쓰기 파일의 소유자를
  맞추려면 `FACTORY_SANDBOX_USER=uid:gid`.
- **종료.** `--rm` 은 정상 종료에만 작동한다. 타임아웃·취소 경로는 docker **클라이언트**를
  SIGTERM→SIGKILL 하는데, 클라이언트가 SIGKILL 로 죽으면 데몬 쪽 컨테이너는 계속 돈다.
  그래서 phase 가 끝날 때마다 이름으로 `docker rm -f`(`reap_container`), 기동·종료 시
  라벨로 일괄 정리(`reap_all`, `main.py` lifespan — `cleanup_all_workspaces()` 의 컨테이너 판).

## 설정 (전부 env, 기본은 off — 코드 경로는 `FACTORY_SANDBOX_MODE=docker` 일 때만 바뀐다)

| env | 기본 | 뜻 |
|---|---|---|
| `FACTORY_SANDBOX_MODE` | `off` | `docker` 로 켠다. 그 외 값은 경고 후 off |
| `FACTORY_SANDBOX_PHASES` | `execute_ticket,execute_ticket_with_constraints` | 감쌀 phase 이름 |
| `FACTORY_SANDBOX_IMAGE` | `factory-ticket-runner:latest` | `docker/ticket-runner` |
| `FACTORY_SANDBOX_NETWORK` | `factory-sandbox` | `--internal` 네트워크 이름, 또는 `none` |
| `FACTORY_SANDBOX_EGRESS_PROXY` | `http://factory-egress:3128` | 비우면 프록시 env 를 넣지 않는다 |
| `FACTORY_SANDBOX_MEMORY` / `_CPUS` / `_PIDS` | `4g` / `2` / `512` | 자원 상한 |
| `FACTORY_SANDBOX_USER` | (없음) | `--user uid:gid` |
| `FACTORY_SANDBOX_DOCKER` | `docker` | docker 바이너리(테스트는 가짜 스크립트를 넣는다) |
| `FACTORY_SANDBOX_CHAT` | `off` | `docker` 면 대화 턴·질문 답변 CLI 도 컨테이너에서(아래 절). 티켓 스위치와 별개 |
| `FACTORY_SANDBOX_CHAT_NETWORK` | `factory-sandbox-chat` | 대화·Q&A 컨테이너의 `--internal` 네트워크(프록시 + DB 중계기) |
| `FACTORY_SANDBOX_DB_RELAY` | `factory-db-relay` | 대화·Q&A 컨테이너의 DB 중계기 이름. 비우면 DB_* 를 넘기지 않는다 |
| `FACTORY_SANDBOX_OTEL_RELAY` | `http://factory-otel-relay:4318` | 컨테이너 CLI 의 자기 span 이 가는 중계기. 비우면 트레이스 키를 버린다 |
| `FACTORY_SANDBOX_AUTH_FILE` | `~/.factory/claude_oauth_token` | **대화·Q&A 만**: env 에 모델 자격증명이 없을 때 여기서 `sk-ant-…` 하나만 뽑아 컨테이너의 `CLAUDE_CODE_OAUTH_TOKEN` 으로 |

컨테이너 안 CLI 인증: 팩토리 프로세스 env 의 `ANTHROPIC_API_KEY` 또는
`CLAUDE_CODE_OAUTH_TOKEN`(`claude setup-token`)이 허용 목록을 타고 들어간다.
**macOS 키체인 자격증명은 컨테이너에서 보이지 않는다.** 대화·Q&A phase 는 env 에 인증 수단
(`ANTHROPIC_API_KEY`·`ANTHROPIC_AUTH_TOKEN`·`CLAUDE_CODE_OAUTH_TOKEN`, 또는 켜진
`CLAUDE_CODE_USE_*`)이 하나도 없으면 `FACTORY_SANDBOX_AUTH_FILE` 에서 토큰 **하나만** 정규식으로
뽑는다. 그 파일은 `claude setup-token` 출력 전체(안내 문구·줄바꿈)일 수 있고, 통째로 넣으면
CLI 가 "Authorization header … contains a line break" 로 실패한다(실측). 뽑은 토큰은
`llm_trace.register_secret` 에 등록한다 — 컨테이너 안 모델은 자기 env 를 읽을 수 있다.
⚠️ **티켓 phase 에는 파일 토큰을 넣지 않는다** — 티켓 워크스페이스는 커밋·푸시되므로 모델이 env
를 파일로 쓰면 저장소로 나간다(리뷰 지적). 티켓 샌드박스는 지금처럼 env 로만 인증한다.
호스트 CLI 의 env 는 건드리지 않는다(호스트는 계속 키체인을 쓴다).

## 대화하기·Q&A (`FACTORY_SANDBOX_CHAT=docker`)

대화 턴(`stream_turn`, phase `chat_turn`)과 질문 답변(`answer_project_question`)의 CLI 는
skip-permissions 로 모델이 쓴 셸을 돌린다. `model_cli_env` 가 env 는 허용 목록으로 막지만
**디스크는 못 막는다** — 호스트에서 돌면 팩토리 사용자가 읽는 `db_config.json`, `~/.factory/*`,
`~/.aws` 를 그대로 읽는다. 이 스위치는 그 둘을 티켓과 같은 이미지·프록시의 컨테이너로 옮긴다.
마운트는 그 대화의 클론 또는 경량 모드의 임시 디렉터리 하나뿐이다.

- **네트워크가 따로다.** 대화·Q&A 는 `factory-sandbox-chat`(internal)에 붙고, 거기엔 프록시와 DB
  중계기가 있다. 티켓 네트워크(`factory-sandbox`)에는 중계기가 없다 — 티켓 컨테이너는 이름 해석조차
  안 된다(실측).
- **프로젝트 DB = MySQL 중계기**(`docker/egress-proxy/mysql_relay.py`, 프록시와 같은 이미지).
  MySQL 은 CONNECT 프록시를 탈 수 없다. 중계기는 bridge 와 chat 네트워크에 붙어 모든 연결을
  **목적지 하나**(`FACTORY_SANDBOX_DB_TARGET`, 기본 `host.docker.internal:3306`)로 보낸다.
  `DB_HOST` 가 루프백(로컬 모드의 프로젝트 계정 `factory_ro_p{id}`)일 때만 `DB_HOST=factory-db-relay`,
  `DB_PORT=3306` 으로 바꿔 넘긴다. 다른 호스트(Coolify 모드의 dev RDS)는 중계기로 닿지 않으므로
  DB_* 를 **넘기지 않는다** — 그 턴은 소스만 보고 답한다. 티켓 phase 엔 루프백이어도 안 들어간다.
- ⚠️ **중계기는 계정을 거른다.** MySQL 은 중계기의 연결을 호스트에서 온 것으로 보므로, 단순 TCP
  중계는 `root@localhost` 를 포함한 **모든 localhost 계정**을 상자 안에 열었다(리뷰 재현). 그래서
  중계기가 MySQL 핸드셰이크를 읽는다: 서버 인사의 `CLIENT_SSL` 비트를 지워 클라이언트의 첫 응답이
  평문으로 오게 하고, 그 사용자명이 `RELAY_ALLOW_USER`(기본 `factory_ro_p[0-9]+`) 가 아니거나 여전히
  SSL·압축을 요구하면 MySQL 에 한 바이트도 보내지 않고 끊는다. 고정 이진 형식 파싱이지 텍스트
  매칭이 아니다. **인증 뒤에도** 클라이언트 → 서버 방향은 패킷 단위로 읽어, 명령 시작(시퀀스 0)
  이 `COM_CHANGE_USER` 면 끊는다 — 아니면 리더로 인증한 세션이 다른 계정으로 재인증할 수
  있었다(재리뷰). 압축 비트를 지우는 것도 그 때문이다(압축되면 이후 패킷을 못 읽는다).
  중계기는 호스트에 닿으려고 기본 bridge 에도 붙어 있으므로, `sandbox.sh up` 이 chat 네트워크
  대역을 `RELAY_ALLOW_FROM` 으로 넘겨 그 밖의 출발지는 거부한다(실측: bridge 컨테이너 거부).
- ⚠️ **그 대가: 중계기 너머는 TLS 가 없다.** `caching_sha2_password` 의 *전체* 인증은 TLS 나 RSA
  키 교환이 필요하고, 이미지의 MariaDB 클라이언트는 평문에서 그것을 못 한다(실측: 캐시를 비운
  뒤 1045). 그래도 동작하는 이유는 *빠른* 인증(스크램블)이 캐시만 있으면 평문에서 되기 때문이고,
  그 캐시는 `local_app_db.chat_db_access` 가 **매 턴 호스트에서 그 계정으로 로그인해 권한을
  검증**하면서 채운다(대화·Q&A 둘 다 그 경로). 실측: `FLUSH PRIVILEGES` → 정상 경로 → 컨테이너
  접속 성공(`Ssl_cipher` 빈 값). 그 검증 로그인을 없애면 중계기 너머 접속이 깨진다.
- **2단계 트레이스는 span 중계기로 간다**(아래 「CLI span 중계기」 절). 중계기를 끄면
  (`FACTORY_SANDBOX_OTEL_RELAY=""`) 트레이스 키를 버리고 게이트웨이 span(1단계)만 남는다.
- **작업 디렉터리는 resolve 한 경로.** 경량 모드의 임시 디렉터리는 macOS 에서 `/var/folders/…`
  (= `/private/var/…` 의 심볼릭 링크)라, `-w` 에 원래 경로를 주면 컨테이너 안에 없는 경로다.
- **docker 클라이언트 env.** 대화 턴의 env 는 모델 허용 목록이라 `DOCKER_HOST`·`DOCKER_CONTEXT` 가
  없다. `wrap_phase` 가 팩토리의 `DOCKER_*` 를 클라이언트 env 에만 더한다(컨테이너엔 안 감) —
  아니면 spawn 과 `reap_container` 가 서로 다른 데몬을 볼 수 있다.
- **정리.** 연결 끊김·무음 타임아웃은 docker **클라이언트**를 kill 한다 → 데몬 쪽 컨테이너는
  계속 돈다. Starlette 는 끊긴 스트림을 anyio cancel scope 로 취소하고, 그 취소가 제너레이터의
  정리 코드에 **다시** 들어온다 — finally 에서 `await proc.wait()` 뒤에 둔 reap 은 한 번도 돌지
  않았다(리뷰 재현). 그래서 `stream_turn` 의 finally 는 「클라이언트 종료 대기 → reap」을
  `detach` 한 태스크로 넘긴다(`_wait_then_reap`); 호출자 쪽 취소는 그대로 전파된다.
- 이미지에 `default-mysql-client`(MariaDB 10.11 클라이언트)가 들어 있다.

실측(2026-10-03, 로컬 MySQL 9.6, sonnet): 코드 모드 대화 턴이 컨테이너 안에서 `mysql` 로 프로젝트
테이블을 조회했고, 같은 턴에서 `db_config.json`·`~/.factory` 는 없음, `$MYSQL_PASSWORD` 는 빈 값,
잔여 컨테이너 0. 중계기 너머 `root` 는 거부, 티켓 네트워크엔 중계기 없음, 기본 bridge 출발지 거부. Q&A 경로는 `node`
사용자·팩토리 디렉터리 안 보임·루프백 아닌 `DB_HOST` 미전달을 확인.

## CLI span 중계기 (`factory-otel-relay`)

CLI 자신의 span(도구·모델 요청, llm_trace 2단계)은 호스트의 팩토리 수신기
(`POST /internal/otel/v1/traces`)로 간다. internal 네트워크엔 그 길이 없고, 호스트 포트를 상자에 열면
팩토리 API 전체가 열린다. 그래서 `scripts/sandbox.sh up` 이 span 중계기(`docker/egress-proxy/otel_relay.py`,
프록시와 같은 이미지)를 bridge 와 **두 샌드박스 네트워크**(티켓·대화)에 띄운다.

- 중계기는 **그 한 경로의 POST 하나**만 넘긴다(대상 `FACTORY_SANDBOX_OTEL_TARGET`, 기본
  `host.docker.internal:8888`). 다른 메서드·경로(절대 URI·`%2F`·쿼리 포함)는 404, 본문 2 MB 초과는 헤더만 보고
  413, chunked·중복 Content-Length·헤더 안 제어문자는 거부. 보내는 요청은 새로 짠다(고정 경로,
  `Content-Type`·`X-Factory-Trace-Token` 두 헤더, 정확한 길이, 연결당 1건).
- ⚠️ **중계기는 모든 샌드박스가 닿는 공유 자원이라 자기 자원을 묶는다.** 1차 구현(연결당 스레드)은 반쯤
  보낸 본문 200개에 17 MB → 404 MB, 허용 목록 밖 peer 도 헤더 7.5 MB 를 쌓게 한 뒤에야 403 을 받았다(리뷰
  재현). 지금은 asyncio 한 스레드: peer 검사는 **accept 직후, 한 바이트도 읽기 전**(`RELAY_ALLOW_FROM` =
  두 샌드박스 대역; 설정됐는데 비면 **아무도** 못 들어온다), 동시 연결 16개(넘치면 즉시 503), 요청 읽기
  20초·전달 20초(각각), 헤더 16 KB(CR·LF·제어문자가 줄 안에 있으면 400 — 맨 LF 로 헤더를 끼워 넣으면 h11
  수신기가 별개 헤더로 읽었다). 중계기 컨테이너도 `--memory 128m --pids-limit 64`(DB 중계기도 같음). `sandbox.sh
  up` 은 대역을 IPv4 하나로 뽑고 못 뽑으면 **기동을 멈춘다**(빈 값이 예전엔 "모두 허용"이었다). 실측: 같은
  200연결 → 16개 보류·184개 503, 메모리 19 MB 그대로.
- 남는 것: 적대적인 컨테이너는 16칸을 20초씩 붙잡아 **다른 호출의 span 전달**을 늦추거나 잃게 할 수 있다
  (CLI 내보내기는 재시도한다). 실행·응답성에는 닿지 않는다.
- **인증은 하지 않는다** — 수신기가 한다(호출별 토큰, 적대적 송신자 가정, #43). 중계기는 수신기 앞의
  좁은 문일 뿐이다(실측: 토큰 없는 POST 는 수신기가 401, `/health`·`/api/…` 는 중계기가 404, 컨테이너에서
  `host.docker.internal:8888` 직접 접속은 불가).
- **키는 미리, 값은 나중에.** 티켓 phase 는 `wrap_phase` 가 게이트웨이 호출보다 먼저라, 트레이스 env 는
  `PTYPhaseSession.run` 이 spawn 직전에 docker 클라이언트 env 에 합친다. 그래서 `wrap_phase` 는
  `llm_trace.CLI_TRACE_ENV_KEYS` 를 값이 없어도 전부 `-e KEY` 로 올린다(없는 키는 docker 가 넘기지 않는다).
- ⚠️ **그래서 env 의 트레이스 키는 지운다.** 티켓의 env 는 프로세스 env 통째라, 팩토리 자신의 `OTEL_*`
  (예: 다른 수집기의 인증 헤더)가 있으면 `-e KEY` 목록을 타고 트레이스가 꺼진 호출에도 상자로 들어갔다(리뷰
  재현). `wrap_phase` 는 `env` 의 트레이스 키를 버리고, **그 호출의** 트레이스 env 만 받는다 — PTY 는 spawn
  때 합치고, 대화 턴은 `trace_env=` 인자로 따로 넘긴다(샌드박스가 아니면 예전처럼 합쳐진다).
  `--network none` 이면 중계기에 닿지 못하므로 트레이스 키를 버린다. `host:port` 로 준 중계기 주소엔 `http://`
  를 붙인다.
  엔드포인트만 `-e OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=<중계기>/internal/otel/v1/traces` 로 **고정**한다 —
  클라이언트 env 의 값은 호스트 주소(127.0.0.1)라 상자 안에선 의미가 없다. 키 목록은 `cli_env` 가 내는 키와
  테스트로 묶여 있다.
- 중계기는 평문 HTTP 라 CONNECT 프록시를 타면 안 된다: 컨테이너의 `NO_PROXY`/`no_proxy` = 중계기 호스트.
- ⚠️ 대상 포트는 `sandbox.sh up` 시점에 하나로 정해진다(기본 8888). 다른 포트의 워크트리 서버가 컨테이너
  CLI 를 띄우면 그 span 은 8888 의 인스턴스로 간다(토큰이 같은 Langfuse 키로 서명돼 있으면 받아들여진다).

실측(2026-10-03, 로컬, haiku, `FACTORY_SANDBOX_MODE=docker` 티켓 phase): Langfuse 의 티켓 trace 에
게이트웨이 GENERATION 아래 `claude_code.interaction` → `llm_request` 2개·`tool: Bash`·`tool.execution`·
`tool.blocked_on_user` — observation 7개, 계정 신원 0.

## 야간 가이드 크론 (은퇴)

`FACTORY_SANDBOX_CRON` 은 야간 가이드 덧붙이기 크론의 CLI 를 스테이징 디렉터리 하나만 마운트한 컨테이너에서
돌리던 스위치였다. 크론이 은퇴하면서(교훈 저장소 4단계, [lessons.md](lessons.md)) 스위치·`CRON_PHASES`·스테이징
코드를 함께 지웠다. 설정해도 아무 일도 하지 않는다.

## 운영

```
scripts/sandbox.sh build    # 이미지 2개. CLI 버전은 호스트 `claude --version` 에 맞춰 핀
scripts/sandbox.sh up       # --internal 네트워크 2개(티켓·대화) + 프록시(둘 다) + DB 중계기(대화만) + span 중계기(둘 다)
scripts/sandbox.sh smoke    # (1) github.com 이 막히는지 (2) 프록시 너머로 claude --print 가 답하는지
scripts/sandbox.sh status / down
FACTORY_SANDBOX_MODE=docker ./start-local.sh
FACTORY_SANDBOX_CHAT=docker ./start-local.sh    # 대화하기·Q&A 만
```

## 아는 한계 (고칠 때 여기부터)

- (sdk 모드는 이 문제를 `sdk_executor/deps.py` 가 푼다 — Linux 컨테이너가 설치한다.
  [sdk-executor.md](sdk-executor.md) "의존성 준비".) cli+샌드박스 모드에선 아래가 그대로다:
- **호스트에서 선설치한 `node_modules` 는 플랫폼이 다르면 컨테이너에서 못 쓴다.** #375 가
  격리 워크스페이스에 `npm install` 을 해 두는데, macOS 호스트의 darwin 바이너리(swc,
  esbuild)는 Linux 컨테이너에서 실패한다. Linux 호스트(운영)에선 문제없다. 로컬 개발
  머신에선 샌드박스 모드일 때 선설치를 컨테이너 안에서 하거나 건너뛰어야 한다 — 2단계
  (npm 레지스트리 허용)와 함께 처리.
- `--mcp-config` 처럼 **호스트 파일 경로를 인자로 받는 phase** 는 샌드박스 대상이 아니다
  (브라우저 테스트). 대상에 넣으려면 그 파일도 마운트해야 한다.
- 호스트 `~/.claude/settings.json` 의 설정(모델 별칭 등)은 컨테이너에 없다. 모델은 argv
  `--model` 로 이미 명시되므로 실행에는 영향 없다.
- 컨테이너 기동 오버헤드는 수 초다. 30분짜리 티켓 phase 에서는 무시할 수준이지만
  `say OK` 프로브로 재면 그대로 보인다.

## 다음 단계

2. 허용 목록에 `registry.npmjs.org:443` 등을 추가하고 `node_modules` 캐시 볼륨을 붙인다.
   DB·가이드·티켓 조회는 프록시가 아니라 **도구 게이트웨이**(읽기 전용 MCP)로 준다.
3. `--runtime runsc`(gVisor) + `--read-only` + tmpfs 홈. diff 검사(허용 경로·크기·시크릿
   패턴)를 커밋 전에 넣는다.
