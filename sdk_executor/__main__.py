"""CLI: python -m sdk_executor --workspace <dir> --prompt "<task>" [--model sonnet] [--json]

Runs one task with the agent loop on the host and every tool call inside a
`--network none` container. Exit code 0 on success, 1 otherwise.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .container import ContainerConfig
from .executor import DEFAULT_MAX_TURNS, DEFAULT_MODEL, run_task


def _parse(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="sdk_executor", description=__doc__)
    p.add_argument("--workspace", required=True, help="directory the task may see and change (a git clone)")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--prompt", help="task text")
    g.add_argument("--prompt-file", help="file containing the task text")
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS)
    p.add_argument("--max-budget-usd", type=float, default=None)
    p.add_argument("--image", default=None, help="override FACTORY_SDK_SANDBOX_IMAGE")
    p.add_argument("--task-id", default=None, help="label for the container name")
    p.add_argument("--json", action="store_true", help="print the full result as JSON")
    p.add_argument("--quiet", action="store_true", help="no per-event progress lines")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse(argv)
    prompt = args.prompt if args.prompt is not None else Path(args.prompt_file).read_text(encoding="utf-8")
    config = ContainerConfig.from_env()
    if args.image:
        config = ContainerConfig(**{**config.__dict__, "image": args.image})

    def progress(kind: str, data: dict) -> None:
        if args.quiet:
            return
        if kind == "tool_use":
            head = json.dumps(data["input"], ensure_ascii=False)[:160]
            print(f"  → {data['name']} {head}", file=sys.stderr)
        elif kind == "tool_result":
            mark = "✗" if data["is_error"] else "✓"
            print(f"  {mark} {data['name']}: {data['preview'][:120]}", file=sys.stderr)
        elif kind == "container_started":
            print(f"sandbox {data['name']} on {data['workspace']}", file=sys.stderr)

    result = asyncio.run(run_task(
        prompt, args.workspace, model=args.model, max_turns=args.max_turns, config=config,
        task_id=args.task_id, max_budget_usd=args.max_budget_usd, on_event=progress,
    ))

    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        status = "OK" if result.success else f"FAILED ({result.subtype})"
        cost = f"${result.total_cost_usd:.4f}" if result.total_cost_usd is not None else "n/a"
        print(f"[{status}] turns={result.num_turns} tool_calls={len(result.tool_calls)} "
              f"cost={cost} duration={result.duration_ms / 1000:.1f}s")
        print(result.summary)
        for err in result.errors:
            print(f"error: {err}", file=sys.stderr)
    return 0 if result.success else 1


if __name__ == "__main__":
    sys.exit(main())
