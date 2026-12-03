"""build_settings_env_vars의 deploy_env → project_settings environment 매핑.

RC 배포는 env=`rc` 행(live Stripe · rc OAuth · APP_ENV=rc)을 읽어야 한다 —
이전 매핑('prod 외 전부 dev')은 RC를 dev TEST 키로 띄워 실결제(live) 검증을
불가능하게 했다. 본 테스트가 그 회귀를 막는다.
"""
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest

import app.project_settings.service as svc_mod
import app.models as models_mod


@asynccontextmanager
async def _fake_session():
    yield object()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "deploy_env,expected",
    [
        ("dev", "dev"),
        ("rc", "rc"),       # 핵심: rc는 더 이상 dev로 폴백하지 않는다
        ("prod", "prod"),
        ("staging", "dev"),  # 알 수 없는 값 → dev 폴백 (배포 비차단)
        ("", "dev"),
    ],
)
async def test_deploy_env_maps_to_settings_env(deploy_env, expected):
    build = AsyncMock(return_value={"APP_ENV": expected})
    with patch.object(svc_mod.project_settings_service, "build_deploy_env_vars", build), \
         patch.object(models_mod, "async_session_maker", _fake_session):
        await svc_mod.build_settings_env_vars(7, deploy_env)

    # build_deploy_env_vars(db, project_id, settings_env) — 3번째 인자가 매핑 결과
    assert build.await_count == 1
    assert build.await_args.args[2] == expected
