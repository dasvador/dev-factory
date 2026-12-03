# 팩토리 설치 — 회사 노트북 (macOS)

> 작성 2026-12-04. 팩토리는 맥에서 만들고 돌려 왔지만, **이 노트북·이 순서로는 아직 설치해 본 적이 없다.**
> 설치하면서 막힌 곳과 실제 값은 이 문서에 바로 고쳐 적는다. 설계는 `docs/architecture/branch-flow.md`.

## 0. 먼저 알아 둘 것

- **노트북이 잠들면 팩토리도 멈춘다.** 덮개를 닫거나 잠자기에 들어가면 진행 중인 티켓이 끊긴다
  (다시 켜면 기동 복구가 처리 중 티켓을 대기열로 되돌린다). 작업을 맡기는 동안은 5절의 `caffeinate` 를 쓴다.
- **회사 자격증명이 같은 디스크에 있다.** 그래서 모델이 실행하는 명령은 반드시 격리해서 돌린다 —
  Claude 티켓은 Docker 컨테이너(네트워크 없음, 작업 클론 하나만 보임), Codex 티켓은 Codex 자체 샌드박스.
- **아래 코드 변경이 들어가기 전에는 회사 저장소를 등록하지 않는다.** 지금 코드는 티켓을 프로젝트 브랜치(`main`)에
  바로 push 한다. 브랜치 흐름 1·2단계가 먼저다(설계 문서 「단계」).
  - 함께 들어갈 것: 대기 주소를 `127.0.0.1` 로 줄 수 있게(지금 `0.0.0.0` 고정), 도구 컨테이너 이미지 Node 22
    (지금 20 — 회사 저장소는 22.18 이상 필요).

## 1. 설치할 것

| 무엇 | 방법 | 비고 |
|---|---|---|
| Homebrew | https://brew.sh | |
| Python 3.12 | `brew install python@3.12` | 3.10 이상 |
| git, GitHub CLI | `brew install git gh` | |
| Docker Desktop | `brew install --cask docker` 후 한 번 실행 | 설정에서 메모리 8GB 이상 권장 |
| Claude Code | `curl -fsSL https://claude.ai/install.sh \| bash` | `~/.local/bin/claude` |
| Codex CLI | `npm install -g @openai/codex` (Node 필요) | 0.163.0 에서 옵션 확인함 |

## 2. 로그인

```bash
claude                  # Claude 로그인 (팩토리용 계정 — 회사의 다른 에이전트와 다른 계정 권장)
claude setup-token      # 컨테이너용 장기 토큰
mkdir -p ~/.factory && chmod 700 ~/.factory
install -m 600 /dev/null ~/.factory/claude_oauth_token
# 출력된 토큰(sk-ant-…)을 위 파일에 붙여 넣는다. 화면·로그에 다시 출력하지 않는다.

codex login             # Codex 로그인 (회사 작업에 써도 되는 계정인지 확인)

gh auth login           # 회사 GitHub. fine-grained 토큰, 저장소 회사 저장소 하나만:
                        #   Contents RW, Pull requests RW, Actions R, Checks R, Metadata R
gh auth setup-git
git config --global core.autocrlf false
```

- `~/.factory/claude_oauth_token` 은 기존 코드가 읽는 경로라 그대로 쓴다(`app/services/sandbox_runner.py`).

## 3. MySQL (팩토리 자체 데이터용, 컨테이너)

팩토리의 티켓·프로젝트·호출 기록을 담는다. 회사 저장소의 DB 와는 무관하다.

```bash
lsof -nP -iTCP:3306 -sTCP:LISTEN && echo "3306 사용 중 — 다른 포트로"
docker volume create factory-mysql-data
docker run -d --name factory-mysql --restart unless-stopped \
  -p 127.0.0.1:3306:3306 \
  -e MYSQL_ROOT_PASSWORD='<비밀번호>' -e MYSQL_DATABASE=factory \
  -v factory-mysql-data:/var/lib/mysql mysql:8.4
```

## 4. 팩토리 받기와 설정

```bash
mkdir -p ~/work && cd ~/work
git clone https://github.com/dasvador/dev-factory.git factory
cd factory
python3.12 -m venv venv && venv/bin/pip install -r requirements.txt
scripts/sandbox.sh build      # 도구 컨테이너 이미지들(몇 분)
```

