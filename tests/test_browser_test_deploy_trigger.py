"""배포가 살아난 직후 브라우저 테스트를 바로 태운다 — 폴링 유휴시간 제거.

실측(2026-08-12, project 70, PR #210 이후 배포완료→검수완료 6회):

    전파 3분 35초 + **유휴 5분 33초** + 실행 7분 04초 = 16분 11초

가운데 유휴(34%)는 앱이 이미 응답하는데 10분 주기 다음 tick 을 기다린 시간이다
(#3290 은 10:33:19 에 `/api/health` 200 을 받고 10:41:41 에 시작했다). 이 트리거가
없애는 건 그 구간뿐이고, **검수 횟수·판정 기준은 하나도 바뀌지 않는다** — 주기 자체를
줄이면 실패 루프의 opus 소모가 같은 배수로 늘어나므로(어제 #70: 14회 연속 실패) 그
길은 택하지 않았다.
"""
import asyncio
import inspect

import pytest

from app.services import deploy_warmup_service as dws
from app.services.browser_test_service import BrowserTestService


# ---------- 워밍업 → 트리거 ----------

class _FakeResponse:
    def __init__(self, status_code):
        self.status_code = status_code


class _FakeClient:
    """`/api/health` 에 고정 상태코드를 돌려주는 httpx.AsyncClient 대역."""

    def __init__(self, status_code=200, **kwargs):
        self._status_code = status_code

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, **kwargs):
        if self._status_code is None:
            raise ConnectionError("app not reachable")
        return _FakeResponse(self._status_code)


@pytest.fixture
def warmup_env(monkeypatch):
    """배포는 곧바로 finished, sleep 은 즉시 반환 — 실제 대기 없이 경로만 태운다."""
    import httpx

    from app.services.coolify_service import coolify_service

    async def _finished(app_uuid):
        return {"status": "finished"}

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(coolify_service, "get_latest_deployment", _finished)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    triggered = []

    from app.services.browser_test_service import browser_test_service

    monkeypatch.setattr(
        browser_test_service, "trigger_after_deploy", lambda pid: triggered.append(pid)
    )

    def _set_health(status_code):
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: _FakeClient(status_code, **kw)
        )

    _set_health(200)
    return triggered, _set_health


@pytest.mark.asyncio
async def test_pipeline_deploy_triggers_browser_test(warmup_env):
    """앱이 응답하기 시작한 그 순간이 검수를 시작할 수 있는 가장 이른 시점이다."""
    triggered, _ = warmup_env

    await dws.warmup_after_deploy(
        70, "minnanocare-jp", "app-uuid", "http://13.192.236.136:3070",
        trigger_browser_test=True,
    )

    assert triggered == [70]


@pytest.mark.asyncio
async def test_warmup_does_not_trigger_unless_asked(warmup_env):
    """⚠️ **기본값이 안전 방향이다** — 인자를 잊은 호출부는 검수가 꺼진 채로 태어난다.

    `environment: str = "dev"` 였다면 반대로 **켜진 채로** 태어난다. 그 방어는 "모든
    호출부가 문자열을 올바르게 넘긴다"에 걸리는데, 그건 지금 있는 호출부만 지켜지고
    앞으로 생길 호출부는 못 지킨다.
    """
    triggered, _ = warmup_env

    await dws.warmup_after_deploy(
        70, "minnanocare-jp", "app-uuid", "http://13.192.236.136:3070",
    )

    assert triggered == []


@pytest.mark.asyncio
async def test_unreachable_app_does_not_trigger(warmup_env):
    """닿지도 않는 앱을 검수하면 어제의 실패 모드(로그인 불가인 채 opus 소모)다.

    폴링이 안전망이므로 여기서 안 태워도 앱이 뜬 뒤 다음 tick 이 잡는다.
    """
    triggered, set_health = warmup_env
    set_health(None)  # 연결 자체가 안 됨

    await dws.warmup_after_deploy(
        70, "minnanocare-jp", "app-uuid", "http://13.192.236.136:3070",
        trigger_browser_test=True,
    )

    assert triggered == []


