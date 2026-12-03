"""도구 실행 백엔드 두 개 — 컨테이너(격리)와 호스트(격리 없음), 그리고 기본값이 sdk 인 이유.

전환의 요지: 도커가 없을 때 **실행기 전체를 CLI 로 되돌리는 것은 과잉**이다. 컨테이너가 주는 것은
격리 하나이고, SDK 가 주는 나머지는 도커와 무관하다 — 도구 다섯 개 허용 목록, 온디맨드 기억 도구,
도구 호출 단위 계측, 턴·예산 상한, 디스크의 조상 `CLAUDE.md` 를 읽지 않는 프롬프트. 그래서 도커가
없으면 **백엔드만** 호스트로 내려가고 실행기는 그대로 SDK 다.

⚠️ 호스트 백엔드에는 격리가 없다. 그 사실이 (a) 경고 로그, (b) `run` 도구 설명, (c) 이벤트 로그의
`isolated` 필드 세 곳에 나타나야 한다 — 모델에게 "네트워크가 없다"고 거짓말하면 실패 원인을 잘못
보고한다.
"""
import asyncio
from pathlib import Path

import pytest

from app.services import sdk_phase
from sdk_executor.local_workspace import LocalWorkspace
from sdk_executor.tools import build_sandbox_tools, tool_names


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture
def ws(tmp_path):
    ticket = tmp_path / "ticket_1"
    (ticket / "main").mkdir(parents=True)
    return ticket, ticket / "main"


# ------------------------------------------------------------------ the default ----

def test_sdk_is_the_default_executor():
    """도커가 없어도 백엔드만 내려가므로 기본값을 sdk 로 둘 수 있다 — 이게 이 PR 의 요지다."""
    assert sdk_phase.executor_mode({}) == "sdk"
    assert sdk_phase.executor_mode({"FACTORY_EXECUTOR_MODE": "cli"}) == "cli"
    assert sdk_phase.executor_mode({"FACTORY_EXECUTOR_MODE": "nonsense"}) == "cli"  # 모르는 값은 보수적으로


def test_backend_defaults_to_auto():
    assert sdk_phase.configured_backend({}) == "auto"
    assert sdk_phase.configured_backend({"FACTORY_SDK_BACKEND": "local"}) == "local"
    assert sdk_phase.configured_backend({"FACTORY_SDK_BACKEND": "container"}) == "container"
    assert sdk_phase.configured_backend({"FACTORY_SDK_BACKEND": "k8s"}) == "auto"


# ------------------------------------------------------------------ selection ----

def test_auto_uses_the_container_when_docker_answers(monkeypatch):
    import sdk_executor.container as container_mod

    async def ok(cfg=None, *, force=False):
        return True, "29.8.0"

    monkeypatch.setattr(container_mod, "docker_available", ok)
    assert _run(sdk_phase.resolve_backend({})) == ("container", "docker 29.8.0")


def test_auto_degrades_to_the_host_when_docker_is_missing(monkeypatch):
    import sdk_executor.container as container_mod

    async def missing(cfg=None, *, force=False):
        return False, "Cannot connect to the Docker daemon"

    monkeypatch.setattr(container_mod, "docker_available", missing)
    backend, reason = _run(sdk_phase.resolve_backend({}))
    assert backend == "local" and "docker unavailable" in reason


def test_requiring_the_container_fails_loudly_instead_of_degrading(monkeypatch):
    """격리가 요구사항인 환경에서는 조용히 내려가는 것이 최악이다."""
    import sdk_executor.container as container_mod

    async def missing(cfg=None, *, force=False):
        return False, "daemon not running"

    monkeypatch.setattr(container_mod, "docker_available", missing)
    with pytest.raises(RuntimeError, match="Docker is unusable"):
        _run(sdk_phase.resolve_backend({"FACTORY_SDK_BACKEND": "container"}))


def test_local_backend_never_probes_docker(monkeypatch):
    import sdk_executor.container as container_mod

    async def boom(cfg=None, *, force=False):
        raise AssertionError("must not probe when the backend is pinned to local")

    monkeypatch.setattr(container_mod, "docker_available", boom)
    assert _run(sdk_phase.resolve_backend({"FACTORY_SDK_BACKEND": "local"}))[0] == "local"


def test_container_deps_prep_is_off_for_the_host_backend():
    """호스트에서 도구가 돌면 필요한 것은 호스트의 node_modules 다 — 컨테이너 설치는 플랫폼도
    틀리고 애초에 없는 도커를 요구한다. 그래서 ticket_executor 의 기존 호스트 prewarm 이 돈다."""
    assert sdk_phase.deps_prep_enabled({"FACTORY_SDK_BACKEND": "local"}) is False
    assert sdk_phase.deps_prep_enabled({"FACTORY_SDK_BACKEND": "container"}) is True


# ------------------------------------------------------------------ the host backend ----

def test_paths_are_bounded_even_on_the_host(ws):
    ticket, main = ws
    box = LocalWorkspace(str(main), mount_root=str(ticket))
    assert box.resolve_path("src/a.ts") == str(main / "src/a.ts")
    assert box.resolve_path(str(ticket / "other")) == str(ticket / "other")
    for escape in ("/etc/passwd", "../../../../etc/passwd"):
        with pytest.raises(ValueError):
            box.resolve_path(escape)


