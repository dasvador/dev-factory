"""Where working clones live — deliberately OUTSIDE the factory repository.

The Claude CLI walks up from its `cwd` and auto-loads every ancestor `CLAUDE.md`
as memory. While the workspaces sat at `<repo>/isolated_workspaces/…`, that walk
reached the factory's OWN `CLAUDE.md` (154 KB), so every ticket — for every
project — paid ~64k tokens before its prompt was even assembled. Measured on the
alpha server with an empty directory and a one-call `say OK`:

    /home/ec2-user/factory-workspaces/_probe                     ->  48,919 tokens
    /home/ec2-user/dev-factory/isolated_workspaces/_probe    -> 112,838 tokens

i.e. a 63,919-token tax (~32% of a 200k window) on every CLI phase, which is what
pushed ticket #2834 (and #2837, where the clone carried a second copy) past the
window into `Prompt is too long` — with the assembled prompt itself well inside
its caps. Moving the root one level out of the repo removes it.

Anything that runs the CLI with `cwd=` a clone MUST anchor here. Paths built with
`tempfile.mkdtemp()` are already fine (`/tmp` has no ancestor `CLAUDE.md`).

Override with `FACTORY_WORKSPACES_ROOT` (absolute path) — used by tests and by any
deployment that wants the clones on a separate volume.
"""

import logging
import os
from pathlib import Path

# app/core/workspace_paths.py -> app/core -> app -> <repo root>
REPO_ROOT = Path(__file__).resolve().parent.parent.parent

# Sibling of the repo, not inside it. Keeping it adjacent (rather than /tmp) means
# a same-filesystem `mv` migrates the existing clones instantly and the dirs
# survive a tmp sweep mid-ticket.
_DEFAULT_ROOT = REPO_ROOT.parent / "factory-workspaces"

WORKSPACES_ROOT = Path(os.environ.get("FACTORY_WORKSPACES_ROOT") or _DEFAULT_ROOT).resolve()

# Per-ticket clones (ticket_*), plus the chat_* and spec_verify_* clones that share
# this root and are swept by the same cleanup.
ISOLATED_WORKSPACES_DIR = WORKSPACES_ROOT / "isolated_workspaces"

# CI worker clones (ci_request_*). Separate lifecycle, same reasoning.
CI_WORKSPACE_DIR = WORKSPACES_ROOT / "ci_workspace"

# cwd for CLI phases that need NO filesystem at all — prompt in, text out (guide and
# document summaries, ticket generation, spec MAP/REDUCE, health ping).
#
# ⚠️ **코드 리뷰는 더 이상 여기 속하지 않는다.** diff 텍스트만 보는 리뷰어는 "권한 검사가
# 없다" 같은 **부재**를 판정할 수 없어서(방어 코드가 diff 밖에 있으면 없는 것처럼 보인다)
# 고칠 것 없는 티켓을 만들었고, 그 실패가 prod 배포를 막았다(#3133 / p90 카카오 사고).
# 이제 `code_review_service` 는 대상 저장소 클론을 cwd 로 넘겨 Grep/Read 를 허용한다
# (`spec_code_verifier` 와 같은 방식). 클론은 `tempfile.mkdtemp()` = /tmp 라 팩토리
# CLAUDE.md 를 조상으로 갖지 않으므로 토큰 세금은 없다.
# They used to run at `os.getcwd()`, which start.sh pins to the repo root, so moving
# the CLONES out of the repo left them paying the full ancestor-CLAUDE.md tax — and
# they carry the biggest prompts in the system (a 200k-char review diff, a whole spec
# fold). An empty directory has no ancestor memory to load.
PROMPT_ONLY_CWD = WORKSPACES_ROOT / "_prompt_only"

