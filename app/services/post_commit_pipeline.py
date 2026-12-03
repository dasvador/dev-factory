"""
Post-Commit Pipeline Service

Runs sequential post-commit steps after a ticket's code is committed and pushed:
1. Unit Test - Run actual test suite
2. Build - Verify code compiles/builds
3. Code Review - AI-powered code review
4. Deploy Request - Queue deployment
"""

import asyncio
import json
import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from sqlalchemy.ext.asyncio import AsyncSession


def deferral_message(pending_ids: List[int]) -> str:
    """배포 유예 로그 문구 — **어떤 티켓 때문인지 이름을 남긴다.**

    개수만 남기면(`1 ticket(s) remaining`) 그 유예가 정당했는지 사후에 규명할 수 없다.
    2026-08-26 의 오유예를 짚는 데 필요했던 것이 정확히 이 id 였다.
    """
    named = ", ".join(f"#{tid}" for tid in pending_ids)
    return f"Deploy deferred: {len(pending_ids)} ticket(s) remaining ({named})"


def _resolve_cmd(cmd_list: list) -> list:
    """Resolve command for Windows compatibility (.cmd/.bat files)."""
    if not cmd_list:
        return cmd_list
    exe = shutil.which(cmd_list[0])
    if exe:
        return [exe] + cmd_list[1:]
    return cmd_list


def _child_env(extra: Optional[dict] = None) -> dict:
    """파이프라인이 띄우는 모든 자식 프로세스의 환경. `TMPDIR` 을 디스크로 돌린다.

    🔴 **`/tmp` 는 이 호스트에서 tmpfs = RAM 이다.** 유닛 테스트의 jest 가 거기에
    실행마다 새 캐시를 만들고(클론 경로 `ticket_{id}` 가 매번 달라 해시가 바뀐다)
    아무도 치우지 않아, 재부팅 전까지 하루 약 800MB 씩 단조 증가한다. 실측
    (2026-08-31, uptime 7일): `/tmp` **99%** · `jest_rs` 5.6G/557개 · **스왑 여유 44Mi**.
    낡은 캐시를 지우자 `/tmp` 32% · **스왑 여유 4.0Gi** 로 돌아왔다 — tmpfs 가 스왑을
    채우고 있었다는 인과가 직접 측정됐고, 그건 2026-08-24 호스트 먹통 때 규명되지
    않았던 「무엇이 스왑을 채웠나」의 답이다. 자세한 근거는 `workspace_paths` 참조.

    ⚠️ **jest 뿐 아니라 install·build·E2E 도 함께 돌린다.** `--cacheDirectory` 같은
    러너별 플래그로 하지 않는 이유가 그것이다 — 그건 jest 전용이라 `pytest`·
    `flutter test`·`npm ci` 를 못 덮고, 같은 목적의 장치가 둘로 갈라진다.

    ⚠️ **이미 `TMPDIR` 이 설정돼 있으면 건드리지 않는다.** 고치려는 것은 「아무도 안
    정한 기본값이 RAM 이다」이지, 운영자가 일부러 정한 값이 아니다.
    """
    base = os.environ
    if _CI_FRAMEWORK.get() == "flutter":
        # host Flutter CI (flutter_host_ci.py): the allowlist + the toolchain's own variables
        from app.services import flutter_host_ci
        from app.services.local_deploy_service import host_env_allowlisted
        base = host_env_allowlisted(os.environ)
        base["CI"] = "1"
        caches = _CI_FLUTTER_CACHES.get()
        if caches:
            base.update(flutter_host_ci.step_env(caches))
    elif _HOST_ENV_MINIMAL.get():
        # the SAME allowlist as the host deploy (proxy / CA bundle / locale included, secrets out):
        # a narrower one made pip fail behind a proxy and blamed the code (review)
        from app.services.local_deploy_service import host_env_allowlisted
        base = host_env_allowlisted(os.environ)
        base["CI"] = "1"
    env = {**base, **(extra or {})}
    # install / test / E2E run model-written code (postinstall, tests) when CI is on the host —
    # the Langfuse secret key reads every trace of the project (llm_trace.strip_trace_env)
    from app.services.llm_trace import strip_trace_env

    strip_trace_env(env)
    if not env.get("TMPDIR"):
        from app.core import workspace_paths

        # 만들지 못하면 None 이 오고, 그때는 손대지 않는다 — 없는 경로를 `TMPDIR` 로
        # 주면 npm 이 죽는다. 이건 디스크 위생이지 파이프라인의 정확성이 아니다.
        tmp = workspace_paths.subprocess_tmp_dir()
        if tmp:
            env["TMPDIR"] = tmp
    return env


async def _communicate(cmd: list, cwd: str, timeout: float, extra_env: Optional[dict] = None) -> tuple:
    """`(returncode, stdout, stderr)` of a HOST step, run in its own session and recorded
    (host_ci_steps.py). However it ends — finished, timed out, cancelled — its process group is
    killed and so is anything still using the run's Gradle home: `process.kill()` alone left the
    step's children (Gradle / Kotlin JVMs under `flutter build`, jest workers) running."""
    from app.services import host_ci_steps

    process = await asyncio.create_subprocess_exec(
        *cmd, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env=_child_env(extra_env), start_new_session=os.name == "posix")
    posix = os.name == "posix" and isinstance(getattr(process, "pid", None), int)
    caches = _CI_FLUTTER_CACHES.get() if _CI_FRAMEWORK.get() == "flutter" else None
    gradle_home = str(caches["gradle"]) if caches else None
    record = host_ci_steps.register(process.pid, cwd, gradle_home) if posix else None
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        return process.returncode, stdout, stderr
    except BaseException:
        if not posix and process.returncode is None:
            process.kill()
        raise
    finally:
        if posix:
            # off the event loop: the Gradle-home check runs `ps` (review)
            await asyncio.shield(asyncio.to_thread(host_ci_steps.end_step, process.pid, gradle_home))
        host_ci_steps.unregister(record)

from app.models.ticket import Ticket, TicketCategory, TicketStatus
from app.services.project_type_utils import get_project_framework
import contextlib
import contextvars

from app.services import ci_sandbox

# Where THIS pipeline run executes its steps: ("container"|"local", reason). Set once per run
# in `run()`; read by `_run_step` / `_install_dependencies`. A ContextVar because the
# pipeline is a shared singleton and the CI worker runs pipelines concurrently.
_CI_BACKEND: contextvars.ContextVar = contextvars.ContextVar("ci_backend", default=("local", "default"))
# which framework's container image / caches the steps of this run use (ci_sandbox.config_for)
_CI_FRAMEWORK: contextvars.ContextVar = contextvars.ContextVar("ci_framework", default=None)
# the project this run is for — Flutter's per-project cache lock (flutter_host_ci.flutter_cache_lock)
_CI_PROJECT: contextvars.ContextVar = contextvars.ContextVar("ci_project", default=None)
# the pub / Gradle cache dirs this Flutter run's host steps use (flutter_host_ci.cache_dirs, or
# throw-away ones when the project's lock is taken) — set by `_claim_flutter_cache`
_CI_FLUTTER_CACHES: contextvars.ContextVar = contextvars.ContextVar("ci_flutter_caches", default=None)
# locks a pipeline run holds until it ends (Flutter's project cache lock) — PostCommitPipeline.run
_CI_RUN_STACK: contextvars.ContextVar = contextvars.ContextVar("ci_run_stack", default=None)
# py_app on the HOST (no docker / no factory-ci-python image, FACTORY_CI_BACKEND=auto): its
# children get an allowlisted environment, not the factory's — a conftest.py read
# GOOGLE_CLIENT_SECRET / SESSION_SECRET / MYSQL_PASSWORD from os.environ (review, reproduced)
_HOST_ENV_MINIMAL: contextvars.ContextVar = contextvars.ContextVar("host_env_minimal", default=False)


def _py_install_cmd(in_container: bool = False) -> list:
    """The project venv: the image's `python3` in the CI container (factory-ci-python), the factory's
    BASE interpreter on the host — never the factory venv's python (stacks.base_python)."""
    from app.core.stacks import base_python
    python = "python3" if in_container else base_python()
    # .venv/tmp = TMPDIR in the container (ci_sandbox.framework_env): pip unpacks there, on disk,
    # not in the 512m /tmp tmpfs (review: a large wheel set hit ENOSPC)
    return ["bash", "-c", f'"{python}" -m venv .venv && mkdir -p .venv/tmp && .venv/bin/pip install -q -r requirements.txt '
                          '$( [ -f requirements-dev.txt ] && echo -r requirements-dev.txt )']
from app.services import test_baseline
from app.services.execution_logger import execution_logger
from app.services.file_storage_service import FileStorageService
from app.services.cd_client_service import CDClient

logger = logging.getLogger(__name__)

# Strong references to fire-and-forget post-deploy warm-up tasks so the event
# loop does not garbage-collect them mid-flight.
_WARMUP_TASKS: set = set()

# admin 스키마 변경 감지용 베이스라인 스냅샷 디렉토리 (data/ 전체가 gitignore됨). 테스트에서 monkeypatch.
_SCHEMA_SNAPSHOT_DIR = os.path.join("data", "schema_snapshots")

# Timeouts (seconds)
INSTALL_TIMEOUT = 300  # 5 min
TEST_TIMEOUT_DEFAULT = 300  # 5 min
TEST_TIMEOUT_FLUTTER = 600  # 10 min
BUILD_TIMEOUT_DEFAULT = 300  # 5 min
BUILD_TIMEOUT_FLUTTER = 900  # 15 min
CODE_REVIEW_TIMEOUT = 600  # 10 min
BATCH_E2E_TIMEOUT = 360  # 6 min — destructive-batch e2e (seed→run→assert→cleanup)

# Per-project failing-suite baseline (gitignored). A module constant rather than an
# inline path so tests can point it at a tmp dir instead of ratcheting the real one.
TEST_BASELINE_DIR = Path(__file__).resolve().parents[2] / "data" / "test_baselines"

# The commit each project's baseline was last taken on lives NEXT TO the baseline, as
# `p{id}.measured.json` in the same directory — the anchor `find_foreign_commits` needs to
# answer "what landed since the last measurement" by observation instead of by inference.
#
# ⚠️ **A separate file, not a new key in the baseline JSON.** That file is read as a bare
# list (`json.loads(...)` → `list`), and a project whose baseline predates this change
# would start returning a dict; the reader would then treat every suite as new and file a
# whole-backlog bug ticket.
# ⚠️ **And it is resolved from `TEST_BASELINE_DIR` at call time, not aliased into its own
# module constant.** An alias is bound at import, so the tests that point the baseline at a
# tmp dir would keep writing this file into the real `data/test_baselines/` — a test
# ratcheting production state, which is the exact thing that constant exists to prevent.

# jest defaults to `cpu_count - 1` workers, each a full Node process holding the
# module graph of the suite it runs. On the factory host (4 vCPU / 16 GiB, **swap 0**)
# that is 3 workers for ONE project — and the CI worker can have several pipelines in
# flight at once, so the real ceiling was `3 x concurrent pipelines`. Measured the hard
# way on 2026-07-28: a single manual `npm test` over minnanocare-jp (6,419 tests) next
# to a running ticket drove the box into a state where systemd and sshd stopped
# answering (`pam_systemd: Failed to get user record: Connection timed out`,
# `sshd: kex_exchange_identification: Connection closed`) and it had to be rebooted.
# With no swap there is no soft-degradation window: memory pressure goes straight to
# a wedged host, and the OOM killer never even got to pick a victim.
#
# 2 is deliberate: it keeps some parallelism (a full run stays well inside
# TEST_TIMEOUT_DEFAULT — 88s measured on the largest suite) while capping the resident
# set at roughly two thirds of the previous peak. Paired with the CI worker's pipeline
# semaphore (ci_worker_service.PIPELINE_CONCURRENCY); either one alone still permits
# the bad case.
JEST_MAX_WORKERS = ["--maxWorkers=2"]

# Command definitions per framework
FRAMEWORK_COMMANDS = {
    "flutter": {
        "clean": ["flutter", "clean"],
        "install": ["flutter", "pub", "get"],
        "pre_test": ["flutter", "gen-l10n"],
        "analyze": ["flutter", "analyze", "--no-fatal-warnings", "--no-fatal-infos"],
        "test": ["flutter", "test"],
        "build": ["flutter", "build", "apk", "--release"],
        "test_timeout": TEST_TIMEOUT_FLUTTER,
        "build_timeout": BUILD_TIMEOUT_FLUTTER,
    },
    "react_native": {
        "install": ["npm", "install"],
        "test": ["npx", "jest", "--forceExit", *JEST_MAX_WORKERS],
        "build": None,
        "test_timeout": TEST_TIMEOUT_DEFAULT,
        "build_timeout": None,
    },
    "react": {
        "install": ["npm", "install"],
        "test": ["npm", "test", "--", "--forceExit", *JEST_MAX_WORKERS],
        "build": ["npm", "run", "build"],
        "test_timeout": TEST_TIMEOUT_DEFAULT,
        "build_timeout": BUILD_TIMEOUT_DEFAULT,
    },
    # TypeScript SPA + API / API only (app/core/stacks.py): npm workspaces at the root — `npm test`
    # runs each workspace's vitest, `npm run build` is api `tsc` + web `tsc --noEmit && vite build`.
    # A build step on purpose: `node_api` has none, so TypeScript errors only showed at start.
    "ts_app": {
        "install": ["npm", "install"],
        "test": ["npm", "test"],
        "build": ["npm", "run", "build"],
        "test_timeout": TEST_TIMEOUT_DEFAULT,
        "build_timeout": BUILD_TIMEOUT_DEFAULT,
    },
    # Python API stack (py_api, dasvador/project-default-py): the project's OWN virtualenv in the
    # clone — a bare `pip install` on the host lands in whatever python is first on PATH, which on
    # a factory host is the factory's own venv. CI runs in factory-ci-python (ci_sandbox.config_for);
    # deploy stays on the host (docs/architecture/project-stacks.md). "Build" = byte-compile,
    # the closest thing to a compile error check.
    "py_app": {
        # filled in by _py_install_cmd() (the base interpreter is resolved at run time)
        "install": None,
        "test": [".venv/bin/python", "-m", "pytest", "-q", "--tb=short"],
        "build": [".venv/bin/python", "-m", "compileall", "-q", "app"],
        "test_timeout": TEST_TIMEOUT_DEFAULT,
        "build_timeout": BUILD_TIMEOUT_DEFAULT,
    },
    "python_api": {
        "install": ["pip", "install", "-r", "requirements.txt"],
        "test": ["pytest", "-q", "--tb=short"],
        "build": None,
        "test_timeout": TEST_TIMEOUT_DEFAULT,
        "build_timeout": None,
    },
    "node_api": {
        "install": ["npm", "install"],
        "test": ["npm", "test", "--", "--forceExit", *JEST_MAX_WORKERS],
        "build": None,
        "test_timeout": TEST_TIMEOUT_DEFAULT,
        "build_timeout": None,
    },
}


