#!/usr/bin/env python3
"""Entry point for running Dev Factory"""

import uvicorn
from app.core.config import settings

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=settings.debug,
        workers=1,  # Explicitly use single worker to prevent duplicate scheduler execution
        proxy_headers=True,
        forwarded_allow_ips="*"
    )
