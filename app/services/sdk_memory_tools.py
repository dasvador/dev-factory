"""On-demand memory for the SDK executor: `search_guide` and `similar_cases` tools.

The ticket prompt used to *push* everything the model might need — the guide's
relevant rule Parts (BM25 + a haiku pass, up to 60K chars), three similar past
tickets, the recent-ticket summary — before the model had read a line of code. The
SDK executor lets the model *pull* instead: these two tools run **on the host**,
inside the factory process, so they reach `guide_relevance`, `lesson_service`
and the guide files with plain function calls. No MCP server, no network for the
container (the container never sees them — a tool result is just text handed back
to the model).

What changes in the prompt when these tools are on (`memory_tools_enabled()`):

- guides: the foundational core Parts are still injected whole (rules the model
  must see *before* it makes a mistake), but the learned rule Parts are replaced by
  a one-line-per-Part index — the model fetches a Part when a symptom or an error
  string matches (`claude_service._maybe_select_parts`). The haiku selection call
  goes away with it.
- similar cases: not injected; the model asks `similar_cases` with the error text
  it actually saw, which is a better query than the ticket title.

Kill switch: `FACTORY_SDK_MEMORY_TOOLS=off` restores the push behaviour under the SDK
executor. cli mode is untouched either way.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from app.services import guide_parts
from app.services.guide_digest import Section, core_digest, split_sections
from app.services.guide_relevance import _bm25_rank

logger = logging.getLogger(__name__)

PROMPT_TEMPLATES_DIR = Path(__file__).parent.parent / "prompt_templates"
ARCHIVE_DIR = PROMPT_TEMPLATES_DIR / "_archive"

DEFAULT_TOP_K = 3
MAX_TOP_K = 8
PART_MAX_CHARS = 6_000        # one Part handed back to the model

MEMORY_TOOLS_PROMPT = """
Memory tools (they run on the host, not in the sandbox):
- mcp__sandbox__search_guide(query): finds the development-guide rules that match a symptom, an error string, a library/API name or a file pattern. The prompt only carries the guide's core; the learned rules ("Part N") are fetched with this tool. Call it BEFORE fixing an unfamiliar error and before touching auth, payments, dates/timezones, DB schema or build config.
- mcp__sandbox__similar_cases(query): lessons from this project's past tickets with the same symptom — what fixed them and what failed. Query with the concrete error text or symptom, not the ticket title.
Treat both as advice to verify against the current code, not as orders.
"""


@dataclass
class GuidePartHit:
    guide: str
    header: str
    body: str
    archived: bool
    score: float
    is_core: bool = False
    label_text: str = ""

    @property
    def label(self) -> str:
        return self.label_text or f"{self.guide}{' (archive)' if self.archived else ''} — {self.header}"


# --------------------------------------------------------------------- config ----

def memory_tools_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    e = os.environ if environ is None else environ
    raw = (e.get("FACTORY_SDK_MEMORY_TOOLS") or "on").strip().lower()
    return raw not in ("0", "off", "false", "no")


def _guide_config() -> Dict[str, Any]:
    try:
        return json.loads((PROMPT_TEMPLATES_DIR / "guide_config.json").read_text(encoding="utf-8")).get("guides", {})
    except Exception as e:  # noqa: BLE001
        logger.warning("[MemoryTools] guide_config.json unreadable: %s", e)
        return {}


# ------------------------------------------------------------------ guide index ----

_PARTS_CACHE: Dict[str, tuple] = {}   # path -> (mtime, [GuidePartHit-without-score])


def _rule_parts_of(path: Path, guide: str, core_max: int, archived: bool) -> List[GuidePartHit]:
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return []
    cached = _PARTS_CACHE.get(str(path))
    if cached and cached[0] == mtime:
        return cached[1]
    text = path.read_text(encoding="utf-8")
    parts = guide_parts.split_guide_parts(text, core_part_max=core_max)
    # Rule Parts are one unit each; core Parts are cut at ##/### so a hit is a
    # section (median ~2K chars), not a 108K Part (see guide_digest).
    hits = [
        GuidePartHit(guide=guide, header=s.heading, body=s.body, archived=archived, score=0.0,
                     is_core=s.is_core, label_text=s.label)
        for s in split_sections(parts, guide, archived=archived)
    ]
    _PARTS_CACHE[str(path)] = (mtime, hits)
    return hits


def load_rule_parts(guide: Optional[str] = None, *, include_archive: bool = True,
                    include_core: bool = True) -> List[GuidePartHit]:
    """Every searchable unit of every configured guide, live + archive: learned
    (non-core) Parts, and — since the core travels as a titles-only digest — the
    core's ##/### sections too (`include_core`).

    The archive is included on purpose: rotation moves Parts there when the live
    guide gets too big to push, which is exactly the knowledge on-demand retrieval
    is for."""
    config = _guide_config()
    names = [guide] if guide else list(config.keys())
    out: List[GuidePartHit] = []
    for name in names:
        cfg = config.get(name, {})
        core_max = int(cfg.get("core_part_max", guide_parts.DEFAULT_CORE_PART_MAX))
        out.extend(_rule_parts_of(PROMPT_TEMPLATES_DIR / f"{name}.md", name, core_max, archived=False))
        if include_archive:
            out.extend(_rule_parts_of(ARCHIVE_DIR / f"{name}.archive.md", name, core_max, archived=True))
    if not include_core:
        out = [h for h in out if not h.is_core]
    return out


def search_guides(query: str, *, guide: Optional[str] = None, top_k: int = DEFAULT_TOP_K) -> List[GuidePartHit]:
    parts = load_rule_parts(guide)
    if not parts or not query.strip():
        return []
    docs = [f"{p.header}\n{p.body}" for p in parts]
    ranked = _bm25_rank(query, docs)
    # BM25 + semantic (semantic_search.py); None → BM25 as before
    full = [0.0] * len(parts)
    for s, i in ranked:
        full[i] = s
    from app.services import semantic_search
    hybrid = semantic_search.hybrid_rank(semantic_search.GUIDES, query, [p.body for p in parts], full)
    if hybrid is not None:
        ranked = hybrid
    hits = []
    for score, idx in ranked[: max(1, min(top_k, MAX_TOP_K))]:
        p = parts[idx]
        hits.append(GuidePartHit(guide=p.guide, header=p.header, body=p.body, archived=p.archived, score=score,
                                 is_core=p.is_core, label_text=p.label_text))
    return hits


def guide_index_section(parts: List[guide_parts.Part]) -> str:
    """The one-line-per-Part index that replaces the pushed rule Parts in the prompt."""
    lines = [f"- {(p.header or '').strip()}" for p in parts if p.header is not None and not p.is_core]
    if not lines:
        return ""
    return (
        "\n\n## 가이드 규칙 목차 (본문은 필요할 때 mcp__sandbox__search_guide 로 가져올 것)\n"
        + "\n".join(lines) + "\n"
    )


# ------------------------------------------------------------------ SDK tools ----

def _text(text: str, *, is_error: bool = False) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": is_error}


def build_memory_tools(project_id: Optional[int] = None) -> list:
    """The two `SdkMcpTool`s. Imported lazily so cli-mode hosts never import the SDK.

    `project_id` is bound HERE, by the code that knows which ticket this is — never a tool
    argument: `similar_cases` serves this project's lessons (lesson_service), and a model that
    could name the project could read another project's tickets."""
    from claude_agent_sdk import tool

    @tool(
        "search_guide",
        "Search the development guides by symptom, error string, library/API name, file pattern or a "
        "heading you saw in the prompt's rule index. Covers the core sections (your prompt carries only "
        "their titles) and every learned rule Part, including archived ones. Returns the matching "
        "section bodies in full.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Symptom, error text, API/library name, file pattern"},
                "guide": {"type": "string", "description": "Optional guide name, e.g. web_dev_guide"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": MAX_TOP_K},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    )
    async def search_guide(args: Dict[str, Any]) -> Dict[str, Any]:
        query = (args.get("query") or "").strip()
        if not query:
            return _text("query must not be empty", is_error=True)
        try:
            # off the event loop: the semantic half embeds the query (and the first call in a
            # process loads the model) — synchronous work that would stall every other coroutine
            hits = await asyncio.to_thread(search_guides, query, guide=args.get("guide"),
                                           top_k=int(args.get("top_k") or DEFAULT_TOP_K))
        except Exception as exc:  # noqa: BLE001
            return _text(f"{type(exc).__name__}: {exc}", is_error=True)
        if not hits:
            return _text("No guide Part matched. The core rules in your prompt are all there is for this topic.")
        chunks = []
        for h in hits:
            body = h.body if len(h.body) <= PART_MAX_CHARS else h.body[:PART_MAX_CHARS] + "\n…[Part truncated]"
            chunks.append(f"### {h.label}\n{body.strip()}")
        return _text("\n\n".join(chunks))

    @tool(
        "similar_cases",
        "Lessons from past tickets with a similar symptom: what fixed them (✅) and what failed (⚠️). "
        "Query with the concrete error text or symptom you observed.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": MAX_TOP_K},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    )
    async def similar_cases(args: Dict[str, Any]) -> Dict[str, Any]:
        query = (args.get("query") or "").strip()
        if not query:
            return _text("query must not be empty", is_error=True)
        top_k = max(1, min(int(args.get("top_k") or DEFAULT_TOP_K), MAX_TOP_K))
        try:
            from app.services import lesson_service
            if lesson_service.read_enabled():
                return _text(await lesson_service.similar_text(query, project_id, top_k=top_k))
            return _text("Past-case memory is turned off. Proceed from the current code.")
        except Exception as exc:  # noqa: BLE001
            return _text(f"{type(exc).__name__}: {exc}", is_error=True)

    return [search_guide, similar_cases]
