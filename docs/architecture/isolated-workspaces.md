# Isolated Workspace System

> 이 문서는 `CLAUDE.md` 에서 분리됐다. 본문은 **한 글자도 바뀌지 않았다** —
> 옮긴 이유와 방법은 `scripts/split_claude_md.py` 에 있다.

**Critical Design Pattern**: Each ticket executes in its own isolated git clone to prevent conflicts.

- **Service**: `app/services/isolated_git_service.py`
- **Base Directory**: `workspace_paths.ISOLATED_WORKSPACES_DIR` (= `../factory-workspaces/isolated_workspaces/`, **outside the repo** — see [Directory Structure](../../CLAUDE.md#directory-structure))
- **Workspace Structure**:
  ```
  <workspaces root>/isolated_workspaces/
    ticket_{id}/                   # Per-ticket workspace (⚠️ 타임스탬프 없음 —
                                   #   `isolated_git_service.py` 의 `ticket_{ticket_id}`.
                                   #   그래서 **재시도가 같은 디렉터리를 재사용**하고,
                                   #   CLI 트랜스크립트 슬러그도 공유한다. 그 슬러그
                                   #   안에서 세션을 mtime 으로 고르면 죽은 재시도나
                                   #   보조 단계를 집는다 — `prompt_usage_probe` 참조.)
      fe/  # Frontend clone (if fe_project_id set)
      be/  # Backend clone (if be_project_id set)
  ```
- **Multi-Project Support**:
  - `create_isolated_workspace(ticket_id, fe_project, be_project)` accepts Project models
  - Clones repositories from `project.repository_url` and `project.repository_branch`
  - FE tickets: Only fe/ directory created
  - BE tickets: Only be/ directory created
  - Fullstack tickets: Both fe/ and be/ directories created
- **Lifecycle**: Created per ticket → AI processes in isolation → Cleaned up after completion
- **Concurrency**: Controlled by `settings.max_concurrent_executors` (default: 3)

#### Project Structure Caching

**Status**: Enabled (stored in git repository).

**Cache Location**: `{repo_root}/project_structure.md` (committed to git)

**Methods**:
- `get_project_structure(working_dir)` - Reads structure from git repository
- `save_project_structure(working_dir, content)` - Writes structure to git repository

**Behavior**:
- AI loads `project_structure.md` from git repository on ticket execution (if exists)
- Structure passed to AI prompts to avoid re-analysis
- **The document is maintained by the ticket AI itself**, inside the ticket's own commit, as a side effect of doing the work
- The dedicated post-commit regeneration phase **no longer runs** — `bootstrap_project_structure` only creates the document for a project that has none (see below)
- Structure file is version-controlled alongside code

⚠️ **Why there is no per-commit regeneration** (`claude_service.bootstrap_project_structure`): the phase used to rewrite the WHOLE document from model output after every commit, **in the ticket's critical path while holding the repo lock** (`TicketExecutor._busy_repo_keys` keys off `PROCESSING`, and the phase ran 109 lines ahead of the COMPLETED transition — so it cost the next same-repo ticket its wait too). Cost was O(document): over 980 measured runs, **91–99% timed out above 20k estimated tokens**, burning **113,001 seconds in 9 days of logs**, and the failure was invisible because a `None` return was logged as `No changes to project structure`. PRs #188–#196 bounded that cost (preflight, write guard, compaction, a NO_CHANGE fast path) — **#196 was rolled back at 3/8 false NO_CHANGE**, which is what prompted measuring whether the phase earned its place at all.

It did not. A natural experiment settled it: on project 80 the phase stopped producing commits entirely after **2026-07-28 08:12 UTC** — **it was timing out**, not being skipped (the preflight didn't merge until 08-04, a week later), so it kept burning its 600s watchdog per ticket and returning nothing. Yet `project_structure.md` kept being updated **accurately** by the ticket AI — `82,573 → 111,441 bytes (+35%) in three days, entirely from ticket commits`, with correct, delta-shaped content. Across four repositories ticket commits are **roughly half** of all changes to this document (p80 19/29, p70 14/29, p90 18/30, p91 14/30). The phase was also the larger source of **bloat** — same project, adjacent weeks, comparable ticket rate: **+1,087 bytes/ticket with the phase alive vs +481 without it**.

Removed with it: the preflight size check, `_record_structure_compaction_needed` + `data/structure_compaction_needed.json`, and the baseline-relative write guard (`_validate_structure_output`) — that guard protected *overwrites of an accumulated document* (22 measured destructions, 13–130KB collapsing to 54–1,959 bytes) and no path does that any more; it was already a no-op when there is no previous document. **Kept**: document injection into every ticket prompt, the compaction script (`scripts/compact_project_structure.py` — still needed, but the treadmill now runs at less than half speed), `_sanitize_structure_output`, and a header-only guard on the bootstrap write — the response must contain a **top-level (H1/H2)** header (`_MD_DOC_HEADER_RE`), which rejects **6 of 6** recorded destruction outputs (5 are headerless prose; the 6th, a 176-char truncated tail, resumes at an `###` sub-heading — that is why the rule is `#{1,2}`, not `#{1,6}`). No size floor: a legitimate *first* document starts at ~212 bytes and grows, so none can separate it from a 176-byte truncation; a false reject is self-healing anyway (the document stays absent, so the next ticket re-runs the bootstrap).

Quality did not regress across the freeze. The pre-registered line was "+20% worse on any metric **and** not explained by the recorded confounder". Windows are `BEFORE = 07-14 17:12 .. 07-28 17:12 KST` (14 days ending at freeze onset) and `FREEZE = 07-28 17:12 .. 08-02` (project 80's traffic ends 08-01), counting `tickets` rows for `project_id=80` by `created_time`:

| denominator | BEFORE | FREEZE | |
|---|---|---|---|
| `[Browser Test]` / **all tickets** (29/106 → 15/52) | 0.274 | 0.288 | +5% — does not cross the line |
| `[Browser Test]` / tickets with `title NOT LIKE '[%'` (29/64 → 15/14) | 0.453 | 1.071 | crosses, but see below |
| non-auth `[Browser Test]` / all tickets (24/106 → 3/52) | 0.226 | 0.058 | lower |

⚠️ **The ratio flips on the denominator, so state the query or don't state the number.** "All tickets" is the defensible one — Browser Test fires per *deployed commit*, and derived tickets deploy too; the human-ticket denominator collapses (64 → 14) simply because ticket registration paused. The second row's rise is the recorded confounder: **12 of the 15** freeze-window `[Browser Test]` tickets are auth-overhaul products (OAuth domain, `trustHost`, rate-limit, CSRF 403, security headers) versus 5 of 29 before, and that incident was written up *before* this analysis, so it is not post-hoc carving.

⚠️ **`base_ticket_execution.md` is what keeps the document alive now.** Its `project_structure.md` instructions are load-bearing — do not weaken them.
