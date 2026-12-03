import os
import subprocess
import logging
from typing import Optional
from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(prefix="/api/integrations", tags=["integrations"])
logger = logging.getLogger(__name__)


class IntegrationStatus(BaseModel):
    valid: bool
    message: str
    username: Optional[str] = None
    domain: Optional[str] = None


@router.get("/github/status", response_model=IntegrationStatus)
async def github_status():
    """Check GitHub CLI authentication status"""
    try:
        result = subprocess.run(
            ["gh", "auth", "status"],
            capture_output=True,
            text=True
        )

        if result.returncode == 0:
            output = result.stdout + result.stderr
            username = None
            for line in output.split('\n'):
                if 'Logged in to' in line and 'account' in line:
                    parts = line.split('account')
                    if len(parts) > 1:
                        username = parts[1].strip().split()[0]
                        break
            return IntegrationStatus(
                valid=True,
                username=username,
                message="GitHub CLI is authenticated"
            )
        else:
            return IntegrationStatus(
                valid=False,
                message="GitHub CLI not authenticated"
            )
    except FileNotFoundError:
        return IntegrationStatus(
            valid=False,
            message="GitHub CLI (gh) not installed"
        )
    except Exception as e:
        return IntegrationStatus(
            valid=False,
            message=f"Error: {str(e)}"
        )


@router.get("/atlassian/status", response_model=IntegrationStatus)
async def atlassian_status():
    """Check Atlassian configuration status via environment variables"""
    email = os.environ.get("ATLASSIAN_EMAIL")
    domain = os.environ.get("ATLASSIAN_DOMAIN")
    token = os.environ.get("ATLASSIAN_TOKEN")

    if email and domain and token:
        return IntegrationStatus(
            valid=True,
            domain=domain,
            message="Atlassian is configured"
        )
    else:
        missing = []
        if not email:
            missing.append("ATLASSIAN_EMAIL")
        if not domain:
            missing.append("ATLASSIAN_DOMAIN")
        if not token:
            missing.append("ATLASSIAN_TOKEN")

        return IntegrationStatus(
            valid=False,
            message=f"Missing: {', '.join(missing)}"
        )


@router.get("/figma/status", response_model=IntegrationStatus)
async def figma_status():
    """Check Figma configuration status via environment variables"""
    token = os.environ.get("FIGMA_TOKEN")

    if token:
        return IntegrationStatus(
            valid=True,
            message="Figma is configured"
        )
    else:
        return IntegrationStatus(
            valid=False,
            message="Missing: FIGMA_TOKEN"
        )


class ClaudeStatus(BaseModel):
    connected: bool
    error: Optional[str] = None


@router.get("/claude/status", response_model=ClaudeStatus)
async def claude_status():
    """Check Claude CLI status and get model information"""
    from app.services.claude_service import claude_service

    status = await claude_service.check_status()
    return ClaudeStatus(**status)


