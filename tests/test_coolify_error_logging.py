"""Coolify API 오류 로그 등급 — 「ERROR 0건」을 건강 신호로 되돌리기 위한 회귀 방지.

배경: `set_env_var` 는 "POST 로 만들고 이미 있으면 409 를 받아 PATCH" 라는 **정상 경로**인데,
`_request` 가 모든 4xx 를 ERROR 로 찍어 배포 1회마다 env 개수만큼 가짜 ERROR 가 쌓였다.
실측 2026-08-17~19 **37시간 1,232건** = 그 기간 ERROR 의 사실상 전부. 그 잡음이 진짜 신호를
덮어서, 08-15·16 에 코드리뷰가 이틀 밤 죽으며 남긴 `Prompt is too long` ERROR 18건을
**나흘간 아무도 못 봤다.**
"""
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.coolify_service import CoolifyService


def _client(status: int, body=None):
    """`async with httpx.AsyncClient(...) as client` 를 흉내내는 목."""
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {"content-type": "application/json"}
    resp.json.return_value = body if body is not None else {"message": "boom"}

    client = MagicMock()
    client.post = AsyncMock(return_value=resp)
    client.patch = AsyncMock(return_value=resp)
    client.get = AsyncMock(return_value=resp)

    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=client)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx), client


@pytest.mark.asyncio
async def test_expected_status_is_not_logged_as_error_but_still_raises():
    """제어 흐름용 상태코드는 ERROR 로 찍지 않는다. ⚠️ 예외는 **그대로** 던진다."""
    factory, _ = _client(409, {"message": "Environment variable already exists."})
    svc = CoolifyService()
    with patch("app.services.coolify_service.httpx.AsyncClient", factory):
        with pytest.raises(Exception) as exc:
            with patch.object(logging.getLogger("app.services.coolify_service"), "error") as err:
                await svc._request("POST", "/x", {}, expected_statuses=frozenset({409}))
    assert "409" in str(exc.value)          # 호출부의 분기 조건이 그대로 산다
    err.assert_not_called()                 # 로그만 조용해진다


@pytest.mark.asyncio
async def test_the_same_status_is_still_an_error_when_not_declared():
    """선언하지 않은 409 는 여전히 ERROR 다 — 전역으로 409 를 숨기면 진짜 충돌을 놓친다."""
    factory, _ = _client(409)
    svc = CoolifyService()
    with patch("app.services.coolify_service.httpx.AsyncClient", factory):
        with pytest.raises(Exception):
            with patch.object(logging.getLogger("app.services.coolify_service"), "error") as err:
                await svc._request("POST", "/x", {})
    err.assert_called_once()


@pytest.mark.asyncio
async def test_declaring_409_does_not_silence_other_failures():
    """409 를 선언해도 401/404 는 ERROR 로 남아야 한다(선언은 그 코드 하나에만 적용)."""
    factory, _ = _client(401)
    svc = CoolifyService()
    with patch("app.services.coolify_service.httpx.AsyncClient", factory):
        with pytest.raises(Exception):
            with patch.object(logging.getLogger("app.services.coolify_service"), "error") as err:
                await svc._request("POST", "/x", {}, expected_statuses=frozenset({409}))
    err.assert_called_once()


@pytest.mark.asyncio
async def test_set_env_var_still_falls_back_to_patch_on_409():
    """⚠️ 동작은 한 글자도 바뀌지 않는다 — 409 면 여전히 PATCH 로 갱신한다."""
    svc = CoolifyService()
    calls = []

    async def fake_request(method, path, data=None, retries=3, expected_statuses=None):
        calls.append((method, expected_statuses))
        if method == "POST":
            raise Exception("Coolify API error (409): already exists")
        return {}

    with patch.object(svc, "_request", side_effect=fake_request):
        await svc.set_env_var("uuid", "DB_HOST", "h")

    assert [m for m, _ in calls] == ["POST", "PATCH"]
    assert calls[0][1] == frozenset({409})   # POST 만 409 를 예상한다고 선언한다
