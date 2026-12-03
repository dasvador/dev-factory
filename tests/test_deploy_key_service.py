"""Tests for automatic Coolify deploy-key registration.

핵심 계약:
- 실패해도 예외를 던지지 않고 (None, 사유)를 돌려준다 → 호출부는 기본 키로 진행.
- GitHub 먼저, Coolify 나중. Coolify가 실패하면 GitHub 키를 롤백해 고아 키를
  남기지 않는다.
"""

from unittest.mock import AsyncMock

import pytest

from app.services import deploy_key_service as dks
from app.services.deploy_key_service import DeployKeyService, parse_github_repo


class TestParseGithubRepo:
    @pytest.mark.parametrize("url,expected", [
        ("https://github.com/WooDangTT/ai-rescue", "woodangtt/ai-rescue"),
        ("https://github.com/WooDangTT/ai-rescue.git", "woodangtt/ai-rescue"),
        ("https://github.com/WooDangTT/ai-rescue/", "woodangtt/ai-rescue"),
        ("git@github.com:WooDangTT/ai-rescue.git", "woodangtt/ai-rescue"),
    ])
    def test_parses(self, url, expected):
        assert parse_github_repo(url) == expected

    @pytest.mark.parametrize("url", [
        "", "https://gitlab.com/a/b", "https://github.com/onlyowner", "not a url",
    ])
    def test_rejects(self, url):
        assert parse_github_repo(url) is None


@pytest.mark.asyncio
async def test_legacy_map_hit_short_circuits(monkeypatch):
    svc = DeployKeyService()
    monkeypatch.setattr(svc, "_coolify_key_exists", AsyncMock(return_value=True))
    lookup = AsyncMock()
    monkeypatch.setattr(svc, "_lookup", lookup)

    uuid, msg = await svc.ensure_deploy_key("https://github.com/WooDangTT/jang2su-prototype")

    from app.services.coolify_service import DEPLOY_KEY_MAP
    assert uuid == DEPLOY_KEY_MAP["jang2su-prototype"]
    lookup.assert_not_awaited()  # 살아있는 매핑이 있으면 DB/발급을 건드리지 않는다


@pytest.mark.asyncio
async def test_stale_legacy_map_entry_falls_through_to_auto_issue(monkeypatch):
    """맵의 UUID가 Coolify에 없으면(실제 ai-rescue 항목이 그렇다) 자동 발급으로 간다.

    맵을 무조건 신뢰하면 죽은 UUID로 앱을 만들어 "Private Key not found" 404가 난다.
    """
    svc = DeployKeyService()
    monkeypatch.setattr(svc, "_coolify_key_exists", AsyncMock(return_value=False))
    monkeypatch.setattr(svc, "_lookup", AsyncMock(return_value=None))
    monkeypatch.setattr(svc, "_create", AsyncMock(return_value=("auto-uuid", "배포 키 자동 등록 완료")))

    uuid, msg = await svc.ensure_deploy_key("https://github.com/WooDangTT/ai-rescue")

    assert uuid == "auto-uuid"


@pytest.mark.asyncio
async def test_non_github_repo_is_skipped():
    uuid, msg = await DeployKeyService().ensure_deploy_key("https://gitlab.com/a/b")
    assert uuid is None
    assert "GitHub" in msg


@pytest.mark.asyncio
async def test_reuses_stored_key_when_still_present(monkeypatch):
    svc = DeployKeyService()
    monkeypatch.setattr(svc, "_lookup", AsyncMock(return_value="stored-uuid"))
    monkeypatch.setattr(svc, "_coolify_key_exists", AsyncMock(return_value=True))
    create = AsyncMock()
    monkeypatch.setattr(svc, "_create", create)

    uuid, msg = await svc.ensure_deploy_key("https://github.com/WooDangTT/brand-new")

    assert uuid == "stored-uuid"
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_reissues_when_coolify_key_vanished(monkeypatch):
    # Coolify에서 사라진 UUID를 그대로 쓰면 신규 앱 생성이 404로 죽는다.
    svc = DeployKeyService()
    monkeypatch.setattr(svc, "_lookup", AsyncMock(return_value="stale-uuid"))
    monkeypatch.setattr(svc, "_coolify_key_exists", AsyncMock(return_value=False))
    forget = AsyncMock()
    monkeypatch.setattr(svc, "_forget", forget)
    monkeypatch.setattr(svc, "_create", AsyncMock(return_value=("fresh-uuid", "ok")))

    uuid, _ = await svc.ensure_deploy_key("https://github.com/WooDangTT/brand-new")

    assert uuid == "fresh-uuid"
    forget.assert_awaited_once()


