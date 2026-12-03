# 팩토리를 Chums 에이전트로 — 작업 브랜치 → 저장소 CI → 머지 → 배포 추적

> 상태: **1~6단계 구현됨(2026-12-04)** (12-04 개정: Chums 참여 방식, 회사 노트북에서 실행, Codex 엔진 추가). 단계별 PR 이 머지될 때마다 이 문서를
> 「지금 계약」으로 고친다. 첫 대상 저장소: `회사 저장소` (쇼핑몰 프론트 중심).
> 설계는 저장소에 묶지 않고, 저장소별 값은 프로젝트 설정으로 넣는다.

## 왜

회사는 이미 **Chums**(Matrix 프로토콜 기반 메신저)에서 사람과 여러 AI 에이전트가 한 방에 모여 개발한다. 기존 에이전트들이 도는 사내 장비가 버거워져, **쇼핑몰 개발의 부하를 다른 장비로 떼어 내는 것**이 이 일의 목적으로 보인다(회사 확인 필요).

그래서 팩토리는 **별도 시스템이 아니라 Chums 방에 들어가는 에이전트 하나**로 붙는다(2026-12-04 사용자 결정, A 방식).
Chums 방에 붙어 있는 것은 가볍고(메시지 송수신), 무거운 일(모델 세션·클론·테스트)은 전부 팩토리 장비에서 한다.
팩토리가 보태는 것은 두 가지다.

1. **대량 병렬 개발** — 티켓마다 작업 브랜치를 따서 여러 건을 동시에 개발하고 PR 로 내보낸다.
   12/28 드랍 대비 요청 물량을 받는 몫이다.
2. **진행 상황판(칸반)** — 채팅은 「지금 어떤 요청이 어느 단계인지」를 한눈에 보여 주지 못한다.
   접수 → 기획 → 개발 → QA → test → staging → prod 를 카드로 보여 준다.

회사의 검사·리뷰·머지·배포 체계는 건드리지 않는다. 팩토리가 지금 하는 일 중 일부는 회사 쪽 것으로 대체한다.

| 지금 팩토리 단계 | 새 흐름 | 이유 |
|---|---|---|
| 티켓 등록(팩토리 UI·슬랙) | **Chums 방 메시지가 입구** | 회사가 일하는 곳 |
| 프로젝트·저장소 생성(템플릿) | **쓰지 않음** — 기존 저장소를 등록만 | 저장소가 이미 있다 |
| 클론 → 개발 → 커밋 | **유지**, 단 `main` 이 아니라 **작업 브랜치** | 핵심 기능. 브랜치라서 여러 건 동시 진행 |
| 팩토리 자체 빌드·테스트 | **대체** — 저장소의 PR 검사(GitHub) 결과를 기다림 | 저장소 CI 가 더 정확하다 |
| PR → 머지 | **유지**, 머지 주체는 프로젝트 설정 | 회사 리뷰 정책과 맞춰야 한다 |
| 팩토리 배포 | **쓰지 않음** — 머지 뒤 저장소 Actions 실행을 **추적만** | 저장소가 `main` push 로 스스로 배포한다 |
| 팩토리 가이드 주입 | **끔** — 저장소의 `AGENTS.md`/`CLAUDE.md` 를 따름 | 스택이 달라서 해롭다 |
| 결과 알림(텔레그램·슬랙) | **Chums 스레드에 보고** | 요청한 곳으로 답한다 |

## 목표 흐름

```
Chums 방: 사람 또는 총괄 에이전트가 팩토리 계정을 멘션해 요청
  └─ 팩토리: 요청 = 카드(칸반) 하나, 그 메시지의 스레드가 이 카드의 대화 창구
       ├─ (필요하면) 기획: 사양 초안을 스레드에 올림 → 허용된 사람이 승인
       └─ 티켓(들) → main 을 클론 → ticket/{id} 브랜치 → 개발·커밋 → push → PR
            └─ 스레드에 PR 링크 보고 → 저장소 PR 검사 대기
                 ├─ 실패 → 같은 브랜치에 수정 티켓 → 다시 push → 다시 대기
                 └─ 통과 → 머지(정책) → main push 로 저장소 배포가 스스로 실행
                      └─ 팩토리는 실행 결과를 기록하고 스레드에 보고 → 실패면 수정 티켓
       └─ staging → prod 같은 승격은 허용된 사람이 스레드에서 승인(에이전트 승인은 받지 않음)
```

이미 같은 모양이 팩토리 자신에게 있다 — `factory_pr.py`(브랜치 + PR), `factory_verify.py`(PR 검증),
`factory_apply.py`(머지 후 적용). 이것을 **일반 프로젝트용으로 일반화**한다.

