"""RAG 인제스트 파이프라인 (factory 측, 80번/minnanocare 등 제품용).

설계 근거: RAG_HANDOFF_minnanocare80.md (저장소=Prod RDS의 단일 공유 스키마 `factory_rag`).

흐름:
  파일/URL  ──parse──▶ text ──chunk──▶ ──embed(OpenAI)──▶ float32 패킹 ──▶ factory_rag.rag_chunks

핵심 결정(요약):
- **저장소 = Prod RDS의 `factory_rag`** 단일 공유 스키마. dev/prod·70/80 공유. write는 factory 단독.
  factory는 `CDClient.ENV_CONFIG["prod"]` 크리덴셜로 Prod RDS 접속(서버에서 도달 가능 검증됨).
- **공유 키 `repo_key` = repository_url 정규화(브랜치 무시)**. 70(main)·80(dev)이 같은 repo_key로 같은 KB.
- **임베딩 = OpenAI `text-embedding-3-small`**. 프로젝트가 등록한 OpenAI 키(project_api_keys>api_catalogs)로 호출.
  단위벡터로 저장 → 검색 시 내적(dot)=코사인. `openai` 패키지 미사용, httpx 직접 호출(factory ethos + ai_api_guide 규약).

이 모듈은 인제스트(write)만 담당. 리트리벌(read)은 나중에 minnanocare-jp 앱에서 factory_rag를 SELECT.
"""

import asyncio
import hashlib
import logging
import json
import os
import re
import struct
import tempfile
import uuid
from typing import Optional

import aiomysql
import httpx
from sqlalchemy import select

from app.models import async_session_maker, ApiCatalog, Project, ProjectApiKey
from app.services.cd_client_service import CDClient

logger = logging.getLogger(__name__)

# --- 설정 -------------------------------------------------------------------
# factory_rag는 기본적으로 Prod RDS(단일 공유 스토어)에 둔다. ENV_CONFIG[prod] 호스트 사용.
# 로컬/테스트에서는 RAG_DB_HOST 등 env로 오버라이드(아래 _rag_cfg 참조) — prod 동작은 불변.
RAG_DB_ENV = os.environ.get("RAG_DB_ENV", "prod")
RAG_DB_NAME = os.environ.get("RAG_DB_NAME", "factory_rag")
EMBED_MODEL = "text-embedding-3-small"
EMBED_DIM = 1536
EMBED_ENDPOINT = "https://api.openai.com/v1/embeddings"
EMBED_BATCH = 64             # 한 번에 임베딩할 청크 수
EMBED_TIMEOUT = 60.0

CHUNK_TARGET_CHARS = 1800    # 청크 목표 길이(일본어 혼합 기준 ~수백 토큰)
CHUNK_OVERLAP_CHARS = 200
MAX_CHUNKS_PER_SOURCE = 4000 # 폭주 방지 상한

# --- KB 컬렉션 + RAG 활성화 게이트 -------------------------------------------
# KB는 "이름 있는 컬렉션" 단위로 저장된다. 컬렉션 식별자 = `rag_repos.repo_key`(이제 kb_key,
# 예: "minnanocare-doc"). 프로젝트는 `Project.rag_collection_keys`(JSON 리스트)로 참조할
# 컬렉션을 고른다(다중 선택). 컬렉션은 프로젝트와 독립(이름 기반)이라 프로젝트를 지워도
# 컬렉션/다른 구독자가 깨지지 않는다. 활성화 게이트 = 참조 컬렉션 ≥1개면 on(별도 플래그 없음).
#
# (legacy) repo_key 허용목록 — 더 이상 게이트로 쓰지 않지만 테스트/호환을 위해 유지.
_DEFAULT_ENABLED_REPO_KEYS = {"github.com/woodangtt/minnanocare-jp"}
RAG_ENABLED_REPO_KEYS = {
    k.strip() for k in os.environ.get("RAG_ENABLED_REPO_KEYS", "").split(",") if k.strip()
} or _DEFAULT_ENABLED_REPO_KEYS


def is_rag_enabled(repo_key: Optional[str]) -> bool:
    """(legacy) repo_key 허용목록 포함 여부. 현재 게이트엔 미사용(테스트 호환 유지)."""
    return bool(repo_key) and repo_key in RAG_ENABLED_REPO_KEYS


def slugify_kb(name: Optional[str]) -> str:
    """컬렉션 kb_key/세그먼트 슬러그: 소문자·영숫자/하이픈만(공백·특수문자→하이픈)."""
    s = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return s or "kb"


async def _project_name(project_id: int) -> Optional[str]:
    async with async_session_maker() as db:
        p = (await db.execute(select(Project).where(Project.id == project_id))).scalars().first()
    return p.name if p else None


async def suggest_collection_key(project_id: int, child: str = "") -> str:
    """업로드 자동분류용 제안 kb_key = {프로젝트명 슬러그}-{child 슬러그}(child 없으면 -default)."""
    base = slugify_kb(await _project_name(project_id) or f"p{project_id}")
    return f"{base}-{slugify_kb(child) if child else 'default'}"


def _coerce_keys(keys) -> list:
    """rag_collection_keys 값을 리스트로 정규화(JSON 컬럼이 str로 올 때 방어)."""
    if isinstance(keys, str):
        try:
            keys = json.loads(keys)
        except Exception:  # noqa: BLE001
            keys = None
    return [k for k in (keys or []) if k]


async def _project_collection_keys(project_id: int) -> list:
    """프로젝트가 참조하는 컬렉션 kb_key 리스트(없으면 [])."""
    async with async_session_maker() as db:
        p = (await db.execute(select(Project).where(Project.id == project_id))).scalars().first()
    return _coerce_keys(getattr(p, "rag_collection_keys", None) if p else None)


async def is_rag_enabled_for_project(project_id: int) -> bool:
    """프로젝트의 RAG 사용 여부 = 참조 컬렉션이 1개 이상인가 (API/대화/프론트 게이트용)."""
    return len(await _project_collection_keys(project_id)) > 0


async def add_collection_to_project(project_id: int, kb_key: str) -> None:
    """프로젝트의 rag_collection_keys에 kb_key 추가(중복 방지) — 업로드 시 자동 구독."""
    async with async_session_maker() as db:
        p = (await db.execute(select(Project).where(Project.id == project_id))).scalars().first()
        if not p:
            return
        cur = _coerce_keys(getattr(p, "rag_collection_keys", None))
        if kb_key not in cur:
            p.rag_collection_keys = cur + [kb_key]
            await db.commit()


_schema_ready = False
_schema_lock = asyncio.Lock()

# fire-and-forget 태스크는 참조를 잡아두지 않으면 GC가 실행 중에 수거한다
# ("Task was destroyed but it is pending"). 이벤트루프는 태스크를 weak ref로만 들고 있으므로
# 강참조를 유지하다 완료 시 해제한다. (alpha 3.9 KB 업로드가 이 이유로 인제스트 안 됐었음)
_background_tasks: set = set()


