from typing import List, Optional
import os
import base64
import json
from pathlib import Path
from urllib.parse import quote_plus


class Settings:
    """Application configuration - all values stored in DB, these are defaults."""

    # App settings (hardcoded, not configurable via UI)
    app_name: str = "Renaissance Factory"
    app_version: str = "1.0.0"
    # `APP_HOST=127.0.0.1` on a laptop / shared machine: the UI and API have no login, so they
    # should not be reachable from the network. The default stays 0.0.0.0 (today's behaviour).
    app_host: str = os.environ.get("APP_HOST") or "0.0.0.0"
    app_port: int = 8888
    debug: bool = False
    cors_origins: List[str] = ["*"]

    def __init__(self):
        """Initialize settings and load MySQL connection from db_config.json"""
        self._db_config = self._load_db_config()
        self.database_url = self._get_mysql_url()

    def _load_db_config(self) -> dict:
        """Load MySQL configuration from db_config.json"""
        project_root = Path(__file__).parent.parent.parent
        db_config_file = project_root / "db_config.json"

        if db_config_file.exists():
            try:
                with open(db_config_file, 'r') as f:
                    return json.load(f)
            except Exception as e:
                print(f"Warning: Could not load db_config.json: {e}")

        # Return default config (empty, will use environment variables)
        return {}

    def _get_mysql_url(self) -> str:
        """Get MySQL database URL from config or environment variables"""
        # Try to get from db_config.json
        host = self._db_config.get("host")
        port = self._db_config.get("port", 3306)
        encoded_password = self._db_config.get("password", "")
        password = base64.b64decode(encoded_password).decode('utf-8') if encoded_password else ""
        user = self._db_config.get("username", "root")
        database = self._db_config.get("database", "dev_factory")

        if host:
            return f"mysql+aiomysql://{user}:{quote_plus(password)}@{host}:{port}/{database}"

        # Fallback to environment variables
        mysql_host = os.getenv("MYSQL_HOST", "factory-alpha.cdo62e0eaar7.ap-northeast-1.rds.amazonaws.com")
        mysql_port = os.getenv("MYSQL_PORT", "3306")
        mysql_user = os.getenv("MYSQL_USER", "root")
        mysql_password = os.getenv("MYSQL_PASSWORD", "")
        mysql_database = os.getenv("MYSQL_DATABASE", "dev_factory")

        if not mysql_password:
            raise ValueError("MySQL password not found in db_config.json or MYSQL_PASSWORD environment variable")

        # Same quoting as the db_config.json path above: a password containing `@`
        # (e.g. Root@1234) otherwise splits the URL at the wrong `@` and the driver
        # tries to reach a host named "1234@localhost".
        return f"mysql+aiomysql://{quote_plus(mysql_user)}:{quote_plus(mysql_password)}@{mysql_host}:{mysql_port}/{mysql_database}"

    # Scheduler intervals (hardcoded, not configurable)
    ticket_executor_interval: int = 5  # 5 seconds
    max_concurrent_executors: int = 3  # Maximum number of concurrent ticket executors (isolated workspaces)

    # AI Timeout (configurable via Admin UI)
    ai_timeout: int = 1800  # 30 minutes (default)

    # Retry limits (hardcoded, not configurable)
    max_retry_count: int = 3  # Maximum automatic retry attempts for timeout/conflict errors

    # Configurable settings (stored in DB, loaded at startup)
    fe_repository_url: Optional[str] = None
    fe_repository_branch: Optional[str] = None
    be_repository_url: Optional[str] = None
    be_repository_branch: Optional[str] = None

    # AI Providers
    ai_primary_provider: Optional[str] = "claude"
    ai_fallback_provider: Optional[str] = None  # No fallback, use Claude only

    # Claude Model (default = no --model flag, sonnet = --model sonnet)
    claude_model: str = "default"

    # Google OAuth login (injected via environment variables, see .env.local)
    google_client_id: str = os.getenv("GOOGLE_CLIENT_ID", "")
    google_client_secret: str = os.getenv("GOOGLE_CLIENT_SECRET", "")
    google_redirect_uri: str = os.getenv(
        "GOOGLE_REDIRECT_URI", "https://dev.jan2s.ai/auth/google/callback"
    )
    session_secret: str = os.getenv("SESSION_SECRET", "")
    # "" (default) = any verified Google account; a domain = only that domain's accounts
    allowed_email_domain: str = os.getenv("ALLOWED_EMAIL_DOMAIN", "")
    session_https_only: bool = os.getenv("SESSION_HTTPS_ONLY", "true").lower() == "true"

    @property
    def db_host(self) -> str:
        """Get database host from config"""
        return self._db_config.get("host", "")


settings = Settings()