## 결정

| 항목 | 결정 | 날짜 |
|---|---|---|
| 운영 | 팩토리 1개 + 여러 프로젝트. **사용자의 회사 노트북(맥, 메모리 32GB)** 에서 돈다(`docs/install-macos.md`). WSL2 장비안은 보류((WSL 안 — 보류)) | 12-04 |
| 실행 엔진 | Claude(기본) + **Codex**(무거운 티켓·지정한 티켓). 아래 「실행 엔진」 절 | 12-04 |
| 입구·보고 | **슬랙 봇 `/dev`**(12-04 개정 — 처음엔 Chums 참여(A 방식)였으나 슬랙으로 바꿈). 요청한 스레드에 PR·수정 티켓·PR 상태를 알린다 | 12-04 |
| 범위 | 전사가 아니라 **회사 저장소 시범**부터 | 12-03 |
| 기존 저장소 | **그 스택 그대로** 등록(Next.js 이관·템플릿 생성 없음) | 12-03 |
| 작업 단위 | 티켓 1개 = 작업 브랜치 1개 `ticket/{id}` (`main` 에서 분기) | 12-03 |
| 검사 관문 | 저장소의 PR 검사 결과(GitHub). 팩토리 안 빌드·테스트는 이 흐름에서 돌리지 않음 | 12-03 |
| 배포 | 머지 커밋으로 시작된 Actions 실행을 **추적**. 팩토리는 배포를 시작하지 않음 | 12-03 |
| 가이드 | 팩토리 가이드 주입 끔. 저장소 지침 파일을 따름 | 12-03 |

**바뀐 결정과 이유:**
- *`workflow_dispatch` 로 팩토리가 배포 시작* → 버림(12-03). 브랜치 흐름에서는 검사를 통과한 것만 `main` 에
  들어가고, 회사 저장소의 배포 workflow 는 이미 `main` push 로 돈다 — 팩토리가 dispatch 하면 **두 번 배포**된다.
- *팩토리 빌드·테스트 통과 시 머지* → 저장소 PR 검사로 대체(12-03). 회사 저장소는 루트에 build 스크립트가 없고
  콘솔이 하위 폴더라 팩토리의 감지·명령이 맞지 않는다.
- *팩토리 UI·슬랙이 입구* → Chums 방(12-04). 회사가 이미 그곳에서 사람과 에이전트가 같이 일한다.
  팩토리가 따로 입구를 두면 요청이 어디로 갔는지 사람이 헷갈리고 엔진이 둘이 된다.
- *회사 WSL2 장비에 상주* → 사용자의 회사 노트북(12-04). 32GB 맥이라 웬만한 사내 서버보다 빠르고, 팩토리는
  원래 맥에서 만들고 돌려 왔으므로 바꿀 것이 적다. 대신 노트북이 잠들면 멈춘다(설치 문서 참고).

## 실행 엔진: Claude 와 Codex

Codex 는 Claude Code 보다 쓰는 사람이 적어 사용량 여유가 크다(사용자 판단). 그래서 **오래 걸리거나 토큰을 많이
쓰는 티켓만 Codex 로** 보낸다(12-04 결정: 아래 규칙 (가) + (다)).

⚠️ **지금 팩토리에는 Codex 실행 경로가 없다.** 설정의 `ai_fallback_provider: "codex"` 는 이름만 남은 값이고,
실행기는 Claude 만 고른다(`ticket_executor._get_ai_providers`). 새로 만든다.

### 어느 티켓을 Codex 로 보내나
- 티켓에 새 컬럼 `engine` (`claude` / `codex`, 비면 아래 규칙).
- **(다) 사람이 지정 — 가장 우선.** 요청 글에 `[codex]` 또는 `[claude]` 표시가 있으면 그 엔진. 팩토리 화면의
  티켓 등록에도 같은 선택 칸. 표시는 코드가 정해진 문자열로만 읽는다(모델에게 판단을 맡기지 않는다).
- **(가) 등록할 때 분류.** 표시가 없으면, 팩토리가 이미 하는 등록 시 복잡도 분석의 결과를 쓴다 —
  `recommended_model = opus`(무거움)로 분류된 티켓은 `codex`, 나머지는 `claude`.
