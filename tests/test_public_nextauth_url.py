"""배포가 NEXT_PUBLIC_NEXTAUTH_URL을 함께 주입하는지.

`social_login_guide.md` §7.7은 커스텀 도메인 앱에 **둘 다** 요구한다 — 서버용
`NEXTAUTH_URL`(OAuth 콜백·CSRF 화이트리스트)과 클라이언트용 `NEXT_PUBLIC_NEXTAUTH_URL`
(로그인 화면이 "지금 창의 origin이 표준 origin인가"를 판단하는 값).

팩토리는 서버용만 주입해 왔다. 그래서 가이드대로 만들어진 `LoginClient.crossOriginTarget`이
**모든 프로젝트에서 항상 null**을 반환했고, IP:port로 들어온 사용자는 그 자리에서 signIn이
시작돼 → 콜백은 도메인으로 돌아오는데 쿠키는 IP origin에 떨어져 → 안내 없이 로그인만 조용히
실패했다(실측: 프로젝트 90, `13.192.236.136:3090`).
"""

import ast
import inspect
import textwrap

import pytest

from app.services.cd_client_service import CDClient

mirror = CDClient._mirror_public_nextauth_url


def test_mirrors_nextauth_url_to_the_client_var():
    out = mirror({"NEXTAUTH_URL": "https://app.dev.jan2s.ai"})
    assert out["NEXT_PUBLIC_NEXTAUTH_URL"] == "https://app.dev.jan2s.ai"
    assert out["NEXTAUTH_URL"] == "https://app.dev.jan2s.ai"


def test_ip_origin_is_mirrored_too():
    """dev 커스텀 도메인이 없으면 NEXTAUTH_URL 자체가 IP:port다. 그때는 창의 origin과
    표준 origin이 같으므로 교정이 일어나지 않는 것이 정상 — 값은 그대로 복제한다."""
    out = mirror({"NEXTAUTH_URL": "http://10.0.142.111:3090"})
    assert out["NEXT_PUBLIC_NEXTAUTH_URL"] == "http://10.0.142.111:3090"


def test_incoming_client_var_never_wins():
    """project_settings 등에서 다른 값이 실려 와도 NEXTAUTH_URL이 이긴다.

    둘이 달라야 할 이유가 없다 — 클라이언트가 사용자를 옮기는 origin과 NextAuth가 콜백을
    돌려줄 origin이 어긋나면 그 자체로 로그인이 깨진다. rc가 NEXTAUTH_URL을 무조건
    덮어쓰는 것과 같은 규칙(환경별 실제 serving origin이 언제나 이긴다)."""
    out = mirror({
        "NEXTAUTH_URL": "https://app.rc.jan2s.ai",
        "NEXT_PUBLIC_NEXTAUTH_URL": "https://app.dev.jan2s.ai",  # 다른 환경 값이 새어 들어옴
    })
    assert out["NEXT_PUBLIC_NEXTAUTH_URL"] == "https://app.rc.jan2s.ai"


@pytest.mark.parametrize("env_vars", [None, {}, {"DB_NAME": "p90_db"}, {"NEXTAUTH_URL": ""}])
def test_no_nextauth_url_means_nothing_to_mirror(env_vars):
    """dev는 도메인도 dev IP도 못 구하면 NEXTAUTH_URL을 아예 안 넣는다. 그때 빈 값을
    클라이언트에 심으면 `new URL("")`이 던져 로그인 화면이 죽는다 — 건드리지 않는다."""
    out = mirror(env_vars)
    assert out == env_vars
    if out:
        assert "NEXT_PUBLIC_NEXTAUTH_URL" not in out


def test_does_not_mutate_the_callers_dict():
    original = {"NEXTAUTH_URL": "https://app.jan2s.ai"}
    mirror(original)
    assert "NEXT_PUBLIC_NEXTAUTH_URL" not in original


def _functions_assigning_nextauth_url():
    """`env_vars["NEXTAUTH_URL"] = ...`을 하는 함수들을 소스에서 찾는다."""
    src = textwrap.dedent(inspect.getsource(CDClient))
    found = []
    for fn in ast.walk(ast.parse(src)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        assigns = any(
            isinstance(node, ast.Assign)
            and any(
                isinstance(t, ast.Subscript)
                and isinstance(t.slice, ast.Constant)
                and t.slice.value == "NEXTAUTH_URL"
                for t in node.targets
            )
            for node in ast.walk(fn)
        )
        if assigns:
            found.append(fn)
    return found


def test_every_deploy_path_that_sets_nextauth_url_also_mirrors_it():
    """새 배포 경로가 생겨도 클라이언트 값이 빠지지 않게 하는 구조 가드.

    dev/rc/prod 세 곳이 각각 다른 규칙으로 NEXTAUTH_URL을 정한다(dev=도메인 or IP,
    rc=무조건 FQDN, prod=설정 > 실제 FQDN > 계산값). 한 곳만 빠져도 그 환경만 조용히
    안전망이 꺼진 채 배포되므로, 값을 정하는 함수는 반드시 복제도 해야 한다."""
    fns = _functions_assigning_nextauth_url()
    assert len(fns) >= 3, f"배포 경로를 못 찾았다(리팩터링?): {[f.name for f in fns]}"

    missing = [
        fn.name
        for fn in fns
        if not any(
            isinstance(node, ast.Attribute) and node.attr == "_mirror_public_nextauth_url"
            for node in ast.walk(fn)
        )
    ]
    assert not missing, (
        f"NEXTAUTH_URL을 정하면서 NEXT_PUBLIC_NEXTAUTH_URL을 복제하지 않는 경로: {missing}"
    )