@pytest.mark.asyncio
async def test_trigger_failure_never_breaks_the_deploy(warmup_env, caplog):
    """트리거는 부가 기능이다 — 터져도 배포·워밍업 경로를 물고 넘어지면 안 된다."""
    triggered, _ = warmup_env
    from app.services.browser_test_service import browser_test_service

    def _boom(pid):
        raise RuntimeError("no event loop")

    browser_test_service.trigger_after_deploy = _boom  # monkeypatch 가 원복한다

    await dws.warmup_after_deploy(
        70, "minnanocare-jp", "app-uuid", "http://13.192.236.136:3070",
        trigger_browser_test=True,
    )  # 예외가 새어나오면 실패


def test_only_the_ticket_pipeline_opts_in():
    """자격이 있는 배포 경로는 **파이프라인 하나뿐**이다.

    수동 `/api/deploy/trigger` 는 dev·rc 를 모두 워밍업하는데,
      - rc 는 PROD RDS 를 쓴다 → E2E 가 운영 데이터에 테스트 행을 넣는다
      - 수동 dev 배포는 사람이 그 앱을 만지러 가는 순간이다 → `_cleanup_test_data`
        (`DELETE ... WHERE id > 스냅샷`)가 사람 행을 지운다(2026-08-10 실제 사고)
    게다가 측정된 이득(유휴 5분 33초)은 전부 파이프라인 경로에서 나온 것이다.
    """
    from app.api import deploy as deploy_api
    from app.services import post_commit_pipeline as pcp

    pipeline_src = inspect.getsource(pcp.PostCommitPipeline._spawn_deploy_warmup)
    assert "trigger_browser_test=True" in pipeline_src

    api_src = inspect.getsource(deploy_api)
    assert "trigger_browser_test=True" not in api_src, (
        "수동 배포 경로는 이 플래그를 켤 이유가 없다 — 기본값(False)에 기대야 한다"
    )


# ---------- 트리거는 순서만 앞당긴다 (게이트 우회 금지) ----------

@pytest.mark.asyncio
async def test_trigger_runs_the_same_path_narrowed_to_one_project(monkeypatch):
    svc = BrowserTestService()
    seen = {}

    async def _fake_eligible(only_project_id=None):
        seen["filter"] = only_project_id
        return []

    monkeypatch.setattr(svc, "_get_eligible_projects", _fake_eligible)

    assert await svc.run_once(only_project_id=70) == 0
    assert seen["filter"] == 70

    # 스케줄러 경로는 그대로 전수 스캔이다.
    await svc.run_once()
    assert seen["filter"] is None


# ---------- 게이트는 트리거 경로에도 실제로 걸린다 (행동 테스트) ----------

class _FakeProject:
    def __init__(self, pid, name):
        self.id = pid
        self.name = name
        self.is_active = True
        self.is_verified = False
        self.project_type = "web"
        self.repository_url = f"https://github.com/WooDangTT/{name}"
        self.repository_branch = "main"
        self.dev_domain = ""
        self.last_tested_commit = "abc1234"


class _FakeResult:
    """`_get_eligible_projects` 가 결과에서 꺼내는 세 가지 모양을 다 흉내낸다."""

    def __init__(self, value):
        self._value = value

    def scalars(self):
        return self

    def all(self):
        return self._value

    def scalar(self):
        return self._value

    def scalar_one_or_none(self):
        return self._value


class _FakeDb:
    """execute() 가 호출 순서대로 준비된 결과를 돌려준다.

    ⚠️ **statement 를 보지 않는다** — 그래서 이 대역으로는 `select` **쿼리 자체**가 거르는
    게이트(`is_active` / `is_verified == False` / `project_type == 'web'`)를 검증할 수
    없다. 루프 게이트만 검증된다. 쿼리 단계는 아래
    `test_query_stage_skip_*` 가 "프로젝트가 결과에 없는" 상황을 직접 만들어 덮는다
    (#215 리뷰 N1 — 그 구멍이 테스트에 안 보였던 이유).
    """

    def __init__(self, results):
        self._results = list(results)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, _stmt):
        return _FakeResult(self._results.pop(0))


