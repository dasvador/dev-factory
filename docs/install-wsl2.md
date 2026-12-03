# 팩토리 설치 — Windows 11 WSL2 (Docker Engine)

> 작성 2026-12-04. 기본 설치 장비는 맥 노트북이다(`docs/install-macos.md`). 이 문서는 Windows PC 에서
> 돌려야 할 때를 위한 예비 경로이고, **아직 이 순서로 실제 설치해 본 적이 없다.**
> 설치하면서 막힌 곳과 실제 값은 이 문서에 바로 고쳐 적는다. 「확인 필요」는 추측이 섞인 곳이다.
> 설계는 `docs/architecture/branch-flow.md`.

## 0. 먼저 알아 둘 것

- **Docker Desktop 이 아니라 WSL 안에 Docker Engine 을 직접 설치한다.** Docker Desktop 은 회사 규모에 따라
  유료 라이선스가 필요하고, Engine 만으로 충분하다.
- **WSL 이 꺼지면 팩토리도 멈춘다.** Windows 는 쓰는 창이 없으면 WSL 을 내린다. 상주시키려면 7절을 따른다.
- **메모리는 `.wslconfig` 가 정한 만큼을 모든 WSL 배포판이 나눠 쓴다**(기본: Windows 메모리의 절반).
  같은 배포판에서 다른 상주 서비스가 돌고 있다면 팩토리·도구 컨테이너 상한을 줄인다(6-4, 7절).
- **모델이 실행하는 명령은 반드시 격리한다** — Claude 티켓은 Docker 컨테이너(네트워크 없음, 작업 클론 하나만 보임),
  Codex 티켓은 Codex 자체 샌드박스. 같은 디스크에 회사 자격증명이 있기 때문이다.
- **미러 네트워킹(`networkingMode=mirrored`)을 쓰는 장비면 WSL 에서 `0.0.0.0` 으로 연 포트가 Windows 의
  네트워크에도 열릴 수 있다**(확인 필요 — Hyper-V 방화벽 설정에 따라 다름). 팩토리·MySQL 은 `127.0.0.1` 에만 연다.

## 1. WSL 준비 (Windows, 관리자 PowerShell)

```powershell
wsl --install -d Ubuntu-24.04     # 이미 있으면 생략
wsl --update
```

systemd 가 켜져 있어야 한다. WSL 안에서 확인:
```bash
cat /etc/wsl.conf          # [boot] systemd=true 가 있어야 함
```
없으면 root 로 아래를 넣고 Windows 에서 `wsl --shutdown` 후 다시 들어간다.
```ini
[boot]
systemd=true
```

## 2. 배치: 별도 사용자 `factory`

- **별도 Linux 사용자 `factory`** 로 돌린다. 이미 쓰고 있는 사용자(특히 다른 에이전트가 도는 계정)에
  Docker 권한을 주지 않는다 — `docker` 그룹은 사실상 root 권한이다.
- 저장소와 작업 폴더는 반드시 **리눅스 쪽(`/home/factory/...`)** 에 둔다. `/mnt/c/...` 는 느리고 권한이 꼬인다.

## 3. root 단계 (`wsl -d Ubuntu-24.04 -u root`)

```bash
# 3-1. 사용자
id factory >/dev/null 2>&1 || useradd -m -s /bin/bash factory

# 3-2. 기본 도구 (Ubuntu 24.04: python3 = 3.12)
apt-get update
apt-get install -y git curl ca-certificates python3 python3-venv python3-dev build-essential lsof

# 3-3. Docker Engine (공식 apt 저장소 — https://docs.docker.com/engine/install/ubuntu/)
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] \
https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  > /etc/apt/sources.list.d/docker.list
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin
systemctl enable --now docker
usermod -aG docker factory          # factory 만

# 3-4. GitHub CLI (공식 apt 저장소 — https://github.com/cli/cli/blob/trunk/docs/install_linux.md)
curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
  -o /etc/apt/keyrings/githubcli-archive-keyring.gpg
chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] \
https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list
apt-get update && apt-get install -y gh

# 3-5. Node (Codex CLI 용). Node 22 — NodeSource (https://github.com/nodesource/distributions)
curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
apt-get install -y nodejs
```

확인:
```bash
docker run --rm hello-world
systemctl is-system-running        # running (또는 degraded — 실패 유닛 확인)
```

