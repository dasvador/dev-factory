"""Central Claude model alias → pinned model id mapping — the ONE table.

Call sites pass short aliases (e.g. "sonnet"); we resolve to a concrete pinned
model id at the moment the `--model` CLI arg is built, so the whole app runs on a
known version without touching the dozens of `model="sonnet"` call sites or the
`recommended_model` values stored in the DB.

Each alias has two forms:
- ``standard`` — every normal call (`resolve_model_alias`).
- ``long``     — the long-context (1M) form `context_budget.resolve_execution_model` swaps
  in when the clone's memory files would eat the window.

Both used to live in different files (here: sonnet only; `context_budget.py`: the long forms),
so "which model does `sonnet` mean" had two answers nobody saw side by side.

⚠️ Why sonnet's two forms are DIFFERENT models (not an oversight):
- ``claude-sonnet-4-6`` is pinned on purpose: it counts the same text as far fewer tokens
  (median tokens/char on 150k+ char prompts: sonnet-4-6 0.608 · opus-5 0.745 · sonnet-5
  0.807, n=616 — `tests/test_ticket_model_is_pinned.py`). On sonnet-5 the same ticket died
  of prompt_too_long where 4-6 / opus-5 survived (#3860). Do not "upgrade" it without
  re-measuring that ratio.
- ``claude-sonnet-4-6[1m]`` is NOT available on the subscription (measured 2026-10-28:
  "Usage credits required for 1M context"), so the long form has to be another model —
  ``claude-sonnet-5[1m]`` (1M window, so its token ratio does not matter there).

opus is pinned too (2026-10-28): before, "opus" went to the CLI unresolved and the CLI chose
the model (it was claude-opus-5 255/255, but a new opus would have changed it silently —
`code_review_service.py` asked for this pin).

Every id below was checked with one real call (`claude --print --model '<id>' 'say OK'` → OK,
2026-10-28). Add or change an id ONLY after doing the same — an unknown name kills the ticket.
"""

MODELS = {
    "sonnet": {"standard": "claude-sonnet-4-6", "long": "claude-sonnet-5[1m]"},
    "opus": {"standard": "claude-opus-5", "long": "claude-opus-5[1m]"},
}

# alias → concrete CLI model id (normal calls)
MODEL_ALIASES = {alias: forms["standard"] for alias, forms in MODELS.items()}

# alias → long-context form (context_budget)
LONG_CONTEXT_MODELS = {alias: forms["long"] for alias, forms in MODELS.items()}

# Unmapped values ("default", None, haiku…) are promoted to this when a long context is
# needed — see context_budget for why passing them through would kill the ticket.
DEFAULT_LONG_CONTEXT_MODEL = MODELS["opus"]["long"]


def resolve_model_alias(model):
    """Return the pinned model id for a known alias; pass through anything else
    (already-concrete ids, "default", None)."""
    if not model:
        return model
    return MODEL_ALIASES.get(model, model)