# `TMPDIR` for every subprocess the post-commit pipeline spawns (install, unit test,
# build, batch E2E).
#
# 🔴 **`/tmp` 는 이 호스트에서 tmpfs 7.8GB = RAM 이다.** 파이프라인의 유닛 테스트가
# 거기서 jest 를 돌리는데, 티켓마다 클론 경로가 `ticket_{id}` 로 달라 **jest 가 실행마다
# 새 캐시 디렉터리를 만들고**(`jest_rs/<hash>`), `systemd-tmpfiles-clean.timer` 가
# `static`(비활성)이라 **아무도 치우지 않는다** ⇒ 재부팅 전까지 단조 증가한다.
#
# 실측(2026-08-31, uptime 6일 23시간):
#
#     /tmp  7.6G / 99%   ·  jest_rs 5.6G / 557개  ·  swap 8.0Gi 중 여유 44Mi
#     낡은 캐시(6h+ 미사용) 삭제 후 → /tmp 32% · **swap 여유 4.0Gi**
#
# tmpfs 5.1G 를 비웠더니 **스왑 4G 가 즉시 풀렸다** — tmpfs 가 스왑을 채우고 있었다는
# 인과가 직접 측정됐다. 그리고 그건 2026-08-24 호스트 먹통(스왑 고갈, 재부팅으로만
# 복구) 때 **끝내 규명되지 않았던 「무엇이 스왑을 채웠나」의 답**이다.
#
# ⚠️ 독립적으로 확실한 피해가 하나 더 있다 — 잔여가 117MB 까지 떨어졌었고, 파이프라인
# jest 가 거기 쓰므로 그대로 두면 **유닛 테스트가 엉뚱하게 실패**한다.
#
# 그래서 자식 프로세스의 `TMPDIR` 을 **디스크**(루트 47G 여유)로 돌린다. RAM/스왑에서
# 완전히 빠지고, 여기 쌓이는 것은 `cleanup_stale_subprocess_tmp()` 가 나이로 쓸어낸다.
SUBPROCESS_TMP_DIR = WORKSPACES_ROOT / "_subprocess_tmp"

# Pre-move locations. Retained ONLY so startup cleanup can sweep clones left behind
# by a pre-migration process — nothing new is ever written here. Without the sweep
# those stale trees sit inside the repo forever, dirtying `git status` and (worse)
# getting picked up by anything that globs the repo.
LEGACY_ISOLATED_WORKSPACES_DIR = REPO_ROOT / "isolated_workspaces"
LEGACY_CI_WORKSPACE_DIR = REPO_ROOT / "ci_workspace"


def prompt_only_cwd() -> str:
    """cwd for phases that are pure prompt-in / text-out.

    These used to run at ``os.getcwd()``, which ``start.sh`` pins to the repo root — so
    the CLI loaded the factory's own 154 KB ``CLAUDE.md`` as ancestor memory (~64k tokens)
    into EVERY guide/document summary, ticket generation, spec MAP/REDUCE, code review
    (code review has since moved to a repo clone — see the note above),
    browser test and RCA classification. Moving the ticket clones out of the repo did
    nothing for those, and they carry the largest prompts in the system: a 200k-char review
    diff, a hierarchical spec fold, a 300k-char guide slice. A guide summary that overflows
    is the worst of them — it falls back to up to 120k chars of raw guide and hands that to
    the ticket, which then overflows too.

    Lives here rather than in ``claude_service`` on purpose: the callers are services that
    tests routinely mock ``claude_service`` out of, and this is a path concern anyway.

    Fail-open: if the directory can't be created, fall back to the old behaviour rather
    than break the phase — a bigger prompt beats no execution.
    """
    try:
        PROMPT_ONLY_CWD.mkdir(parents=True, exist_ok=True)
        return str(PROMPT_ONLY_CWD)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "Could not create %s — falling back to the process CWD for a prompt-only phase",
            PROMPT_ONLY_CWD,
        )
        return os.getcwd()


def reset_prompt_only_dir() -> int:
    """Empty the prompt-only cwd. Startup only — nothing is meant to persist there.

    The directory's whole value is being empty, and it is shared by every prompt-only
    phase, so a file one phase leaves behind becomes ambient context for all the others.
    The case worth insuring against is narrow but silent and self-inflicted: a stray
    ``CLAUDE.md`` here would be loaded as memory into every summary, spec fold and code
    review — reintroducing the exact bug this root exists to prevent, in the one place
    nobody would think to look.

    Returns the number of entries removed. Never raises: a failed sweep must not stop the
    server from booting.
    """
    import shutil

    removed = 0
    try:
        if not PROMPT_ONLY_CWD.exists():
            return 0
        for item in PROMPT_ONLY_CWD.iterdir():
            try:
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    item.unlink()
                removed += 1
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).warning("Could not remove %s", item)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).warning("Could not sweep %s", PROMPT_ONLY_CWD)
    return removed


