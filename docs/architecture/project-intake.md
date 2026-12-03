# Project Registration Intake (등록 저장소 검사 → 0티켓 Next.js 배포)

> 이 문서는 `CLAUDE.md` 에서 분리됐다. 본문은 **한 글자도 바뀌지 않았다** —
> 옮긴 이유와 방법은 `scripts/split_claude_md.py` 에 있다.

**문제**: git에서 직접 등록한 프로젝트는 **티켓을 하나 만들기 전까지 배포가 되지 않았다**. 원인은 서버가 아니라 **대시보드 UI 게이트**였다 — 배포 버튼 노출 조건이 `p.status ∈ {개발완료, 개발실패}`인데, 그 status는 `admin.get_project_dashboard`가 **티켓 개수로만** 계산해서 티켓 0개면 `준비 중`이 되고 버튼 자체가 렌더되지 않았다(`POST /api/deploy/trigger`에는 티켓 관련 가드가 원래 없었다). 등록 시 도는 `_project_build_check`가 빌드 성공 시 dev 배포를 트리거하긴 했지만, clone 실패 / lockfile 없는 저장소에 `npm ci` / 120초 타임아웃이 **전부 조용한 return**이라 상태도 재시도 수단도 남지 않았다.

**해결**: 등록 시 도는 검사를 **인테이크 파이프라인**(`app/services/project_intake_service.py`)으로 재구성하고, 배포 게이트를 **서버 계산값**으로 옮겼다.

```
프로젝트 등록(수동) / POST /api/projects/{id}/intake
  └─ clone → detect_stack (stack_detector.py)
       ├─ nextjs → 배포 키 확보 → 의존성 설치 → npm run build
       │            ├─ 통과 → dev 자동 배포            intake_status=deployed  ← 0티켓 배포 게이트 open
       │            └─ 실패 → [Build Check] 티켓        intake_status=build_failed
       └─ 그 외  → [Migration] 이관 티켓 자동 생성        intake_status=needs_migration
                    → 기존 티켓 파이프라인이 이어받아 배포까지 감
                    → 이관 완료 후 스택 재감지                intake_status=migrated
```

- **스택 감지** (`stack_detector.detect_stack`): `package.json`에 `next` 의존성이 있으면 `nextjs`(결정적 신호 — Laravel/Rails도 프런트 자산용 package.json을 갖기 때문에 **백엔드 마커보다 먼저** 본다). 그 다음 composer/Gemfile/pom/go.mod/requirements → php/ruby/java/go/python. `project_type_utils.detect_project_type`(mobile/web 이분법)와 목적이 다르다.
- **배포 게이트** (`project_intake_service.deploy_gates`, 순수 함수 → 테스트 가능): 기본 규칙은 종전과 같고(`개발완료`/`개발실패`), **예외로 티켓 0개 + web + `intake_status=deployed`** 이면 dev/rc를 연다. **prod는 열지 않는다** — `is_verified`(브라우저 테스트 검수)를 계속 요구한다. 결과는 `can_deploy_dev/rc/prod`로 `/api/admin/project-dashboard`가 내려주고, `dashboard.html`은 더 이상 status 문자열을 파싱하지 않는다(조건이 늘어도 서버 한 곳만 고친다).
- **"빌드 통과 필수"의 실질적 의미**: 기준을 "next 확인 + 로컬 빌드 통과"로 잡았으므로 `build_failed`/`needs_migration`은 게이트를 열지 않는다. ⚠️ 실측: 템플릿 `jang2su-prototype@main`은 **tsconfig.json이 없어 `@/*` alias가 풀리지 않아 그대로는 빌드되지 않는다** → 템플릿 파생 프로젝트는 첫 티켓이 돌기 전까지 `build_failed`에 머문다. 즉 이 기능이 실제로 여는 건 **이미 빌드되는 외부 Next.js 저장소**다.
- **타임아웃/설치 명령**: `npm ci`는 lockfile이 없으면 반드시 실패하므로 lockfile 유무로 `npm ci`/`npm install`을 고르고, pnpm/yarn lock도 지원(`package_manager`). 타임아웃은 clone 120s / install 900s / build 900s (`INTAKE_CLONE_TIMEOUT`, `INTAKE_INSTALL_TIMEOUT`, `INTAKE_BUILD_TIMEOUT`).
- **티켓은 빌드 실패에만 만든다**: clone/설치 실패는 팩토리 환경 문제일 수 있어 AI에게 넘기지 않고 사유만 남긴다(`[Build Check]` 중복 생성은 기존 dedup 유지).
- **관측/재시도**: 모든 경로가 `Project.intake_status/intake_message/detected_stack/intake_time`을 남기고, 대시보드 dev 상세 카드에 배지 + 사유 + **재검사 버튼**으로 노출된다.
- Tests: `tests/test_stack_detector.py`, `tests/test_project_intake_service.py`(라우팅 + `deploy_gates`).

