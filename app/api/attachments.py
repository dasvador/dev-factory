"""
Attachments API Router

Provides file upload, retrieval, and deletion functionality.
"""

from typing import List
import logging
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import get_db, TicketAttachment
from app.services.attachment_storage import attachment_storage
from app.services.image_processor import (
    is_supported_image,
    compress_image_to_fhd,
    get_image_dimensions
)
from .schemas import TicketAttachmentResponse

router = APIRouter(prefix="/api/attachments", tags=["attachments"])
logger = logging.getLogger(__name__)

# Maximum file size (500MB)
MAX_FILE_SIZE = 500 * 1024 * 1024


@router.post("/upload", response_model=TicketAttachmentResponse)
async def upload_attachment(
    file: UploadFile = File(...),
    ticket_id: int = 0,
    db: AsyncSession = Depends(get_db)
):
    """
    Upload a file.

    - If ticket_id is 0, the file is saved temporarily (to be linked to a ticket later)
    - Images are compressed to FHD resolution
    - Maximum upload size is 500MB
    """
    try:
        # Check file size
        file_data = await file.read()
        if len(file_data) > MAX_FILE_SIZE:
            raise HTTPException(
                status_code=400,
                detail=f"File size is too large. Maximum upload size is {MAX_FILE_SIZE // (1024 * 1024)}MB."
            )

        content_type = file.content_type or "application/octet-stream"
        original_filename = file.filename or "unnamed"
        width = None
        height = None
        is_compressed = False

        # Compress if the file is an image
        if is_supported_image(content_type):
            file_data, content_type, width, height, is_compressed = compress_image_to_fhd(
                file_data, content_type
            )
            # Re-check dimensions after compression
            if width == 0 or height == 0:
                # Get original dimensions if compression failed
                width, height = get_image_dimensions(file_data)

        # Save to storage
        storage_path, checksum = await attachment_storage.save(
            file_data=file_data,
            filename=original_filename,
            ticket_id=ticket_id if ticket_id > 0 else None
        )

        # Save metadata to DB
        attachment = TicketAttachment(
            ticket_id=ticket_id,
            original_filename=original_filename,
            storage_path=storage_path,
            file_size=len(file_data),
            content_type=content_type,
            checksum=checksum,
            width=width,
            height=height,
            is_compressed=is_compressed
        )
        db.add(attachment)
        await db.commit()
        await db.refresh(attachment)

        logger.info(f"Uploaded attachment: id={attachment.id}, filename={original_filename}")

        return TicketAttachmentResponse(
            id=attachment.id,
            ticket_id=attachment.ticket_id,
            original_filename=attachment.original_filename,
            storage_path=attachment.storage_path,
            file_size=attachment.file_size,
            content_type=attachment.content_type,
            width=attachment.width,
            height=attachment.height,
            is_compressed=attachment.is_compressed,
            url=attachment_storage.get_url(attachment.storage_path),
            created_time=attachment.created_time
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to upload attachment: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/ticket/{ticket_id}", response_model=List[TicketAttachmentResponse])
async def get_ticket_attachments(
    ticket_id: int,
    db: AsyncSession = Depends(get_db)
):
    """
    Get the list of attachments for a specific ticket.
    """
    result = await db.execute(
        select(TicketAttachment)
        .where(TicketAttachment.ticket_id == ticket_id)
        .order_by(TicketAttachment.created_time.asc())
    )
    attachments = result.scalars().all()

    return [
        TicketAttachmentResponse(
            id=att.id,
            ticket_id=att.ticket_id,
            original_filename=att.original_filename,
            storage_path=att.storage_path,
            file_size=att.file_size,
            content_type=att.content_type,
            width=att.width,
            height=att.height,
            is_compressed=att.is_compressed,
            url=attachment_storage.get_url(att.storage_path),
            created_time=att.created_time
        )
        for att in attachments
    ]


@router.get("/{attachment_id}", response_model=TicketAttachmentResponse)
async def get_attachment(
    attachment_id: int,
    db: AsyncSession = Depends(get_db)
):
    """
    Get information about a specific attachment.
    """
    result = await db.execute(
        select(TicketAttachment).where(TicketAttachment.id == attachment_id)
    )
    attachment = result.scalar_one_or_none()

    if not attachment:
        raise HTTPException(status_code=404, detail="Attachment not found.")

    return TicketAttachmentResponse(
        id=attachment.id,
        ticket_id=attachment.ticket_id,
        original_filename=attachment.original_filename,
        storage_path=attachment.storage_path,
        file_size=attachment.file_size,
        content_type=attachment.content_type,
        width=attachment.width,
        height=attachment.height,
        is_compressed=attachment.is_compressed,
        url=attachment_storage.get_url(attachment.storage_path),
        created_time=attachment.created_time
    )


@router.delete("/{attachment_id}")
async def delete_attachment(
    attachment_id: int,
    db: AsyncSession = Depends(get_db)
):
    """
    Delete an attachment.
    """
    result = await db.execute(
        select(TicketAttachment).where(TicketAttachment.id == attachment_id)
    )
    attachment = result.scalar_one_or_none()

    if not attachment:
        raise HTTPException(status_code=404, detail="Attachment not found.")

    # Delete file from storage
    await attachment_storage.delete(attachment.storage_path)

    # Delete record from DB
    await db.delete(attachment)
    await db.commit()

    logger.info(f"Deleted attachment: id={attachment_id}")

    return {"message": "Attachment deleted."}


async def assign_attachments_to_ticket(
    attachment_ids: List[int],
    ticket_id: int,
    db: AsyncSession
):
    """
    Assign temporarily saved attachments to a ticket.

    Args:
        attachment_ids: List of attachment IDs
        ticket_id: Ticket ID to assign to
        db: Database session
    """
    if not attachment_ids:
        return

    for att_id in attachment_ids:
        result = await db.execute(
            select(TicketAttachment).where(TicketAttachment.id == att_id)
        )
        attachment = result.scalar_one_or_none()

        if attachment and attachment.ticket_id == 0:
            # Move file in storage
            new_storage_path = await attachment_storage.move_to_ticket(
                attachment.storage_path,
                ticket_id
            )

            # Update DB
            attachment.ticket_id = ticket_id
            attachment.storage_path = new_storage_path

            logger.info(
                f"Assigned attachment {att_id} to ticket {ticket_id}"
            )

    await db.commit()