def spawn_background(coro) -> asyncio.Task:
    """RAG fire-and-forget 코루틴을 참조 유지하며 실행(GC로 인한 조기 파괴 방지)."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


# --- repo_key 정규화 (⚠️ 앱(TS) 측 리트리벌과 바이트 단위로 동일해야 함) -----------
def normalize_repo_key(url: str) -> str:
    """repository_url → 정규화된 repo_key (브랜치 무시).

    규칙: 소문자 + 스킴 제거 + SCP형(`git@host:owner/repo`) → `host/owner/repo`
          + 말미 `.git` 제거 + 말미 `/` 제거.
    예) https://github.com/WooDangTT/minnanocare-jp.git → github.com/woodangtt/minnanocare-jp
    """
    s = (url or "").strip().lower()
    s = re.sub(r"^(https?://|git@|ssh://git@|git://)", "", s)
    s = s.replace("github.com:", "github.com/")  # git@github.com:owner/repo
    s = re.sub(r"\.git$", "", s)
    return s.rstrip("/")


# --- RAG 스토어(Prod RDS) 접속 ------------------------------------------------
def _rag_cfg() -> dict:
    # 로컬/테스트 오버라이드: RAG_DB_HOST가 설정되면 RAG_DB_* env를 사용(prod RDS 대신).
    host = os.environ.get("RAG_DB_HOST")
    if host:
        return {
            "DB_HOST": host,
            "DB_PORT": os.environ.get("RAG_DB_PORT", "3306"),
            "DB_USER": os.environ.get("RAG_DB_USER", "root"),
            "DB_PASSWORD": os.environ.get("RAG_DB_PASSWORD", ""),
        }
    return CDClient.ENV_CONFIG[RAG_DB_ENV]


async def _connect_rag(use_db: bool = True):
    """factory_rag(Prod RDS) 접속. use_db=False면 DB 미선택(스키마 생성용)."""
    cfg = _rag_cfg()
    return await aiomysql.connect(
        host=cfg["DB_HOST"],
        port=int(cfg["DB_PORT"]),
        user=cfg["DB_USER"],
        password=cfg["DB_PASSWORD"],
        db=RAG_DB_NAME if use_db else None,
        autocommit=False,
        charset="utf8mb4",
    )


_DDL = [
    f"CREATE DATABASE IF NOT EXISTS {RAG_DB_NAME} "
    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci",
    # rag_repos = **KB 컬렉션**. `repo_key`가 곧 컬렉션 식별자(kb_key, 예: "minnanocare-doc")이고
    # UNIQUE(원래 설계 유지). `owner_project_id`는 자동분류(이름 prefix) 출처일 뿐 소유/생명주기와
    # 무관(non-unique, nullable) — 한 프로젝트가 여러 컬렉션을 만들 수 있고, 프로젝트를 지워도
    # 컬렉션은 독립적으로 살아있다. `repo_url`은 레거시 호환용(nullable).
    f"""CREATE TABLE IF NOT EXISTS {RAG_DB_NAME}.rag_repos (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        repo_key VARCHAR(512) NOT NULL,
        owner_project_id BIGINT NULL,
        repo_url VARCHAR(1024) NULL,
        display_name VARCHAR(255),
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY uq_repo_key (repo_key)
    ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci""",
    f"""CREATE TABLE IF NOT EXISTS {RAG_DB_NAME}.rag_sources (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        repo_id BIGINT NOT NULL,
        origin_project_id BIGINT NULL,
        type ENUM('file','url') NOT NULL,
        title VARCHAR(512),
        origin VARCHAR(1024) NOT NULL,
        origin_hash CHAR(64) NOT NULL,
        category VARCHAR(100),
        lang VARCHAR(10) DEFAULT 'ja',
        status ENUM('pending','processing','ready','failed') NOT NULL DEFAULT 'pending',
        error TEXT,
        chunk_count INT DEFAULT 0,
        embed_model VARCHAR(64),
        uploaded_by VARCHAR(255),
        uploaded_email VARCHAR(255),
        src_conversation_id INT,
        s3_bucket VARCHAR(255),
        s3_key VARCHAR(1024),
        is_enabled TINYINT NOT NULL DEFAULT 1,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        KEY idx_src_repo (repo_id, is_enabled, status),
        UNIQUE KEY uq_src_dedup (repo_id, origin_hash)
    ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci""",
    f"""CREATE TABLE IF NOT EXISTS {RAG_DB_NAME}.rag_chunks (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        source_id BIGINT NOT NULL,
        repo_id BIGINT NOT NULL,
        chunk_index INT NOT NULL,
        content MEDIUMTEXT NOT NULL,
        content_tokens INT,
        embedding MEDIUMBLOB NOT NULL,
        embedding_dim SMALLINT NOT NULL DEFAULT 1536,
        embed_model VARCHAR(64) NOT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        KEY idx_chunk_repo (repo_id),
        KEY idx_chunk_source (source_id),
        FULLTEXT KEY ft_content (content) WITH PARSER ngram
    ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci""",
]


async def ensure_schema() -> None:
    """factory_rag DB·테이블을 보장(idempotent, 프로세스당 1회). 실패는 전파(인제스트 불가)."""
    global _schema_ready
    if _schema_ready:
        return
    async with _schema_lock:
        if _schema_ready:
            return
        conn = await _connect_rag(use_db=False)
        try:
            async with conn.cursor() as cur:
                for stmt in _DDL:
                    await cur.execute(stmt)
                # 기존 rag_sources 테이블에 S3 원본 보관 컬럼 보강(멱등).
                # CREATE TABLE IF NOT EXISTS는 이미 있는 테이블의 컬럼을 추가하지 않고,
                # MySQL은 ADD COLUMN IF NOT EXISTS를 지원하지 않으므로 information_schema로 확인.
                for col, coldef in (
                    ("s3_bucket", "VARCHAR(255)"),
                    ("s3_key", "VARCHAR(1024)"),
                ):
                    await cur.execute(
                        "SELECT COUNT(*) FROM information_schema.columns "
                        "WHERE table_schema=%s AND table_name='rag_sources' AND column_name=%s",
                        (RAG_DB_NAME, col),
                    )
                    (exists,) = await cur.fetchone()
                    if not exists:
                        await cur.execute(
                            f"ALTER TABLE {RAG_DB_NAME}.rag_sources ADD COLUMN {col} {coldef}"
                        )
                # 컬렉션 모델 보강(멱등) — 기존(원본) 스키마에서 추가 컬럼만 더한다.
                # repo_key UNIQUE(uq_repo_key)는 원본 그대로 유지(=컬렉션 식별자). 키 교체/백필 없음.
                #   rag_sources.origin_project_id (업로드 출처 프로젝트, nullable)
                #   rag_repos.owner_project_id (자동분류 prefix 출처, nullable, non-unique)
                await cur.execute(
                    "SELECT COUNT(*) FROM information_schema.columns "
                    "WHERE table_schema=%s AND table_name='rag_sources' AND column_name='origin_project_id'",
                    (RAG_DB_NAME,),
                )
                if not (await cur.fetchone())[0]:
                    await cur.execute(
                        f"ALTER TABLE {RAG_DB_NAME}.rag_sources ADD COLUMN origin_project_id BIGINT NULL"
                    )
                await cur.execute(
                    "SELECT COUNT(*) FROM information_schema.columns "
                    "WHERE table_schema=%s AND table_name='rag_repos' AND column_name='owner_project_id'",
                    (RAG_DB_NAME,),
                )
                if not (await cur.fetchone())[0]:
                    await cur.execute(
                        f"ALTER TABLE {RAG_DB_NAME}.rag_repos ADD COLUMN owner_project_id BIGINT NULL"
                    )
                # repo_url을 nullable로 완화(이름 기반 컬렉션은 repo_url 없음). NOT NULL이면 ALTER.
                await cur.execute(
                    "SELECT is_nullable FROM information_schema.columns "
                    "WHERE table_schema=%s AND table_name='rag_repos' AND column_name='repo_url'",
                    (RAG_DB_NAME,),
                )
                row = await cur.fetchone()
                if row and row[0] == "NO":
                    await cur.execute(
                        f"ALTER TABLE {RAG_DB_NAME}.rag_repos MODIFY COLUMN repo_url VARCHAR(1024) NULL"
                    )
            await conn.commit()
            _schema_ready = True
            logger.info("[RAG] factory_rag schema ensured")
        finally:
            conn.close()


async def get_or_create_collection(conn, kb_key: str, owner_project_id: Optional[int] = None,
                                   display_name: Optional[str] = None) -> int:
    """kb_key(컬렉션 이름)로 rag_repos(=컬렉션) upsert → collection_id 반환.

    kb_key UNIQUE라 같은 이름이면 같은 컬렉션. 최초 생성 시 owner_project_id/display_name 기록
    (자동분류 출처 표시용). 이미 있으면 display_name만 갱신(owner는 최초값 보존).
    """
    async with conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO rag_repos (repo_key, owner_project_id, display_name) "
            "VALUES (%s, %s, %s) "
            "ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id), "
            "display_name=COALESCE(VALUES(display_name), display_name)",
            (kb_key, owner_project_id, display_name or kb_key),
        )
        await cur.execute("SELECT LAST_INSERT_ID()")
        row = await cur.fetchone()
        return int(row[0])


async def _collection_ids_for_keys(conn, kb_keys: list) -> list:
    """kb_key 리스트 → 존재하는 collection_id 리스트(없는 이름은 무시)."""
    if not kb_keys:
        return []
    async with conn.cursor() as cur:
        placeholders = ",".join(["%s"] * len(kb_keys))
        await cur.execute(
            f"SELECT id FROM rag_repos WHERE repo_key IN ({placeholders})", tuple(kb_keys)
        )
        return [int(r[0]) for r in await cur.fetchall()]


async def list_collections() -> list:
    """모든 KB 컬렉션 목록(설정 UI 다중선택용). [{kb_key, display_name, owner_project_id, source_count, chunk_count}]."""
    try:
        await ensure_schema()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[RAG] list_collections ensure_schema 실패: {e}")
        return []
    conn = await _connect_rag()
    try:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT r.repo_key AS kb_key, r.display_name, r.owner_project_id, "
                "(SELECT COUNT(*) FROM rag_sources s WHERE s.repo_id=r.id) AS source_count, "
                "(SELECT COALESCE(SUM(s.chunk_count),0) FROM rag_sources s WHERE s.repo_id=r.id) AS chunk_count "
                "FROM rag_repos r ORDER BY r.repo_key"
            )
            return list(await cur.fetchall())
    finally:
        conn.close()


# --- OpenAI 키 해석 (프로젝트 전용 키 > 카탈로그 공통 키) --------------------------
async def _resolve_openai_key(project_id: int) -> Optional[str]:
    """프로젝트의 OpenAI API 키. 우선순위: project_api_keys > api_catalogs 공통키 > OPENAI_API_KEY env.

    env 폴백은 로컬/테스트용(prod은 DB에 등록된 키가 우선)."""
    async with async_session_maker() as db:
        cat = (await db.execute(
            select(ApiCatalog).where(ApiCatalog.service_name == "OpenAI")
        )).scalars().first()
        if cat:
            pk = (await db.execute(
                select(ProjectApiKey).where(
                    ProjectApiKey.project_id == project_id,
                    ProjectApiKey.api_catalog_id == cat.id,
                )
            )).scalars().first()
            key = (pk.api_key if pk else None) or cat.api_key
            if key:
                return key
    return os.environ.get("OPENAI_API_KEY") or None


# --- 파싱 -------------------------------------------------------------------
def _pdf_to_text(path: str) -> str:
    """PDF 텍스트 추출. **pdftotext(poppler) 우선** — 스트리밍이라 대용량(수 GB)도
    저메모리·고속(실측: 1.5GB→9s/174MB). 없거나 실패하면 pypdf 폴백(소형엔 OK, 대형엔
    메모리 폭증 위험). OCR은 하지 않음(텍스트 레이어 전제). 서버엔 `poppler-utils` 설치 권장.

    ⚠️ 이 함수는 블로킹(subprocess/pypdf) — 반드시 asyncio.to_thread로 호출할 것."""
    import shutil as _sh
    exe = _sh.which("pdftotext")
    if exe:
        try:
            import subprocess
            r = subprocess.run(
                [exe, "-enc", "UTF-8", "-q", path, "-"],  # stdout으로 스트리밍
                capture_output=True, timeout=1800,
            )
            if r.returncode == 0 and r.stdout:
                return r.stdout.decode("utf-8", "replace")
            logger.warning(f"[RAG] pdftotext rc={r.returncode}, pypdf 폴백")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[RAG] pdftotext 실패({e}), pypdf 폴백")
    from pypdf import PdfReader
    reader = PdfReader(path)
    return "\n\n".join((pg.extract_text() or "") for pg in reader.pages)


def _extract_text_from_file(path: str, filename: str, content_type: Optional[str]) -> str:
    """파일에서 텍스트 추출. 파싱 라이브러리는 지연 임포트(테스트/경량 환경 보호).

    ⚠️ 블로킹 함수 — 호출자는 asyncio.to_thread로 감쌀 것(대형 PDF는 수 초 소요)."""
    name = (filename or path or "").lower()
    ext = name.rsplit(".", 1)[-1] if "." in name else ""

    if ext == "pdf" or (content_type or "").endswith("pdf"):
        return _pdf_to_text(path)

    if ext in ("docx",):
        import docx  # python-docx
        d = docx.Document(path)
        return "\n".join(p.text for p in d.paragraphs)

    if ext in ("html", "htm"):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return _html_to_text(f.read())

    ct = (content_type or "").lower()
    if ext in ("xlsx", "xlsm") or "spreadsheetml" in ct:
        return _xlsx_to_text(path)

    if ext == "xls" or ct == "application/vnd.ms-excel":
        return _xls_to_text(path)

    # txt/md/rst/csv/json 등 텍스트류 — 그대로
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def _xlsx_to_text(path: str) -> str:
    """XLSX/XLSM → CSV형 텍스트(시트별, openpyxl 지연임포트). data_only=True로 수식 대신 값.

    결과는 `_chunk_for`가 chunk_csv로 청킹(헤더 반복+행 경계) → 표 검색 품질 유지.
    단일 시트가 일반적이라 그 경우 깔끔하게 동작. 다중 시트는 이어붙여 처리(첫 시트 헤더가
    반복되는 한계 — 대부분의 데이터 xlsx는 단일 시트). 구식 .xls(BIFF)는 openpyxl 미지원이라
    여기로 오면 예외 → 호출부가 '파싱 실패'로 깔끔히 처리(쓰레기 텍스트 방지).
    """
    import csv
    import io
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        parts = []
        for ws in wb.worksheets:
            buf = io.StringIO()
            w = csv.writer(buf, lineterminator="\n")
            wrote = False
            for row in ws.iter_rows(values_only=True):
                if row is None or all(c is None or str(c).strip() == "" for c in row):
                    continue  # 완전 빈 행 skip
                w.writerow(["" if c is None else c for c in row])
                wrote = True
            if wrote:
                parts.append(buf.getvalue().rstrip())
        return "\n".join(parts)
    finally:
        wb.close()


def _xls_to_text(path: str) -> str:
    """구식 .xls(BIFF) → CSV형 텍스트(시트별, xlrd 지연임포트).

    xlrd 2.0+는 .xls 전용(.xlsx 미지원) — 역할이 openpyxl과 분리됨. xlrd는 정수 셀을 float로
    돌려주므로(예: 1001.0) 정수값은 int로 정규화해 깔끔히 출력. 결과는 _chunk_for가 chunk_csv로
    청킹(헤더 반복+행 경계). 손상/비-xls면 예외 → 호출부가 '파싱 실패'로 처리(쓰레기 방지)."""
    import csv
    import io
    import xlrd

    book = xlrd.open_workbook(path)
    parts = []
    for sheet in book.sheets():
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        wrote = False
        for rx in range(sheet.nrows):
            vals = sheet.row_values(rx)
            if all(v is None or str(v).strip() == "" for v in vals):
                continue  # 완전 빈 행 skip
            cells = []
            for v in vals:
                if isinstance(v, float) and v.is_integer():
                    cells.append(str(int(v)))  # 1001.0 → 1001
                else:
                    cells.append("" if v is None else v)
            w.writerow(cells)
            wrote = True
        if wrote:
            parts.append(buf.getvalue().rstrip())
    return "\n".join(parts)


def _html_to_text(html: str) -> str:
    """HTML 본문 텍스트 추출(스크립트/스타일 제거). bs4 지연 임포트."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav"]):
        tag.decompose()
    text = soup.get_text("\n")
    # 과도한 빈 줄 정리
    return re.sub(r"\n{3,}", "\n\n", text).strip()


async def _fetch_url(url: str) -> tuple[str, str]:
    """URL을 가져와 (title, text) 반환. HTML이면 본문 추출, 그 외는 원문."""
    async with httpx.AsyncClient(timeout=EMBED_TIMEOUT, follow_redirects=True) as client:
        resp = await client.get(url, headers={"User-Agent": "factory-rag-ingest/1.0"})
        resp.raise_for_status()
        ctype = resp.headers.get("content-type", "")
        if "html" in ctype:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(resp.text, "html.parser")
            title = (soup.title.string.strip() if soup.title and soup.title.string else url)
            return title, _html_to_text(resp.text)
        return url, resp.text


# --- OCR 텍스트 정규화 -------------------------------------------------------
# 스캔본(ABBYY OCR) 일본어 PDF는 CJK 문자 사이에 잘못된 공백을 삽입한다
# (예: `約 3620 万人`, `となり ます`, `第 1 項`). 이 공백이 정확매칭(FULLTEXT)을 깨고
# 임베딩 텍스트 품질을 떨어뜨린다. **CJK에 인접한 가로 공백만** 제거하고 영어 단어 간
# 공백과 개행(문단 경계)은 보존한다. prose 경로(chunk_text)에서만 적용 — CSV/표는 제외.
_CJK = r"[぀-ヿ㐀-䶿一-鿿豈-﫿＀-￯　-〿]"
_HSPACE = r"[ \t　]+"  # 가로 공백(반각/탭/전각). 개행 \n 은 제외(보존).
_RE_SPACE_AFTER_CJK = re.compile(r"(?<=" + _CJK + r")" + _HSPACE)
_RE_SPACE_BEFORE_CJK = re.compile(_HSPACE + r"(?=" + _CJK + r")")


def normalize_ocr_text(text: str) -> str:
    """CJK 인접 OCR 공백을 제거(영어 공백·개행은 보존). prose 인제스트 전 정규화 단계."""
    if not text:
        return text
    text = _RE_SPACE_AFTER_CJK.sub("", text)
    text = _RE_SPACE_BEFORE_CJK.sub("", text)
    return text


# --- 청킹 -------------------------------------------------------------------
def chunk_text(text: str, target: int = CHUNK_TARGET_CHARS, overlap: int = CHUNK_OVERLAP_CHARS) -> list[str]:
    """문단 경계를 우선 존중하며 target 길이로 분할(앞 청크 꼬리를 overlap만큼 물림)."""
    text = (text or "").strip()
    if not text:
        return []
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks: list[str] = []
    buf = ""
    for para in paras:
        # 단일 문단이 target보다 크면 하드 분할
        if len(para) > target:
            if buf:
                chunks.append(buf); buf = ""
            for i in range(0, len(para), target - overlap):
                chunks.append(para[i:i + target])
            continue
        if buf and len(buf) + 1 + len(para) > target:
            chunks.append(buf)
            tail = buf[-overlap:] if overlap else ""
            buf = (tail + "\n\n" + para).strip()
        else:
            buf = (buf + "\n\n" + para).strip() if buf else para
    if buf:
        chunks.append(buf)
    return chunks[:MAX_CHUNKS_PER_SOURCE]


def chunk_csv(text: str, target: int = CHUNK_TARGET_CHARS) -> list[str]:
    """CSV 전용 청킹: **각 청크에 헤더 행을 반복 포함**하고 **행 경계로만 분할**(행 중간 안 자름).

    표 데이터는 일반 텍스트 청킹(글자수 하드분할)으로 자르면 행이 잘리고 헤더가 첫 청크에만
    남아 검색 품질이 떨어진다. 여기서는 `csv` 모듈로 파싱(따옴표·임베디드 개행 안전)해 헤더를
    매 청크에 붙이고 데이터 행 묶음을 target 길이 한도로 그룹핑한다.
    파싱 불가/헤더만 있으면 일반 텍스트 청킹으로 폴백. 단일 행이 target보다 커도 행은 안 자른다.
    """
    import csv
    import io

    text = (text or "").lstrip("﻿")  # UTF-8 BOM 제거
    if not text.strip():
        return []
    try:
        rows = list(csv.reader(io.StringIO(text)))
    except Exception:  # noqa: BLE001
        return chunk_text(text)
    rows = [r for r in rows if any((c or "").strip() for c in r)]  # 빈 행 제거
    if len(rows) <= 1:  # 헤더만 있거나 데이터 없음 → 일반 텍스트로
        return chunk_text(text)

    def _line(r: list) -> str:
        buf = io.StringIO()
        csv.writer(buf, lineterminator="").writerow(r)
        return buf.getvalue()

    header = _line(rows[0])
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = len(header)
    for r in rows[1:]:
        line = _line(r)
        # 행을 더 넣으면 target 초과 + 이미 행이 있으면 → 현재 청크 마감(행 경계 유지).
        if cur and cur_len + 1 + len(line) > target:
            chunks.append(header + "\n" + "\n".join(cur))
            if len(chunks) >= MAX_CHUNKS_PER_SOURCE:
                return chunks
            cur, cur_len = [], len(header)
        cur.append(line)
        cur_len += 1 + len(line)
    if cur:
        chunks.append(header + "\n" + "\n".join(cur))
    return chunks[:MAX_CHUNKS_PER_SOURCE]


def _chunk_for(text: str, filename: Optional[str] = None, content_type: Optional[str] = None) -> list[str]:
    """파일 유형에 맞는 청커 선택. CSV/XLSX는 행 단위(헤더 반복), 그 외는 문단 기반 텍스트 청킹.

    XLSX는 `_xlsx_to_text`가 이미 CSV형 텍스트로 변환했으므로 chunk_csv로 처리한다."""
    name = (filename or "").lower()
    ct = (content_type or "").lower()
    if (name.endswith((".csv", ".xlsx", ".xlsm", ".xls"))
            or ct in ("text/csv", "application/csv", "application/vnd.ms-excel")
            or "spreadsheetml" in ct):
        return chunk_csv(text)  # 표/CSV는 디지털 출처(OCR 아님)+콤마구조 보존 → 정규화 제외
    return chunk_text(normalize_ocr_text(text))  # prose(PDF/URL/txt)만 OCR 공백 정규화


# --- 임베딩 -----------------------------------------------------------------
def _normalize(vec: list[float]) -> list[float]:
    norm = sum(x * x for x in vec) ** 0.5
    if norm == 0:
        return vec
    return [x / norm for x in vec]


def pack_embedding(vec: list[float]) -> bytes:
    """float32 리틀엔디언 패킹 → MEDIUMBLOB 저장용 bytes."""
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_embedding(blob: bytes) -> list[float]:
    """MEDIUMBLOB → float 리스트 (검증/테스트/리트리벌 참고용)."""
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob))


