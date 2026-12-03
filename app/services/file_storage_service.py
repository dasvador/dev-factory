"""
File-based storage service for AppSettings and AdminLocks.
Replaces database-based storage with JSON files.
"""

import json
import logging
import os
from pathlib import Path
from threading import Lock
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Base directory for data files
DATA_DIR = Path(__file__).parent.parent.parent / "data"
SETTINGS_FILE = DATA_DIR / "app_settings.json"
LOCKS_FILE = DATA_DIR / "admin_locks.json"

# Thread safety locks
_settings_lock = Lock()
_locks_lock = Lock()

# Default values
DEFAULT_SETTINGS = {
    "ai_primary_provider": "claude",
    "ai_fallback_provider": "codex",
    "claude_model": "default",
    "l5_immune_enabled": "false",
    "l5_immune_interval_minutes": "30"
}

DEFAULT_LOCKS = {
    "ticket_executor": {"is_locked": False, "locked_reason": None},
    "log_monitor": {"is_locked": False, "locked_reason": None},
    "test_executor": {"is_locked": True, "locked_reason": None}
}


class FileStorageService:
    """Service for managing file-based storage of settings and locks."""

    def __init__(self):
        """Initialize the service and ensure data directory exists."""
        self._ensure_data_dir()

    def _ensure_data_dir(self) -> None:
        """Ensure the data directory exists."""
        DATA_DIR.mkdir(parents=True, exist_ok=True)

    # ========== AppSettings Methods ==========

    def load_settings(self) -> Dict[str, Any]:
        """Load all settings from file.

        Returns:
            Dictionary of settings. Returns defaults if file doesn't exist.
        """
        with _settings_lock:
            if not SETTINGS_FILE.exists():
                # Initialize with defaults
                self._save_settings_internal(DEFAULT_SETTINGS.copy())
                return DEFAULT_SETTINGS.copy()

            try:
                with open(SETTINGS_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    # Merge with defaults to ensure all keys exist
                    result = DEFAULT_SETTINGS.copy()
                    result.update(data)
                    return result
            except (json.JSONDecodeError, IOError) as e:
                logger.error(f"Error loading settings file: {e}")
                return DEFAULT_SETTINGS.copy()

    def save_settings(self, data: Dict[str, Any]) -> None:
        """Save settings to file.

        Args:
            data: Dictionary of settings to save.
        """
        with _settings_lock:
            self._save_settings_internal(data)

    def _save_settings_internal(self, data: Dict[str, Any]) -> None:
        """Internal method to save settings (assumes lock is held)."""
        self._ensure_data_dir()
        try:
            with open(SETTINGS_FILE, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            logger.debug(f"Settings saved to {SETTINGS_FILE}")
        except IOError as e:
            logger.error(f"Error saving settings file: {e}")
            raise

    def get_setting(self, key: str) -> Optional[str]:
        """Get a single setting value.

        Args:
            key: Setting key to retrieve.

        Returns:
            Setting value or None if not found.
        """
        settings_data = self.load_settings()
        return settings_data.get(key)

    def set_setting(self, key: str, value: Optional[str]) -> None:
        """Set a single setting value.

        Args:
            key: Setting key.
            value: Setting value.
        """
        with _settings_lock:
            # Load current settings
            if SETTINGS_FILE.exists():
                try:
                    with open(SETTINGS_FILE, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                except (json.JSONDecodeError, IOError):
                    data = DEFAULT_SETTINGS.copy()
            else:
                data = DEFAULT_SETTINGS.copy()

            # Update the specific key
            data[key] = value
            self._save_settings_internal(data)

    def reset_settings(self) -> None:
        """Reset settings to default values."""
        with _settings_lock:
            self._save_settings_internal(DEFAULT_SETTINGS.copy())
        logger.info("Settings reset to defaults")

    # ========== AdminLocks Methods ==========

    def load_locks(self) -> Dict[str, Dict[str, Any]]:
        """Load all admin locks from file.

        Returns:
            Dictionary of locks. Returns defaults if file doesn't exist.
        """
        with _locks_lock:
            if not LOCKS_FILE.exists():
                # Initialize with defaults
                self._save_locks_internal(DEFAULT_LOCKS.copy())
                return DEFAULT_LOCKS.copy()

            try:
                with open(LOCKS_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    # Merge with defaults to ensure all keys exist
                    result = {}
                    for key in DEFAULT_LOCKS:
                        if key in data:
                            result[key] = data[key]
                        else:
                            result[key] = DEFAULT_LOCKS[key].copy()
                    return result
            except (json.JSONDecodeError, IOError) as e:
                logger.error(f"Error loading locks file: {e}")
                return DEFAULT_LOCKS.copy()

    def save_locks(self, data: Dict[str, Dict[str, Any]]) -> None:
        """Save locks to file.

        Args:
            data: Dictionary of locks to save.
        """
        with _locks_lock:
            self._save_locks_internal(data)

    def _save_locks_internal(self, data: Dict[str, Dict[str, Any]]) -> None:
        """Internal method to save locks (assumes lock is held)."""
        self._ensure_data_dir()
        try:
            with open(LOCKS_FILE, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            logger.debug(f"Locks saved to {LOCKS_FILE}")
        except IOError as e:
            logger.error(f"Error saving locks file: {e}")
            raise

    def get_lock(self, executor_type: str) -> Dict[str, Any]:
        """Get lock status for a specific executor.

        Args:
            executor_type: Type of executor (ticket_executor, log_monitor, test_executor).

        Returns:
            Lock data with is_locked and locked_reason.
        """
        locks = self.load_locks()
        if executor_type in locks:
            return locks[executor_type]
        # Return default for unknown executor type
        return {"is_locked": False, "locked_reason": None}

    def set_lock(self, executor_type: str, is_locked: bool, reason: Optional[str] = None) -> Dict[str, Any]:
        """Set lock status for a specific executor.

        Args:
            executor_type: Type of executor.
            is_locked: Whether to lock the executor.
            reason: Optional reason for locking.

        Returns:
            Updated lock data.
        """
        with _locks_lock:
            # Load current locks
            if LOCKS_FILE.exists():
                try:
                    with open(LOCKS_FILE, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                except (json.JSONDecodeError, IOError):
                    data = DEFAULT_LOCKS.copy()
            else:
                data = DEFAULT_LOCKS.copy()

            # Update the specific lock
            data[executor_type] = {
                "is_locked": is_locked,
                "locked_reason": reason
            }
            self._save_locks_internal(data)

            return data[executor_type]

    def is_locked(self, executor_type: str) -> bool:
        """Check if an executor is locked.

        Args:
            executor_type: Type of executor.

        Returns:
            True if locked, False otherwise.
        """
        lock = self.get_lock(executor_type)
        return lock.get("is_locked", False)

    def get_all_locks_as_list(self) -> list:
        """Get all locks as a list of dictionaries (for API compatibility).

        Returns:
            List of lock objects with executor_type, is_locked, locked_reason.
        """
        locks = self.load_locks()
        result = []
        for executor_type, lock_data in locks.items():
            result.append({
                "executor_type": executor_type,
                "is_locked": lock_data.get("is_locked", False),
                "locked_reason": lock_data.get("locked_reason")
            })
        return result

    def reset_locks(self) -> None:
        """Reset locks to default values."""
        with _locks_lock:
            self._save_locks_internal(DEFAULT_LOCKS.copy())
        logger.info("Locks reset to defaults")


# Singleton instance
file_storage_service = FileStorageService()