`~/work/factory/db_config.json` (git 에 올라가지 않는 파일):
```json
{"host": "127.0.0.1", "port": 3306, "username": "root",
 "password": "<비밀번호를 base64 로>", "database": "factory"}
```
비밀번호 base64: `printf '%s' '<비밀번호>' | base64`

`~/.config/factory/env` (권한 600, 비밀값 없음):
```bash
CD_MODE=local                  # Coolify·AWS 경로 끔
FACTORY_SDK_BACKEND=container     # Claude 티켓의 도구는 반드시 컨테이너에서. Docker 가 꺼져 있으면 실패(호스트로 내려가지 않음)
FACTORY_CI_BACKEND=container
FACTORY_WORKSPACES_ROOT=$HOME/work/factory-workspaces
FACTORY_APPLY=off         # 팩토리 자기 수정 적용 끔
FACTORY_SEMANTIC_SEARCH=off       # 첫 색인에 CPU 몇 시간. 회사 저장소는 팩토리 가이드를 쓰지 않는다
APP_HOST=127.0.0.1             # 코드 변경 후 동작
```

- 작업 클론은 `~/work/factory-workspaces` 에 생긴다. 저장소 폴더 안이나 다른 저장소 아래에 두지 않는다
  (상위 폴더의 `CLAUDE.md` 가 매 호출 비용에 붙는다 — `CLAUDE.md` 「Why the workspaces are not in the repo」).
- 텔레그램은 설정하지 않는다. 입구와 보고는 슬랙 봇(`/dev`)이다 — 아래 「슬랙 봇」.

## 5. 실행

```bash
cd ~/work/factory
set -a; . ~/.config/factory/env; set +a
./start.sh
caffeinate -is -w "$(cat .dev_factory.pid)" &    # 팩토리가 도는 동안 잠자기 막기(전원 연결 시)
tail -f logs/dev_factory.log
```

- 멈춤: `./stop.sh`. Docker Desktop 이 먼저 떠 있어야 한다.
- 팩토리 화면: `http://127.0.0.1:8888`

## 5-1. 슬랙 봇 (요청 입구 + 알림)

1. 회사 슬랙에 앱을 만든다(워크스페이스 관리자 승인이 필요할 수 있다). Socket Mode 켜기, 슬래시 명령 **`/dev`**,
   이벤트 `app_mention`, 봇 권한 `commands`·`chat:write`·`app_mentions:read`·`files:read`.
2. `~/.factory/slack.env` (권한 600):
   ```
   SLACK_BOT_TOKEN=xoxb-…
   SLACK_APP_TOKEN=xapp-…
   SLACK_ALLOWED_USERS=U…,U…     # 비어 있으면 아무 요청도 받지 않는다
   ```
3. 실행: `venv/bin/python scripts/slack_bot.py` (팩토리와 따로 띄운다).
4. 채널에서 `/dev 프로젝트 <id>` 로 프로젝트를 연결하고 `/dev 티켓 <내용>` 으로 요청한다. `[codex]` 를 붙이면 Codex 로 돈다.
   완료되면 그 스레드에 PR 주소, 검사 실패로 생긴 수정 티켓, 머지·충돌 같은 PR 상태가 올라온다.

## 6. 확인 순서

1. `lsof -nP -iTCP:8888 -sTCP:LISTEN` 이 `127.0.0.1:8888` 만 보인다(`*:8888` 이면 대기 주소 변경이 안 들어간 것).
2. **연습용 저장소로 먼저 돌린다** — 빈 개인 저장소를 등록하고 간단한 티켓 두 개:
   - Claude 티켓: 로그에 컨테이너 백엔드(`docker unusable … HOST` 경고가 없어야 함), 실행 중 `docker ps` 에 도구 컨테이너.
   - `[codex]` 표시 티켓: Codex 로 돌고, 호출 기록에 `provider=codex` 와 토큰 수가 남는다.
   - 둘 다 작업 브랜치 `ticket/{id}` 와 PR 로 끝난다(main 에 직접 push 없음).
3. 그다음에 `회사 저장소` 를 등록한다.