def _wire_eligibility(monkeypatch, svc, *, blocking_failure=False, deploy_live=True):
    """`_get_eligible_projects` 의 외부 의존만 대역으로 바꾼다 — 판정 로직은 진짜다."""
    import app.models as models
    import app.services.failure_gate as failure_gate
    import app.services.file_storage_service as fss
    from app.services.coolify_service import coolify_service

    monkeypatch.setattr(
        fss, "FileStorageService",
        lambda: type("_S", (), {"get_setting": lambda self, k: "13.192.236.136"})(),
    )

    async def _apps():
        return [{"name": "jang2su-dev-p70", "status": "running:healthy", "uuid": "u70"}]

    monkeypatch.setattr(coolify_service, "list_project_apps", _apps)

    async def _finished_deployment(_uuid):
        return {"status": "finished"}

    # `_probe_stall` asks Coolify for the latest deployment; unmocked, that is a real
    # TCP connect to the Coolify host (30s timeout per test when the host is silent).
    monkeypatch.setattr(coolify_service, "get_latest_deployment", _finished_deployment)

    # 프로젝트 조회 → 진행 중 티켓 수 → 최신 티켓
    results = [[_FakeProject(70, "minnanocare-jp")], 0, None]
    monkeypatch.setattr(models, "async_session_maker", lambda: _FakeDb(results))

    async def _blocking(_db, _pid):
        return blocking_failure

    monkeypatch.setattr(failure_gate, "has_blocking_failure", _blocking)

    async def _noop(*a, **kw):
        return None

    async def _live(*a, **kw):
        return deploy_live

    monkeypatch.setattr(svc, "_auto_cancel_stale_browser_test_tickets", _noop)
    monkeypatch.setattr(svc, "_is_latest_deploy_live", _live)


@pytest.mark.asyncio
async def test_triggered_run_starts_a_test_when_every_gate_passes(monkeypatch):
    """대조군 — 게이트가 다 통과하면 실제로 검수가 시작된다(아래 두 테스트의 의미를 고정)."""
    svc = BrowserTestService()
    _wire_eligibility(monkeypatch, svc)

    started = []

    async def _fake_test(project_id, *a, **kw):
        started.append(project_id)

    monkeypatch.setattr(svc, "_test_project", _fake_test)

    assert await svc.run_once(only_project_id=70) == 1
    assert started == [70]


@pytest.mark.asyncio
async def test_triggered_run_is_stopped_by_a_blocking_failure(monkeypatch):
    """⚠️ 이 트리거의 유일한 위험은 '빨리 돌리려고 게이트를 건너뛰는 것'이다.

    소스 문자열 검사로는 못 잡는다 — `if only_project_id: 게이트 생략` 을 넣어도 문자열은
    전부 그대로 남는다. 그래서 게이트를 **실제로 세워두고** 검수가 시작되지 않는 것을 본다.
    `has_blocking_failure` 는 사람 호출(park, `fix_unverified`)을 포함하므로 가장 비싼
    오작동이기도 하다.
    """
    svc = BrowserTestService()
    _wire_eligibility(monkeypatch, svc, blocking_failure=True)

    started = []

    async def _fake_test(project_id, *a, **kw):
        started.append(project_id)

    monkeypatch.setattr(svc, "_test_project", _fake_test)

    assert await svc.run_once(only_project_id=70) == 0
    assert started == []


@pytest.mark.asyncio
async def test_triggered_run_is_stopped_when_the_deploy_is_not_live(monkeypatch):
    """워밍업이 200을 받았어도 배포 전파 게이트는 그대로다 — 커밋 불일치는 오탐을 만든다."""
    svc = BrowserTestService()
    _wire_eligibility(monkeypatch, svc, deploy_live=False)

    started = []

    async def _fake_test(project_id, *a, **kw):
        started.append(project_id)

    monkeypatch.setattr(svc, "_test_project", _fake_test)

    assert await svc.run_once(only_project_id=70) == 0
    assert started == []


@pytest.mark.asyncio
async def test_triggered_run_skips_a_project_already_under_test(monkeypatch):
    """스케줄러가 이미 돌리고 있으면 트리거는 겹쳐 태우지 않는다."""
    svc = BrowserTestService()
    _wire_eligibility(monkeypatch, svc)
    svc._testing_project_ids.add(70)

    started = []

    async def _fake_test(project_id, *a, **kw):
        started.append(project_id)

    monkeypatch.setattr(svc, "_test_project", _fake_test)

    assert await svc.run_once(only_project_id=70) == 0
    assert started == []


