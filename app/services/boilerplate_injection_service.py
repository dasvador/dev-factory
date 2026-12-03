"""Inject self-contained boilerplate utils into a cloned web workspace.

**Why this exists (the gap it closes).** The factory delivers pre-built boilerplate
to projects in two ways, and until now BOTH missed own-repo projects:

  1. `scripts/push_boilerplate_to_template.py` pushes files into the
     `jang2su-prototype` template — but only projects *branched* from that template
     (`auto_generate=true` → `project_{id}` branch) inherit them.
  2. The prompt guides (`social_login_guide.md` §11, etc.) reach every project, but
     the AI *regenerates* the files from them each ticket — the recurring-bug source
     (#1848 scrypt Buffer salt, #2169 breach policy, silent-mail #2168, …).

A project registered with its OWN git URL (e.g. `minnanocare-jp`) never branches from
the template, so it only ever got path (2): the bug-prone regeneration. This service
adds the missing delivery path — **dev-factory holds the verified files and injects
them into a web project's workspace at ticket-execution time**, regardless of which git
the project lives in. The AI then imports the verified file instead of recreating it.

**Contract (deliberately conservative):**
  - **web projects only** (the manifest is Next.js `src/...` paths).
  - **`src/` layout required** (Guard 1) — the manifest paths AND the files' own
    `@/...` imports assume the conventional `@/* → src/*` alias. Injecting into a
    project without `src/` would create orphan files whose imports don't resolve →
    build break. So we skip unless the clone already has a `src/` directory.
  - **auth-bearing projects only** (Guard 2) — the payload is email/password auth
    utilities, so we only deliver them to a project that actually does auth
    (`next-auth` in package.json, or an existing `src/app/api/auth` / `src/lib/auth`).
    This keeps password/CSRF/HIBP files out of unrelated web projects. A greenfield
    auth project's FIRST ticket has no marker yet → it falls back to the guide (which
    creates the file); from then on the repo carries it and injection is a no-op.
  - **copy ONLY IF ABSENT** — never clobber a file the project already has.
  - **leaf utils only** — no schema/route-coupled files (`db.ts` `_doInit`, the
    `/api/auth/password/*` routes, `password-session.ts`). Those bind to each
    project's adapter/schema and stay guide-only by design.
  - **best-effort** — any error is logged and swallowed; injection NEVER fails the ticket.

Source of truth for the files is `scripts/boilerplate/` (same copies the template-push
script uses), so the two delivery paths can never drift.
"""

import logging
import shutil
from pathlib import Path
from typing import List

logger = logging.getLogger(__name__)

# Repo root → scripts/boilerplate/ (this file is app/services/<name>.py).
_BOILERPLATE_DIR = Path(__file__).resolve().parents[2] / "scripts" / "boilerplate"

# repo-relative destination  ->  source path under scripts/boilerplate/
#
# Only self-contained, project-agnostic leaf utilities that are safe to drop into an
# arbitrary existing Next.js repo verbatim. This is the subset of the template-push
# manifest that needs no merging (unlike package.json / .gitignore) and no per-project
# wiring (unlike db.ts / the route handlers). `logger.ts` is the only cross-dependency
# (breached-password imports it); it ships with the bundle so the import always resolves.
INJECT_MANIFEST = {
    "src/utils/logger.ts": "src/utils/logger.ts",
    "src/lib/password.ts": "src/lib/password.ts",
    "src/lib/auth/csrf.ts": "src/lib/auth/csrf.ts",
    "src/lib/auth/breached-password.ts": "src/lib/auth/breached-password.ts",
}


def _has_auth_intent(root: Path) -> bool:
    """Heuristic: does this project actually do auth? (Guard 2)

    True if `next-auth` is declared in package.json, OR an auth surface already
    exists in the repo (`src/app/api/auth` or `src/lib/auth`). Errors → False
    (fail closed: when unsure, don't inject).
    """
    try:
        pkg = root / "package.json"
        if pkg.is_file():
            # Substring match is enough — we only need to know the dep is declared.
            if "next-auth" in pkg.read_text(encoding="utf-8", errors="ignore"):
                return True
        if (root / "src" / "app" / "api" / "auth").is_dir():
            return True
        if (root / "src" / "lib" / "auth").is_dir():
            return True
    except Exception as e:
        logger.warning(f"[Boilerplate] auth-intent check failed (treating as no): {e}")
    return False


def inject_boilerplate(working_dir: str, project_type: str) -> List[str]:
    """Copy missing boilerplate auth utils into a cloned web workspace.

    Args:
        working_dir: path to the cloned repo root (the web app root, i.e. where
            `src/` lives).
        project_type: the project's type string ("web" / "mobile" / "api").

    Returns:
        The list of repo-relative paths that were actually injected (empty if the
        project is non-web, has no `src/` layout, shows no auth intent, all files
        already existed, or anything went wrong).
    """
    injected: List[str] = []
    try:
        # Normalize enum-or-string; only web projects use this manifest.
        ptype = getattr(project_type, "value", project_type)
        if ptype != "web":
            return injected

        root = Path(working_dir)
        if not root.is_dir():
            logger.warning(f"[Boilerplate] working_dir not a directory, skipping: {working_dir}")
            return injected

        # Guard 1 — require the conventional Next.js `src/` layout (see contract).
        if not (root / "src").is_dir():
            logger.info(f"[Boilerplate] no src/ layout, skipping injection: {working_dir}")
            return injected

        # Guard 2 — only deliver the auth bundle to projects that actually do auth.
        if not _has_auth_intent(root):
            logger.info(f"[Boilerplate] no auth intent, skipping injection: {working_dir}")
            return injected

        for rel_dst, rel_src in INJECT_MANIFEST.items():
            src = _BOILERPLATE_DIR / rel_src
            dst = root / rel_dst
            if not src.is_file():
                # Boilerplate source missing in the factory checkout — skip this one,
                # don't abort the rest.
                logger.warning(f"[Boilerplate] source missing, skipping: {src}")
                continue
            if dst.exists():
                # only-if-absent: the project already has this file (or branched it from
                # the template). Never overwrite a possibly-customized version.
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            injected.append(rel_dst)

        if injected:
            logger.info(
                f"[Boilerplate] Injected {len(injected)} file(s) into {working_dir}: {injected}"
            )
    except Exception as e:  # never fail the ticket over boilerplate
        logger.warning(f"[Boilerplate] injection skipped (non-fatal): {e}")
    return injected