#### Next.js 이관 티켓 자동 생성 (`migration_ticket_service.py`)

Next.js가 아닌 저장소는 배포 경로가 없어 `needs_migration`으로 보류되던 것을, **이관 티켓을 만들어
기존 레일에 올린다**. 티켓이 생기면 그 다음은 평소와 같다(실행 → 커밋 → 빌드/테스트 → 배포).
배포 게이트도 티켓이 생겼으므로 0티켓 예외가 아니라 **기존 티켓 규칙으로 자연 전환**된다.

- **감지**는 `stack_detector.STACK_SPECS` 레지스트리 한 곳에서 파생된다 — 감지 마커, **이관 시 삭제할
  빌드 마커**, 프레임워크 판별 시그니처, 소스 확장자가 모두 여기 있다. ⚠️ `requirements.txt` 없이
  `app.py` 하나로 도는 소형 Flask 앱이 흔해서, **루트 `*.py`도 파이썬 신호로 인정**한다(그 전에는
  `unknown`으로 떨어졌다 — 실측: `WooDangTT/household-ledger`).
- **자동 생성 대상은 `AUTO_MIGRATE_STACKS`(현재 `python`/`java`/`php`)**. 각 스택은 **실제 저장소로 이관을 한 번 완주시켜 본 뒤에만** 열었다 — 보충 가이드를 미리 쓰면 추측이 되고, AI가 실제로 무엇을 틀리는지는 돌려봐야 안다. 실측: java(`book-loan-service`, Spring/JPA)는 문구 6/6 + 예외→상태코드 매핑 + JPA 엔티티→`ensureSchema` DDL(스네이크 변환·UNIQUE)이 유지됐고, php(`meeting-room-booking`, Laravel)는 **문구 17/17**(FormRequest 9 + Service 7 + 보간 1) + `scopeOverlapping`의 경계 맞닿음 허용 + `lockForUpdate`→`FOR UPDATE`가 유지됐다. **둘 다 보충 가이드 없이** 공통 지침만으로 통과했으므로, 스택별 가이드는 실패 사례가 나왔을 때 그 지점만 적는다. ruby/go는 검증용 저장소가 없어 아직 열지 않았다. java(Spring)/php(Laravel)/ruby(Rails)는
  감지·라벨·삭제목록이 이미 레지스트리에 있으므로 **스택 이름 추가 + 보충 가이드 md 작성**이면 켜진다.
  좁게 시작하는 이유는 비용 비대칭성이다 — 이관은 opus로 길게 돌고 Claude CLI rate limit은 티켓 실행·
  사양서·브라우저 테스트와 **공유**되므로, 라이브러리·CLI 같은 비웹 저장소에 잘못 걸리면 실제 작업
  용량을 잠식한다. 대상 밖 스택도 **수동 트리거**(`POST /api/projects/{id}/migration-ticket`, 대시보드
  버튼)로 언제든 만들 수 있어 기본값이 막힌 문이 되지는 않는다. 규모 가드(`MAX_SOURCE_FILES`)도 같은 취지.