def ensure_workspace_dirs() -> None:
    """Create the workspace roots. Safe to call repeatedly.

    Creation only — the prompt-only sweep is a separate, startup-only call so that
    merely asking for the directories can never delete anything.
    """
    ISOLATED_WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)
    CI_WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    PROMPT_ONLY_CWD.mkdir(parents=True, exist_ok=True)
    SUBPROCESS_TMP_DIR.mkdir(parents=True, exist_ok=True)


def ancestor_memory_files(root: Path = None) -> list:
    """`CLAUDE.md` files the CLI would auto-load as memory for a phase whose cwd is under
    `root` — every ancestor's `CLAUDE.md` and `.claude/CLAUDE.md`.

    The default root is the repo's sibling, which is clean for a normal checkout. It is NOT
    clean for a checkout nested inside another repo — a git worktree at
    `<repo>/.claude/worktrees/<name>` puts its root at `<repo>/.claude/worktrees/factory-workspaces`,
    under the main repo's `CLAUDE.md`. Measured 2026-10-03 (one-line `say OK`, sonnet, cold):
    $0.156 / 38,544 cache-write tokens there vs $0.049 / 11,705 with no ancestor — every
    helper phase of every ticket paid ~27K tokens more, and the ledger read it as "the
    helper phases cost more than execution".
    """
    root = Path(root or WORKSPACES_ROOT).resolve()
    # the user's own memory is loaded whatever the cwd — moving the root cannot change it,
    # so naming it here would be a warning nobody can act on
    try:
        user_memory = (Path.home() / ".claude" / "CLAUDE.md").resolve()
    except Exception:  # noqa: BLE001
        user_memory = None
    found = []
    for d in (root, *root.parents):
        for f in (d / "CLAUDE.md", d / "CLAUDE.local.md", d / ".claude" / "CLAUDE.md"):
            if f.is_file() and f.resolve() != user_memory:
                found.append(f)
    return found


def subprocess_tmp_dir() -> str:
    """`TMPDIR` for pipeline subprocesses. Creates it — 없는 경로를 주면 npm 이 죽는다.

    ⚠️ 만들지 못하면 **`None` 을 돌려주고 호출부는 `TMPDIR` 을 건드리지 않는다.**
    이 기능은 디스크 위생이지 파이프라인의 정확성이 아니다 — 여기서 예외를 올리거나
    없는 경로를 넘기면 고치려는 것보다 나쁜 일(빌드·테스트 실패)이 난다.
    """
    try:
        SUBPROCESS_TMP_DIR.mkdir(parents=True, exist_ok=True)
        return str(SUBPROCESS_TMP_DIR)
    except OSError:
        return None


def cleanup_stale_subprocess_tmp(older_than_hours: int = 24) -> int:
    """오래 손대지 않은 자식 프로세스 임시물을 지운다. 지운 개수를 돌려준다.

    ⚠️ **나이로 자른다** — 어느 것이 어느 실행의 것인지 이름으로는 알 수 없다
    (jest 는 클론 경로 해시로 이름을 짓는다). 파이프라인 1회는 분 단위이므로
    24시간 손대지 않은 것은 사용 중일 수 없다.

    ⚠️ **`SUBPROCESS_TMP_DIR` 안만 건드린다.** `/tmp` 를 통째로 쓸면 안 된다 —
    거기엔 `jest_rs` 처럼 **살아 있는** 캐시와 남의 산출물이 섞여 있다.
    """
    import shutil
    import time

    if not SUBPROCESS_TMP_DIR.is_dir():
        return 0
    cutoff = time.time() - older_than_hours * 3600
    removed = 0
    for entry in SUBPROCESS_TMP_DIR.iterdir():
        try:
            if entry.stat().st_mtime >= cutoff:
                continue
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
            removed += 1
        except OSError:
            continue
    return removed