async def _embed_texts(texts: list[str], api_key: str) -> list[list[float]]:
    """OpenAI 임베딩(배치). 단위벡터로 정규화해 반환. 실패는 예외 전파."""
    out: list[list[float]] = []
    async with httpx.AsyncClient(timeout=EMBED_TIMEOUT) as client:
        for i in range(0, len(texts), EMBED_BATCH):
            batch = texts[i:i + EMBED_BATCH]
            resp = await client.post(
                EMBED_ENDPOINT,
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={"model": EMBED_MODEL, "input": batch},
            )
            if resp.status_code != 200:
                raise RuntimeError(f"OpenAI embeddings {resp.status_code}: {resp.text[:300]}")
            data = resp.json().get("data", [])
            # data는 input 순서 보장(index 필드 존재) — index로 정렬 후 추출
            data.sort(key=lambda d: d.get("index", 0))
            out.extend(_normalize(d["embedding"]) for d in data)
    return out


# --- 소스 행 생성/처리 --------------------------------------------------------
async def _create_pending_source(
    project_id: int, kb_key: str, src_type: str, origin: str, origin_hash: str, title: str,
    uploaded_by: Optional[str], uploaded_email: Optional[str],
    conversation_id: Optional[int], category: Optional[str],
) -> tuple[int, int, bool]:
    """컬렉션 upsert + rag_sources(pending) upsert. (source_id, collection_id, is_dup) 반환.

    같은 (repo_id, origin_hash)가 이미 있으면 재인제스트로 본다.
    - **파일(src_type='file')이고 이미 status='ready' + 청크>0 + 같은 임베딩 모델**이면
      내용 동일(해시 동일)이므로 **재임베딩 불필요** → `is_dup=True`로 표시하고 행/청크를
      그대로 둔다(감사 메타도 원 업로더 보존). 호출부가 임베딩을 건너뛴다.
    - URL은 같은 URL이라도 원문이 바뀔 수 있어 dedup-skip하지 않고 항상 재처리(새로고침).
    - 그 외(실패/처리중/모델변경/청크없음)는 기존 청크 삭제 + pending으로 재처리.
    """
    # 인제스트는 명시된 컬렉션(kb_key)에 들어간다. collection_id는 그 컬렉션 기준.
    # origin_project_id에는 실제 업로드 프로젝트(project_id)를 남겨 출처를 추적한다(공유 컬렉션에서
    # 어느 프로젝트가 넣었는지 식별·정리용).
    if not kb_key:
        raise ValueError("kb_key(컬렉션 이름) 없이 인제스트할 수 없습니다.")
    await ensure_schema()
    conn = await _connect_rag()
    try:
        repo_id = await get_or_create_collection(conn, kb_key, owner_project_id=project_id)
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT id, status, chunk_count, embed_model FROM rag_sources "
                "WHERE repo_id=%s AND origin_hash=%s", (repo_id, origin_hash)
            )
            row = await cur.fetchone()
            if row:
                source_id = int(row[0])
                status, chunk_count, embed_model = row[1], row[2] or 0, row[3]
                if (src_type == "file" and status == "ready" and chunk_count > 0
                        and embed_model == EMBED_MODEL):
                    # 내용 동일 + 이미 적재 완료 → 재임베딩 skip. 행/청크/감사 메타 보존
                    # (원 업로더·원 출처 프로젝트 보존을 위해 origin_project_id도 건드리지 않음).
                    await conn.commit()
                    return source_id, repo_id, True
                await cur.execute("DELETE FROM rag_chunks WHERE source_id=%s", (source_id,))
                await cur.execute(
                    "UPDATE rag_sources SET status='pending', error=NULL, chunk_count=0, "
                    "title=%s, category=%s, uploaded_by=%s, uploaded_email=%s, src_conversation_id=%s, "
                    "origin_project_id=%s "
                    "WHERE id=%s",
                    (title[:512], category, uploaded_by, uploaded_email, conversation_id,
                     project_id, source_id),
                )
            else:
                await cur.execute(
                    "INSERT INTO rag_sources (repo_id, origin_project_id, type, title, origin, "
                    "origin_hash, category, status, uploaded_by, uploaded_email, src_conversation_id) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,'pending',%s,%s,%s)",
                    (repo_id, project_id, src_type, title[:512], origin[:1024], origin_hash, category,
                     uploaded_by, uploaded_email, conversation_id),
                )
                source_id = cur.lastrowid
        await conn.commit()
        return source_id, repo_id, False
    finally:
        conn.close()


