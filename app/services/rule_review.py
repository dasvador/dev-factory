"""Rule review — does one commit honour the guide's core rules?

The reviewer model gets the commit diff plus the guide's **core titles digest**, and the
same `search_guide` / `similar_cases` tools the executor had, so it can read a rule's body
before judging. It answers per rule with `violated` / `ok` / `na`.

Two callers, one judgement:

- `scripts/sdk_ticket_review.py` — measurement over past tickets (this is where the
  numbers in docs/architecture/sdk-executor.md come from).
- `post_commit_pipeline` — the same review as a pipeline step, **report-only** and **off by
  default** (`FACTORY_RULE_REVIEW=on`). Turning it on costs about $0.3-0.4 per ticket, which is
  why it is a decision and not a default.

Keeping both on one module is the point: if the pipeline judged differently from the
measurement, the measured conclusions would stop describing the running system.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent.parent

REVIEWS_DIR = ROOT / "ai_outputs" / "sdk_reviews"
DIFF_MAX_CHARS = 60_000
NOISE_FILES = ("project_structure.md", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml")
DEFAULT_MODEL = "sonnet"
DEFAULT_GUIDE = "web_dev_guide"

REVIEW_SYSTEM = """You review one code change made by an automated ticket executor against a development guide.

You are given:
1. The guide's CORE rules as a titles digest: a numbered MANDATORY checklist plus every heading of the core sections. The bodies are not included — call mcp__sandbox__search_guide with a heading or a symptom to read a rule's body before judging on it.
2. The commit diff the executor produced (noise files removed).

Judge ONLY rules that the diff actually touches. A rule about something the diff does not do is "na", not "ok".
For each rule you consider, answer with a verdict:
- "violated": the diff breaks the rule, with the exact line(s) as evidence
- "ok": the diff touches the rule's subject and follows it
- "na": the diff does not touch the rule's subject
Be strict about MANDATORY / MUST / NEVER rules and lenient about style. Do not invent rules that are not in the digest or a fetched body.

Judge the diff, never the absence of a diff. Two cases that are "na", not "violated":
- Code that ALREADY follows the rule and was not touched. "The implementation was not changed"
  is an observation, not a violation — an earlier ticket may have made it correct already.
- A test-only diff: it cannot break a rule about production code.
(Measured: a review of a tests-only commit filed the date-format rule as violated because the
implementation was untouched; the implementation had been correct since a previous ticket.)