@dataclass
class StepResult:
    success: bool
    output: str = ""
    skipped: bool = False
    app_uuid: Optional[str] = None  # Coolify app uuid from a deploy step (for warm-up)
    # The CI sandbox could not run the step (docker/image trouble): the code was never
    # judged, so this must not become a bug ticket against the project.
    infra_error: bool = False
    # stdout + stderr as the runner wrote them. `output` on failure is stderr + only the keyword
    # lines of stdout (for the bug ticket); a parser that needs stdout's structure — vitest's
    # workspace headers, RUN line and file list carry no keyword — reads this instead.
    raw_output: Optional[str] = None


@dataclass
class PipelineResult:
    test_result: Optional[StepResult] = None
    build_result: Optional[StepResult] = None
    review_result: Optional[StepResult] = None
    deploy_result: Optional[StepResult] = None
    hygiene_result: Optional[StepResult] = None
    rule_review_result: Optional[StepResult] = None
    acceptance_result: Optional[StepResult] = None
    batch_e2e_result: Optional[StepResult] = None
    apk_path: Optional[str] = None
    bug_tickets_created: List[int] = field(default_factory=list)

    @property
    def summary(self) -> str:
        lines = ["[Post-Commit Pipeline Results]", ""]
        for label, result in [
            ("Unit Test", self.test_result),
            ("Build", self.build_result),
            ("Batch E2E", self.batch_e2e_result),
            ("Code Review", self.review_result),
            ("Deploy Request", self.deploy_result),
        ]:
            if result is None:
                lines.append(f"- {label}: N/A")
            elif result.skipped:
                lines.append(f"- {label}: SKIP")
            elif result.success:
                lines.append(f"- {label}: PASS")
            else:
                lines.append(f"- {label}: FAIL")

        # Report-only steps (never PASS/FAIL-gate): one line each, like a finding.
        if self.rule_review_result and not self.rule_review_result.skipped:
            first = (self.rule_review_result.output or "").splitlines()
            lines.append(f"- {first[0]}" if first else "- Rule Review: (no output)")
        if self.acceptance_result and not self.acceptance_result.skipped:
            lines.append(f"- {self.acceptance_result.output}")

        # Code Hygiene is report-only (never PASS/FAIL-gates): show its one-line finding.
        if self.hygiene_result and not self.hygiene_result.skipped:
            first_line = (self.hygiene_result.output or "").splitlines()
            lines.append(f"- {first_line[0]}" if first_line else "- Code Hygiene: (no output)")

        if self.bug_tickets_created:
            ids = ", ".join(f"#{tid}" for tid in self.bug_tickets_created)
            lines.append(f"\nAuto-created bug tickets: {ids}")

        return "\n".join(lines)


def stage_plan(project_type: str, framework: str) -> dict:
    """Which project-specific steps run (app/core/stacks.py). Kept out of `run()` so the choice
    is testable without driving the whole pipeline (review: the inline branches could be reverted
    with every test green).

    - `schema_check` — db.ts must have ensureSchema: web (Next.js) and the TypeScript stacks
      (`ts_app`, which includes the API-only one of type api).
    - `batch_e2e_type` — the jest e2e gate only knows Next.js; anything else is passed through as
      a non-web type so the gate skips.
    - `hygiene` — knip & co. are set up for Next.js only.
    """
    ts = framework == "ts_app"
    return {
        "schema_check": project_type == "web" or ts or framework == "py_app",
        "batch_e2e_type": "ts_app" if ts else project_type,
        "hygiene": project_type == "web" and not ts,
    }


