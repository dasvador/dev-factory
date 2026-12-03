"""
Ticket-execution 워크스페이스 의존성 선설치(prewarm).

**문제** (Ticket #375, 최근 건 #3909 / 원인 티켓 #3906): `base_ticket_execution.md`는
web 티켓에 "`npx tsc --noEmit`을 실행해 통과시켜라"를 MANDATORY로 못박지만, 격리
워크스페이스는 얕은 클론만 될 뿐 **`node_modules`가 설치되지 않는다** —
`isolated_git_service.create_isolated_workspace`도 `ticket_executor._process_ticket`도
`npm install`을 부르지 않는다(설치는 커밋·푸시 **이후** `post_commit_pipeline`에서만
일어난다). 그 결과 "MANDATORY"인 자기검증이 실행 불가능해 AI가 소스를 읽는 것으로
대체하고(`unit_test_writing_guide.md`/`web_dev_guide.md`가 이미 그 대체를 "정직하게
한계를 밝히라"고 문서화해 둔 상태였다), 공유 타입을 바꾼 티켓이 그 타입을 쓰는 **자신이
건드리지 않은 다른 파일**의 타입 에러를 못 보고 완료 처리된다. 같은 코드가 배포 직전
`npm run build`에서야 프로젝트 전체를 훑다가 처음 걸린다 — 자기검증과 배포 게이트가
"같은 검사"가 아니라 "실행 가능한 검사 vs 실행 불가능해 대체된 검사"였던 것.

**해법**: 자기검증이 실제로 돌 수 있도록, 티켓 실행 시작 전에 `node_modules`를 한 번
채워 넣는다. `npm run build`(웹팩/터보팩 풀 컴파일)까지 매 티켓에 얹지는 않는다 — 그건
비용이 다르고(`first_ticket_build_gate.py` 주석 참고), 이 게이트가 메우는 구멍은
"타입 체크가 아예 안 도는" 쪽이다. `npm run build`는 여전히 배포 게이트의 몫이다.

**범위**: web 프로젝트에 `package.json`이 있을 때만. Flutter(mobile)는 `pubspec.yaml`
기반이라 이 경로에 안 걸리고(`detect_project_type`), api(Python)는 이번 사고의 재현
경로가 아니라 제외 — 필요해지면 별도로 판단한다.

**실패해도 티켓을 막지 않는다**: 설치 실패/타임아웃은 로그만 남기고 조용히 넘어간다 —
이 게이트가 없던 이전과 정확히 같은 상태(자기검증 불가)로 돌아갈 뿐, 새로운 실패
경로를 만들지 않는다.

🔴 **설치는 모델의 도구가 실제로 도는 곳에서 한다** (`install_location`). `npm install` 은
저장소의 `package.json` 을 실행한다 — `postinstall` 은 이전 티켓들의 모델이 쓴 코드다. 도구가
격리된 모드에서 이 설치만 호스트로 돌면 격리를 한 단계 앞에서 건너뛰고(팩토리 env 전체로
실행), macOS 에서는 리눅스 컨테이너가 못 쓰는 darwin 바이너리를 깐다.

| 도구가 도는 곳 | 설치 |
|---|---|
| 호스트 (CLI 비격리, SDK 백엔드가 `local` 로 해석됨) | 호스트 — 도구와 같은 신뢰 수준이라 새 구멍이 아니다 |
| CLI 샌드박스 (`FACTORY_SANDBOX_MODE=docker`) | 리눅스 컨테이너 (`sdk_executor.deps`, CLI 샌드박스의 이미지·docker·user, 같은 절대경로) |
| SDK 컨테이너 | SDK phase 가 직전에 컨테이너에서 (`sdk_phase.prepare_workspace_deps`) — 여기선 안 함 |
| SDK 컨테이너 + `FACTORY_SDK_DEPS_PREP=off` | 하지 않는다 — 호스트로 내려가지 않는다 |

⚠️ **`_child_env`/`_resolve_cmd`를 새로 안 만들고 `post_commit_pipeline`에서 그대로
가져다 쓴다.** 그 모듈의 `_child_env`가 `TMPDIR`을 디스크로 돌리는 이유(호스트 `/tmp`가
tmpfs=RAM이라 무인 npm/jest 캐시가 스왑을 고갈시킨 실측 사고, PR #259)가 이 프로세스에도
그대로 적용된다 — 여기서 따로 만들면 "같은 목적의 장치가 둘로 갈라진다"(그 주석이 이미
경고한 바로 그 실수).
"""
import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Optional

