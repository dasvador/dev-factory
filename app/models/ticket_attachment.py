"""
TicketAttachment Model

Stores metadata for files (images, etc.) attached to tickets.
"""

from datetime import datetime
from sqlalchemy import Column, Integer, BigInteger, String, Boolean, DateTime
from sqlalchemy.orm import relationship
from zoneinfo import ZoneInfo

from .database import Base


def get_kst_now():
    """Get current time in KST timezone (naive datetime for SQLite compatibility)"""
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


class TicketAttachment(Base):
    """Ticket attachment model"""
    __tablename__ = "ticket_attachments"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # Ticket ID (0 means unassigned temporary storage)
    ticket_id = Column(Integer, nullable=False, default=0, index=True)

    # File information
    original_filename = Column(String(255), nullable=False)
    storage_path = Column(String(512), nullable=False)
    file_size = Column(BigInteger, nullable=False)
    content_type = Column(String(100), nullable=False)
    checksum = Column(String(64), nullable=True)  # SHA256

    # Image metadata (null for non-image files)
    width = Column(Integer, nullable=True)
    height = Column(Integer, nullable=True)
    is_compressed = Column(Boolean, nullable=False, default=False)

    created_time = Column(DateTime, default=get_kst_now)

    # Ticket relationship (no FK constraints in DB, managed by application - viewonly)
    ticket = relationship(
        "Ticket",
        primaryjoin="TicketAttachment.ticket_id == Ticket.id",
        foreign_keys="[TicketAttachment.ticket_id]",
        viewonly=True
    )
