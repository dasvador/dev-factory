"""
Storage helper for Project Question file attachments.

Files uploaded to POST /api/questions/ask are saved under
question_attachments/{question_id}/ and later copied into the
per-question isolated workspace so Claude CLI's Read tool can
reference them by path. Any file type is accepted (size-limited only).
"""
import logging
import mimetypes
import os
import re
import shutil
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

ATTACHMENT_ROOT = Path(__file__).parent.parent.parent / "question_attachments"
MAX_FILES_PER_QUESTION = 5
MAX_FILE_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB
# Note: extension/content-type is intentionally not restricted. Claude CLI's
# Read tool can view images and PDFs and read text files; other file types are
# accepted and copied into the workspace as-is.


def _safe_filename(name: str) -> str:
    """Strip directory traversal and unsafe characters from a filename.

    Unicode letters (CJK etc.) are preserved so non-ASCII deliverable names like
    `prompt_面談_第1表.md` survive intact — an allowlist of `[A-Za-z0-9._-]` would
    turn them into `prompt_____1_.md`. Only path separators, control chars, and
    filesystem-reserved chars are replaced; leading dots are stripped to avoid
    hidden/`..` names. Save and lookup both go through here, so they stay in sync.
    """
    base = os.path.basename(name or "").strip() or "file"
    base = re.sub(r'[\\/\x00-\x1f<>:"|?*]', "_", base)
    base = base.lstrip(".") or "file"
    return base[:120]