- 프로젝트 설정 `codex_routing`: `off`(쓰지 않음) / `heavy`(위 규칙, 기본) / `all`(모든 티켓). 시범 중에 끄고 켤 수 있게.
- **같은 브랜치의 수정 티켓**(검사 실패·충돌 해소)은 원래 티켓의 엔진을 물려받는다.
- **Codex 를 쓸 수 없을 때**(설치 안 됨·로그인 만료·사용량 한도): (가)로 정해진 티켓은 Claude 로 돌리고 로그에 남긴다.
  (다)로 사람이 지정한 티켓은 바꾸지 않고 기다리며, 이유를 스레드에 알린다.
- 실행 중 Claude 가 한도에 걸리면 Codex 가 이어받는 방식(나)은 이번 범위 밖이다. 필요해지면 따로 한다.

### Codex 로 실행하는 방법
티켓 실행은 모두 `ClaudeService._run_execute_phase` 한 곳을 지난다(지금은 CLI 또는 SDK). 여기에 **세 번째 방식**을 둔다.

```
codex exec --json -C <작업 클론> -s workspace-write -o <마지막 답 파일> [-m <모델>] -   (프롬프트는 표준 입력)
```
(옵션은 codex-cli 0.163.0 도움말로 확인, 2026-12-04)

- **결과**: `-o` 파일의 마지막 답을 작업 요약으로, `--json` 이벤트에서 토큰 사용량을 읽어 기존 결과 형식
  (`PTYPhaseResult`)으로 돌려준다. 호출하는 쪽은 어느 엔진이 돌았는지 몰라도 된다. 커밋·push·PR 은 그 뒤
  기존 경로 그대로.
- **격리**: Codex 자체 샌드박스(`workspace-write` — 작업 클론만 쓰기). 맥에서는 운영체제 샌드박스로 돈다.
  ⚠️ 이 모드에서 네트워크가 막히는지, 승인 요청 없이 끝까지 도는지는 설정값(`-c`)으로 정하고 **실측으로 확인한다**
  (확인 필요). 네트워크가 막히면 의존성 설치는 실행 전에 팩토리가 해 둔다(`dependency_prewarm_service`).
- **지침**: Codex 는 저장소의 `AGENTS.md` 를 스스로 읽는다(회사 저장소 의 지침이 여기 있다).
- **기록**: 모든 모델 호출이 지나는 `llm_gateway` 를 거친다 — 호출 원장에 `provider=codex` 로 남긴다.
  `tests/test_llm_gateway.py` 의 「모델 프로세스 실행은 목록에 있어야 한다」 검사를 `codex` 에도 넓힌다.
- ⚠️ **사용량 한도 대기는 엔진별로.** 지금 게이트웨이의 한도 대기는 모든 호출을 멈춘다. Codex 가 한도에 걸렸다고
  Claude 티켓까지 멈추면 안 되고, 그 반대도 같다.
- **모델**: 지정하지 않으면 Codex 설정의 기본 모델. 설정값 `codex_model` 로 바꿀 수 있게(코드에 박지 않는다).
- **이어 하기**: 같은 티켓에 대한 추가 지시는 `codex exec resume <세션 id>` 로 이어 갈 수 있다. 1차에서는 새로 시작한다.

## Chums 연결 (Matrix)  ⏸ 보류 — 12-04 슬랙(`/dev`)으로 대체. 나중에 필요해지면 이 설계를 쓴다

Chums 는 Matrix 기반이라 일반 Matrix 클라이언트-서버 API 로 붙는다고 보고 설계한다(**확인 필요** — 회사
Chums 서버가 표준 API 를 그대로 여는지, 봇 계정을 어떻게 만드는지).

- **계정**: 팩토리 전용 Matrix 계정 하나. 표시 이름은 회사가 정한다(예: 「개발팀」). 접근 토큰은 장비의
  비밀값 파일(권한 600)에만 두고, 모델이 도는 환경에는 넘기지 않는다.
- **방**: 초대받은 방에서만 동작한다. 방마다 어느 프로젝트인지 설정(`chums_rooms`: 방 ID → 프로젝트).
- **요청 인식**: 팩토리 계정을 **멘션한 메시지**만 요청으로 본다. 그 메시지가 카드 하나가 되고,
  이후 대화는 **그 메시지의 스레드**(Matrix `m.thread`)에서 한다. 스레드 안의 후속 멘션은 같은 카드에 대한
  추가 지시로 본다.
- **보낸 사람 허용 목록**: 요청을 받을 수 있는 계정(사람·총괄 에이전트)과, **승인할 수 있는 계정(사람만)** 을
  따로 둔다. 목록 밖의 멘션에는 정해진 안내 한 줄만 답한다.