from app.services.execution_logger import execution_logger

logger = logging.getLogger(__name__)

# post_commit_pipeline.INSTALL_TIMEOUT과 같은 값 — 배포 게이트의 설치 예산을 그대로
# 재사용한다(사고 근거가 있는 값을 임의로 새로 정하지 않는다).
INSTALL_TIMEOUT = 300  # 5 min

_PREWARM_PROJECT_TYPES = {"web"}

_EXECUTE_PHASE = "execute_ticket"


async def install_location(environ=None) -> tuple:
    """`(where, reason)` — where node_modules must be installed for this ticket:
    `host` | `container` (CLI sandbox) | `sdk-phase` (the SDK phase does it) | `none`.

    The rule: the same place the model's tools will run (see the module docstring)."""
    from app.services import sandbox_runner, sdk_phase

    e = os.environ if environ is None else environ
    if sdk_phase.executor_mode(e) == "sdk":
        try:
            backend, _ = await sdk_phase.resolve_backend(e)
        except Exception as exc:  # noqa: BLE001 — the phase itself will fail on this
            return "none", f"sdk backend unavailable ({exc})"
        if backend == "local":
            return "host", "sdk tools run on the host"
        if sdk_phase.deps_prep_enabled(e, backend=backend):
            return "sdk-phase", "sdk mode prepares node_modules in the sandbox container"
        return "none", "sdk tools are isolated and FACTORY_SDK_DEPS_PREP=off — no host install"
    if sandbox_runner.SandboxConfig.from_env(e).applies_to(_EXECUTE_PHASE):
        return "container", "CLI phase runs in the docker sandbox"
    return "host", "CLI phase runs on the host"


async def prepare_for_ticket(ticket_id: int, working_dir: str, project_type: Optional[str],
                             stack: Optional[str] = None) -> str:
    """The one entry point for ticket_executor: install node_modules where the tools run.
    Never raises; returns the location it chose. The TypeScript stacks (app/core/stacks.py) are
    Node apps like web — an API-only one is type api, so the stack decides, not the type."""
    from app.core.stacks import TS_STACKS
    if stack in TS_STACKS:
        project_type = "web"        # the prewarm's gate is "a Node app with a package.json"
    try:
        where, reason = await install_location()
    except Exception as e:  # noqa: BLE001
        logger.warning("[DependencyPrewarm] ticket=%s location undecidable: %s", ticket_id, e)
        return "none"
    if where == "host":
        await prewarm_dependencies(ticket_id, working_dir, project_type)
    elif where == "container":
        await _prewarm_in_container(ticket_id, working_dir, project_type)
    else:
        await execution_logger.log_ticket_info(
            ticket_id, f"Dependency prewarm on the host skipped: {reason}", {"location": where})
    return where


def cli_sandbox_deps_config(environ=None):
    """The install container for a CLI-sandboxed ticket, built from the CLI SANDBOX's own
    settings (`FACTORY_SANDBOX_IMAGE` / `_DOCKER` / `_USER` / `_MEMORY` / `_CPUS`) — not the SDK
    executor's `FACTORY_SDK_SANDBOX_*`, which `DepsConfig.from_env` reads. Otherwise the install
    runs in a different image than the phase, or with a docker path the operator never set
    (measured: `docker: not found` on a Mac whose docker is only at FACTORY_SANDBOX_DOCKER).
    Network / proxy / npm cache stay the deps settings (`FACTORY_SDK_DEPS_*`)."""
    from dataclasses import replace

    from app.services import ci_sandbox
    from app.services.sandbox_runner import SandboxConfig
    from sdk_executor.deps import DepsConfig

    sb = SandboxConfig.from_env(environ)
    return replace(
        DepsConfig.from_env(environ),
        image=sb.image, docker_cmd=sb.docker_cmd, memory=sb.memory, cpus=sb.cpus,
        # Linux bind mounts keep numeric ownership: install as the factory's uid unless the
        # operator pinned one (same rule as ci_sandbox.default_user)
        user=ci_sandbox.default_user(sb),
    )


