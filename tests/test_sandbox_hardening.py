"""샌드박스 하드닝 — 읽기 전용 루트 + tmpfs, 그리고 gVisor 훅.

컨테이너는 이미 네트워크가 없고(`--network none`), 능력이 없고(`--cap-drop ALL`), 권한 상승이 막혀
있고, 비루트로 돌고, 마운트가 하나다. 남아 있던 쓰기 가능 표면이 **이미지 자신**이었다 — 모델이
`/usr/local/lib` 나 `/etc` 에 무엇이든 쓸 수 있었고, 그건 다음 도구 호출까지 살아 있다.

그래서 루트를 읽기 전용으로 만들고, 도구 체인이 워크스페이스 밖에 써야 하는 곳(`/tmp`, `$HOME`)만
**컨테이너와 함께 사라지는 tmpfs** 로 준다. 이 두 개가 함께 가야 한다 — 읽기 전용만 걸면 `npm ci` 와
jest 가 깨진다(실측: `/home/node/.npm/_logs` 쓰기 실패).

남은 공유 자원은 커널이고, 그건 `FACTORY_SDK_SANDBOX_RUNTIME=runsc`(gVisor)로 넘긴다. 이 파일에서
**유일하게 로컬 실증이 없는 부분**이며(macOS Docker Desktop 에 runsc 런타임이 없다) 그래서 argv
수준으로만 고정한다.
"""
import pytest

from sdk_executor.container import ContainerConfig, build_create_args
from sdk_executor.deps import DepsConfig, build_install_args


def _flag_values(args, flag):
    return [args[i + 1] for i, a in enumerate(args) if a == flag]


# ------------------------------------------------------------------ defaults ----

def test_a_read_only_root_is_the_default():
    """하드닝은 기본값이어야 의미가 있다 — 끄는 쪽이 명시적이다."""
    cfg = ContainerConfig.from_env({})
    assert cfg.read_only is True
    assert cfg.tmpfs == ("/tmp", "/home/node")
    assert cfg.runtime == ""


def test_the_kill_switch_restores_a_writable_image():
    for value in ("off", "0", "false", "no"):
        cfg = ContainerConfig.from_env({"FACTORY_SDK_SANDBOX_READONLY": value})
        assert cfg.read_only is False
        args = build_create_args(cfg, "c", "/w")
        assert "--read-only" not in args
        assert "--tmpfs" not in args, "tmpfs only exists to make the read-only root usable"


def test_the_writable_paths_are_configurable():
    cfg = ContainerConfig.from_env({"FACTORY_SDK_SANDBOX_TMPFS": "/tmp, /var/cache ,",
                                    "FACTORY_SDK_SANDBOX_TMPFS_SIZE": "128m"})
    assert cfg.tmpfs == ("/tmp", "/var/cache")
    args = build_create_args(cfg, "c", "/w")
    assert _flag_values(args, "--tmpfs") == ["/tmp:rw,size=128m,mode=1777",
                                             "/var/cache:rw,size=128m,mode=1777"]


# ------------------------------------------------------------------ the task container ----

def test_the_task_container_gets_a_read_only_root_and_ephemeral_writables():
    args = build_create_args(ContainerConfig(), "c1", "/host/t/main", "/host/t")
    assert "--read-only" in args
    tmpfs = _flag_values(args, "--tmpfs")
    assert any(t.startswith("/tmp:") for t in tmpfs)
    assert any(t.startswith("/home/node:") for t in tmpfs)
    for t in tmpfs:
        assert "rw" in t and "size=" in t


def test_hardening_does_not_replace_the_older_guarantees():
    """추가이지 교체가 아니다 — 네트워크·능력·비루트·마운트 하나가 그대로 있어야 한다."""
    args = build_create_args(ContainerConfig(), "c1", "/host/t/main", "/host/t")
    assert args[args.index("--network") + 1] == "none"
    assert args[args.index("--cap-drop") + 1] == "ALL"
    assert "no-new-privileges" in args
    assert _flag_values(args, "-v") == ["/host/t:/host/t"]