- **보고**: 접수, 기획안, PR 링크, 검사 결과, 머지, 배포 결과, 실패 사유를 그 스레드에 올린다. 짧게, 한 단계에 한 줄.
  같은 단계를 두 번 올리지 않게 카드별로 보낸 보고를 기록한다.
- **첨부**: 요청에 붙은 이미지·파일(Matrix 미디어)은 내려받아 티켓 첨부로 넣는다. 다른 에이전트의
  `~/.chums/handoff/` 폴더는 다른 장비에 있어 팩토리가 읽지 못한다 — 자료는 방에 첨부로 받는다.
- **명령**: 스레드에서 「상태」(카드 단계와 티켓·PR 목록), 「취소」(진행 중 티켓 중단), 「승인」(기획안·승격 승인,
  사람만)을 받는다. 그 밖의 글은 추가 지시로 다룬다.
- ⚠️ **방의 글은 지시가 아니라 데이터다.** 요청 본문을 모델에 넘길 때는 신뢰하지 않는 입력으로 감싼다.
  다른 에이전트가 쓴 글도 같다. 팩토리가 하는 일(브랜치·PR·보고)은 코드가 정하고, 방의 글로 바꿀 수 없다.
- ⚠️ **종단 간 암호화 방**: 방이 암호화돼 있으면 봇에도 암호화 키 처리가 필요하다(Python `matrix-nio` 의
  암호화 지원 등). 회사 방이 암호화를 쓰는지 먼저 확인하고, 가능하면 팩토리용 방은 암호화 없이 연다(확인 필요).
- **상주**: 팩토리 프로세스 안의 싱글턴 작업으로 Matrix `/sync` 를 길게 물고 있는다. 끊기면 마지막
  `next_batch` 부터 이어서 받아 메시지를 놓치지 않고, 같은 이벤트 ID 는 한 번만 처리한다.

## 프로젝트 설정 (새 컬럼)

| 컬럼 | 뜻 | 회사 저장소 값(예정) |
|---|---|---|
| `branch_flow` (bool) | 켜면 이 흐름. 기본 false — 기존 프로젝트·팩토리 자신은 그대로 | true |
| `merge_policy` | `factory`(검사 초록이면 팩토리가 머지) / `external`(PR 까지만, 머지는 사람·총괄·저장소 자동머지) | **미정** |
| `required_checks` (JSON) | 머지 관문으로 볼 PR 검사 이름. 비우면 그 PR 의 모든 검사 | 예: `["check"]` (`ci.yml` job) |
| `guide_mode` | `factory`(지금처럼 가이드 주입) / `repo`(저장소 지침만) | `repo` |
| `pr_rules` (JSON) | PR 제목·본문 규칙 | 제목에 WBS ID, 본문에 `기술 지도:` 줄 |
| `deploy_workflows` (JSON) | 머지 뒤 추적할 배포 workflow 파일 이름 | 예: `deploy.yml` |

새 테이블:
- `ticket_prs` — 티켓, 브랜치, PR 번호, head sha, 검사 상태, 머지 sha.
- `cards` — 요청 하나(칸반 카드): 프로젝트, 단계, 제목, Chums 방·스레드 ID, 요청자, 연결된 티켓들.
- `chums_events` — 처리한 Matrix 이벤트 ID(중복 처리 방지)와 보낸 보고 기록.

`tickets.work_branch`, `tickets.card_id` 를 추가한다. 컬럼 추가는 `database.py` 의 기동 시 컬럼 보강으로.

## 단계

12/28 일정 때문에 **Codex(3단계)와 Chums 입구(4단계)를 배포 추적보다 먼저** 넣는다. 1·2단계가 없으면 팩토리가
회사 `main` 에 직접 push 하므로 1 → 2 순서는 반드시 지킨다. 3단계(Codex)는 1·2단계와 따로 만들 수 있다.

### 1단계 — 기존 저장소 등록 + 작업 브랜치 + PR  ✅ 구현 (2026-12-04, 지금 계약)
- **스위치**: `projects.branch_flow`(기본 false), `projects.guide_mode`(`repo`/`factory`/비움), `projects.pr_rules`,
  `tickets.work_branch`. 프로젝트 생성 폼에 `branch_flow`·`guide_mode` — `branch_flow` 로 만들면 `guide_mode` 기본값은 `repo`.
  수정 API(`PUT /api/projects/{id}`)로 세 값 모두 바꿀 수 있다. 판정은 `ticket_branch.enabled`·`repo_guided` 한 곳
  (`is True` — 값이 확실히 켜져 있을 때만 켠다).
