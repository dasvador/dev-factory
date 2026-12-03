from datetime import datetime
from enum import Enum

from sqlalchemy import Column, Integer, String, Text, DateTime, JSON
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import relationship
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    """Current time in KST as a naive datetime (matches the rest of the models)."""
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class ProjectSpecStatus(str, Enum):
    PENDING = "pending"
    GENERATING = "generating"
    COMPLETED = "completed"
    FAILED = "failed"


class ProjectSpec(Base):
    """A generated specification document for a project, built from its ticket history.

    Each generation produces a new *version* row (append-only), so the history of
    the spec itself is preserved. `spec_markdown` is the synthesized "latest spec"
    (map-reduce over completed tickets); `change_log` is the ticket-based change
    history (newest-first list of {id, date, category, title, commit_url}).
    """

    __tablename__ = "project_specs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, nullable=False, index=True)
    version = Column(Integer, nullable=False, default=1)  # per-project incrementing version
    status = Column(String(20), nullable=False, default=ProjectSpecStatus.PENDING.value)

    # MEDIUMTEXT: 본문은 일본어·한국어라 문자당 3바이트고, TEXT의 한계는 65,535 **바이트**
    # (≈21,845자)라 실제 사양서가 이를 넘겼다. 비엄격 모드 MySQL은 조용히 잘라 저장한다.
    spec_markdown = Column(Text().with_variant(MEDIUMTEXT, "mysql"), nullable=True)  # 최신 사양
    change_log = Column(JSON, nullable=True)             # 변경 이력: [{id, date, category, title, commit_url}, ...]
    based_on_ticket_ids = Column(JSON, nullable=True)    # completed ticket ids the spec was built from
    ticket_count = Column(Integer, nullable=True)        # number of tickets synthesized
    model = Column(String(20), nullable=True)            # reduce-phase model used (e.g. "opus")
    # Hash of the full generation input (ordered MAP-batch keys + reduce model/prompt
    # version). If a prior completed spec has the same source_hash, the tickets are
    # unchanged → reuse its spec_markdown and skip MAP+REDUCE entirely.
    source_hash = Column(String(64), nullable=True)
    failure_reason = Column(Text, nullable=True)

    # --- spec v2 (화면 단위 사양서) ---
    # kind='ticket'(기본, v1 티켓 기반) / 'screen'(v2 코드·화면 기반). 같은 테이블에 공존.
    kind = Column(String(20), nullable=False, default="ticket")
    # v2 렌더 입력 스냅샷: {"screens":[...], "specs":{id: gated}, "flows":{...}, "commit": "..."}.
    # 재렌더·갱신이 재조사(opus) 없이 되도록, 조사 결과를 구조화해 통째로 보관한다.
    source_data = Column(JSON, nullable=True)
    # 조사가 돈 클론 커밋 — 갱신 경로(변경 파일→영향 화면만 재조사)의 기준점.
    last_surveyed_commit = Column(String(40), nullable=True)

    created_time = Column(DateTime, default=get_kst_now)
    updated_time = Column(DateTime, default=get_kst_now, onupdate=get_kst_now)

    project = relationship(
        "Project",
        primaryjoin="ProjectSpec.project_id == Project.id",
        foreign_keys="[ProjectSpec.project_id]",
        viewonly=True,
    )
