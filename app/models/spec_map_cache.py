from datetime import datetime

from sqlalchemy import Column, String, Text, DateTime
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class SpecMapCache(Base):
    """Content-addressed cache of MAP-phase feature notes for spec generation.

    The `cache_key` is a hash of the exact MAP input (project name + rendered
    ticket batch + model + prompt version), so identical batches never re-run
    the (expensive) MAP Claude call. Because completed tickets are append-only,
    a project's older batches are byte-stable across regenerations and hit the
    cache — making the 2nd+ generation re-MAP only the new/changed tail batch.

    Fully content-addressed ⇒ entries are never *wrong* (a changed ticket yields
    a new key and a fresh MAP); they only accumulate. Global (not per-project):
    the project name is already part of the key.
    """

    __tablename__ = "spec_map_cache"

    cache_key = Column(String(64), primary_key=True)  # sha256 hex of the MAP input
    notes = Column(Text, nullable=False)
    created_time = Column(DateTime, default=get_kst_now)