async def _store_chunks(source_id: int, repo_id: int, chunks: list[str], vectors: list[list[float]]) -> None:
    rows = [
        (source_id, repo_id, idx, content, max(1, len(content) // 3),
         pack_embedding(vec), EMBED_DIM, EMBED_MODEL)
        for idx, (content, vec) in enumerate(zip(chunks, vectors))
    ]
    conn = await _connect_rag()
    try:
        async with conn.cursor() as cur:
            # 대형 문서(수천 청크 × 6KB BLOB)는 단일 executemany가 max_allowed_packet을
            # 넘을 수 있어 배치로 나눠 insert.
            INSERT_BATCH = 500
            for i in range(0, len(rows), INSERT_BATCH):
                await cur.executemany(
                    "INSERT INTO rag_chunks (source_id, repo_id, chunk_index, content, content_tokens, "
                    "embedding, embedding_dim, embed_model) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    rows[i:i + INSERT_BATCH],
                )
            await cur.execute(
                "UPDATE rag_sources SET status='ready', chunk_count=%s, embed_model=%s, error=NULL WHERE id=%s",
                (len(chunks), EMBED_MODEL, source_id),
            )
        await conn.commit()
    finally:
        conn.close()


async def _mark_failed(source_id: int, message: str) -> None:
    try:
        conn = await _connect_rag()
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE rag_sources SET status='failed', error=%s WHERE id=%s", (message[:2000], source_id)
                )
            await conn.commit()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[RAG] mark_failed 실패 source={source_id}: {e}")