Finish with ONE fenced JSON block, nothing after it:
```json
{"verdicts": [{"rule": "<rule title>", "status": "violated|ok|na", "evidence": "<diff line or reason>"}],
 "summary": "<one or two sentences>"}
```
"""


# ------------------------------------------------------------------ inputs ----

def ticket_diff(repo: str, sha: str, *, max_chars: int = DIFF_MAX_CHARS) -> Dict[str, Any]:
    """`git show` of one commit with noise files dropped and a size cap."""
    repo_path = Path(repo).expanduser().resolve()
    base = ["git", "--git-dir", str(repo_path)] if repo_path.name.endswith(".git") or (repo_path / "HEAD").exists() and not (repo_path / ".git").exists() else ["git", "-C", str(repo_path)]
    files = subprocess.run([*base, "show", "--pretty=format:", "--name-only", sha], capture_output=True, text=True, check=True).stdout.split()
    kept = [f for f in files if Path(f).name not in NOISE_FILES]
    if not kept:
        return {"files": [], "diff": "", "truncated": False, "dropped": files}
    patch = subprocess.run([*base, "show", "--pretty=format:%H %s", "--patch", sha, "--", *kept],
                           capture_output=True, text=True, check=True).stdout
    truncated = len(patch) > max_chars
    return {"files": kept, "diff": patch[:max_chars] + ("\n…[diff truncated]" if truncated else ""),
            "truncated": truncated, "dropped": [f for f in files if f not in kept]}


def core_digest_text(guide: str = DEFAULT_GUIDE) -> str:
    from app.services import guide_parts
    from app.services.guide_digest import core_digest

    content = (ROOT / "app" / "prompt_templates" / f"{guide}.md").read_text(encoding="utf-8")
    cfg = json.loads((ROOT / "app" / "prompt_templates" / "guide_config.json").read_text(encoding="utf-8"))["guides"].get(guide, {})
    parts = guide_parts.split_guide_parts(content, core_part_max=int(cfg.get("core_part_max", guide_parts.DEFAULT_CORE_PART_MAX)))
    return core_digest(parts, guide)


def build_review_prompt(ticket: Dict[str, Any], diff: Dict[str, Any], digest: str) -> str:
    files = "\n".join(f"- {f}" for f in diff["files"]) or "- (no reviewable files)"
    return (
        f"## Ticket #{ticket.get('id')}: {ticket.get('title', '')}\n\n"
        f"## Guide core (titles digest)\n{digest}\n\n"
        f"## Files changed\n{files}\n\n"
        f"## Diff\n```diff\n{diff['diff']}\n```\n"
    )


# ------------------------------------------------------------------ output ----

_JSON_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)


def parse_verdicts(text: str) -> Dict[str, Any]:
    """The last fenced JSON block → {verdicts: [...], summary}. Never raises."""
    blocks = _JSON_RE.findall(text or "")
    for raw in reversed(blocks):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        verdicts = []
        for v in data.get("verdicts") or []:
            if not isinstance(v, dict):
                continue
            status = str(v.get("status", "")).lower()
            if status not in ("violated", "ok", "na"):
                continue
            verdicts.append({"rule": str(v.get("rule", ""))[:200], "status": status, "evidence": str(v.get("evidence", ""))[:600]})
        return {"verdicts": verdicts, "summary": str(data.get("summary", ""))[:1000], "parsed": True}
    return {"verdicts": [], "summary": (text or "")[-600:], "parsed": False}


def review_record(ticket_id: int, sha: str, diff: Dict[str, Any], parsed: Dict[str, Any], *, model: str,
                  cost: Optional[float], searched: int, turns: Optional[int]) -> Dict[str, Any]:
    verdicts = parsed["verdicts"]
    return {
        "ticket": ticket_id, "commit": sha, "model": model,
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "files": diff["files"], "diff_truncated": diff["truncated"],
        "violations": sum(1 for v in verdicts if v["status"] == "violated"),
        "ok": sum(1 for v in verdicts if v["status"] == "ok"),
        "na": sum(1 for v in verdicts if v["status"] == "na"),
        "verdicts": verdicts, "summary": parsed["summary"], "parsed": parsed["parsed"],
        "reviewer_search_guide_calls": searched, "reviewer_turns": turns, "reviewer_cost_usd": cost,
    }


# ------------------------------------------------------------------ the run ----

async def run_reviewer(prompt: str, *, model: str, max_turns: int = 20,
                       ticket_id: Optional[int] = None, project_id: Optional[int] = None) -> Dict[str, Any]:
    """One SDK query on the host: no built-in tools, only the memory tools.

    Routed through the LLM gateway (`GatewayRefused` propagates: the pipeline step turns
    it into SKIP, the measurement script reports it)."""
    from app.services import llm_gateway

    async with llm_gateway.call(channel="sdk", phase_name="rule_review", ticket_id=ticket_id,
                                model=model, timeout_seconds=900) as gw:
        gw.io(input=prompt)                       # before the run: a crash still shows the prompt
        out = await _run_reviewer_unguarded(prompt, model=model, max_turns=max_turns, env=gw.cli_env(),
                                            project_id=project_id)
        gw.io(output=out.get("text", ""))
        gw.record(status="success" if out.get("text") else "failed", output_text=out.get("text", ""),
                  model=model, cost_usd=out.get("cost"), num_turns=out.get("turns"),
                  cli_result={"usage": out.get("usage") or {}})
        return out


async def _run_reviewer_unguarded(prompt: str, *, model: str, max_turns: int = 20,
                                  env: Optional[Dict[str, str]] = None,
                                  project_id: Optional[int] = None) -> Dict[str, Any]:
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, ToolUseBlock, create_sdk_mcp_server, query
    from app.services.model_alias import resolve_model_alias
    from app.services.sdk_memory_tools import build_memory_tools
    from sdk_executor.tools import SANDBOX_SERVER_NAME, tool_names

    tools = build_memory_tools(project_id)
    options = ClaudeAgentOptions(
        tools=[],
        mcp_servers={SANDBOX_SERVER_NAME: create_sdk_mcp_server(SANDBOX_SERVER_NAME, version="1.0.0", tools=tools)},
        allowed_tools=tool_names(tools),
        permission_mode="dontAsk",
        system_prompt=REVIEW_SYSTEM,
        model=resolve_model_alias(model),
        max_turns=max_turns,
        setting_sources=None,
        cwd=str(ROOT),
        **({"env": dict(env)} if env else {}),    # the CLI's trace env (llm_trace) — only when on
    )
    searched, final, last_text = 0, None, ""
    async for message in query(prompt=prompt, options=options):
        if isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, ToolUseBlock) and block.name.endswith("search_guide"):
                    searched += 1
                elif getattr(block, "text", None):
                    last_text = block.text
        elif isinstance(message, ResultMessage):
            final = message
    text = (final.result if final and final.result else last_text) or ""
    return {"text": text, "cost": getattr(final, "total_cost_usd", None) if final else None,
            "turns": getattr(final, "num_turns", None) if final else None, "searched": searched,
            "usage": dict(getattr(final, "usage", None) or {}) if final else {}}


async def review_ticket(ticket: Dict[str, Any], repo: str, *, model: str, dry_run: bool = False, guide: str = DEFAULT_GUIDE) -> Dict[str, Any]:
    sha = ticket["commit_hash"]
    diff = ticket_diff(repo, sha)
    prompt = build_review_prompt(ticket, diff, core_digest_text(guide))
    if dry_run:
        return {"ticket": ticket["id"], "commit": sha, "prompt_chars": len(prompt), "files": diff["files"], "prompt": prompt}
    if not diff["files"]:
        parsed = {"verdicts": [], "summary": "no reviewable files in the commit", "parsed": True}
        return review_record(int(ticket["id"]), sha, diff, parsed, model=model, cost=0.0, searched=0, turns=0)
    result = await run_reviewer(prompt, model=model, ticket_id=int(ticket["id"]),
                                project_id=ticket.get("project_id"))
    parsed = parse_verdicts(result["text"])
    return review_record(int(ticket["id"]), sha, diff, parsed, model=model, cost=result["cost"],
                         searched=result["searched"], turns=result["turns"])


def save_review(record: Dict[str, Any], out_dir: Path = REVIEWS_DIR) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"ticket_{record['ticket']}.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return path




# ------------------------------------------------------------------ the pipeline step ----


def rule_review_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Off by default: the review costs a model call per ticket (~$0.3-0.4 measured), so it
    is an explicit choice. `FACTORY_RULE_REVIEW=on` turns it on."""
    e = os.environ if environ is None else environ
    return (e.get("FACTORY_RULE_REVIEW") or "off").strip().lower() in ("1", "on", "true", "yes")


def rule_review_model(environ: Optional[Mapping[str, str]] = None) -> str:
    e = os.environ if environ is None else environ
    return (e.get("FACTORY_RULE_REVIEW_MODEL") or DEFAULT_MODEL).strip()


def summarise_record(record: Dict[str, Any]) -> str:
    """One line for the pipeline summary — the same shape Code Hygiene uses."""
    if not record.get("parsed"):
        return "Rule Review: unparseable reviewer answer (no verdicts)"
    n = record.get("violations") or 0
    if not n:
        return f"Rule Review: clean ({record.get('ok', 0)} rule(s) checked)"
    rules = [v["rule"] for v in record.get("verdicts", []) if v.get("status") == "violated"]
    head = "; ".join(r[:60] for r in rules[:3])
    more = f" (+{len(rules) - 3} more)" if len(rules) > 3 else ""
    return f"Rule Review: {n} violation(s) — {head}{more}"