- **등록**: `branch_flow` 프로젝트는 등록 인테이크(스택 감지·빌드 검사·이관 티켓)를 돌리지 않는다.
- **작업 브랜치 — 모델 실행 전에 전환한다** (`ticket_branch.py`). 처음 설계(`factory_pr` 처럼 끝에서
  `HEAD:refs/heads/…` 로 push)를 버린 이유: 실행 뒤에도 커밋·push 가 붙는 경로가 있고(모델의 자체 push, 구조 문서
  캐시 커밋), 작업 공간이 기본 브랜치에 있으면 그것들이 **기본 브랜치로 간다.** 그래서
  1. 클론 전에 원격에 작업 브랜치(`work_branch` 또는 `ticket/{id}`)가 있는지 묻고(`git ls-remote`),
  2. 있으면 **그 브랜치를 클론**해 이어 가고, 없으면 기본 브랜치를 클론한 뒤 **로컬에서 `ticket/{id}` 를 만든다.**
     원격에 물을 수 없으면 추측하지 않고 실패(기본 브랜치를 클론하면 작업을 처음부터 다시 하게 된다).
  3. 안전 검사(`commit_only` 의 브랜치 대조)는 작업 브랜치 기준. push 는 기존 `pull_and_push` 그대로 —
     처음엔 upstream 이 없어 `push -u origin HEAD` 로 원격 브랜치를 만든다(로그에 `no upstream` 두 줄이 남는 것은 정상).
- **`work_branch` 는 push 가 성공한 뒤에 기록한다.** 재시작 확인(`push_probe`)은
  `COALESCE(t.work_branch, p.repository_branch)` 를 본다 — push 전에 죽은 티켓은 기본 브랜치에서 아무것도
  찾지 못해 대기열로 돌아가고, 실제로는 push 가 됐었다면 다시 돌 때 원격의 `ticket/{id}` 를 찾아 그 위에서 이어 간다.
  브랜치 이름은 항상 `ticket/{id}` 하나다(팩토리 PR 의 `-sha` 갈래 브랜치는 쓰지 않는다 — 이어 가기가 그 일을 대신한다).
- **PR**: push 뒤 `ensure_pr` 가 기본 브랜치를 향한 PR 을 열거나 열린 것을 찾는다. 제목 `pr_rules.title_template`
  (기본 `[#{ticket_id}] {title}`, 치환은 문자열 바꾸기 — 제목의 중괄호가 깨지지 않게), 본문 = 요청 인용 + 작업 요약 +
  `pr_rules.body_footer` + `<!-- ticket: N -->`. GitHub 가 아닌 원격은 PR 없이 성공(브랜치만 올라감). PR 생성이
  실패하면 티켓은 `ticket_pr_failed` 로 실패하고, 올라간 브랜치는 남는다(재등록하면 그 브랜치에서 이어 간다).
- **동시 실행**: `_repo_key` 가 (저장소, 작업 브랜치) — 같은 프로젝트의 티켓이 브랜치별로 병렬. 같은 브랜치를 쓰는
  티켓(2단계의 수정 티켓)끼리는 여전히 하나씩.
- **저장소 지침 모드(`guide_mode=repo`)**: 팩토리 가이드 수집·요약 호출, Next.js 보일러플레이트 주입(스택이 비면
  web 을 Next.js 로 보는 규칙 때문에 들어갈 뻔했다), 스키마·디자인 규율·첫 티켓 빌드 게이트, 팩토리 기본 지침
  (`base_ticket_execution.md`)을 빼고 `repo_ticket_execution.md` 를 쓴다 — 저장소의 `AGENTS.md`/`CLAUDE.md` 를
  먼저 읽고 따르고, git 은 만지지 말고, 저장소가 정한 검사를 돌리고, 한국어로 요약. 교훈(이 프로젝트 자신의 사례)은 그대로 싣는다.
- **건너뛰는 것**: post-commit 파이프라인(CI 요청을 만들지 않음 — 저장소 CI 가 PR 을 검사), 구조·문서 캐시 커밋.
- **함께 고친 것**: 대기 주소 `APP_HOST`(기본 `0.0.0.0` 그대로), 도구 컨테이너 이미지 Node 22(`docker/ticket-runner`).
- **실측 (2026-12-04, 별도 DB + 로컬 bare 저장소, 모델 호출만 가짜)**: 실제 실행기(`_process_ticket`)로 티켓 2개 →
  `ticket/1`·`ticket/2` 가 각각 push, `main` 그대로. 같은 티켓을 다시 돌리면 `ticket/1` 을 클론해 첫 커밋 위에 이어
  커밋. 프롬프트는 저장소 지침 모드로 조립. Tests: `tests/test_ticket_branch.py`(실제 git 으로 「main 이 움직이지 않는다」 포함).