async def _process(source_id: int, repo_id: int, project_id: int, text: str,
                   filename: Optional[str] = None, content_type: Optional[str] = None) -> None:
    """공통 처리: 키 해석 → 청킹 → 임베딩 → 저장. 실패 시 source=failed.

    filename/content_type으로 청커를 선택(CSV는 행 단위, 그 외 텍스트 청킹)."""
    try:
        key = await _resolve_openai_key(project_id)
        if not key:
            await _mark_failed(source_id, "OpenAI API 키 미등록(project_api_keys/api_catalogs) — 임베딩 불가")
            return
        chunks = _chunk_for(text, filename, content_type)
        if not chunks:
            await _mark_failed(source_id, "추출된 텍스트 없음(빈 문서/파싱 실패)")
            return
        vectors = await _embed_texts(chunks, key)
        await _store_chunks(source_id, repo_id, chunks, vectors)
        logger.info(f"[RAG] source={source_id} repo={repo_id} ready ({len(chunks)} chunks)")
    except Exception as e:  # noqa: BLE001
        logger.error(f"[RAG] 인제스트 실패 source={source_id}: {e}")
        await _mark_failed(source_id, str(e))


# --- S3 원본 보관 (repo_key당 전용 RAG 버킷의 rag/ prefix에) --------------------
# RAG KB(청크)는 Prod RDS factory_rag에 repo_key 단위로 공유된다. 원본 파일도 그에 맞춰
# **repo_key당 전용 RAG 버킷 1개**(`factory-rag-{저장소명}`)에 모은다 — 어느 형제 프로젝트
# (70/80/218)에서 올렸든 같은 버킷. 프로젝트 업로드 버킷과 별개(다른 앱 파일과 안 섞임).
# 버킷 안에서는 `rag/{repo_key}/{origin_hash}/{filename}` 로 키잉하고, 위치는
# rag_sources.s3_bucket/s3_key 에 기록해 정본화한다.
# 자격증명: lightsail/route53과 동일한 ambient 체인(AWS_PROFILE / 인스턴스 롤). 팩토리가
# 유일한 writer라 스코프 IAM/저장키 불필요. best-effort: 실패는 로그만(청크 저장은 그대로).
RAG_S3_REGION = os.environ.get("RAG_S3_REGION", "ap-northeast-1")
# 로컬/테스트 격리: RAG_S3_BUCKET이 설정되면 repo_key 기반 prod 버킷(factory-rag-{repo}) 대신
# 이 버킷을 쓴다(RAG_DB_* 오버라이드와 같은 사상). 로컬이 prod 버킷에 쓰거나 prod 객체를
# 삭제하는 사고를 막는다. prod(alpha)는 미설정 → 종전대로 repo_key 버킷.
RAG_S3_BUCKET_OVERRIDE = os.environ.get("RAG_S3_BUCKET") or ""
_rag_buckets_ensured: set = set()