def ensure_question_dir(question_id: int) -> Path:
    d = ATTACHMENT_ROOT / str(question_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


# --- AI 생성 산출물(다운로드용) -------------------------------------------------
# Q&A 답변 중 Claude가 워크스페이스에 만든 파일을 영속화해 사용자가 브라우저에서
# 다운로드하게 한다. 표(CSV)는 비개발자용으로 .xlsx로도 변환한다.
OUTPUT_ROOT = Path(__file__).parent.parent.parent / "question_outputs"
MAX_OUTPUT_FILES = 10
MAX_OUTPUT_FILE_SIZE = 25 * 1024 * 1024  # 25 MB


def get_output_dir(question_id: int) -> Path:
    return OUTPUT_ROOT / str(question_id)


def _group_csv(csv_path: Path) -> bool:
    """그룹핑(반복값 비우기): 선두에서 연속으로 같은 값이 반복되는 컬럼을 그룹 첫 행에만
    남기고 나머지 행은 빈칸으로 만든다(계층적 — 좌측 컬럼이 비워진 경우에만 우측도 비움).
    예) 테이블명·설명이 같은 행들은 첫 행에만 표시, 나머지는 빈칸 → Excel에서 그룹처럼 보임.
    CSV를 제자리에서 다시 쓴다. 실패하면 원본을 그대로 둔다(반환 False)."""
    try:
        import csv as _csv
        with open(csv_path, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
            rows = list(_csv.reader(f))
        if len(rows) <= 2:  # 헤더 + 1행 이하면 그룹핑 의미 없음
            return False
        header, data = rows[0], rows[1:]
        prev = None
        out = []
        for row in data:
            disp = list(row)
            if prev is not None:
                blanked_left = True
                for c in range(len(row)):
                    if blanked_left and c < len(prev) and row[c] == prev[c] and row[c] != "":
                        disp[c] = ""          # 그룹 내 반복 → 빈칸
                    else:
                        blanked_left = False   # 값이 달라지면 그 우측은 비우지 않음
            out.append(disp)
            prev = row
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:  # BOM → Excel 한글 정상
            w = _csv.writer(f)
            w.writerow(header)
            w.writerows(out)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("CSV 그룹핑 실패 (%s): %s", csv_path.name, e)
        return False


def capture_output_files(question_id: int, working_dir: str) -> list:
    """답변 후 Claude가 클론에 새로 만든 파일(git untracked, 입력 이미지 제외)을
    question_outputs/{id}/로 캡처. CSV는 .xlsx로도 변환. output_files 메타 리스트 반환."""
    import subprocess
    wd = Path(working_dir)
    if not wd.exists():
        return []
    try:
        # -z (NUL-separated) avoids git's default C-quoting/octal-escaping of
        # non-ASCII filenames (core.quotePath=true). Without it, a Japanese/Korean
        # output filename comes back like "prompt_\351\235...md", which then fails
        # the `src.is_file()` check below and the file is silently dropped (no
        # download button). NUL separation also handles spaces/newlines in names.
        proc = subprocess.run(
            ["git", "-C", str(wd), "ls-files", "--others", "--exclude-standard", "-z"],
            capture_output=True, text=True, timeout=30,
        )
        candidates = [p for p in proc.stdout.split("\0") if p.strip()]
    except Exception as e:  # noqa: BLE001
        logger.warning("[Question#%d] output capture: git ls-files 실패: %s", question_id, e)
        return []

    saved = []
    out_dir = None
    for rel in candidates:
        if rel.startswith(".question_images/") or "/.question_images/" in rel or rel.startswith(".git"):
            continue
        src = wd / rel
        if not src.is_file():
            continue
        try:
            if src.stat().st_size > MAX_OUTPUT_FILE_SIZE:
                logger.info("[Question#%d] 산출물 용량 초과로 skip: %s", question_id, rel)
                continue
        except OSError:
            continue
        if out_dir is None:
            out_dir = OUTPUT_ROOT / str(question_id)
            out_dir.mkdir(parents=True, exist_ok=True)
        name = _safe_filename(os.path.basename(rel))
        dst = out_dir / name
        try:
            shutil.copy2(src, dst)
        except Exception as e:  # noqa: BLE001
            logger.warning("[Question#%d] 산출물 복사 실패 %s: %s", question_id, rel, e)
            continue
        if name.lower().endswith(".csv"):
            _group_csv(dst)  # 반복 선두값 비우기(그룹처럼 보이게). 실패해도 원본 csv 유지
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        saved.append({"filename": name, "size": dst.stat().st_size, "content_type": ctype})
        if len(saved) >= MAX_OUTPUT_FILES:
            break
    if saved:
        logger.info("[Question#%d] 산출물 %d개 캡처", question_id, len(saved))
    return saved


def delete_outputs(question_id: int):
    d = OUTPUT_ROOT / str(question_id)
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)


def save_upload(question_id: int, filename: str, data: bytes, content_type: Optional[str] = None) -> dict:
    """Save an uploaded file to question_attachments/{question_id}/.

    Returns a metadata dict suitable for storing in
    ProjectQuestion.attachments. Raises ValueError on validation
    failure (file too large).
    """
    if len(data) > MAX_FILE_SIZE_BYTES:
        raise ValueError(f"File too large: {len(data)} bytes (max {MAX_FILE_SIZE_BYTES})")

    safe_name = _safe_filename(filename)

    target_dir = ensure_question_dir(question_id)

    # Avoid filename collisions within the same question
    target_path = target_dir / safe_name
    if target_path.exists():
        stem = target_path.stem
        ext = target_path.suffix
        for i in range(1, 100):
            candidate = target_dir / f"{stem}_{i}{ext}"
            if not candidate.exists():
                target_path = candidate
                break

    target_path.write_bytes(data)

    detected_type = content_type or mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
    logger.info(f"[QuestionAttachment] Saved {target_path} ({len(data)} bytes, {detected_type})")

    return {
        "filename": target_path.name,
        "path": str(target_path.relative_to(ATTACHMENT_ROOT.parent)),
        "size": len(data),
        "content_type": detected_type,
    }


def copy_attachments_to_workspace(attachments: list, workspace_dir: str) -> list:
    """Copy saved attachment files into the isolated workspace so Claude CLI
    can reference them via its Read tool. Returns a list of workspace-relative
    paths the caller can embed in the prompt."""
    if not attachments:
        return []

    target_dir = Path(workspace_dir) / ".question_images"
    target_dir.mkdir(parents=True, exist_ok=True)

    copied = []
    project_root = ATTACHMENT_ROOT.parent
    for att in attachments:
        rel_path = att.get("path")
        if not rel_path:
            continue
        src = project_root / rel_path
        if not src.exists():
            logger.warning(f"[QuestionAttachment] Source missing, skipping: {src}")
            continue
        dest = target_dir / src.name
        try:
            shutil.copy2(src, dest)
            copied.append(f".question_images/{src.name}")
        except Exception as e:
            logger.warning(f"[QuestionAttachment] Copy failed {src} -> {dest}: {e}")

    return copied


def delete_attachments(question_id: int):
    """Remove all stored attachment files for a question (called on question delete)."""
    d = ATTACHMENT_ROOT / str(question_id)
    if d.exists():
        try:
            shutil.rmtree(d)
            logger.info(f"[QuestionAttachment] Deleted directory {d}")
        except Exception as e:
            logger.warning(f"[QuestionAttachment] Failed to delete {d}: {e}")


async def cleanup_old_attachments(older_than_days: int = 30) -> dict:
    """Periodic cleanup: delete attachment files for questions older than N days.

    The question DB row is preserved so Q&A history stays searchable — only
    the files and the `attachments` field are cleared.

    Returns a summary dict with counts (for logging / API response).
    """
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from sqlalchemy import select
    from app.models import async_session_maker
    from app.models.project_question import ProjectQuestion

    cutoff = (
        datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)
        - timedelta(days=older_than_days)
    )

    cleaned_questions = 0
    deleted_files = 0
    freed_bytes = 0
    errors: list = []

    async with async_session_maker() as db:
        result = await db.execute(
            select(ProjectQuestion).where(
                ProjectQuestion.created_time < cutoff,
                ProjectQuestion.attachments.isnot(None),
            )
        )
        questions = result.scalars().all()

        for q in questions:
            atts = q.attachments or []
            q_dir = ATTACHMENT_ROOT / str(q.id)
            if q_dir.exists():
                # Accumulate sizes from metadata (more reliable than disk stat
                # since the file may have been touched by the OS)
                for att in atts:
                    try:
                        freed_bytes += int(att.get("size") or 0)
                        deleted_files += 1
                    except Exception:
                        pass
                try:
                    shutil.rmtree(q_dir)
                except Exception as e:
                    errors.append(f"question {q.id}: {e}")
                    logger.warning(
                        f"[QuestionAttachment] Cleanup failed for question {q.id}: {e}"
                    )
                    continue
            # AI 산출물 디렉터리도 함께 정리
            o_dir = OUTPUT_ROOT / str(q.id)
            if o_dir.exists():
                shutil.rmtree(o_dir, ignore_errors=True)

            # Clear the attachments metadata even if the directory was already gone
            q.attachments = None
            cleaned_questions += 1

        if cleaned_questions:
            await db.commit()

    summary = {
        "cleaned_questions": cleaned_questions,
        "deleted_files": deleted_files,
        "freed_bytes": freed_bytes,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        "cutoff": cutoff.isoformat(),
        "older_than_days": older_than_days,
        "errors": errors,
    }
    logger.info(
        f"[QuestionAttachment] Cleanup done: cleaned {cleaned_questions} questions, "
        f"{deleted_files} files, {summary['freed_mb']} MB freed, "
        f"errors={len(errors)}"
    )
    return summary