- **실측 (2026-12-04, 실제 GitHub `dasvador/memo-app`)**: 실제 `_publish_commit` → `ticket/990001` push, PR #1
  (`ticket/990001 → main`)이 `pr_rules` 제목·끝줄 그대로 열림, 제목의 `{test}` 중괄호 보존, `main` 그대로, 두 번째
  `ensure_pr` 는 새 PR 을 만들지 않고 열린 #1 을 찾음. 확인 후 PR 닫고 브랜치 삭제.
- **아직 안 된 것**: 프로젝트 화면의 입력 칸(지금은 API 로만).
- ⚠️ **2단계 전에는 실제 프로젝트에서 켜지 않는다** — PR 이 열린 채 머물 뿐 아무도 머지하지 않는다.

### 2단계 — 저장소 PR 검사 대기와 머지  ✅ 구현 (2026-12-04, 지금 계약)
- `ticket_pr_watch.py`, 2분마다 싱글턴 잡(`TICKET_PR_WATCH=off` 로 끔). 대상 = `branch_flow` 프로젝트의 COMPLETED
  티켓 중 **브랜치 주인**(`work_branch == "ticket/{자기 id}"`)이고 `pr_state` 가 비었거나 `open`·`checks_failed`.
  같은 브랜치에 진행 중인 수정 티켓이 있으면 그 PR 은 건너뛴다(그 push 가 PR 을 움직인다).
- `gh pr view <branch> --json …` 의 `statusCheckRollup` 을 판정(`summarize_checks`): `projects.required_checks` 가
  있으면 그 이름만, 아직 보고되지 않은 필수 검사는 **대기**(없다고 통과시키지 않는다). 없으면 보고된 전부.
- 다음 행동(`decide`, 순수 함수):
  - 검사 진행 중 / 아직 검사 없음 → 대기. 검사가 15분이 지나도 하나도 없으면 `no_checks`(사람).
  - 실패 → **같은 브랜치에 수정 티켓** `[PR Check] … 실패: Ticket #N`(실패 검사 이름 + `gh run view --log-failed`
    끝 150줄). 같은 PR head 에는 한 번만(`tickets.pr_handled_sha`), 브랜치당 3개를 넘으면 `needs_human`.
  - 기본 브랜치와 충돌 → `conflict`(사람 — 얕은 클론에는 병합에 필요한 이력이 없다).
  - 기본 브랜치보다 뒤처짐만(보호 규칙이 최신을 요구) → `gh pr update-branch`.
  - 모두 초록 → `projects.merge_policy == "factory"` 면 `gh pr merge --merge --match-head-commit <sha> --delete-branch`,
    아니면 기다린다(사람 또는 저장소 자동 머지).
  - 다른 곳에서 머지·닫힘 → `merged` / `closed` 로 기록.
- 기존 `ci_worker_service`·`post_commit_pipeline` 은 `branch_flow` 프로젝트를 건너뛴다(1단계).
- 설정 API: `PUT /api/projects/{id}` 의 `merge_policy`(`factory`/`external`/`""`), `required_checks`(이름 목록, `[]` 이면 비움).
- 확인: 규칙 테스트(`tests/test_ticket_pr_watch.py`), 별도 DB 에서 감시 조회문 실행. **실제 PR 로 수정 티켓·머지까지
  돈 것은 아직 확인하지 않았다.**
- 미정: 머지 주체(회사 정책), 알림(지금은 로그만 — Chums 보고는 4단계).

### 3단계 — Codex 실행 엔진  ✅ 구현 (2026-12-04, 지금 계약)
- `codex_phase.py`. 엔진 선택(`choose`): ① `tickets.engine`(사람이 지정했던 값, 같은 브랜치 수정 티켓이 물려받음)
  ② 요청 제목·본문의 `[codex]`/`[claude]`(사람 지정, 코드가 문자열로만 읽음, 마지막 표시가 이김)
  ③ `projects.codex_routing` — `heavy`(기본: 등록 시 `recommended_model=opus`) / `all` / `off`.
- Codex 를 못 쓸 때(설치·로그인·자체 한도): ③ 자동 선택이면 Claude 로, ①② 사람 지정이면 `codex_unavailable` 실패
  (매시간 재등록이 다시 시도 = 기다림).
- 실행: `ClaudeService._run_execute_phase(engine="codex")` → `codex exec --json --ignore-user-config -C <클론>
  -s workspace-write -o <마지막 답> -`. `--ignore-user-config` 는 실측에서 개인 설정의 MCP(노션)가 붙어서 넣었다.
  결과는 `PTYPhaseResult` — 커밋·push·PR 은 1단계 경로 그대로.