def test_the_workspace_must_be_inside_the_mount_root(tmp_path):
    with pytest.raises(ValueError):
        LocalWorkspace(str(tmp_path / "a"), mount_root=str(tmp_path / "b"))


def test_it_presents_the_same_surface_as_the_container(ws):
    """도구 레이어는 덕 타이핑이다 — 메서드 이름이 어긋나면 런타임에야 터진다."""
    _, main = ws
    box = LocalWorkspace(str(main))
    for name in ("exec", "read_file", "write_file", "list_dir", "resolve_path",
                 "container_workspace", "container_root", "collected_patches", "name"):
        assert hasattr(box, name), name
    assert tool_names(build_sandbox_tools(box)) == [
        "mcp__sandbox__run", "mcp__sandbox__read_file", "mcp__sandbox__write_file",
        "mcp__sandbox__edit_file", "mcp__sandbox__list_dir",
    ]


def test_it_says_out_loud_that_there_is_no_isolation(ws):
    _, main = ws
    box = LocalWorkspace(str(main))
    assert box.isolated is False and box.has_network is True


def test_the_run_tool_description_matches_the_backend(ws):
    """컨테이너에서는 '네트워크 없음', 호스트에서는 '있지만 설치 금지' 라고 말해야 한다."""
    _, main = ws
    local_desc = build_sandbox_tools(LocalWorkspace(str(main)))[0].description

    class _FakeContainer:
        has_network = False
        isolated = True

        async def exec(self, *a, **k):
            raise NotImplementedError

    container_desc = build_sandbox_tools(_FakeContainer())[0].description
    assert "NO network" in container_desc and "isolated sandbox" in container_desc
    assert "Network IS available" in local_desc and "NO network" not in local_desc


def test_write_then_read_through_the_tool_surface(ws):
    _, main = ws
    box = LocalWorkspace(str(main))
    _run(box.write_file("deep/dir/a.txt", b"hi"))
    assert (main / "deep/dir/a.txt").read_bytes() == b"hi"
    assert _run(box.read_file("deep/dir/a.txt")) == b"hi"
    with pytest.raises(FileNotFoundError):
        _run(box.read_file("nope.txt"))


def test_exec_truncates_output_before_it_reaches_the_model(ws):
    _, main = ws
    box = LocalWorkspace(str(main), max_output_chars=500)
    res = _run(box.exec("seq 1 5000"))
    assert res.ok and len(res.stdout) <= 600 and "omitted" in res.stdout


def test_a_timeout_takes_the_whole_process_group(ws):
    """npm 이 node 를 띄우고 node 가 또 띄운다 — 리더만 죽이면 자식이 남는다."""
    _, main = ws
    box = LocalWorkspace(str(main), exec_timeout_seconds=1)
    res = _run(box.exec("sleep 20"))
    assert res.timed_out and res.exit_code == 124


def test_a_missing_workspace_is_an_error_not_a_silent_run(tmp_path):
    box = LocalWorkspace(str(tmp_path / "gone"))
    with pytest.raises(FileNotFoundError):
        _run(box.start())


def test_nothing_is_collected_from_the_host_backend(ws):
    """컨테이너 볼륨 전송과 달리 호스트 백엔드는 이미 호스트 클론을 고쳤다 — 되가져올 것이 없다."""
    _, main = ws
    assert LocalWorkspace(str(main)).collected_patches == {}


# ------------------------------------------------------------------ the suite vs the product ----

def test_the_suite_pins_cli_so_a_product_default_cannot_change_what_tests_exercise():
    """제품 기본값(sdk)과 스위트 기본값(cli)은 다르다. 기본값을 sdk 로 바꾸자 CLI 전송을 목으로
    막아 둔 티켓 실행 테스트들이 SDK 분기로 들어가 **pytest 안에서 실제 claude 프로세스를 띄우고
    모델을 불렀다**(스위트가 10분 넘게 멈춤). conftest 가 그걸 막는다 — 이 단언이 깨지면 다시 열린 것이다."""
    import os
    assert os.environ.get("FACTORY_EXECUTOR_MODE") == "cli"
    # ... while the product default, read with an EMPTY environment, is sdk
    assert sdk_phase.executor_mode({}) == "sdk"


def test_reaching_the_real_executor_from_a_test_fails_fast_by_name(tmp_path, monkeypatch):
    """conftest 의 가드: 가짜 run_task 없이 실제 실행기에 닿으면 멈추지 말고 즉시, 이름으로 실패한다."""
    monkeypatch.setenv("FACTORY_EXECUTOR_MODE", "sdk")
    import time
    started = time.monotonic()
    with pytest.raises(AssertionError, match="REAL SDK executor"):
        _run(sdk_phase.run_sdk_execute_phase(
            phase_name="execute_ticket", prompt="p", model=None, cwd=str(tmp_path),
            ticket_id=1, timeout_seconds=30,
        ))
    assert time.monotonic() - started < 2, "the guard must fire before any probe or model call"