- **가이드는 2단 구성**: `nextjs_migration_guide.md`(공통) + `nextjs_migration_{stack}.md`(선택).
  ⚠️ **Next.js 표준을 복제하지 않는다** — `lib/db.ts`/`ensureSchema()`/`/api/health`/`await initDb()`
  계약은 이미 `web_dev_guide.md`에 있고 web 프로젝트 티켓에 자동 주입되므로 참조만 한다(복제하면 갈라진다).
  스택별 가이드는 실효가 확인됐다: 파이썬 가이드의 "float 금액은 DECIMAL로" 지시가 산출물에 그대로 반영됐다.
- **구 스택 파일은 삭제한다**(아카이브 아님). 두 스택의 빌드 마커가 공존하면 Nixpacks가 provider를
  잘못 고를 위험이 있고, 이후 티켓의 AI·knip·`project_structure.md`가 죽은 코드를 읽는다. 이관은 별도
  브랜치에서 이뤄지므로 **원본 브랜치가 그대로 아카이브**다.
- **이관 완료 후 스택 재감지**(`refresh_stack_after_migration`): 티켓 완료 훅에서 `intake_status ==
  needs_migration`인 프로젝트만 clone+감지해 `nextjs`/`migrated`로 갱신한다. ⚠️ **설치·빌드·배포는
  하지 않는다** — 그 시점엔 post_commit_pipeline이 이미 배포했으므로 전체 인테이크를 돌리면 **같은
  커밋을 두 번 배포**한다. `migrated`는 `DEPLOYABLE_STATUSES`에 넣지 않는다(티켓이 이미 있으므로 0티켓
  예외 대상이 아니다).
- Tests: `tests/test_migration_ticket_service.py`, `tests/test_stack_detector.py`, `tests/test_project_intake_service.py`.

#### Coolify 배포 키 자동 등록

`coolify_service.DEPLOY_KEY_MAP`은 **repo 이름 → Coolify private key UUID 하드코딩**이라, 맵에 없는 저장소(= 직접 등록한 신규 프로젝트)는 기본 키로 fallback → Coolify가 SSH clone을 못 해 배포가 빌드 단계에서 실패했다. `app/services/deploy_key_service.py`가 저장소별로 ed25519 키페어를 만들어 **GitHub deploy key(read-only) → Coolify private key** 순서로 등록하고 매핑을 `deploy_keys` 테이블(`DeployKey` 모델)에 남긴다.

- **순서가 GitHub 먼저인 이유**: Coolify 등록이 실패하면 방금 만든 GitHub 키를 지워 롤백한다(반대 순서면 Coolify에 고아 키가 쌓인다). GitHub 권한이 없으면(403/404) Coolify는 아예 건드리지 않는다.
- **저장소당 새 키페어**: GitHub deploy key는 같은 공개키를 두 저장소에 등록할 수 없다.
- **fail-open**: 실패해도 예외를 던지지 않고 `(None, 사유)`를 돌려주며, 호출부(`cd_client._deploy_*_via_coolify`)는 기존 기본 키로 계속 진행한다. 사유는 인테이크 메시지에 실려 UI에 보인다.
- **전제**: 토큰이 대상 저장소에 **admin 권한**을 가져야 deploy key를 걸 수 있다(외부/타 조직 저장소는 불가 → 수동 등록 안내). 토큰은 `GITHUB_TOKEN` env 우선, 없으면 **`gh auth token` 폴백** — alpha는 env가 아니라 `gh auth git-credential` helper로 인증돼 있어서(그래서 private repo clone은 된다) env만 보면 그 환경에서 자동 등록이 항상 실패한다.
- **레거시 맵도 그냥 믿지 않는다**: `DEPLOY_KEY_MAP`은 손으로 관리되는 UUID라 Coolify에서 키가 지워지면 stale이 된다(실제로 `ai-rescue` 항목이 그랬다 — 대응 키가 Coolify에 없음). 맵 히트든 DB 히트든 **존재를 확인하고, 없으면 자동 발급으로 흘려보낸다**. 죽은 UUID로 앱을 만들면 "Private Key not found" 404로 배포가 죽는다. 단 **키 목록 조회 실패는 "존재한다"로 간주** — 조회 실패로 멀쩡한 키를 버리면 GitHub에 키가 중복 누적된다.
- Tests: `tests/test_deploy_key_service.py`.