def _build_s3_object_key(repo_key: str, origin_hash: str, filename: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", (filename or "file")).strip("_") or "file"
    return f"rag/{repo_key}/{origin_hash}/{safe}"


def _rag_bucket_for_repo_key(repo_key: str) -> str:
    """repo_key당 전용 RAG 원본 버킷명. repo_key 마지막 경로(저장소명)를 S3 규칙으로 슬러그화.
    예: github.com/woodangtt/minnanocare-jp → factory-rag-minnanocare-jp.
    (단일 org이라 저장소명만으로 충돌 없음. 버킷명은 팩토리 내부용 — 앱 리트리벌은 안 씀.)
    RAG_S3_BUCKET이 설정되면(로컬/테스트) repo_key 무관하게 그 버킷을 쓴다(prod 격리)."""
    if RAG_S3_BUCKET_OVERRIDE:
        return RAG_S3_BUCKET_OVERRIDE
    repo = (repo_key or "").rstrip("/").split("/")[-1]
    slug = re.sub(r"[^a-z0-9-]+", "-", repo.lower()).strip("-") or "default"
    return f"factory-rag-{slug}"[:63]


def _s3_client():
    import boto3  # ambient 자격증명 체인(AWS_PROFILE / 인스턴스 롤) — lightsail_service와 동일
    from botocore.config import Config
    profile = os.environ.get("AWS_PROFILE")
    session = boto3.Session(profile_name=profile) if profile else boto3.Session()
    # 리전 엔드포인트 + s3v4 + virtual-host 주소방식으로 고정 — 안 하면 presigned URL이
    # 글로벌 호스트(s3.amazonaws.com)로 생성돼 리전 버킷에서 307 리다이렉트가 난다.
    return session.client(
        "s3", region_name=RAG_S3_REGION,
        endpoint_url=f"https://s3.{RAG_S3_REGION}.amazonaws.com",
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
    )


def _ensure_rag_bucket_sync(bucket: str) -> None:
    """전용 RAG 버킷 생성(멱등) — private + SSE-S3 + public access 차단."""
    from botocore.exceptions import ClientError
    s3 = _s3_client()
    try:
        s3.create_bucket(
            Bucket=bucket,
            CreateBucketConfiguration={"LocationConstraint": RAG_S3_REGION},
        )
        logger.info(f"[RAG] created S3 bucket {bucket}")
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code")
        if code == "BucketAlreadyOwnedByYou":
            pass
        elif code == "BucketAlreadyExists":
            raise RuntimeError(f"버킷명 '{bucket}'이 전역에서 이미 사용 중입니다.")
        else:
            raise
    s3.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True, "IgnorePublicAcls": True,
            "BlockPublicPolicy": True, "RestrictPublicBuckets": True,
        },
    )
    s3.put_bucket_encryption(
        Bucket=bucket,
        ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        },
    )
    try:
        s3.put_bucket_tagging(Bucket=bucket, Tagging={"TagSet": [
            {"Key": "managed-by", "Value": "dev-factory"},
            {"Key": "purpose", "Value": "rag-originals"},
        ]})
    except ClientError as e:  # 태깅 실패는 비치명적
        logger.warning(f"[RAG] bucket tagging skipped for {bucket}: {e}")
    # CORS — 대용량 파일은 브라우저가 presigned URL로 S3에 직접 PUT하므로 CORS 허용 필요.
    # presigned URL 자체가 인증이라 AllowedOrigins=* 여도 임의 쓰기는 불가(서명 없으면 거부).
    try:
        s3.put_bucket_cors(Bucket=bucket, CORSConfiguration={"CORSRules": [{
            "AllowedMethods": ["PUT", "GET"],
            "AllowedOrigins": ["*"],
            "AllowedHeaders": ["*"],
            "ExposeHeaders": ["ETag"],
            "MaxAgeSeconds": 3600,
        }]})
    except ClientError as e:  # CORS 실패는 비치명적(소형 경로엔 영향 없음)
        logger.warning(f"[RAG] bucket CORS skipped for {bucket}: {e}")


def _s3_put_sync(bucket: str, key: str, path: str, content_type: Optional[str]) -> None:
    # upload_file은 큰 파일을 자동 멀티파트로 디스크에서 스트리밍 → 수 GB도 메모리 안전.
    extra = {"ContentType": content_type} if content_type else None
    _s3_client().upload_file(path, bucket, key, ExtraArgs=extra)


def _s3_delete_sync(bucket: str, key: str) -> None:
    _s3_client().delete_object(Bucket=bucket, Key=key)


def _s3_download_sync(bucket: str, key: str, path: str) -> None:
    # download_file은 큰 객체를 자동 멀티파트로 디스크에 스트리밍 → 수 GB도 메모리 안전.
    _s3_client().download_file(bucket, key, path)


def _presign_put_sync(bucket: str, key: str, expires_in: int) -> str:
    # ContentType은 서명에 넣지 않는다(브라우저가 정확히 같은 헤더를 안 보내면 403 나기 쉬움).
    return _s3_client().generate_presigned_url(
        "put_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=expires_in,
    )


# 대용량(>500MB) KB 업로드 입구: 브라우저가 presigned URL로 RAG 버킷에 직접 PUT한다(factory
# 미경유 → 채팅 500MB 캡·서버 대역폭 우회). 업로드 후 ingest_s3_object가 S3에서 인제스트한다.
# 업로드 임시 키 prefix(인제스트 허용 범위 검증에도 사용).
def _rag_upload_prefix(repo_key: str) -> str:
    return f"rag/{repo_key}/uploads/"


async def generate_presigned_upload(
    project_id: int, filename: str, content_type: Optional[str] = None,
    collection_key: Optional[str] = None, expires_in: int = 3600,
) -> Optional[dict]:
    """대용량 KB 업로드용 presigned PUT URL 발급. 업로드 대상 컬렉션(kb_key) 기준으로 키잉.

    반환: {url, bucket, key, collection_key, expires_in}. 브라우저가 url로 PUT한 뒤
    ingest_s3_object(project_id, key, collection_key=...)로 인제스트를 트리거한다.
    """
    kb_key = (collection_key or "").strip() or await suggest_collection_key(project_id)
    bucket = _rag_bucket_for_repo_key(kb_key)
    if bucket not in _rag_buckets_ensured:
        await asyncio.to_thread(_ensure_rag_bucket_sync, bucket)
        _rag_buckets_ensured.add(bucket)
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", (filename or "file")).strip("_") or "file"
    key = f"{_rag_upload_prefix(kb_key)}{uuid.uuid4().hex}/{safe}"
    url = await asyncio.to_thread(_presign_put_sync, bucket, key, expires_in)
    return {"url": url, "bucket": bucket, "key": key, "collection_key": kb_key, "expires_in": expires_in}


async def _archive_original_to_s3(
    project_id: int, kb_key: str, source_id: int, origin_hash: str,
    filename: str, content_type: Optional[str], file_path: str,
) -> None:
    """업로드된 원본을 컬렉션(kb_key) 전용 RAG 버킷의 rag/ prefix에 보관(best-effort, 멱등).

    - 이미 같은 위치(s3_bucket/s3_key)에 보관돼 있으면 재업로드하지 않는다(중복 PUT 방지).
    - 보관 위치가 바뀌면(키 변경) 새로 PUT한 뒤 **옛 객체를 삭제**(고아 방지).
    """
    try:
        if not kb_key:
            return
        bucket = _rag_bucket_for_repo_key(kb_key)
        key = _build_s3_object_key(kb_key, origin_hash, filename)

        # 기존 보관 위치 조회(멱등 판단 + 옛 객체 정리용).
        old_bucket = old_key = None
        conn = await _connect_rag()
        try:
            async with conn.cursor() as cur:
                await cur.execute("SELECT s3_bucket, s3_key FROM rag_sources WHERE id=%s", (source_id,))
                r = await cur.fetchone()
                if r:
                    old_bucket, old_key = r
        finally:
            conn.close()

        if old_bucket == bucket and old_key == key:
            return  # 이미 동일 위치에 보관됨 → 아무것도 안 함

        if bucket not in _rag_buckets_ensured:
            await asyncio.to_thread(_ensure_rag_bucket_sync, bucket)
            _rag_buckets_ensured.add(bucket)
        await asyncio.to_thread(_s3_put_sync, bucket, key, file_path, content_type)

        conn = await _connect_rag()
        try:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE rag_sources SET s3_bucket=%s, s3_key=%s WHERE id=%s",
                    (bucket, key[:1024], source_id),
                )
            await conn.commit()
        finally:
            conn.close()
        logger.info(f"[RAG] S3 원본보관 완료 source={source_id} → s3://{bucket}/{key}")

        # 보관 위치가 바뀌었으면 옛 객체 삭제(고아 방지).
        if old_key and (old_bucket != bucket or old_key != key):
            try:
                await asyncio.to_thread(_s3_delete_sync, old_bucket or bucket, old_key)
                logger.info(f"[RAG] 옛 S3 객체 삭제 source={source_id} → s3://{old_bucket}/{old_key}")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[RAG] 옛 S3 객체 삭제 실패 source={source_id}: {e}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[RAG] S3 원본보관 실패 source={source_id}: {e}")


