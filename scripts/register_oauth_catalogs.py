#!/usr/bin/env python3
"""
OAuth Provider API Catalog Registration Script

소셜 로그인 OAuth provider(Google, Kakao, Naver)를 API 카탈로그에 등록합니다.
이미 등록된 서비스명은 건너뜁니다 (대소문자 무시 중복 체크).

Usage:
    python scripts/register_oauth_catalogs.py           # 실제 등록
    python scripts/register_oauth_catalogs.py --dry-run  # 시뮬레이션 (DB 변경 없음)
"""

import sys
import os
import json
import base64
import argparse
from pathlib import Path
from typing import Dict, Any, List

import pymysql

PROJECT_ROOT = Path(__file__).parent.parent.absolute()

# OAuth provider definitions
OAUTH_PROVIDERS: List[Dict[str, Any]] = [
    {
        "service_name": "Google OAuth",
        "description": "Google 소셜 로그인 OAuth 2.0 - Authorization Code Flow. NextAuth.js GoogleProvider 사용.",
        "base_url": "https://oauth2.googleapis.com",
        "auth_type": "bearer",
        "docs_url": "https://developers.google.com/identity/protocols/oauth2",
        "is_active": True,
    },
    {
        "service_name": "Kakao OAuth",
        "description": "카카오 소셜 로그인 OAuth 2.0 - REST API Key 기반. NextAuth.js KakaoProvider 사용.",
        "base_url": "https://kauth.kakao.com",
        "auth_type": "bearer",
        "docs_url": "https://developers.kakao.com/docs/latest/ko/kakaologin/rest-api",
        "is_active": True,
    },
    {
        "service_name": "Naver OAuth",
        "description": "네이버 소셜 로그인 OAuth 2.0 - 네이버 로그인 API. NextAuth.js NaverProvider 사용.",
        "base_url": "https://nid.naver.com",
        "auth_type": "bearer",
        "docs_url": "https://developers.naver.com/docs/login/api/api.md",
        "is_active": True,
    },
]


def load_db_config() -> Dict[str, Any]:
    """db_config.json 파일에서 DB 설정 로드 (dev-factory 루트 우선)"""
    # Try dev-factory root first (parent of isolated_workspaces)
    factory_root = PROJECT_ROOT.parent.parent.parent
    candidates = [
        factory_root / "db_config.json",
        PROJECT_ROOT / "db_config.json",
    ]
    for config_path in candidates:
        if config_path.exists():
            with open(config_path, "r") as f:
                config = json.load(f)
                # Skip default root/no-password configs
                if config.get("username") != "root" or config.get("password"):
                    print(f"  Using DB config: {config_path}")
                    return config
    # Fallback to project root config
    config_path = PROJECT_ROOT / "db_config.json"
    if config_path.exists():
        print(f"  Using DB config: {config_path}")
        with open(config_path, "r") as f:
            return json.load(f)
    print(f"Error: db_config.json not found")
    sys.exit(1)


def get_db_connection():
    """pymysql DB 연결 생성"""
    config = load_db_config()
    password = config.get("password", "")
    if password:
        try:
            password = base64.b64decode(password).decode("utf-8")
        except Exception:
            pass  # password is not base64 encoded

    return pymysql.connect(
        host=config.get("host", "localhost"),
        port=config.get("port", 3306),
        user=config.get("username", "root"),
        password=password,
        database=config.get("database", "dev_factory"),
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
    )


def check_existing(cursor, service_name: str) -> bool:
    """서비스명 중복 체크 (대소문자 무시)"""
    cursor.execute(
        "SELECT id, service_name FROM api_catalogs WHERE LOWER(service_name) = LOWER(%s)",
        (service_name,),
    )
    row = cursor.fetchone()
    return row is not None


def register_provider(cursor, provider: Dict[str, Any]) -> bool:
    """단일 OAuth provider 등록. 성공 시 True, 중복 시 False 반환."""
    if check_existing(cursor, provider["service_name"]):
        print(f"  SKIP: '{provider['service_name']}' already exists")
        return False

    cursor.execute(
        """
        INSERT INTO api_catalogs (service_name, description, base_url, auth_type, docs_url, is_active)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (
            provider["service_name"],
            provider["description"],
            provider["base_url"],
            provider["auth_type"],
            provider["docs_url"],
            provider["is_active"],
        ),
    )
    print(f"  REGISTERED: '{provider['service_name']}' (id={cursor.lastrowid})")
    return True


def main():
    parser = argparse.ArgumentParser(description="Register OAuth provider API catalogs")
    parser.add_argument("--dry-run", action="store_true", help="Simulation mode (no DB changes)")
    args = parser.parse_args()

    print("=== OAuth Provider API Catalog Registration ===")
    print(f"Mode: {'DRY RUN (no DB changes)' if args.dry_run else 'LIVE'}")
    print(f"Providers: {len(OAUTH_PROVIDERS)}")
    print()

    if args.dry_run:
        for provider in OAUTH_PROVIDERS:
            print(f"  [DRY RUN] Would register: {provider['service_name']}")
            print(f"            Base URL: {provider['base_url']}")
            print(f"            Docs: {provider['docs_url']}")
        print("\nDry run complete. No changes made.")
        return

    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        registered = 0
        skipped = 0

        for provider in OAUTH_PROVIDERS:
            if register_provider(cursor, provider):
                registered += 1
            else:
                skipped += 1

        conn.commit()
        print(f"\nDone: {registered} registered, {skipped} skipped (already existed)")

    except Exception as e:
        conn.rollback()
        print(f"\nError: {e}")
        sys.exit(1)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
