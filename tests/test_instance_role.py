"""어떤 잡이 어느 인스턴스에서 도는가 — 스케줄러 중복을 막는 분할을 못박는다.

PR #14 가 티켓 큐를 여러 인스턴스가 나눠 갖게 만들었지만, 큐 **주변의 잡들**은 그대로였다.
인스턴스마다 APScheduler 가 도니 Immune 모니터와 코드 리뷰는 **티켓을 두 번 발행**하고,
브라우저 테스트는 같은 앱에 E2E 를 두 번 돌리고, CI 워커는 같은 커밋에 CI 요청을 두 번 만든다.

그래서 분할은 부하 분산이 아니라 **멱등성** 기준이다:

- 큐 펌프(`ticket_executor`)는 **모든 워커**가 돌려야 한다 — 안 돌면 그 워커는 일을 못 받는다.
- 싱글턴 잡은 **플리트 전체에서 한 번**만 발화해야 한다(티켓·빌드를 만든다).
- 로컬 청소는 **각자 자기 디스크**를 쓸어야 한다 — 스케줄러에게 맡기면 워커의 임시물이 영영 쌓인다.

이 파일은 그 세 집합을 잡 id 단위로 고정한다. 새 잡을 엉뚱한 그룹에 넣으면 빨개진다.
"""
import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import instance_role, sandbox_runner

ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------ role parsing ----

def test_default_is_all_so_a_single_instance_behaves_as_before():
    assert instance_role.instance_role({}) == "all"
    assert instance_role.runs_queue_jobs({}) and instance_role.runs_singleton_jobs({})


@pytest.mark.parametrize("value,expected", [
    ("worker", "worker"), ("scheduler", "scheduler"), ("ALL", "all"), (" worker ", "worker"),
])
def test_role_parsing_is_forgiving(value, expected):
    assert instance_role.instance_role({"FACTORY_ROLE": value}) == expected


def test_an_unknown_role_falls_back_to_all_rather_than_running_nothing():
    """오타 하나로 큐도 크론도 안 도는 인스턴스가 생기는 것이 최악이다."""
    assert instance_role.instance_role({"FACTORY_ROLE": "sheduler"}) == "all"


def test_worker_runs_the_queue_but_not_the_singletons():
    env = {"FACTORY_ROLE": "worker"}
    assert instance_role.runs_queue_jobs(env) is True
    assert instance_role.runs_singleton_jobs(env) is False


def test_scheduler_runs_the_singletons_but_not_the_queue():
    env = {"FACTORY_ROLE": "scheduler"}
    assert instance_role.runs_queue_jobs(env) is False
    assert instance_role.runs_singleton_jobs(env) is True


def test_local_housekeeping_is_never_gated():
    for role in ("all", "worker", "scheduler"):
        assert instance_role.runs_local_jobs({"FACTORY_ROLE": role}) is True


def test_describe_names_what_this_process_does():
    assert "ticket queue" in instance_role.describe({"FACTORY_ROLE": "worker"})
    assert "singleton jobs" in instance_role.describe({"FACTORY_ROLE": "scheduler"})
    assert "local housekeeping" in instance_role.describe({"FACTORY_ROLE": "worker"})


# ------------------------------------------------------------------ the partition ----

QUEUE_JOBS = {"ticket_executor", "ci_worker"}
LOCAL_JOBS = {"subprocess_tmp_cleanup", "fleet_heartbeat", "ci_orphan_sweep"}
SINGLETON_JOBS = {
    "claude_health_check", "immune_system",
    # restarts the factory on merged factory PRs — two would each restart it
    "factory_apply",
    "code_review", "question_attachment_cleanup", "chat_attachment_cleanup", "snapshot_ref_sweep",
    "question_watchdog",
    # verifies open factory PRs and comments on them — two would comment twice
    "factory_verify",
    # the semantic index has one writer (Chroma's SQLite store)
    "semantic_index_sync",
    # judges lesson pairs and merges them — two would judge (and pay for) the same pairs twice
    "lesson_merge",
    # archives idle lessons — one writer, after the merge
    "lesson_archive",
    # browser_test runs in local mode too (it tests the local deployments);
    # prod_health_monitor is additionally gated by CD_MODE (Coolify)
    "browser_test",
}


def _jobs_for(monkeypatch, role):
    monkeypatch.setenv("FACTORY_ROLE", role)
    monkeypatch.setenv("CD_MODE", "local")     # keeps Coolify-only jobs (prod health) out of the comparison
    monkeypatch.setenv("FACTORY_SEMANTIC_SEARCH", "on")   # conftest turns it off; registering runs nothing
    from app.services.scheduler import scheduler, setup_scheduler
    scheduler.remove_all_jobs()
    setup_scheduler()
    ids = {j.id for j in scheduler.get_jobs()}
    scheduler.remove_all_jobs()
    return ids


def test_a_worker_registers_the_queue_and_its_own_housekeeping_only(monkeypatch):
    assert _jobs_for(monkeypatch, "worker") == QUEUE_JOBS | LOCAL_JOBS


def test_a_scheduler_registers_the_singletons_and_housekeeping_but_not_the_queue(monkeypatch):
    got = _jobs_for(monkeypatch, "scheduler")
    assert got == SINGLETON_JOBS | LOCAL_JOBS
    assert "ticket_executor" not in got


def test_all_is_the_union_so_a_single_instance_loses_nothing(monkeypatch):
    assert _jobs_for(monkeypatch, "all") == QUEUE_JOBS | LOCAL_JOBS | SINGLETON_JOBS