def test_the_gvisor_hook_is_off_unless_asked():
    assert "--runtime" not in build_create_args(ContainerConfig(), "c", "/w")


def test_the_gvisor_hook_hands_the_container_to_another_runtime():
    cfg = ContainerConfig.from_env({"FACTORY_SDK_SANDBOX_RUNTIME": "runsc"})
    args = build_create_args(cfg, "c", "/w")
    assert args[args.index("--runtime") + 1] == "runsc"
    # flags must come before the image, or docker parses them as the container's argv
    assert args.index("--runtime") < args.index(cfg.image)


# ------------------------------------------------------------------ the deps container ----

def test_the_deps_container_is_hardened_too_but_keeps_its_network():
    """의존성 설치는 네트워크가 필요하다 — 읽기 전용 루트는 그것과 무관하게 걸 수 있다."""
    cfg = DepsConfig.from_env({})
    assert cfg.read_only is True and cfg.network == "bridge"
    args = build_install_args(cfg, "/host/t/main", "/host/t", ["npm", "ci"])
    assert "--read-only" in args
    assert args[args.index("--network") + 1] == "bridge"


def test_the_deps_container_keeps_the_cache_volume_and_workspace_writable():
    """마운트는 읽기 전용 루트와 별개다 — node_modules 와 npm 캐시는 계속 쓰여야 한다."""
    cfg = DepsConfig()
    args = build_install_args(cfg, "/host/t/main", "/host/t", ["npm", "ci"])
    mounts = _flag_values(args, "-v")
    assert "/host/t:/host/t" in mounts
    assert any(m.startswith(f"{cfg.cache_volume}:") for m in mounts)
    tmpfs = _flag_values(args, "--tmpfs")
    assert any(t.startswith("/home/node:") for t in tmpfs), "npm writes logs under $HOME"


def test_the_deps_container_shares_the_runtime_hook():
    cfg = DepsConfig.from_env({"FACTORY_SDK_SANDBOX_RUNTIME": "runsc"})
    args = build_install_args(cfg, "/w", None, ["npm", "ci"])
    assert args[args.index("--runtime") + 1] == "runsc"


def test_both_containers_read_the_same_switches():
    """한쪽만 하드닝되면 약한 쪽이 실효 수준이 된다."""
    env = {"FACTORY_SDK_SANDBOX_READONLY": "off", "FACTORY_SDK_SANDBOX_RUNTIME": "runsc",
           "FACTORY_SDK_SANDBOX_TMPFS_SIZE": "64m"}
    task, deps = ContainerConfig.from_env(env), DepsConfig.from_env(env)
    assert task.read_only == deps.read_only is False
    assert task.runtime == deps.runtime == "runsc"
    assert task.tmpfs_size == deps.tmpfs_size == "64m"


# ------------------------------------------------------------------ what is NOT covered ----

def test_the_cli_sandbox_path_is_deliberately_untouched():
    """1단계 CLI 격리(`sandbox_runner`)는 컨테이너 안에서 Claude CLI 가 `$HOME/.claude` 에 세션 상태를
    쓴다. 거기에 읽기 전용 루트를 거는 것은 tmpfs 홈과 함께 별도 실증이 필요하고, 그 경로는 기본
    off 인 1단계다. 그래서 **argv 에는** 아직 없어야 한다(문서에는 이유가 적혀 있다)."""
    from app.services import sandbox_runner

    cfg = sandbox_runner.SandboxConfig.from_env({"FACTORY_SANDBOX_MODE": "docker"})
    spec = sandbox_runner.wrap_phase(command=["claude"], cwd="/tmp/ticket_1", env={},
                                     phase_name="execute_ticket", ticket_id=1, config=cfg)
    assert "--read-only" not in spec.command
    assert "--tmpfs" not in spec.command