class PostCommitPipeline:

    def _detect_framework(self, working_dir: str, project_type: str, stack: Optional[str] = None) -> str:
        """Detect framework from project files (the stack first — app/core/stacks.py)."""
        from app.core.stacks import PY_API, TS_STACKS
        if stack in TS_STACKS:
            return "ts_app"
        if stack == PY_API:
            return "py_app"
        if project_type == "api":
            path = Path(working_dir)
            if (path / "requirements.txt").exists() or (path / "pyproject.toml").exists():
                return "python_api"
            if (path / "package.json").exists():
                return "node_api"
            return "python_api"  # default for api

        if project_type == "mobile":
            return "flutter"  # mobile projects are always Flutter

        framework = get_project_framework(working_dir)
        if framework == "unknown":
            return "react"  # default for web
        return framework

    async def _pending_ticket_ids(self, project_id: int, exclude_ticket_id: int) -> List[int]:
        """이 프로젝트에서 아직 끝나지 않은 티켓 id — **반드시 새 세션으로 읽는다.**

        ⚠️ 호출부(`run`)가 받은 `db` 로 읽으면 안 된다. 그 세션의 트랜잭션은 **`run()` 이
        시작되기도 전에** 열린다 — `ci_worker_service.py` 가 세션을 열고 ticket/project 를
        재조회한 다음(`select(Ticket)` / `select(Project)`) `run()` 을 부르기 때문이다.
        MySQL 기본 격리수준 REPEATABLE READ 에서는 그 첫 읽기에서 뜬 **일관 스냅샷**이
        커밋/롤백 전까지 유지되는데, `run()` 안에는 커밋이 없다. 그 사이에 설치·유닛테스트·
        코드리뷰·빌드·위생검사가 통째로 돌기 때문에, 배포 게이트는 「지금 대기 중인가」가
        아니라 **「몇 분 전에 대기 중이었나」** 에 답하고 있었다.

        실측(보유 로그, 배포 유예 21건): 파이프라인 시작 → 배포 판정까지 **중앙 235초 ·
        p90 279초 · 최대 384초**. 스냅샷은 그보다 **더 앞**(호출부의 재조회)에서 뜨므로
        이 값은 staleness 창의 **하한**이다. 그 창 안에서 끝난 티켓은 스냅샷에 계속 살아 있다.

        실제 사고(2026-08-26, project 71): 긴급 수정 #3647 이 14:14:50 에 COMPLETED 되고
        파이프라인이 14:14:53 에 시작, 그 시점 스냅샷에 #3648 이 PROCESSING 으로 잡혔다.
        #3648 을 **14:16:20 에 취소**했는데도 14:16:45 의 게이트는 여전히 `1 ticket(s)
        remaining` 으로 읽고 배포를 건너뛰었다. 커밋은 main 에 있는데 dev 에는 안 올라간
        상태가 되어, 사람이 `/api/deploy/trigger` 를 손으로 눌러야 했다.

        ⚠️ **유예는 재평가되지 않는다** — 이 함수가 고치는 것은 「없는데 있다고 읽는 것」뿐이다.
        진짜로 대기 중이던 티켓이 **파이프라인 없이 끝나면**(취소·비-시도 실패) 그 유예를
        풀어줄 주체가 없어 HEAD 가 미배포로 남는다. 보통은 다음 티켓의 파이프라인이 누적분을
        같이 배포해 덮이지만, 그 다음 티켓이 오지 않으면 조용히 남는다. 남은 구멍이다.
        """
        from app.models.database import async_session_maker
        from sqlalchemy import select as sa_select

        async with async_session_maker() as fresh_db:
            rows = await fresh_db.execute(
                sa_select(Ticket.id)
                .where(
                    Ticket.project_id == project_id,
                    Ticket.id != exclude_ticket_id,
                    Ticket.status.in_([TicketStatus.REGISTERED, TicketStatus.PROCESSING]),
                )
                .order_by(Ticket.id)
            )
            return [int(tid) for tid in rows.scalars().all()]

    async def run(
        self,
        ticket: Ticket,
        project,
        working_dir: str,
        commit_hash: str,
        commit_url: Optional[str],
        db: AsyncSession,
    ) -> PipelineResult:
        """`_run`, with the locks it takes released when it ends, however it ends."""
        async with contextlib.AsyncExitStack() as stack:
            token = _CI_RUN_STACK.set(stack)
            try:
                return await self._run(ticket, project, working_dir, commit_hash, commit_url, db)
            finally:
                _CI_RUN_STACK.reset(token)

    async def _flutter_backend(self, ticket_id: int) -> tuple:
        """Flutter always runs on the macOS host (flutter_host_ci.py). A missing toolchain is the
        host's problem: "unavailable" — no step runs, no bug ticket. Ready → claim the caches."""
        from app.services import flutter_host_ci

        ready, why = flutter_host_ci.toolchain()
        if not ready:
            return ("unavailable", why)
        await self._claim_flutter_cache(ticket_id)
        return ("local", why)

    async def _claim_flutter_cache(self, ticket_id: int) -> bool:
        """The project's cache dirs only while this run holds their lock until it ends
        (flutter_host_ci.flutter_cache_lock, released by `run`'s exit stack). Not held → this
        whole run uses throw-away caches, removed when it ends."""
        from app.services import flutter_host_ci

        project_id, stack = _CI_PROJECT.get(), _CI_RUN_STACK.get()
        held = (project_id is not None and bool(stack)
                and await stack.enter_async_context(flutter_host_ci.flutter_cache_lock(project_id)))
        if held:
            _CI_FLUTTER_CACHES.set(flutter_host_ci.cache_dirs(project_id))
            return True
        cold = flutter_host_ci.cold_cache_dirs()
        _CI_FLUTTER_CACHES.set(cold)
        if stack:
            # off the event loop: a cache is GBs (2.4 GB measured)
            stack.push_async_callback(asyncio.to_thread, shutil.rmtree, cold["pub"].parent, True)
        await execution_logger.log_ticket_info(
            ticket_id, "Flutter cache in use by another run of this project — cold caches for this run", {})
        return False

    async def _run(
        self,
        ticket: Ticket,
        project,
        working_dir: str,
        commit_hash: str,
        commit_url: Optional[str],
        db: AsyncSession,
    ) -> PipelineResult:
        """Run the full post-commit pipeline."""
        result = PipelineResult()
        project_type = project.project_type.value if hasattr(project.project_type, 'value') else str(project.project_type)
        stack = getattr(project, "stack", None)
        framework = self._detect_framework(working_dir, project_type, stack)
        plan = stage_plan(project_type, framework)
        _HOST_ENV_MINIMAL.set(framework == "py_app")
        _CI_FRAMEWORK.set(framework)
        _CI_PROJECT.set(getattr(project, "id", None))
        _CI_FLUTTER_CACHES.set(None)
        commands = FRAMEWORK_COMMANDS.get(framework, FRAMEWORK_COMMANDS["react"])

        await execution_logger.log_ticket_info(
            ticket.id,
            f"Starting post-commit pipeline (framework={framework})",
            {"project_type": project_type, "framework": framework}
        )

        # Where the model-written code gets installed, tested and built (ci_sandbox.py).
        # Flutter: always the macOS host (flutter_host_ci.py) — a missing toolchain is the
        # host's problem, so "unavailable": no step runs, no bug ticket.
        if framework == "flutter":
            backend = await self._flutter_backend(ticket.id)
        else:
            try:
                backend = await ci_sandbox.resolve_backend(framework)
            except RuntimeError as e:
                backend = ("unavailable", str(e))
        _CI_BACKEND.set(backend)
        await execution_logger.log_ticket_info(
            ticket.id, f"CI backend: {backend[0]} ({backend[1]})", {"ci_backend": backend[0]})
        if framework == "py_app":
            commands = {**commands, "install": _py_install_cmd(in_container=backend[0] == "container")}

        # Step 0: Clean + Install dependencies
        clean_cmd = commands.get("clean")
        if clean_cmd:
            await self._run_step(ticket.id, working_dir, "Clean", clean_cmd, INSTALL_TIMEOUT)
        await self._install_dependencies(ticket.id, working_dir, commands)

        # Step 1: Unit Test. Failure creates an auto-bug but does NOT block deployment.
        # Detection is framework-aware (test_baseline.detect_test_setup) — the old
        # `test/ or tests/ at the repo root` check could not see `src/test/`, which is
        # where our own unit_test_writing_guide.md tells every Next.js ticket to put its
        # tests. Result: 556 pipeline runs, all SKIP, zero PASS/FAIL.
        result.test_result = await self._run_unit_tests(
            ticket, project, working_dir, framework, commands, commit_hash=commit_hash
        )
        if (result.test_result and not result.test_result.success and not result.test_result.skipped
                and not result.test_result.infra_error):
            bug_id = await self._create_bug_ticket(db, ticket, "Unit Test", result.test_result.output)
            if bug_id:
                result.bug_tickets_created.append(bug_id)

        # Step 2: Code Review
        # - Evolution tickets: pre-push committee review already passed → skip
        # - First completed ticket of a project: scaffold-size change, keep review as safety net
        # - Other tickets: guide validation + build + browser E2E already cover this → skip
        from app.core.identity import is_factory_project
        from sqlalchemy import select as sa_select_review, func as sa_func_review
        is_evolution = is_factory_project(ticket.project_id)

        prior_completed_result = await db.execute(
            sa_select_review(sa_func_review.count(Ticket.id)).where(
                Ticket.project_id == project.id,
                Ticket.id != ticket.id,
                Ticket.status == TicketStatus.COMPLETED,
            )
        )
        is_first_ticket = (prior_completed_result.scalar() or 0) == 0

        if is_evolution:
            await execution_logger.log_ticket_info(
                ticket.id, "Code Review: skipped (pre-push committee review already passed)", {}
            )
            result.review_result = StepResult(success=True, skipped=True, output="Skipped (pre-push committee review already passed)")
        elif is_first_ticket:
            await execution_logger.log_ticket_info(
                ticket.id, "Code Review: running (project scaffold — first completed ticket)", {}
            )
            result.review_result = await self._run_code_review(ticket, working_dir, commit_hash)
        else:
            await execution_logger.log_ticket_info(
                ticket.id, "Code Review: skipped (guide validation + build + E2E cover this)", {}
            )
            result.review_result = StepResult(success=True, skipped=True, output="Skipped (covered by guide validation + build + E2E)")
        if result.review_result and not result.review_result.success and not result.review_result.skipped:
            bug_id = await self._create_bug_ticket(db, ticket, "Code Review", result.review_result.output)
            if bug_id:
                result.bug_tickets_created.append(bug_id)

        # Step 2.5: DB schema check (web projects and the TypeScript stacks — both have db.ts)
        if plan["schema_check"]:
            schema_check = await self._check_ensure_schema(ticket.id, working_dir)
            if schema_check and not schema_check.success:
                bug_id = await self._create_bug_ticket(db, ticket, "DB Schema Check", schema_check.output)
                if bug_id:
                    result.bug_tickets_created.append(bug_id)
                result.build_result = schema_check
                await execution_logger.log_ticket_info(ticket.id, "Pipeline stopped: ensureSchema missing", {"summary": result.summary})
                return result

        # Step 3: Build
        result.build_result = await self._run_step(
            ticket.id, working_dir, "Build",
            commands.get("build"), commands.get("build_timeout", BUILD_TIMEOUT_DEFAULT),
        )
        if result.build_result and result.build_result.infra_error:
            await execution_logger.log_ticket_warning(
                ticket.id, "Pipeline stopped: CI sandbox error on Build (no bug ticket — not the code)",
                {"summary": result.summary})
            return result
        if result.build_result and not result.build_result.success and not result.build_result.skipped:
            bug_id = await self._create_bug_ticket(db, ticket, "Build", result.build_result.output)
            if bug_id:
                result.bug_tickets_created.append(bug_id)
            # Build failure stops the pipeline — no deploy
            await execution_logger.log_ticket_info(ticket.id, "Pipeline stopped: Build failed", {"summary": result.summary})
            return result

        # Step 3.4: Batch E2E (web only) — BLOCKING gate for destructive batch jobs.
        # Runs the *e2e* test suites against an isolated dev test schema. A DB change
        # in ANY ticket that breaks a batch job (e.g. a new user/elderly-referencing
        # table the purge doesn't classify → schema-drift guard aborts, or a deletion
        # that no longer empties its tables) turns this red and stops the deploy.
        # Like Build, failure creates an auto-bug AND halts the pipeline (no deploy).
        # jest-based (`npx jest … e2e`) — Next.js only; the TypeScript stacks use vitest
        batch_e2e = await self._run_batch_e2e(ticket.id, working_dir, plan["batch_e2e_type"], project.id)
        result.batch_e2e_result = batch_e2e
        if batch_e2e and batch_e2e.infra_error:
            await execution_logger.log_ticket_warning(
                ticket.id, "Pipeline stopped: CI sandbox error on Batch E2E (no bug ticket — not the code)",
                {"summary": result.summary})
            return result
        if batch_e2e and not batch_e2e.success and not batch_e2e.skipped:
            bug_id = await self._create_bug_ticket(db, ticket, "Batch E2E", batch_e2e.output)
            if bug_id:
                result.bug_tickets_created.append(bug_id)
            await execution_logger.log_ticket_info(ticket.id, "Pipeline stopped: Batch E2E failed", {"summary": result.summary})
            return result

        # Step 3.5: Code Hygiene (web only) — report-only duplication + unused-code check.
        # Runs after a successful build; NON-BLOCKING (never fails/defers deploy, never
        # creates a bug ticket). Surfaces copy-paste/cross-wiring and leftover legacy.
        if plan["hygiene"]:     # knip & co. are set up for Next.js
            # Diff base = the ticket's WORK commit, not the clone HEAD: the pipeline
            # runs after the auto "Update project structure" cache commit, so HEAD's
            # single-commit diff only shows project_structure.md and the real code
            # changes would be missed (found via Ticket #410 e2e).
            result.hygiene_result = await self._check_code_hygiene(
                ticket.id, working_dir, ticket.commit_hash or commit_hash, project.id
            )

        # Step 3.6: Rule Review (off by default) — the same judgement the measurement
        # script makes (app/services/rule_review.py), as a pipeline step. REPORT-ONLY:
        # it never fails the pipeline, never defers the deploy, never files a ticket.
        # Why off by default: it is one model call per ticket (~$0.3-0.4 measured), so
        # running it is a decision. Why report-only first: PR #11..#17 measured that the
        # reviewer can be wrong (a tests-only diff read as a violation), and a wrong
        # blocking gate costs more than a missed finding.
        result.rule_review_result = await self._run_rule_review(
            ticket, working_dir, ticket.commit_hash or commit_hash
        )

        # Step 3.7: Acceptance judge (off by default) — each acceptance criterion judged against
        # the WORK commit's diff (app/services/acceptance_judge.py). REPORT-ONLY, like Rule Review:
        # a judge can be wrong, so it stores a verdict and never gates; one model call per ticket
        # with criteria, so running it is a decision (FACTORY_ACCEPTANCE_JUDGE=on).
        # The ticket's OWN commit only — no fallback to the clone HEAD, which is another
        # ticket's commit when this one has none recorded (its work would be judged absent).
        result.acceptance_result = await self._run_acceptance_judge(
            ticket, working_dir, ticket.commit_hash
        )

        # Step 2.5: Extract APK for mobile projects after successful build
        if project_type == "mobile" and result.build_result and result.build_result.success and not result.build_result.skipped:
            result.apk_path = await self._extract_apk(ticket.id, project.id, working_dir, commit_hash)

        # Step 3: Deploy Request (build succeeded → auto deploy, only when no pending tickets remain)
        pending_ids = await self._pending_ticket_ids(project.id, ticket.id)
        pending_count = len(pending_ids)
        if pending_count > 0:
            await execution_logger.log_ticket_info(
                ticket.id, deferral_message(pending_ids),
                {"pending_count": pending_count, "pending_ticket_ids": pending_ids}
            )
            result.deploy_result = StepResult(success=True, skipped=True, output=f"Deferred: {pending_count} tickets remaining")
        else:
            result.deploy_result = await self._create_deploy_request(db, ticket, project, commit_hash, commit_url)

            # Reset verification on successful deploy (new code needs re-inspection)
            if result.deploy_result and result.deploy_result.success and project.is_verified:
                project.is_verified = False
                await db.commit()
                logger.info("[Project#%d] Verification reset after new deploy", project.id)

            # Post-deploy DB warm-up (web only). A freshly deployed container runs
            # its seed/migration code lazily inside _doInit on the FIRST DB query.
            # With zero traffic that never happens, so DB-seeding tickets "complete"
            # while the data stays absent until some unrelated request hits a DB
            # route. Eager init (instrumentation.ts, see web_dev_guide.md) is the
            # primary fix; this best-effort ping is a safety net for projects that
            # don't have it yet. Fire-and-forget — never blocks or fails the pipeline.
            if (
                project_type == "web"
                and result.deploy_result
                and result.deploy_result.success
                and not result.deploy_result.skipped
            ):
                self._spawn_deploy_warmup(ticket.id, project, result.deploy_result.app_uuid)

        # admin: 이 프로젝트가 어떤 어드민의 DB 참조 대상이면, 스키마 변경 시 동기화 티켓 생성.
        # 비차단(best-effort) — 실패해도 파이프라인 결과에 영향 없음.
        try:
            await self._propagate_schema_change_to_admins(ticket, project)
        except Exception as e:  # noqa: BLE001
            logger.warning("[Project#%d] admin 스키마 변경 전파 실패(무시): %s", project.id, e)

        # admin(역방향 감지): 이 프로젝트가 어드민이면, 방금 배포로 어드민 자기 DB에 새로
        # 생긴 테이블 중 '부모(소스)가 참조하는' 것 = 잘못 놓인 부모-소비 테이블을 탐지해
        # 점검 티켓을 만든다(오선언 대비 그물망, #2521). 비차단(best-effort).
        try:
            await self._detect_misplaced_admin_tables(ticket, project)
        except Exception as e:  # noqa: BLE001
            logger.warning("[Project#%d] 어드민 오배치 테이블 감지 실패(무시): %s", project.id, e)

        await execution_logger.log_ticket_info(
            ticket.id,
            f"Post-commit pipeline completed",
            {"summary": result.summary, "bug_tickets": result.bug_tickets_created}
        )

        return result

    async def _install_dependencies(self, ticket_id: int, working_dir: str, commands: dict):
        """Install dependencies if needed."""
        install_cmd = commands.get("install")
        if not install_cmd:
            return

        install_cmd = _resolve_cmd(install_cmd)
        await execution_logger.log_ticket_info(ticket_id, f"Installing dependencies: {' '.join(install_cmd)}", {})

        backend = _CI_BACKEND.get()[0]
        if backend == "unavailable":
            # FACTORY_CI_BACKEND=container and Docker is unusable: do NOT install on the host
            await execution_logger.log_ticket_warning(
                ticket_id, "Dependency install skipped: CI sandbox required but unavailable", {})
            return
        if backend == "container":
            # the registry is the one thing this step needs: the executor install's network
            # (+ egress proxy), npm cache volume, read-only root, NO host env
            try:
                ran = await ci_sandbox.run(install_cmd, cwd=working_dir, timeout_seconds=INSTALL_TIMEOUT,
                                           env={"CI": "1"}, network=ci_sandbox.DEPS_NETWORK,
                                           framework=_CI_FRAMEWORK.get())
            except Exception as e:
                ran = None
                await execution_logger.log_ticket_warning(ticket_id, f"Dependency install error: {e}", {})
            if ran is None:
                pass
            elif ran.timed_out:
                await execution_logger.log_ticket_warning(ticket_id, "Dependency install timeout", {})
            elif ran.returncode != 0:
                await execution_logger.log_ticket_warning(
                    ticket_id, f"Dependency install failed (rc={ran.returncode})",
                    {"output": (ran.stderr.strip() or ran.stdout.strip())[:1000]})
            else:
                await execution_logger.log_ticket_info(ticket_id, "Dependencies installed (CI sandbox)", {})
            pre_test_cmd = commands.get("pre_test")
            if pre_test_cmd:
                await self._run_step(ticket_id, working_dir, "Pre-test", _resolve_cmd(pre_test_cmd), INSTALL_TIMEOUT)
            return

        try:
            rc, stdout, stderr = await _communicate(install_cmd, working_dir, INSTALL_TIMEOUT)
            if rc != 0:
                output = stderr.decode(errors='replace').strip() or stdout.decode(errors='replace').strip()
                await execution_logger.log_ticket_warning(
                    ticket_id,
                    f"Dependency install failed (rc={rc})",
                    {"output": output[:1000]}
                )
            else:
                await execution_logger.log_ticket_info(ticket_id, "Dependencies installed", {})
        except asyncio.TimeoutError:
            await execution_logger.log_ticket_warning(ticket_id, "Dependency install timeout", {})
        except Exception as e:
            await execution_logger.log_ticket_warning(ticket_id, f"Dependency install error: {e}", {})

        # Run pre-test command (e.g. flutter gen-l10n)
        pre_test_cmd = commands.get("pre_test")
        if not pre_test_cmd:
            return

        pre_test_cmd = _resolve_cmd(pre_test_cmd)
        await execution_logger.log_ticket_info(ticket_id, f"Running pre-test: {' '.join(pre_test_cmd)}", {})
        try:
            rc, stdout, stderr = await _communicate(pre_test_cmd, working_dir, INSTALL_TIMEOUT)
            if rc != 0:
                output = stderr.decode(errors='replace').strip() or stdout.decode(errors='replace').strip()
                await execution_logger.log_ticket_warning(
                    ticket_id, f"Pre-test failed (rc={rc})",
                    {"output": output[:1000]}
                )
            else:
                await execution_logger.log_ticket_info(ticket_id, "Pre-test completed", {})
        except asyncio.TimeoutError:
            await execution_logger.log_ticket_warning(ticket_id, "Pre-test timeout", {})
        except Exception as e:
            await execution_logger.log_ticket_warning(ticket_id, f"Pre-test error: {e}", {})

    async def _run_capture(self, working_dir: str, cmd: List[str], timeout: int) -> tuple:
        """Best-effort: run a command, return (returncode, stdout, stderr). (-1,'','<err>') on failure."""
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=working_dir,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                env=_child_env(),
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            return -1, "", "timeout"
        except FileNotFoundError as e:
            return -1, "", f"tool not found: {e}"
        except Exception as e:  # noqa: BLE001
            return -1, "", str(e)

    async def _recent_commits(self, working_dir: str) -> List[tuple]:
        """Newest-first `(hash, subject)`, for deciding who broke the tests.

        The CI clone is `--depth=30`, so this is all the history there is — which is why
        `find_foreign_commits` returns None ("can't tell") rather than "clean" when it runs
        off the end. A git failure yields `[]`, which lands on that same None and hands the
        decision to the volume cap. That is the intended direction: a broken git call must
        not by itself suppress a real regression, nor manufacture a foreign commit.

        ⚠️ **`-n` tracks the clone depth** (see the depth comment in `ci_worker_service`).
        It was 20 against a depth of 10, which looked like slack but was not: raising the
        depth without raising this would have left the guard blind at exactly the batch
        size the depth change exists to reach.
        """
        rc, out, _ = await self._run_capture(
            working_dir, ["git", "log", "--format=%H%x1f%s", "-n", "30"], 15
        )
        if rc != 0:
            return []
        entries = []
        for line in out.splitlines():
            commit_hash, sep, subject = line.partition("\x1f")
            if sep and commit_hash.strip():
                entries.append((commit_hash.strip(), subject))
        return entries

    async def _run_rule_review(self, ticket, working_dir: str, commit_hash: str) -> "StepResult":
        """Check this commit against the guide's core rules. Report-only, off by default.

        Uses the ticket's WORK commit (like Code Hygiene) rather than the clone HEAD: the
        pipeline runs after the auto "Update project structure" commit, so HEAD's diff is
        that cache file.
        """
        from app.services import rule_review

        if not rule_review.rule_review_enabled():
            return StepResult(success=True, skipped=True, output="Rule Review: SKIP (FACTORY_RULE_REVIEW not on)")
        if not commit_hash:
            return StepResult(success=True, skipped=True, output="Rule Review: SKIP (no commit)")
        try:
            record = await rule_review.review_ticket(
                # project_id: the reviewer's memory tools serve THIS project's lessons (lesson_service)
                {"id": ticket.id, "title": ticket.title, "commit_hash": commit_hash,
                 "project_id": getattr(ticket, "project_id", None)},
                working_dir, model=rule_review.rule_review_model(),
            )
            rule_review.save_review(record)
            line = rule_review.summarise_record(record)
            await execution_logger.log_ticket_info(
                ticket.id, line,
                {"violations": record.get("violations"), "ok": record.get("ok"),
                 "na": record.get("na"), "cost_usd": record.get("reviewer_cost_usd")},
            )
            return StepResult(success=True, output=line)
        except Exception as e:  # noqa: BLE001 — a review failure must not touch the ticket
            await execution_logger.log_ticket_warning(ticket.id, f"Rule Review skipped: {e}", {})
            return StepResult(success=True, skipped=True, output=f"Rule Review: SKIP ({e})")

    async def _run_acceptance_judge(self, ticket, working_dir: str, commit_hash: str) -> "StepResult":
        """Judge the work commit against the ticket's acceptance criteria. Report-only, off by default."""
        from app.services import acceptance_judge

        if not acceptance_judge.enabled():
            return StepResult(success=True, skipped=True, output="Acceptance: SKIP (FACTORY_ACCEPTANCE_JUDGE not on)")
        if not ((ticket.acceptance_criteria or {}).get("items")):
            return StepResult(success=True, skipped=True, output="Acceptance: SKIP (no criteria)")
        if not commit_hash:
            return StepResult(success=True, skipped=True, output="Acceptance: SKIP (no commit)")
        try:
            rec = await acceptance_judge.judge(ticket, working_dir, commit_hash)
        except acceptance_judge.Skip as e:
            await execution_logger.log_ticket_info(ticket.id, f"Acceptance judge skipped: {e}", {"commit": commit_hash})
            return StepResult(success=True, skipped=True, output=f"Acceptance: SKIP ({e})")
        except Exception as e:  # noqa: BLE001 — a judge failure must not touch the ticket
            await execution_logger.log_ticket_warning(ticket.id, f"Acceptance judge skipped: {e}", {})
            return StepResult(success=True, skipped=True, output=f"Acceptance: SKIP ({e})")
        if rec is None:
            await execution_logger.log_ticket_warning(ticket.id, "Acceptance judge: no usable verdict", {})
            return StepResult(success=True, skipped=True, output="Acceptance: SKIP (no usable verdict)")
        line = acceptance_judge.summary_line(rec)
        await execution_logger.log_ticket_info(
            ticket.id, line,
            {"not_met": [i["criterion"] for i in rec["items"] if i["status"] == "not_met"],
             "unclear": rec["unclear"], "diff_truncated": rec["diff_truncated"]},
        )
        return StepResult(success=True, output=line)

    async def _check_code_hygiene(
        self, ticket_id: int, working_dir: str, commit_hash: str, project_id: int = 0
    ) -> StepResult:
        """Report-only structural-duplication + unused-code (knip) check.

        NON-BLOCKING by construction: always returns success, never creates a bug
        ticket, never stops deploy. Best-effort — any tool/parse failure → SKIP.
        Web-only (caller gates). knip results are diffed against a per-project
        baseline (data/knip_baselines/p{id}.json) so only NEWLY-introduced unused
        code is surfaced; the baseline is then ratcheted forward to current.
        """
        import json as _json
        import os
        from pathlib import Path as _Path
        from app.services.code_hygiene_service import (
            find_structural_duplicates, extract_knip_items, build_knip_counts,
            build_hygiene_summary, HygieneReport,
        )
        try:
            # 1) changed production TS files (exclude tests/specs/declarations).
            #    Diff the ticket's work commit parent → HEAD so the ticket's code
            #    changes are captured even though the latest commit is the auto
            #    "Update project structure" cache commit (project_structure.md only).
            rc, out, _ = await self._run_capture(
                working_dir, ["git", "diff", "--name-only", f"{commit_hash}~1", "HEAD"], 30
            )
            if rc != 0:
                rc, out, _ = await self._run_capture(
                    working_dir, ["git", "diff", "--name-only", f"{commit_hash}~1", commit_hash], 30
                )
            if rc != 0:
                rc, out, _ = await self._run_capture(working_dir, ["git", "diff", "--name-only", "HEAD~1"], 30)
            changed = [f.strip() for f in out.splitlines() if f.strip()]
            files = [
                f for f in changed
                if f.endswith((".ts", ".tsx"))
                and ".test." not in f and ".spec." not in f and not f.endswith(".d.ts")
                and "/test/" not in f and "/tests/" not in f
                and os.path.isfile(os.path.join(working_dir, f))
            ]
            report = HygieneReport(files_scanned=len(files))
            if not files:
                return StepResult(success=True, skipped=True, output="Code Hygiene: skipped (no production TS files changed)")

            # 2) structural duplication (identifier-normalized, pure Python) on the
            #    changed files — catches copies even when identifiers/testids were renamed
            contents = {}
            for f in files:
                try:
                    with open(os.path.join(working_dir, f), encoding="utf-8", errors="replace") as fh:
                        contents[f] = fh.read()
                except OSError:
                    continue
            try:
                report.clones = find_structural_duplicates(contents, min_lines=30)
            except Exception as e:  # noqa: BLE001
                report.notes.append(f"dup-scan skipped ({str(e)[:60]})")

            # 3) knip (unused/dead code, whole project), diffed against a per-project
            #    baseline so only NEW unused code is surfaced; then ratchet baseline.
            knip_cmd = ["npx", "--yes", "knip", "--reporter", "json"]
            if _CI_BACKEND.get()[0] == "container":
                # npx runs `node_modules/.bin/knip` when present — a file the install
                # container (model-chosen postinstall) could have written. Never on the host.
                ran = await ci_sandbox.run(knip_cmd, cwd=working_dir, timeout_seconds=120,
                                           env={}, network=ci_sandbox.DEPS_NETWORK)
                rc, out, err = ran.returncode, ran.stdout, ran.stderr
            elif _CI_BACKEND.get()[0] == "unavailable":
                rc, out, err = -1, "", "CI sandbox unavailable"
            else:
                rc, out, err = await self._run_capture(working_dir, knip_cmd, 120)
            if out.strip():
                items = extract_knip_items(out)
                base_dir = _Path(__file__).resolve().parents[2] / "data" / "knip_baselines"
                base_file = base_dir / f"p{project_id}.json"
                first_run = not base_file.exists()
                baseline = []
                if not first_run:
                    try:
                        baseline = _json.loads(base_file.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        first_run = True  # unreadable baseline → re-establish
                report.knip = build_knip_counts(items, baseline, first_run=first_run)
                # ratchet: baseline := current
                try:
                    base_dir.mkdir(parents=True, exist_ok=True)
                    base_file.write_text(_json.dumps(sorted(set(items))), encoding="utf-8")
                except OSError as e:
                    report.notes.append(f"baseline write failed ({str(e)[:40]})")
            elif err:
                report.notes.append(f"knip skipped ({err[:60]})")

            summary = build_hygiene_summary(report)
            await execution_logger.log_ticket_info(
                ticket_id, "Code Hygiene check complete",
                {"clean": report.clean, "clones": len(report.clones),
                 "new_unused_files": report.knip.new_files if report.knip else None,
                 "new_unused_exports": report.knip.new_exports if report.knip else None,
                 "knip_backlog": report.knip.backlog if report.knip else None},
            )
            return StepResult(success=True, output=summary)
        except Exception as e:  # noqa: BLE001 — never let hygiene break the pipeline
            await execution_logger.log_ticket_warning(ticket_id, f"Code Hygiene check skipped: {e}", {})
            return StepResult(success=True, skipped=True, output=f"Code Hygiene: skipped ({e})")

    async def _run_unit_tests(
        self, ticket: Ticket, project, working_dir: str, framework: str, commands: dict,
        commit_hash: Optional[str] = None,
    ) -> StepResult:
        """Run the project's tests, judging only what THIS ticket broke.

        The failure set is diffed against a per-project baseline
        (``data/test_baselines/p{id}.json``), exactly as the knip check does — because the
        suites had never been executed by CI they had accumulated real rot (measured on
        minnanocare-jp: 72 failing suites / 298 failing tests of 6,419). Gating on the
        absolute result would hand the AI that whole dump on every ticket forever; gating
        on the delta catches today's regression and leaves the backlog as a visible count.

        If the runner's output can't be parsed we do NOT write a baseline — a baseline
        built from a misparse silently suppresses real failures. Plain pass/fail instead.
        """
        setup = test_baseline.detect_test_setup(working_dir, framework)
        if setup is None:
            await execution_logger.log_ticket_info(
                ticket.id, "Unit Test: skipped (no runnable test setup detected)",
                {"framework": framework},
            )
            return StepResult(success=True, skipped=True, output="Unit Test: SKIP (no test setup)")

        # CI=1 is the signal every JS runner reads to mean "run once, don't watch, don't
        # write new snapshots". Structural, unlike guessing at flags: the org survey found
        # 2 repos on a bare `vitest`, which watches by default outside CI. On the host `_child_env`
        # puts it on top of the step's base environment — NOT `{**os.environ, …}`: on top of an
        # allowlisted base (Flutter / py_app) that put every factory secret back (review,
        # reproduced: MYSQL_PASSWORD in a test's env). The container filters `env` itself
        # (ci_sandbox.container_env), so it keeps getting the factory's NODE_OPTIONS / TZ / LANG.
        in_container = _CI_BACKEND.get()[0] == "container"
        raw = await self._run_step(
            ticket.id, working_dir, "Unit Test",
            commands.get("test"), commands.get("test_timeout", TEST_TIMEOUT_DEFAULT),
            env={**os.environ, "CI": "1"} if in_container else {"CI": "1"},
        )
        if raw.infra_error:
            return raw

        # vitest needs stdout's structure, which the failure path filters away (test_baseline);
        # jest/pytest keep reading the output they were tuned on.
        parse_src = raw.raw_output if framework == "ts_app" and raw.raw_output is not None else raw.output
        current = test_baseline.extract_failing_suites(framework, parse_src or "")
        if framework == "ts_app" and current == [] and not raw.success:
            # the runner failed yet no failing file was read: the parse missed something —
            # never let that turn into a PASS with no bug ticket (review repro)
            current = None
        if current is None:
            await execution_logger.log_ticket_info(
                ticket.id, "Unit Test: output not parseable — using plain pass/fail",
                {"framework": framework, "success": raw.success},
            )
            # Cap exactly as the parsed path does. This branch is the one a giant run
            # takes (jest emitted 6.9 MB on minnanocare-jp), and its output flows into
            # _create_bug_ticket → tickets.description, a TEXT column MySQL silently
            # truncates under the server's non-STRICT sql_mode — the AI would get an
            # arbitrary 64 KB slice instead of the tail that actually says what broke.
            # `skipped` is carried through too: _run_step reports skipped=True when the
            # runner isn't installed, and dropping it would print SKIP as PASS.
            return StepResult(
                success=raw.success,
                skipped=raw.skipped,
                output=test_baseline.build_test_summary(None, raw_ok=raw.success)
                       + "\n\n[runner output (tail)]\n" + (raw.output or "")[-4000:],
            )

        base_dir = TEST_BASELINE_DIR
        base_file = base_dir / f"p{project.id}.json"
        first_run = not base_file.exists()
        baseline: list = []
        if not first_run:
            try:
                baseline = json.loads(base_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                first_run = True  # unreadable baseline → re-establish rather than guess

        delta = test_baseline.build_test_delta(current, baseline, first_run=first_run)

        # ⚠️ **Read the anchor BEFORE the ratchet writes the new one.** The two writes sit
        # next to each other on purpose — baseline and anchor describe the same
        # measurement, and a run that advances one without the other makes the next run's
        # attribution answer a question about a different commit.
        measured_file = base_dir / f"p{project.id}.measured.json"
        last_measured = None
        try:
            last_measured = json.loads(
                measured_file.read_text(encoding="utf-8")
            ).get("commit")
        except (OSError, ValueError, AttributeError):
            last_measured = None   # absent/corrupt → marker fallback, never "clean"

        # Ratchet: baseline := current. Fixed suites drop out (so they can regress again
        # and be caught), and a regression that has just been reported is absorbed so the
        # next ticket doesn't re-file the same bug.
        try:
            base_dir.mkdir(parents=True, exist_ok=True)
            base_file.write_text(json.dumps(sorted(set(current))), encoding="utf-8")
        except OSError as e:  # noqa: BLE001 — a baseline we can't persist must not fail the ticket
            await execution_logger.log_ticket_warning(
                ticket.id, f"Unit Test baseline write failed: {e}", {})
        if commit_hash:
            try:
                measured_file.write_text(
                    json.dumps({"commit": commit_hash, "ticket_id": ticket.id}),
                    encoding="utf-8",
                )
            except OSError as e:  # noqa: BLE001 — same contract as the baseline write
                await execution_logger.log_ticket_warning(
                    ticket.id, f"Unit Test measured-commit write failed: {e}", {})

        summary = test_baseline.build_test_summary(delta)
        await execution_logger.log_ticket_info(
            ticket.id, f"Unit Test: {'FAIL' if delta.regressed else 'PASS'}",
            {"detected_by": setup.reason, "new_failing": len(delta.new),
             "fixed": len(delta.fixed), "backlog": delta.backlog, "first_run": delta.first_run},
        )

        # Who broke it? The delta only knows what is failing now — charging that to the
        # ticket that happens to be running is what turned 1 real regression into a
        # 51-suite auto-bug on the prod-track branch (see test_baseline.MASS_REGRESSION_CAP).
        # The baseline has already ratcheted above, so an unattributed set is absorbed
        # exactly as the manual workaround does; the summary below is where that is stated.
        if delta.regressed:
            entries = await self._recent_commits(working_dir)
            foreign = test_baseline.find_foreign_commits(
                entries, ticket.id, head_commit=commit_hash,
                last_measured_commit=last_measured,
            )
            # ⚠️ **Name the abstention.** `foreign is None` means "can't tell", and the cap
            # then lets anything under 10 through — i.e. the bug ticket is filed on a guess.
            # The clone is `--depth=30`, so an anchor that batching pushed out of the window
            # lands here silently, which is the same shape of silence this file has had to
            # fix before. This line is also the evidence for whether that depth needs
            # raising again: the depth was picked from a measured batch distribution whose
            # normal maximum is 7 commits, so this warning firing at all means the shape of
            # the work changed — which is the only argument for touching the clone cost.
            if foreign is None and last_measured and not test_baseline.history_contains(
                entries, last_measured
            ):
                await execution_logger.log_ticket_warning(
                    ticket.id,
                    "Unit Test: last measured commit is outside the clone's history — "
                    "attribution abstained, the volume cap decides",
                    {"last_measured": last_measured[:12], "window": len(entries),
                     "new_failing": len(delta.new)},
                )
            attribution = test_baseline.classify_attribution(len(delta.new), foreign)
            if not attribution.attributable:
                await execution_logger.log_ticket_warning(
                    ticket.id,
                    f"Unit Test: {len(delta.new)} new failing suite(s) not attributed to this "
                    f"ticket — no bug ticket filed",
                    {"reason": attribution.reason,
                     "foreign_commits": attribution.foreign_commits[:10],
                     "new_failing": len(delta.new), "cap": test_baseline.MASS_REGRESSION_CAP},
                )
                return StepResult(
                    success=True,
                    output=test_baseline.build_unattributed_summary(delta, attribution),
                )

        # Only the NEW failures go into the auto-bug body — the backlog is not this
        # ticket's to fix, and pasting it in would bury the actual regression.
        #
        # ⚠️ **그 의도는 처음부터 이 주석에 있었지만 구현은 「꼬리 4000자」였고, 꼬리는 거의
        # 언제나 범인이 아니다.** jest 는 완료 순서대로 찍으므로 출력 끝에 남는 것은 마지막에
        # 끝난 스위트 = baseline 에 이미 들어간 기존 실패다. 실측(78건): 발췌가 NEW 스위트를
        # 담은 것은 24건(31%)뿐이고, 백로그가 20 → 60건대로 커진 뒤로는 **48건 중 3건(6%)**
        # 이다. 수정 티켓은 워크스페이스에 `node_modules` 가 없어 jest 를 못 돌리므로 이
        # 본문이 유일한 증거인데, 그 증거가 남의 스위트 스택이었다.
        output = summary
        if delta.new:
            output += "\n\n[NEW failing suites]\n" + "\n".join(delta.new)
            focused = test_baseline.extract_suite_failures(
                framework, raw.output or "", delta.new
            )
            if focused:
                output += "\n\n[runner output — NEW suites only]\n" + focused
            else:
                # ⚠️ 폴백은 종전과 같은 꼬리지만, **그것이 범인이 아닐 수 있다고 적는다.**
                # 안 적으면 수정 티켓이 그 스택을 범인으로 읽는다(= 이 수정이 없애려는 병).
                await execution_logger.log_ticket_warning(
                    ticket.id,
                    "Unit Test: NEW 스위트의 실패 블록을 러너 출력에서 찾지 못했다 — "
                    "본문에 꼬리를 붙인다(범인이 아닐 수 있음)",
                    {"new_failing": delta.new[:10], "framework": framework,
                     "output_chars": len(raw.output or "")},
                )
                output += (
                    "\n\n[runner output (tail — ⚠️ 위 NEW 스위트의 출력을 찾지 못했습니다. "
                    "아래는 실행 로그의 끝부분이고 다른 스위트의 것일 수 있습니다)]\n"
                    + (raw.output or "")[-4000:]
                )
        return StepResult(success=not delta.regressed, output=output)

    async def _run_step(
        self, ticket_id: int, working_dir: str, step_name: str,
        cmd: Optional[List[str]], timeout: int, env: Optional[dict] = None,
        network: str = "none",
        pass_env: Optional[dict] = None, extra_args: tuple = (),
    ) -> StepResult:
        """Run a single shell command step (test or build). Pass `env` to override
        the subprocess environment (defaults to inheriting the factory process env).

        When this run's CI backend is `container` (see `run()` / ci_sandbox.py) the step runs
        in a no-network container and `env` is filtered to `ci_sandbox.ENV_ALLOW` — the host
        environment is never forwarded; `pass_env` is forwarded verbatim (values our own code
        chose, e.g. Batch E2E's DB variables)."""
        if not cmd:
            await execution_logger.log_ticket_info(ticket_id, f"{step_name}: skipped (no command)", {})
            return StepResult(success=True, skipped=True)

        cmd = _resolve_cmd(cmd)
        await execution_logger.log_ticket_info(
            ticket_id, f"{step_name}: running {' '.join(cmd)}", {}
        )
        if str(cmd[0]).startswith(".venv/") and not os.path.lexists(os.path.join(working_dir, cmd[0])):
            # the project's own venv is missing = its dependency install failed (py_app). NOT a
            # skip (that waved failing tests and a broken build through to deploy — review), and
            # checked HERE, before either backend: in the container a missing binary is rc 127 from
            # `timeout`, not FileNotFoundError, and became a code bug ticket (review). Only
            # `python -m venv` failing leaves no .venv (a failed pip keeps it) — a CI host or image
            # problem the ticket's model cannot fix, so an infra error: no bug ticket. `lexists`:
            # the container venv's python links to the IMAGE's interpreter, dangling on the host.
            msg = (f"{step_name}: the project venv is missing ({cmd[0]}) — creating .venv failed "
                   "(CI host or image problem); see the install log above")
            await execution_logger.log_ticket_warning(ticket_id, msg, {})
            return StepResult(success=False, output=msg, infra_error=True)

        backend, backend_reason = _CI_BACKEND.get()
        if backend == "unavailable":
            await execution_logger.log_ticket_warning(ticket_id, f"{step_name}: CI sandbox required but unavailable", {})
            return StepResult(success=False, output=backend_reason, infra_error=True)
        try:
            if backend == "container":
                # model-written code: no network, read-only root, env allowlist (ci_sandbox.py)
                ran = await ci_sandbox.run(cmd, cwd=working_dir, timeout_seconds=timeout, env=env,
                                           network=network, pass_env=pass_env, extra_args=extra_args,
                                           framework=_CI_FRAMEWORK.get())
                if ran.timed_out:
                    raise asyncio.TimeoutError()
                if ran.infra_error:
                    detail = (ran.stderr.strip() or ran.stdout.strip())[:1000]
                    await execution_logger.log_ticket_warning(
                        ticket_id, f"{step_name}: CI sandbox error (rc={ran.returncode})", {"output": detail})
                    return StepResult(success=False, output=f"CI sandbox error: {detail}", infra_error=True)
                returncode, stdout_text, stderr_text = ran.returncode, ran.stdout.strip(), ran.stderr.strip()
            else:
                returncode, stdout, stderr = await _communicate(cmd, working_dir, timeout, env)
                stdout_text = stdout.decode(errors='replace').strip()
                stderr_text = stderr.decode(errors='replace').strip()

            if returncode == 0:
                combined = f"{stdout_text}\n{stderr_text}".strip()
                await execution_logger.log_ticket_info(
                    ticket_id, f"{step_name}: PASS", {"output_length": len(combined)}
                )
                return StepResult(success=True, output=combined)
            else:
                # On failure: prioritize stderr (actual errors), filter stdout to failures only.
                #
                # "ERROR" is in the list for a structural reason, not cosmetics: pytest names
                # a suite that failed to COLLECT (import error) only as `ERROR <file>` in its
                # short summary, and none of the other keywords match that line — `FAIL` and
                # `Error:` don't occur in it. So the one line `test_baseline.extract_failing_suites`
                # needs was filtered out, the parser returned None, and the step fell back to
                # plain pass/fail. Measured on ticket #3156: 7 modules died at collection on a
                # missing `authlib`, the body carried only the `E ModuleNotFoundError` lines,
                # no baseline could be written, and the same FAIL was re-filed every run.
                stdout_lines = stdout_text.splitlines()
                failed_lines = [
                    l for l in stdout_lines
                    if any(kw in l for kw in ["Error:", "error:", "ERROR", "FAIL", "fail", "Expected:", "Actual:", "Which:", "Some tests failed", "Exception"])
                ]
                filtered_stdout = "\n".join(failed_lines[-200:]) if failed_lines else stdout_text[-3000:]
                error_output = f"{stderr_text}\n\n--- Test Failures ---\n{filtered_stdout}".strip()

                await execution_logger.log_ticket_warning(
                    ticket_id, f"{step_name}: FAIL (rc={returncode})",
                    {"output": error_output[:2000]}
                )
                return StepResult(success=False, output=error_output,
                                  raw_output=f"{stdout_text}\n{stderr_text}")

        except asyncio.TimeoutError:
            # the host path already killed its process group (`_communicate`), the container
            # path already removed its box
            await execution_logger.log_ticket_warning(
                ticket_id, f"{step_name}: TIMEOUT ({timeout}s)", {}
            )
            return StepResult(success=False, output=f"{step_name} timed out after {timeout}s")

        except FileNotFoundError:
            if str(cmd[0]).startswith(".venv/"):
                # present but unrunnable on the host (its python link dangles) — still not a skip
                msg = f"{step_name}: the project venv is unusable ({cmd[0]}) — recreate it (CI host problem)"
                await execution_logger.log_ticket_warning(ticket_id, msg, {})
                return StepResult(success=False, output=msg, infra_error=True)
            await execution_logger.log_ticket_warning(
                ticket_id, f"{step_name}: command not found ({cmd[0]})", {}
            )
            return StepResult(success=True, skipped=True, output=f"Command not found: {cmd[0]}")

        except Exception as e:
            await execution_logger.log_ticket_warning(
                ticket_id, f"{step_name}: error - {e}", {}
            )
            return StepResult(success=False, output=str(e))

    async def _run_batch_e2e(
        self, ticket_id: int, working_dir: str, project_type: str, project_id: int
    ) -> StepResult:
        """Blocking gate: run destructive-batch e2e tests against an isolated dev
        test schema, so a DB change that breaks a batch job (e.g. a new
        elderly/user-referencing table the purge doesn't classify → schema-drift
        guard aborts) fails the pipeline BEFORE deploy.

        - web projects only; skipped when jest isn't installed.
        - Runs `npx jest --runInBand --passWithNoTests e2e` (matches *e2e* test
          files only). Repos without such files pass cleanly with no DB touched.
        - Hermetic: a per-ticket schema `p{id}_t{ticket}_test` on the DEV RDS
          (the app's e2e refuses any schema not ending in `_test`); dropped after.
        """
        if project_type != "web":
            return StepResult(success=True, skipped=True, output="Batch E2E: web only")

        # Fast path: skip instantly (no jest boot, no DB) when the repo has no
        # *e2e* test files — keeps the added deploy cost at ~0s for projects that
        # don't use this gate yet.
        if not self._has_e2e_tests(working_dir):
            return StepResult(success=True, skipped=True, output="Batch E2E: no e2e tests")

        jest_bin = Path(working_dir) / "node_modules" / ".bin" / "jest"
        if not jest_bin.exists():
            await execution_logger.log_ticket_info(
                ticket_id, "Batch E2E: skipped (jest not installed)", {}
            )
            return StepResult(success=True, skipped=True, output="jest not installed")

        test_schema = f"p{project_id}_t{ticket_id}_test"
        if not test_schema.endswith("_test"):  # safety: never target a real schema
            return StepResult(success=True, skipped=True)

        cfg = CDClient.ENV_CONFIG["dev"]
        db_vars = {
            "RUN_DB_E2E": "1",
            "MYSQL_HOST": cfg["DB_HOST"], "MYSQL_PORT": str(cfg["DB_PORT"]),
            "MYSQL_USER": cfg["DB_USER"], "MYSQL_PASSWORD": cfg["DB_PASSWORD"],
            "MYSQL_DATABASE": test_schema, "TEST_DB_NAME": test_schema,
            # DB_* fallbacks (app reads MYSQL_* || DB_*)
            "DB_HOST": cfg["DB_HOST"], "DB_PORT": str(cfg["DB_PORT"]),
            "DB_USER": cfg["DB_USER"], "DB_PASSWORD": cfg["DB_PASSWORD"],
            "DB_NAME": test_schema,
            "FACTORY_AUTO_SEED": "0", "FACTORY_AUTO_IMPORT": "0",
        }
        env = {**os.environ, **db_vars}
        cmd = ["npx", "jest", "--runInBand", "--passWithNoTests", "e2e"]
        try:
            if _CI_BACKEND.get()[0] == "container":
                # jest comes from node_modules the install container wrote → container too.
                # Gets ONLY the DB variables (not the factory env), on a network that can
                # reach the dev DB; a localhost DB is the host's, seen as host.docker.internal.
                db_env = dict(db_vars)
                host, extra = ci_sandbox.container_host(cfg["DB_HOST"])
                db_env.update({"MYSQL_HOST": host, "DB_HOST": host})
                return await self._run_step(
                    ticket_id, working_dir, "Batch E2E", cmd, BATCH_E2E_TIMEOUT,
                    network="bridge", pass_env=db_env, extra_args=tuple(extra),
                )
            return await self._run_step(
                ticket_id, working_dir, "Batch E2E", cmd, BATCH_E2E_TIMEOUT, env=env,
            )
        finally:
            await self._drop_test_schema(ticket_id, test_schema)

    def _has_e2e_tests(self, working_dir: str) -> bool:
        """Cheap filesystem probe for *e2e* test files (excludes node_modules by
        only scanning known source/test roots)."""
        roots = ["src", "test", "tests", "__tests__"]
        patterns = ("*e2e*.test.ts", "*e2e*.test.tsx", "*e2e*.test.js", "*e2e*.test.jsx")
        for root in roots:
            base = Path(working_dir) / root
            if not base.exists():
                continue
            for pat in patterns:
                try:
                    if next(base.rglob(pat), None) is not None:
                        return True
                except Exception:  # noqa: BLE001
                    continue
        return False

    async def _drop_test_schema(self, ticket_id: int, schema: str) -> None:
        """Best-effort teardown of a per-ticket e2e test schema. Guarded to only
        ever drop a `*_test` schema; never blocks/fails the pipeline."""
        if not schema.endswith("_test"):
            return
        try:
            import aiomysql
            cfg = CDClient.ENV_CONFIG["dev"]
            conn = await aiomysql.connect(
                host=cfg["DB_HOST"], port=int(cfg["DB_PORT"]),
                user=cfg["DB_USER"], password=cfg["DB_PASSWORD"],
                autocommit=True, charset="utf8mb4",
            )
            try:
                async with conn.cursor() as cur:
                    await cur.execute(f"DROP DATABASE IF EXISTS `{schema}`")
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001 — cleanup is best-effort
            await execution_logger.log_ticket_warning(
                ticket_id, f"Batch E2E: test schema cleanup failed ({schema})", {"error": str(e)}
            )

    async def _run_code_review(
        self, ticket: Ticket, working_dir: str, commit_hash: str
    ) -> StepResult:
        """Run AI-powered code review using Claude CLI."""
        from .claude_service import claude_service

        prompt = f"""# Code Review

## Context
- Ticket: #{ticket.id} - {ticket.title}
- Description: {ticket.description or 'N/A'}
- Commit: {commit_hash}

## Instructions

1. Run `git diff {commit_hash}~1 {commit_hash}` to see the changes (if that fails, use `git diff HEAD~1`)
2. Review for:
   - Bugs or logic errors
   - Security issues (injection, XSS, hardcoded secrets)
   - Missing error handling for critical paths
   - Obviously broken code

**EXCEPTIONS (do NOT flag these as issues):**
- `lib/db.ts`의 DB fallback 값 (DB_HOST, DB_USER, DB_PASSWORD) — 가이드에서 의도한 설계. process.env 미설정 시 개발 DB로 fallback하는 것은 정상.
- **`documents/` 하위 문서와 `project_structure.md` 는 계약이 아니다.** 이 파일들은 방금 이 티켓이
  AI로 자동 생성한 **파생물**이라 코드보다 부정확할 수 있다. 문서와 코드가 어긋나면 **코드가 기준**이며,
  그 불일치는 심각한 이슈가 아니다. 코드를 문서에 맞추라고 요구하지 말 것.
  (실측 사고: 이관 티켓이 원본 그대로 409를 옮겼는데, 같은 실행에서 생성된 `api_spec.md` 가 400 이라고
   잘못 적었고, 리뷰가 그 문서를 근거로 정상 코드를 "심각한 이슈"로 판정해 Auto-Bug 가 409→400 으로
   되돌렸다. 원본과 어긋나는 결과를 파이프라인이 스스로 만들었다.)
- HTTP 상태코드의 의미 차이(400 vs 409 등), 응답 필드 이름, 문구 표현 — 런타임 오류·보안·데이터 손실이
  아니므로 심각한 이슈가 아니다.

3. Output your review:

**IMPORTANT: Your response MUST be written in Korean.** (except code, filenames, and technical terms)

```
[코드 리뷰 결과]

심각한 이슈:
- [이슈 설명] (없으면 "없음")

경고:
- [경고 사항] (없으면 "없음")

결론: [이슈 없음 / N개 심각한 이슈 발견]
```

Only flag CRITICAL issues that would cause runtime errors, security vulnerabilities, or data loss.
Minor style issues or suggestions should NOT be flagged.
"""

        try:
            review_key = f"{ticket.id}_code_review"
            result_text, phase_result = await claude_service._run_text_phase_via_pty(
                phase_name="post_commit_code_review",
                prompt=prompt,
                model="sonnet",
                cwd=working_dir,
                session_key=review_key,
                ticket_id=ticket.id,
                metadata={"commit_hash": commit_hash, "ticket_id": ticket.id},
                empty_fallback="",
            )

            if phase_result.timed_out or phase_result.idle_timed_out:
                await execution_logger.log_ticket_warning(ticket.id, "Code Review: timeout", {})
                return StepResult(success=True, skipped=True, output="Code review skipped (timeout)")

            if phase_result.status != "success" or not result_text:
                await execution_logger.log_ticket_warning(
                    ticket.id,
                    "Code Review: AI returned empty/error",
                    {"session_id": phase_result.session_id, "reason": phase_result.failure_reason},
                )
                return StepResult(success=True, skipped=True, output="Code review skipped (AI error)")

            # Check if review found critical issues
            has_critical = "심각한 이슈 발견" in result_text or "critical" in result_text.lower()

            await execution_logger.log_ticket_info(
                ticket.id,
                f"Code Review: {'ISSUES FOUND' if has_critical else 'CLEAN'}",
                {"review_length": len(result_text), "session_id": phase_result.session_id}
            )

            return StepResult(success=not has_critical, output=result_text)

        except Exception as e:
            logger.error(f"Code review error for ticket {ticket.id}: {e}")
            return StepResult(success=True, skipped=True, output=f"Code review skipped ({e})")

    async def _run_committee_review(
        self, ticket: Ticket, working_dir: str, commit_hash: str
    ) -> StepResult:
        """Run committee review for evolution tickets. Degrades to single review on failure."""
        try:
            from .committee_review_service import committee_review_service

            result = await committee_review_service.run_committee_review(ticket, working_dir, commit_hash)

            if result.degraded:
                await execution_logger.log_ticket_info(
                    ticket.id, "Committee review degraded, falling back to single review", {}
                )
                return await self._run_code_review(ticket, working_dir, commit_hash)

            await execution_logger.log_ticket_info(
                ticket.id,
                f"Committee Review: {'APPROVED' if result.approved else 'REJECTED'} "
                f"(veto={result.veto_triggered})",
                {"summary": result.summary}
            )

            return StepResult(success=result.approved, output=result.summary)

        except Exception as e:
            logger.error(f"Committee review error for ticket {ticket.id}: {e}, falling back to single review")
            return await self._run_code_review(ticket, working_dir, commit_hash)

    async def _resolve_api_env_vars(
        self, db: AsyncSession, ticket: Ticket, project_id: int
    ) -> dict:
        """티켓의 api_catalogs에서 실제 API 키를 조회하여 env_vars 딕셔너리로 변환.
        우선순위: 티켓 custom_api_key > project_api_keys > api_catalogs 공통 키"""
        from app.models import ApiCatalog, ProjectApiKey
        from sqlalchemy import select

        logger.info(f"[Deploy EnvVars] Ticket {ticket.id}: api_catalogs={ticket.api_catalogs}")
        if not ticket.api_catalogs:
            # Fallback: 티켓에 api_catalogs가 없으면 프로젝트 레벨 키로 조회
            logger.info(f"[Deploy EnvVars] Ticket {ticket.id}: no api_catalogs, falling back to project-level keys")
            proj_keys_result = await db.execute(
                select(ProjectApiKey).where(ProjectApiKey.project_id == project_id)
            )
            proj_keys = proj_keys_result.scalars().all()
            if not proj_keys:
                return {}

            env_vars = {}
            for pk in proj_keys:
                cat_result = await db.execute(select(ApiCatalog).where(ApiCatalog.id == pk.api_catalog_id))
                catalog = cat_result.scalar_one_or_none()
                if not catalog:
                    continue
                api_key = pk.api_key or catalog.api_key
                if api_key:
                    env_name = catalog.service_name.upper().replace(" ", "_").replace("-", "_") + "_API_KEY"
                    env_vars[env_name] = api_key
                    if catalog.base_url:
                        base_url_name = catalog.service_name.upper().replace(" ", "_").replace("-", "_") + "_BASE_URL"
                        env_vars[base_url_name] = catalog.base_url
            logger.info(f"[Deploy EnvVars] Ticket {ticket.id}: project-level fallback env_vars keys={list(env_vars.keys())}")
            return env_vars

        env_vars = {}
        for entry in ticket.api_catalogs:
            catalog_id = entry.get("catalog_id")
            custom_key = entry.get("custom_api_key")
            if not catalog_id:
                continue

            # 카탈로그 정보 조회
            result = await db.execute(select(ApiCatalog).where(ApiCatalog.id == catalog_id))
            catalog = result.scalar_one_or_none()
            if not catalog:
                continue

            # 키 우선순위: 티켓 커스텀 키 > 프로젝트 키 > 카탈로그 공통 키
            api_key = custom_key
            if not api_key:
                proj_key_result = await db.execute(
                    select(ProjectApiKey).where(
                        ProjectApiKey.project_id == project_id,
                        ProjectApiKey.api_catalog_id == catalog_id
                    )
                )
                proj_key = proj_key_result.scalar_one_or_none()
                if proj_key:
                    api_key = proj_key.api_key
            if not api_key:
                api_key = catalog.api_key

            if api_key:
                # 서비스명을 ENV 변수명으로 변환: "OpenAI" -> "OPENAI_API_KEY"
                env_name = catalog.service_name.upper().replace(" ", "_").replace("-", "_") + "_API_KEY"
                env_vars[env_name] = api_key

                if catalog.base_url:
                    base_url_name = catalog.service_name.upper().replace(" ", "_").replace("-", "_") + "_BASE_URL"
                    env_vars[base_url_name] = catalog.base_url

        logger.info(f"[Deploy EnvVars] Ticket {ticket.id}: resolved env_vars keys={list(env_vars.keys())}")
        return env_vars

    def _get_deploy_mode(self) -> str:
        """Get deployment mode: 'local' or 'remote' (see app/services/deploy_mode.py)."""
        from app.services.deploy_mode import deploy_mode
        return deploy_mode()

    def _spawn_deploy_warmup(self, ticket_id: int, project, app_uuid: Optional[str] = None) -> None:
        """Spawn a fire-and-forget post-deploy DB warm-up (dev). Delegates to the
        shared deploy_warmup_service so the manual `/api/deploy/trigger` path reuses
        the same logic (Fix A — coverage). Prefer the just-deployed app uuid from the
        deploy result over the (possibly stale) project attribute."""
        from app.services.coolify_service import CoolifyService
        from app.services.deploy_warmup_service import spawn_warmup

        if self._get_deploy_mode() == "local":
            # 로컬 배포는 `local_deploy_service.deploy` 가 헬스 체크까지 끝낸 뒤 돌아온다 —
            # 워밍업(Coolify dev 앱 대상)이 할 일은 없고, 그 끝에서 켜던 자동 검수만 바로 켠다.
            # 이 경로만 켜는 이유는 Coolify 쪽과 같다(아래 주석): 티켓이 만든 dev 배포라
            # 사람이 그 앱을 만지고 있지 않다. 수동 `/api/deploy/local/deploy` 는 켜지 않는다.
            from app.services.browser_test_service import browser_test_service
            browser_test_service.trigger_after_deploy(project.id)
            return

        app_uuid = app_uuid or getattr(project, "dev_coolify_app_uuid", None)
        dev_ip = FileStorageService().get_setting("dev_server_ip") or ""
        if not dev_ip:
            logger.warning("[Project#%d] deploy warm-up skipped: dev_server_ip not set", project.id)
            return
        base_url = f"http://{dev_ip}:{CoolifyService.dev_port(project.id)}"
        # `trigger_browser_test=True` — 이 경로만 자동 검수를 켠다. 여기는 티켓이 만든
        # dev 배포라 사람이 그 순간 앱을 만지고 있지 않고(수동 배포와 다르다), 환경도
        # 이 함수 안에서 dev 로 고정돼 있다(rc 는 들어올 수 없다). 앱이 실제로 응답한
        # 뒤 검수가 시작되므로 10분 주기 폴링의 유휴(실측 5분 33초)가 사라진다.
        # `auto_redeploy=True` — 여기만 자동 재배포를 켠다. 티켓이 만든 dev 배포라
        # 아무도 결과를 보고 있지 않고(수동 배포와 다르다), 실패하면 다음 티켓이 올
        # 때까지 아무도 다시 밀지 않는다(2026-08-20: 12시간 30분 미검수). rc 는 PROD
        # RDS 를 쓰고 수동 dev 는 사람이 그 앱을 만지는 중이라, 그쪽은 기본값 False 로
        # 꺼둔다 — `trigger_browser_test` 와 같은 관용구다.
        spawn_warmup(
            project.id, project.name, app_uuid, base_url, ticket_id=ticket_id,
            trigger_browser_test=True, auto_redeploy=True,
        )

    async def _create_deploy_request(
        self, db: AsyncSession, ticket: Ticket, project,
        commit_hash: str, commit_url: Optional[str]
    ) -> StepResult:
        """Enqueue deployment. Routes to local or remote based on CD_MODE env var.

        The factory's own repository is never deployed from here.
        """
        # 🔴 The factory itself: its tickets end at a PR (`factory_pr.py`) and a human merges.
        # This used to `git pull` + restart the RUNNING server from the pipeline
        # (`_deploy_evolution` → `evolution_restart.sh`): no PR gate, a 10-minute wait on this
        # process's tickets only, then a restart anyway — removed 2026-10-05. The CI worker no
        # longer opens requests for it either; this guards a manual one.
        from app.core.identity import is_factory_project
        if is_factory_project(project.id):
            await execution_logger.log_ticket_info(
                ticket.id, "Deploy skipped: the factory is applied after its PR is merged", {})
            return StepResult(success=True, skipped=True,
                              output="Factory project — applied after the PR is merged, not deployed here")

        project_type = project.project_type.value if hasattr(project.project_type, 'value') else str(project.project_type)

        if project_type == "mobile":
            await execution_logger.log_ticket_info(
                ticket.id,
                f"Mobile APK deploy — Deployment record created by CI worker",
                {"project": project.name}
            )
            return StepResult(success=True, skipped=True, output="Mobile APK deploy handled by CI worker")

        deploy_mode = self._get_deploy_mode()

        if deploy_mode == "local":
            return await self._deploy_local(db, ticket, project, project_type, commit_hash)
        else:
            return await self._deploy_remote(db, ticket, project, commit_hash)

    async def _deploy_local(
        self, db: AsyncSession, ticket: Ticket, project,
        project_type: str, commit_hash: str,
    ) -> StepResult:
        """Deploy via local process (for testing)."""
        from app.services.local_deploy_service import local_deploy_service

        try:
            env_vars = await self._resolve_api_env_vars(db, ticket, project.id)

            deploy_result = await local_deploy_service.deploy(
                project_id=project.id,
                project_name=project.name,
                project_type=project_type,
                repo_url=project.repository_url,
                commit_hash=commit_hash,
                branch=project.repository_branch,
                ticket_id=ticket.id,
                env_vars=env_vars or None,
                stack=getattr(project, "stack", None),
            )

            if not deploy_result.get("success"):
                await execution_logger.log_ticket_warning(
                    ticket.id,
                    f"Local deploy failed: {deploy_result.get('error')}",
                    {"project": project.name}
                )
                return StepResult(success=False, output=f"Local deploy failed: {deploy_result.get('error')}")

            deploy_url = deploy_result.get("deploy_url", "")
            await execution_logger.log_ticket_info(
                ticket.id,
                f"Local deploy succeeded: {deploy_url}",
                {"project": project.name, "port": deploy_result.get("port")}
            )
            return StepResult(success=True, output=f"Deployed locally at {deploy_url}")

        except Exception as e:
            logger.error(f"Local deploy failed for ticket {ticket.id}: {e}")
            await execution_logger.log_ticket_warning(
                ticket.id, f"Local deploy failed: {e}", {}
            )
            return StepResult(success=False, output=f"Local deploy failed: {e}")

    async def _deploy_remote(
        self, db: AsyncSession, ticket: Ticket, project,
        commit_hash: str,
    ) -> StepResult:
        """Deploy via external CD service (production)."""
        from app.services.cd_client_service import cd_client

        try:
            env_vars = await self._resolve_api_env_vars(db, ticket, project.id)

            deploy_result = await cd_client.deploy(
                repo_url=project.repository_url,
                commit_hash=commit_hash,
                project_id=project.id,
                branch_name=project.repository_branch,
                env_vars=env_vars or None,
                project_name=project.name,
            )

            if deploy_result.get("error"):
                await execution_logger.log_ticket_warning(
                    ticket.id,
                    f"Deploy enqueue failed: {deploy_result['error']}",
                    {"project": project.name}
                )
                return StepResult(success=False, output=f"Deploy enqueue failed: {deploy_result['error']}")

            await execution_logger.log_ticket_info(
                ticket.id,
                f"Deploy enqueued to CD service",
                {"project": project.name, "result": deploy_result}
            )

            # Update deploy cache to in_progress so dashboard detects failure later
            try:
                from app.models.coolify_deploy_cache import CoolifyDeployCache
                existing = await db.execute(
                    sa_select(CoolifyDeployCache).where(
                        CoolifyDeployCache.project_id == project.id,
                        CoolifyDeployCache.environment == "dev",
                    )
                )
                cache = existing.scalar_one_or_none()
                if cache:
                    cache.deploy_status = "in_progress"
                else:
                    db.add(CoolifyDeployCache(
                        project_id=project.id,
                        environment="dev",
                        deploy_status="in_progress",
                    ))
                await db.commit()
            except Exception:
                pass  # Non-critical

            return StepResult(
                success=True,
                output=f"Deploy enqueued for {project.name}",
                app_uuid=deploy_result.get("coolify_app_uuid"),
            )

        except Exception as e:
            logger.error(f"Failed to enqueue deploy for ticket {ticket.id}: {e}")
            await execution_logger.log_ticket_warning(
                ticket.id, f"Deploy enqueue failed: {e}", {}
            )
            return StepResult(success=False, output=f"Deploy enqueue failed: {e}")

    async def _extract_apk(
        self, ticket_id: int, project_id: int,
        working_dir: str, commit_hash: str
    ) -> Optional[str]:
        """Copy built APK to builds/ directory after successful Flutter build. Returns APK path or None."""
        apk_source = Path(working_dir) / "build" / "app" / "outputs" / "flutter-apk" / "app-release.apk"
        if not apk_source.exists():
            await execution_logger.log_ticket_warning(
                ticket_id, "APK not found after build", {"expected": str(apk_source)}
            )
            return None

        dest_dir = Path("builds") / f"project_{project_id}"
        dest_dir.mkdir(parents=True, exist_ok=True)
        short_hash = commit_hash[:8]
        dest = dest_dir / f"app-debug-{short_hash}.apk"
        shutil.copy2(str(apk_source), str(dest))

        # Keep only the latest 5 APKs
        apks = sorted(dest_dir.glob("*.apk"), key=lambda f: f.stat().st_mtime, reverse=True)
        for old in apks[5:]:
            old.unlink(missing_ok=True)

        await execution_logger.log_ticket_info(
            ticket_id, f"APK extracted: {dest}", {"size_mb": round(dest.stat().st_size / 1024 / 1024, 1)}
        )
        return str(dest)

    async def _check_ensure_schema(self, ticket_id: int, working_dir: str) -> Optional[StepResult]:
        """Check that web projects include ensureSchema() with CREATE DATABASE in db.ts."""
        db_file = None
        for candidate in ["src/lib/db.ts", "src/lib/db.js", "lib/db.ts", "lib/db.js",
                          "api/src/lib/db.ts",       # TypeScript SPA + API / API only
                          "app/db.py"]:              # Python API (py_api)
            path = Path(working_dir) / candidate
            if path.exists():
                db_file = path
                break

        if not db_file:
            await execution_logger.log_ticket_info(ticket_id, "DB Schema Check: skipped (no db file found)", {})
            return None

        content = db_file.read_text()
        ts = db_file.as_posix().endswith("api/src/lib/db.ts")      # TypeScript template layout
        py = db_file.as_posix().endswith("app/db.py")              # Python template layout
        if "CREATE DATABASE" not in content and "ensureSchema" not in content:
            error_msg = (
                f"[CRITICAL] {db_file.relative_to(working_dir)}에 ensureSchema()가 없습니다.\n"
                f"CREATE DATABASE IF NOT EXISTS 로직이 반드시 필요합니다.\n"
                + ("TypeScript 템플릿(dasvador/project-default-ts)의 api/src/lib/db.ts 를 기준으로 되살리세요."
                   if ts else
                   "Python 템플릿(dasvador/project-default-py)의 app/db.py(ensure_schema)를 기준으로 되살리세요."
                   if py else "web_dev_guide.md의 lib/db.ts 예제를 그대로 사용하세요.")
            )
            await execution_logger.log_ticket_warning(ticket_id, "DB Schema Check: FAIL — ensureSchema missing", {})
            return StepResult(success=False, output=error_msg)

        # DB-init-on-boot advisory (non-blocking): ensureSchema()/boot seeds only
        # run when _doInit is invoked (lazy, on the first DB query). The supported
        # eager trigger is the PRE-BUILT public /api/health route (which calls
        # initDb) that the factory's post-deploy warm-up pings — NOT instrumentation.ts
        # (importing mysql2 there breaks the Next 14 build, #428/#429). Warn if the
        # health route is missing so a zero-traffic deploy's warm-up has a target.
        has_health_route = False
        for cand in ["src/app/api/health/route.ts", "app/api/health/route.ts",
                     "src/app/api/health/route.js", "app/api/health/route.js",
                     "api/src/routes/health.ts",     # TypeScript SPA + API / API only
                     "app/routes/health.py"]:        # Python API (py_api)
            hr = Path(working_dir) / cand
            if hr.exists() and ("initDb" in (t := hr.read_text()) or "init_db" in t):
                has_health_route = True
                break
        if not has_health_route:
            await execution_logger.log_ticket_warning(
                ticket_id,
                "DB Schema Check: warm-up advisory — public /api/health route (calling "
                "initDb) missing; the post-deploy warm-up may not trigger ensureSchema on "
                "a zero-traffic deploy. "
                + ("Restore api/src/routes/health.ts from the TypeScript template (dasvador/project-default-ts)."
                   if ts else
                   "Restore app/routes/health.py from the Python template (dasvador/project-default-py)."
                   if py else
                   "Add src/app/api/health/route.ts. See web_dev_guide.md. "
                   "(Do NOT use instrumentation.ts importing mysql2 — breaks the Next 14 build.)"),
                {},
            )
            await execution_logger.log_ticket_info(ticket_id, "DB Schema Check: PASS (/api/health missing)", {})
            return StepResult(success=True, output="ensureSchema found; /api/health warm-up route missing")

        await execution_logger.log_ticket_info(ticket_id, "DB Schema Check: PASS", {})
        return StepResult(success=True, output="ensureSchema + /api/health warm-up route found")

    async def _create_bug_ticket(
        self, db: AsyncSession, original_ticket: Ticket,
        step_name: str, error_output: str
    ) -> Optional[int]:
        """Create a bug ticket for test/build/review failures. Returns new ticket ID or None.
        Skips creation if an open Auto-Bug ticket already exists for the same project+step.
        Never creates Auto-Bug from another Auto-Bug (prevents infinite loop)."""
        try:
            # Prevent Auto-Bug chain reaction: don't create bug from bug
            if original_ticket.title and "[Auto-Bug]" in original_ticket.title:
                await execution_logger.log_ticket_info(
                    original_ticket.id,
                    f"Skipped Auto-Bug for {step_name} (original is already Auto-Bug, preventing chain)",
                    {}
                )
                return None

            # Check for existing open OR recent Auto-Bug tickets for same project + step
            from sqlalchemy import select as sa_select, func
            # Block if open (REGISTERED/PROCESSING) Auto-Bug exists
            existing_open = await db.execute(
                sa_select(func.count(Ticket.id))
                .where(Ticket.project_id == original_ticket.project_id)
                .where(Ticket.title.like(f"[Auto-Bug] {step_name} failure:%"))
                .where(Ticket.status.in_([TicketStatus.REGISTERED, TicketStatus.PROCESSING]))
            )
            if existing_open.scalar() > 0:
                await execution_logger.log_ticket_info(
                    original_ticket.id,
                    f"Skipped duplicate Auto-Bug for {step_name} (open ticket already exists)",
                    {}
                )
                return None

            truncated_output = error_output if error_output else "No output"

            bug_ticket = Ticket(
                title=f"[Auto-Bug] {step_name} failure: Ticket #{original_ticket.id}",
                description=(
                    f"## {step_name} Failure (Auto-generated)\n\n"
                    f"Original Ticket: #{original_ticket.id} - {original_ticket.title}\n\n"
                    f"### Error Output:\n```\n{truncated_output}\n```\n\n"
                    f"### Fix Required:\n{step_name} 실패를 수정해주세요."
                ),
                project_id=original_ticket.project_id,
                category=TicketCategory.BUG,
                status=TicketStatus.REGISTERED,
                recommended_model="opus",
                api_catalogs=original_ticket.api_catalogs,
            )
            db.add(bug_ticket)
            await db.flush()

            await execution_logger.log_ticket_info(
                original_ticket.id,
                f"Auto-created bug ticket #{bug_ticket.id} for {step_name} failure",
                {"bug_ticket_id": bug_ticket.id}
            )
            return bug_ticket.id

        except Exception as e:
            logger.error(f"Failed to create bug ticket for {step_name}: {e}")
            return None

    async def _detect_misplaced_admin_tables(self, ticket: Ticket, project) -> None:
        """admin(역방향 감지): 어드민(db_source 있음) 프로젝트의 자기 DB(p{admin}_db)에 **새로
        생긴 테이블** 중 **부모(소스) repo가 참조하는** 것을 찾는다 = '부모가 소비하는데 어드민
        DB에 잘못 생성된' 테이블(#2521 유형). 발견 시 어드민에 `[Admin] 데이터 소유권 점검`
        티켓을 만든다. 감지기 자체는 아무것도 고치지 않지만, 점검 티켓은 REGISTERED 라
        다른 티켓처럼 AI 실행기가 집어 간다 — 사람이 옮기는 게 아니다.

        - 비차단·자체 세션. 어드민 아님 / 체인 티켓 / 새 테이블 없음이면 no-op.
        - 첫 실행은 베이스라인만 확립. 참조 판정(clone/grep) 실패 시 플래그 안 함(거짓양성 회피).
        - 베이스라인은 오배치가 없을 때만 전진 → 오배치 테이블은 고쳐질 때까지 계속 감지(중복은
          열린 점검 티켓 dedup으로 방지).
        """
        import json
        from sqlalchemy import select as sa_select, func
        from app.models.database import async_session_maker
        from app.models.project import Project
        from app.models.ticket import Ticket as T, TicketStatus, TicketCategory
        from app.services import schema_registry_service

        source_id = getattr(project, "db_source_project_id", None)
        if not source_id:  # 어드민 아님
            return
        title = ticket.title or ""
        if any(tag in title for tag in ("[Source Schema]", "[Admin Sync]", "데이터 소유권 점검")):
            return

        current = await schema_registry_service.snapshot_struct(project.id)  # p{admin}_db
        if not current:
            return

        base_dir = _SCHEMA_SNAPSHOT_DIR
        os.makedirs(base_dir, exist_ok=True)
        base_path = os.path.join(base_dir, f"admin_own_p{project.id}.json")

        def _save_baseline():
            try:
                with open(base_path, "w", encoding="utf-8") as f:
                    json.dump(current, f, ensure_ascii=False, sort_keys=True)
            except Exception as e:  # noqa: BLE001
                logger.warning("admin own baseline 저장 실패 (p%d): %s", project.id, e)

        baseline = None
        if os.path.exists(base_path):
            try:
                with open(base_path, encoding="utf-8") as f:
                    baseline = json.load(f)
            except Exception:  # noqa: BLE001
                baseline = None
        if baseline is None:
            _save_baseline()  # 첫 실행: 베이스라인만
            return

        new_tables = sorted(set(current) - set(baseline))
        if not new_tables:
            return  # 새 테이블 없음(베이스라인 유지)

        # 부모(소스) repo가 참조하는 새 테이블 = 잘못 놓인 것
        async with async_session_maker() as db:
            src = (await db.execute(
                sa_select(Project).where(Project.id == source_id)
            )).scalars().first()
        if not src or not src.repository_url:
            _save_baseline()
            return

        referenced = await schema_registry_service.repo_references_tables(
            src.repository_url, src.repository_branch, new_tables
        )
        misplaced = sorted(referenced)
        if not misplaced:
            _save_baseline()  # 오배치 없음 → 전진
            return

        # 어드민에 점검 티켓 생성(같은 테이블로 열린 점검 티켓 있으면 스킵). 오배치가 남아 있는
        # 동안은 베이스라인 전진 안 함(고쳐질 때까지 감지 유지; 중복은 dedup으로 방지).
        async with async_session_maker() as db:
            for tbl in misplaced:
                existing = await db.execute(
                    sa_select(func.count(T.id))
                    .where(T.project_id == project.id)
                    .where(T.title.like(f"%데이터 소유권 점검%{tbl}%"))
                    .where(T.status.in_([TicketStatus.REGISTERED, TicketStatus.PROCESSING]))
                )
                if existing.scalar() > 0:
                    continue
                t = T(
                    title=f"[Admin] ⚠️ 데이터 소유권 점검: `{tbl}` (부모 #{source_id}가 참조)",
                    description=(
                        f"## 잘못 놓인 부모-소비 테이블 감지\n\n"
                        f"어드민 자기 DB(`p{project.id}_db`)에 새로 생긴 테이블 **`{tbl}`** 을 "
                        f"부모(소스) 프로젝트 **#{source_id}** 의 코드가 참조하고 있습니다. "
                        f"이 데이터는 부모가 소비하므로 **부모가 소유**해야 하는데 어드민 DB에 생성되어, "
                        f"부모 앱이 이 데이터를 읽지 못합니다(#2521 유형).\n\n"
                        f"## 권장 조치\n"
                        f"1. 부모(#{source_id})의 `lib/db.ts ensureSchema()`에 `{tbl}` 테이블을 추가(소유 이관) "
                        f"— 부모가 dev/prod 양쪽에서 생성.\n"
                        f"2. 어드민의 `{tbl}` CRUD를 `getPool()`→`getSourcePool()`로 전환(부모 DB 조회).\n"
                        f"3. 데이터 이관 후 어드민 자기 DB의 `{tbl}` 테이블 제거(`DROP TABLE IF EXISTS`, 어드민 DB에만).\n\n"
                        f"⚠️ SOURCE_DB(부모)에는 어드민이 DDL 금지 — 스키마 생성은 부모 프로젝트 티켓으로."
                    ),
                    project_id=project.id,
                    category=TicketCategory.SPEC,
                    status=TicketStatus.REGISTERED,
                    recommended_model="sonnet",
                )
                db.add(t)
                await db.flush()
                logger.info(
                    "[Admin 소유권점검] admin#%d 테이블 '%s' 오배치(부모 #%d 참조) → 점검 티켓 #%d",
                    project.id, tbl, source_id, t.id,
                )
            await db.commit()

    async def _propagate_schema_change_to_admins(self, ticket: Ticket, project) -> None:
        """admin: 이 프로젝트(소유자)의 DB 스키마가 바뀌면, 이 프로젝트를 DB 참조 대상으로
        삼는 어드민들에게 '[Admin Sync]' 티켓을 생성해 어드민 코드가 스키마를 따라가게 한다.

        - 비차단(best-effort): 실패해도 파이프라인을 막지 않는다(호출부에서 try/except).
          파이프라인의 트랜잭션과 분리하기 위해 **자체 세션**을 연다(이 부수작업의 commit이
          파이프라인의 미완 상태를 함께 커밋하지 않도록).
        - 체인 방지: [Admin Sync] 티켓이나 어드민 프로젝트 자신의 변경은 전파하지 않는다.
        - 감지: dev DB **구조 스냅샷**({table:{col:type}})을 베이스라인
          (data/schema_snapshots/p{id}.json)과 비교.
          (라이브 DB는 배포+warmup 이후 갱신되므로 변경은 다음 파이프라인 주기에 잡힐 수 있다 — 결국 동기화됨)
        - **트리거 조건(남발 방지)**: (a) 어드민을 깨뜨릴 수 있는 **파괴형 변경**(테이블/컬럼 삭제,
          컬럼 타입 변경)이고 AND (b) **바뀐 그 식별자(컬럼명/삭제된 테이블명)를 어드민이 실제로
          참조**할 때만 티켓 생성. 판정 단위가 테이블이면 어드민이 그 테이블을 언급하기만 해도
          무관한 컬럼 변경까지 전부 티켓이 된다(#3378·#3381·#3385 — 아래 트리거 주석 참조).
          추가형(테이블/컬럼 추가)·순서/인덱스 변경, 또는 어드민 미참조 테이블 변경은 티켓을 만들지 않는다
          (어드민은 패시브 레이어 — 매 티켓 SOURCE 스키마 주입 + 방어적 쿼리 — 로 자연 반영).
        - 중복 방지: 어드민에 열린 [Admin Sync]가 있으면 그 어드민은 스킵(보류).
        - **미전파 방지**: 열린 티켓으로 보류된 어드민이 하나라도 있으면 베이스라인을 ratchet하지 않는다.
          그래야 다음 주기에 (열린 티켓이 닫힌 뒤) 누적 변경분이 다시 잡힌다.
          (미참조로 스킵된 어드민은 '처리됨'이므로 전진을 막지 않는다)"""
        from sqlalchemy import select as sa_select, func
        from app.models.project import Project
        from app.models.database import async_session_maker

        # 체인 방지 (DB 접근 전 빠른 종료)
        if ticket.title and "[Admin Sync]" in ticket.title:
            return
        if getattr(project, "db_source_project_id", None):
            return

        async with async_session_maker() as db:
            # 의존 어드민이 없으면 즉시 종료(스키마 introspection 비용 회피)
            dep_result = await db.execute(
                sa_select(Project).where(
                    Project.db_source_project_id == project.id,
                    Project.is_active == True,  # noqa: E712
                )
            )
            dependents = dep_result.scalars().all()
            if not dependents:
                return

            # 현재 스키마(구조 스냅샷)
            from app.services import schema_registry_service
            current = await schema_registry_service.snapshot_struct(project.id)
            if not current:
                return

            import json
            base_dir = _SCHEMA_SNAPSHOT_DIR
            os.makedirs(base_dir, exist_ok=True)
            base_path = os.path.join(base_dir, f"p{project.id}.json")

            def _save_baseline():
                try:
                    with open(base_path, "w", encoding="utf-8") as f:
                        json.dump(current, f, ensure_ascii=False, sort_keys=True)
                except Exception as e:  # noqa: BLE001
                    logger.warning("schema baseline 저장 실패 (p%d): %s", project.id, e)

            baseline = None
            if os.path.exists(base_path):
                try:
                    with open(base_path, encoding="utf-8") as f:
                        baseline = json.load(f)
                except Exception:  # noqa: BLE001
                    baseline = None

            if baseline is None:
                _save_baseline()  # 첫 실행: 베이스라인만 확립(트리거 안 함)
                return

            changes = schema_registry_service.changed_tables(baseline, current)
            if not changes:
                return  # 변경 없음(순서/인덱스 변경 등 포함 — 무시)

            # 파괴형(어드민을 깨뜨릴 수 있는) 변경 **항목**만 후보. 전부 추가형이면 티켓 불필요 →
            # 베이스라인만 전진(어드민은 패시브 레이어로 다음 티켓에서 자연 반영).
            #
            # ⚠️ 판정 단위는 테이블이 아니라 **식별자(컬럼명 / 삭제된 테이블명)** 다. 테이블
            # 단위로 보면 어드민이 그 테이블을 한 줄이라도 언급하는 한 **어떤 컬럼이 바뀌어도**
            # 티켓이 나간다 — 실측(2026-08-16~17): p71 은 `elderly_persons` 에서 조인키
            # `assigned_user_id`·`id` 만 읽는데, 무관한 컬럼 5개(`contract_status` enum 축소,
            # `contract_date`·`contract_end_date`·`intake_requester`·`intake_memo` 삭제)
            # 변경으로 티켓 3건(#3378·#3381·#3385)이 발화해 전부 '고칠 것 없음'으로 끝났다
            # (두 건은 FAILED(no_code_change), 한 건은 가드를 통과하려고 테스트 어서션 2줄만
            # 커밋). 보존 로그 8일치에서 이 게이트가 무언가를 막은 적은 0회다.
            #
            # 어드민이 이름조차 쓰지 않는 컬럼은 삭제돼도 SQL 레벨에서 깨지지 않는다. 반대로
            # 어드민이 실제로 읽는 조인키가 바뀌면 그 식별자가 grep 에 걸려 그대로 발화한다.
            #
            # ⚠️ `SELECT *` 를 fail-safe 로 넣지 않은 이유(리뷰 #219): SQL 이 깨지는 경로는
            # **컬럼명이 문자열에 등장할 때뿐**이고, 그러면 grep 에 걸린다. 컬럼명을 한 번도
            # 쓰지 않는 완전 동적 접근(`row[변수]`)은 컬럼이 사라져도 SQL 이 안 깨지고 화면
            # 필드가 비는 것으로 나타나므로 Browser Test 층의 일이다.
            # {식별자: [(테이블, 요약줄), ...]} — 같은 컬럼명이 여러 테이블에 있으면 전부
            # 후보로 남긴다(안전한 방향 — 과발화).
            breaking_items = {}
            for t, info in changes.items():
                if not info["breaking"]:
                    continue
                # 파괴형인데 식별자가 비면 **테이블명으로 폴백**한다(=테이블 단위 판정으로
                # 되돌아간다). 여기서 조용히 건너뛰면 진짜 파괴형 변경이 소리 없이 사라지는데,
                # 그건 이 기능이 막으려는 것 자체다. 줄 내용은 그 테이블의 요약을 그대로 쓴다 —
                # "파괴형 변경: `t`" 같은 자체 문구를 쓰면 폴백이 탔을 때 **무엇이 바뀌었는지가
                # 티켓에서 사라진다**(리뷰 #219 M4).
                ids = info.get("breaking_ids") or {t: "\n".join(info["summary"])}
                for ident, line in ids.items():
                    breaking_items.setdefault(ident, []).append((t, line))
            if not breaking_items:
                _save_baseline()
                return

            created = 0
            deferred = 0  # 열린 [Admin Sync]로 보류된 어드민 수 (있으면 baseline 미전진)
            for admin in dependents:
                existing = await db.execute(
                    sa_select(func.count(Ticket.id))
                    .where(Ticket.project_id == admin.id)
                    .where(Ticket.title.like("[Admin Sync]%"))
                    .where(Ticket.status.in_([TicketStatus.REGISTERED, TicketStatus.PROCESSING]))
                )
                if existing.scalar() > 0:
                    deferred += 1
                    continue

                # 이 어드민이 실제로 참조하는 '파괴형 변경' 항목만 남김
                referenced = await schema_registry_service.referenced_source_identifiers(
                    admin, set(breaking_items)
                )
                hit_idents = sorted(set(breaking_items) & referenced)
                if not hit_idents:
                    logger.info(
                        "[Admin Sync] project#%d 파괴형 변경(%s)이지만 어드민 #%d 미참조 → 스킵",
                        project.id, ",".join(sorted(breaking_items)), admin.id,
                    )
                    continue

                # 티켓에는 **참조되는 항목의 줄만** 싣는다(테이블 요약 전체가 아니라).
                # 안 쓰는 컬럼까지 지시하면 그 부분은 다시 '고칠 것 없음'이 된다.
                hits = sorted(
                    (t, line) for i in hit_idents for (t, line) in breaking_items[i]
                )
                relevant = sorted({t for t, _ in hits})
                summary = "\n".join(line for _, line in hits)
                sync = Ticket(
                    title=f"[Admin Sync] #{project.id} 스키마 변경 → 어드민 갱신",
                    description=(
                        f"## 관리 대상 #{project.id}({project.name})의 DB 스키마가 변경되었습니다.\n\n"
                        f"아래는 **이 어드민이 실제로 참조하는 항목** 중 어드민 코드를 깨뜨릴 수 있는 변경입니다. "
                        f"관련 쿼리/폼/타입을 변경에 맞춰 갱신하세요. **기존 동작은 보존**하고, "
                        f"방어적으로(없는 컬럼/테이블이면 degrade) 작성하세요.\n\n"
                        f"### 스키마 변경\n```\n{summary}\n```\n"
                    ),
                    project_id=admin.id,
                    category=TicketCategory.SPEC,
                    status=TicketStatus.REGISTERED,
                    recommended_model="sonnet",
                )
                db.add(sync)
                await db.flush()
                created += 1
                logger.info(
                    "[Admin Sync] project#%d 파괴형 스키마 변경(%s / 참조 식별자 %s) → 어드민 #%d 티켓 #%d 생성",
                    project.id, ",".join(relevant), ",".join(hit_idents), admin.id, sync.id,
                )

            if created:
                await db.commit()
            # 열린 티켓으로 보류된 어드민이 없을 때만 baseline 전진.
            # (미참조로 스킵된 어드민은 '처리됨'이므로 전진을 막지 않는다)
            if deferred == 0:
                _save_baseline()


post_commit_pipeline = PostCommitPipeline()