def test_no_job_belongs_to_two_groups(monkeypatch):
    """워커와 스케줄러가 같은 잡을 둘 다 등록하면 분할이 무의미하다."""
    worker = _jobs_for(monkeypatch, "worker")
    sched = _jobs_for(monkeypatch, "scheduler")
    assert worker & sched == LOCAL_JOBS       # 겹치는 것은 의도된 로컬 청소뿐


def test_the_ci_worker_is_a_queue_job_now_that_it_claims_atomically(monkeypatch):
    """조건부 UPDATE + 임대(ci_claim.py)가 들어간 뒤로 파이프라인은 모든 워커에 퍼진다 —
    빌드 용량이 인스턴스 수와 함께 늘어난다."""
    assert "ci_worker" in _jobs_for(monkeypatch, "worker")
    assert "ci_worker" not in _jobs_for(monkeypatch, "scheduler")


# ------------------------------------------------------------------ shared-host safety ----

def test_live_claims_sql_only_matches_an_unexpired_processing_claim():
    from app.services import ticket_claim
    sql = ticket_claim.LIVE_CLAIMS_SQL
    assert "status = 'PROCESSING'" in sql
    assert "lease_expires_at > NOW()" in sql


def test_live_claimed_ids_are_returned_as_ints():
    import asyncio
    from app.services import ticket_claim

    class _DB:
        async def execute(self, stmt, params=None):
            return SimpleNamespace(fetchall=lambda: [(7,), ("9",)])

    got = asyncio.new_event_loop().run_until_complete(ticket_claim.live_claimed_ticket_ids(_DB()))
    assert got == {7, 9}


def test_a_failed_live_claim_read_skips_nothing_instead_of_blocking_startup():
    import asyncio
    from app.services import ticket_claim

    class _DB:
        async def execute(self, stmt, params=None):
            raise RuntimeError("no such column: lease_expires_at")

    got = asyncio.new_event_loop().run_until_complete(ticket_claim.live_claimed_ticket_ids(_DB()))
    assert got == set()


def test_sandbox_containers_carry_the_worker_that_made_them(monkeypatch):
    monkeypatch.setenv("FACTORY_WORKER_ID", "worker-A")
    cfg = sandbox_runner.SandboxConfig.from_env({"FACTORY_SANDBOX_MODE": "docker"})
    spec = sandbox_runner.wrap_phase(command=["claude"], cwd="/tmp/ticket_1", env={},
                                     phase_name="execute_ticket", ticket_id=1, config=cfg)
    assert "factory.worker=worker-A" in spec.command


def test_the_reap_sweep_is_scoped_to_this_worker_by_default(monkeypatch):
    """옛 동작(라벨 전체 스윕)은 같은 호스트의 형제 인스턴스가 돌리는 티켓 컨테이너를 죽인다."""
    src = (ROOT / "app" / "services" / "sandbox_runner.py").read_text(encoding="utf-8")
    fn = src[src.index("async def reap_all("):]
    fn = fn[:fn.index("\n\n\n")] if "\n\n\n" in fn else fn
    assert "all_workers" in fn and "worker_label()" in fn


# ------------------------------------------------------------------ startup wiring ----

def _lifespan_source(name: str = "lifespan") -> str:
    tree = ast.parse((ROOT / "app" / "main.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return ast.get_source_segment((ROOT / "app" / "main.py").read_text(encoding="utf-8"), node)
    raise AssertionError(f"{name} not found")


def test_the_startup_workspace_sweep_skips_live_claims():
    """이 인자가 없으면 기동 청소가 형제 인스턴스의 **실행 중인** 클론을 지운다."""
    src = _lifespan_source("_recover_host_wide_state")
    assert "live_claimed_ticket_ids" in src
    assert "cleanup_all_workspaces(skip_ticket_ids=_live)" in src


def test_host_wide_startup_recovery_is_the_host_owners_job():
    """워커(오토스케일러가 수시로 띄우고 내리는)가 기동마다 스케줄러의 Playwright 를 pkill 하고,
    스케줄러가 서빙 중인 질문·사양서·RAG 를 FAILED 로 만들고, 형제의 클론을 지우던 것을 막는다."""
    src = _lifespan_source()
    helper = _lifespan_source("_recover_host_wide_state")
    for moved in ("recover_stuck_questions", "recover_stuck_specs", "recover_stuck_sources",
                  "recover_stuck_designs", "cleanup_all_workspaces", "cleanup_orphan_processes",
                  "reset_interrupted_tests"):
        assert moved in helper, moved
    startup = src[:src.index("yield")]
    assert "cleanup_orphan_processes" not in startup and "recover_stuck_questions" not in startup
    call = startup.index("await _recover_host_wide_state()")
    assert "if _host_owner:" in startup[startup.rindex("\n", 0, call - 30) - 40:call]
    assert "reset_prompt_only_dir() if _host_owner else 0" in startup


def test_the_shutdown_sweep_is_the_host_owners_and_skips_every_live_claim():
    src = _lifespan_source()
    shutdown = src[src.index("yield"):]
    sweep = shutdown.index("cleanup_all_workspaces(skip_ticket_ids=in_flight)")
    assert "if _owns_host():" in shutdown[:sweep]
    assert "live_claimed_ticket_ids" in shutdown[:sweep]


def test_the_ci_worker_start_is_behind_the_queue_gate():
    """CI 워커는 큐 그룹이다 — 스케줄러 전용 인스턴스는 시작하지 않는다. 그 안의 TESTING 복구는
    자기(또는 만료된) 클레임만 건드리므로 형제의 파이프라인을 되돌리지 않는다."""
    src = _lifespan_source()
    start = src.index("await ci_worker.start()")
    gate = src.rindex("if runs_queue_jobs():", 0, start)
    assert gate < start
    # and the gate must be close by, not a coincidental earlier branch
    assert src[gate:start].count("\n") < 10