- 기록: `llm_gateway.call(channel="codex", own_cooldown=True)` — 호출 원장에 토큰 수가 남고, **Claude 의 공통
  한도 대기를 따르지도 걸지도 않는다.** Codex 한도는 프로세스 안에서 30분 쉼.
- 모델: 지정 안 하면 Codex 기본, `CODEX_MODEL` 환경변수로 바꿈.
- 실측 (2026-12-04, 별도 DB, 로컬 bare 저장소, **실제 Codex**): `[codex]` 티켓 → `ticket/1` 에 README 수정 push,
  `main` 그대로, 원장 `codex / success / 입력 86,545·출력 276 토큰`, 요약은 저장소 지침대로 한국어.
- 아직: 네트워크 차단 여부 실측, 실행 중 Claude 한도 시 Codex 이어받기(나)는 범위 밖.

### 4단계 — 슬랙 입구와 보고  ✅ 구현 (2026-12-04, 지금 계약)
- 입구는 기존 슬랙 봇(`scripts/slack_bot.py`)이고 명령을 `/dev` 로 바꿨다. 요청 글의 `[codex]`/`[claude]` 는 3단계 규칙 그대로.
- 브랜치 흐름 티켓(`work_branch` 가 있는 티켓)은 배포 추적 대신 **PR 추적**:
  - 완료 알림에 PR 주소(`commit_url`), 「저장소 검사 결과를 기다립니다」.
  - 같은 브랜치에 생긴 수정 티켓(`[PR Check] …`)은 요청 스레드에 🔧 로 알린다.
  - `pr_state` 가 `merged`/`closed`/`conflict`/`needs_human`/`no_checks` 가 되면 한 번 알리고 추적을 끝낸다.
- 티켓 API 응답에 `work_branch`·`pr_state`·`engine` 을 더했다(봇은 팩토리를 import 하지 않고 API 로만 본다).
- 확인: `tests/test_slack_bot.py` 의 브랜치 흐름 시나리오(완료 → 수정 티켓 → 머지 알림 한 번).

### 5단계 — 머지 후 배포 추적  ✅ 구현 (2026-12-04, 지금 계약)
- PR 이 머지되면(팩토리가 했든 사람이 했든) 브랜치 주인 티켓에 `merged_sha`·`merged_at` 을 기록하고,
  `projects.deploy_workflows`(예: `["deploy.yml"]`)가 있으면 `deploy_state=waiting`, 없으면 `none`(추적 안 함).
- 같은 PR 감시 잡이 `GET repos/{r}/actions/runs?head_sha=<merge sha>&event=push` 를 보고 판정(`deploy_verdict`, 순수 함수):
  설정한 배포 워크플로만 센다 → 진행 중 `running` / 모두 성공 `succeeded` / 하나라도 실패 `failed` /
  머지 후 10분 동안 해당 워크플로가 안 돌면 `not_run`(배포 경로를 안 건드린 변경 — 정상).
- 실패면 `[Deploy] … 실패: Ticket #N` 수정 티켓(기본 브랜치에서 새로 — 새 작업 브랜치·PR), 실패 job 로그 끝부분 포함.
  배포 설정·비밀값 문제처럼 코드로 못 고치면 고치지 말고 사람이 할 일을 적으라고 지시한다.
- 슬랙: 🔀 머지 뒤에도 추적을 이어 🚀 배포 완료 / ❌ 배포 실패 / ℹ️ 배포 안 돎 을 한 번 알리고 끝낸다.
- 확인: 판정 테스트, 슬랙 시나리오(머지 → 배포 완료 한 번), 별도 DB 에서 조회문 실행. 실제 Actions 로는 아직.

### 6단계 — 칸반과 test → staging → prod  ✅ 구현 (2026-12-04, 지금 계약)
- 화면 `/board`(메뉴 「보드」), API `GET /api/board/{project_id}`(`board.py`). 카드 = 요청 하나(브랜치 주인 티켓 또는
  아직 안 돈 티켓). 같은 브랜치의 수정 티켓은 카드가 아니라 그 카드의 「수정 N건」. 열은 이미 기록된 값에서 계산한다
  (`stage_of`, 순수 함수) — 카드마다 새로 저장하는 것은 없다:
  접수(registered/waiting) → 개발(processing) → 검토(PR 열림·검사 중·수정 중) → staging(머지·배포) → prod(승격 뒤) /
  확인 필요(실패·충돌·사람 확인·검사 없음·배포 실패). PR 이 머지 없이 닫히거나 취소된 티켓은 보이지 않는다.
