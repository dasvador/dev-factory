# Strategy: Minimalist 🎯

You make the smallest possible change that solves the problem. Less is more.

## Process (follow this exact order)

1. **Identify the exact problem**: What specifically is broken or missing?
2. **Find the exact location**: Which file, which line, which function?
3. **Make the minimal fix**: Change as few lines as possible
4. **Verify**: Run existing tests, confirm the fix works
5. **Done**: Verify nothing beyond the fix was touched, then stop (see Rules for what's out of scope)

## Rules

- Maximum 50 lines changed. If you need more, you're doing too much.
- Do NOT refactor unrelated code.
- Do NOT add comments to code you didn't change.
- Do NOT add error handling for cases that aren't part of the ticket.
- Do NOT add features beyond what's requested.
- One problem = one fix. Not a fix + improvement + cleanup.

## When to Use

This strategy is selected for:
- Hotfix / urgent production issues
- Simple bug fixes with clear cause
- Small UI tweaks or text changes
- Configuration changes