## 4. MySQL (팩토리 자체 데이터용, 컨테이너, 127.0.0.1 에만)

팩토리의 티켓·프로젝트·호출 기록을 담는다. 대상 저장소의 DB 와는 무관하다.

```bash
# factory 사용자로 (sudo -iu factory)
ss -ltn | grep -q ':3306 ' && echo "3306 사용 중 — 다른 포트로 바꿀 것"
docker volume create factory-mysql-data
docker run -d --name factory-mysql --restart unless-stopped \
  -p 127.0.0.1:3306:3306 \
  -e MYSQL_ROOT_PASSWORD='<비밀번호>' -e MYSQL_DATABASE=dev_factory \
  -v factory-mysql-data:/var/lib/mysql mysql:8.4
```

`--restart unless-stopped` 라서 Docker 가 뜨면 같이 뜬다.

## 5. 로그인 (factory 사용자, `sudo -iu factory`)

```bash
# Claude Code
curl -fsSL https://claude.ai/install.sh | bash      # ~/.local/bin/claude
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.profile && . ~/.profile
claude                  # 처음 한 번 로그인 (팩토리용 계정 — 다른 에이전트와 다른 계정 권장, 사용량 한도를 나눠 먹지 않게)
claude setup-token      # 컨테이너용 장기 토큰
mkdir -p ~/.factory && chmod 700 ~/.factory
install -m 600 /dev/null ~/.factory/claude_oauth_token && nano ~/.factory/claude_oauth_token
# 출력된 토큰(sk-ant-…)을 붙여 넣는다. 화면·로그에 다시 출력하지 않는다.

# Codex (쓸 때만)
mkdir -p ~/.npm-global && npm config set prefix ~/.npm-global
echo 'export PATH="$HOME/.npm-global/bin:$PATH"' >> ~/.profile && . ~/.profile
npm install -g @openai/codex
codex login             # 브라우저가 안 뜨면 출력된 주소를 Windows 브라우저에서 연다

# GitHub
gh auth login           # fine-grained 토큰, 대상 저장소만:
                        #   Contents RW, Pull requests RW, Actions R, Checks R, Metadata R
                        #   (prod 승격을 쓰면 Actions RW)
gh auth setup-git
git config --global user.name  "<이름>"
git config --global user.email "<메일>"
git config --global core.autocrlf false
```

## 6. 팩토리 받기와 설정 (factory 사용자)

### 6-1. 코드와 파이썬 환경

```bash
mkdir -p ~/work && cd ~/work
git clone https://github.com/dasvador/dev-factory.git factory
cd factory
python3 -m venv venv
venv/bin/pip install -r requirements.txt
```

### 6-2. DB 접속 (`~/work/factory/db_config.json`, git 에 올라가지 않는 파일)

```json
{"host": "127.0.0.1", "port": 3306, "username": "root",
 "password": "<비밀번호를 base64 로>", "database": "dev_factory"}
```
비밀번호 base64: `printf '%s' '<비밀번호>' | base64`

### 6-3. 환경 (`~/.config/factory/env`, 권한 600, 비밀값 없음)

```bash
CD_MODE=local                          # Coolify·AWS 경로 끔
FACTORY_SDK_BACKEND=container          # Claude 티켓 도구는 반드시 컨테이너에서. Docker 가 없으면 실패(호스트로 내려가지 않음)
FACTORY_SDK_SANDBOX_USER=1000:1000     # `id -u`:`id -g` 값. 리눅스는 마운트한 클론의 소유자가 숫자 그대로라 필요
FACTORY_SDK_SANDBOX_MEMORY=2g          # 기본 4g. WSL 메모리가 넉넉하면 생략
FACTORY_CI_BACKEND=container
FACTORY_WORKSPACES_ROOT=/home/factory/work/factory-workspaces
FACTORY_APPLY=off                      # 팩토리 자기 수정 적용 끔
FACTORY_SEMANTIC_SEARCH=off            # 첫 색인에 CPU 몇 시간. 대상 저장소는 팩토리 가이드를 쓰지 않는다
APP_HOST=127.0.0.1
```

- 작업 클론(`FACTORY_WORKSPACES_ROOT`)은 저장소 폴더 안이나 다른 저장소 아래에 두지 않는다
  (상위 폴더의 `CLAUDE.md` 가 매 호출 비용에 붙는다).