async def _prewarm_in_container(ticket_id: int, working_dir: str, project_type: Optional[str]) -> bool:
    """CLI sandbox: install in the same Linux image the phase runs in, at the same absolute
    path, on the deps network — never on the host. Best-effort like the host prewarm."""
    if (project_type or "").lower() not in _PREWARM_PROJECT_TYPES:
        return False
    if not (Path(working_dir) / "package.json").exists():
        return False
    from app.services.sandbox_runner import mount_root_for
    from sdk_executor.deps import prepare_node_modules

    await execution_logger.log_ticket_info(
        ticket_id, "Prewarming node_modules in the sandbox image (CLI phase runs in docker)",
        {"working_dir": working_dir})
    try:
        result = await prepare_node_modules(working_dir, mount_root=mount_root_for(working_dir),
                                            config=cli_sandbox_deps_config())
    except Exception as e:  # noqa: BLE001
        logger.warning("[DependencyPrewarm] ticket=%s container install failed: %s", ticket_id, e)
        return False
    if result.ok:
        await execution_logger.log_ticket_info(
            ticket_id, f"Dependency prewarm (container) {result.status}: {result.reason} ({result.seconds:.1f}s)", {})
        return True
    await execution_logger.log_ticket_warning(
        ticket_id,
        f"Dependency prewarm (container) {result.status}: {result.reason} — self-verification will run "
        "without node_modules (unchanged from before this gate)",
        {"stderr_tail": result.stderr_tail})
    return False


async def prewarm_dependencies(ticket_id: int, working_dir: str, project_type: Optional[str]) -> bool:
    """web 프로젝트에 `package.json`이 있으면 `npm install`을 한 번 돌려 `node_modules`를
    채운다. 성공/실패와 무관하게 예외를 올리지 않는다 — 호출부는 결과를 무시해도 된다.

    Returns:
        설치가 실제로 성공했으면 True, 그 외(대상 아님/실패/타임아웃)는 False.
    """
    if (project_type or "").lower() not in _PREWARM_PROJECT_TYPES:
        return False

    package_json = Path(working_dir) / "package.json"
    if not package_json.exists():
        return False

    # 함수 안에서 늦게 import 한다: post_commit_pipeline 모듈 최상단이 `ticket_executor`를
    # 가져오고 ticket_executor는 이 모듈을 최상단에서 가져오므로, 모듈 레벨 import는
    # 순환 임포트로 죽는다(둘 다 완전히 로드된 뒤 호출되는 이 함수 안에서는 문제없다).
    from app.services.post_commit_pipeline import _child_env, _resolve_cmd

    install_cmd = _resolve_cmd(["npm", "install", "--no-audit", "--no-fund", "--prefer-offline"])

    await execution_logger.log_ticket_info(
        ticket_id,
        f"Prewarming node_modules for self-verification: {' '.join(install_cmd)}",
        {"working_dir": working_dir},
    )

    started = time.monotonic()
    try:
        process = await asyncio.create_subprocess_exec(
            *install_cmd,
            cwd=working_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_child_env(),
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=INSTALL_TIMEOUT)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            await execution_logger.log_ticket_warning(
                ticket_id,
                f"Dependency prewarm timed out after {INSTALL_TIMEOUT}s — self-verification will run without node_modules (unchanged from before this gate)",
                {},
            )
            return False

        elapsed = time.monotonic() - started
        if process.returncode == 0:
            await execution_logger.log_ticket_info(
                ticket_id,
                f"Dependency prewarm succeeded in {elapsed:.1f}s — npx tsc --noEmit can now actually run",
                {},
            )
            return True

        await execution_logger.log_ticket_warning(
            ticket_id,
            f"Dependency prewarm failed (exit {process.returncode}) after {elapsed:.1f}s — "
            "self-verification will run without node_modules (unchanged from before this gate)",
            {"stderr_tail": (stderr or b"").decode("utf-8", errors="replace")[-2000:]},
        )
        return False
    except Exception as e:  # noqa: BLE001
        # 이 게이트는 최선-노력이다 — 어떤 실패로도 티켓 실행을 막지 않는다.
        logger.warning("[DependencyPrewarm] ticket=%s failed: %s", ticket_id, e)
        return False
