"""배포 env 계약 — 세션 서명키가 어느 환경에서도 비지 않도록 고정한다.

프로젝트 91 사고: `ENV_CONFIG["prod"]`에만 JWT_SECRET이 없어서 dev/rc 로그인은
정상인데 리얼 배포에서만 `POST /api/auth/login`이 500으로 죽었다
("로그인 설정이 완료되지 않아 로그인할 수 없습니다.").
앱은 서명키가 없을 때 폴백 시크릿을 만들지 않고 일부러 실패시키므로(위조 방지),
키 부재는 곧 그 환경의 로그인 전면 중단이다. 눈으로는 잘 안 보이는 누락이라
환경 dict를 늘릴 때마다 여기서 걸리게 한다.
"""

import inspect
import re

import pytest

from app.services import cd_client_service
from app.services.cd_client_service import CDClient

ENVIRONMENTS = ("dev", "rc", "prod")


@pytest.mark.parametrize("environment", ENVIRONMENTS)
@pytest.mark.parametrize("key", CDClient.SESSION_SECRET_KEYS)
def test_every_environment_has_a_session_secret(environment, key):
    value = CDClient.ENV_CONFIG[environment].get(key)
    assert isinstance(value, str) and value.strip(), (
        f"ENV_CONFIG['{environment}']에 {key}가 없다 — 그 환경의 로그인이 전부 500이 된다"
    )


@pytest.mark.parametrize("key", CDClient.SESSION_SECRET_KEYS)
def test_session_secrets_differ_per_environment(key):
    """rc와 prod는 같은 PROD RDS의 같은 p{id}_db를 공유한다 — 데이터가 같으므로
    세션 격리는 오직 서명키가 다르다는 사실에만 기댄다. 값이 겹치면 rc에서 받은
    세션 쿠키가 prod에서 그대로 통한다."""
    values = [CDClient.ENV_CONFIG[env][key] for env in ENVIRONMENTS]
    assert len(set(values)) == len(values), f"{key}가 환경 간에 겹친다: {values}"


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_redeploy_of_an_existing_app_reapplies_baseline_env(environment):
    """ENV_CONFIG를 고쳐도 **이미 만들어진 앱**에 전달될 경로가 있어야 한다.

    set_db_env가 신규 생성 분기에서만 돌면, 값을 채워도 기존 앱은 영원히 못 받는다.
    dev·rc는 이미 이 문제를 겪고 재배포 분기에 호출을 넣었는데 prod만 빠져 있었고,
    그래서 프로젝트 91은 JWT_SECRET을 채워도 재배포로 고칠 수가 없었다.
    분기별 호출을 런타임으로 재현하려면 Coolify·Lightsail·DNS를 통째로 흉내 내야 해서,
    "환경마다 호출이 2곳(신규 생성 + 기존 재배포) 이상"이라는 소스 수준 계약으로 고정한다.
    """
    source = inspect.getsource(cd_client_service)
    calls = re.findall(r"set_db_env\([^)]*?,\s*[\"'](\w+)[\"']", source)
    assert calls.count(environment) >= 2, (
        f"set_db_env(..., '{environment}', ...) 호출이 {calls.count(environment)}곳뿐이다 — "
        f"기존 앱 재배포 분기에서 baseline env를 다시 적용하는지 확인할 것"
    )


@pytest.mark.parametrize("environment", ENVIRONMENTS)
def test_every_environment_has_db_credentials(environment):
    config = CDClient.ENV_CONFIG[environment]
    for key in ("DB_HOST", "DB_PORT", "DB_USER", "DB_PASSWORD"):
        assert config.get(key), f"ENV_CONFIG['{environment}']에 {key}가 없다"
