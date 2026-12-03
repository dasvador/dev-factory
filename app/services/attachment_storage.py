"""
Attachment Storage Service

Provides a storage abstraction layer.
Currently uses the local file system, with the ability to switch to S3 or similar in the future.
"""

import os
import hashlib
import logging
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional, Tuple
from datetime import datetime

logger = logging.getLogger(__name__)

# Base directory for attachments
ATTACHMENTS_BASE_DIR = Path(__file__).parent.parent.parent / "attachments"


class AttachmentStorageInterface(ABC):
    """Storage abstraction interface"""

    @abstractmethod
    async def save(
        self,
        file_data: bytes,
        filename: str,
        ticket_id: Optional[int] = None
    ) -> Tuple[str, str]:
        """
        Save a file.

        Args:
            file_data: File binary data
            filename: Original filename
            ticket_id: Ticket ID (None for temporary storage)

        Returns:
            Tuple of (storage_path, checksum)
        """
        pass

    @abstractmethod
    async def get(self, storage_path: str) -> Optional[bytes]:
        """
        Read a file.

        Args:
            storage_path: Storage path

        Returns:
            File binary data or None
        """
        pass

    @abstractmethod
    async def delete(self, storage_path: str) -> bool:
        """
        Delete a file.

        Args:
            storage_path: Storage path

        Returns:
            Whether deletion was successful
        """
        pass

    @abstractmethod
    async def exists(self, storage_path: str) -> bool:
        """
        Check if a file exists.

        Args:
            storage_path: Storage path

        Returns:
            Whether the file exists
        """
        pass

    @abstractmethod
    def get_url(self, storage_path: str) -> str:
        """
        Return the access URL for a file.

        Args:
            storage_path: Storage path

        Returns:
            Access URL
        """
        pass

    @abstractmethod
    async def move_to_ticket(
        self,
        storage_path: str,
        ticket_id: int
    ) -> str:
        """
        Move a temporarily saved file to the ticket folder.

        Args:
            storage_path: Current storage path
            ticket_id: Ticket ID

        Returns:
            New storage path
        """
        pass


class LocalAttachmentStorage(AttachmentStorageInterface):
    """Local file system storage implementation"""

    def __init__(self, base_dir: Path = ATTACHMENTS_BASE_DIR):
        self.base_dir = base_dir
        self._ensure_base_dir()

    def _ensure_base_dir(self):
        """Create base directory"""
        self.base_dir.mkdir(parents=True, exist_ok=True)
        # Also create temporary storage directory
        (self.base_dir / "unassigned").mkdir(exist_ok=True)

    def _get_ticket_dir(self, ticket_id: Optional[int]) -> Path:
        """Return directory path for a specific ticket"""
        if ticket_id is None or ticket_id == 0:
            return self.base_dir / "unassigned"
        return self.base_dir / f"ticket_{ticket_id}"

    def _generate_unique_filename(self, original_filename: str) -> str:
        """Generate a unique filename"""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        name, ext = os.path.splitext(original_filename)
        # Sanitize filename (remove special characters)
        safe_name = "".join(c for c in name if c.isalnum() or c in "._-")[:50]
        return f"{timestamp}_{safe_name}{ext}"

    def _calculate_checksum(self, data: bytes) -> str:
        """Calculate SHA256 checksum"""
        return hashlib.sha256(data).hexdigest()

    async def save(
        self,
        file_data: bytes,
        filename: str,
        ticket_id: Optional[int] = None
    ) -> Tuple[str, str]:
        """Save a file"""
        try:
            ticket_dir = self._get_ticket_dir(ticket_id)
            ticket_dir.mkdir(parents=True, exist_ok=True)

            unique_filename = self._generate_unique_filename(filename)
            file_path = ticket_dir / unique_filename

            with open(file_path, 'wb') as f:
                f.write(file_data)

            # Save as relative path (based on base_dir)
            storage_path = str(file_path.relative_to(self.base_dir))
            checksum = self._calculate_checksum(file_data)

            logger.info(f"Saved attachment: {storage_path} ({len(file_data)} bytes)")
            return storage_path, checksum

        except Exception as e:
            logger.error(f"Failed to save attachment: {e}")
            raise

    async def get(self, storage_path: str) -> Optional[bytes]:
        """Read a file"""
        try:
            file_path = self.base_dir / storage_path
            if not file_path.exists():
                logger.warning(f"Attachment not found: {storage_path}")
                return None

            with open(file_path, 'rb') as f:
                return f.read()

        except Exception as e:
            logger.error(f"Failed to read attachment: {e}")
            return None

    async def delete(self, storage_path: str) -> bool:
        """Delete a file"""
        try:
            file_path = self.base_dir / storage_path
            if file_path.exists():
                file_path.unlink()
                logger.info(f"Deleted attachment: {storage_path}")

                # Clean up empty directory
                parent_dir = file_path.parent
                if parent_dir != self.base_dir and not any(parent_dir.iterdir()):
                    parent_dir.rmdir()
                    logger.info(f"Removed empty directory: {parent_dir}")

                return True
            return False

        except Exception as e:
            logger.error(f"Failed to delete attachment: {e}")
            return False

    async def exists(self, storage_path: str) -> bool:
        """Check if a file exists"""
        file_path = self.base_dir / storage_path
        return file_path.exists()

    def get_url(self, storage_path: str) -> str:
        """Return file access URL (relative to local server)"""
        return f"/attachments/{storage_path}"

    def get_absolute_path(self, storage_path: str) -> str:
        """Return absolute file path (for AI service)"""
        return str(self.base_dir / storage_path)

    async def move_to_ticket(
        self,
        storage_path: str,
        ticket_id: int
    ) -> str:
        """Move temporary file to ticket folder"""
        try:
            old_path = self.base_dir / storage_path
            if not old_path.exists():
                logger.error(f"Attachment not found for move: {storage_path}")
                return storage_path

            # Return as-is if already in the target ticket folder
            expected_prefix = f"ticket_{ticket_id}/"
            if storage_path.startswith(expected_prefix):
                return storage_path

            # Move to new directory
            new_dir = self._get_ticket_dir(ticket_id)
            new_dir.mkdir(parents=True, exist_ok=True)

            new_path = new_dir / old_path.name
            old_path.rename(new_path)

            new_storage_path = str(new_path.relative_to(self.base_dir))
            logger.info(f"Moved attachment: {storage_path} -> {new_storage_path}")

            # Clean up empty directory
            old_dir = old_path.parent
            if old_dir != self.base_dir and not any(old_dir.iterdir()):
                old_dir.rmdir()

            return new_storage_path

        except Exception as e:
            logger.error(f"Failed to move attachment: {e}")
            return storage_path


