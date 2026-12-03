"""
Settings service for managing application settings.
Uses file-based storage instead of database.
"""

import logging
from typing import Any, Dict, Optional

from app.core.config import settings
from app.services.file_storage_service import file_storage_service

logger = logging.getLogger(__name__)

# Keys that should be persisted
PERSISTENT_KEYS = [
    "ai_primary_provider",
    "ai_fallback_provider",
    "claude_model",
    "ai_timeout",
    "max_concurrent_executors",
    "l5_immune_enabled",
    "l5_immune_interval_minutes",
    "evolution_project_id",
]


class SettingsService:
    def load_settings_from_file(self) -> int:
        """Load settings from file and apply to runtime settings.

        Returns:
            Number of settings loaded.
        """
        file_settings = file_storage_service.load_settings()

        count = 0
        for key, value in file_settings.items():
            if hasattr(settings, key) and value is not None:
                current_value = getattr(settings, key)

                # Convert stored value to appropriate type
                if isinstance(current_value, bool):
                    value = str(value).lower() == "true"
                elif isinstance(current_value, int):
                    try:
                        value = int(value)
                    except (TypeError, ValueError):
                        value = current_value

                setattr(settings, key, value)
                count += 1

        if count > 0:
            logger.info(f"Loaded {count} settings from file")
        return count

    # Alias for backward compatibility
    async def load_settings_from_db(self) -> int:
        """Load settings from file (backward-compatible async method)."""
        return self.load_settings_from_file()

    def save_setting_sync(self, key: str, value: Optional[str]) -> bool:
        """Save a single setting to file (synchronous).

        Args:
            key: Setting key.
            value: Setting value.

        Returns:
            True if successful.
        """
        if key not in PERSISTENT_KEYS:
            return False

        file_storage_service.set_setting(key, value)
        logger.info(f"Saved setting: {key}")
        return True

    async def save_setting(self, key: str, value: Optional[str]) -> bool:
        """Save a single setting to file.

        Args:
            key: Setting key.
            value: Setting value.

        Returns:
            True if successful.
        """
        return self.save_setting_sync(key, value)

    async def save_settings(self, data: Dict[str, Any]) -> None:
        """Save multiple settings to file.

        Args:
            data: Dictionary of settings to save.
        """
        # Map API keys to settings keys
        key_mapping = {
            "ai_primary_provider": "ai_primary_provider",
            "ai_fallback_provider": "ai_fallback_provider",
        }

        # Load current settings
        current_settings = file_storage_service.load_settings()

        for api_key, value in data.items():
            # Get the settings key
            settings_key = key_mapping.get(api_key, api_key)

            # Skip None values
            if value is None:
                continue

            if settings_key not in PERSISTENT_KEYS:
                continue

            # Handle empty string as reset/delete
            is_empty = isinstance(value, str) and value.strip() == ""

            # For ai_fallback_provider, empty string is allowed (means "none")
            # For other keys, empty string means delete/reset
            if is_empty and settings_key != "ai_fallback_provider":
                # Reset runtime setting to None
                if hasattr(settings, settings_key):
                    setattr(settings, settings_key, None)
                # Remove from settings (set to None)
                current_settings[settings_key] = None
                continue

            # Update runtime settings
            if hasattr(settings, settings_key):
                current_value = getattr(settings, settings_key)
                if isinstance(current_value, bool):
                    setattr(settings, settings_key, bool(value))
                else:
                    setattr(settings, settings_key, value)

            # Update file settings
            current_settings[settings_key] = str(value)

        # Save all settings to file
        file_storage_service.save_settings(current_settings)
        logger.info(f"Saved settings: {list(data.keys())}")

    async def get_all_settings(self) -> Dict[str, Optional[str]]:
        """Get all persistent settings from file.

        Returns:
            Dictionary of all settings.
        """
        return file_storage_service.load_settings()

    def reset_settings(self) -> None:
        """Reset all settings to defaults."""
        file_storage_service.reset_settings()
        # Also reset runtime settings
        settings.ai_primary_provider = "claude"
        settings.ai_fallback_provider = "codex"
        settings.claude_model = "default"
        logger.info("Settings reset to defaults")


settings_service = SettingsService()