@pytest.mark.asyncio
async def test_a_no_op_trigger_is_logged(monkeypatch, caplog):
    """"트리거가 발화했다"와 "검수가 시작됐다"는 다른 사실이다 — 실측하려면 갈라야 한다."""
    import logging

    svc = BrowserTestService()

    async def _nothing(only_project_id=None):
        return []

    monkeypatch.setattr(svc, "_get_eligible_projects", _nothing)

    with caplog.at_level(logging.INFO):
        await svc._run_after_deploy(70)

    assert any("started nothing" in r.message for r in caplog.records)


# ---------- 헛방은 사유와 레벨을 함께 남긴다 (#211 후속) ----------

@pytest.mark.asyncio
async def test_benign_skip_carries_its_reason_at_info(monkeypatch, caplog):
    """헛방의 대부분은 정상이다 — 실측(2026-08-12 25분, 트리거 3회 중 2회).

    티켓이 연달아 들어오면 앞선 배포는 뜰 때쯤 이미 낡은 커밋이고, 그걸 검수하면 오탐이
    난다. 그걸 전부 WARNING 으로 올리면 진짜 이상한 상태가 같은 색에 묻힌다.
    """
    import logging

    svc = BrowserTestService()

    async def _nothing(only_project_id=None):
        svc._note_skip(70, "진행 중 티켓 2건")
        return []

    monkeypatch.setattr(svc, "_get_eligible_projects", _nothing)

    with caplog.at_level(logging.INFO):
        await svc._run_after_deploy(70)

    rec = [r for r in caplog.records if "started nothing" in r.message][0]
    assert rec.levelno == logging.INFO
    assert "진행 중 티켓 2건" in rec.getMessage()


@pytest.mark.asyncio
async def test_abnormal_skip_is_a_warning(monkeypatch, caplog):
    """사람이 볼 만한 상태(도메인 미도달 등)는 WARNING 으로 남는다."""
    import logging

    svc = BrowserTestService()

    async def _nothing(only_project_id=None):
        svc._note_skip(70, "dev 도메인에 닿지 않는다", benign=False)
        return []

    monkeypatch.setattr(svc, "_get_eligible_projects", _nothing)

    with caplog.at_level(logging.INFO):
        await svc._run_after_deploy(70)

    rec = [r for r in caplog.records if "started nothing" in r.message][0]
    assert rec.levelno == logging.WARNING


@pytest.mark.asyncio
async def test_unknown_reason_is_a_warning(monkeypatch, caplog):
    """사유를 모르면 WARNING — 사유를 안 남기는 새 게이트가 생겼다는 신호다."""
    import logging

    svc = BrowserTestService()

    async def _nothing(only_project_id=None):
        return []

    monkeypatch.setattr(svc, "_get_eligible_projects", _nothing)

    with caplog.at_level(logging.INFO):
        await svc._run_after_deploy(70)

    rec = [r for r in caplog.records if "started nothing" in r.message][0]
    assert rec.levelno == logging.WARNING
    assert "사유 미기록" in rec.getMessage()


@pytest.mark.asyncio
async def test_stale_reason_is_not_inherited(monkeypatch, caplog):
    """지난 사이클의 사유가 남아 다음 헛방을 잘못 설명하면 안 된다."""
    import logging

    svc = BrowserTestService()
    svc._note_skip(70, "지난번 사유")

    async def _nothing(only_project_id=None):
        return []

    monkeypatch.setattr(svc, "_get_eligible_projects", _nothing)

    with caplog.at_level(logging.INFO):
        await svc._run_after_deploy(70)

    rec = [r for r in caplog.records if "started nothing" in r.message][0]
    assert "지난번 사유" not in rec.getMessage()


