"""Docs service — serve the docs/integrations manual straight from the repo at
runtime, so editing the manual is a `git push` (no factory redeploy/restart).

Reuses the same pattern as conversation_service._fetch_project_structure:
authenticated `gh` CLI fetch (private repo, no token env needed) + short TTL
cache. Markdown is fetched, rendered to HTML, and relative image/link paths are
rewritten to /docs URLs. Images are fetched raw and served as bytes.
"""
import asyncio
import posixpath
import re
import time
from typing import Optional

import markdown as _md

# The manual lives in the factory repo itself.
from app.core.repo_defaults import FACTORY_REPO as _REPO  # noqa: E402
_REF = "main"
_BASE = "docs/integrations"          # everything under here is servable
_TTL = 300                           # seconds — content is live within this window
_MAX_BYTES = 2_000_000               # safety cap per file

# rel_path (under _BASE) -> (fetched_at, bytes_or_None)
_CACHE: dict = {}

# Left-nav model. Keeps the manual navigable without parsing index each time.
NAV = [
    ("시작", [("", "개요")]),
    ("개념", [("concepts/environments", "환경(dev/rc/prod)"),
              ("concepts/redirect-urls", "리다이렉트 URL 규칙")]),
    ("프로젝트 구성", [("guides/admin-project", "어드민 프로젝트"),
                   ("guides/project-merge", "브랜치별 프로젝트 합치기")]),
    ("소셜 로그인", [("guides/auth-google", "Google"),
                 ("guides/auth-line", "LINE"),
                 ("guides/auth-kakao", "Kakao")]),
    ("기타 연동", [("guides/payment-stripe", "결제 · Stripe"),
                ("guides/mail-resend", "메일 · SMTP"),
                ("guides/storage-s3", "스토리지 · S3"),
                ("guides/scheduled-jobs", "스케줄 잡"),
                ("guides/data-migration", "데이터 마이그레이션"),
                ("guides/knowledge-base", "지식베이스")]),
    ("참고", [("glossary", "용어집")]),
]

_IMG_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")
_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
         ".gif": "image/gif", ".webp": "image/webp", ".svg": "image/svg+xml"}


def _safe(rel: str) -> Optional[str]:
    """Normalize a repo-relative path under _BASE; reject traversal."""
    norm = posixpath.normpath(rel).lstrip("/")
    if norm.startswith("..") or norm == ".":
        return None
    return norm


async def _fetch(rel: str) -> Optional[bytes]:
    """Fetch `${_BASE}/${rel}` raw bytes from the repo via gh, TTL-cached."""
    rel = _safe(rel)
    if rel is None:
        return None
    cached = _CACHE.get(rel)
    if cached and (time.time() - cached[0]) < _TTL:
        return cached[1]
    content: Optional[bytes] = None
    path = f"repos/{_REPO}/contents/{_BASE}/{rel}?ref={_REF}"
    try:
        proc = await asyncio.create_subprocess_exec(
            "gh", "api", path, "-H", "Accept: application/vnd.github.raw",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _err = await asyncio.wait_for(proc.communicate(), timeout=15)
        if proc.returncode == 0 and out:
            content = out[:_MAX_BYTES]
    except Exception:
        content = None
    _CACHE[rel] = (time.time(), content)
    return content


def bust_cache():
    _CACHE.clear()


def is_image(rel: str) -> bool:
    return rel.lower().endswith(_IMG_EXT)


def image_mime(rel: str) -> str:
    return _MIME.get(posixpath.splitext(rel)[1].lower(), "application/octet-stream")


async def get_raw(rel: str) -> Optional[bytes]:
    return await _fetch(rel)


def _rewrite_links(html: str, page_dir: str) -> str:
    """Rewrite relative <img src> and <a href> to /docs URLs.

    page_dir = directory of the current page within _BASE (e.g. 'guides').
    """
    def resolve(src: str) -> Optional[str]:
        if re.match(r"^(https?:|mailto:|#|/)", src):
            return None  # external/anchor/absolute — leave as-is
        return _safe(posixpath.normpath(posixpath.join(page_dir, src)))

    def img_sub(m):
        src = m.group(2)
        r = resolve(src)
        return f'{m.group(1)}"/manual/raw/{r}"' if r else m.group(0)

    def href_sub(m):
        href = m.group(2)
        r = resolve(href)
        if not r:
            return m.group(0)
        if r.endswith(".md"):
            r = r[:-3]
        return f'{m.group(1)}"/manual/{r}"' if r else m.group(0)

    html = re.sub(r'(<img[^>]*\ssrc=)"([^"]+)"', img_sub, html)
    html = re.sub(r'(<a[^>]*\shref=)"([^"]+)"', href_sub, html)
    return html


async def render_page(rel: str) -> Optional[str]:
    """Fetch the .md at `rel` (no extension) under _BASE and return rendered HTML,
    or None if not found. `rel` '' means index."""
    rel = rel.strip("/")
    md_rel = f"{rel}/index.md" if rel == "" else f"{rel}.md"
    raw = await _fetch(md_rel)
    if raw is None:
        return None
    text = raw.decode("utf-8", "replace")
    html = _md.markdown(
        text, extensions=["tables", "fenced_code", "toc", "sane_lists", "attr_list"]
    )
    page_dir = posixpath.dirname(md_rel)
    return _rewrite_links(html, page_dir)