### 6-4. 도구 컨테이너 이미지

```bash
cd ~/work/factory
scripts/sandbox.sh build      # 티켓 실행 이미지 외 몇 개(몇 분)
docker images | grep factory-ticket-runner
```

## 7. 상주 (systemd 시스템 서비스, root 로 설치)

`/etc/systemd/system/factory.service`:
```ini
[Unit]
Description=Dev factory (127.0.0.1:8888)
After=network-online.target docker.service
Requires=docker.service

[Service]
User=factory
WorkingDirectory=/home/factory/work/factory
EnvironmentFile=/home/factory/.config/factory/env
Environment=PATH=/home/factory/.local/bin:/home/factory/.npm-global/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/home/factory/work/factory/venv/bin/python run.py
Restart=on-failure
RestartSec=30
MemoryMax=6G

[Install]
WantedBy=multi-user.target
```

슬랙 봇은 따로 띄운다. `/etc/systemd/system/factory-slackbot.service`:
```ini
[Unit]
Description=Dev factory Slack bot
After=factory.service

[Service]
User=factory
WorkingDirectory=/home/factory/work/factory
ExecStart=/home/factory/work/factory/venv/bin/python scripts/slack_bot.py
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload && systemctl enable --now factory factory-slackbot
journalctl -u factory -f
```

- `start.sh`·`stop.sh` 는 쓰지 않는다(nohup + PID 파일 방식이라 systemd 와 겹친다). 재시작은 `systemctl restart factory`.
- **WSL 자체를 켜 두기**: Windows 는 열린 WSL 세션이 없으면 배포판을 내린다. 작업 스케줄러에 로그온 시
  `wsl.exe -d Ubuntu-24.04 -u factory -- sleep infinity` 를 숨김으로 실행하는 작업을 등록한다(확인 필요 —
  Windows 버전에 따라 `vmIdleTimeout` 설정이 더 필요할 수 있다). 장비가 잠자기에 들어가면 그래도 멈춘다.

## 8. 슬랙 봇 설정

1. 슬랙에 앱을 만든다(워크스페이스 관리자 승인이 필요할 수 있다). Socket Mode 켜기, 슬래시 명령 **`/dev`**,
   이벤트 `app_mention`, 봇 권한 `commands`·`chat:write`·`app_mentions:read`·`files:read`.
2. `~/.factory/slack.env` (권한 600):
   ```
   SLACK_BOT_TOKEN=xoxb-…
   SLACK_APP_TOKEN=xapp-…
   SLACK_ALLOWED_USERS=U…,U…     # 비어 있으면 아무 요청도 받지 않는다
   ```
3. Socket Mode 라 밖에서 들어오는 포트가 필요 없다(봇이 슬랙으로 나가서 연결한다).
4. 채널에서 `/dev 프로젝트 <id>` 로 프로젝트를 연결하고 `/dev 티켓 <내용>` 으로 요청한다. `[codex]` 를 붙이면 Codex 로 돈다.

## 9. 확인 순서

1. `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8888/` → 200, Windows 브라우저에서도
   `http://127.0.0.1:8888` 이 열림(WSL 기본 NAT 모드에서도 localhost 전달로 열린다 — 확인 필요).
2. `ss -ltn | grep 8888` 이 `127.0.0.1:8888` 만 보인다.
3. **연습용 저장소로 먼저 돌린다** — 빈 개인 저장소를 `branch_flow` 켜고 등록, 간단한 티켓 두 개:
   - Claude 티켓: 로그에 컨테이너 백엔드(`docker unusable … HOST` 경고가 없어야 함), 실행 중 `docker ps` 에 도구 컨테이너.
     작업 클론 파일 소유자가 `factory` 인지(`FACTORY_SDK_SANDBOX_USER` 가 틀리면 commit 단계에서 권한 오류).
   - `[codex]` 표시 티켓: Codex 로 돌고, 호출 기록에 `provider=codex` 와 토큰 수가 남는다.
   - 둘 다 작업 브랜치 `ticket/{id}` 와 PR 로 끝난다(main 에 직접 push 없음).
4. 같은 배포판에 다른 서비스가 있으면 메모리 여유 `free -h`.
5. 그다음에 실제 저장소를 등록한다. 처음에는 `merge_policy=external`(사람이 머지)로 둔다.