def _wire_query_stage(monkeypatch, svc, project_row):
    """자격 **쿼리**가 그 프로젝트를 안 돌려주는 상황 — 루프에는 들어오지 못한다."""
    import app.models as models
    import app.services.file_storage_service as fss
    from app.services.coolify_service import coolify_service

    monkeypatch.setattr(
        fss, "FileStorageService",
        lambda: type("_S", (), {"get_setting": lambda self, k: "13.192.236.136"})(),
    )

    async def _apps():
        return [{"name": "jang2su-dev-p70", "status": "running:healthy", "uuid": "u70"}]

    monkeypatch.setattr(coolify_service, "list_project_apps", _apps)
    # 1) 자격 쿼리 → 빈 결과   2) 사유 조회(PK) → 프로젝트 행
    monkeypatch.setattr(
        models, "async_session_maker", lambda: _FakeDb([[], project_row])
    )


@pytest.mark.asyncio
async def test_query_stage_skip_is_explained_not_flagged(monkeypatch, caplog):
    """⚠️ 쿼리 단계에서 걸러진 프로젝트는 `_note_skip` 을 부를 자리가 없다.

    그대로 두면 "사유 미기록"(= 사유를 안 남기는 새 게이트가 생겼다는 신호) WARNING 이
    떠서 **결함이 없는 상황을 결함으로 가리킨다**. 도달 경로가 실제로 있다: 앞선 폴링
    검수가 파이프라인의 `is_verified=False` 리셋보다 뒤에 통과하면 트리거 시점엔 True 고,
    그 검수가 이미 끝났으면 `_testing_project_ids` 그물에도 안 걸린다(#215 리뷰 N1).
    """
    import logging

    svc = BrowserTestService()
    verified = _FakeProject(70, "minnanocare-jp")
    verified.is_verified = True
    _wire_query_stage(monkeypatch, svc, verified)

    with caplog.at_level(logging.INFO):
        await svc._run_after_deploy(70)

    rec = [r for r in caplog.records if "started nothing" in r.message][0]
    assert rec.levelno == logging.INFO, "정상 상황을 WARNING 으로 올리면 안 된다"
    assert "이미 검수완료" in rec.getMessage()
    assert "사유 미기록" not in rec.getMessage()


@pytest.mark.asyncio
async def test_query_stage_skip_still_warns_when_it_should(monkeypatch, caplog):
    """비활성/비-web 은 트리거가 애초에 오지 말았어야 할 프로젝트다 — WARNING 유지."""
    import logging

    svc = BrowserTestService()
    inactive = _FakeProject(70, "minnanocare-jp")
    inactive.is_active = False
    _wire_query_stage(monkeypatch, svc, inactive)

    with caplog.at_level(logging.INFO):
        await svc._run_after_deploy(70)

    rec = [r for r in caplog.records if "started nothing" in r.message][0]
    assert rec.levelno == logging.WARNING
    assert "비활성" in rec.getMessage()


@pytest.mark.asyncio
async def test_pre_query_early_returns_also_explain_themselves(monkeypatch, caplog):
    """⚠️ 쿼리보다 **앞선** early return 도 사유를 남겨야 한다.

    `dev_server_ip` 미설정 / running 인 dev 앱 전무 — 둘 다 비정상이라 WARNING 은 맞지만,
    사유가 없으면 문구가 원인(설정·인프라) 대신 **코드 결함**을 가리킨다(#215 리뷰 잔가지 2).
    """
    import logging

    import app.services.file_storage_service as fss
    from app.services.coolify_service import coolify_service

    svc = BrowserTestService()
    monkeypatch.setattr(
        fss, "FileStorageService",
        lambda: type("_S", (), {"get_setting": lambda self, k: ""})(),
    )

    with caplog.at_level(logging.INFO):
        await svc._run_after_deploy(70)
    rec = [r for r in caplog.records if "started nothing" in r.message][0]
    assert rec.levelno == logging.WARNING
    assert "dev_server_ip" in rec.getMessage()
    assert "사유 미기록" not in rec.getMessage()

    # running 인 dev 앱이 하나도 없는 경우
    caplog.clear()
    monkeypatch.setattr(
        fss, "FileStorageService",
        lambda: type("_S", (), {"get_setting": lambda self, k: "13.192.236.136"})(),
    )

    async def _no_apps():
        return []

    monkeypatch.setattr(coolify_service, "list_project_apps", _no_apps)

    with caplog.at_level(logging.INFO):
        await svc._run_after_deploy(70)
    rec = [r for r in caplog.records if "started nothing" in r.message][0]
    assert rec.levelno == logging.WARNING
    assert "dev 앱이 하나도 없다" in rec.getMessage()


