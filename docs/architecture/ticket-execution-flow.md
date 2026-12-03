# Ticket Execution Flow

> 이 문서는 `CLAUDE.md` 에서 분리됐다. 본문은 **한 글자도 바뀌지 않았다** —
> 옮긴 이유와 방법은 `scripts/split_claude_md.py` 에 있다.

1. **Ticket Executor** (`app/services/ticket_executor.py`):
   - Fetches REGISTERED tickets from DB
   - Creates isolated workspace for each ticket
   - Loads cached project structure (if available) from `.structure_cache/`
   - **Analyzes project documents** (if `documents/` directory exists):
     - Scans for documentation files (.md, .txt, .rst) in workspace's `documents/` directory
     - Collects API specifications, ERD diagrams, feature specs, and other development docs
     - Summarizes documents using AI to extract only ticket-relevant information
     - Passes summarized documentation to AI execution context
   - Calls AI provider (Claude) with ticket details, cached structure, and summarized documents
   - AI executes in isolated clone using subprocess
   - **CLI transport** (`claude_pty_runtime.PTYPhaseSession` — the "PTY" in the names is historical): each phase is one `claude --print --output-format json --dangerously-skip-permissions` subprocess over **plain pipes**, prompt on stdin, own process group (timeout/cancel `killpg` the CLI and everything it started). Completion = the CLI **exiting**, not pipe EOF: reading gets a 5s grace after exit, then anything left in the group that still holds the pipes (MCP server, browser, a server the ticket started) is `SIGKILL`ed — what the PTY hangup used to do. ⚠️ Exit is detected by polling `returncode`, **not `process.wait()`** — from Python 3.11 `wait()` also waits for every pipe to close, so a leftover child turned a finished run into a full-timeout failure (reproduced on 3.11/3.12; the 3.10 venv hid it — run `tests/test_claude_pty_runtime.py` on the server's Python). The only watchdog is `timeout_seconds` — `--print` emits nothing until the end, so there is no idle signal.
     - Why not PTY: the PTY runtime (05-19) needed `--print` the next day to get past the workspace-trust dialog, and with `--print` the CLI is non-interactive regardless of TTY (entrypoint `sdk-cli`). PTY then bought nothing and cost ANSI/OSC stripping, TUI line-wrap repair and watchdog threads. Replaced 2026-09-24.
     - The JSON envelope: `result` = the answer text (marker parsed from it), `is_error` = the CLI's own failure verdict (→ phase `failed`, message kept in `output_text` so the string guards below still classify it), `usage`/`total_cost_usd`/`num_turns`/`session_id` → `PTYPhaseResult.cli_result` and the `session_finished` event in `ai_outputs/pty_sessions/…/events.jsonl`.
   - **AI Response Handling**:
     - AI's work summary = the JSON envelope's `result` text, minus the completion marker
     - **Timeout Handling**: If AI execution times out (exceeds `ai_timeout` setting, default: 30 min):
       - Ticket `retry_count` incremented
       - If `retry_count` < `max_retry_count` (default: 3): Reset to REGISTERED for automatic retry
       - If `retry_count` >= `max_retry_count`: Mark as FAILED with max retries error
       - Manual re-registration resets `retry_count` to 0
     - **Empty Response Handling**: If AI returns empty stdout (blank response):
       - Treated identically to timeout (automatic retry logic)
       - Ticket `retry_count` incremented
       - If `retry_count` < `max_retry_count` (default: 3): Reset to REGISTERED for automatic retry
       - If `retry_count` >= `max_retry_count`: Mark as FAILED with max retries error
     - **CLI-error-as-output Handling** (`claude_service.detect_cli_error_response`): the Claude CLI reports some failures as ordinary **stdout text with a success exit path** — `Prompt is too long`, `API Error: …`, `Connection closed …`. Such a string is non-empty, so a "did we get output?" check accepts it **as the model's answer**. Measured (#2834): 18 chars in 8s, booked as a work summary → strategy win recorded → no file changed → ticket FAILED as `no_code_change`, i.e. "the AI refused to fix it" when the AI never ran, which then counted as a fix attempt and got the *next* ticket (#2835) dismissed by the bug-loop detector before it started. Now such a response is classified as **no answer at all**, by two rules — because "starts with an error word" is not the same claim for every marker. **PREFIX** (`prompt is too long`, `api error:`, `invalid api key`, `credit balance is too low`, …, ≤200 chars) covers markers that read as an error report no matter what follows; the CLI's own punctuation is part of the marker where it has any, which is what separates `API Error: …` from a summary that opens with the same words. **EXACT** (`overloaded`, `connection refused`, `connection closed`, `request timed out`, …) covers phrases too ordinary to judge by their first occurrence — in this codebase `Connection refused 오류를 재현해 커넥션 풀 설정을 수정했습니다` is a perfectly normal work summary, so only a response that IS the bare phrase counts. Applied in two places — `_run_text_phase_via_pty` (all helper phases: guide/document summaries, structure updates → returns the caller's empty fallback instead of caching the error string as the answer) and `execute_ticket` (**never recorded in the MAB stats** — the strategy was not exercised, so scoring it either way corrupts the win rates). `Prompt is too long` additionally raises `ClaudePromptTooLongError`; other markers fall through to the transient-retry path above.
       - The overflow's root cause was **not** the assembled prompt but the workspace location — fixed by moving the clones out of the repo (see [Directory Structure](../../CLAUDE.md#directory-structure)); this guard is what makes the *next* overflow fail honestly instead of silently. Diagnose any recurrence from the CLI transcript's first `usage` (`~/.claude/projects/<workspace-slug>/*.jsonl`) — the factory log records no token counts.
     - **Nonzero CLI exit** (`claude_pty_runtime.decide_phase_status`): `exit_code` was recorded but never consulted, so a CLI that died with a nonzero code while printing a short error came back as `status="success"`. A nonzero exit **with no completion marker** now fails the phase (routing it into the persistent-error classifier). A marker-confirmed run is exempt (a PTY-era rule: the runtime used to SIGTERM the CLI after the marker; a real CLI failure now arrives as JSON `is_error` and fails the phase before this check); `malformed_marker` is exempt for the same reason it never failed the phase.
     - **Non-attempt failures are not evidence** (`_NON_ATTEMPT_FAILURE_KINDS` = `prompt_too_long`, `bug_loop_dismissed`, `rate_limit`, `auth_error`): all four mean the AI never ran, so they are excluded from **`_analyze_recent_tickets`** (so the bug-loop detector doesn't read an infra error as one more failed fix attempt), from **`_record_ticket_knowledge`** (so an infra incident isn't injected into later tickets as a "past failure lesson"), and from **`evolution_immune.collect_metrics`**' success rates (and from `evolution_guardian`'s canary metrics — whose auto-rollback job was removed 2026-10-08, see `factory_apply.py`). ⚠️ **They split on the hourly FAILED→REGISTERED sweep — that is a different question.** `prompt_too_long`/`bug_loop_dismissed` are also in `_NO_AUTO_RETRY_FAILURE_KINDS` because a replay reproduces them identically; `rate_limit`/`auth_error` are deliberately **not**, because a limit expires and an auth can be restored — and the sweep only re-registers after `claude_service.ping()` succeeds, so that gate is itself the recovery signal. Excluding them there would strand a ticket that a single rate limit happened to catch. The success-rate exclusion closed a self-feeding loop: a never-executed failure dragged the 1h rate down → the Immune monitor filed an `[Immune]` diagnosis ticket → that ticket runs against the factory's OWN repo, the most overflow-prone target there is → it died the same way → the rate dropped further. #2834 + #2835 produced #2837, which itself failed with `Prompt is too long`. **The same shape recurred on 2026-08-27 with `rate_limit` in that role**: an 18:13 session limit (`You've hit your session limit · resets 6:40pm`) killed #3675·#3676, the unclassified pair put the 1h rate at 2C/2F = **50%** (classified: 67%, above the 60% threshold, so no ticket), and the resulting #3677 ran against the factory's own repo, hit the prompt wall at a **173,303-token first turn**, and looped **11 runs across 3 hourly re-registrations** before a human cancelled it — each failure dragging the rate down again. Tests: `tests/test_rate_limit_failure_kind.py`, whose wiring lock is an **AST scan of every `except ClaudeRateLimitError`/`ClaudeAuthError` handler** rather than a two-site behaviour test: the bug was 4 handlers each omitting one keyword argument, so a 5th would slip past anything narrower. The count is not hidden, just not steering: `non_attempt_failed_1h/24h` is reported in the metrics dict and printed in the diagnosis ticket body. `no_code_change` is deliberately NOT in this set — that IS a real attempt that produced nothing. The bug-loop dismissal itself now sets `failure_kind` at all; previously it left the field null, so the hourly sweep re-registered the ticket, it got dismissed again, and it mailed a failure every hour (measured on #2835).
     - If stdout response exists: Proceed to **Guide Validation** (new step)
   - **Guide Validation Step** (after successful commit & push):
     - Spawns a **second Claude process (always Opus)** to validate code against guides
     - Compares code changes (`git diff HEAD~1`) with applicable guide templates
     - Identifies and fixes any guide violations (e.g., non-responsive design, missing tests)
     - Outputs validation summary to stdout (plain text)
     - Validation result is **appended** to original work summary
     - Validation fixes committed and pushed as a separate commit
     - Process tracked as `{ticket_id}_validation` in `_active_processes` (for cancellation support)
     - All validation activities logged to `dev_factory.log`
   - **Commit & Push**:
     - **Safety Check**: Verifies repository URL and branch match ticket's project before commit
       - Compares actual repository with expected `project.repository_url`
       - Compares actual branch with expected `project.repository_branch`
       - If mismatch: Resets all changes (`git reset --hard HEAD`) and fails ticket
       - Prevents accidental commits to dev-factory or wrong repositories
     - Git auto-detects all file changes (git add -A)
     - Includes both original changes AND guide validation fixes
     - Commit message: `[Ticket #{id}] {title}\n\n{first_line_of_summary}`
     - **Pre-push Review** (evolution projects only):
       - After commit, before push: `ReviewBeforePushService.review_and_retry()` runs
       - Step 1: `VerificationService.verify()` — deterministic checks (syntax, diff, hallucination), zero tokens
       - Step 2: `CommitteeReviewService.run_committee_review()` — 3 parallel reviewers (Security/Correctness/Architecture)
       - On rejection: git reset → re-implement with constraints → re-commit → retry (`MAX_REVIEW_RETRIES = 2`)
       - On approval (or max retries exhausted): proceed to the PR — the verdict (and every
         rejection reason) goes into the PR body, so an unresolved rejection is in front of the
         human who merges, not silently pushed
       - Non-evolution projects skip pre-push review, go straight to push
     - **🔴 Factory tickets end at a PR** (`factory_pr.publish_factory_pr`, 2026-10-05): the
       factory's own repository is `identity.is_factory_project` = `FACTORY_PROJECT_ID`
       (the one source; the API refuses to set the old admin setting `evolution_project_id`,
       but a value still stored there is read as a **fallback with a warning** — fail closed:
       otherwise such an install's factory silently became an ordinary project and was pushed
       onto the running branch). Its commit is pushed to `factory/t{id}` and a PR against
       `repository_branch` is opened, or the open one reused; `commit_url` is the PR URL.
       **No force-push**: a re-run whose HEAD differs from an existing `factory/t{id}` (a human
       may have pushed fixes there) goes to `factory/t{id}-{sha7}` with its own PR that lists
       every still-open attempt PR of the ticket ("merge only one"). A non-numeric
       `FACTORY_PROJECT_ID` is logged as ignored (then the legacy fallback applies). HEAD adding nothing to the base (the review reset it and the retry
       wrote nothing) → `no_code_change`, no push.
       Nothing touches the running branch: the CI worker opens **no** request for the factory
       project (it clones `repository_branch`, which would not contain the change), and the
       deploy step returns "skipped" for it. The old path — push to the running branch, then
       the deploy step `git pull`ed it into the live checkout and restarted the server
       (`_deploy_evolution` → `evolution_restart.sh`; a 10-minute wait on *this process's*
       tickets, then a restart anyway) — is removed. A PR failure fails the ticket with
       `failure_kind = factory_pr_failed`, which the hourly FAILED→REGISTERED sweep skips (it is
       usually deterministic — non-GitHub remote, gh not authenticated — and a re-run would
       repeat a full model run every hour); the branch is kept. A model that ran `git push`
       onto the base itself is detected whether or not it edited more afterwards: a commit
       **made in the workspace** — a commit/merge/rebase-pick entry of HEAD's **reflog**, not a
       fast-forward `git pull` of other people's commits — is an ancestor of the fetched base.
       (The reflog, not `origin/<base>`: the model's push moves that ref locally too.) It is
       reported by log + Telegram; a remainder still goes to a PR. ⚠️ With reflogs disabled the
       check is blind, and a fully self-pushed ticket ends as `no_code_change`; when neither
       the base nor the clone point can be read, "no change" is never concluded. Applying a merged
       factory PR is stage 3 (`factory_apply.py`, below); the dormant `scheduler._canary_rollback`
       (`git reset --hard` + restart on canary metrics nothing recorded any more) was removed with it.
     - **Independent verification of an open factory PR** (`factory_verify.py`, stage 2,
       2026-10-05) — a singleton job every 5 min (`FACTORY_VERIFY`, default on; a no-op
       until `FACTORY_PROJECT_ID` is set and the image `dev-factory-verify:latest` is
       built — `scripts/sandbox.sh build`). One unverified PR per tick (`factory/t*` heads;
       "verified" = a comment **by the factory's own gh account** whose **last line** is
       `<!-- factory-verify: <head sha> -->`, so a new push is verified again; every PR-controlled
       text in the comment has `<!--` escaped — a marker planted in a boot log line once made a
       later commit skip verification for good, review [high]):
       1. **install** the PR's `requirements.txt` + pytest into a venv beside the clone — deps
          network, **no cache volume** (the shared npm cache volume would be writable by the PR's
          build code). PyPI is probed first (unreachable → infrastructure, not a verdict: pip's
          "No matching distribution" reads the same either way). A failing install is a
          **verdict** (❌, tests/boot skipped, review still runs). ⚠️ **Known gap**: the deps
          network is a plain bridge, so the PR's build code reaches the internet **and the host
          on every platform** (measured on macOS Docker Desktop: `docker.for.mac.host.internal`
          and `192.168.65.254` :8888 answer; on Linux the bridge gateway IP). Node CI's install
          has the same exposure, and the factory API on :8888 has no auth. The PyPI probe checks
          pypi.org and files.pythonhosted.org; a connection that drops mid-install after the
          probe still reads as the PR's ❌.
       2. **tests** — the PR's full pytest in a `ci_sandbox` container on an **`--internal`**
          network whose only other member is a **throwaway MySQL** (`mysql:8.0`); env = the
          DB vars + TZ + TMPDIR only. Layout: `<ci_workspace>/factory-verify-N-sha/{repo,venv,tmp}`
          — siblings, because TMPDIR under the clone breaks the "no ancestor CLAUDE.md" tests,
          the container's `/tmp` is noexec (tests that create a fake `gh`/`claude` fail there),
          and the default workspaces root (`<repo parent>/factory-workspaces`) must be writable
          (all measured). The venv python is passed **relative** (`../venv/bin/python`):
          `ci_sandbox` strips an absolute argv[0] to its basename and silently ran the bare
          python (measured).
       3. **boot** (runs BEFORE the tests: the test step runs PR code that could rewrite the
          venv/clone and steer a later boot) — the PR's app under uvicorn in the same isolation
          against a fresh throwaway DB, probing 7 pages/APIs (`SMOKE_PATHS`; any 5xx/no answer
          = ❌). The script goes in as `python -c`, its log in the container's /tmp.
          ⚠️ App startup is not side-effect free and the PR can change it — the isolation is
          the container + throwaway DB, never a role flag. The boot script filters its own
          log inside the container; **the host never opens a file the container wrote**
          (a symlink there would post a host file to GitHub — review).
       4. **review** — same model (opus), adversarial, **no tools** (`--tools ""`), the
          allowlisted model env (`MODEL_ENV_PHASES`), and an **empty temp HOME /
          CLAUDE_CONFIG_DIR as cwd** with `CLAUDE_CODE_OAUTH_TOKEN` from
          `~/.factory/claude_oauth_token` (or `ANTHROPIC_API_KEY`): with the user's HOME the CLI
          loads the global CLAUDE.md + auto-memory (measured: it quoted the user's e-mail) into
          an answer posted to GitHub. ⚠️ No token file → no review → every PR "⚠️ 검증 불완전".
          The diff is read right after the clone, before any container. Unparseable → "판정
          없음"; a truncated diff (> 120k chars) is never a pass. The prompt also carries the
          **head content of the changed files and of every repo path the added lines name**
          (`context_paths`, from git objects, ≤ 80k chars shared across the files smallest-first —
          the 40k per-file cap only applies when there is more than one file (a lone file used to
          lose half the budget) — a cut file says where it was cut; a path the PR **deletes** is
          labelled deleted (from `git diff --name-only -z --diff-filter=D`, never from parsing the
          diff text — body lines can spell a `--- a/x` / `+++ /dev/null` pair; names are read with
          `-z` so non-ASCII / spaced paths are not quoted, and with `--no-renames` so a rename is
          also reported as its OLD path — `git mv` of a sensitive file used to escape the label). That
          old path is then labelled a **move** to the new one, not a deletion (`Renamed`, read with
          `--name-status -z -M --diff-filter=R` — context only; the sensitive check keeps both names);
          a path only **mentioned** in
          added lines and absent from the head is labelled "maybe an example in a comment" (it was
          a "missing file" false positive), while a **changed** path that cannot be read keeps the
          strong "check it exists" note,
          paths named only in `tests/` code are not collected (fixture paths), blobs over 2 MB are
          not read, each file — and the diff — sits in a fence longer than any backtick run
          inside it; ⚠️ a large file is carried from its start, so the changed region of a big
          file may be cut off — the diff hunks (-U20) still show it) — on the
          first real factory PR (#64) the diff-only reviewer could not check a doc against
          `factory_verify.py` and called correct statements unverifiable. The prompt instructs
          a Korean answer (it is posted as-is; the empty HOME also drops the user's global Korean
          rule — measured: #64's first review came back in English). It is an instruction, not a
          check: an answer in another language is still posted.
       Report = one PR comment (✅ only if all three pass and pytest's own summary shows passed
       tests with nothing failed — rc 0 alone is not a pass; capped at 60k chars), the label
       **"사람 필수 확인"** when the PR touches the PR/verification machinery, what the test
       step runs (any `conftest.py`, pytest/packaging config, any `requirements*.txt`), the
       reviewer's plumbing, `.github/`, `.claude/`, `CLAUDE.md`, or the start scripts
       (`SENSITIVE_PATHS`),
       and a Telegram line. Docker/GitHub/clone trouble posts nothing (the PR was not judged);
       that PR backs off 30 min (so does any unexpected error) and the next one gets the tick.
       Every container/network carries an owner label (`<host>:<pid>`): a verification reaps its
       own in `finally` (also on cancellation), and only a **dead** owner's leftovers are swept
       — a sibling instance on the same host may be mid-test. ⚠️ The PR's code runs inside these
       steps, so a deliberately adversarial PR can forge its own test/boot results: this catches
       mistakes; the label and the human are the defence against a malicious PR. Measured on this stage's
       own PR (#61): install 34 s, tests 4031 passed in ~2 min, boot 14 s, ~280 s end to end —
       and the review REJECTED it with 6 real findings, all fixed before merge.
     - **열린 팩토리 PR 의 검증 코멘트를 사람이 읽는 법** (`factory_verify.Report.headline`):
       - ✅ **통과** — 셋 다 통과: pytest 자체 요약에 passed 가 있고 failed/error 가 0, 기동한
         앱의 7경로 모두 5xx·무응답 없음, 리뷰가 **diff 전체를 보고** 승인.
       - ❌ **문제 있음** — 하나라도 실패: 의존성 설치 실패(PR 탓), 테스트 실패·시간 초과, 기동
         실패, 리뷰 반려. ❌ 가 ⚠️ 보다 우선한다(예: diff 가 잘렸어도 테스트가 실패하면 ❌).
       - ⚠️ **검증 불완전** — 실패는 없지만 통과를 확정할 수 없음: 리뷰 판정 없음(리뷰어 답을
         해석하지 못함, 격리 리뷰어에 넘길 자격 증명이 없음 — 토큰 파일 `~/.factory/claude_oauth_token`
         도 `ANTHROPIC_API_KEY` 도 없을 때, CLI 가 도구 끄기 플래그를 모름, diff 를 읽지 못함), 또는
         리뷰가 승인했지만 diff 가 120k 자를 넘어 일부만 봄.
       - **"사람 필수 확인"** 라벨이 붙었으면 헤드라인과 무관하게 diff 를 직접 읽는다 — PR 이
         검증 장치·테스트 실행물·`.github/`·`.claude/`·`CLAUDE.md`·기동 스크립트를 건드렸다는 뜻이다.
       - 새 커밋이 올라오면 다시 검증된다: 검증 여부는 "팩토리 계정 코멘트의 **마지막 줄**이
         `<!-- factory-verify: <head sha> -->` 인가"로 판단하므로, 새 head sha 에는 아직 그런
         코멘트가 없다. 이전 코멘트는 이전 커밋의 판정이다.
       - 코멘트가 아예 없으면: 아직 차례가 아니거나(5분마다 한 PR), 그 PR 이 30분 백오프 중이거나
         (Docker/GitHub/clone 같은 인프라 문제 **또는 검증 코드의 예상치 못한 예외** — 서버 로그의
         `[FactoryVerify]` 줄), 잡이 아무것도 하지 않는 상태(팩토리 프로젝트가 정해지지 않음 —
         `FACTORY_PROJECT_ID` 도, 대체값으로 읽는 예전 관리자 설정 `evolution_project_id` 도
         없을 때, 검증 이미지 미빌드, `FACTORY_VERIFY=off`)다.
     - **Applying a merged factory PR** (`factory_apply.py` + `scripts/factory_apply.sh`, stage 3,
       2026-10-08) — a singleton job every 2 min (`FACTORY_APPLY`, default on; first tick a
       minute after start). Decisions it implements (2026-10-05): only factory PRs apply themselves
       (a person's PR keeps the manual pull + restart), and local deployments outlive the restart
       (no instance's shutdown stops them any more — deployment.md).
       1. **What** — `git fetch` the checkout's branch from the remote whose URL is the factory
          project's repo, then the first-parent commits HEAD is behind, oldest first. A commit
          counts only when GitHub says it is the `merge_commit_sha` of a merged `factory/t…` PR
          into that branch (merge or squash; a rebase-merged PR's inner commits do not), **and**
          that PR's merged head has the factory's own `factory_verify` comment with **✅ 통과**
          (same trust rule: our gh account, marker as the last line), **and** it touches none of
          `factory_verify.SENSITIVE_PATHS` — decided from the merged commit's own files, not just
          the "사람 필수 확인" label, which can fail to attach or be removed (such a PR changes the
          PR / verify / apply machinery and is applied by hand).
          The **leading run** of such commits applies; the first other commit (a person's PR, a
          direct push, an unverified or labelled PR) or a `blocked` one stops it — a fast-forward
          cannot skip a commit. Only an accepted commit's PR lookup is cached (GitHub may link a
          fresh merge late; a verification comment may still come). A target that ADDS a file
          already sitting in the checkout untracked — **ignored ones included** — stops it
          before any hold: `merge --ff-only` refuses an untracked one after the restart, and
          silently overwrites an ignored one, which the rollback's `reset --keep` then deletes
          for good (the gitignored `start-local.sh` was exactly that — review r3; it is also in
          `SENSITIVE_PATHS` now). ⚠️ The checkout
          must be the serving one: on that branch, no tracked edits, HEAD = the commit the process
          booted from (`note_boot_head`) — otherwise a person is at work and the job only says so.
       2. **Drain** — `worker_registry.hold_claims` (this process claims no ticket / CI request but
          does not exit, unlike a drain), sibling `worker` rows get `request_drain`, then each tick
          checks: no PROCESSING ticket, no TESTING CI request, nothing held or in flight in this
          process (tickets, pipelines, model calls), no `running` row in the gateway ledger
          `llm_calls` (every instance's model calls, 대화하기 turns included), no factory
          verification running, every other live instance holding nothing and every other worker
          draining. 🔴 **Never forced**: past `FACTORY_APPLY_DRAIN_SECONDS` (30 min) the hold
          is released, workers it drained that are still alive go back to `running`
          (`worker_registry.cancel_drain`), a Telegram line says so, and it starts over after
          `FACTORY_APPLY_DEFER_SECONDS` (30 min). ⚠️ A 대화하기 turn between model calls
          (tool use on the host) is not in the ledger and can be cut.
       3. **Restart** — `data/factory_apply.json` records `applying` (prev, target, PRs), then the
          script runs in **its own session** (it stops the server that launched it): stop
          (`stop-local.sh`, else `stop.sh`) and wait until this server's port stops answering
          (else `stop_failed`, nothing changed — the old server judging itself as "applied" was a
          review finding) → HEAD must still be prev (else `skipped`) →
          `merge --ff-only <target>` → start → `/health` within 180 s, then `/`, `/tickets`,
          `/admin`, `/api/projects/`, `/api/tickets/` below 500 — and all of it again after 30 s
          (a server that dies on its first scheduler tick is not healthy). Unhealthy →
          stop → `reset --keep <prev>` (refuses rather than discarding an edit; never `--hard`)
          → start → check (a failed reset still starts whatever is there, so a server can report;
          an unhealthy server that will not stop is left running with the checkout on its code —
          `rollback_failed` — rather than reset under it).
          Outcome → `data/factory_apply_result.json`, log `logs/factory_apply.log`. 🔴 A server
          the script started is **on probation**: while `applying` has no result it claims
          nothing (`hold_if_applying` at startup, before the queue jobs run) — otherwise it took
          tickets during the settle period and the rollback restart cut them off (review).
       4. **Report** — the server that came up (either code) reads the result on its first tick:
          a PR comment per applied PR (last line `<!-- factory-apply: <target> <outcome> -->`),
          Telegram, and the probation hold ends. `rolled_back` / `rollback_failed` / `merge_failed`
          put the commits in `blocked` (else every tick would drain and restart into the same
          failure); `stop_failed` / `skipped` defer, doubling each time in a row (cap 24 h).
          🛑 `rollback_failed` also **halts**: `halted` in `data/factory_apply.json` keeps the claim
          hold on (also across restarts, `hold_if_applying`) and applies nothing more — the server
          running then failed its checks or could not be put back. A person checks it and deletes
          `halted`; the next tick carries on. After a rollback a **revert PR** is opened from a throwaway worktree on the remote branch
          (`factory/revert-<sha7>`; reverts merge commits with `-m 1`). Nothing reverts the remote
          by itself; the revert is neither a `factory/t…` PR nor auto-applied, so after merging it
          a person pulls the checkout as usual. An apply whose result never appears stops blocking
          after an hour (logged). **A manual rollback** — a bug found later, the checkout reset
          below the last **successfully** applied target (`last_applied`, moved only by an
          `applied` outcome) and restarted — is noticed on the next tick: those commits join
          `blocked` (once, with a Telegram line), so the job does not re-apply them.
          **Unblocking**: a blocked commit stops only the commits *behind* the checkout; once a
          person pulls past it (after the revert PR, or a fix), it is no longer pending and the
          job carries on. To retry a blocked commit as is, remove its sha from `blocked` in
          `data/factory_apply.json`.
       ⚠️ Health + smoke catch a server that does not come up or 5xx's on its main pages — not a
       wrong behaviour that boots fine. `requirements.txt` changes are installed by
       `start-local.sh`; a rollback does not uninstall what the new commit added. The files that
       decide all this (`factory_apply.py`, `factory_apply.sh`, `worker_registry.py`) are in
       `factory_verify.SENSITIVE_PATHS` — a PR touching them gets the "사람 필수 확인" label.
       Tests: `tests/test_factory_apply.py` (incl. the script against a real git checkout and a
       stand-in server: applied / rolled back / moved checkout left alone).
       First live run (2026-10-08): this very line arrived through a factory PR applied by the job.
     - **Merge Conflict Handling**: If push fails due to merge conflict:
       - Ticket `retry_count` incremented
       - If `retry_count` < `max_retry_count` (default: 3): Reset to REGISTERED for automatic retry
       - If `retry_count` >= `max_retry_count`: Mark as FAILED with max retries error
       - AI attempted auto-resolution but failed
       - Manual re-registration resets `retry_count` to 0
     - After successful push: Save **combined work summary** (original + validation) to `ticket.solution` field
   - **Post-Commit Pipeline** (after push):
     - Runs unit tests, build, code review, deploy
     - ⚠️ **배포 게이트는 「지금」을 읽어야 한다 — 호출부 세션으로 읽으면 몇 분 전을 읽는다** (`_pending_ticket_ids`). 배포는 같은 프로젝트에 REGISTERED/PROCESSING 티켓이 없을 때만 걸린다(배치 배포). 그 카운트를 `run()` 이 받은 `db` 로 읽고 있었는데, **그 세션의 트랜잭션은 `run()` 이 시작되기도 전에 열린다** — `ci_worker_service` 가 세션을 열고 ticket/project 를 재조회한 뒤(`select(Ticket)`/`select(Project)`) `run()` 을 부르기 때문이다. MySQL 기본 격리수준 **REPEATABLE READ** 에서 그 첫 읽기의 일관 스냅샷은 커밋/롤백 전까지 유지되는데 `run()` 안에는 커밋이 없다. ⚠️ 첫 읽기를 `run()` 안(코드리뷰 정책의 `prior_completed_result`)으로 적으면 **틀린다** — 그건 Step 0·1 뒤라, 그렇게 믿으면 staleness 창을 과소평가하고 8-26 사고 타임라인(취소 = 파이프라인 시작 +87초)도 설명되지 않는다. 그 사이에 설치·유닛테스트·코드리뷰·빌드·위생검사가 통째로 돈다 — 실측(보유 로그, 유예 21건) **파이프라인 시작 → 배포 판정 중앙 235초 · p90 279초 · 최대 384초**이고, 스냅샷은 그보다 앞이므로 이 값은 **하한**이다. 즉 게이트는 「지금 대기 중인가」가 아니라 **「몇 분 전에 대기 중이었나」** 에 답하고 있었다. 실측 사고(2026-08-26, project 71): 어드민 전면 장애를 고친 긴급 티켓 #3647 이 14:14:50 COMPLETED → 파이프라인 14:14:53 시작(스냅샷에 #3648 = PROCESSING) → **#3648 을 14:16:20 에 취소**했는데도 14:16:45 게이트가 `1 ticket(s) remaining` 으로 읽어 **배포를 건너뛰었다**. 커밋은 main 에 있는데 dev 에는 안 올라간 상태로 남아 사람이 `POST /api/deploy/trigger` 를 손으로 눌러야 했다. 이제 **새 세션으로 다시 읽는다**(`async_session_maker()`); 세션을 인자로 받지 않으므로 호출부가 낡은 스냅샷을 넘길 길이 없다.
       - ⚠️ **유예는 재평가되지 않는다 — 남은 구멍이다.** 위 수정이 고치는 것은 「없는데 있다고 읽는 것」뿐이다. 진짜로 대기 중이던 티켓이 **파이프라인 없이 끝나면**(취소, 또는 `prompt_too_long` 같은 비-시도 실패) 그 유예를 풀어줄 주체가 없어 HEAD 가 미배포로 남는다. 보통은 다음 티켓의 파이프라인이 누적분을 같이 배포해 덮이지만, 다음 티켓이 오지 않으면 조용히 남는다. 뒤늦은 백스톱은 `e2e_stall_monitor` 뿐이고 그건 **1시간 뒤 알림**이지 배포가 아니다.
       - ⚠️ **같은 낡은 스냅샷을 Auto-Bug dedup 도 읽는다 — 미수정이다.** `_create_bug_ticket` 의 「이미 열린 Auto-Bug 가 있는가」 조회가 같은 `db` 를 쓰고, 그 함수는 `flush()` 만 하고 **commit 을 하지 않아** 파이프라인 내내 트랜잭션이 닫히지 않는다. 그래서 파이프라인 도중 닫힌 Auto-Bug 를 여전히 열려 있다고 읽어 **중복 방지가 과하게 걸릴 수 있고**(배포 게이트와 반대 방향), 반대로 그 사이에 **다른 파이프라인이 만든** Auto-Bug 는 스냅샷에 없어 안 보이므로 **중복 등록**도 가능하다 — `PIPELINE_CONCURRENCY` 세마포어는 전역이라 같은 프로젝트 파이프라인이 겹칠 수 있다. 이 PR 범위 밖.
       - 유예 로그는 **개수가 아니라 티켓 id 를 남긴다**(`deferral_message`, 순수 함수 — `run()` 이 문구를 인라인으로 다시 만들면 두 곳에서 갈리므로 호출을 테스트가 강제한다). 개수만으로는 그 유예가 정당했는지 사후에 규명할 수 없다. 2026-08-26 건을 짚는 데 필요했던 것이 정확히 그 id 였다. Tests: `tests/test_deploy_gate_snapshot.py` — ⚠️ **헬퍼의 시그니처·반환값만 잠그면 `run()` 이 그 헬퍼를 쓰는지는 아무것도 안 잠긴다**(게이트를 옛 코드로 되돌려도 초록이었다). 그래서 `run()` 을 실제로 태워 「호출부 db = 1건 / 새 세션 = 0건」일 때 배포가 걸리는지 보는 행동 테스트가 본체다.
     - **Unit Test (detection + failure baseline)** — `test_baseline.py`, run via `_run_unit_tests`. Three things this fixes, all measured:
       - **Detection was structurally blind to our own guide.** The step decided "does this project have tests?" by looking for `test/` or `tests/` at the repo root, while `unit_test_writing_guide.md` — injected into every web ticket — mandates `src/test/` for Next.js. Result on alpha: **556 pipeline runs, every one `Unit Test: SKIP`, zero PASS and zero FAIL**, with 327 test files sitting unrun in minnanocare-jp alone. `detect_test_setup()` is now framework-aware: node projects key off `package.json scripts.test` (rejecting the `npm init` placeholder, which is just `exit 1`), Flutter keeps requiring root `test/` (its actual convention), python keys off `tests/`/`test_*.py`.
       - **Turning it on naively would file a bug ticket forever.** Never having run in CI, those suites had rotted: a full run measured **72 failing suites / 298 failing tests out of 6,419** (88 s). So failures are diffed against a **per-project baseline** (`data/test_baselines/p{id}.json`, gitignored — same pattern as knip above): only NEW failing suites fail the step and reach the auto-bug body; the pre-existing backlog is reported as a count. Baseline ratchets forward each run (fixed suites leave it so they can regress again; a reported regression is absorbed so the next ticket doesn't re-file it). Failure still creates an auto-bug but does **not** block deploy, unchanged.
       - ⚠️ **The delta says WHAT is failing, not WHO broke it.** The step charged every new failing suite to whichever ticket happened to be running, which is only sound if nothing else reached the branch in between. Measured (2026-08-06, project 70 = minnanocare-jp **main, the prod track**): #80 dev was merged into #70 (1,286 commits), the next ticket #3209 ran the pipeline against a baseline taken on the pre-merge LP-only tree (20 suites), and every suite the merge brought in counted as NEW — **51 reported, 50 inherited, 1 real**. The resulting `[Auto-Bug]` #3210 was an instruction to fix 51 regressions on the prod-track branch, and since an open auto-bug defers deploy it also held #3209's own commit out of dev for 22 minutes. Two guards now run before a ticket is filed, in this order. **(1) Foreign commits** (`find_foreign_commits`, deterministic, AI-free): walk the clone's `git log` down past this ticket's own commits (there are several — main, guide validation, structure/document cache) to the previous commit tied to a ticket — anything in between arrived without a pipeline run, so what it broke is not this ticket's. Replayed on the real #3209 history it finds 3 (`Merge pull request #14`, `정리: dev→main 승격 전 …`, `origin/main 머지 (#3198~#3208)`). Not gated on volume: a 1-suite regression arriving alongside a merge is equally unattributable. Running out of `--depth=10` history returns `None` = **"can't tell", never "clean"** — the guard abstains and the cap decides. ⚠️ **"Which commits did the factory produce" lives in exactly one function** (`pipeline_commit_ticket_id`) and errs toward recognizing, because an unrecognized factory commit reads as foreign and therefore **suppresses the bug ticket** — a real regression waved through in silence. The first version knew only `[Ticket #N]` and missed the structure/document cache commit `Update … (Ticket #N)`, which is pushed AFTER the main commit and so sits at HEAD when the pipeline clones: measured on minnanocare-jp's last 300 commits per branch, **44% of main tickets and 55% of dev tickets carry one**, and replaying every ticket through the old recognizer absolved **115/166 (69%) on main and 129/162 (80%) on dev** — the ticket's own commit exonerating it. Hence one pattern (`Ticket #\d+` anywhere in the subject) rather than a list of shapes; it also catches the AI's free-form self-commit (`Update project_structure.md for Ticket #2612`). The widening risks reading a human commit that merely *mentions* a ticket as a pipeline commit (ending the walk early, hiding a real foreign commit): **0 of 600 measured subjects**, against 1 of 600 it catches. Message matching still can't see an AI self-commit that names no ticket at all (#2798 used `Fix: … (#2798)`), so the executor's recorded `commit_hash` is passed in as an anchor — without it, a ticket's own unmarked commit absolves the ticket. **(2) Volume cap** (`MASS_REGRESSION_CAP = 10`): above it, "one ticket broke N suites" stops being credible. Value chosen from the corpus, not taste — of the 65 `[Auto-Bug] Unit Test` tickets ever filed, the 29 carrying a machine-readable `N NEW failing suite(s)` line are **23×N=1, 5×N=2, and one N=51** (the accident); nothing between 2 and 51, so a cap of 10 has **zero measured collateral** — ⚠️ on the 29 measurable ones; the other 36 predate the baseline feature and carry no readable count, so a value between 2 and 51 among them is not ruled out. Either guard tripping ⇒ **no ticket, a loud `log_ticket_warning`, and a pipeline-summary line naming the count + the foreign commits**; the step returns `success=True` precisely because `run()` files the bug only on `not success`. ⚠️ **The baseline still ratchets** — that is the point, not an oversight: it reproduces the manual workaround (delete `data/test_baselines/p{id}.json` before the first ticket after a big merge) so the inherited set is absorbed once instead of tripping the cap on every subsequent ticket and burying real regressions under it forever. The summary line is therefore the only place the absorption is visible. Tests: `tests/test_test_baseline.py` (pure judgement), `tests/test_post_commit_pipeline.py::TestUnitTestRegressionAttribution` (wiring, incl. that a normal 1-suite regression still files).
       - ⚠️ **A ticket marker on a commit is not proof that a pipeline measured it — and for a while the guard above assumed it was.** `find_foreign_commits` ended its walk at the first commit carrying `Ticket #N`, on the premise that such a commit is where the last baseline was taken. That premise was broken by a gate one layer up: `ci_worker_service._check_ticket_completion` refused to open a CI request for a project that had **any** PROCESSING/REGISTERED ticket, so under continuous registration a ticket's commit went in with no pipeline of its own and the next run that did happen inherited everything above it. Measured 2026-08-23~30: the pipeline ran for **77% of p70's committed tickets and 54% of p71's**, and one p71 run covered **11 tickets** (`#3655..#3665`, its 4 new failing suites all charged to `#3665`). Two auto-bugs name the real culprit in their own solution text while being filed against someone else — `#3724` says `#3721`/`#3722`, `#3794` says `#3787`. The guard reported *clean* in exactly the case it exists to catch, because those intervening commits carried markers. **Two independent fixes, because they are two independent failures.** (a) The queue gate is gone: it was a **deploy** rule policing the tests, and deploy already defers by itself inside `post_commit_pipeline.run` (`_pending_ticket_ids`, re-read in a fresh session — see the deploy-gate note above). Batch deploy is unchanged; what rises is the pipeline's duty cycle, not its peak load (`PIPELINE_CONCURRENCY` = 2 still bounds concurrent jest runs). (b) The anchor is now **the commit the previous run actually measured**, persisted next to the baseline as `data/test_baselines/p{id}.measured.json` and passed in as `last_measured_commit`; everything above it counts, factory commits included. A pipeline slower than the ticket stream still batches, so (b) is what keeps the bug ticket honest when it does. ⚠️ **A separate file, not a key in the baseline JSON** — that file is read as a bare list, and returning a dict would make every suite look NEW and file a whole-backlog ticket; ⚠️ and it is resolved from `TEST_BASELINE_DIR` **at call time**, never aliased into its own constant, or the tests that repoint the baseline at a tmp dir would ratchet the real one. A missing/corrupt anchor degrades to the old marker walk, never to "clean". ⚠️ **(c) The clone depth went 10 → 30 in the same change, and that is not a separate tidy-up — without it (b) does not reach its own headline case.** That 11-ticket batch is **18 commits** (`66a350d6..5fbf40f7`, `ahead_by=18` — 11 ticket commits plus 7 `Update development documents` ones the AI pushes separately), so at depth 10 the anchor sat below the floor, the walk returned `None`, and the cap waved the 4 suites through to `#3665` exactly as before; what actually saved that batch was (a), not (b). Value from the measured distribution: replaying every 3+-ticket batch in the window (16 of them) gives 3 tickets → 3~6 commits, 4 → 5~7, 5 → 7 — **normal maximum 7**, so 10 left 3 commits of headroom and 30 leaves 20. `_recent_commits`' `git log -n` moved with it; a window narrower than the clone re-creates the blind spot silently, so the **relationship** is locked by a test (git is mocked everywhere else, so the literal values are otherwise untested — reverting `-n` alone was measurably green). An anchor still outside the window yields `None` = "can't tell" and the cap decides, and that abstention is now **named** in the log (`last measured commit is outside the clone's history`) — the only evidence for whether the depth needs raising again; do not raise it on a hunch. The CI request also logs **which tickets it covers, by id** — a count alone would not have let anyone check the attribution after the fact, which is why the 2026-08-30 investigation had to reconstruct it by joining log timestamps against `tickets.commit_hash`. Tests: `tests/test_post_commit_pipeline.py::TestMeasuredCommitAnchor`, `tests/test_ci_worker_deploy_hold.py::TestPipelineRunsWhileTheQueueIsBusy` (a behaviour test whose fake session answers per entity **in order**, so re-adding the queue gate makes the first `Ticket` query swallow the completed-ticket answer and the request is never created).
       - **Parsing refuses to guess.** Baseline identity is the failing *file*, not the test title (titles get reworded; a rename would read as one-fixed-plus-one-new). Jest prints `FAIL <path>` **twice** per suite and writes everything to **stderr** (measured: 144 lines / 72 suites / 6.9 MB), so results are deduped and then **cross-checked against the `Test Suites: N failed` total** — if the counts disagree the output was truncated, and `extract_failing_suites` returns `None` rather than baseline a subset (a partial baseline makes the next run's *different* subset look like fresh regressions). `None` ⇒ caller falls back to plain pass/fail. Tests: `tests/test_test_baseline.py`.
     - **Code Hygiene (web only, report-only)**: after a successful build, runs **structural duplication** detection (pure-Python, in `code_hygiene_service.py`) on the ticket's changed TS files + unused-code (`knip`) whole-project, via `_check_code_hygiene`. Duplication normalizes each line (identifiers→`ID`, strings→`S`, numbers→`N`; keywords/punctuation kept) so a copy is flagged **even when identifiers / data-testids were renamed** (AST-like structural match — exact-token tools like jscpd miss these; that's the Ticket #2099 copy-paste pattern). knip results are diffed against a **per-project baseline** (`data/knip_baselines/p{id}.json`, gitignored) so only NEWLY-introduced unused code is surfaced and the pre-existing backlog is suppressed; the baseline is ratcheted forward each run (first run just establishes it). **Non-blocking by construction** — never fails the ticket, defers deploy, or creates a bug ticket; any error → SKIP. Shown as a `Code Hygiene:` line in the pipeline summary. Note: knip requires **Node ≥ 20.19.0** (oxc-parser); on an older node, or with a poisoned `~/.npm/_npx` cache from a prior old-node run, knip silently skips (duplication still runs).
     - **CI Review Policy**: Code review runs only for (a) evolution tickets' first attempt via pre-push committee (which itself marks CI review as skipped afterward), or (b) a project's **first completed ticket** (scaffold-size change, kept as safety net). All other tickets skip CI code review — guide validation, build, and browser E2E already cover them.
     - **Auto-Bug Creation**: On test/build/review failure, creates `[Auto-Bug]` ticket
       - **Chain prevention**: Auto-Bug tickets (`[Auto-Bug]` in title) cannot spawn further Auto-Bug tickets
       - **Duplicate prevention**: Skips creation if an open Auto-Bug already exists for the same project + failure step
   - **Failure RCA** (on ticket failure):
     - `FailureRCAService.analyze_and_act()` runs as fire-and-forget task
     - Auto-classifies failure as project/factory/environment issue
     - On `factory_issue`: auto-creates evolution ticket for self-repair
   - Updates ticket status (PROCESSING → COMPLETED/FAILED/REGISTERED for retry)
   - Cleans up workspace

2. **AI Provider**:
   - **Claude Service** (`app/services/claude_service.py`): Uses `claude` CLI
   - Returns stdout text response (not JSON parsing)
   - Simple success criteria: stdout response exists (non-empty)
   - **Project Structure Integration**:
     - Loads `project_structure.md` from git repository (if exists)
     - If structure exists, inject it into AI prompt for context
     - The ticket AI keeps the document current in its **own** commit; there is **no** post-commit regeneration phase (`bootstrap_project_structure` only creates it when absent — see [Project Structure Caching](isolated-workspaces.md#project-structure-caching) for the measurement that removed it)
     - Structure file location: `{repo_root}/project_structure.md`
   - **Project Documents Integration**:
     - Before ticket execution: `analyze_and_summarize_documents()` extracts ticket-relevant info
     - After ticket completion: `update_documents_from_changes()` updates docs based on commit changes
     - Automatic document updates:
       - Detects API/model/database changes in commit
       - Updates API specs, ERD, feature specs accordingly
       - Commits updated documents back to git repository
     - Documents directory: `{repo_root}/documents/` (API spec, database schema, feature spec .md files)
     - Both structure and documents updates committed together in single commit
     - Only ticket-relevant portions are extracted/updated to minimize token usage
   - **Prompt Template System**:
     - **Location**: `app/prompt_templates/` directory
     - **Purpose**: Modular, reusable prompt components to reduce token usage and improve maintainability
     - **Templates** (Mobile - Flutter/React Native):
       - `base_ticket_execution.md`: Core instructions for all tickets (Git rules, result format)
       - `tech_stack_guide.md`: Technology stack selection rules (loaded for FE/Fullstack only)
       - `platform_setup_guide.md`: Flutter/React Native platform setup (loaded for mobile projects only)
       - `ui_testing_guide.md`: UI semantic identifier guidelines for mobile (Semantics.identifier, testID)
       - `ui_overflow_guide.md`: Dynamic overflow fix instructions (loaded only when overflow detected)
       - `test_failure_guide.md`: Mobile test failure analysis guide
     - **Templates** (Web - Next.js):
       - `ui_testing_guide_web.md`: UI semantic identifier guidelines for web (data-testid)
       - `test_failure_guide_web.md`: Web test failure analysis guide
     - **Benefits**:
       - Conditional loading: Only relevant templates are included per ticket (50% token reduction)
       - Easy maintenance: Edit templates without touching Python code
       - Templates loaded fresh from disk on every use (no caching)
       - Variable substitution: Dynamic values (e.g., `{overflow_px}`) can be injected into templates
     - **Usage**: `_load_template(template_name, **kwargs)` method in AI service classes

3. **Status Tracking**:
   - `_processing_ticket_ids`: Set of currently processing ticket IDs
   - `_active_tasks`: Set of asyncio tasks for concurrency control
   - Recovery mechanisms:
     - **Startup recovery**: Reset stuck PROCESSING tickets to REGISTERED (`recover_stuck_tickets()`)
     - **Hourly health check recovery**: Re-register all FAILED tickets to REGISTERED after confirming Claude CLI is responsive (`recover_failed_tickets()`)

## 티켓 선점 — 실행기 인스턴스가 둘 이상일 때 (2026-09-28)

`app/services/ticket_claim.py`. **이 절은 위 본문과 달리 CLAUDE.md 에서 옮겨온 것이 아니라 새로
추가된 동작이다.**

### 문제

선택 루프는 `REGISTERED` 를 읽고 → 판단하고 → `PROCESSING` 을 썼다. 한 프로세스에서는
`_process_pending_lock` + `_processing_ticket_ids` 가 그 사이를 막지만 **인스턴스가 둘이면
같은 티켓이 두 번 실행된다** — 같은 브랜치에 두 번 커밋하고, 진 쪽의 작업은 push 에서 폐기된다
(#3105/#3111 과 같은 모양인데, 상대가 남이 아니라 자기 자신이다). 즉 워커를 늘리지 못하게 만드는
것은 자원이 아니라 이 순서였다.

### 세 조각

1. **조건부 UPDATE 가 선점이다.** `UPDATE … SET status='PROCESSING', executor_owner=:owner,
   lease_expires_at=NOW()+lease WHERE id=:id AND status='REGISTERED'` → `rowcount` 가 승패다.
   **지는 것은 정상**이고(다른 인스턴스가 빨랐거나 티켓이 REGISTERED 를 떠났다) 건너뛴다.
   ⚠️ ENUM 은 멤버 **이름**(대문자)으로 저장되므로 리터럴도 `'REGISTERED'` 여야 한다.
2. **결정 구간만 잡는 짧은 advisory lock** (`GET_LOCK('factory_ticket_claim', 0)`). 저장소 직렬화
   ("(repo, branch) 당 하나")는 **여러 행에 걸친 판단**이라 한 행의 WHERE 절에 담을 수 없다.
   락은 고르는 밀리초 동안만 잡고 **티켓 실행 동안은 잡지 않는다** — 그래서 처리량에 영향이 없다.
   못 잡으면 이번 tick 을 넘긴다(다음 5초에 다시 온다). MySQL 세션 스코프라 인스턴스가 죽으면
   연결과 함께 풀린다 = 큐가 막히지 않는다. `GET_LOCK` 이 없는 DB 면 True 로 떨어져 **예전
   단일 인스턴스 동작**이 된다.
3. **임대(lease)**. 클레임은 만료돼야 한다. 워커가 티켓 도중 죽으면 그 행은 영원히
   `PROCESSING` 이고, 재기동 복구는 답이 못 된다 — **다른 인스턴스의 살아 있는 티켓을 되돌리면
   같은 이중 실행이 반대 방향으로 재현된다.** 그래서 소유자가 `lease_expires_at` 을 갱신하고
   (`FACTORY_TICKET_LEASE_SECONDS` 기본 300s, 갱신 주기는 그 1/3), 만료된 클레임만 회수한다.
   회수 규칙은 재기동 복구와 같다: 커밋이 없으면 `REGISTERED` 로 되돌리고, **이미 push 했으면
   `COMPLETED`** (재실행하면 커밋이 중복된다).

`recover_stuck_tickets()` 도 그에 맞춰 좁혔다 — 자기 클레임, 클레임 컬럼이 없던 옛 행, 만료된
클레임만 건드리고 **남의 살아 있는 클레임은 놔둔다**(`recoverable_on_startup`).

⚠️ **"이미 push 했으면"은 DB 의 `commit_hash` 로만 안다 — 그래서 push 직후 바로 커밋한다.**
예전에는 `commit_hash` 가 메모리에만 있다가 문서 캐시 갱신(`update_documents_from_changes`,
모델 호출이라 수 분) 뒤 마지막 `db.commit()` 에서야 DB 에 닿았다. 그 사이에 죽으면 원격엔 커밋이
있는데 복구·회수가 NULL 을 보고 처음부터 다시 실행해 **같은 내용의 커밋이 중복**됐다. 지금은
publish 가 성공하면 `if success and commit_hash: await db.commit()` 로 해시·URL·작업 요약
(`solution`)을 먼저 남기고(상태는 PROCESSING 그대로), COMPLETED 전이는 원래 자리에서 한다.
남는 틈은 push 와 이 커밋 사이(일반 push 는 밀리초, 팩토리는 PR 생성 gh 호출까지라 초 단위)와 **모델이 실행 도중 직접 push 한 경우**(`ai_self_commit`)
뿐이다. Tests: `tests/test_push_recorded_early.py` (실행 하네스가 없어 소스 구조 검사).

⚠️ **그 남은 틈은 원격에 물어 닫는다 (`push_probe.py`).** 기록된 해시 없이 끊긴 티켓
(`PROCESSING`, `commit_hash` NULL, 임대 만료)을 재등록하기 전에, 그 프로젝트 브랜치를 임시 bare
저장소로 `--depth=50` fetch 해서 **이번 실행의 선점 시각**(`tickets.claimed_at`) 이후에 커밋된 이
티켓의 커밋(`[Ticket #N]` 제목 또는 `commit_only` 의 `Ticket #N` 꼬리 줄, Revert 제외)을 찾는다.
선점 시각 이전 커밋은 보지 않는다 — 완료 후 사람이 재등록한 티켓이 지난 실행의 커밋으로 "완료"가
되면 안 된다. 시각은 `UNIX_TIMESTAMP(claimed_at)` 로 DB 가 epoch 로 주고(naive DATETIME 을
파이썬 TZ 로 읽지 않는다), 커밋 시각과의 시계 오차 여유는 120초다.

**찾은 커밋이 무엇을 뜻하는지는 커밋 메시지가 아니라 우리 행이 정한다.** 모델이 메시지를 쓰고,
우리 형식을 흉내낼 수 있기 때문이다(리뷰 지적: `[Ticket #7] WIP\n\nTicket #7` 로 중간 저장하면
메시지로는 실행기 커밋과 구별되지 않는다). 그래서 모델 실행이 돌아온 순간 `model_finished_at` 을
**git 커밋 전에** DB 시계(`NOW()`, `claimed_at` 과 같은 시계)로 커밋하고, 변경 없음 강제 재시도가
모델을 다시 돌리는 동안은 NULL 로 되돌린다(재리뷰 지적: 표시가 찍힌 채 재시도 중 WIP 를 push 하고
죽으면 완료가 됐다). "끝난 작업"은 표시가 있고 **찾은 커밋이 그 뒤(여유 5초)에 만들어진** 경우뿐이다
— 모델이 끝나기 전에 올린 WIP 는 실행이 끝까지 갔어도 실행기의 마지막 push 가 빠졌을 수 있다. 여유를
작게 둔 대가: DB 시계가 git 호스트보다 5초 넘게 빠르면 진짜 실행기 커밋도 "도중"으로 읽혀 FAILED
(사람 확인)가 된다 — 중복이 아니라 보수 쪽으로 틀린다. ⚠️ **커밋 시각은 모델이 정할 수 있는 값이다**
(`GIT_COMMITTER_DATE`, 3차 리뷰 재현). 판정 시점보다 미래인 시각(여유 120초 초과)은 정직한 커밋에
불가능하니 거부하지만, 모델이 "자기가 끝난 뒤 ~ 지금" 사이로 맞춰 둔 WIP 는 못 거른다 — 끝까지 닫으려면
push 전에 push 할 SHA 를 DB 에 남겨야 하고, 이 변경은 그것을 하지 않는다. `model_finished_at` 쓰기는
자기 소유의 PROCESSING 행에만 한다(임대를 넘겨받은 새 실행의 행에 옛 실행이 찍지 않게).
보수적 오판 하나 더: 실행기가 **채택한 모델 자기 커밋**(`is_ai_self_commit`)을 push 한 직후 기록 전에
죽으면, 그 커밋은 모델 실행 도중(표시 전)에 만들어졌으므로 끝난 작업인데도 FAILED(사람 확인)가 된다.

| 원격 | `model_finished_at` | 티켓 |
|---|---|---|
| 이번 실행의 커밋 있음, 모델이 돌아온 뒤 | 있음 | **COMPLETED** + 찾은 해시 — 모델이 끝난 뒤의 커밋이 그 결과다 |
| 이번 실행의 커밋 있음 | 없음, 또는 커밋이 그보다 앞 | **FAILED**, `failure_kind=self_pushed_unfinished` — 모델이 실행 **도중** push 하고 계속 일하다 끊겼다. 다시 돌리면 중복, 완료로 치면 반쯤 된 변경이 완료로 굳는다. 매시 자동 재등록에서 빠지고(`_NO_AUTO_RETRY_FAILURE_KINDS`), 버그 루프·교훈에서는 시도로 치지 않는다(`_NON_ATTEMPT_FAILURE_KINDS` — 끊긴 건 인프라다). 사람이 본다 |
| 없음 | — | REGISTERED (예전 동작) |
| 알 수 없음 (fetch 실패, 또는 50개가 전부 선점 이후라 더 아래를 못 봄) | — | **보류**: PROCESSING 그대로 임대만 300초 늘리고 만료되면 다시 묻는다. 선점 후 2시간이 지나도 모르면 재등록(영원히 묶어 두는 것이 중복 한 번보다 나쁘다). 보류 중엔 그 (저장소, 브랜치)가 점유로 보이고 immune 의 정체 경보에서도 빠진다 |

**선점은 이전 실행의 기록을 지운다** (`CLAIM_SQL`: `commit_hash`·`commit_url`·`model_finished_at`
= NULL, `claimed_at` = NOW()). 남아 있으면 재등록된 티켓이 push 전에 끊겼을 때 복구·회수가
`commit_hash IS NOT NULL` 을 보고 원격에 묻지도 않고 COMPLETED 로 바꾼다(리뷰 지적 — 위 FAILED
사유가 "재등록하라"고 권하는 바로 그 경로). 실행 중에는 화면의 커밋 링크가 비고, push 하면 새로 찬다.
⚠️ 그래서 재등록한 실행이 커밋 없이 끝나면(no_code_change 등) **이전 실행의 커밋 링크는 티켓 행에서
사라진다** — 그 커밋은 저장소와 실행 로그(`Changes pushed to repository`)에만 남는다.

🔴 **원격 조회는 트랜잭션 밖, 선택 tick 밖에서 한다.** 첫 버전은 회수 UPDATE 를 연 채 행마다 fetch
했는데, `tickets` 에 status 로 시작하는 인덱스가 없어 그 UPDATE 가 전 행을 스캔하고 REPEATABLE
READ 에서 **맞지 않은 행까지 잠근 채** fetch 를 기다렸다 — 리뷰가 일회용 MySQL 에서 재현: 0행만
맞아도 다른 티켓의 임대 갱신·선점이 `Lock wait timeout`. 갱신이 실패하면 갱신 루프가 멈추고
(`_renew_lease_until_done`) 살아 있는 티켓의 임대가 만료된다. 재리뷰가 같은 일회용 MySQL 에서 새
경로를 돌려 원격 조회 18초 동안 다른 티켓의 갱신 0.01초·선점 0.0초를 확인했다. 지금은 `reclaim_expired_leases` 가
push 된 행 완료 + 후보 읽기만 하고 **항상 커밋해 트랜잭션을 닫은 뒤** 후보를 돌려주고, 선택 루프는
그것을 `_resolve_abandoned_in_background` 로 넘긴다(인스턴스당 판정기 하나, 진행 중이면 다음
tick 에 다시 넘긴다; 판정기가 예외로 끝나면 `[Claim] resolving abandoned rows failed` 를 남기고 행은
만료된 채라 다음 tick 에 다시 넘어간다. 셧다운 때 판정기를 취소하지 않으므로 fetch 도중 프로세스가
죽으면 `/tmp/factory-push-probe-*` 임시 bare 저장소가 남을 수 있다 — 크기는 depth 50 fetch 하나다). 판정기(`resolve_abandoned`)는 열린 세션 없이 원격을 묻고, 행마다 짧은
트랜잭션에서 `_ABANDONED_ROW` 가드가 붙은 UPDATE 하나만 한다 — 그 사이 주인이 살아났거나 취소됐거나
다른 인스턴스가 먼저 정했으면 0행. 행 하나에 git 명령 셋(각 60초 상한)이라 원격이 죽어 있으면
최악 약 3분/행이 걸리지만 선택은 멈추지 않는다. **재시작 복구도 직접 묻지 않는다** — 느린 원격이
기동을 붙잡지 않게, 해시 없는 자기 행은 임대를 만료시켜(`EXPIRE_FOR_PROBE_SQL`) 첫 tick 의 회수에
넘긴다(그래서 기동 직후 몇 초 PROCESSING 으로 보인다). 그 UPDATE 는 읽은 그 선점(`claimed_at =
:claimed_at`)에만 건다 — 그 사이 다른 인스턴스가 다시 선점했으면 그 살아 있는 임대를 만료시키지 않는다. 실행기가 잠겨 있으면 tick 이 돌지 않아
그동안은 판정도 미뤄진다.

안 보는 것: 팩토리 자신(PR 브랜치로 나가고, push 됐어도 PR 이 없으면 "끝"이 아니다), 선점 시각이
없는 옛 행, 표식 없는 자기 커밋(#2798 의 `Fix: … (#2798)`) — 셋 다 예전처럼 재등록. 원격에서 찾아
완료로 바꾼 티켓은 `commit_url`·작업 요약이 비고 완료 시점의 후속(부모 스키마 티켓 생성 등)이
돌지 않는다 — `commit_hash` 가 있는 행을 복구가 완료로 바꾸는 기존 경로와 같다. `pull --no-rebase`
로 merge 해 push 한 경우 기록되는 해시는 원격 HEAD(merge 커밋)가 아니라 그 아래 이 티켓의 커밋이다.
저장소 URL 이 `-` 로 시작하면 묻지 않고(UNKNOWN), URL 은 `--` 뒤에 넘긴다 — 리뷰가
`--upload-pack=…` 로 명령 실행을 재현했다(같은 싱크가 `_clone_repo` 에도 있지만 이 경로는 사람 조작
없이 자동으로 돈다). Tests: `tests/test_push_probe.py` (판정 표, 실제 git 원격·merge, 트랜잭션
경계, 기동 넘김, 실행기 연결).

🔴 **세대 번호 차단 — 선점을 잃은 옛 실행은 아무것도 쓰지 못한다 (`run_fence.py`).** 선점마다
`tickets.run_generation` 이 1 오르고(`CLAIM_SQL`), `claim_ticket` 은 그 번호(≥1)를 돌려준다. 그
번호가 실행의 신분이다(ContextVar `run_fence.current_run`, 실행 태스크 안에서만). 예전 구멍(재시작
노트 문제 3): 임대 갱신이 예외 한 번에 영구히 멈추고, 갱신이 멈춰도 실행은 계속돼, 임대가 만료돼
재등록·재선점된 티켓을 옛 실행이 덮어썼다(상태·해시, 그리고 새 실행이 일하는 브랜치에 push).

- **DB 쓰기**: 실행 세션의 `before_commit` 훅이 그 행을 `FOR UPDATE` 로 읽어 세대가 다르면 커밋을
  거부한다. 행 잠금이 커밋까지 가므로 확인과 쓰기 사이에 선점이 끼지 못하고, 실행 경로의 커밋
  20여 곳을 하나씩 고치지 않아도 전부 막힌다. 거부는 `RunSuperseded` — **BaseException** 이다:
  실행 경로의 넓은 `except Exception`(캐시 갱신·리뷰·교훈)이 삼키고 이어 가면 안 되고, 다음
  커밋도 어차피 다시 거부된다. `_process_ticket_by_id` 가 잡아 롤백하고 일지에 `superseded` 를
  남긴다 — 실패로 쓰지 않는다(그 행은 새 실행의 것이다). 작업공간은 `finally` 가 그대로 치운다.
- **DB 밖 동작**(push, 캐시 push, 팩토리 PR): 직전에 `still_current()`. DB 밖이라 원자적일 수는
  없지만 창은 push 한 번이다. 세대를 못 읽으면 "옛 실행"으로 친다(하지 않는 쪽).
- **임대 갱신**: `RENEW_SQL` 에 `run_generation = :generation`. 오류는 다음 주기에 다시 하고(멈추지
  않는다), "더 이상 내 것 아님"일 때만 끝낸다 — 그때 세대가 바뀌었으면 **옛 실행을 멈춘다**
  (`_stop_superseded_run`: 모델 프로세스 취소 + 태스크 취소). 세대가 그대로면(완료·취소·스스로 재등록)
  갱신만 끝낸다.
- **실행 일지** (`ticket_run_events`): 세대별 `intent`/`done` 행 — `model`, `commit`(로컬 SHA),
  `push`(push 직전 **정확한 SHA**, rebase/merge 뒤), `complete`, `run/superseded`. 별도 짧은
  트랜잭션이고 실패해도 티켓을 실패시키지 않는다. 세대로 묶여 있어 옛 실행은 자기 이야기만 쓴다 —
  차단이 필요 없다. 일지는 바깥 세계의 사실이 아니라 **무엇을 찾아야 하는지**다: `push_probe` 는
  이번 세대의 push 의도 SHA 가 원격에 있으면 표식·시계 없이 완료로 정한다(`intended`). 그래서
  커밋 시각 위조, 채택한 모델 자기 커밋을 FAILED 로 잘못 보내던 보수적 오판이 둘 다 닫힌다 —
  의도를 남기기 전에 끊겼거나 의도한 SHA 가 원격에 없으면 위의 표식·시각 판정으로 돌아간다.
  Tests: `tests/test_run_fence.py` (실제 SQLAlchemy 세션·실제 git), `tests/test_push_probe.py` 의
  의도 SHA 절.

- **리뷰(MySQL 8 실측) 뒤 보강**: 거부할 때 그 자리에서 드라이버 연결의 트랜잭션을 끝낸다
  (`_release` — 세션 롤백은 훅 안에서 불가 `IllegalStateChangeError`, 그리고 세션 롤백은 작업공간
  `rmtree` 뒤에야 와서 그동안 새 실행의 갱신·모든 인스턴스의 회수가 1205 로 끝났다). 세대 읽기
  실패는 1·2·4초 재시도 후에야 "옛 실행"으로 친다(순단 한 번에 push 직전 실행을 끝내 모델 비용을 다시
  치르던 것). DB 밖 부수효과 — 실패 처리(`_set_ticket_failed_if_not_canceled`: canary·교훈·실패
  메일·RCA), 재시도 소진 재등록, 완료 블록(canary·교훈·`[Source Schema]` 티켓), 작업공간 단계의
  실패 메일 — 앞에도 세대 확인을 둔다(커밋 차단이 닿지 않는 경로). 스스로 끝난 실행은 이전 세대의
  일지를 지운다(`prune`, 티켓당 한 실행분).

### 끊긴 실행 이어 가기 (`ticket_resume.py`, 기본 off — `FACTORY_TICKET_RESUME=on`)

예전엔 끊긴 실행이 늘 처음부터였다(25분째 끊긴 30분짜리 티켓은 25분을 다시 쓴다). 세 조각이 함께여야
성립한다 — 대화만 이어 가면 대화가 기억하는 수정이 새 클론에 없어 오히려 해롭다.

1. **작업공간 스냅샷** (`Snapshotter`): SDK 도구 중 파일을 바꿀 수 있는 `run`·`write_file`·
   `edit_file` 이 끝날 때마다, **모델이 결과를 받기 전에** 작업 트리를 이 실행 전용 인덱스로 커밋해
   (모델의 인덱스·HEAD 는 그대로) **스냅샷 저장소**의 참조
   `refs/factory/<팩토리 이름공간>/t<ticket>/g<세대>` 로 force-push 한다. 저장소는 기본이 이 팩토리가 소유한
   로컬 bare 저장소 `~/.factory/snapshots.git`(첫 스냅샷 때 만들고 얕은 push 수신을 켠다 — 작업공간이 depth 1
   클론이다)다: Temporal(서버 DB)·LangGraph/DBOS(Postgres 체크포인터)·OpenHands(persistence dir) 처럼
   **상태는 오케스트레이터 소유 저장소에** 두고 사용자의 저장소에는 두지 않는다. 첫 버전은 프로젝트 원격에
   올렸다 — 중간 파일이 남의 GitHub 로 나가고, 도구 호출마다 push 하고, GitHub 가 사용자 정의 참조를
   받는지도 확인 못 한 채였다. `FACTORY_SNAPSHOT_STORE`(git 이 위치를 읽는 규칙대로 가른다,
   `classify_store`): 비우거나 절대 경로·`~/…`·`file://…` → 그 로컬 저장소(쓸 때마다
   `receive.shallowUpdate` 를 켠다 — 손으로 만든 저장소도), `scheme://…`·`host:path`(user 유무 무관) → 여러
   호스트가 함께 쓰는 공유 저장소(⚠️ 그 저장소에 `git config receive.shallowUpdate true` 가 필요하다 — 없으면
   모든 push 가 "shallow update not allowed" 로 거부되고 로그가 이 설정을 가리킨다; 모든 인스턴스가 같은 URL
   을 봐야 서로의 실행을 이어 간다), `origin`(대소문자 무관) → 프로젝트 원격(옛 동작). **상대 경로는 받지
   않는다** — 저장소는 팩토리 프로세스의 cwd(자기 체크아웃) 기준으로 생기고 push 는 작업공간 기준으로 찾아
   어긋났다(리뷰) — 그때는 경고 후 스냅샷을 끈다. 로컬 저장소는 이 호스트의 인스턴스만 본다(지금은 한 대). 어느
   쪽이든 프로젝트 브랜치가 아니다(배포·CI 가 안 돌고 push_probe 가 결과로 착각하지 않는다). ⚠️ **용량**:
얕은 작업공간은 저장소가 이미 기준점 트리를 갖고 있다는 걸 모르므로, **티켓마다 첫 스냅샷이 기준점 트리를
통째로 보낸다**(리뷰 실측: 6MB 트리에서 티켓당 +6MB, 같은 티켓의 다음 스냅샷은 +12KB). 중복은 재압축 때
합쳐진다 — 그래서 스윕이 팩토리 소유 저장소를 지울 것이 없어도 **매시 `gc`** 한다(자동 gc 는 pack 50개를
기다려 최고점이 저장소 크기 ×50 까지 갔다). 최고점 ≈ 한 시간에 처리한 티켓 수 × 트리 크기. 결과보다 먼저 올라가므로 모델이 작업
   트리에 한 일은 스냅샷에 있다 — 예외는 아래 비밀 파일 패턴(일부러 뺀다), 모델이 `git stash` 한 변경,
   중첩 저장소. 트리가 그대로면 다시 올리지 않고, 옛 실행(세대 차단)이면 올리지 않는다. 부모는 그
   실행의 클론 기준점이다. 인덱스 파일은 실행 내내 하나를 쓴다(처음 한 번 기준점으로 채움) — 매번 빈
   인덱스면 `run` 마다 트리 전체를 다시 해시했다(리뷰: 2만 파일에서 0.75초/회, 지금은 첫 회 2.1초 뒤
   0.11초). ⚠️ **노출 범위는 최종 커밋보다 넓다**: `.gitignore` 는 따르지만(`node_modules` 안 감),
   모델이 나중에 지울 중간 파일과 `.gitignore` 밖의 파일도 스윕 전까지 스냅샷 저장소에 남는다(기본 로컬
   저장소면 이 호스트 밖으로 나가지 않는다). 그래서 비밀
   파일 패턴(`.env`, `.env.*`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `*.p12`,
   `credentials*.json`)은 스냅샷에서 뺀다(`SECRET_EXCLUDES` — 완전한 목록이 아니다: `.envrc`·`.npmrc`
   같은 것은 잡지 못한다; 이미 추적 중인 파일은 기준점 내용 그대로 남아 복원 때 지워지지 않는다).
2. **모델 대화**: 실행 phase 마다 세션 id 를 미리 정해(`ClaudeAgentOptions.session_id`) 일지에
   `model/intent {session_id, snapshots}` 로 남긴다. 대화 기록은 호스트 CLI 가
   `<CLAUDE_CONFIG_DIR|~/.claude>/projects/<작업공간 경로>/<id>.jsonl` 에 두는데, 작업공간 경로는
   티켓의 모든 실행에서 같다(`…/ticket_<id>/main`).
3. **판정은 일지로** (`decide`, 순수 함수 — 이전 세대가 남긴 것만 본다, 행 상태가 아니다):

| 이전 세대가 남긴 것 | 이번 실행 |
|---|---|
| `run/done ended`(완료·실패·재등록으로 스스로 끝남), `complete`, `push/done` | 처음부터 — 사람이 실패 티켓을 재등록하면 새 시도여야 한다 |
| 모델 시작 전에 끊김 | 처음부터 (살릴 것이 없다) |
| `model/done` + 최종 스냅샷 | **`after_model`**: 최종 트리 복원, 모델을 건너뛰고 일지의 작업 요약으로 커밋·push |
| `model/intent`(스냅샷 켜짐) + 대화 기록 있음 | **`mid_model`**: 마지막 스냅샷 복원 + 같은 대화를 `resume` 으로, 짧은 계속 지시(`CONTINUE_PROMPT`) |
| 위와 같은데 대화 기록 없음 | 복원한 변경을 둔 채 **새 대화**, "이전 실행의 변경이 복원돼 있다"는 안내(`RESTORED_NOTE`) |
| 실행 중 스냅샷을 안 찍던 실행(CLI 실행기·볼륨 전송) | 모델 도중이면 처음부터 — 디스크가 대화와 맞을 수 없다. 모델이 끝난 뒤라면 `after_model` 은 된다: 모델 종료 시점의 최종 스냅샷은 호스트 작업 트리에서 찍는다(볼륨은 패치가 적용된 뒤) |
| 직전 실행이 이미 이어 가기였다 | 처음부터 (연속 1회 — 이어 가기에서 다시 죽는 크래시가 반복되지 않게) |

**"스스로 끝남"은 그 상태를 바꾸는 flush 안에서 기록한다**: 실행 세션의 `before_flush` 훅이 행이
PROCESSING 을 떠나는 것을 보면 `run/done ended` 를 같은 flush(= 같은 트랜잭션)에 넣는다 — 같이
커밋되고 같이 롤백된다(리뷰 MySQL 8 확인). 작업공간 rmtree 뒤에 남기던 때는, 충돌·타임아웃으로 스스로
재등록한 티켓을 그 사이 다른 인스턴스가 선점하면 끊긴 실행으로 보고 이어 갔다. `before_commit` 이 아니라
`before_flush` 인 이유: 상태 대입과 커밋 사이의 명시적 `flush()`·autoflush 가 변경을 먼저 내보내 버리면
아무도 못 봤다. "기록함" 표시는 그 트랜잭션이 커밋된 뒤에만 세운다(롤백되면 다시 쓴다).
조정으로 끝난 행(원격에서 찾아 COMPLETED/FAILED, 해시가 있어 COMPLETED, 기동 복구의 COMPLETED)과
사용자 취소도 끝난 것으로 기록한다 — 회수의 "해시가 있어 COMPLETED"는 잠금 없이 후보 id 를 읽고 행마다
기본키로 갱신·기록한다(일괄 `INSERT…SELECT`/`UPDATE` 는 status 로 시작하는 인덱스가 없어 전 행을 잠가,
두 인스턴스의 tick 이 서로 교착했다 — 리뷰 실측 8초에 1213 이 31건) — 나중에 사람이 재등록하면 새 시도다. `superseded`(선점을 빼앗김)는
끊긴 것으로 친다. 연속 이어 가기 판정은 `resume` 행이나 `model/intent` 의 `resumed_from` 둘 중
하나로 본다(한 행을 잃어도 반복하지 않게). **복원**은 스냅샷 − 그 기준(부모)의 diff 를 **새 클론
위에** 얹는다(`git apply`, 안 되면 `--3way`) — 그 사이 브랜치가 움직였어도 남의 변경을 되돌리지
않는다. 안 맞으면 `reset --hard` + `clean` 으로 갓 받은 클론 그대로 돌아가 처음부터. 복원은 일지의
SHA 가 아니라 **참조의 최신**을 쓴다(참조는 결과 전에, 일지는 그 뒤에 쓰이고 실패해도 조용하다 —
대화와 맞는 것은 참조다 — 일지에 스냅샷 행이 없어도 참조가 있으면 복원한다). `resume` 이 바로
실패하면(예외, 또는 **이번 호출의 도구 호출 0회**로 실패 — `num_turns` 는 이어 간 대화의 앞선 턴까지 셀
수 있다) 새 대화로 한 번 더 — 복원한 변경은 둔 채.

**참조 정리**: 실행이 스스로 끝나면 그 티켓의 참조를 **자기 세대 이하만** 지운다(그 사이 선점한 후속
실행의 참조는 남긴다). 그것이 못 닿는 경로(조정으로 끝남, 정리 전 크래시, 티켓 삭제, 스위치 off,
삭제 실패)는 매시 :23 의 스윕(`sweep_refs`, 스위치와 무관하게 돈다)이 지운다 — 아직
PROCESSING/REGISTERED 인 티켓의 참조는 **세대와 무관하게** 남긴다(`stale_refs`): `decide` 는 일지를
남긴 가장 최근의 이전 세대에서 이어 가므로 그것이 직전 세대라는 보장이 없다(리뷰: "현재−1" 기준 스윕이
막 복원할 참조를 지웠다). 참조 이름의 **팩토리 이름공간**(`FACTORY_RESUME_NAMESPACE`, 없으면 팩토리 DB 의 `platform_secrets` 에
한 번 저장한 무작위 8자 — DB 주소 해시는 로컬 팩토리 둘이 겹치고 `localhost`/`127.0.0.1` 표기로 한 팩토리가
갈라졌다, 리뷰)은 같은 원격을 쓰는 다른 팩토리(노트북과 서버)의 참조를 서로 지우지 않게
한다 — 티켓 id 는 DB 마다 다르다. 겹치더라도 복원은 스냅샷 커밋의 제목(`factory snapshot t<id> g<세대>`)과
기준점이 일지와 맞을 때만 한다. 원격 목록을 못 읽으면 "지울 것 없음"이 아니라 그 원격을 건너뛴다.
남의 이름공간 참조는 지우지 않는다(그 팩토리의 스윕 몫). ⚠️ `FACTORY_RESUME_NAMESPACE` 를 줄 거면 **한 팩토리의 모든
인스턴스에 같은 값**으로 — 일부에만 주면 한 팩토리가 둘로 갈라져 서로의 스냅샷을 못 찾는다. 스윕은 이름공간을
**읽기만** 한다(한 번도 스냅샷을 찍지 않은 팩토리 DB 에는 행을 만들지 않는다). 이 이름공간 형식 이전의 참조
(`refs/factory/t<id>/…`)는 스윕이 보지 않으니 있으면 손으로 지운다(`git push <원격> :<참조>` — 개발 중 실측분은 지웠다).

세대 차단 쪽 남은 한계: 7초(1·2·4초 재시도)를 넘는 DB 장애 중 push 직전에 걸리면 그 실행은 옛 실행으로
멈춘다(그 길이의 장애면 다음 커밋도 실패한다). db_operation 의 dev DB 쓰기(`db_ops_service.execute`,
CSV `bulk_insert`) 앞에도 세대 확인이 있다 — 비멱등 SQL 이 두 번 반영되지 않게.

꺼져 있으면 스냅샷도 이어 가기도 없다(`_prepare_resume` 이 아무것도 하지 않는다). 기본 로컬 저장소면 켜도
바깥으로 나가는 것이 없다(로컬 push — 티켓의 첫 스냅샷은 트리 전체라 저장소 크기만큼, 이후는 변경분만). `origin`·공유 URL 로 바꾸면 도구 호출마다 원격
push 가 생긴다 — GitHub 가 `refs/factory/*` 같은 사용자 정의 참조 push 를 받는지는 실측하지 않았다. 스윕은
저장소 단위로 돈다(로컬이면 모든 프로젝트에 하나). **팩토리 소유 로컬 저장소만** 매시 `gc` 한다 —
`--prune=now` 가 아니라 git 기본 유예(2주): 진행 중인 티켓의 스냅샷 push 와 겹친 `--prune=now` 가 그 push 가
쓸 객체를 지워 저장소를 깨뜨렸다(리뷰 재현: 이후 같은 기준점의 push 121/127 실패; 기본 gc 로는 push 1268회·
gc 223회에 손상 0). 유예는 pack·객체의 mtime 기준이라 경합 창이 아주 좁아질 뿐 0 은 아니다. `origin` 모드에서는 참조만 지우고 gc 하지 않는다(그건 프로젝트 자신의 저장소다). 스윕은
scheduler 역할에서만 돌므로, 다른 호스트 워커가 각자의 로컬 저장소를 쓴다면 그 저장소는 청소되지 않는다 —
여러 호스트면 공유 URL 저장소로. 이 전환 이전에 프로젝트 원격에 올라간 `refs/factory/*` 는 스윕이 보지
않는다(복원 시도는 참조가 없어 처음부터로 끝난다) — 있으면 손으로 지운다. `mid_model`
은 SDK 실행기 + bind 전송에서만(볼륨 전송은 작업 트리가 끝까지 도커 볼륨 안, CLI 실행기는 도구 훅이
없다), `after_model` 은 모든 실행기·전송에서 된다(최종 스냅샷은 호스트 작업 트리에서 찍는다).
Tests: `tests/test_ticket_resume.py` (판정 표, 실제 git 스냅샷·복원·충돌·정리, sdk_phase 연결,
도구 훅 순서, 실행기 연결).

컬럼 5개(`tickets.executor_owner`, `tickets.lease_expires_at`, `tickets.claimed_at`, `tickets.model_finished_at`, `tickets.run_generation`)는 `database.py` 의
`_COLUMN_MIGRATIONS` 가 기동 시 멱등하게 붙인다. 워커 이름은 `FACTORY_WORKER_ID`(플리트가 이름을
주는 경우) 또는 `host:pid`.

### 실측 (2026-09-28, 로컬 인스턴스 2개 + 같은 MySQL)

`FACTORY_WORKER_ID=worker-A`(:8888) / `worker-B`(:8889), `FACTORY_TICKET_LEASE_SECONDS=60`,
프로젝트 2개(memo-sandbox #245, memo-sandbox2 #246)에 티켓 3건.

- **티켓마다 `claimed by` 는 정확히 한 줄**, 두 로그를 합쳐서도 중복 없음 = 이중 실행 없음.
  3/3 완료(#99074 worker-B, #99075 **worker-A**, #99076 worker-B) — #99074 가 끝나 저장소 레인이
  비자 **다른 인스턴스가 #99075 를 이어받았다**(한 큐를 둘이 나눠 쓴다는 증거).
- 저장소 직렬화가 인스턴스를 넘어 유지됐다: #99074(245)와 #99076(246)은 **다른 저장소라 동시에**,
  #99075(245)는 #99074 와 같은 저장소라 **대기**.
- 임대 갱신 확인: `lease_expires_at` 이 22:41:09 → 22:41:29(20초 주기 = 60/3)로 밀려, 현재
  시각보다 항상 ~60초 앞을 유지했다.
- `executor_owner` 가 DB 에 남아 어느 인스턴스가 무엇을 쥐고 있는지 조회로 보인다.
- post-commit 파이프라인은 **티켓을 실행한 인스턴스와 무관하게** CI 워커가 먼저 잡은 쪽이 돌렸다
  (#99074 → B, #99076 → **A**, 각각 한 번). 플리트에서는 바람직한 분산이지만, 그 중복 방지가
  read-then-insert("활성 CI 요청이 있으면 건너뛴다")라 경합 창은 남아 있다 — 이번 실측에서 중복
  발행은 0건이었다.
- 락 경합으로 tick 을 넘긴 로그는 0건이었다. 두 인스턴스의 5초 tick 이 겹치지 않았고 결정 자체가
  밀리초라 그렇다 — 락은 드문 겹침을 위한 장치다.


⚠️ **`claim lost` 로그는 이 실측에서 나오지 않았고, 그게 정상이다.** advisory lock 이 경합을
UPDATE 앞에서 없애므로 조건부 UPDATE 는 **2선 방어**다(락이 없는 DB, 락 획득 후 티켓이 취소된
경우). 그 경로는 단위 테스트가 지킨다(`tests/test_ticket_claim.py`).

### 이것이 고치지 **않는** 것

- **스케줄러 중복.** 두 인스턴스가 각자 APScheduler 를 돌리므로 CI 워커·브라우저 테스트·코드
  리뷰·(당시의) 가이드 학습 크론이 **두 번** 발화한다. CI 워커의 중복 방지는 "활성 CI 요청이 있으면
  건너뛴다"는 read-then-insert 라 같은 종류의 경합이 한 층 위에 그대로 남아 있다. 워커를 실제로
  늘리려면 스케줄러를 전용 인스턴스로 떼거나 리더 선출이 필요하다 — 다음 작업.
- **`max_concurrent_executors` 는 인스턴스별**이다(3 → 인스턴스 N 대면 전역 3N). 전역 상한이
  필요하면 그것도 DB 로 세야 한다.

## 인스턴스 역할 — 스케줄러는 한 대, 워커는 여러 대 (2026-09-28)

`app/services/instance_role.py`. 선점(위 절)이 큐를 안전하게 나눴지만 **큐 주변의 잡들**은
그대로였다. 인스턴스마다 APScheduler 가 도니 Immune 모니터와 코드 리뷰는 티켓을 두 번 발행하고,
브라우저 테스트는 같은 앱에 E2E 를 두 번 돌리고, CI 워커는 같은 커밋에 CI 요청을 두 번 만든다.

### 분할 기준은 부하가 아니라 멱등성

    FACTORY_ROLE=all         (기본) 한 프로세스가 전부 — 지금까지의 동작. 로컬은 이걸 그대로 쓴다.
    FACTORY_ROLE=scheduler   싱글턴 잡 + 로컬 청소. 플리트에 **정확히 한 대**.
    FACTORY_ROLE=worker      큐 펌프 + 로컬 청소. 몇 대든.

| 그룹 | 잡 | 왜 그 그룹인가 |
|---|---|---|
| 큐 (`worker`, `all`) | `ticket_executor` | 안 돌면 그 워커는 일을 못 받는다 |
| 싱글턴 (`scheduler`, `all`) | `ci_worker`, `claude_health_check`, `factory_apply`, `immune_system`, `browser_test`, `code_review`, `question_watchdog`, 첨부 정리 2건, `prod_health_monitor` | 티켓·빌드·알림을 **만든다** — 두 번 발화하면 중복이 곧 산출물이다 |
| 로컬 (**모든 역할**) | `subprocess_tmp_cleanup` | *이 기계*의 임시물을 쓴다. 스케줄러에게 맡기면 워커 디스크가 영영 쌓인다(하루 약 800MB) |

⚠️ **CI 워커는 일부러 싱글턴이다.** 단위 테스트·빌드라는 무거운 일이라 플리트에서는 나누고 싶지만,
"이 프로젝트에 활성 CI 요청이 있나?" 판정이 read-then-insert 라 두 인스턴스가 같은 커밋에 요청을
둘 만들 수 있다. 나누려면 티켓과 같은 조건부 UPDATE 클레임이 먼저다. 그때까지는 **맞게 도는 대신
빌드 용량은 한 대 몫**이라는 거래다.

`ci_worker.start()` 도 같은 게이트 안으로 옮겼다 — 그 함수는 `TESTING` 에 멈춘 CI 요청을
`PENDING` 으로 되돌리므로, 워커 인스턴스가 그걸 하면 스케줄러가 **지금 돌리고 있는** 파이프라인을
다시 돌린다.

### 같은 호스트에 여러 인스턴스 — 기동 청소가 형제를 죽이던 문제

기동 시 청소는 "이 기계에 나뿐"이라는 전제로 쓰여 있었다.

- `cleanup_all_workspaces()` 가 **모든** 티켓 워크스페이스를 지웠다 → 형제 인스턴스가 **실행 중인**
  티켓의 클론이 `git`/`npm` 밑에서 사라진다(#2688 의 반쪽 삭제 트리를, 이번엔 종료가 아니라 형제가
  일으킨다). 이제 `ticket_claim.live_claimed_ticket_ids()`(= `PROCESSING` + 임대 미만료)를
  `skip_ticket_ids` 로 넘긴다.
- `sandbox_runner.reap_all()` 이 라벨 `factory.sandbox=1` **전체**를 지웠다 → 형제의 살아 있는 샌드박스
  컨테이너가 죽는다. 컨테이너에 `factory.worker=<id>` 라벨을 붙이고 **자기 것만** 쓸어낸다
  (`all_workers=True` 면 옛 동작 — 이미 사라진 인스턴스의 잔재를 스크립트로 치울 때).

### 실측 (2026-09-28, 한 호스트에 3 인스턴스)

`sched-1`(:8888, scheduler) + `worker-1`(:8889, worker) + 티켓 실행 중 붙인 `worker-2`(:8890, worker).

- 로그가 역할을 그대로 말한다: worker 쪽은 `Ticket Executor scheduled` + `Singleton jobs NOT
  scheduled` + `CI worker and dev batch sync skipped`, scheduler 쪽은 `Ticket Executor NOT
  scheduled: role does not run the ticket queue` + 싱글턴 전부 등록.
- 등록된 잡 집합: worker = `{ticket_executor, subprocess_tmp_cleanup}`,
  scheduler = 싱글턴 8건 + `subprocess_tmp_cleanup`, all = 그 합집합.
- 티켓 #99078 은 **worker-1** 이 잡아 실행했고(28턴/211s/$1.44, 커밋 `cb9166ea`), 그 **post-commit
  파이프라인은 CI 워커를 가진 `sched-1` 이 돌렸다**(단위 테스트 PASS, 빌드 PASS, 스키마 검사 PASS,
  위생 clean). 스케줄러는 큐 잡이 없어 티켓을 잡을 수 없고, 워커는 CI 워커가 없어 파이프라인을
  돌리지 않는다 — 실행과 검증이 다른 인스턴스로 갈렸다.
- 그 티켓이 도는 중에 붙인 worker-2 의 기동 로그:
  `Startup recovery left 1 PROCESSING ticket(s) alone: claimed by another live instance` 와
  `Startup workspace sweep skips 1 ticket(s) with a live claim: [99078]` — 그리고 그 워크스페이스
  디렉터리는 살아남았다. 이 PR 전이라면 그 한 번의 기동이 실행 중인 티켓의 클론을 지웠다.
- ⚠️ 컨테이너 reap 스코프는 이번 런에서 **실행되지 않았다** — `reap_all()` 은
  `FACTORY_SANDBOX_MODE=docker`(1단계 CLI 격리) 에서만 돌고 이 런은 SDK 경로였다. 그 부분은 소스
  레벨 테스트로만 덮인다.

## CI 요청 선점 — 빌드 용량을 인스턴스 수만큼 (2026-09-29)

`app/services/ci_claim.py`. PR #15 는 CI 워커를 스케줄러 한 대에 묶어 뒀다 — 맞게 도는 대신 빌드
용량이 한 대 몫이라는 거래였다. 그 거래를 푸는 조각이 이것이다.

### 두 개의 경합

`ci_test_request` 는 이 시스템의 **두 번째 공유 큐**이고, 티켓 큐가 #14 전에 갖고 있던 모양을 그대로
갖고 있었다.

1. **처리 경합.** `_process_single_request` 의 주석은 "Atomic claim" 이었지만 실제로는 SELECT 후
   쓰기였다 — 두 인스턴스가 같은 행을 집어 **같은 커밋을 두 번 빌드·테스트·리뷰·배포**한다
   (중복 배포가 그중 제일 비싸다). 이제 조건부 UPDATE:
   `UPDATE ci_test_request SET status='TESTING', executor_owner=…, lease_expires_at=… WHERE id=:id AND status='PENDING'`.
2. **생성 경합.** `_check_ticket_completion` 은 "이 프로젝트에 활성 요청이 없으면 만든다"는
   read-then-insert 다. 두 인스턴스가 같은 커밋에 요청을 둘 만들면, 각각은 정확히 한 번 claim 되지만
   파이프라인은 여전히 두 번 돈다. 그래서 **생성 결정**을 advisory lock(`factory_ci_create`, 티켓 선택
   락과 별개라 서로 기다리지 않는다) 안에서 한다.

### 티켓 선점과 한 군데 다르다

회수 규칙에 "이미 push 했으면 COMPLETED" 분기가 **없다**. 티켓에 그 분기가 있는 이유는 커밋을 두 번
만들 수 없기 때문인데, CI 파이프라인은 매번 새 워크스페이스로 클론하므로 **재시작이 안전**하다.
만료된 claim 은 그냥 `PENDING` 으로 돌아간다.

재기동 복구(`_recover_stuck_requests`)도 티켓과 같이 좁혔다 — 자기 claim·claim 컬럼이 없던 옛 행·
만료된 claim 만 되돌리고, **형제가 돌리고 있는 `TESTING` 행은 놔둔다**.

### 역할 이동

`instance_role` 에서 `ci_worker` 를 싱글턴 그룹 → **큐 그룹**으로 옮겼다. 이제 워커마다 파이프라인을
돌리므로 빌드 용량이 인스턴스 수와 함께 늘어난다. `ci_worker.start()` 도 큐 게이트로 옮겼다(그 안의
TESTING 복구가 이제 자기 것만 건드리므로 안전하다). 스케줄러 전용 인스턴스는 CI 를 돌리지 않는다.

인스턴스당 파이프라인 동시 실행 상한(`PIPELINE_CONCURRENCY=2`)은 그대로다 — 그 값은 한 호스트의
CPU/메모리 보호 장치이고, 전역 상한이 아니다. 인스턴스 N 대면 전역 2N 이 된다.

### 실측 (2026-09-29, 스케줄러 1 + 워커 2)

`sched-1`(:8888, scheduler) + `worker-1`(:8889) + `worker-2`(:8890), 프로젝트 2개에 티켓 2건.

- 역할: 워커 둘 다 `CI Worker scheduled` + `CI Worker started`, 스케줄러는
  `CI worker not started: role does not run the shared queues`.
- **생성 결정은 한 번만 일어났다**: `[CI] Auto-created CI request for project memo-sandbox2` 가
  worker-1 로그에 단 한 줄(락이 결정을 배타적으로 만든다).
- **CI 요청은 서로 다른 워커가 가져갔다**: #211(project 245) → `worker-2`, #212(project 246) →
  `worker-1`. 각 요청의 `Starting post-commit` 은 **정확히 한 줄**(상대 워커 로그에는 0건).
- **실행과 빌드가 갈렸다**: 티켓 #99080 은 worker-2 가 실행했고 그 파이프라인은 **worker-1** 이 돌렸다
  (단위 테스트 PASS, 빌드 PASS, 배포 PASS). 빌드 용량이 워커 수만큼 늘어난다는 뜻이다.
- **조건부 UPDATE 가 처음으로 실제로 발화했다**: 티켓 쪽에서 `Ticket 99079 claim lost` /
  `Ticket 99080 claim lost` 가 worker-1 로그에 찍혔다. PR #14 의 1대-실측에서는 한 번도 안 나왔던
  줄이다 — 워커가 둘이 되자 락을 통과한 뒤에도 경합이 남아 2선 방어가 일을 했다.
- 옛 행(`executor_owner` 가 NULL)인 #211 은 두 워커가 **둘 다** `TESTING → PENDING` 으로 되돌렸다.
  같은 값을 쓰는 멱등한 작업이라 무해하고, 그 뒤의 **claim 은 정확히 한 쪽만** 이겼다.

## LLM 게이트웨이 — 모든 모델 호출이 지나가는 한 곳 (2026-10-02)

`app/services/llm_gateway.py`. #14~#16 으로 워커를 여러 대 띄울 수 있게 되자 게이트웨이가 필요한
문제가 생겼다 — 계정 하나의 한도를 모든 워커가 공유하는데, 지금까지는 각 인스턴스가 **자기 티켓을
실패시키면서** 그 한도를 혼자 발견했다. 세션 한도에 닿으면 대기 중인 티켓이 전부 집혀 `rate_limit`
으로 실패하고 시간당 재등록을 기다렸다(워커 수만큼).

### 어디에 붙었나

모델 호출 경로는 여섯 갈래였지만 세 곳으로 모인다.

| 지점 | 무엇이 지나가나 |
|---|---|
| `claude_pty_runtime.PTYPhaseSession.run()` | **CLI phase 전부** — 일반 phase, 원시 명령, `run_claude_print_phase`(사양서·디자인 엔진) |
| `sdk_phase.run_sdk_execute_phase` | SDK 티켓 실행 |
| `rule_review.run_reviewer` | 규칙 대조 리뷰어 |
| `conversation_service.stream_turn` | 대화하기 턴 — 자기 CLI 프로세스를 `llm_gateway.call()` 로 감싼다 (phase `chat_turn`/`chat_turn_code`) |
| `llm_gateway.oneshot_text` | 일회성 `claude --print` — 대화 요약(`chat_summary`), RAG 관련성 판정(`rag_judge`), 수용 기준 작성(`acceptance_criteria`)·충족 판정(`acceptance_judge`, 파이프라인 3.7 단계, 기본 off) |

### 대화하기도 지난다 (2026-10-03)

v1 은 대화하기를 허용 목록에 두고 빼놓았다. 그런데 커버리지 테스트가 `conversation_service` 라는 **파일
이름**만 봐서, 같은 짓(`claude --print` 직접 실행)을 하던 **RAG 관련성 판정**(`rag_retrieval_service`,
대화·질문 모두에서 돈다)은 아예 보지 못했다. 이제 **함수 단위**로 본다: 명령에 `claude` 가 들어간
프로세스 실행(리터럴, `*_CLAUDE_BASE_ARGS` 같은 펼친 목록, 같은 함수에서 그런 값으로 만든 변수 — `-p`·
인자 순서·`shell=True` 문자열 모두)은 `ROUTED_SPAWNS`(게이트웨이 안), `NOT_A_MODEL_CALL`(`--version`·
`--help`), `NOT_ROUTED_YET` 중 하나에 있어야 하고, `ROUTED_SPAWNS` 의 spawn 은 **AST 상으로**
`async with llm_gateway.call(...)`(또는 `call(...)`) 블록 안에 있어야 한다(`_spawns_outside_the_gateway`).
처음엔 함수 본문에 `call(` 문자열이 있는지만 봤는데, spawn 을 블록 **앞으로** 옮긴 변이도 통과했다(#32 리뷰) —
그 변이와 "다른 async with 안" 변이가 실패하는 것을 `test_the_boundary_check_catches_a_spawn_moved_out_of_the_block`
가 고정한다. #35 에서 더 좁혔다 — 블록 안에서 **정의**만 하고 밖에서 호출하는 함수, `call(...)` **인자 속** spawn,
게이트웨이가 아닌 아무 `call()`(llm_gateway 에서 import 한 것만 인정)도 실패한다. 모양별 탐지는 합성 파일로
고정했다(`test_the_detector_sees_every_shape`). ⚠️ 정적 검사의 남은 사각지대: 다른 함수에서 만든 명령 목록을 넘기는
형태, 블록 안에서 만든 지연 genexp·`ensure_future` 를 블록 밖에서 소비하는 형태, `call` 이름 섀도잉, 주석 속
import 문. 반대로 블록 안에서 즉시 실행되는 lambda·여러 줄 괄호 import 는 괜히 빨개진다(안전한 쪽).
- **야간 가이드 갱신 크론도 지났다** — ⚠️ 크론은 2026-10-15 에 은퇴했다(코드·테스트 삭제, [lessons.md](lessons.md) 「크론 은퇴」). 아래는 기록이다. (2026-10-03, 처음엔 `NOT_ROUTED_YET` 이었다 — 옛 파일명 기반 검사는 이것도 못 봤다).
  서버 밖 별도 프로세스지만 같은 Claude 계정이라 한도도 같이 쓴다. `_run_claude` 가 단계마다
  `asyncio.run(_claude_via_gateway(...))` 로 CLI 한 번을 `llm_gateway.call()` 안에서 돌린다(CLI 는 그 안에서
  동기로 — 이 프로세스는 기다리는 동안 할 일이 없다). 단계마다 루프가 새로 생기므로 끝에 `engine.dispose()`
  — 풀의 커넥션이 닫힌 루프에 묶여 남지 않게. 쿨다운이면 **모델을 부르지 않고** None → 그 단계는 기존
  실패 처리 그대로.
  - 🔴 **한도 근거는 CLI 의 구조화된 신호다** — 두 경로 모두 `claude -p --output-format json`(도구 경로는
    `--dangerously-skip-permissions` 유지)으로 돌고, 봉투의 `result` 가 단계의 출력, **`is_error` 또는 exit≠0**
    이 실패다. 한도 판정은 **실패한 실행**의 텍스트·stderr 에만 한다 — 공용 `llm_gateway.is_rate_limited`(실행기와
    같은 규칙, 그대로) **+ 봉투가 `is_error` 라고 말한 실행에 한해** 크론 전용 플랜 한도 모양 `_CRON_LIMIT_RE`
    (`You’ve`/`You have hit your … limit`, "(usage·weekly·5-hour·Claude Opus 4 …) limit reached"). 판정은
    `record(rate_limited=…)` 로 원장에 그대로 넘겨 단계 실패와 함대 쿨다운이 한 판정이 되게 한다. 봉투는
    `claude_pty_runtime.parse_cli_json_envelope` 로 읽는다 — 앞에 안내 한 줄이 붙어도 **마지막 줄**의 봉투를 찾는다
    (크론 전용 파서는 stdout 전체만 봐서, 그 경우 진짜 `is_error` 한도를 `success` + JSON 원문 "출력"으로 만들었다 —
    #35 최종 리뷰). **성공한 실행의 텍스트는 근거가 아니다**(#31) — 이 크론은
    한도에 **관한** 가이드를 쓰고 요약한다. 봉투의 `total_cost_usd`·`usage` 덕에 원장에 이 크론의 비용·토큰도 남는다.
    봉투가 아닌 출력(구 CLI, 봉투 전 크래시)은 종전처럼 텍스트를 출력으로 쓰고 종료 코드로만 판정한다.
    왜 이렇게 됐나(#32~#35 리뷰 네 번): plain `--print` 는 한도 안내를 **exit 0 + 텍스트**로 내고 플래그가 없다. 그래서
    "성공 출력이 통째로 안내 모양이면 한도"라는 정규식을 세 번 고쳐 썼는데, 매번 진짜 안내를 놓치거나(`Claude usage
    limit reached`, 곡선 아포스트로피, `Claude Opus 4 limit reached`) 정상 출력을 한도로 읽었다("5-hour limit 관련 …",
    "usage limit reached 메시지 처리 규칙 추가", "Guide size limit reached for …" — 1·2단계면 그날 가이드 편집을 버리고
    함대 쿨다운으로 모든 티켓 선점까지 멈춘다). 한글 가드도 1·2단계 프롬프트가 영어라 주력 경로를 못 막았다. 안내의
    모양을 텍스트로 맞히는 일 자체를 그만두고 CLI 가 이미 내는 플래그를 읽는다 — 그 정규식·한글 가드·`record()` 의
    판정 덮어쓰기 인자는 모두 지웠다.
    ⚠️ 크론 전용 모양은 플랜 낱말만 본다 — 실패한 실행의 "Context limit reached" 는 한도가 아니다(테스트로 고정).
    🔴 **공용 `is_rate_limited` 를 넓히지 않는다** (#35 최종 리뷰). 한 번 그 안에 이 모양들을 넣었더니 크론만이 아니라
    **모든 호출자**에 걸렸다 — 실행기·SDK 에서는 실패한 호출의 텍스트가 **모델의 작업 요약 전체**일 수 있다(완료 표식에
    오류를 보고한 경우, 작업 후 패치 적용 실패). "Error: SendGrid: Daily limit reached", "Session limit reached" 같은
    앱 얘기가 함대 쿨다운(기본 15분)이 되고, 티켓은 일반 실패인데 원장은 한도인 두 판정이 실행기 쪽에 새로 생겼다.
    그래서 넓은 모양은 크론 안에, 그것도 CLI 가 `is_error` 라고 말한 실행에만 둔다.
    ⚠️ "Claude Opus 4 limit reached" 같은 **모델 이름** 안내도 `is_error` 로 오면 함대 쿨다운을 건다 — 의도다:
    `is_error` 면 그 호출은 실패했고(그 실행에서 다른 모델로 넘어가 계속된 것이 아니다), 플랜 한도는 모델들이
    공유한다(Opus 한도면 Sonnet 도 가깝다 — `project_plan_shared_rate_limit`).
    리셋 시각: "resets 9pm", "resets Mon 9am"(다음 그 요일 — 시간대가 주어지면 **그 시간대의** 요일), "resets Apr 8, 10am"
    (그 날짜, 지났으면 내년)을 읽는다. 요일·월 이름은 낱말 경계로 끝나야 한다 — "resets monthly 1" 이 월요일 01:00 이
    되던 것(#35 최종 리뷰). 없는 날짜(Feb 30)·읽지 못하는 형식은 None → 기본 쿨다운(`FACTORY_LLM_COOLDOWN_SECONDS`).
  - (은퇴한 야간 가이드 크론의 기록 — 래퍼 `run_guide_updater.sh` 는 지워졌다) **크론 env 를 서버와 맞춘다** — 서버(`start.sh`)는 `.env.local` 을 읽는데 크론 래퍼(`run_guide_updater.sh`)는
    그러지 않아, 서버에 `FACTORY_LLM_MAX_INFLIGHT` 를 걸어도 크론만 상한을 무시했다. 이제 래퍼가 `.env.local` 의
    **`FACTORY_LLM_*` 줄만** export 한다. 셸이 읽는 것과 같은 값이 되게 앞 공백·`export`·따옴표·**행 끝 주석**
    (`=3 # cap` → `3`; 예전엔 `"3 # cap"` 이라 정수 변환이 실패해 상한이 조용히 꺼졌다 — #35 리뷰)·개행 없는 마지막
    줄·`export` 뒤 탭/여러 공백을 처리하고, 값을 **실행하지 않는다**(eval 없음 — `$(…)`·백틱이 그대로 문자열,
    테스트로 고정). 한계: 이스케이프된 따옴표(`"a\"b"`)는 셸과 다르게 읽는다 — 이 변수들은 숫자·on/off 라 다루지 않는다. ⚠️ 파일 전체를 source 하지 않는다 — 크론은 모델 CLI 를 호스트 env 그대로
    띄우므로 다른 비밀(OAuth·세션 키)이 모델 env 에 들어간다.
  실측(로컬 MySQL, 실제 CLI, 크론과 같은 별도 프로세스): `--print` 경로·도구 경로 각 1회 → `guide_update_summary`/
  `guide_update_bugs` success 2행, 2분 쿨다운을 넣고 다시 → CLI 미실행 + `refused`/`rate_limit`, 쿨다운은 즉시 NULL.
  JSON 봉투 전환 후 실측(로컬 MySQL, 실제 CLI 각 1회): 텍스트 경로 → 출력 `7`, 원장 success **$0.098**; 도구 경로 →
  `probe.txt` 실제 생성 + 출력 `done`, 원장 success **$0.107**(이제 비용이 남는다). 가짜 CLI: 봉투
  `is_error:true` + "You've hit your usage limit · resets 9pm" + **exit 0** → 단계 None, 원장 `rate_limited`, 쿨다운
  21:01; `is_error:false` + "Guide size limit reached for …" → 출력 그대로, success, 쿨다운 없음. 쿨다운은 즉시 NULL.
  이제 `NOT_ROUTED_YET` 은 비어 있다.

- **턴은 PTYPhaseSession 을 못 쓴다** — 출력을 다 모은 뒤에야 돌려줘 스트리밍이 안 된다. 그래서
  `stream_turn` 이 CLI 실행~읽기 루프를 `call()` 안에 두고, stream-json 의 마지막 `{"type":"result"}`
  줄에서 비용·토큰·`is_error` 를 원장에 적는다. 우리가 끊은 턴은 `silence_timeout`/`cut_at_user_marker`.
- **거절은 CLI 를 띄우기 전에** — 쿨다운 중이면 사용자에게 "Claude 사용량 한도에 걸려 HH:MM까지 AI 호출을
  쉬고 있습니다" 를 보낸다. 예전엔 한도 중에도 CLI 를 띄워 실패시켰고, 그 실패는 함대에 아무것도 알리지
  않았다 — 이제 대화가 만난 한도도 쿨다운을 걸어 티켓 선점을 멈춘다.
- **동시 호출 상한 대기는 30초**(`_CHAT_ADMIT_TIMEOUT`, `call(admit_timeout=…)`). 티켓은 10분까지
  기다리지만 대화 턴은 그동안 무음이고, 프록시는 60초에 SSE 를 끊는다. 넘치면 "AI 작업이 몰려 있어…" 안내.
- 🔴 **성공한 응답의 본문으로 한도를 판정하지 않는다** — 턴도 요약도. 레이트리밋 정규식은
  `5-hour limit`·`usage limit reached` 를 잡는데, 대화 답변과 요약은 자유 문장이라 요금제를 묻기만 해도
  ("한도 걸리면 뭐라고 떠?") 그 말이 나오고, 그게 함대 쿨다운이 되면 모든 티켓이 멈춘다(리뷰 재현: 요약
  하나로 밤 9시까지 쿨다운). 근거는 CLI 의 **구조화된 실패 신호**뿐이다 — result 줄의 `is_error`, assistant
  줄의 `error` 필드, 그리고 stderr. 첫 구현의 "300자 이하면 본다" 는 짧은 답변에서 그대로 오탐해 버렸다.
  ⚠️ 실제 플랜 한도의 stream-json 모양은 실측하지 못했다(일부러 소진할 수 없다) — 한도가 `is_error` 없이
  평범한 답처럼 오면 대화는 쿨다운을 걸지 못한다(이번 변경 전과 같은 상태, 안전한 쪽의 실패).
- 🔴 **원장 마감은 취소로부터 보호한다**(`call()` 의 `asyncio.shield`). 브라우저가 떠나면 Starlette 가
  anyio cancel scope 로 취소하는데, 이 취소는 스코프를 벗어날 때까지 **모든 await 에 다시 걸린다** — 그래서
  `await st.end()` 가 돌지 못하고 행이 임대 내내(`timeout + 5분` = 35분) `running` 으로 남아, 동시 호출
  상한을 켜면 그 슬롯을 묶었다(리뷰가 uvicorn + `curl --max-time 1` 로 재현). 같은 때 CLI 도 **죽인다** —
  이전엔 아무도 읽지 않는 턴이 끝까지 돌며 비용을 썼다. 원장은 `client_disconnected`.
- 사용자 턴 표지에서 끊은 턴은 사용자에겐 정상 답변이므로 `success`(비용은 결과 줄이 없어 비어 있다).
- `oneshot_text` 는 `--output-format json` 봉투를 읽어 비용을 적고, 거절·실패·타임아웃이면 None —
  호출자는 원래부터 None 에 대비해 있었다(요약은 이전 요약 유지, 판정은 전부 주입 fail-open).
  cwd 는 `prompt_only_cwd()` — 예전엔 cwd 없이 팩토리 cwd(저장소 루트)를 물려받아 매 호출이 저장소
  `CLAUDE.md` 를 조상 메모리로 냈다.

실측(로컬, 게이트웨이 on, SQL 저장소, 실제 CLI): 첫 델타에서 anyio 스코프 취소 → 1초 뒤 CLI 프로세스 없음,
원장 `failed`/`client_disconnected`(3.9s). 턴 1회 → `chat_turn` 1행(sonnet, $0.133, 6.1s), 요약 1회 →
`chat_summary`(haiku, $0.020). `llm_gateway_state` 에 5분 쿨다운을 넣고 다시 → 턴은 CLI 미실행 +
위 안내, 요약은 "기존 요약" 유지, 두 행 모두 `refused`/`rate_limit`. 쿨다운은 끝에 NULL 로 되돌림.

### LLM 트레이스 — 자체 호스팅 Langfuse (2026-10-03)

`app/services/llm_trace.py` · `scripts/langfuse_local.sh` · `tests/test_llm_trace.py`

원장(`llm_calls`)은 "단계별 비용·실패율"에 답하지만 "티켓 #N 안에서 무슨 일이 있었나"(그 티켓이 지난 단계들의
시간선, 각 단계의 프롬프트·답)에는 답하지 못한다. 게이트웨이가 모든 호출이 지나는 한 곳이라, `call()` 의
`finally`(원장 마감과 같은 자리)에서 호출당 **span 하나**를 Langfuse 로 보낸다 — 호출자를 따로 계측할 필요가 없다.

- **전송**: OTLP/HTTP JSON → `<LANGFUSE_HOST>/api/public/otel/v1/traces`(프로젝트 공개·비밀 키 Basic 인증). 새 의존성
  없음. ⚠️ Langfuse **v4 는 트레이스를 OTLP 로만 받는다** — 예전 `/api/public/ingestion` 은 score 이벤트만 받고
  `trace-create` 를 400 으로 거절한다(4.50.0 실측). 조회도 `/api/public/traces` 는 막혀 있고 `/api/public/v2/observations?
  traceId=…&fields=core,basic,io,metadata,model,usage` 로 읽는다.
- **묶음**: `ticket_id` 가 있는 호출은 trace id = `sha256("<FACTORY_TRACE_NAMESPACE>-ticket-<id>")[:32]`(기본 `factory`) —
  그 티켓의 모든 단계가 어느 인스턴스에서 돌든 **한 트레이스**에 모인다(이름 `ticket #N`). 같은 Langfuse 를 두 팩토리
  (또는 다시 만든 DB)가 함께 쓰면 네임스페이스를 달리해야 서로의 티켓 #12 가 섞이지 않는다. 나머지(대화·요약·크론)는 호출마다 새 트레이스(이름 =
  phase). `langfuse.session.id = project-<id>`. 원장 행 번호는 메타데이터 `ledger_id` 로 남겨 두 기록을 잇는다.
- **수준**: 성공 DEFAULT, 실패 ERROR(`status_message` = failure_reason), 쿨다운 거절·레이트리밋 WARNING. 거절도 span
  을 남긴다(원장의 `refused` 행과 같다).
- **본문**: 호출자가 `handle.io(input=…, output=…)` 로 넘긴 프롬프트·답(각 `FACTORY_TRACE_MAX_CHARS`, 기본 20000자에서
  자름). `record()` 의 텍스트와 **따로** 둔다 — 그건 레이트리밋 **근거**라 성공한 대화 턴에선 일부러 비어 있다(#31).
  `FACTORY_TRACE_CONTENT=off`(또는 `FACTORY_TRACE_MAX_CHARS=0`) 면 본문 없이 숫자만 — 이때 **실패 사유도 뺀다**(크론·대화·PTY
  의 failure_reason 은 모델의 답을 담는다, 리뷰 지적). 프롬프트는 **실행 전에** 넘긴다(실행이 예외로 끝나도 남게).
  - **가림(redact)**: 보내기 전에 ① 이름이 PASSWORD/SECRET/TOKEN/API_KEY/ACCESS_KEY/PRIVATE_KEY/CREDENTIAL 인 env 값(8자
    이상), ② 코드가 프롬프트에 넣으며 등록한 값(`register_secret` — 가이드에 치환되는 서드파티 API 키, 브라우저 테스트
    E2E 비밀번호, 코드 모드에 넘기는 DB 비밀번호), ③ 흔한 토큰 모양(`sk-…`, `AKIA…`, `ghp_…`, `xox?-…`, `AIza…`)을
    **비밀과 같은 길이의 표지**로 바꾼다(`[REDACTED:NAME]***`, 태그가 안 들어가면 `*` 만). 그리고 **가린 뒤에 자른다**
    (`_clean`, 창 `text[:limit + L + 128]`, L = 가장 긴 비밀):
    - 표지가 비밀보다 짧던 동안 리뷰가 세 번 연속 반례를 냈다 — 먼저 자르면 경계의 비밀 앞부분이 남았고(#38), "캡+1024"
      창은 더 긴 비밀을, "2·limit+L 창 + 줄어든 양 폴백"은 겹친 비밀을 흘렸고(#39·#40), 전체를 가리면 등록 5000 × 2 MB 에
      필드당 1~2 초였다(#40).
    - 같은 길이면 가림이 글자를 **한 칸도 옮기지 않는다** — 컷 앞에서 시작하는 비밀은 통째로 창 안에 있다. 폴백도
      임계값도 필요 없다.
    - **+128** 은 토큰 모양 때문이다: 정규식마다 최소 길이(`ghp_`·`AIza` ≥ 34)와 끝의 `\b` 가 있어, 컷 바로 앞에서 시작한
      토큰은 창 안에 그만큼의 글자가 있어야 매치된다. L 만으로는 env 비밀이 짧을 때 토큰 머리가 원문으로 나갔다(재검증
      재현 — 운영에선 Langfuse 키 길이 덕에 우연히 가려졌을 뿐). 모든 모양 × 컷 앞 1~60자 위치를 테스트로 고정.
    - 고정한 테스트: "창으로 가린 결과 == 전체를 가리고 자른 결과" 무작위 300건(창 크기를 L 로 줄이는 변이를 잡는다),
      토큰 모양 × 위치, AKIA 키에 비밀이 붙은 경우, 같은 비밀 41번 반복. 가림 **순서** 변이는 퍼징이 아니라(비교 기준도
      같은 함수를 쓴다) 중첩 비밀 테스트가 잡는다 — 긴 비밀부터 가린다(안쪽 것 먼저 가리면 바깥 것의 머리·꼬리가 남는다).
    - ⚠️ 같은 길이 표지는 비밀의 **길이**를 드러낸다. 한 비밀의 꼬리와 다른 비밀의 머리가 겹치면 짧은 쪽 머리가 남는다
      (알려진 한계).
    - 컷이 표지 한가운데에 떨어질 수 있다 — 남는 것은 `*` 나 태그 조각이지 비밀의 글자가 아니다. truncated 수는 정확히
      `원문 길이 − limit`.
    - 흔한 값(`password`, `postgres`, 숫자만 등)은 env 든 등록값이든 가리지 않는다(평문 단어까지 가려 트레이스가
      망가졌다). 7자 이하 env 값은 가리지 않는다. 등록이 5000개를 넘으면 경고하고 더 받지 않는다. ⚠️ 보장이 아니다 — 본문은 고객 코드·DB 행이고, 그래서 **자체 호스팅만** 가리킨다
    (SaaS 기본값 없음). 모든 경유 호출자가 `io(input=` 를 넘기는지 테스트가 본다.
- **비밀 키를 모델에게서 떼어 놓는다**: Langfuse 비밀 키로 공개 API 를 부르면 그 프로젝트의 모든 트레이스(모든
  티켓의 프롬프트·답)를 읽는다. 두 겹이다.
  - **env** — 모델이 쓴 코드나 모델 CLI 가 도는 자식 프로세스는 `strip_trace_env` 로 `LANGFUSE_*` 를 뺀 env 를 받는다:
    티켓 실행 CLI(`build_runtime_env`), SDK 호스트 백엔드 도구(`LocalWorkspace.exec`), (은퇴한) 야간 크론 CLI, **CI 의
    install·테스트·E2E·prewarm(`post_commit_pipeline._child_env`)과 등록 인테이크 빌드(`project_intake_service.
    _build_env`)** — 뒤의 둘은 호스트에서 돌 때(`FACTORY_CI_BACKEND=local`, 또는 도커 없음) 모델이 쓴 postinstall·테스트가
    키를 받았다(재검증 지적). 대화·질문은 원래 허용 목록.
  - **파일** — env 에서 빼도 모델 CLI 는 팩토리 저장소 안에서 권한 확인 없이 돌므로(크론이 그렇다) 저장소의
    `.env.local` 을 그냥 읽는다. 그래서 키는 **저장소 밖** `~/.factory/langfuse.env`(600, `FACTORY_LANGFUSE_ENV_FILE` 로 변경 —
    `.env.local` 에 둔 이 설정을 서버와 크론이 따른다 — 크론은 따옴표 없는 `~/…`·`$HOME/…`·`${HOME}/…` 를 서버처럼
    확장한다. ⚠️ 따옴표로 감싼 `"~/x"`, `~user/x` 는 둘이 다르게 읽으니 **절대경로**로 적을 것)에 둔다. `start.sh`·`start-local.sh`(로컬, 미추적)
    가 그 파일을 읽는다. ⚠️ 서버는 이 파일을 셸로 `source` 한다(모든 줄 export, `$` 확장) — **`LANGFUSE_*`·`FACTORY_TRACE_*` 말고는 두지 말 것**.
  - ⚠️ 그래도 "모델은 키를 절대 못 본다"가 아니다 — 같은 사용자 권한으로 도는 호스트 프로세스는 홈 디렉터리 파일을
    읽을 수 있다. 막으려면 모델 실행을 컨테이너로 격리해야 한다(티켓 실행·CI 의 컨테이너 백엔드가 그 길이다).
- **방해하지 않는다**: `LANGFUSE_HOST` + 두 키가 없으면 아무것도 안 한다(기본 off). span 은 bounded 큐(2000)에 넣고
  데몬 스레드가 2초/50개 단위로 보낸다 — 호출은 Langfuse 를 기다리지 않는다. 큐가 차거나 POST 가 실패하면 버린다
  (경고는 분당 1회). 프로세스 종료 시 `atexit` 의 `flush()` 가 **큐뿐 아니라 스레드가 이미 꺼내 배치를 채우던 span 까지**
  기다린다(span 마다 `task_done`, `q.unfinished_tasks` 로 판정) — 첫 구현은 큐만 비워, 마지막 호출 뒤 2초 안에 끝나는
  프로세스(크론의 마지막 단계)에서 마지막 span 이 사라졌다(리뷰 재현 0/2 → 수정 후 3/3). flush 중에는 큐에 이미 있는
  것을 **배치로** 보낸다(span 하나씩 POST 하면 3초 안에 200개 중 102개만 나갔다). span 시작 시각과 원장의
  `duration_ms` 는 **동시 호출 상한 대기가 끝난 뒤**부터 잰다(#39·#40) — `duration_ms` 는 이제 "호출이 실제로 돈 시간"이고
  대기 시간은 원장 어디에도 남지 않는다(소비처는 관리 화면의 평균 소요 시간 하나, 비용과 무관). 서버(`start.sh`·`start-local.sh`)는
  `~/.factory/langfuse.env` 를 읽는다(은퇴한 크론 래퍼도 같은 파일을 읽었다). 옛 위치(`.env.local`)에 `LANGFUSE_*` 를 두지 말 것. 게이트웨이가 꺼져 있으면
  (`FACTORY_LLM_GATEWAY=off`) 원장처럼 트레이스도 없다. 테스트 스위트는 conftest 가 `LANGFUSE_*` 를 지운다.
- **띄우기**: `scripts/langfuse_local.sh [DIR]`(기본 `../langfuse-local`, 저장소 밖) — upstream compose 를 `v4.50.0` 에
  고정, 웹 :3000·MinIO :9090 을 127.0.0.1 로 묶고(upstream 은 전 인터페이스), 제품 텔레메트리 off, 비밀값과 조직·
  프로젝트·API 키·관리자 계정을 무작위로 만들어 `DIR/.env`(600)에 둔다. **`~/.factory/langfuse.env`(600, 저장소 밖)**에
  `LANGFUSE_HOST=http://127.0.0.1:3000`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` 를 넣고 재기동 — 저장소의
  `.env.local` 에 두지 말 것(위 「비밀 키를 모델에게서 떼어 놓는다」). 워크트리에서 실행해도 기본 DIR 은 메인 체크아웃
  옆이다(`git --git-common-dir` 기준).
- **2단계 — CLI 안의 도구 호출** (`llm_trace.cli_env`·`sanitize_cli_spans`, `app/api/otel_receiver.py`,
  `tests/test_cli_otel_trace.py`). 게이트웨이는 CLI 를 밖에서만 본다(프롬프트 → 답). 안에서 어떤 도구가 어떤 순서로
  돌았는지, 모델 요청마다 토큰·지연은 CLI 만 안다.
  - **CLI 가 직접 span 을 낸다**(2.1.287 실측): `CLAUDE_CODE_ENABLE_TELEMETRY=1` + `CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1`
    + `OTEL_TRACES_EXPORTER=otlp` 면 `claude_code.interaction` → `llm_request`(모델·토큰·캐시·TTFT) / `tool`(도구 이름,
    `OTEL_LOG_TOOL_DETAILS=1` 이면 명령 원문) → `tool.execution`. **`TRACEPARENT` 를 따른다** — 루트 span 이 넘겨준
    span 을 부모로, 같은 trace 에 붙는다. 그래서 게이트웨이는 호출 시작에 trace/span id 를 정하고(`new_ids`) 그걸
    TRACEPARENT 로 넘긴다 → Langfuse 에서 게이트웨이 span 아래 CLI span 이 바로 이어진다.
  - **Langfuse 로 직접 보내지 않는다**: 그러려면 Langfuse 키를 모델 CLI env 에 넣어야 하는데, 그 키는 모든 트레이스를
    읽는다(#38/#39 에서 뺐다). 대신 CLI 는 **팩토리 수신기** `POST /internal/otel/v1/traces`(OTLP/HTTP JSON 만)로 보내고,
    인증은 호출마다 발급하는 토큰(`X-Factory-Trace-Token`) — HMAC(trace id, 게이트웨이 span id, 만료; Langfuse 비밀
    키에서 유도한 키)라 어느 인스턴스든 검증하고, **그 trace 의 span 만** 쓸 수 있다(다른 trace id 는 버림).
    ⚠️ 쓰기 범위는 호출이 아니라 **trace** 이고, 티켓의 trace 는 티켓 전체다(`trace_id_for`) — 한 phase 의 토큰은 만료
    (timeout+600s)까지 그 티켓 trace 의 어디에나 span 을 더할 수 있다. 다른 티켓의 trace 와 자기 게이트웨이 span 은 못
    건드린다. 토큰은 모델 env 에 있으므로 **보내는 쪽은 적대적이라고 가정**한다(#41 리뷰). 수신기는
    - CLI 가 모든 span 에 붙이는 **계정 신원**(`user.email`·`user.account_uuid`·`user.account_id`·`organization.id`·
      `user.id`·`terminal.type`)을 지운다 — 실측에서 계정 이메일이 그대로 실려 왔다.
    - 명령·프롬프트 같은 내용 속성은 다른 본문과 같은 `_clean`(가림+자름), `FACTORY_TRACE_CONTENT=off` 면 버린다.
    - CLI 의 `llm_request` 는 **generation 이 아니라 일반 span** 으로 둔다 — 게이트웨이 span 이 이미 호출 전체의 사용량·
      비용을 갖고 있어 자식 generation 이면 Langfuse 가 비용을 두 번 센다(토큰은 메타데이터로 남는다).
    - **모든 필드를 다시 만든다**(그대로 넘기는 것 없음): span id 는 16자리 hex 만, 자기 게이트웨이 span id 를 재사용한
      span 은 버린다(덮어쓰기 방지), 잘못된 부모 id 는 뺀다, kind 0–5, 시각은 숫자 문자열, status 는 code 만(message 는
      가림 규칙이 없는 자유 텍스트라 버린다). 모든 문자열 값은 가리고, 200자 넘는 값·배열은 내용으로 취급한다.
    - 팩토리의 키로, 게이트웨이 span 과 같은 내보내기 큐로 넘기되 **큐의 절반까지만** 쓴다 — 홍수가 다른 호출의
      게이트웨이 span 을 밀어내지 못한다. 요청당 span 512개, 토큰(호출)당 3000개.
    - ⚠️ **이벤트 루프에서 파싱하지 않는다.** 1차 구현은 async 핸들러 안에서 8 MB `json.loads` + 속성마다 env 전체를
      훑는 가림을 돌려, 유효 토큰 하나로 팩토리 전체(스케줄러·SSE·API)가 4.9초 멈췄다(리뷰 재현). 지금: 본문 상한 2 MB 를
      Content-Length 로 먼저 보고, 읽기도 상한·10초에서 멈추고, 파싱·가림은 워커 스레드, 비밀 목록은 본문당 한 번.
      **토큰당 동시 1건**(모델은 토큰 하나뿐) + 전체 4건 — 전체 상한만 있을 때는 한 토큰의 느린 업로드 2개가 슬롯을
      다 잡아 다른 티켓이 전부 429 를 받았다(재리뷰 재현). 예산을 다 쓴 토큰은 본문을 읽기 전에 200 으로 버린다.
    - 속성 값은 **종류별로 타입을 강제**한다(`_attr_value`): dict 인 `stringValue` 는 가림을 건너뛰고, `NaN` 인
      `doubleValue` 는 묶음 전체를 JSON 이 아니게 만들어 다른 호출의 게이트웨이 span 까지 잃게 했다(재리뷰 재현). 실측: 2 MB 본문 3연속 동안 다른 요청 지연 최대 12~19 ms(등록 비밀
      5000개에서도 33 ms — 그때 처리 자체는 본문당 ~10 s 지만 루프 밖이다).
  - **주입 위치**: 모든 CLI 경로가 `handle.cli_env()` 를 자식 env 에 합친다 — PTY phase(`request.env`), 대화 턴, 일회성
    (`oneshot_text` — 이제 팩토리 env 통째가 아니라 `strip_trace_env` 한 env), (은퇴한) 야간 크론, SDK 실행기·규칙 리뷰
    (`ClaudeAgentOptions.env`, 상속 env 위에 덮인다). 트레이스가 꺼져 있거나 `FACTORY_TRACE_CLI=off` 면 `{}` 라 아무것도
    안 바뀐다. 수신기 주소는 `FACTORY_TRACE_RECEIVER_URL`, 없으면 `http://127.0.0.1:<이 프로세스의 포트>` — `uvicorn …
    --port 8889` 로 뜬 워크트리 서버는 8889(고정 8888 이면 다른 인스턴스로 갔다). 배선은 grep 이 아니라 **행위 테스트**가
    지킨다(PTY·SDK phase·SDK 실행기·규칙 리뷰·대화 턴(·은퇴 전의 야간 크론)이 실제로 받은 env 의 TRACEPARENT 가 그 호출의 게이트웨이
    span 인지) — grep 테스트는 #41 리뷰의 배선 뮤테이션 11개 중 10개를 놓쳤다.
    토큰 형식이 `trace.exp.sig` → `trace.span.exp.sig` 로 바뀌었다: 배포 순간 떠 있던 CLI 의 옛 토큰은 401 — 그 호출의
    CLI span 만 잃고 실행에는 영향이 없다.
  - **Docker 샌드박스 모드**의 CLI(티켓·대화·크론)는 span 중계기 `factory-otel-relay` 를 거쳐 같은 수신기로 온다 —
    sandbox-execution.md 「CLI span 중계기」. 중계기를 끄면 1단계(게이트웨이 span)만 남는다.
  - ⚠️ 한계: `CLAUDE_CODE_ENHANCED_TELEMETRY_BETA`
    는 CLI 의 **베타** 스위치라 span 이름·속성이 버전마다 바뀔 수 있다. 토큰을 가진 모델은 그 **티켓 trace** 에 가짜
    span 을 넣을 수 있다(그 티켓의 관측이 오염될 뿐, 다른 티켓·팩토리 응답성에는 닿지 않게 위 상한들이 막는다).
  - 실측(로컬 Langfuse 4.50.0, 실제 haiku, Bash 1회): 한 trace 에 observation 7개 — 게이트웨이 GENERATION 아래
    `claude_code.interaction` → `llm_request` 2개 · `tool: Bash`(명령 `echo cli-trace-ok`) → `tool.blocked_on_user`·
    `tool.execution`. 계정 신원 0건. 토큰 없는 POST 는 401.

실측(로컬 Langfuse 4.50.0, MySQL, 게이트웨이 on): 실제 haiku 일회성 1회 + 가짜 티켓의 두 단계(성공·실패) + 쿨다운 거절
→ 티켓 트레이스에 observation 3개(DEFAULT / ERROR "probe failure" / WARNING "fleet cooldown until …"), 모델·토큰·비용·
입력·세션 `project-246` 모두 기록. 원장 행과 1:1. 쿨다운은 즉시 NULL, 탐침 원장 행은 삭제. 리뷰 반영 후: 호출 직후
바로 종료하는 프로세스 3회 → 3/3 도착, 프롬프트의 DB 비밀번호·API 키는 `[REDACTED:MYSQL_PASSWORD]`/`[REDACTED:token]`.

### 세 가지 기능

1. **원장** — 호출마다 `llm_calls` 한 행: 채널(cli/sdk)·phase·티켓·프로젝트·모델·워커·상태·토큰
   (입력·출력·캐시 읽기/쓰기)·비용·턴·소요 시간. 호출별 비용이 `events.jsonl` 에 흩어져 있던 것을
   한 테이블로 모았다. 입장할 때 `running` 으로 넣고(그래서 동시 호출 수가 **함대 전체에 대한 질의**가
   된다) 끝날 때 갱신한다. 토큰은 CLI 봉투의 `usage` 에서, SDK 경로(`sdk_phase`·`rule_review`)는
   `ResultMessage.usage` 에서 같은 키로 읽는다 — 2026-10-19 전에는 SDK 경로가 비용·턴만 넘겨 그 행들의
   토큰 칸이 비어 있다(로컬 7일: `execute_ticket` 21행 중 토큰 0).
2. **함대 쿨다운** — 어떤 호출이든 레이트리밋으로 돌아오면 `llm_gateway_state.cooldown_until` 을 쓴다
   (CLI 가 "resets 9pm (Asia/Seoul)" 라고 말하면 그 시각, 아니면 `FACTORY_LLM_COOLDOWN_SECONDS` 기본
   900초). 그동안 **모든 인스턴스가 새 호출을 돈을 쓰지 않고 거절**하고, 티켓 실행기는 **선점을 멈춘다**.
   거절은 **CLI 자신의 문장**("You've hit your usage limit · resets …")으로 보고되어 기존 분류(→
   `ClaudeRateLimitError` → non-attempt `rate_limit`)가 그대로 처리한다 — 하류는 게이트웨이를 몰라도 된다.
3. **전역 동시 호출 상한** — `FACTORY_LLM_MAX_INFLIGHT`(기본 0 = 끔). 입장 시 advisory lock 안에서 `running`
   행을 세고 넣는다. 상한이 차 있으면 `FACTORY_LLM_ADMIT_TIMEOUT`(기본 600초)까지 기다린다.

### 프로브

헬스체크 ping(`claude_health_ping`)은 **쿨다운을 우회**하고, 성공하면 **쿨다운을 푼다**. 리셋 시각을
잘못 읽었더라도 함대가 그때까지 멈춰 있지 않고, 기존처럼 다음 시간당 ping 이 회복을 알아챈다. 상한에도
묶이지 않는다.

**로그인 만료는 사람이 알아야 한다 (`cli_auth_watch.py`).** 2026-10-31 10:01 ~ 11-03 19:01 계정의 OAuth
세션이 만료돼 매시 ping 이 28번 실패했지만(`Failed to authenticate: OAuth session expired …`) 경고 로그뿐이라
3일 반 동안 아무도 몰랐다 — 그 문구는 `_AUTH_ERROR_PATTERNS` 어디에도 걸리지 않는다. 레이트리밋은 저절로
풀리지만 만료된 로그인은 사람이 다시 로그인해야만 풀린다. 그래서 ping 결과를 `ok`/`auth`/`error` 로 나누고
(`claude_service.ping_check`, ping 전용 패턴 `_PING_AUTH_PATTERNS` — ping 의 답은 "pong" 아니면 오류뿐이라
모델이 쓴 글과 헷갈릴 일이 없다. 티켓 출력용 `_AUTH_ERROR_PATTERNS` 는 로그인 버그를 고친 요약에 걸리지 않도록
좁게 둔다), `auth` 면:
- 모든 인스턴스 쿨다운을 사유 `auth: …` 로 **24시간**(`AUTH_PAUSE`, auth ping 마다 갱신) 건다. 레이트리밋과 같은
  길이라 모든 인스턴스가 선점·모델 호출을 멈추고, ping 은 프로브라 계속 돈다 — 다시 로그인하면 다음 성공한
  ping 이 쿨다운을 푼다(바로 풀려면 `DELETE /api/admin/llm-gateway/cooldown`). ⚠️ **길이를 "다음 ping 까지"로
  줄이지 말 것** — 로컬 맥에서는 잠자는 동안 매시 잡이 절반 넘게 건너뛰어졌다(10-31 누락 18 / 실행 6,
  `was missed by …`). 65분짜리로 실제 장애 시각을 재생하면 쿨다운이 ping 사이에 저절로 풀려 🔐 알림 9번, 슬랙의
  거짓 "복구" 8번, 그 사이 깨진 CLI 로 선점이 일어났다(리뷰 재현). 그래서 이 잡만 `misfire_grace_time=None,
  coalesce=True` 로 깨어나면 바로 한 번 돈다.
- 알림은 **상태가 바뀔 때 한 번**(텔레그램). 상태는 쿨다운 자체다 — ping 직전에 `auth:` 쿨다운이 살아 있으면
  이미 알린 것이라, 재시작에도 인스턴스가 여럿이어도 한 곳에서 판단한다. 쿨다운이 상태를 못 담는 두 경우 —
  게이트웨이를 끈 경우(`FACTORY_LLM_GATEWAY=off`, 멈추지 않으며 알림도 그렇게 말한다)와 더 늦게 끝나는 레이트리밋
  쿨다운이 이미 있어 그 사유가 남는 경우(`set_cooldown` 은 늦은 쪽을 남긴다) — 는 프로세스 안 플래그가 대신한다
  (재시작하면 한 번 더 알릴 수 있다). 복구도 한 번 알린다. 쿨다운 쓰기가 실패해도 알림은 나간다.
- 슬랙 봇은 `GET /api/admin/llm-gateway/cooldown`(쿨다운만, 원장 집계 없음)을 30초마다 보고 `auth:` 쿨다운이
  생기고 사라질 때 연결된 채널에 알린다(`check_auth_once`) — 위 두 경우에는 조용하다.
Tests: `tests/test_cli_auth_watch.py`, `tests/test_slack_bot.py` 의 로그인 감시.

### 실패해도 열린다

게이트웨이 테이블에 닿지 못하면 호출은 **그대로 진행**한다(경고 로그는 분당 1회로 제한). 게이트웨이는
모델 용량을 아끼려고 있다 — 자기 장부가 죽었다고 호출을 막으면 본말전도다. `FACTORY_LLM_GATEWAY=off` 로 끈다.
테스트 스위트는 DB 가 없으므로 conftest 가 끈다(게이트웨이 테스트는 메모리 저장소로 켠다).

### 운영자 API

- `GET /api/admin/llm-gateway` — 켜짐 여부·상한·쿨다운·현재 동시 호출 수·최근 24시간 phase 별 호출 수·
  레이트리밋·거절·비용·평균 시간.
- `GET /api/admin/llm-gateway/cooldown` — 쿨다운만(`{"cooldown": {until, reason} | null}`). 슬랙 봇이 30초마다 읽는다.
- `POST /api/admin/llm-gateway/cooldown {"minutes": N, "reason": "..."}` — 손으로 함대를 멈춘다.
- `DELETE /api/admin/llm-gateway/cooldown` — 리셋이 일찍 됐을 때 푼다.

### 화면 — `/llm` (상단 메뉴 「LLM 호출」)

원장을 사람이 보는 화면. 기록만 하고 볼 곳이 JSON 하나뿐이던 것을 채운다. 기간(24시간·7일·30일)을
골라 상태(쿨다운·진행 중 호출) → 시간대별(48시간까지 시간 단위, 그 위는 일 단위) → 단계별(호출·실패·한도·
비용·평균/최대 시간·토큰) → 비용이 큰 티켓 → 최근 실패한 호출 순으로 보여 준다. 티켓을 누르면 그 티켓의
모든 호출이 순서대로 펼쳐지고, 트레이스가 켜져 있으면 **그 티켓의 Langfuse 트레이스 링크**가 붙는다
(`llm_trace.ticket_trace_url` — 프로젝트 id 는 키로 `/api/public/projects` 에서 읽어 호스트별로 캐시, 실패는
캐시하지 않음). 링크는 **그 트레이스에 span 이 실제로 있을 때만** 붙는다 — v4 events-only 모드에서 trace 로
거르는 공개 API 는 `/api/public/v2/observations?traceId=` 뿐이다(`/traces`·`/observations` 는 404, 4.50.0 실측). 원장은 집계(어느 단계가 얼마·얼마나 실패)를, Langfuse 는 한 티켓 안(프롬프트·응답)을 답한다 —
Langfuse 가 꺼져 있던 동안의 호출은 원장에만 있다.

- `GET /api/admin/llm-calls/summary?hours=` — 합계·단계별·시간대별. `running` 은 임대가 살아 있는 것만, 임대가
  지난 `running` 은 `abandoned`(결과를 남기기 전에 프로세스가 죽은 호출)로 따로 센다.
  ⚠️ 그 임대는 호출 타임아웃 + 5분이라(대화 턴 35분) 죽은 프로세스의 행이 그동안 **진행 중으로 집계**됐다 —
  동시 호출 상한과 `factory_apply` 의 「모든 인스턴스 한가함」 판정까지(실측 2026-10-19: 대화 도중 재시작 → 행이
  35분 뒤 임대로 `running`). 그래서 기동 때와 주기 정리 잡(`ci_orphan_sweep`)마다
  `llm_gateway.release_dead_owners` 가 **이 호스트의 죽은 `<host>:<pid>`** 가 남긴 `running` 행의 임대를 지금으로
  당긴다 — 바로 `abandoned` 로 보이고 진행 중에서 빠진다. 주인 판정은 고아 컨테이너 정리와 같은
  `factory_verify.owner_is_gone`(다른 호스트·살아 있는 형제·이름 붙은 `FACTORY_WORKER_ID` 워커의 행은 임대에 맡김).
  ⚠️ 도커 샌드박스(`FACTORY_SANDBOX_MODE`/`FACTORY_SANDBOX_CHAT=docker`)에서는 **CLI 와 그 모델 호출이 죽은 프로세스보다
  오래 산다**(리뷰 실측: 재시작 뒤 17초) — `reap_all` 은 자기 라벨만 거둬서 아무도 그 컨테이너를 거두지 않았다. 그래서
  먼저 `sandbox_runner.reap_dead_owners` 로 죽은 주인의 샌드박스 컨테이너를 지우고, **도커에 물을 수 없으면 그 회차는
  아무 행도 풀지 않는다**. `worker_id()` 는 `host:pid` 를 64자로 자르므로 64자짜리 주인은 pid 가 잘렸을 수 있어
  행·컨테이너 모두 건드리지 않는다.
- `GET /api/admin/llm-calls/tickets?hours=&limit=` — 비용이 큰 티켓.
- `GET /api/admin/llm-calls/ticket/{id}` — 그 티켓의 모든 호출 + `langfuse_url`.
- `GET /api/admin/llm-calls/failures?hours=&limit=` — 성공·진행 중이 아닌 호출과 중단된 호출(`status` 가
  `abandoned` 로 나옴), 최신순(사유는 300자). 상단 카드는 「실패 / 중단」 — 실패 수에는 한도 초과·거절이 들어 있다.
- 토큰은 CLI·SDK 호출 모두 기록된다(PR #106). 그 전에는 SDK 경로가 비용·턴만 넘겨, 2026-10-19 이전 SDK 행은 토큰이 비어 있다.

### 실측 (2026-10-02, 스케줄러 1 + 워커 2, 같은 MySQL)
**함대 쿨다운.** 스케줄러(:8888)에서 `POST /api/admin/llm-gateway/cooldown` 으로 10분 쿨다운을 걸고
워커-2(:8890)에 티켓 #99089 를 등록했다. **두 워커가 같은 초에**
`LLM gateway cooldown until … — not claiming tickets` 를 남겼고 티켓은 `REGISTERED` 그대로였다(실패도,
모델 비용도 없음). 쿨다운을 풀자 워커-1 이 바로 선점했다. 한 인스턴스에서 건 쿨다운이 공유 DB 로 모든
워커에 전파된다.

**원장 — 원장이 처음 보여준 것.** 그 티켓 하나의 모든 모델 호출이 한 테이블에 남았다.

| phase | 채널 | 비용 | 시간 |
|---|---|---|---|
| 최근 티켓 요약 | cli | $0.205 | 18s |
| 가이드 요약 ×3 | cli | $0.932 | 159s |
| **티켓 실행** | sdk | **$0.561** | 78s |
| 합계 | | **$1.698** | |

**보조 phase 가 비용의 67% 다.** 지금까지 "티켓당 $0.5~1" 이라고 적어 온 숫자는 실행 phase 만 잰
것이었고, 실제로는 그 세 배였다. 비용을 줄이려면 실행보다 **가이드 요약**을 먼저 봐야 한다는 뜻이다
(SDK+기억 도구 모드에서 web_dev_guide 는 이미 요약 없이 목차로 들어가지만, 다른 가이드들은 여전히
요약 모델을 탄다). 한 티켓의 수치라 일반화는 이르다.

토큰 컬럼 주의: CLI 의 `usage.input_tokens` 는 캐시를 뺀 값이라 2 같은 숫자가 찍힌다. 실제 입력은
`cache_read_tokens`(예: 13,656)·`cache_write_tokens`(31,055)에 있다. 비용은 CLI 가 낸 `total_cost_usd`
그대로라 정확하다.

⚠️ **실제 레이트리밋으로 쿨다운이 자동으로 걸리는 경로는 실측하지 않았다** — 계정 한도를 일부러
소진할 수 없어서다. 그 경로는 단위 테스트(레이트리밋 응답 → 쿨다운 기록 → 다음 호출 거절, 거절 문구가
기존 분류기에서 `ClaudeRateLimitError` 로 읽힘)로 덮었고, 쿨다운이 걸린 뒤의 함대 동작은 위처럼
운영자 API 로 실증했다.

### 남은 것

- 보조 phase(가이드 요약 등) 일부는 `ticket_id` 를 요청에 싣지 않아 원장에서 티켓별 비용 귀속이 비어 있다.
- 키 풀·계정 전환, 프로바이더 라우팅(설정의 보조 프로바이더는 여전히 코드가 claude 만 허용), 응답 캐싱.

### 모델 인증 — 구독에서 API 키로 바꿀 대비 (`FACTORY_CLAUDE_AUTH`, 2026-10-22)

지금은 구독(Claude Max)으로 돈다: 호스트 CLI 는 키체인 로그인, 컨테이너·격리 리뷰어는 `claude setup-token` 파일
(`~/.factory/claude_oauth_token`). 실행기·SDK·게이트웨이·파이프라인은 인증 방식을 모르므로 바꿀 것이 없지만, **구독을 우선하도록
짜인 곳**이 몇 군데 있어 스위치 하나로 모았다(`app/core/claude_auth.py`).

| `FACTORY_CLAUDE_AUTH` | 동작 |
|---|---|
| `auto` (기본) | 지금 그대로. 토큰 파일이 env 에 인증이 없을 때 대신 쓰이고, PR 리뷰어는 토큰 파일을 상속된 `ANTHROPIC_API_KEY` 보다 우선한다 |
| `subscription` | 같은 동작을 명시 |
| `api_key` | `ANTHROPIC_API_KEY` 만. 아래 다섯 곳이 바뀐다 |

`api_key` 일 때 바뀌는 곳:
1. **모든 모델 호출**에서 구독 토큰(`CLAUDE_CODE_OAUTH_TOKEN*`)을 막는다: 호출마다 마지막에 덧붙는 `LlmCallHandle.cli_env()` 가
   그 값을 빈 문자열로 덮는다 — 티켓 PTY phase·SDK 실행기·규칙 리뷰는 팩토리 env 를 통째로 물려받아 허용 목록만으로는 못 막는다
   (리뷰). 대화하기의 허용 목록(`model_cli_env`)과 `build_runtime_env` 에서도 뺀다.
2. 컨테이너(`sandbox_runner`)에 `CLAUDE_CODE_OAUTH_TOKEN*` 를 넘기지 않고, 키가 없어도 토큰 파일로 메우지 않는다(조용히 구독으로
   돌아가지 않게 — 키가 빠지면 실패로 드러난다).
3. 팩토리 PR 검증 리뷰어(`factory_verify._review_auth_env`)가 키만 쓴다(키가 없으면 리뷰를 건너뜀).
4. 이유가 적히지 않은 레이트리밋 쿨다운이 15분 → **60초**(`FACTORY_LLM_COOLDOWN_SECONDS` 가 우선). 구독 한도는 「resets 9pm」처럼
   풀리는 시각을 말하지만 API 의 429 는 말하지 않고 수 초~수 분에 풀린다(CLI 가 먼저 몇 번 재시도한다). API 의 429 문구
   (「…rate limit…」)는 기존 느슨한 패턴(실패한 호출에서만)으로 이미 잡힌다 — `rate_limit_error` 같은 식별자를 더하면 모델 작업
   요약에 그 단어가 나오기만 해도 전체 워커가 쿨다운에 걸려 넣지 않았다(리뷰).

기동 로그에 `Model auth: <mode>` 가 찍히고, `api_key` 인데 키가 없으면 경고한다.

**스위치만으로 안 되는 것 (바꿀 때 직접)**:
- 호스트 CLI 의 **키체인**에 구독 로그인이 남아 있다 — env 로는 닿지 않으므로, 키가 빠지면 호스트 호출은 조용히 구독으로 돌 수 있다. `ANTHROPIC_API_KEY` 가 있으면 비대화형 실행은 키를 쓸 것으로 보지만 **실측하지
  않았다** — 바꾼 직후 호출 하나를 보내 /llm 의 비용과 Anthropic 콘솔 사용량에 잡히는지 확인하거나, 호스트에서 `claude logout`.
- 빈 문자열로 덮은 `CLAUDE_CODE_OAUTH_TOKEN=""` 를 CLI 가 「없음」으로 본다는 것도 **실측하지 않았다**(격리 리뷰어가 이미
  `ANTHROPIC_API_KEY=""` 로 같은 방식을 쓴다). 바꾼 직후 위 확인 호출로 함께 본다.
- API 키에는 요금제 상한이 없다 — 콘솔에서 월 지출 한도·알림을 건다. 잔액이 떨어지면 「credit balance is too low」로 티켓이 실패하고
  매시 헬스체크가 재등록을 반복한다.
- API 는 분당 요청·토큰 한도(티어별)가 있다 — 동시 호출 상한 `FACTORY_LLM_MAX_INFLIGHT` 를 켠다.
- 원장(`llm_calls`)의 비용은 지금 정가 기준 추정치지만, 바꾸면 실제 청구액이 된다.

## CI 샌드박스 — post-commit 단계도 컨테이너에서 (2026-10-02)

`app/services/ci_sandbox.py` · `post_commit_pipeline._run_step` / `_install_dependencies` /
`_check_code_hygiene` / `_run_batch_e2e` · `tests/test_ci_sandbox.py`

### 문제 — 격리가 한 단계 뒤에서 뚫려 있었다

티켓 실행기의 도구 호출은 네트워크 없는 읽기 전용 컨테이너에서 돈다(sdk-executor.md). 그런데
post-commit 파이프라인은 모델이 방금 쓴 코드를 **팩토리 호스트에서** 실행했다.

- `npm install` — 모델이 `package.json` 에 넣은 `postinstall` 이 팩토리 사용자·네트워크·파일시스템으로 실행.
- `npm test` — `env={**os.environ, "CI": "1"}`, 즉 **팩토리 프로세스의 비밀 전부**(DB 비밀번호,
  Claude 토큰, `.env.local` 의 Google OAuth 시크릿)가 모델이 쓴 테스트 코드의 환경에 들어갔다.
- `npm run build` — `next.config.*` 도 실행되는 코드다.

### 원칙 — 컨테이너가 쓴 것은 호스트에서 실행하지 않는다

`node_modules` 는 install 컨테이너가 쓰고, 그 안의 `postinstall` 은 모델이 고른 코드다. 그래서 설치만
컨테이너로 옮기면 부족하다 — **그 뒤에 `node_modules` 에서 무언가를 실행하는 모든 단계**가 컨테이너여야
한다. 리뷰에서 실제로 잡힌 우회로: Code Hygiene 의 `npx --yes knip` 은 `node_modules/.bin/knip` 을
우선 실행한다. postinstall 이 그 파일을 심으면 호스트가 그걸 팩토리 env 전체로 실행했다(실측으로 재현).

| 단계 | 네트워크 | 받는 env |
|---|---|---|
| install, knip | 실행기 설치와 같은 망(`FACTORY_SDK_DEPS_NETWORK`, 기본 bridge / `FACTORY_SDK_DEPS_PROXY`) + npm 캐시 볼륨 | `CI=1` 만 |
| clean / pre-test / unit test / build | **`none`** | 허용 목록(`ENV_ALLOW` + `JEST_`/`VITEST_`) |
| Batch E2E | `bridge` (dev DB 에 닿아야 함) | **DB 변수만**(`pass_env`) — 팩토리 env 없음 |

모든 컨테이너: 읽기 전용 루트(`FACTORY_SDK_SANDBOX_READONLY` 공유), `/tmp`·`$HOME` tmpfs, `--cap-drop ALL`,
`no-new-privileges`, CPU/메모리/PID 상한, CI 워크스페이스 디렉터리 하나만 마운트, 컨테이너 안
`timeout -s KILL`. **`.git` 은 읽기 전용으로 덧마운트** — 호스트에 남는 명령은 우리 `git` 조회뿐인데,
쓰기 가능한 `.git` 이면 컨테이너가 `core.fsmonitor`·훅을 심어 그 조회를 실행 경로로 바꿀 수 있다.
이미지·도커 호스트·런타임(`runsc`)·`--user` 는 실행기 샌드박스의 `FACTORY_SDK_SANDBOX_*` 를 그대로 쓴다.

- 백엔드: `FACTORY_CI_BACKEND` = `auto`(기본, 도커 데몬이 응답하고 **러너 이미지가 있으면** 컨테이너) /
  `container`(필수 — 못 쓰면 install 은 건너뛰고 나머지 단계는 실패, **호스트로 내려가지 않는다**) /
  `local`(항상 호스트, 옛 동작).
- 선택은 실행(`run()`)마다 한 번, `_CI_BACKEND` **ContextVar** 에 둔다 — 파이프라인 객체는 싱글톤이고
  CI 워커가 동시에 여러 개를 돌리므로 `self` 에 둘 수 없다. 로그: `CI backend: container (docker …)`.
- **도커 문제는 프로젝트 버그가 아니다**: `docker run` 실패(rc 125 — 이미지 없음·데몬 오류)와 "필수인데
  못 씀"은 `StepResult.infra_error` 다. 버그 티켓을 만들지 않고, Build·Batch E2E 에서는 배포를 멈춘다.
- **137 은 시계로 가른다**: 컨테이너 안 `timeout -s KILL` 도, `--memory` 초과 OOM 도 137 이다. 제한 시간에
  닿았으면 타임아웃, 아니면 "killed — likely out of memory" — OOM 을 "timed out" 으로 적으면 고치는 방향이 틀린다.
- `_resolve_cmd` 가 주는 호스트 절대경로(`/Users/…/.nvm/…/npm`)는 컨테이너에서 basename 으로 바꾼다.
- Batch E2E 의 DB 가 `localhost`/`127.0.0.1` 이면 컨테이너에선 `host.docker.internal`(+ `host-gateway`).
- Linux 호스트에서 `FACTORY_SDK_SANDBOX_USER` 가 비어 있으면 **팩토리의 uid:gid** 로 돈다 — bind 마운트는
  숫자 소유권을 유지하므로 이미지의 uid 1000 이 클론에 아예 못 쓸 수 있다. macOS Docker Desktop 은
  소유권을 스스로 매핑한다(실측).

### 범위 (v1)

- **Node 계열**(react / react_native / node_api / ts_app)은 러너 이미지. **Python(`py_app`)은 자기 이미지**(`factory-ci-python:latest`, `FACTORY_CI_PYTHON_IMAGE` — Node 와 같은 읽기 전용 루트, project-stacks.md).
- 팩토리가 죽어 고아가 된 CI 컨테이너는 `ci_sandbox.sweep_orphans` 가 지운다 — **만든 프로세스가 죽은** 것만(라벨
  `factory.ci-sandbox.owner=<host>:<pid>`, 같은 호스트의 살아 있는 형제 것은 남긴다). 기동 때는 **모든 역할**이
  `ci_worker.start()` 전에 돈다(같은 `FACTORY_WORKER_ID` 로 재기동한 워커는 자기 TESTING 행을 임대를 기다리지 않고
  되돌리므로 그 전에 지워야 한다). 실행 중에는 모든 역할의 로컬 잡 `ci_orphan_sweep`(`sweep_orphans_periodic`)이
  임대의 1/4(15~60초, `sweep_interval_seconds`)마다 돈다 — 죽은 워커의 요청은 사망 뒤 임대의 2/3~1 이 지나야 다시
  집히므로 그 전에 지운다. 각 인스턴스는 자기 도커 데몬만, 자기 호스트의 죽은 주인 것만 지운다.
  `FACTORY_CI_BACKEND=local` 이면 돌지 않고, 실패(도커 없음·데몬 꺼짐 포함)는 회복될 때까지 한 번만 경고한다.
  ⚠️ 살아 있는 인스턴스가 하나도 없는 호스트는 거둘 주체가 없다(그 호스트의 다음 기동까지). ⚠️ 생존 판정은 이
  프로세스의 PID 네임스페이스 기준이라, 호스트명과 도커 소켓을 공유하는 컨테이너 안 팩토리가 있으면 살아 있는 형제를
  죽었다고 볼 수 있다(지금 그런 구성은 없다). 라벨이 생기기 전에 만든 컨테이너도 건드리지 않는다.

### Flutter 는 컨테이너가 아니라 macOS 호스트에서 (2026-10-10, `flutter_host_ci.py`)

- **왜**: Android 툴체인의 Linux 판은 x86_64 뿐이라, ARM Mac 에서 Flutter CI 컨테이너(`ghcr.io/cirruslabs/flutter`,
  amd64)는 에뮬레이션으로 돌았다. 실측(10-09): **Rosetta** 에서는 같은 `flutter build apk --release` 가 3번 중 2번
  Dart VM 단정(`dart::Assert::Fail` ← `dart::bin::File::Copy`, rc 134)으로 죽어 멀쩡한 커밋에 버그 티켓이 설 뻔했고
  (그래서 #87 이 재시도 후 인프라 오류로 돌렸다), Rosetta 를 끈 **QEMU** 에서는 콜드 빌드가 683초 만에 `Gradle build
  daemon disappeared unexpectedly` 로 실패했다(1회, 원인 미확인 — 템플릿의 데몬 `-Xmx8G` 가 컨테이너 `--memory` 6g
  보다 컸다). 네이티브 macOS 에는 에뮬레이션이 없고, iOS 는 어차피 macOS 에서만 빌드된다. 그래서 컨테이너 경로
  (`FACTORY_CI_FLUTTER_IMAGE`·`_MEMORY`·`_PLATFORM`, 캐시 볼륨, Dart VM 크래시 재시도)는 **지웠다**.
- 🔴 **잃은 것 = 격리.** 모델이 쓴 코드(Gradle 빌드 스크립트·pub 패키지 빌드 훅·테스트)가 **팩토리 사용자 권한,
  네트워크 그대로** 호스트에서 돈다 — 호스트 배포·Python 스택 호스트 CI 와 같은 수준이다(사용자 결정, 2026-10-10).
  홈 디렉터리의 파일(`~/.factory/` 의 토큰 파일 포함)과 `~/flutter` SDK 자체도 읽고 쓸 수 있다. 남은 장치:
  - **env 허용 목록**: 호스트 배포와 같은 `host_env_allowlisted` + `CI=1` + 툴체인 변수만
    (`post_commit_pipeline._child_env` 의 Flutter 분기, `flutter_host_ci.step_env`) — 팩토리 비밀은 env 로 안 간다.
    ⚠️ Unit Test 단계가 `env={**os.environ, "CI": "1"}` 를 넘겨 허용 목록 위에 비밀을 전부 되살리고 있었다(리뷰,
    재현: 테스트 env 에 `MYSQL_PASSWORD`) — 호스트면 `{"CI": "1"}` 만 넘긴다(py_app 호스트 CI 에도 있던 구멍).
    컨테이너는 `container_env` 가 스스로 거르므로 종전대로.
  - **아무것도 단계를 넘어 살지 않는다**(`host_ci_steps.py`): 호스트 단계(설치·Pre-test·`_run_step`)는
    `_communicate` 로 자기 세션에서 돌고, 끝나든·시간 초과든·취소든 그룹째 SIGKILL — `process.kill()` 만으로는
    `flutter build` 아래 자식이 살아남았다(이 변경으로 모든 호스트 CI 단계에 적용). Gradle 데몬은 setsid 로 그룹을
    떠나므로(`DaemonMain.maybeDetachProcess`) 명령줄에 그 실행의 `GRADLE_USER_HOME` 이 든 프로세스도 죽인다 — 그
    디렉터리는 한 실행만 쓰니 안전하다. 실측(10-10, 45초 제한 빌드): 데몬은 실제로 별도 세션이었고, 클라이언트 그룹을
    죽이자 5초 안에 스스로 끝났다 — 명령줄 정리는 그 뒷받침이다(실제 데몬 명령줄에 경로가 드는지는 미확인).
    팩토리가 단계 도중 죽으면 그 세션은 남으므로, 도는 단계마다 `<WORKSPACES_ROOT>/_host_ci_steps/*.json` 에 주인
    `<host>:<pid>` 를 적고 `host_ci_steps.sweep_orphans` 가(기동 때 모든 역할 + 주기 잡 `ci_orphan_sweep`) **주인이
    죽은** 단계를 끝낸다 — pgid 가 재사용됐을 수 있어 그 단계 디렉터리에서 일하는 그룹일 때만, 프로젝트 캐시를 쓰던
    프로세스는 그 캐시 락을 잡을 수 있을 때만(새 실행이 쓰는 중일 수 있다). 주인이 죽은 일회용 캐시(`cold-*/OWNER`)도
    지운다.
  - **데몬 없음**: `GRADLE_OPTS=-Dorg.gradle.daemon=false -Dkotlin.compiler.execution.strategy=in-process` — Gradle
    데몬은 3시간, Kotlin 데몬은 2시간 놀며 메모리를 쥔다.
- **툴체인**: 팩토리 PATH 의 `flutter`, Android SDK(`FACTORY_CI_ANDROID_HOME` → `ANDROID_HOME` → `ANDROID_SDK_ROOT` →
  `~/Library/Android/sdk` 중 `platforms/`·`licenses/` 가 있는 첫 곳 — 빈 디렉터리면 빌드가 실패해 코드 버그로 접수됐을
  것), JDK(`FACTORY_CI_JAVA_HOME` → `JAVA_HOME` → `/usr/libexec/java_home`, `bin/java` 가 있을 때만). 하나라도 없으면 그
  실행의 CI 백엔드가 `unavailable` 이다 — 단계가 돌지 않고 **버그 티켓 없이** 인프라 오류로 멈춘다(호스트 문제지
  코드 문제가 아니다). 이 Mac 은 `brew install --cask android-commandlinetools` 의 `sdkmanager --sdk_root=~/Library/Android/sdk`
  로 `platform-tools`·`platforms;android-36`·`build-tools;36.0.0`·`cmdline-tools;latest` 를 깔았다(NDK 는 첫 빌드 때
  Gradle 이 받는다). `FACTORY_CI_BACKEND` 는 Flutter 에 영향이 없다.
- **캐시**: pub·Gradle 캐시는 **프로젝트별 호스트 디렉터리** `<FACTORY_WORKSPACES_ROOT>/flutter_ci_cache/p{id}/{pub,gradle}`
  (`flutter_host_ci.cache_dirs` — 저장소 밖, 조상 `CLAUDE.md` 없음). **프로젝트끼리 공유하지 않는다**: Gradle 캐시의
  플러그인 JAR 는 빌드가 실행하는 코드라, 모델이 쓴 빌드가 다른 프로젝트 빌드에 심을 수 있다. 다만 격리가 없으니
  같은 사용자로 도는 빌드가 남의 캐시 디렉터리를 직접 건드리는 것까지 막지는 못한다.
  - **실행 하나만 쓴다**: 파이프라인 실행이 끝날 때까지 `flutter_cache_lock`(MySQL `GET_LOCK factory_flutter_cache_{id}`,
    대기 없음, fail-closed)을 쥐고, 못 잡으면 그 실행은 `flutter_ci_cache/cold-*` 의 일회용 캐시를 쓰고 끝나면 지운다
    (클론 안에 두면 `flutter analyze` 가 패키지까지 읽는다). Gradle 은 서로 조율하지 않는 빌드끼리
    GRADLE_USER_HOME 공유를 보장하지 않는다. ⚠️ 락 연결이 실행 도중 끊기면(MySQL 재기동·짧은 `wait_timeout`) 서버
    쪽 락이 풀리는데 실행은 모른 채 계속 쓴다.
  - **오염 차단**: 단계마다 먼저 `GRADLE_USER_HOME` 의 `init.d`·`init.gradle(.kts)`·`gradle.properties` 를 지운다
    (심볼릭 링크는 따라가지 않고 링크만) — Gradle 이 모든 빌드에 프로젝트 설정보다 먼저 읽는 파일이라, 모델이 쓴
    빌드가 심으면 그 커밋을 되돌려도 계속 돌았다. ⚠️ 막는 건 그 훅 4종뿐이다 — `caches/modules-2` 의 JAR,
    `wrapper/dists` 의 Gradle 배포본, `PUB_CACHE/hosted` 의 Dart 소스를 바꿔치기한 것은 다음 빌드가 그대로 실행하고
    탐지도 없다. 의심되거나 중간에 죽은 빌드로 캐시가 깨졌으면 `POST /api/projects/{id}/ci-cache/reset` 으로 비운다
    (그 프로젝트 CI 가 쓰는 중이면 409). 프로젝트 삭제도 그 디렉터리를 지운다 — 캐시 락을 잡았을 때만(`rmtree` 는
    `docker volume rm` 과 달리 쓰는 중인 것을 거부하지 않는다), 못 잡으면 경고만 남기고 둔다. 크기 상한·경보는 없다.
    일회용 캐시 삭제는 이벤트 루프 밖에서(`asyncio.to_thread`) — 2.4GB 를 동기로 지우면 루프가 멈춘다.
- ⚠️ **같은 `~/flutter` SDK 를 모든 실행이 나눠 쓴다** — 컨테이너에서는 실행마다 SDK 사본이었다. 두 프로젝트의 CI 가
  겹치면 flutter 도구의 시작 락에서 서로 기다릴 수 있다(미실측).
- ⚠️ **macOS 전용 가정**: 다른 OS 호스트에서도 같은 코드가 돌지만(툴체인만 있으면) 검증한 것은 이 Mac 뿐이다.
  예전 x86_64 Linux 서버라면 컨테이너가 네이티브였으나 그 경로는 지웠다.
- 실측(2026-10-10, 이 Mac(M 시리즈, 10코어·32GB), `flutter create` 앱, 실제 `PostCommitPipeline` 메서드 —
  `_flutter_backend` → `_install_dependencies` → `_run_step` Unit Test·Build): **콜드** pub get 2초 · `flutter test` 8초 ·
  `build apk --release` **178초**(NDK 첫 다운로드 포함) · **웜** 1초 · 6초 · **42초**, 둘 다 `app-release.apk` 41.9MB.
  두 실행 모두 끝난 뒤 Gradle/Kotlin JVM 이 하나도 남지 않았다. 캐시는 프로젝트당 2.4GB, SDK 는 NDK 포함 3.6GB.
  비교: 같은 앱이 Rosetta 컨테이너에서 콜드 297초에 크래시, QEMU 에서 683초에 실패했다. Pre-test(`flutter gen-l10n`)는
  l10n 을 안 쓰는 앱에서 실패 경고를 남기지만 종전부터 경고뿐이다.
- 코드 리뷰 클론은 이 변경 밖이다. 티켓 실행기 쪽 `dependency_prewarm_service` 는 아래 절에서 같은 원칙으로 고쳤다.
- egress: install·knip 은 `FACTORY_SDK_DEPS_PROXY` 를 주면 레지스트리 허용 목록 프록시를 탄다. 비우면 bridge 전체
  (LAN·`host.docker.internal` 포함)라 운영에서는 프록시를 권장. Batch E2E 는 DB 때문에 bridge.

### 실측 (2026-10-02, 로컬 Docker 29.8, memo-sandbox 클론, 실제 `PostCommitPipeline` 메서드)

- install → Unit Test → Build(`FRAMEWORK_COMMANDS["react"]` 그대로): 백엔드 `container`, 전부 PASS, 정리 OK, 잔여 컨테이너 0.
- 모델이 쓴 테스트에 옛 코드와 똑같이 `{**os.environ, "CI": "1"}` 를 넘겼다 → 컨테이너 안 `ANTHROPIC_API_KEY` = `absent`.
- **공격 재현**: `postinstall` 이 `node_modules/.bin/knip`(실행 위치·키를 기록)을 심음 → Code Hygiene 완료, 호스트 실행 흔적 **없음**.
- `.git/hooks`·`.git/config` 쓰기 → `Read-only file system`, 소스 트리는 쓰기 가능, install 정상.
- Batch E2E: 컨테이너에서 로컬 MySQL(`127.0.0.1` → `host.docker.internal`)에 `SELECT 1` PASS, 테스트가 본
  env = DB 변수뿐(`ANTHROPIC_API_KEY` absent).
- 없는 이미지: `auto` → 호스트로 폴백(로그 경고), `container` → RuntimeError, 단계 실행 → rc 125 `infra_error`.
- 전체 단위 테스트 결과는 호스트·컨테이너 동일(`memo-page.test.tsx` 3 failed / 21 passed — 기존 백로그).


## 의존성 선설치(prewarm)는 도구가 도는 곳에서 (2026-10-02)

`app/services/dependency_prewarm_service.py` (`install_location`, `prepare_for_ticket`) ·
`sdk_phase.deps_prep_enabled(backend=)` · `tests/test_dependency_prewarm_service.py`

티켓 실행 전에 `node_modules` 를 채우는 prewarm(#375 — `npx tsc --noEmit` 자기검증이 실제로 돌게)은
`npm install` 이고, 그건 저장소의 `postinstall` 을 실행한다 — **이전 티켓들의 모델이 쓴 코드**다.
그런데 이 설치는 실행 모드와 무관하게 호스트에서 팩토리 env 전체로 돌았다. 도구를 격리하는 모드에서는
격리를 실행 **앞** 단계에서 건너뛰는 셈이고, macOS 에서는 리눅스 컨테이너가 못 쓰는 darwin 바이너리를 깔았다.

규칙은 하나: **설치는 모델의 도구가 실제로 도는 곳에서.**

| 도구가 도는 곳 | `install_location` | 설치 |
|---|---|---|
| 호스트 (CLI 비격리) | `host` | 호스트 — 도구가 이미 같은 env 로 호스트에서 돈다. 새 구멍이 아니다(실측: postinstall 이 키를 봄 = 도구와 같은 수준) |
| SDK, 백엔드가 **`local` 로 해석됨** (`local` 지정 또는 `auto` + 도커 없음) | `host` | 호스트 |
| CLI 샌드박스 (`FACTORY_SANDBOX_MODE=docker`, execute phase 포함) | `container` | `sdk_executor.deps.prepare_node_modules` — **CLI 샌드박스 설정**(`FACTORY_SANDBOX_IMAGE`/`_DOCKER`/`_USER`, Linux 는 기본 팩토리 uid), 같은 절대경로, deps 망 |
| SDK 컨테이너 | `sdk-phase` | SDK phase 가 태스크 컨테이너 직전에(`prepare_workspace_deps`) — 여기선 안 함 |
| SDK 컨테이너 + `FACTORY_SDK_DEPS_PREP=off` | `none` | **하지 않는다** — 호스트로 내려가지 않는다 |
| SDK `container` 필수인데 도커 없음 | `none` | phase 자체가 실패한다 |

⚠️ **판단은 설정값이 아니라 해석된 백엔드로.** 이전 코드는 `deps_prep_enabled()` 를 설정값(`auto`)으로
판단해서, 도커가 꺼진 `auto` 에서 (1) 호스트 prewarm 을 건너뛰고 (2) SDK phase 는 컨테이너 설치를 시도해
실패한 뒤 (3) 모델에게 "샌드박스에 네트워크가 없으니 설치하지 말라"고 안내했다 — 실제로는 도구가
호스트에서 네트워크와 함께 돌고 있었다. 이제 `ticket_executor` 와 SDK phase 둘 다 `resolve_backend()`
결과를 쓴다.

⚠️ **설치 망은 phase 망이 아니다.** CLI phase 는 `factory-sandbox` + 모델 API 허용 목록 프록시로 묶이지만,
설치 컨테이너는 deps 설정(`FACTORY_SDK_DEPS_NETWORK`, 기본 `bridge` = 제한 없는 egress)을 쓴다. 예전의
호스트 설치보다는 좁지만(팩토리 env·파일시스템 없음) egress 제한은 한 단계 앞에서 빠진다. 운영에서는
`FACTORY_SDK_DEPS_NETWORK=factory-sandbox` + `FACTORY_SDK_DEPS_PROXY` + 프록시 허용 목록에 레지스트리를 둘 것.

⚠️ 위치는 `execute_ticket` phase 기준이다. `FACTORY_SANDBOX_PHASES` 로 재시도 phase
(`execute_ticket_with_constraints`)만 따로 격리하는 구성에서는 한쪽이 다른 OS 의 바이너리를 받는다(macOS).

실측 (2026-10-02, 로컬 Docker 29.8, memo-sandbox 클론, 실행 위치·키를 기록하는 postinstall):

- CLI 샌드박스 → `container`, 8.9s 설치, 리눅스 마커(`.factory-sdk-deps.json`), **호스트 실행 흔적 없음**
- CLI 호스트 → `host`, 3.1s, postinstall 이 호스트에서 키를 봄(도구와 같은 수준 — 기대된 결과)
- SDK 컨테이너 + prep off → `none`, `node_modules` 없음 / SDK 컨테이너 → `sdk-phase`

## 큐 길이 기준 자동 확장 (2026-10-03)

`app/services/autoscaler.py` · `app/services/worker_registry.py` · `app/models/worker_instance.py` ·
`GET /api/admin/fleet`, `POST /api/admin/fleet/{worker_id}/drain` · `tests/test_autoscaler.py`

#14~#16 으로 큐는 워커 N 대가 나눠 쓸 수 있게 됐고 #21 로 레이트리밋이 함대 사실이 됐다. 빠져 있던 것은
"N 건이 기다린다 → 워커 M 대" 로 바꾸는 루프였다. 기본 off(`FACTORY_AUTOSCALE=on`), 싱글턴 잡(scheduler / all).

### 세 조각

| 조각 | 무엇 | 왜 |
|---|---|---|
| 레지스트리 (`worker_instances`) | 모든 인스턴스가 `FACTORY_HEARTBEAT_SECONDS`(15s)마다 자기 행을 갱신 — 역할·포트·실행 중 티켓·파이프라인·**호스팅 중인 로컬 배포** | 클레임은 소유자 이름만 남겼지 누가 살아 있는지·얼마나 바쁜지는 아무도 몰랐다. 60s 무응답 = 죽음, 10분 뒤 행 삭제 |
| 드레인 | `state='draining'` → 두 큐(티켓·CI)가 `is_draining()` 에서 새 클레임 중단 → 가진 일은 끝까지 → **드레인 2박 연속 + 아무것도 안 들고 있으면** 스스로 SIGTERM(= `stop.sh` 와 같은 uvicorn 종료) | 축소가 "죽이기"가 아니라 "떠나기"여야 진행 중 티켓·파이프라인이 안 깨진다. 2박: 첫 박이 직전 클레임과 경합할 수 있다 |
| 오토스케일러 | 큐 → 목표 워커 수 → `LocalProcessProvider` 로 기동 / 유휴 워커 드레인. 결정은 `autoscale_events` 에 기록 | |

### "큐 길이" 는 행 수가 아니다

- **(저장소, 브랜치)당 동시에 한 건** (`TicketExecutor._busy_repo_keys`) — 같은 저장소에 10건이 쌓여도
  병렬 작업은 1 단위다. 티켓 수요 = 실행 중 + 대기 티켓의 **서로 다른 비점유 저장소 키 수**.
- 인스턴스당 슬롯: 티켓 `max_concurrent_executors`, CI `PIPELINE_CONCURRENCY`. 필요 워커 =
  ceil(수요 / 슬롯) 를 큐마다 계산해 큰 쪽.
- 수요를 없애는 게이트: 함대 레이트리밋 쿨다운(클레임 자체를 안 함), 관리자 실행기 잠금,
  `FACTORY_LLM_MAX_INFLIGHT`(그 이상 병렬은 실체가 없다).
- `[FACTORY_AUTOSCALE_MIN, FACTORY_AUTOSCALE_MAX]` 로 자른다 — 운영자가 띄운 워커·`all` 인스턴스도 센다.

### 행동

- **확장**: 목표 > 살아 있는 수 + 기동 중 → `FACTORY_AUTOSCALE_STEP` 만큼 기동. 기동 중인 것은 세어서 두 번
  띄우지 않는다. `FACTORY_AUTOSCALE_LAUNCH_TIMEOUT`(120s) 안에 하트비트가 없거나 프로세스가 죽으면 실패로
  기록·kill 하고 `FACTORY_AUTOSCALE_LAUNCH_BACKOFF`(300s) 동안 기동하지 않는다.
- **축소**: 살아 있는 수 > 목표 가 `FACTORY_AUTOSCALE_SCALE_DOWN_AFTER`(300s) 동안 **연속**이면 한 대만 드레인
  하고 타이머를 다시 시작한다. 대상은 **오토스케일러가 띄운, 아무것도 안 들고 있고, 로컬 배포가 없는**
  워커뿐(가장 젊은 것부터). 운영자가 띄운 워커·바쁜 워커·`min` 아래로는 내리지 않는다.
- **런처** `LocalProcessProvider`: 이 호스트에 `python -m uvicorn app.main:app` 을 `FACTORY_ROLE=worker`,
  고유 `FACTORY_WORKER_ID`(`auto-xxxxxx`), `FACTORY_AUTOSCALE_PORT_BASE`(8900)부터 빈 포트, `FACTORY_AUTOSCALE_MANAGED=1`
  로 띄운다. 자기 세션이라 스케줄러가 재시작돼도 살아남고, 새 스케줄러는 레지스트리로 **이어받는다**.
  자식이 스스로 종료하면 매 틱 `wait()` 으로 회수한다(안 하면 좀비 — 실측). 컨테이너·클라우드 런처는
  `launch()` 만 바꾸면 된다 — 축소는 런처가 필요 없다(워커가 스스로 떠난다).

⚠️ ~~로컬 배포(`CD_MODE=local`)를 든 워커는 떠나지 않는다~~ — **2026-10-03 해소.** 로컬 배포는 이제 `local_deployments` 테이블로 추적되는 **호스트 서비스**라 그걸 띄운 워커보다 오래 살고, 워커 종료가 앱을 내리지 않으므로 드레인을 막지 않는다(deployment.md "로컬 배포는 호스트 서비스").

### 🔴 함께 고친 것 — 선택 락이 워커 한 대에 붙어 있던 버그 (#14 부터)

`ticket_claim.claim_lock` 은 `GET_LOCK` 을 호출자의 **세션**으로 잡았다. 락 안의 결정이 commit 하면(`claim_ticket`)
`AsyncSession` 은 커넥션을 풀에 돌려주고, 그 사이 같은 프로세스의 다른 코루틴(하트비트·임대 갱신·실행 중 티켓)이
그 커넥션을 빌려 가면 `RELEASE_LOCK` 은 **다른 커넥션**에서 돌아 아무것도 풀지 못한다. 락은 이긴 프로세스의
풀 커넥션에 남는다 — 그 프로세스에겐 재진입 가능, 나머지 전부에겐 벽. 주석의 "세션이 닫히면 풀린다"는
틀렸다(세션을 닫으면 커넥션이 풀로 돌아갈 뿐 닫히지 않는다).

- 실측(오토스케일 1차 런, `max_concurrent_executors=1`, 워커 2): 99090 을 잡은 워커의 유휴 커넥션
  (`IS_USED_LOCK` → Sleep 66s+)이 `factory_ticket_claim` 을 계속 쥐었고, 다른 워커는 다른 저장소 티켓 99091 을
  **한 번도 잡지 못했다** — 99090 을 끝낸 첫 워커가 99091 까지 가져갔다. 워커가 둘인데 병렬성은 한 대 몫.
- MySQL 재현(커넥션 경합 포함): 옛 경로 → 컨텍스트 종료 후에도 락 보유 커넥션 존재(LEAKED), 새 경로 → 해제.
- 수정: 락을 **전용 커넥션**(`engine.connect()`)에서 잡고 같은 커넥션에서 푼다. 해제가 실패하면 그 커넥션을
  `invalidate()` 해 락을 쥔 채 풀로 돌아가지 않게 한다. 세 호출부(티켓 선택, CI 생성 결정, LLM 게이트웨이 admit)
  모두 이 한 함수를 지난다.
- 같은 종류: `evolution_pipeline._acquire/_release_evolution_lock` 도 잡을 때와 풀 때 **세션을 따로** 열었다 —
  **2026-10-05 수정**, 같은 방식(전용 커넥션을 실행 내내 쥐고, 해제·획득 오류면 `invalidate()`). MySQL 재현:
  해제 순간 다른 요청이 그 커넥션을 쓰고 있으면 옛 경로는 락이 **그 요청의 커넥션**에 남아 다음 실행이
  "another evolution is running" 으로 거부됐다. 새 경로는 해제 후 보유 커넥션 없음. (단 `run()` 은 지금
  프로덕션 호출부가 없다 — evolution_immune.py 참조.)

### 공유 로그 파일의 자정 회전 (2026-10-05)

스케줄러·워커·오토스케일 워커는 같은 체크아웃의 `logs/dev_factory.log` 하나에 쓰고, 각자 회전 핸들러를 가진다.
표준 `TimedRotatingFileHandler.doRollover` 가 자정에 두 번째로 회전하는 프로세스에서 하는 일은 **파이썬 버전마다
다르다.** ⚠️ 로컬은 3.10, alpha 는 3.12 였다.
- **≤3.11**: 대상 `dev_factory.log.<어제>` 가 있으면 **지우고** 이름을 바꾼다 → 첫 번째가 회전해 둔 **어제 하루치가
  통째로 사라지고** 그 이름엔 자정 직후 몇 줄만 남는다. 실측(3.10, 프로세스 4개, 각 400줄, 같은 회전 시각):
  표준 구현 **786/1600 줄만 남음**(리뷰 재현 216/1600), 수정본 1600/1600.
- **3.12**: 대상이 있으면 그냥 돌아가고 파일을 다시 열지 않는다 → 줄은 안 사라지지만 그 프로세스는 **오늘 줄을
  어제 파일에 계속 쓴다**(리뷰 실측). 수정본은 두 버전 모두 1600/1600, 날짜 분할 정상.
`CleanupTimedRotatingFileHandler.doRollover` 는 `logs/.dev_factory.log.rotate-lock` 에 `flock` 을 잡고, 자기가 연
파일이 이미 살아 있는 파일이 아니면(inode 비교 = 누가 먼저 회전함) 다시 열기만 한다. 잠금 파일 이름이 점으로
시작하는 이유: 보존 정리 glob `dev_factory.log.*` 에 걸려 잡힌 채 지워지면 잠금이 둘로 갈린다. 잠금 파일을 열지
못하면(다른 사용자가 남긴 파일 등) 잠금 없이 회전한다 — 예외로 빠지면 `rolloverAt` 이 안 움직여 **자정 이후 모든 줄이
버려진다**(리뷰 재현).

### 실측 (2026-10-03, 로컬, 스케줄러 1 + 오토스케일 0..2, 슬롯 1, 축소 대기 60s)

- 빈 큐: 목표 0, 기동 없음.
- 티켓 3건(245 에 2건, 246 에 1건) → **목표 2**(3이 아님: 저장소 2개) → 워커 2대 기동, 10초 안에 합류.
- (락 수정 후) 두 워커가 서로 다른 저장소 티켓을 **동시에** 실행(99092 → auto-55eac3, 99091 → auto-658274),
  같은 틱 경합에서 한쪽은 `claim lost`(2선 방어 정상).
- 99092 완료 후 여유 60초 → 유휴 auto-55eac3 **드레인 → 5초 뒤 스스로 종료**.
- 남은 auto-658274 는 두 파이프라인을 돌리고 로컬 배포 2개(4000·4001)를 호스팅 → 여유 3분 넘게 **드레인 안 됨**.
- 스케줄러만 재시작 → 워커는 살아남고(부모 pid 1) 새 스케줄러가 레지스트리로 이어받음(`managed=True`).
- 그 워커의 배포를 API 로 내림 → 60초 뒤 드레인 → 5초 뒤 종료. 함대는 스케줄러 1대로 복귀, 포트·프로세스 잔여 0.
- 발견 → 수정: 스스로 종료한 자식이 스케줄러 밑 좀비(`<defunct>`)로 남음 → provider 가 매 틱 `wait()`.

### 축소가 일상이 되면서 드러난 것 — 기동·종료가 "이 호스트에 나뿐"을 가정했다

드레인 → 스스로 종료가 일상 경로가 되자, 기동·종료 훅이 **호스트 전체**를 정리하던 것이 문제가 됐다(적대적 리뷰).

- **종료 스윕이 형제의 클론을 지웠다**: 종료 시 `cleanup_all_workspaces` 는 *자기* 실행 중 티켓만 건너뛰고 나머지
  `ticket_*`·`chat_*`·`spec_verify_*` 를 지웠다 — 같은 호스트의 다른 워커가 실행 중인 티켓의 클론까지.
  이제 **호스트 주인(scheduler / all)만** 스윕하고, 함대 전체의 살아 있는 클레임을 건너뛴다. 클레임을 못 읽으면
  아무것도 지우지 않는다.
- **워커 기동이 호스트·함대 복구를 돌렸다**: 질문·사양서·RAG·디자인 고착 행을 FAILED 로, 모든 남은 클론 삭제,
  Playwright `pkill`, 브라우저 테스트 리셋, 공유 `_prompt_only` 비우기 — 스케줄러가 지금 서빙 중인 것까지.
  `_recover_host_wide_state()` 로 묶어 호스트 주인만 돈다. 워커 기동은 자기 것(티켓 클레임 복구, 자기 라벨의
  샌드박스 컨테이너)만.
- 실측: 가짜 클론 3개(`ticket_`/`chat_`/`spec_verify_`)를 두고 워커 기동→종료 → **셋 다 생존**, 로그
  "Host-wide startup recovery skipped"; 스케줄러 기동 → 셋 다 정리("Cleaned up 3").

같은 리뷰에서 함께 고친 것:

- **선택 스냅샷**: 락이 실제로 동작하게 되자, 락 이전의 읽기(WAITING 해제 등)가 REPEATABLE READ 스냅샷을 고정해
  락 안에서 읽은 REGISTERED·점유 저장소가 직전 보유자의 클레임 이전 상태일 수 있었다 — 같은 저장소에 두 건.
  락을 잡기 **전에 commit** 한다.
- **max 초과**: 드레인 중인 워커(배포 때문에 남은 것 포함)를 `live` 에서 빼서 그만큼 더 띄웠다. 이제 상한은
  실행 중 + 기동 중 + **드레인 중**으로 센다.
- **fire-and-forget 모델 작업**(실패 RCA 등)도 부하다 — `claude_service` 의 활성 프로세스·세션이 있으면 나가지 않는다.
- **CI**: 드레인 전에 메모리에 올려 둔 요청은 클레임하지 않고 PENDING 으로 남긴다.
- **WAITING 해제**를 `unblock_waiting_tickets()` 로 빼서 오토스케일러 틱도 부른다 — 워커가 0 대면 아무도 해제하지
  않아 수요로 잡히지도 않았다.
- 워커는 `127.0.0.1` 에만 바인드(UI 를 서빙하지 않고, 실린 관리자 API 는 인증이 없다).
- 실측(LLM 비용 없음, `MIN=1`): 기동 → 합류 → 관리자 API 드레인 → 스스로 종료 → **좀비 없이 회수** → 최소치를 지키려
  교체 워커 기동(드레인 중인 것을 상한에 세서 max 를 넘지 않음).

남은 것(이번 범위 밖):

- ~~로컬 배포의 다중 인스턴스 문제~~ — 2026-10-03 해소(deployment.md).
- 모든 인스턴스가 같은 `logs/dev_factory.log` 에 쓴다 — 자정 회전이 프로세스마다 일어나 회전본을 서로 지울 수 있다.
  워커별 `logs/auto-*.log` 는 정리되지 않는다.
- 스케줄러가 재시작될 때 **아직 합류 전**이던 기동은 추적을 잃는다(합류하면 레지스트리로 이어받는다).
