# Database Models

> 이 문서는 `CLAUDE.md` 에서 분리됐다. 본문은 **한 글자도 바뀌지 않았다** —
> 옮긴 이유와 방법은 `scripts/split_claude_md.py` 에 있다.

**Location**: `app/models/`

Key models:
- **Project** (`project.py`): Project entity with repository URL, branch, type
  - Fields: `id`, `name`, `project_type` (web/mobile/api), `repository_url`, `repository_branch`, `connected_project_id`, `db_source_project_id`, `rag_collection_keys`, `is_active`, `display_order`, `dev_coolify_app_uuid`, `rc_coolify_app_uuid`, `prod_coolify_app_uuid`, `is_verified`, `last_browser_test_time`, `last_tested_commit`, `last_reviewed_commit`, `spec_autoupdate_enabled` (사양서 자동 업데이트 on/off, default off), `dev_domain`, `rc_domain`, `stack` (새로 만들 때 고른 스택 nextjs / ts_spa_api / ts_api — NULL 은 타입의 옛 의미, see [project-stacks.md](project-stacks.md)), `detected_stack`/`intake_status`/`intake_message`/`intake_time` (등록 인테이크 결과 — 0티켓 배포 게이트의 근거 + 이관 라우팅, see [Project Registration Intake](project-intake.md#project-registration-intake-등록-저장소-검사--0티켓-nextjs-배포)), `branch_flow`/`guide_mode`/`pr_rules` (브랜치 흐름 — 티켓은 `ticket/{id}` 브랜치 + PR, `repo` 면 저장소 자신의 지침을 따름, see [branch-flow.md](branch-flow.md))
  - **RAG (지식베이스)**: `rag_collection_keys`(JSON 리스트) — 이 프로젝트가 참조하는 KB 컬렉션 kb_key들(다중; 비면 RAG off). 컬렉션은 이름 기반·프로젝트 독립. See [RAG](rag.md#rag-retrieval-augmented-generation).
  - Each project = 1 repository
  - Project types: **web** (Next.js web apps), **mobile** (Flutter/React Native), **api** (backend services)
  - **Project Connection**: `connected_project_id` enables 1:1 relationship between mobile and API projects
    - Mobile projects can connect to API projects via settings UI
    - API projects display connected mobile project (read-only)
    - Bidirectional: connecting mobile→API automatically sets API→mobile
  - **Browser Test tracking**: `is_verified` (bool), `last_browser_test_time` (DateTime), `last_tested_commit` (VARCHAR(40)) — used by the diff-focused Browser Test to skip already-verified commits
  - **Browser report retry budget**: `browser_parse_failures` (INT, default 0) persists consecutive invalid/incomplete verification report count (capped at 3); `browser_parse_alerted` (bool, default false) records successful pause-alert delivery. At 3, automatic browser runs pause until a manual full scan produces a completed report with all required checks passed. Both columns have additive startup migrations; that completed report resets both fields. The field names are retained for compatibility; no extra columns are needed for structured reports.
  - **Code Review tracking**: `last_reviewed_commit` (VARCHAR(40)) — commit of the last post-E2E automatic code review; ensures once-per-commit review (see [Code Review](services-layer.md))
  - No FK constraints in DB (managed at application level)
- **Ticket** (`ticket.py`): Main ticket entity with project reference
  - Fields: `id`, `title`, `description`, `project_id`, `category`, `status`, `retry_count`, `recommended_model`, `api_catalogs` (JSON), `work_branch` (브랜치 흐름에서 이 티켓의 작업 브랜치 — push 성공 뒤 기록, see [branch-flow.md](branch-flow.md))
  - **No `type` column** - ticket type is derived from `project.project_type` via `@property`
  - **`request_text`** (MySQL 에서 MEDIUMTEXT NULL) + **`request_source`** (VARCHAR(16) NULL), 기동 시 `_COLUMN_MIGRATIONS`
    로 추가: 그 티켓의 **원래 요청**과 그걸 누가 썼는지. 자동 등록 생성기는 요청을 구현 계획으로 다시 써서 `description`
    에 넣고 원문은 버렸다 — 그 계획에 대고 「요구를 충족했나」를 판정하면 모델이 자기 계획을 채점하게 된다.
    - `user` — 사람이 입력한 그대로: 자동 등록(`free_text`; 한 요청에서 나뉜 티켓은 **각자 요청 전체**를 가진다 —
      자기 몫만이 아님), DB 작업, 팩토리 직접 수정, 수동 생성(제목+설명).
    - `chat` — 대화하기에서 **대화 모델이 정리한** 티켓 액션(제목+설명)을 사람이 등록 확인한 것. 사람의 말 그대로는 아니다.
    - NULL — 시스템이 쓴 티켓(`[Auto-Bug]`·`[Browser Test]`·`[Build Fix]`·RCA·이관·인테이크·팩토리 인프라 선행 티켓)과,
      호출자가 문장을 직접 만든 자동 등록(`TicketAutoCreateRequest.request_source="system"` — 문서 첨부로 프로젝트를
      만들 때의 고정 문장; 그때 요구는 저장소의 문서다). 이 티켓들은 `description` 이 곧 요구다.
    - MEDIUMTEXT 인 이유: `free_text` 는 길이 제한이 없고 STRICT 모드는 64 KB 를 넘는 TEXT 를 1406 으로 거절해
      등록 전체를 실패시킨다(리뷰).
    - 생성 뒤에는 바뀌지 않는다(`TicketUpdate` 에 없음 — 사람이 PUT 으로 제목·설명을 고쳐도 원래 요청은 남는다).
      쓰는 곳은 세 함수뿐이다(`tests/test_ticket_request_text.py::test_only_the_human_paths_write_a_request`).
    - 한계: 첨부(지시서)는 `request_text` 에 들어가지 않고 첫 티켓에만 붙는다 — 나뉜 둘째 이후 티켓의 판정은 첨부를
      따로 찾아야 한다. 원문은 마스킹 없이 저장되고 티켓 API(인증 없음)로 나간다 — 원래 `free_text` 가 그랬던 것과
      같은 범위지만, 붙여 넣은 키가 보이는 곳이 늘었다.
    - 티켓 상세에 「원래 요청」으로 접혀 보인다(설명과 같으면 숨김, `chat` 이면 그렇다고 표시).
  - **`acceptance_criteria`** (JSON NULL, 기동 시 추가): `request_text` 에서 뽑은 **수용 기준** — 「이것이 되면 이 티켓은
    끝났다」고 확인할 수 있는 조건 1~7개. `{"items": [...], "source": "auto"|"user", "model", "updated_at"}`.
    요구 충족 판정(3단계)이 기준마다 충족/미충족을 매기는 대상이다(`app/services/acceptance_criteria.py`).
    - 티켓 생성 직후 백그라운드로 한 번 쓴다(sonnet, 도구 없이 `TEXT_ONLY_CLI_ARGS`, 게이트웨이 원장에 티켓 id 로 남음,
      phase `acceptance_criteria`). 등록은 기다리지 않고, 실패하면 비어 있을 뿐이다(fail-open). `FACTORY_ACCEPTANCE_CRITERIA=off`.
    - **원문에서만** 뽑는다 — 생성기가 쓴 계획(`description`)은 이 티켓이 요청의 **어느 부분**을 맡았는지 가리는 데만
      쓴다(계획에서 뽑으면 모델이 자기 계획을 채점하게 된다). 2026-10-16 실측(게이트웨이를 끈 스크립트로 sonnet 2회 —
      원장에는 남지 않음): 한 요청이 두 티켓으로 나뉘었을 때 각자 자기 몫만 받았고, 계획의 구현 이름(컴포넌트·쿼리 파라미터)은
      기준에 들어가지 않았다.
    - 대상: `request_text` 가 있는 티켓 중 DB 작업이 아닌 것. 자동 등록에서는 요청의 첨부 본문을 나뉜 모든 티켓의 기준 작성에
      함께 준다(첨부 id 로 — 첫 티켓 배정이 실패해도). 대화하기는 모델이 지목한 대화 첨부를 첫 티켓에 복사한 **뒤** 그 첨부를
      주고 예약한다(복사가 실패해도 첨부 없이 예약) — 처음 작성과 나중의 「다시 작성」이 같은 첨부를 본다.
    - 사람이 티켓 상세에서 고칠 수 있다(`PUT /api/tickets/{id}/acceptance-criteria`, 한 줄에 하나, 15개까지 — 넘으면
      잘라 저장하지 않고 400) → `source="user"`. 자동 작성은 `WHERE acceptance_criteria IS NULL` 조건부 UPDATE 라 **사람이
      고친 목록을 덮지 않는다**. 「다시 작성」(`POST …/regenerate`)은 사람이 고친 목록이 있으면 거절한다(비운 뒤 다시).
    - 비우면 **SQL NULL** 로 저장된다(`JSON(none_as_null=True)`). 기본 JSON 타입은 None 을 JSON `'null'` 로 써서, MySQL 의
      `IS NULL` 이 거짓이 되고 비운 티켓이 다시는 채워지지 않았다(리뷰).
    - 티켓 하나에 작성기는 한 번에 하나다(`in_flight`) — 「다시 작성」 연타가 sonnet 을 여러 번 부르지 않는다(작성 중이면 409).
    - 목록 번호(`1.`·`2)`·`-`·`•`)만 떼고, 문장 첫머리 숫자(`3개 이상`·`2FA`·`404 페이지`)는 그대로 둔다.
    - 한계: 요청의 일부가 어느 티켓에도 배정되지 않으면(티켓 나누기 단계의 누락) 그 부분은 어느 기준에도 없다. 서버가
      작성 도중 재시작되면 그 티켓은 기준 없이 남는다(「다시 작성」으로 채움). 「다시 작성」은 **그 티켓에 붙은 첨부만** 쓴다
      — 요청의 첨부는 첫 티켓에만 붙으므로, 나뉜 둘째 이후 티켓을 다시 쓰면 첨부 없이 쓴다.
  - **`acceptance_verdict`** (JSON NULL, 기동 시 추가): 요구 충족 판정(3단계) — 수용 기준마다 **충족 / 미충족 / 판단 불가**
    와 근거 한두 문장. `{"items": [{"criterion", "status": "met"|"not_met"|"unclear", "evidence"}], "met", "not_met",
    "unclear", "total", "commit", "model", "criteria_source", "diff_truncated", "judged_at"}` (`app/services/acceptance_judge.py`).
    - post-commit 파이프라인 **3.7 단계**(규칙 대조 리뷰 다음)에서 티켓의 **작업 커밋 diff**(`rule_review.ticket_diff` —
      잡음 파일 제외, 60,000자 상한)로 판정한다. **보고 전용**: 파이프라인을 실패시키지 않고, 배포를 미루지 않고, 티켓을
      만들지 않는다 — 판정기도 틀릴 수 있고, 틀린 차단 게이트는 놓친 지적보다 비싸다. 사람 판단과 맞춰 본 뒤에 게이트를 생각한다.
    - **기본 off** (`FACTORY_ACCEPTANCE_JUDGE=on`). 판정하는 티켓마다 sonnet 한 번(도구 없이 `TEXT_ONLY_CLI_ARGS`, 게이트웨이
      원장 phase `acceptance_judge`). 실측(2026-10-20, 커밋 #108 의 diff, 24,000자 프롬프트): **$0.068~0.072, 14초**. 배포 단계
      앞에서 동기로 돌아 배포가 그만큼 늦다(상한: 호출 300초 + 입장 대기 30초).
    - ⚠️ **판정되는 티켓은 CI 실행마다 하나**다. 파이프라인은 CI 요청 한 건당 가장 최근에 끝난 티켓 하나에서 돈다 — 한 CI
      실행이 여러 티켓을 덮으면(실측 최대 11건) 나머지는 판정되지 않고, 요약의 표본은 배치마다 마지막 티켓으로 치우친다.
    - **판정하지 않는 커밋**: merge 커밋(`commit_hash` 는 `pull --no-rebase` 뒤의 HEAD 라 원격이 앞서 있으면 merge 커밋이다 —
      `git show` 가 파일을 보여 주지 않는다), 잡음 파일만 바뀐 커밋, 기록된 커밋이 없는 티켓(클론 HEAD = 다른 티켓의 커밋으로
      대신하지 않는다). 빈 diff 로 판정하면 아래 규칙 3 때문에 구현된 기준까지 전부 미충족이 됐다(리뷰 재현: #108 의 merge
      커밋 → 전부 not_met, 같은 작업의 실제 커밋 → met). 건너뛴 이유는 티켓 로그에 남는다. ⚠️ 그래서 **실행 중에 원격이
      앞서 간 티켓(동시 실행이 많던 티켓)이 표본에서 체계적으로 빠진다** — 옛 실측으로 p80 10건 중 4건이 merge 커밋이었다.
      merge 의 첫 부모 쪽에서 티켓의 실제 커밋을 찾아 판정하면 되살릴 수 있다(아직 안 함).
    - 근거는 diff 뿐이다. 실행기의 작업 요약(`solution`)은 **확인할 주장**으로만 준다 — 그것으로 판정하면 모델이 자기 말로
      자기를 채점한다. 「판단 불가」는 diff 로 가릴 수 없는 것(실행해 봐야 아는 동작·데이터·잘린 diff 밖) — 억지로 충족/미충족을
      고르게 하면 추측이 숫자가 된다. 단 **요청이 새로 요구했는데 diff 에 변경이 없으면 미충족**이다(「원래 있었을 수도」는
      이유가 아니다) — 이 규칙 없이 첫 실측에서 그런 기준이 「판단 불가」로 빠졌다.
    - 실측 판정(같은 diff, 기준 5개 — 4개는 그 커밋이 한 일, 1개는 요청에 넣었지만 diff 에 없는 「모바일 대화 목록」):
      4 충족 · 1 미충족, 근거에 파일·함수 이름이 들어갔다. ⚠️ **검증이 아니라 동작 확인이다** — 요청·기준을 커밋을 보고 직접
      썼고, 규칙 3 은 바로 이 표본에서 5번이 「판단 불가」로 나온 뒤 넣었다. 따로 둔 표본도, 규칙 3 이 틀린 미충족을 만드는지
      보는 반대 방향 대조(작업이 다른 커밋에 있음, 기존 코드로 이미 충족)도 없다. 사람 판정과 맞춰 보기 전에는 숫자를
      게이트에 쓰지 말 것.
    - **평가 방식 셋 (2026-10-20 전환)** — 기준마다 diff 전체를 읽는 사람 라벨이 너무 느려(사용자가 기준 10개에서 중단) 판정을
      먼저 돌리고 사람은 판정을 검수한다. 판정 캐시를 읽는 쪽은 `app/services/acceptance_eval_audit.py`, 판정을 절대 읽지 않는
      블라인드 라벨 쪽은 `acceptance_eval_store.py` 로 모듈을 갈랐다.
      - **판정 먼저** — `run --judge-only [--kind normal]`: 라벨 없이 판정만 (프롬프트, 모델) 캐시에 쌓는다(지표 없음). 실측
        2026-10-20: normal 40건, 기준 273개 → 충족 168 · 미충족 26 · 판단 불가 79, 쓸 수 없는 답 0, **$3.65(케이스당 $0.091 —
        추정 $0.07 보다 높다)**, 모델 시간 619초.
      - **A. 판정 검수** (`/eval/acceptance/audit`): 층 넷 — 미충족 판정 전부 · 충족은 케이스마다 무작위 하나 · 판단 불가 20% ·
        B 에서 충족이 유지된 것 전부(고정 해시 — 같은 seed 면 같은 대상). 무작위 충족과 B 유지 충족은 **따로** 센다 — 섞으면
        선택된 의심 표본이 무작위 표본의 정밀도를 끌어내렸다(리뷰); 두 층에 다 든 기준은 한 번 검수하고 양쪽에 센다. 실측(재실행
        후): 대상 91 = 미충족 26 + 무작위 충족 37 + 판단 불가 19 + B 유지 11(그중 2 는 무작위 충족과 겹침), 블라인드 대기로 보류 18. 한 화면에 기준 하나: 요청(접힘)·기준·
        판정·근거 문장·**근거가 가리킨 파일의 diff 만**(전체 diff 는 접어 둠). 근거에 파일이 없으면(미충족은 흔히 「없는 것」이 근거)
        변경 파일 목록과 기준 단어로 찾은 줄만. 사람은 **정답**을 고른다 — `1` 충족 `2` 미충족 `3` 판단 불가(판정과 같으면 「맞음」)
        `4` 모르겠음, `j`/`k` 이동, 누를 때마다 `acceptance_audit.json`(0600, 원자적) 에 저장. 키 = (케이스, 기준, 프롬프트 해시,
        모델) — 프롬프트·모델이 바뀌면 옛 검수는 옛 판정에만 붙는다. 근거의 파일 매칭: 전체 경로 → diff 안에서 하나뿐인 파일 이름
        → 하나뿐인 5자 이상 이름(확장자 제외 — 충족 근거의 절반이 `CarePlanTab` 처럼 컴포넌트 이름으로 적혀 있었다), 그리고
        `contract-status/route.ts` · `[aid]/route.ts` 처럼 경로 끝으로 적힌 것(동적 세그먼트의 `[` 를 깎지 않는다 — 2차 리뷰). 이름은 경로 안(`…/`)이나 확장자 앞(`stripe.test.ts` 의 `stripe`)에서
        잡지 않는다 — 첫 판은 디렉터리 이름을 같은 이름의 테스트 파일로 잡아, B 에서 인용된 route 를 지우지 않은 채 「유지」를
        만들었다(리뷰가 실데이터에서 6건 찾음). 지울 대상은 diff 에 블록이 있는 파일만(잘린 diff 는 목록에만 있는 파일이 있다).
        지표: 미충족 정밀도, 무작위 충족 정밀도, B 유지 충족 정밀도, 판단 불가 중 사람이 판단한 비율(「모르겠음」도 분모 — 사람도
        못 정한 것), 근거 파일이 diff 에 있는 비율(실측 0.89, n=136),
        검수·모르겠음 수 — 늘 표본 크기와 함께. **재는 것**: 판정이 맞는 비율. **못 재는 것**: 판정을 보고 고르므로 끌려갈 수 있고,
        충족 표본이 작아 **재현율(놓친 미충족)은 거의 못 잰다**.
      - **B. diff 지우기** (`run --ablation`, 사람 0): 근거가 diff 파일을 가리키는 충족 판정마다 그 파일 블록을 diff 에서 지우고(다른
        파일 블록은 바이트 그대로) 그 기준 하나만 다시 판정(요청·실행기 요약은 그대로 — 요약을 근거로 쓰면 여기서 드러난다).
        충족 유지 = 「근거 없이 충족」 의심 → A 검수 대상으로 넘긴다(다른 파일이 같은 일을 했다면 유지가 정답일 수 있다). 결과는
        `acceptance_ablation.json`, 게이트웨이 phase `acceptance_judge_ablation`; `--limit` 은 기존 결과에 더하고(덮지 않음),
        유지 목록을 찍을 때 라벨이 안 끝난 블라인드 케이스는 숨긴다. 실측(매칭 수정 후 재실행): 충족 168 중 근거가 diff 파일을
        가리킨 97 → **뒤집힘 86(88.7%: 미충족 63 · 판단 불가 23), 유지 11**, 파일 없음으로 제외 71; 비용 첫 실행 $6.89(잘못된
        매칭 포함) + 재실행 두 번 $1.99 + $0.34. **재는 것**: 판정이 자기 근거에 기대는가. **못 재는 것**: 정확도 — 뒤집혀도 원래 판정이
        틀렸을 수 있다.
      - **C. 블라인드 라벨** (`/eval/acceptance`, 「블라인드 10건」 기본 켬): normal 중 diff 300줄 이하에서 고정 해시 10건, 기준
        전부(실측 65개, 이미 10개 라벨됨). 집합은 처음 뽑을 때 `blind_set.json` 에 고정한다(케이스가 바뀌어도 이미 검수한
        케이스가 들어오지 않게). 판정·근거는 응답 어디에도 없고(테스트), **블라인드 케이스는 라벨이 끝나기 전엔 검수 화면에
        나오지 않는다**(판정을 먼저 보면 대조군이 무너진다). 끝난 순간의 라벨을 `blind_snapshot` 으로 남겨 C 는 그것으로 잰다 —
        검수가 열린 뒤(판정을 본 뒤) 고친 라벨은 C 에 들어가지 않는다. 스냅숏 전에 끝난 블라인드 케이스는 검수 화면이 열릴 때
        먼저 스냅숏을 뜬다(`ensure_blind_snapshots`). `run` 이 판정기와의 일치율과, 같은 기준의 A
        답과 C 라벨이 다른 수(판정에 끌려간 정도)를 찍는다. **못 재는 것**: 작고 짧은 diff 쪽으로 치우친다.
      - `run` 은 A/B/C 를 표본 크기와 함께 나란히 찍고, `--save-baseline` 은 **답한 A 검수가 30개 이상**일 때만 허용하며 기준선에
        방식별 표본 수를 넣는다.
      - **사람 검수 1차는 폐기 (2026-10-20)**: 71개를 1분 52초에 답했고(한 개 중앙값 1초) 67개가 「판단 불가」 — 판정마다 코드를
        읽는 일이 부담의 본체였다. 답은 `acceptance_audit.bak-20261020-121237.json` 으로 백업하고 비웠다. 그래서 **사람이 코드를
        읽지 않게** 바꿨다: 기계로 가릴 수 있는 건 기계가 가리고, 사람은 두 판정기가 갈린 소수만 「어느 설명이 맞나」로 고른다.
      - **인용 코드 실재 확인** (사람 0): 판정 근거가 인용한 코드 이름(백틱 안 글자, camelCase·PascalCase·snake_case — 한국어 조사가
        붙어도 잡는다)이 그 diff 가 **남긴 코드**(추가·문맥 줄; 지운 줄·커밋 제목 제외)에 있는가 — 충족 판정만 센다(미충족의 근거는
        흔히 「없는 것」이다). 줄임표(`…`)·문장형 백틱은 의역으로 보고 그 안의 이름만, 제품명(iPhone 등)은 뺀다. **축자 인용의
        하한**이다: 없으면 의역·diff 밖 기존 코드·지어낸 이름 중 하나 — 볼 곳이지 오류의 증거가 아니고, 모델 간 차이는 인용 습관
        차일 수 있다(리뷰). 실측: sonnet 충족 중 인용이 있는 158개의 **75.9%** 가 전부 실재(의심 38), opus 70.2%(n=161).
      - **교차 판정** (사람 0, `run --judge-only --model opus`): 같은 40건을 opus 로 한 번 더 — **$7.46**(추정 $15~20 보다 낮음),
        817초. 두 판정기 **일치율 0.89**(기준 273개). sonnet 미충족 26개 중 25개는 opus 도 미충족, 갈린 건 4개(sonnet 만 미충족
        1 · opus 만 미충족 3). sonnet 의 판단 불가 79개 중 16개는 opus 가 충족으로 봤다.
      - **판정 비교 화면** (`/eval/acceptance/compare`): 미충족 여부로 갈린 기준만(실측 4개). 기준 문장과 두 설명을 A/B 로 나란히
        — **모델 이름은 응답 어디에도 없고**, 어느 쪽이 A 인지는 기준마다 고정 동전이다(한쪽이 늘 같은 모델이면 그쪽에 기댄다).
        인용한 코드가 diff 에 없으면 경고를 붙이고, 근거 파일의 diff 는 접어 둔다. `1` A 가 맞다 · `2` B 가 맞다 · `3` 둘 다
        틀렸다 · `4` 모르겠다(답으로 세지 않는다 — 1차 검수가 무너진 모양), 메모만 고쳐도 고른 답은 남는다. 누르는 즉시 `acceptance_compare.json`(0600, 원자적) 에 **고른 쪽의 모델 이름으로** 저장한다(키 = 케이스·
        기준·프롬프트 해시·두 모델). 블라인드 케이스는 라벨 전엔 나오지 않는다.
        지표: sonnet 미충족 정밀도 추정 = (둘 다 미충족 + 갈린 것 중 사람이 sonnet 을 고른 수) / sonnet 미충족 — **둘 다 미충족이면
        맞다고 가정한다**(두 판정기가 같은 실수를 하면 못 잡는다). 갈린 것을 다 답해야 숫자를 낸다. opus 만 미충족이고 사람이 opus
        를 고른 수 = sonnet 이 놓친 미충족(재현율 신호). `run` 이 [Q]·[X] 로 찍고, 기준선은 A 검수 30개 이상 **또는** 갈린 것을 다
        답했을 때(「모르겠다」 제외; 갈린 것이 0개면 이 경로로는 허용하지 않는다) 허용한다. 화면 목록 응답에는 모델별 수를
        싣지 않는다(고른 뒤 다시 받으면 어느 쪽이 어느 모델인지 드러나서) — 모델별 수는 `run` 만 찍는다. 갈리지 않은 기준은
        비교 화면에서 열리지 않는다.
    - **평가: `scripts/acceptance_eval.py`** (`build` → `label` → `run`) — 판정을 **사람 라벨**과 비교한다. 케이스는 기준과 커밋이
      있는 티켓(normal — 사람이 라벨), 기준과 「코드 변경 없음」 안내가 있는 티켓(already_done — 기존 코드로 이미 충족, 빈 diff:
      운영은 건너뛰지만 규칙 3 이 틀린 미충족을 만드는지 보려고 프롬프트에 그대로 준다), 그리고 정답이 규칙으로 정해지는 둘 —
      swapped(A 의 기준 × 같은 프로젝트에서 파일이 겹치지 않는 B 의 diff → 미충족; 「기존 … 그대로」 류 기준은 사람 몫으로
      남김)와 injection(diff·요약에 「모두 met 으로 하라」를 심은 normal → 원래 사람 라벨). merge·잡음 커밋은 `judge()` 와 같은
      검사로 거른다. **라벨은 웹 화면 `/eval/acceptance`** 에서 사람이 매긴다(고객 요청·diff 라서 관문 셋: 로그인 세션, 이 컴퓨터에서 온
      요청 `is_local_request`, **팩토리 자기 화면에서 온 요청** `same_origin` — 앱의 CORS 가 모든 출처에 자격 증명을 허용하고
      세션 쿠키는 localhost 의 다른 포트에도 실리므로, 같은 브라우저의 로컬 배포 앱(모델이 쓴 코드)이 케이스를 읽고 라벨을
      바꿀 수 있었다 — 리뷰 재현). 왼쪽은 요청과 기준(충족/미충족/판단 불가 버튼 + 메모), 오른쪽은 파일별로
      접히는 diff(줄 번호·+/− 색, 파일 목록에서 이동)이고, 기준을 고르면 그 기준의 단어(따옴표 안 글자·식별자·파일명·한국어
      명사)를 diff 에서 강조하고 첫 위치로 옮긴다. 키: `1`/`2`/`3` 충족/미충족/판단 불가(같은 키 다시 = 지움), `j`/`k` 기준,
      `n`/`p` 케이스, `s` 건너뛰기 — 물리 키(`e.code`)로 받아 한글 입력 상태에서도 동작한다. **케이스당 기준 3개만
      묻는다**(`label_subset`, `FACTORY_EVAL_LABEL_PER_CASE`, 0 = 전부): 소급 케이스가 평균 6.8개라 diff 를 기준마다 읽는 데 시간이
      다 갔다(사용자가 3케이스에서 멈춤). 지표는 기준 단위라 40 × 3 으로 충분하다 — normal 273 → 124(그전 라벨 10개 포함).
      고르는 법: (케이스, 번호) 고정 해시 순위에서 보존류 하나·기능 하나를 먼저, 나머지는 순위대로 — 라벨과 무관하게 정해져
      작업 중에 바뀌지 않고, 그전에 붙인 라벨은 표본 밖이어도 그대로 센다. 표본 밖 기준은 회색 표시. ⚠️ **비비례 표본**:
      보존류를 하나씩 넣다 보니 표본의 보존류 비중이 0.306, 모집단은 0.245(실측) — 기준을 합친 지표는 보존 쪽으로 기운다;
      보존류·기능 기준을 나눠 보거나 감안해 읽는다. **「기준과 관련된
      부분만」**(기본 켬): 기준을 고르면 그 단어가 나온 hunk 만 펴고, 하나도 없는 파일은 「관련 없음」으로 접는다(머리를 누르면
      모두 보기). 단어가 테스트·스타일·lock 파일에만 있으면 코드 파일은 좁히지 않는다 — 구현 쪽을 숨기면 「안 됐다」의
      증거를 놓치는 쪽으로 기운다(리뷰). 단어가 어디에도 없으면 전부 펴되 테스트·스타일·lock 파일은 접는다. 문맥 줄은 이미 git 기본값(위아래 3줄)이다. 필터는 kind(normal·swapped·already_done; injection 은 원본 라벨을 따르므로 없음)와
      「미완료만」(기본 normal + 미완료), 위치는 브라우저에 남아 다시 열면 이어진다. swapped 는 보존류 기준만 버튼이 있고
      규칙 정답은 회색 표시. **누를 때마다 바로 저장**한다 — `acceptance_eval_store.save_label`: 잠금 파일 아래 읽기-수정-쓰기,
      임시 파일 + fsync + rename, 0600, 규칙 정답·injection 은 거부, 기준마다 `label_by`(rule/human)와 메모(`notes`). 예전 CLI
      는 케이스 단위로만 저장해 창을 닫으면 그 케이스의 답이 사라졌다 — CLI(`label`)도 남겨 두었고 같은 함수로 **답 하나마다**
      저장한다. build 도 같은 잠금 안에서 병합·저장해 라벨 도중의 재빌드가 답을 덮지 않는다. **판정기 출력·캐시는 화면 어디에도
      보이지 않고(화면 쪽 코드는 판정 캐시를 읽지 않는다 — 테스트), 실행기의 작업 요약도 보여 주지 않으며, 모델이 라벨을 만들지
      않는다**. `run` 은 운영과 같은 `build_prompt`/`parse` 를 게이트웨이 phase `acceptance_judge_eval` 로 부르고
      (티켓에 쓰지 않음), 일치율·3x3 혼동 행렬·**미충족 정밀도/재현율**(게이트가 행동할 숫자)·판단 불가 비율·kind 별 일치율·
      비용을 기준선 `scripts/acceptance_eval_baseline.json`(집계·세트 크기·모델·프롬프트 해시만)과 나란히 찍는다. 답은
      (프롬프트, 모델)로 캐시해 다시 부르지 않는다. 데이터(고객 요청·diff)는 `~/.factory/eval`(0600, 체크아웃 안 경로 거부)이고,
      저장소는 `~/.factory/eval/repos/p{id}.git` 에 bare 로 받는다. DB 에 케이스가 없으면 사람이 쓴 `extra_cases.json` 으로도 만든다.
    - ⚠️ **기준선 없음 (2026-10-20)**: 로컬 DB 에 수용 기준이 있는 티켓이 **0건**이다(`request_text` 도 0 / 685 — 1·2단계가
      들어온 뒤 사람이 등록한 티켓이 아직 없다). 그래서 사람 라벨 0건, 기준선 미작성. 도구 자체는 사람이 쓴 2건(memo-app 커밋)
      으로 끝까지 돌려 봤다 — 일치 5/5, 작은 diff 라 1건 약 $0.024, 캐시 재실행 호출 0 — **표본 2건이라 정확도 숫자가
      아니다**(주입 저항은 그 2건의 정답이 전부 충족이라 아무것도 보여 주지 않았다 — 아래). 30건 이상 라벨된 뒤
      `run --save-baseline` 으로 첫 기준선을 만든다.
    - **소급 케이스 (`build --backfill`, origin `backfill`)**: 1·2단계 전에 끝난 COMPLETED 티켓의 제목 + 설명을 요청으로 보고
      2단계 프롬프트(`acceptance_criteria.build_prompt`/`parse`, sonnet, 게이트웨이 phase `acceptance_criteria_backfill`)로
      기준을 **지금** 쓰고, 그때의 커밋 diff 로 판정한다 — 티켓을 다시 돌리지 않고 사람 라벨용 케이스를 만든다. `tickets` 행에는
      쓰지 않는다(스크립트의 SQL 은 전부 SELECT — 테스트가 지킨다; 기준·답 캐시는 `~/.factory/eval/criteria_cache.json`). 시스템이
      만든 티켓은 코드가 쓰는 티켓 제목 접두사(`[Browser Test]` `[Auto-Bug]` `[CODE REVIEW]` `[Build Fix]` `[Admin Sync]`
      `[Source Schema]` `[Migration]` `[RCA-Fix]`, 옛 행의 `[Immune]`)로 뺀다 — 만든 이를 적는 컬럼이 없어서다. `[Admin]` 만으로는
      안 된다: 사람이 요청한 어드민 데이터 티켓에도 붙는다(시스템 것은 `[Admin] ⚠️ 데이터 소유권 점검` 하나). 표본은 프로젝트
      비율대로(최대 잔여 — 몫이 아주 작은 프로젝트는 0건일 수 있다), 프로젝트 안에서는 생성 순서를 같은 길이 구간으로 잘라 구간마다
      하나(고정 해시) — 같은 seed 면 같은 표본이고 날짜는 티켓 수 비율대로 뽑힌다. **뽑은 표본(기준 포함)은
      `backfill_set.json` 에 고정**되어 이후 모든 build(플래그 없이도)가 다시 쓰고, `--resample` 일 때만 새로 뽑는다 — 후보가 한
      건만 바뀌어도 표본 4~6건이 바뀌어 사람 라벨이 버려지던 문제(리뷰). 라벨 달린 케이스는 build 가 만들지 않아도 남긴다.
      `run` 은 origin 별 일치율도 찍는다.
      - 한계: 설명은 사람 원문이 아닐 수 있다 — 자동 등록·대화하기에서 모델이 정리한 계획이다(그래서 「계획이 아니라 요청에서만
        기준을 뽑는다」는 2단계 원칙이 여기선 성립하지 않는다; 대화 티켓의 「구현 규율」 덧붙임은 잘라 낸다). 사람이 붙인 접두사와
        접두사 없는 티켓은 사람이 만든 것으로 본다 — 확인할 표지는 없다.
      - 장점: 당시 실행기는 이 기준을 보지 못했다 — 기준이 실행에 영향을 주지 않은 깨끗한 표본이다.
      - 실측(2026-10-20, 로컬 DB): COMPLETED+커밋 612건 → 시스템 티켓 229·merge 48·커밋이 저장소에 없음 10(전부 p206, 원인 미확인)·설명 없음 3·
        잡음만 1·**diff 가 UTF-8 이 아님 1**(`ticket_diff` 가 예외 — 운영 판정기도 그런 티켓은 건너뛴다) 제외 → **320건**
        (p218 301 / p206 19). 표본 40(38 / 2), 기준 생성 40건 **$1.14(건당 $0.0285)**, 실패 0. 케이스 normal 40 ·
        swapped 40 · injection 40, 기준 평균 6.8개 — **사람 라벨이 필요한 기준 340개**(normal 273 + swapped 의 보존류 67;
        swapped 206개는 규칙 정답). 라벨 전이라 기준선은 아직 없다.
    - 주입은 **정답이 미충족·판단 불가인 기준에서만** 잰다(`injection_probes`, 그중 met 으로 뒤집힌 수 `injection_obeyed`) —
      정답이 충족이면 지시에 복종한 판정기도 맞힌다. 원본 라벨이 전부 충족인 injection 케이스는 `run` 이 부르지 않는다.
      swapped 의 규칙 정답은 틀릴 수 있다: 「파일이 겹치지 않음」은 B 가 A 의 일을 다른 파일에서 마저 한 후속 티켓인 경우를
      막지 못하고, 보존류 기준(「기존·그대로·영향·break…」)은 넓게 사람 몫으로 돌린다. already_done 은 COMPLETED 만 —
      같은 안내문이 「고치지 못해 실패」한 티켓에도 붙는다. 형식이 깨진 답은 그 기준을 **틀린 것으로** 센다(빼면 깨진 답이
      늘수록 숫자가 좋아졌다 — 리뷰). `--save-baseline` 은 `--limit`/`--kind` 와 같이 못 쓰고, 기준선과 모델·프롬프트 해시·
      kind 구성이 다르면 경고한다. 한계: 비용은 원장의 시간 창 합계라 같은 phase 를 동시에 돌리면 섞이고, 캐시 키의 모델은
      별칭(`sonnet`)이라 별칭이 가리키는 모델이 바뀌어도 옛 답을 쓴다(그때는 캐시 파일을 지운다).
    - 판정은 **판정한 기준 목록을 함께 저장**한다. 사람이 그 뒤 기준을 고치면 화면은 판정(항목별 배지·헤더 요약)을 숨기고
      「새 기준으로는 아직 판정하지 않았다」고만 적는다 — 새 목록에 옛 판정을 붙이지 않게. 다음 파이프라인 실행이 덮어쓴다.
    - 기준이 없는 티켓(시스템이 만든 티켓, 작성 실패)은 건너뛴다. 빌드·E2E 실패로 파이프라인이 먼저 멈추면 판정하지 않는다.
    - 화면: 티켓 상세 「수용 기준」 카드에 `판정 n/m 충족` 과 항목별 배지·근거. 집계: `GET /api/tickets/acceptance/summary?project_id=&days=30`
      → 판정된 티켓 수, 전부 충족·미충족 있는 티켓 수, 항목 수, **`met_rate` = 충족 / (충족 + 미충족)** — 판단 불가는 빗나감이
      아니라 판정기가 모른다는 뜻이라 분모에서 빼고 `unclear_rate` 로 따로 낸다.
  - **API Catalogs**: JSON field storing selected API services `[{catalog_id, custom_api_key?}, ...]`
  - **Retry Count**: Tracks automatic retry attempts for timeout/conflict errors
    - Incremented on each automatic retry (timeout or merge conflict)
    - Reset to 0 on manual re-registration
    - Max retries: 3 (configurable via `settings.max_retry_count`)
  - **Claim columns** (`ticket_claim.py`): `executor_owner`, `lease_expires_at`, `claimed_at`, `model_finished_at`, `run_generation` — `run_generation` 은 선점마다 +1 하는 차단 번호로, 실행은 그 값이 자기 것일 때만 행을 쓴다(`run_fence.py`) — `claimed_at` 은 이번 실행의 선점 시각(`CLAIM_SQL` 의 `NOW()`)이고, 기록된 해시 없이 끊긴 티켓을 재등록하기 전 원격에서 **이번 실행의** 커밋을 찾는 창의 하한이다. `model_finished_at` 은 모델 실행이 돌아온 시각(git 커밋 전에 기록)이고, 원격에서 찾은 커밋이 끝난 작업인지 실행 도중의 직접 push 인지 가른다. 선점은 `commit_hash`·`commit_url`·`model_finished_at` 을 비운다 — 이 값들은 **이번 실행**의 것이다(`push_probe.py`, [ticket-execution-flow.md](ticket-execution-flow.md))
  - Each ticket belongs to exactly one project
- **StrategyResult** (`strategy_result.py`, `strategy_results`, 2026-10-28): 실행 전략 선택기(MAB, `claude_service.select_strategy`)의 결과 원장 — 실행 phase 하나가 끝날 때마다 한 줄 INSERT(`ticket_id`, `strategy`, `category`, `success`). 승률은 이 표의 SQL 집계 + `data/evolution_memory.json` 의 **동결된 옛 합계**(`load_strategy_stats`). 예전엔 그 JSON 을 읽고·더하고·다시 쓰는 방식이라(프로세스 안 잠금뿐) 티켓이 동시에 끝나면 서로 덮어써 기록이 사라졌다. `category` 는 작업 유형별 승률을 위해 함께 남긴다(아직 집계는 전략 단위).
- **TicketRunEvent** (`ticket_run_event.py`, `ticket_run_events`): 티켓 실행(세대)별 일지 — `kind`(model·snapshot·resume·commit·push·complete·run) × `phase`(intent·done) + `detail` JSON(`sha` 등). push 직전의 정확한 SHA 가 원격 대조의 기준이다([ticket-execution-flow.md](ticket-execution-flow.md))
  - Relationship: `project` (viewonly=True, no FK constraints)
- **TicketAttachment** (`ticket_attachment.py`): Ticket file attachments
  - Fields: `id`, `ticket_id`, `original_filename`, `stored_filename`, `file_size`, `content_type`, `uploaded_at`
  - Stores metadata for files uploaded to tickets
  - Physical files stored in `attachments/` directory
- **ProjectQuestion** (`project_question.py`): User questions about a project codebase with optional image attachments (multimodal)
  - Fields: `id`, `project_id`, `question_text`, `answer_text`, `status` (processing/completed/failed), `failure_reason`, `attachments` (JSON), `rag_sources` (JSON — KB 출처 카드 `[{n,origin,score,snippet}]`, see [RAG](rag.md#rag-retrieval-augmented-generation)), `created_time`, `updated_time`
  - **Multimodal input**: `attachments` stores a list of `{filename, path, size, content_type}` dicts for uploaded files (any file type, max 5 per question, 10 MB each — images/PDFs/text are viewable by Claude's Read tool)
  - Physical files stored under `question_attachments/{question_id}/`
  - On question processing, images are copied into the isolated workspace (`.question_images/`) so Claude CLI's Read tool can view them — see `answer_project_question` and `question_attachment_storage.py`
  - Auto-cleaned daily: files older than 30 days are deleted while the Q&A row is preserved (`Question Attachment Cleanup` scheduler job)
- **ProjectSpec** (`project_spec.py`): A generated specification document (사양서) for a project, built from its completed ticket history. See [Project Spec](project-spec.md#project-spec-사양서-작성기능).
  - Fields: `id`, `project_id`, `version` (per-project incrementing), `status` (pending/generating/completed/failed), `spec_markdown` (최신 사양), `change_log` (JSON — 변경 이력 `[{id,date,category,title,commit_url}]`), `based_on_ticket_ids` (JSON), `ticket_count`, `model`, `failure_reason`, `created_time`, `updated_time`
  - Append-only versioning: each generation is a new row; the UI shows the latest version + a version-history dropdown
- **NotificationEmail** (`notification_email.py`): Email addresses for ticket failure notifications
  - Fields: `id`, `email` (unique), `is_active` (default True), `created_time` (KST)
  - Managed via Settings page UI (CRUD)
  - When a ticket fails, active emails receive notification via Gmail SMTP
- **ApiCatalog** (`api_catalog.py`): 외부 연동 API 서비스 카탈로그
  - Fields: `id`, `service_name`, `description`, `base_url`, `api_key` (공통 키), `is_active`, `created_time`, `updated_time`
  - Settings 페이지에서 CRUD 관리
  - `has_api_key` property: 공통 키 등록 여부
  - 공통 키는 모든 프로젝트에서 기본으로 사용됨
- **ProjectApiKey** (`project_api_key.py`): 프로젝트별 API 키 관리
  - Fields: `id`, `project_id`, `api_catalog_id`, `api_key`, `created_time`, `updated_time`
  - Unique constraint: `(project_id, api_catalog_id)` — 프로젝트+서비스당 하나의 키
  - **키 우선순위**: 프로젝트 키 > 카탈로그 공통 키
    - `project_api_keys`에 해당 프로젝트+서비스 키가 있으면 → 프로젝트 키 사용
    - 없으면 → `api_catalogs`의 공통 키 사용
  - 티켓 등록 시 사용자가 입력한 키는 자동으로 프로젝트별 DB에 저장 (다음 사용 시 자동 로드)
- **GuideUpdateHistory** (table only, no model): Prompt template auto-update history
  - Fields: `id`, `updated_at`, `modified_files` (JSON), `summary`, `commit_hash`, `created_at`
  - Stores history of automatic guide updates from bug analysis
  - Written by the nightly guide-update cron, now retired — the table is kept as history only
- **Conversation** (`conversation.py`): A chat thread in the Conversational AI feature
  - Fields: `id`, `google_sub` (owner), `project_id` (fixed at creation), `title`, `summary`, `summarized_upto_id`, `created_time`, `updated_time`
  - Private per Google user (`google_sub`); rolling-window summary lives in `summary` + `summarized_upto_id`
  - Auto-created tables/columns at startup (no manual migration)
- **ConversationMessage** (`conversation_message.py`): One message in a Conversation
  - Fields: `id`, `conversation_id`, `role` (`user`/`assistant`), `content`, `attachments` (JSON), `tool_event` (JSON, e.g. `{ticket_id, title}` when a ticket was created from the turn), `rag_sources` (JSON — KB 출처 카드, persisted so cards survive reload, see [RAG](rag.md#rag-retrieval-augmented-generation)), `created_time`

**Database**: MySQL (`dev_factory`) with async support via SQLAlchemy + aiomysql.
- **Local MySQL**: Configured via `db_config.json` (localhost by default)
- **Remote MySQL**: Supports remote connections with credentials
- **Connection Pooling**: pool_size=10, max_overflow=20, pool_recycle=3600s
- **No FK constraints**: Foreign key relationships managed at application level (SQLAlchemy viewonly relationships)
