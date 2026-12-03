"""Google Cloud 인증 헬퍼."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

_GCLOUD_CMD = shutil.which("gcloud") or "gcloud"

from dotenv import load_dotenv


class AuthError(Exception):
    """인증 관련 오류."""


def load_environment(env_path: str | Path | None = None) -> dict[str, str]:
    """환경변수 로드.

    Args:
        env_path: .env 파일 경로. None이면 현재 디렉토리에서 찾음.

    Returns:
        로드된 환경변수 딕셔너리.
    """
    if env_path:
        load_dotenv(env_path)
    else:
        load_dotenv()

    return {
        "GOOGLE_CLOUD_PROJECT": os.getenv("GOOGLE_CLOUD_PROJECT", ""),
        "GOOGLE_APPLICATION_CREDENTIALS": os.getenv("GOOGLE_APPLICATION_CREDENTIALS", ""),
        "STITCH_API_ENDPOINT": os.getenv("STITCH_API_ENDPOINT", ""),
    }


def verify_gcloud_auth() -> bool:
    """gcloud 인증 상태 확인.

    Returns:
        인증되어 있으면 True.

    Raises:
        AuthError: gcloud CLI가 없거나 인증되지 않은 경우.
    """
    try:
        result = subprocess.run(
            [_GCLOUD_CMD, "auth", "print-access-token"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            raise AuthError(
                "Google Cloud 인증이 필요합니다. 'gcloud auth login'을 실행하세요."
            )
        return True
    except FileNotFoundError:
        raise AuthError(
            "gcloud CLI가 설치되어 있지 않습니다. "
            "https://cloud.google.com/sdk/docs/install 에서 설치하세요."
        )
    except subprocess.TimeoutExpired:
        raise AuthError("gcloud 인증 확인 시간 초과.")


def get_access_token() -> str:
    """Google Cloud 액세스 토큰 획득.

    Returns:
        액세스 토큰 문자열.

    Raises:
        AuthError: 토큰 획득 실패 시.
    """
    try:
        result = subprocess.run(
            [_GCLOUD_CMD, "auth", "print-access-token"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            raise AuthError(f"액세스 토큰 획득 실패: {result.stderr}")
        return result.stdout.strip()
    except FileNotFoundError:
        raise AuthError("gcloud CLI가 설치되어 있지 않습니다.")
    except subprocess.TimeoutExpired:
        raise AuthError("액세스 토큰 획득 시간 초과.")


def get_project_id() -> str:
    """현재 Google Cloud 프로젝트 ID 획득.

    환경변수 GOOGLE_CLOUD_PROJECT가 설정되어 있으면 그 값을 반환하고,
    아니면 gcloud 설정에서 가져옴.

    Returns:
        프로젝트 ID 문자열.

    Raises:
        AuthError: 프로젝트 ID를 찾을 수 없는 경우.
    """
    project_id = os.getenv("GOOGLE_CLOUD_PROJECT")
    if project_id:
        return project_id

    try:
        result = subprocess.run(
            [_GCLOUD_CMD, "config", "get-value", "project"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0 or not result.stdout.strip():
            raise AuthError(
                "Google Cloud 프로젝트가 설정되지 않았습니다. "
                "'gcloud config set project <PROJECT_ID>'를 실행하거나 "
                "GOOGLE_CLOUD_PROJECT 환경변수를 설정하세요."
            )
        return result.stdout.strip()
    except FileNotFoundError:
        raise AuthError("gcloud CLI가 설치되어 있지 않습니다.")
    except subprocess.TimeoutExpired:
        raise AuthError("프로젝트 ID 확인 시간 초과.")


def validate_credentials() -> dict[str, str]:
    """전체 자격증명 검증.

    Returns:
        검증된 자격증명 정보 딕셔너리.

    Raises:
        AuthError: 자격증명 검증 실패 시.
    """
    load_environment()
    verify_gcloud_auth()

    return {
        "project_id": get_project_id(),
        "access_token": get_access_token(),
    }