@pytest.mark.asyncio
async def test_github_permission_failure_stops_before_coolify(monkeypatch):
    svc = DeployKeyService()
    monkeypatch.setattr(dks, "_generate_keypair", lambda: ("PRIVATE", "ssh-ed25519 PUBLIC"))
    monkeypatch.setattr(
        svc, "_github_add_deploy_key",
        AsyncMock(return_value=(None, "GitHub deploy key 등록 권한 없음(403) — admin 권한 필요")),
    )
    coolify_create = AsyncMock()
    monkeypatch.setattr(svc, "_coolify_create_key", coolify_create)

    uuid, msg = await svc._create("woodangtt/brand-new")

    assert uuid is None
    assert "권한 없음" in msg
    coolify_create.assert_not_awaited()  # 권한 없으면 Coolify에 고아 키를 만들지 않는다


@pytest.mark.asyncio
async def test_coolify_failure_rolls_back_github_key(monkeypatch):
    svc = DeployKeyService()
    monkeypatch.setattr(dks, "_generate_keypair", lambda: ("PRIVATE", "ssh-ed25519 PUBLIC"))
    monkeypatch.setattr(svc, "_github_add_deploy_key", AsyncMock(return_value=(777, "ok")))
    monkeypatch.setattr(svc, "_coolify_create_key", AsyncMock(side_effect=Exception("500")))
    rollback = AsyncMock()
    monkeypatch.setattr(svc, "_github_delete_deploy_key", rollback)
    monkeypatch.setattr(svc, "_remember", AsyncMock())

    uuid, msg = await svc._create("woodangtt/brand-new")

    assert uuid is None
    assert "롤백" in msg
    rollback.assert_awaited_once_with("woodangtt/brand-new", 777)


@pytest.mark.asyncio
async def test_happy_path_persists_mapping(monkeypatch):
    svc = DeployKeyService()
    monkeypatch.setattr(dks, "_generate_keypair", lambda: ("PRIVATE", "ssh-ed25519 PUBLIC"))
    monkeypatch.setattr(svc, "_github_add_deploy_key", AsyncMock(return_value=(777, "ok")))
    monkeypatch.setattr(svc, "_coolify_create_key", AsyncMock(return_value="new-uuid"))
    remember = AsyncMock()
    monkeypatch.setattr(svc, "_remember", remember)

    uuid, msg = await svc._create("woodangtt/brand-new")

    assert uuid == "new-uuid"
    remember.assert_awaited_once_with("woodangtt/brand-new", "new-uuid", 777)


@pytest.mark.asyncio
async def test_unexpected_exception_is_swallowed(monkeypatch):
    svc = DeployKeyService()
    monkeypatch.setattr(svc, "_lookup", AsyncMock(side_effect=Exception("db down")))

    uuid, msg = await svc.ensure_deploy_key("https://github.com/WooDangTT/brand-new")

    assert uuid is None
    assert "실패" in msg


@pytest.mark.asyncio
async def test_coolify_list_failure_keeps_existing_key(monkeypatch):
    # 목록 조회 실패로 멀쩡한 키를 버리고 재발급하면 GitHub에 키가 중복 누적된다.
    from app.services import coolify_service as cs
    monkeypatch.setattr(cs.coolify_service, "_request", AsyncMock(side_effect=Exception("timeout")))
    assert await DeployKeyService._coolify_key_exists("any") is True


class TestGithubTokenResolution:
    """alpha에는 GITHUB_TOKEN env가 없고 gh CLI로만 인증돼 있다 — env만 보면
    그 환경에서 deploy key 자동 등록이 항상 실패한다."""

    def test_env_wins(self, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "env-token")
        assert dks._github_token() == "env-token"

    def test_falls_back_to_gh_cli(self, monkeypatch):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        import subprocess as sp

        class _R:
            returncode = 0
            stdout = "gh-token\n"

        monkeypatch.setattr(dks.subprocess, "run", lambda *a, **k: _R())
        assert dks._github_token() == "gh-token"

    def test_returns_empty_when_gh_unavailable(self, monkeypatch):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)

        def _boom(*a, **k):
            raise FileNotFoundError("gh not installed")

        monkeypatch.setattr(dks.subprocess, "run", _boom)
        assert dks._github_token() == ""

    def test_returns_empty_when_gh_not_authenticated(self, monkeypatch):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)

        class _R:
            returncode = 1
            stdout = ""

        monkeypatch.setattr(dks.subprocess, "run", lambda *a, **k: _R())
        assert dks._github_token() == ""