# --- 공개 진입점 -------------------------------------------------------------
async def ingest_file(
    project_id: int, file_path: str, filename: str, content_type: Optional[str],
    uploaded_by: Optional[str] = None, uploaded_email: Optional[str] = None,
    conversation_id: Optional[int] = None, category: Optional[str] = None,
    collection_key: Optional[str] = None,
) -> Optional[int]:
    """파일을 KB 컬렉션에 적재(pending 생성 → 파싱/임베딩/저장). source_id 반환(실패 시 None).

    collection_key 미지정 시 `{프로젝트명}-default` 컬렉션으로 분류. 업로드 후 그 컬렉션을
    프로젝트에 자동 구독(rag_collection_keys)한다. 백그라운드 태스크 호출 권장.
    """
    kb_key = (collection_key or "").strip() or await suggest_collection_key(project_id)
    try:
        # 스트리밍 해시 — 대형 파일(수 GB)을 통째로 메모리에 올리지 않도록 청크 단위로.
        h = hashlib.sha256()
        with open(file_path, "rb") as f:
            for block in iter(lambda: f.read(1024 * 1024), b""):
                h.update(block)
        origin_hash = h.hexdigest()
        source_id, repo_id, is_dup = await _create_pending_source(
            project_id, kb_key, "file", filename or file_path, origin_hash, filename or "(file)",
            uploaded_by, uploaded_email, conversation_id, category,
        )
        await add_collection_to_project(project_id, kb_key)
    except Exception as e:  # noqa: BLE001
        logger.error(f"[RAG] ingest_file 준비 실패 project={project_id} file={filename}: {e}")
        return None
    # 영속 원본을 컬렉션 전용 RAG 버킷에 보관(best-effort, 멱등).
    await _archive_original_to_s3(
        project_id, kb_key, source_id, origin_hash, filename or file_path, content_type, file_path,
    )
    if is_dup:
        logger.info(f"[RAG] ingest_file dedup project={project_id} source={source_id}: "
                    f"동일 내용 이미 적재됨 — 재임베딩 skip")
        return source_id
    try:
        # 블로킹 추출(대형 PDF는 수 초)을 스레드로 — 이벤트루프 블록 방지.
        text = await asyncio.to_thread(_extract_text_from_file, file_path, filename, content_type)
    except Exception as e:  # noqa: BLE001
        await _mark_failed(source_id, f"파싱 실패: {e}")
        return source_id
    await _process(source_id, repo_id, project_id, text, filename=filename, content_type=content_type)
    return source_id


async def enqueue_url(
    project_id: int, url: str, uploaded_by: Optional[str] = None,
    uploaded_email: Optional[str] = None, category: Optional[str] = None,
    collection_key: Optional[str] = None,
) -> int:
    """URL을 KB 컬렉션에 적재 큐잉: pending 소스 즉시 생성(→ id 반환) 후 백그라운드 처리.

    collection_key 미지정 시 `{프로젝트명}-default`. 업로드 후 컬렉션 자동 구독.
    """
    kb_key = (collection_key or "").strip() or await suggest_collection_key(project_id)
    origin_hash = hashlib.sha256(url.strip().encode("utf-8")).hexdigest()
    source_id, repo_id, _is_dup = await _create_pending_source(
        project_id, kb_key, "url", url.strip(), origin_hash, url.strip(),
        uploaded_by, uploaded_email, None, category,
    )
    await add_collection_to_project(project_id, kb_key)

    async def _run():
        try:
            title, text = await _fetch_url(url)
            if title:
                conn = await _connect_rag()
                try:
                    async with conn.cursor() as cur:
                        await cur.execute("UPDATE rag_sources SET title=%s WHERE id=%s", (title[:512], source_id))
                    await conn.commit()
                finally:
                    conn.close()
            await _process(source_id, repo_id, project_id, text)
        except Exception as e:  # noqa: BLE001
            await _mark_failed(source_id, f"URL 가져오기 실패: {e}")

    spawn_background(_run())
    return source_id


async def ingest_s3_object(
    project_id: int, s3_key: str, filename: str, content_type: Optional[str] = None,
    uploaded_by: Optional[str] = None, uploaded_email: Optional[str] = None,
    conversation_id: Optional[int] = None, category: Optional[str] = None,
    collection_key: Optional[str] = None,
) -> Optional[int]:
    """presigned로 RAG 버킷에 직접 업로드된 대용량 원본을 S3에서 컬렉션에 인제스트.

    브라우저가 generate_presigned_upload()의 key로 PUT을 끝낸 뒤, 그때 받은 collection_key와
    함께 호출. factory는 그 객체를 임시파일로 내려받아 해시→청킹→임베딩하고 업로드 키를
    원본 위치로 기록한다(재업로드 안 함).
    """
    kb_key = (collection_key or "").strip() or await suggest_collection_key(project_id)
    bucket = _rag_bucket_for_repo_key(kb_key)
    # 보안: 이 컬렉션의 업로드 prefix 안의 키만 인제스트 허용(임의 객체 인제스트 차단).
    if not s3_key.startswith(_rag_upload_prefix(kb_key)):
        raise ValueError("허용되지 않은 S3 키입니다.")

    fd, tmp = tempfile.mkstemp(prefix="rag_s3_", suffix=f"_{os.path.basename(s3_key)}")
    os.close(fd)
    try:
        try:
            await asyncio.to_thread(_s3_download_sync, bucket, s3_key, tmp)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[RAG] ingest_s3_object 다운로드 실패 key={s3_key}: {e}")
            return None
        # 스트리밍 해시(대용량 메모리 안전).
        h = hashlib.sha256()
        with open(tmp, "rb") as f:
            for block in iter(lambda: f.read(1024 * 1024), b""):
                h.update(block)
        origin_hash = h.hexdigest()
        source_id, repo_id, is_dup = await _create_pending_source(
            project_id, kb_key, "file", filename or s3_key, origin_hash, filename or "(file)",
            uploaded_by, uploaded_email, conversation_id, category,
        )
        await add_collection_to_project(project_id, kb_key)

        # 원본 위치 기록 — 이미 S3에 있으므로 재업로드하지 않는다.
        old_bucket = old_key = None
        conn = await _connect_rag()
        try:
            async with conn.cursor() as cur:
                await cur.execute("SELECT s3_bucket, s3_key FROM rag_sources WHERE id=%s", (source_id,))
                r = await cur.fetchone()
                if r:
                    old_bucket, old_key = r
        finally:
            conn.close()
        if old_key and old_key != s3_key:
            # 이미 보관된 원본이 있음 → 방금 올린 업로드는 중복 → 삭제(고아 방지), 기존 위치 유지.
            try:
                await asyncio.to_thread(_s3_delete_sync, bucket, s3_key)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[RAG] 중복 업로드 정리 실패 key={s3_key}: {e}")
        else:
            conn = await _connect_rag()
            try:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE rag_sources SET s3_bucket=%s, s3_key=%s WHERE id=%s",
                        (bucket, s3_key[:1024], source_id),
                    )
                await conn.commit()
            finally:
                conn.close()

        if is_dup:
            logger.info(f"[RAG] ingest_s3_object dedup source={source_id}: 동일 내용 — 재임베딩 skip")
            return source_id
        try:
            text = await asyncio.to_thread(_extract_text_from_file, tmp, filename or s3_key, content_type)
        except Exception as e:  # noqa: BLE001
            await _mark_failed(source_id, f"파싱 실패: {e}")
            return source_id
        await _process(source_id, repo_id, project_id, text,
                       filename=filename or s3_key, content_type=content_type)
        logger.info(f"[RAG] ingest_s3_object 완료 source={source_id} ← s3://{bucket}/{s3_key}")
        return source_id
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


# --- 기동 복구 -----------------------------------------------------------------
async def recover_stuck_sources() -> int:
    """서버 기동 시 orphaned pending/processing 소스를 failed로 정리.

    RAG 인제스트는 fire-and-forget in-process 태스크라, 서버가 인제스트 도중 죽으면 그 태스크가
    사라지고 소스는 영영 'pending'에 남는다(ticket/question 복구와 같은 사상). 재기동 시점엔
    살아있는 인제스트 태스크가 없으므로 pending/processing은 전부 orphaned → failed로 표시(=UI에
    실패 배지, 사용자 재업로드 유도). 실패해도 기동을 막지 않음.
    """
    try:
        await ensure_schema()
        conn = await _connect_rag()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[RAG] recover_stuck_sources skip(스토어 접속 실패): {e}")
        return 0
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE rag_sources SET status='failed', "
                "error='인제스트가 중단되었습니다(서버 재시작). 다시 업로드해 주세요.' "
                "WHERE status IN ('pending','processing')"
            )
            n = cur.rowcount
        await conn.commit()
        if n:
            logger.info(f"[RAG] 기동 복구: 중단된 소스 {n}건을 failed로 정리")
        return n
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[RAG] recover_stuck_sources 실패: {e}")
        return 0
    finally:
        conn.close()


# --- KB 관리(읽기/관리자) -----------------------------------------------------
async def _collection_ids_for_project(conn, project_id: int) -> list:
    """프로젝트가 참조하는 컬렉션들의 collection_id 리스트(없으면 []).

    Project.rag_collection_keys(다중) → 존재하는 컬렉션 id들. 리트리벌/목록이 이 합집합을 쓴다.
    """
    keys = await _project_collection_keys(project_id)
    return await _collection_ids_for_keys(conn, keys)