def test_query_stage_and_loop_reasons_are_mutually_exclusive():
    """⚠️ 두 사유 경로는 **구조적으로 배타적**이라 덮어쓰기 경합이 없다.

    쿼리 단계 기록은 `not any(p.id == only_project_id ...)` 가드 뒤에 있으므로, 그
    프로젝트가 루프에 **없을 때만** 돈다. 그래서 `setdefault` 류의 우선순위 장치가 필요
    없다 — 필요해지는 순간(가드가 사라지는 순간) 이 테스트가 걸린다(#215 리뷰 잔가지 1).
    """
    src = inspect.getsource(BrowserTestService._get_eligible_projects)
    assert "not any(" in src and "_note_query_stage_skip" in src
    guard = src[src.index("_note_query_stage_skip") - 300:src.index("_note_query_stage_skip")]
    assert "only_project_id is not None and not any(" in guard


@pytest.mark.asyncio
async def test_loop_gate_records_its_specific_reason(monkeypatch):
    """루프에 들어온 프로젝트는 그 게이트의 구체적 사유가 남아야 한다."""
    svc = BrowserTestService()
    _wire_eligibility(monkeypatch, svc, blocking_failure=True)

    async def _fake_test(project_id, *a, **kw):
        pass

    monkeypatch.setattr(svc, "_test_project", _fake_test)
    await svc.run_once(only_project_id=70)

    reason, _benign = svc._skip_reasons[70]
    assert reason == "차단 중인 실패 티켓"


def test_every_silent_gate_records_a_reason():
    """⚠️ 게이트가 늘어날 때 사유를 안 남기면 헛방이 다시 설명 불가가 된다.

    `continue` 로 프로젝트를 버리는 자리는 전부 `_note_skip` 이나 자체 로그를 가져야 한다.
    """
    import re

    src = inspect.getsource(BrowserTestService._get_eligible_projects)
    body = src[src.index("for project in projects:"):]
    blocks = body.split("continue")
    # 첫 블록은 `only_project_id` 필터(사유가 필요 없다 — 애초에 대상이 아니다)
    for block in blocks[1:-1]:
        assert "_note_skip" in block or "logger." in block, (
            f"사유 없이 건너뛰는 게이트가 있다:\n{block[-300:]}"
        )


def test_trigger_is_fire_and_forget_and_strong_reffed():
    """테스트는 최대 45분(phase timeout)이라 태스크가 GC 되면 중간에 끊긴다.

    그리고 배포 경로를 블로킹하면 안 되므로 await 하지 않는다.
    """
    src = inspect.getsource(BrowserTestService.trigger_after_deploy)
    assert "create_task" in src
    assert "_deploy_trigger_tasks.add" in src
    assert "add_done_callback" in src
    # 루프가 없는 동기 컨텍스트(테스트 등)에서는 조용히 no-op.
    assert "RuntimeError" in src


def test_duplicate_run_claim_stays_conditional():
    """⚠️ "중복 실행 불가"는 **슬롯이 남아 있는 한**만 참이다.

    `_test_project` 는 세마포어를 잡은 뒤 검사·추가하고 그 사이에 await 가 없어 동시
    진입은 막힌다. 하지만 `MAX_CONCURRENT_TESTS` 가 포화면 두 번째 코루틴은 acquire 에서
    yield 하고, 깨어났을 때 첫 실행이 이미 discard 한 뒤라면 한 번 더 돈다. 실해는
    "검수 1회 더"라 막지 않았으므로, 최소한 단정을 조건부로 적어 둔다.
    """
    src = inspect.getsource(BrowserTestService.trigger_after_deploy)
    assert "슬롯이 남아 있는 한" in src
    assert "MAX_CONCURRENT_TESTS" in src


def test_warmup_calls_trigger_only_after_the_app_answered():
    """구조 고정: 트리거는 `reached` 판정 뒤에 있어야 한다(살아 있음의 증거)."""
    src = inspect.getsource(dws.warmup_after_deploy)
    assert "if reached and trigger_browser_test:" in src
    assert src.index("trigger_after_deploy") > src.index("health_ok = True")
