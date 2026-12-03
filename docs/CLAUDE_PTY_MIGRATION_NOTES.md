# Claude PTY Migration Notes

> ⚠️ **Superseded 2026-09-24.** The PTY transport was removed; phases now run
> `claude --print --output-format json` over plain pipes. The paths listed below
> still go through the same runtime (`claude_pty_runtime.PTYPhaseSession`), only
> the transport changed. Current description:
> [ticket-execution-flow.md](architecture/ticket-execution-flow.md) → "CLI transport".

## Summary

Dev Factory's main ticket-processing Claude execution flow has been migrated from
pipe-based subprocess execution to a PTY-backed runtime with:

- one phase = one PTY session = one Claude process
- explicit completion markers
- phase-specific watchdogs
- process-group cleanup
- per-session raw/event logs

This document records what has been migrated, what still remains on legacy
subprocess execution, and the current operational boundaries.

## PTY-Migrated Paths

### Main Ticket Flow

- `analyze_and_summarize_documents`
- `execute_ticket`
- `update_project_structure`
- `update_documents_from_changes`
- `validate_and_fix_code_against_guides`

### Additional Ticket / Review / Analysis Paths

- `execute_ticket_with_constraints`
- `classify_evolution_intent`
- `generate_tickets_from_prompt`
- `generate_ticket_from_prompt`
- `summarize_recent_tickets_context`
- `analyze_logs_for_issues`
- `answer_project_question`
- `generate_bug_solution`
- `committee_review_security`
- `committee_review_correctness`
- `committee_review_architecture`
- `post_commit_code_review`
- `resolve_merge_conflicts`
- `resolve_rebase_conflicts_step`
- `browser_test_diff`
- `browser_test_full`

## Remaining Legacy Claude Execution

These paths still use direct Claude subprocess execution and are outside the
current migration scope.

### Other Services / Modules

- `spec_gen_service.py`
  - direct Claude CLI subprocess helper

- `app/design_forge/prompt/refiner.py`
  - direct Claude subprocess

- `app/design_forge/prompt/spec_analyzer.py`
  - direct Claude subprocess

- `app/design_forge/prompt/html_unifier.py`
  - direct Claude subprocess

## Not in Scope

The following areas were intentionally left out of the current PTY migration:

- spec generation
- Design Forge prompt / design helpers

## Runtime / Logging Notes

- PTY session logs are stored under `ai_outputs/pty_sessions/`
- each session stores:
  - `raw.log`
  - `events.jsonl`
  - `prompt.txt`

## Completion Contract

All PTY-migrated phases instruct Claude to emit exactly one completion marker:

`__AGENT_PHASE_DONE__:{...}`

The runtime treats this marker as the authoritative phase completion signal.

## Watchdog Notes

Phase watchdogs are registered in `ClaudeService._get_phase_watchdog()` and now
cover:

- ticket generation / classification
- main ticket execution
- retry execution
- review paths
- auxiliary analysis
- conflict resolution
- browser MCP testing

## Operational Caveats

- `ClaudeService._run_claude()` still exists as a compatibility wrapper, but it
  now routes through the PTY runtime instead of pipe-based subprocess execution.
- PTY execution is currently validated on POSIX-style environments.
- Browser MCP execution now uses the PTY runtime with `--mcp-config` passed
  through runtime helper `extra_args`.

## Recommended Next Step

If full repo-wide consistency is needed later, the next logical migration
targets are the remaining out-of-scope spec / Design Forge modules.