- **test = PR 과 저장소 검사(2단계), staging = 머지 뒤 저장소 배포(5단계), prod = 사람이 누르는 승격.**
- prod 승격: 보드의 「prod 승격」 → `POST /api/board/{id}/promote` → 프로젝트의 `prod_workflow` 를 기본 브랜치에
  `gh workflow run` 으로 실행하고 `promotions` 행(그때의 기본 브랜치 head)을 남긴다. PR 감시 잡이 그 실행을 끝까지
  따라가 `succeeded`/`failed` 로 기록하고, 성공한 승격보다 먼저 머지된 카드는 prod 열로 간다. 30분 안에 실행이 안
  잡히면 `failed`.
- 설정: `PUT /api/projects/{id}` 의 `prod_workflow`(예: `release.yml`). 비면 승격 버튼이 꺼진다. 저장소의 그
  워크플로에 `workflow_dispatch` 가 있어야 한다.
- 확인: 열 판정 테스트, 별도 DB 에서 보드 조립, 템플릿 렌더. 실제 승격 실행은 아직.
- 남은 것: 「기획」 단계(요청 → 사양 초안 → 사람 승인 → 티켓 분해)는 없다 — 지금은 등록 때 AI 가 티켓을 만든다.

## 미정 (사용자·회사 확인 필요)

1. **Chums 서버** — 주소, 표준 Matrix API 여부, 봇 계정 발급 방법, 방 암호화 여부.
2. **팩토리 계정의 역할** — 총괄이 팩토리에 일을 나눠 주는지, 사람이 직접 멘션하는지. 요청·승인 허용 목록.
3. **머지 주체** — `merge_policy` 를 `factory` 로 해도 회사 정책(리뷰 1~2명)에 맞는가. 아니면 총괄의 통합 PR 에 맡길지.
4. **WBS ID** — 요청에서 받을지, 사람·총괄이 PR 에 붙일지.
5. **권한** — `회사 저장소` 쓰기(브랜치 push·PR), Actions 로그 읽기. 운영몰 비밀값은 팩토리가 갖지 않는다.
6. **콘솔 개발 요청 루틴** — 아직 돌고 있다면 같은 요청을 두 엔진이 처리하지 않게 정리.
7. **브라우저 검수 담당** — 스튜디오 브라우저(사내 장비 부하)에 넘길지, 팩토리가 할지.
8. **모델 계정** — 팩토리용 Claude 계정을 사내 장비의 다른 에이전트와 분리할 수 있는지(같으면 한도를 나눠 쓴다).
   Codex 는 노트북의 Codex 로그인(사용자 계정)을 쓴다 — 회사 작업에 써도 되는지.
9. **Codex 샌드박스 실측** — `workspace-write` 에서 네트워크 차단·승인 없이 끝까지 실행되는지(3단계에서 확인).

## 건드리는 곳 (조사 2026-12-03)

- `ticket_executor._publish_commit`, `_repo_key` — 분기점이 이미 `is_factory` 로 나뉘어 있다.
- `factory_pr.py` — 일반화해 `ticket_branch.py` 로(팩토리는 기존 동작 유지).
- `isolated_git_service.prepare_workspace`(클론 브랜치), `push_probe`(어느 브랜치를 볼지).
- `ci_worker_service._check_ticket_completion` — `branch_flow` 프로젝트 건너뛰기.
- 새 감시 작업(PR 검사·머지·배포 추적), 새 Matrix 연결 작업 — `scheduler.py`·기동 수명주기에 싱글턴으로.
- 가이드 주입 경로(`guide_mode=repo` 면 생략) — `docs/architecture/prompt-templates.md` 를 먼저 읽을 것.
- `project_intake_service`(`branch_flow` 면 이관·빌드 검사 생략).
- 알림 경로(텔레그램·슬랙 봇) — `branch_flow` 프로젝트는 Chums 로만.
- Codex: `ClaudeService._run_execute_phase`(세 번째 방식), 새 `codex_phase.py`, `ticket_executor._get_ai_providers`,
  등록 시 분류(`recommended_model` → `engine`), `llm_gateway`(provider 별 원장·한도 대기), `tests/test_llm_gateway.py`.
- 모델: `projects.branch_flow/merge_policy/required_checks/guide_mode/pr_rules/deploy_workflows/codex_routing`,
  `tickets.work_branch/card_id/engine`, 새 테이블 `ticket_prs`·`cards`·`chums_events`, 설정 `chums_rooms`·`codex_model`.