# Singleton instance
# To switch to S3 in the future, just replace this instance
attachment_storage = LocalAttachmentStorage()


def copy_ticket_attachments_to_workspace(attachments: list, working_directory: str) -> list:
    """Copy ticket attachment files into the isolated workspace's `.ticket_inbox/`
    so the AI can reach them via its Read tool (and copy/extract them into the
    importer-expected location). Returns a new list with each attachment's
    `path` rewritten to the workspace-internal copy.

    Why this matters: the original `path` points at the factory-side attachment
    store (outside the workspace), which violates the AI's "no parent-directory
    access" rule and isn't part of the project repo. A previous ticket created
    the right schema/importer but never copied the CSV into `data_imports/raw/`,
    so the deployed container had zero rows. Placing files inside the workspace
    closes that gap structurally — the AI just has to copy from `.ticket_inbox/`
    to the destination it chooses, with no awareness of factory paths.

    `.ticket_inbox/` is added to `.gitignore` so `git add -A` doesn't capture
    the raw inbox (the AI is expected to commit the file at its FINAL location,
    e.g. `data_imports/raw/`).
    """
    import shutil
    if not attachments:
        return attachments

    repo_root = Path(working_directory)
    inbox = repo_root / ".ticket_inbox"
    try:
        inbox.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        logger.warning(f"[TicketAttachment] Could not create inbox {inbox}: {e}")
        return attachments

    # Idempotent .gitignore entry — the inbox is workspace-scratch, not source
    gitignore = repo_root / ".gitignore"
    entry = ".ticket_inbox/"
    try:
        if gitignore.exists():
            existing = gitignore.read_text(encoding="utf-8", errors="ignore")
            if entry not in existing.splitlines():
                with gitignore.open("a", encoding="utf-8") as f:
                    if existing and not existing.endswith("\n"):
                        f.write("\n")
                    f.write(f"{entry}\n")
        else:
            gitignore.write_text(f"{entry}\n", encoding="utf-8")
    except Exception as e:
        logger.warning(f"[TicketAttachment] Could not update .gitignore: {e}")

    updated = []
    for att in attachments:
        src_path = att.get("path")
        filename = att.get("filename") or (Path(src_path).name if src_path else None)
        if not src_path or not filename:
            updated.append(att)
            continue
        src = Path(src_path)
        if not src.exists():
            logger.warning(f"[TicketAttachment] Source missing, skipping: {src}")
            updated.append(att)
            continue
        # Use the original filename, not the stored unique name, so the AI sees
        # the name the user uploaded ("products.csv" rather than "20260513_...csv")
        dest = inbox / Path(filename).name
        try:
            shutil.copy2(src, dest)
            new_att = dict(att)
            new_att["path"] = str(dest)
            updated.append(new_att)
            logger.info(f"[TicketAttachment] Copied to workspace: {dest}")
        except Exception as e:
            logger.warning(f"[TicketAttachment] Copy failed {src} -> {dest}: {e}")
            updated.append(att)
    return updated