async def list_sources(project_id: int) -> list[dict]:
    """이 프로젝트가 참조하는 컬렉션들의 소스 목록(관리 패널용). 컬렉션명(kb_key) 포함. 빈 KB면 []."""
    try:
        await ensure_schema()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[RAG] list_sources ensure_schema 실패: {e}")
        return []
    conn = await _connect_rag()
    try:
        ids = await _collection_ids_for_project(conn, project_id)
        if not ids:
            return []
        placeholders = ",".join(["%s"] * len(ids))
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT s.id, s.type, s.title, s.origin, s.category, s.status, s.error, s.chunk_count, "
                "s.uploaded_email, s.origin_project_id, s.is_enabled, s.created_at, s.updated_at, "
                "r.repo_key AS collection_key "
                "FROM rag_sources s JOIN rag_repos r ON r.id = s.repo_id "
                f"WHERE s.repo_id IN ({placeholders}) ORDER BY s.id DESC", tuple(ids)
            )
            rows = await cur.fetchall()
        for r in rows:
            for k in ("created_at", "updated_at"):
                if r.get(k) is not None:
                    r[k] = r[k].isoformat()
        return rows
    finally:
        conn.close()


async def delete_source(source_id: int) -> bool:
    """소스 + 청크 + S3 원본 삭제."""
    s3_bucket = s3_key = None
    affected = 0
    conn = await _connect_rag()
    try:
        async with conn.cursor() as cur:
            # S3 원본 위치를 행 삭제 전에 읽어둔다(삭제 후엔 못 읽음).
            await cur.execute("SELECT s3_bucket, s3_key FROM rag_sources WHERE id=%s", (source_id,))
            row = await cur.fetchone()
            if row:
                s3_bucket, s3_key = row[0], row[1]
            await cur.execute("DELETE FROM rag_chunks WHERE source_id=%s", (source_id,))
            await cur.execute("DELETE FROM rag_sources WHERE id=%s", (source_id,))
            affected = cur.rowcount
        await conn.commit()
    finally:
        conn.close()
    # DB 삭제 후 S3 원본도 정리(best-effort — 실패해도 DB 삭제는 유효).
    if s3_key:
        try:
            await asyncio.to_thread(_s3_delete_sync, s3_bucket, s3_key)
            logger.info(f"[RAG] delete_source: S3 원본 삭제 source={source_id} → s3://{s3_bucket}/{s3_key}")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[RAG] delete_source: S3 원본 삭제 실패 source={source_id}: {e}")
    return affected > 0


async def set_source_enabled(source_id: int, enabled: bool) -> bool:
    """관리자: 소스 검색 활성/비활성(is_enabled). 비활성 소스는 리트리벌에서 제외."""
    conn = await _connect_rag()
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE rag_sources SET is_enabled=%s WHERE id=%s", (1 if enabled else 0, source_id)
            )
            affected = cur.rowcount
        await conn.commit()
        return affected > 0
    finally:
        conn.close()


# --- 재색인(force reindex) ---------------------------------------------------
# 일반 재업로드는 origin_hash(원본 바이트) 기준 dedup으로 skip되므로, 인제스트 로직 변경
# (예: OCR 공백 정규화)을 **기존 적재 데이터**에 반영하지 못한다. 재색인은 보관 원본
# (파일=S3, URL=재fetch)에서 **다시 추출→현재 청킹(정규화 포함)→임베딩**하고 청크만 교체한다.
# 소스 행과 S3 원본은 유지(삭제 안 함). 새 임베딩 성공 후에만 기존 청크를 지워 데이터 손실을 막는다.
async def _acquire_source_text(row: dict) -> tuple:
    """재색인용 텍스트 확보. (text, filename) 반환, 불가 시 (None, None).

    file: 보관된 S3 원본을 임시파일로 받아 추출(확장자=origin 기준 라우팅).
    url: origin을 다시 fetch. 보관 원본이 없는 파일은 재색인 불가(원본 파일 필요).
    """
    src_type = row.get("type")
    origin = row.get("origin") or ""
    if src_type == "url":
        try:
            _title, text = await _fetch_url(origin)
            return text, None
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[RAG] reindex: URL 재fetch 실패 {origin}: {e}")
            return None, None
    bucket, key = row.get("s3_bucket"), row.get("s3_key")
    if not key:
        return None, None  # 보관 원본 없음(S3 도입 전 적재분 등) → 재색인 불가
    filename = os.path.basename(origin) or "(file)"
    fd, tmp = tempfile.mkstemp(prefix="rag_reindex_", suffix=f"_{filename}")
    os.close(fd)
    try:
        await asyncio.to_thread(_s3_download_sync, bucket, key, tmp)
        text = await asyncio.to_thread(_extract_text_from_file, tmp, filename, None)
        return text, filename
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[RAG] reindex: S3 원본 추출 실패 s3://{bucket}/{key}: {e}")
        return None, None
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


async def reindex_source(source_id: int, project_id: int) -> dict:
    """소스 1건을 보관 원본에서 다시 추출→청킹(현재 로직)→임베딩하고 청크를 교체.

    소스 행/S3 원본은 보존. 임베딩 성공 후에만 기존 청크 삭제(실패 시 기존 청크 유지).
    반환: {source_id, status: ok|skip|failed, chunks, reason}.
    """
    conn = await _connect_rag()
    try:
        async with conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                "SELECT id, repo_id, type, origin, s3_bucket, s3_key FROM rag_sources WHERE id=%s",
                (source_id,),
            )
            row = await cur.fetchone()
    finally:
        conn.close()
    if not row:
        return {"source_id": source_id, "status": "failed", "chunks": 0, "reason": "소스 없음"}

    key = await _resolve_openai_key(project_id)
    if not key:
        return {"source_id": source_id, "status": "failed", "chunks": 0, "reason": "OpenAI 키 없음"}

    text, filename = await _acquire_source_text(row)
    if not text:
        reason = "보관 원본 없음" if (row.get("type") == "file" and not row.get("s3_key")) else "텍스트 추출 실패"
        return {"source_id": source_id, "status": "skip", "chunks": 0, "reason": reason}

    chunks = _chunk_for(text, filename, None)
    if not chunks:
        return {"source_id": source_id, "status": "skip", "chunks": 0, "reason": "빈 텍스트"}
    try:
        vectors = await _embed_texts(chunks, key)
    except Exception as e:  # noqa: BLE001
        await _mark_failed(source_id, f"재색인 임베딩 실패: {e}")
        return {"source_id": source_id, "status": "failed", "chunks": 0, "reason": str(e)}

    # 임베딩 성공 후에만 기존 청크 삭제 → 신규 저장(_store_chunks가 status=ready 설정).
    conn = await _connect_rag()
    try:
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM rag_chunks WHERE source_id=%s", (source_id,))
        await conn.commit()
    finally:
        conn.close()
    await _store_chunks(source_id, row["repo_id"], chunks, vectors)
    logger.info(f"[RAG] reindex source={source_id} repo={row['repo_id']} → {len(chunks)} chunks")
    return {"source_id": source_id, "status": "ok", "chunks": len(chunks), "reason": ""}


async def reindex_repo(project_id: int, source_ids: Optional[list] = None) -> dict:
    """project_id의 repo KB 소스를 순차 재색인(OpenAI/DB 과부하 방지).

    source_ids 지정 시 그 소스만. 반환: {total, ok, skip, failed, results:[...]}.
    """
    sources = await list_sources(project_id)
    if source_ids:
        want = set(source_ids)
        sources = [s for s in sources if s["id"] in want]
    results = []
    for s in sources:
        r = await reindex_source(s["id"], project_id)
        r["origin"] = s.get("origin")
        results.append(r)
        logger.info(f"[RAG] reindex_repo project={project_id} source={s['id']} "
                    f"{s.get('origin')}: {r['status']} ({r['chunks']} chunks) {r['reason']}")
    return {
        "total": len(results),
        "ok": sum(1 for r in results if r["status"] == "ok"),
        "skip": sum(1 for r in results if r["status"] == "skip"),
        "failed": sum(1 for r in results if r["status"] == "failed"),
        "results": results,
    }
