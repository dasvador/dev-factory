"""Playwright 산출물은 실행 전용 디렉터리에 격리한다 — 이름을 맞히려 하지 않는다.

실측(2026-08-12, CLI 트랜스크립트 1,965세션, `~/.claude/projects/…--prompt-only`):

- `_prompt_only` 에 파일을 만드는 주체는 **Playwright 뿐**이다(`Write` 툴 호출 0건).
- 에이전트는 파일명을 **직접 짓는다** — `interview-section.png`, `weekly-plan-tab.png`,
  `contract-modal-scrolled.png` … 고유 이름 **225개 중** 옛 정리 규칙
  (`screenshot*`/`snapshot*` 접두사)에 걸리는 건 **3개**뿐이었다.
- 스크린샷 39건 중 **18건은 파일명을 아예 안 넘겨** MCP 가 `.playwright-mcp/` 디렉터리에
  `page-<ISO8601>.png` + `.yml` 로 쌓는다 — 최상위 파일만 보던 옛 규칙은 통째로 놓쳤다.

결과: 10분마다 도는 정리가 사실상 아무것도 못 걷었고, 비어 있어야 할 공용 cwd 가 기동
사이에 계속 커졌다(기동 스윕 실측: 08-11 190개, 08-12 36개/17시간).

고치는 방향은 규칙을 하나 더 얹는 게 아니라 **경로를 격리**하는 것이다. 에이전트가
넘기는 파일명이 항상 상대경로라서(`{"filename":"interview-section.png"}`) `--output-dir`
가 그대로 먹는다.
"""
import inspect
import json
import tempfile
from pathlib import Path

import app.services.browser_test_service as browser_test_module
from app.services.browser_test_service import BrowserTestService, browser_test_service


# ---------- 격리 (원인 제거) ----------

def test_mcp_config_pins_a_per_run_output_dir():
    """`--output-dir` 이 없으면 산출물이 공용 prompt-only cwd 로 떨어진다."""
    src = inspect.getsource(BrowserTestService._test_project)
    assert '"--output-dir"' in src
    assert "mkdtemp" in src, "실행 전용 디렉터리여야 한다(공용 위치를 재사용하면 같은 문제)"
    # 끝나면 통째로 처분한다 — 이름을 알 필요가 없다(버리든 보존하든 디렉터리 단위다).
    assert "_finish_artifact_dir(artifact_dir" in src


def test_artifact_dir_is_removed_even_with_agent_named_files(tmp_path):
    """실행 디렉터리 삭제는 파일명과 무관해야 한다(그게 격리의 요점이다)."""
    run_dir = tmp_path / "bt_artifacts_70_x"
    run_dir.mkdir()
    (run_dir / "interview-section.png").write_bytes(b"x")
    (run_dir / "page-2026-08-12T02-32-41-138Z.yml").write_text("x")
    (run_dir / ".playwright-mcp").mkdir()

    BrowserTestService._remove_artifact_dir(run_dir)

    assert not run_dir.exists()


def test_removing_the_artifact_dir_never_raises(tmp_path):
    """정리는 부가 작업이다 — 검수 결과를 물고 넘어지면 안 된다."""
    BrowserTestService._remove_artifact_dir(None)
    BrowserTestService._remove_artifact_dir(tmp_path / "does-not-exist")


# ---------- 고아 실행 디렉터리 회수 (재시작이 실행 중에 걸린 경우) ----------

def test_orphan_run_dirs_are_reclaimed_at_startup(tmp_path, monkeypatch):
    """⚠️ 실행 디렉터리는 `finally` 에서만 지워진다 — 재시작이 실행 중에 걸리면 남는다.

    종전엔 산출물이 공용 `_prompt_only` 로 샜고 그건 기동 스윕이 걷었다. 격리하면서
    새는 자리를 옮겼으니 회수기도 따라와야 한다(옮기기만 하면 회수 주체가 없어진다).
    """
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    orphan = tmp_path / f"{BrowserTestService._ARTIFACT_DIR_PREFIX}70_abc"
    orphan.mkdir()
    (orphan / "interview-section.png").write_bytes(b"x")
    (tmp_path / f"{BrowserTestService._ARTIFACT_DIR_PREFIX}91_def").mkdir()

    assert browser_test_service.cleanup_orphan_artifact_dirs() == 2
    assert not orphan.exists()


def test_orphan_sweep_touches_nothing_else_in_temp(tmp_path, monkeypatch):
    """temp 루트는 남의 물건이 가득한 공용 공간이다 — 우리 접두사만 지운다.

    실측(alpha /tmp): 살아 있는 jest 캐시 `jest_rs`(1.7G), Claude CLI 런타임
    `claude-1000`, 사람이 만든 클론들이 같은 자리에 있다.
    """
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    (tmp_path / "jest_rs").mkdir()
    (tmp_path / "claude-1000").mkdir()
    (tmp_path / "mc70").mkdir()
    (tmp_path / f"{BrowserTestService._ARTIFACT_DIR_PREFIX}70_x").mkdir()
    keep_file = tmp_path / f"{BrowserTestService._ARTIFACT_DIR_PREFIX}not_a_dir"
    keep_file.write_text("파일은 건드리지 않는다")

    assert browser_test_service.cleanup_orphan_artifact_dirs() == 1
    assert (tmp_path / "jest_rs").exists()
    assert (tmp_path / "claude-1000").exists()
    assert (tmp_path / "mc70").exists()
    assert keep_file.exists()


def test_orphan_sweep_is_wired_into_startup():
    """회수기는 '일회성 회수는 startup 에' 관용구 자리에 있어야 한다."""
    from app import main as app_main

    # host-wide startup recovery runs from the host-owner helper (app/main.py)
    src = inspect.getsource(app_main._recover_host_wide_state)
    assert "await _recover_host_wide_state()" in inspect.getsource(app_main.lifespan)
    assert "cleanup_orphan_artifact_dirs()" in src
    assert src.index("cleanup_orphan_artifact_dirs") > src.index("cleanup_legacy_artifacts")


def test_orphan_sweep_never_raises(monkeypatch):
    """기동 경로다 — 회수 실패가 서버를 못 띄우게 하면 안 된다."""
    def _boom():
        raise OSError("temp root gone")

    monkeypatch.setattr("tempfile.gettempdir", _boom)
    assert browser_test_service.cleanup_orphan_artifact_dirs() == 0


def test_run_dir_prefix_is_shared_by_creator_and_reclaimer():
    """접두사가 두 곳에 복사되면 회수기가 조용히 아무것도 못 걷는다."""
    creator = inspect.getsource(BrowserTestService._test_project)
    assert "_ARTIFACT_DIR_PREFIX" in creator
    # 부정 assert 는 f-string 사본(`f"bt_artifacts_{project_id}_"`)까지 잡아야 한다 —
    # 따옴표를 붙여 검사하면 그 형태를 놓쳐 실효가 없다(#214 리뷰).
    assert "bt_artifacts_" not in creator, "접두사를 하드코딩한 사본이 생겼다"


def test_reclaim_count_reflects_what_was_actually_removed(tmp_path, monkeypatch):
    """`rmtree(ignore_errors=True)` 는 실패해도 조용하다 — 세기 전에 사라졌는지 본다.

    안 그러면 "N개 회수" 로그가 하나도 못 지운 상태와 구별되지 않는다(#214 리뷰).
    """
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    (tmp_path / f"{BrowserTestService._ARTIFACT_DIR_PREFIX}70_x").mkdir()
    (tmp_path / f"{BrowserTestService._ARTIFACT_DIR_PREFIX}71_y").mkdir()

    monkeypatch.setattr("shutil.rmtree", lambda *a, **kw: None)   # 조용히 실패
    assert browser_test_service.cleanup_orphan_artifact_dirs() == 0


# ---------- 백스톱 sweep (이름이 아니라 확장자) ----------

def test_sweep_collects_what_the_old_prefix_rule_missed(tmp_path):
    """옛 규칙이 놓치던 3종을 전부 걷는지 — 에이전트 작명 / 자동 작명 / 중첩 디렉터리."""
    (tmp_path / "interview-section.png").write_bytes(b"x")      # 에이전트 작명
    (tmp_path / "weekly-plan-tab.png").write_bytes(b"x")
    (tmp_path / "page-2026-08-12T02-32-41-138Z.yml").write_text("x")
    nested = tmp_path / ".playwright-mcp"                        # MCP 자동 생성
    nested.mkdir()
    (nested / "page-1.png").write_bytes(b"x")

    removed = BrowserTestService._sweep_artifacts(tmp_path)

    assert removed == 4  # png 2 + yml 1 + 디렉터리 1
    assert not nested.exists()
    assert not list(tmp_path.glob("*.png"))
    assert not list(tmp_path.glob("*.yml"))


def test_sweep_leaves_non_artifacts_alone(tmp_path):
    """공용 디렉터리라 해도 산출물이 아닌 확장자는 건드리지 않는다."""
    (tmp_path / "notes.md").write_text("keep")
    (tmp_path / "data.json").write_text("{}")
    (tmp_path / "report.txt").write_text("keep")

    assert BrowserTestService._sweep_artifacts(tmp_path) == 0
    assert (tmp_path / "notes.md").exists()
    assert (tmp_path / "data.json").exists()
    assert (tmp_path / "report.txt").exists()


def test_sweep_survives_a_missing_directory(tmp_path):
    assert BrowserTestService._sweep_artifacts(tmp_path / "nope") == 0


def test_prefix_guessing_is_gone():
    """⚠️ 회귀 방지 — 파일명은 에이전트가 짓는다. 코드가 맞히려 들면 다시 못 걷는다.

    프롬프트로 "screenshot 으로 시작하게 지어라"를 강제하는 것도 같은 실수의 반복이다.
    """
    src = inspect.getsource(BrowserTestService._sweep_artifacts)
    assert 'startswith("screenshot")' not in src
    assert 'startswith("snapshot")' not in src


# ---------- 코드 소비자는 없고, 사람 소비자는 있다 ----------

def test_nothing_reads_the_screenshots_after_the_run():
    """산출물을 실행 후에 읽는 **코드**는 없어야 한다 — 있으면 삭제 정책을 다시 봐야 한다.

    ⚠️ 격리를 도입할 때 이 전제를 "그러므로 전부 삭제해도 안전하다" 로 확장한 것이
    틀렸다. 읽는 주체를 코드로만 셌기 때문이다 — 검수가 이상하게 끝나면 **사람이 읽는다**
    (2026-08-14 #70 401 조사, 오탐 티켓 #3343 판정). 그래서 지금은 코드 소비자는 여전히
    없고, 대신 실패·버그신고 판만 디스크로 옮겨 사람이 볼 수 있게 남긴다.
    """
    src = inspect.getsource(BrowserTestService)
    consumer_hints = ["attach", "upload_screenshot", "read_bytes()", "b64encode"]
    for hint in consumer_hints:
        assert hint not in src, f"{hint} — 산출물 소비자가 생겼다면 삭제 정책을 다시 봐야 한다"


def test_singleton_exposes_the_helpers():
    assert hasattr(browser_test_service, "_remove_artifact_dir")
    assert hasattr(browser_test_service, "_cleanup_artifacts")
    assert hasattr(browser_test_service, "_finish_artifact_dir")
    assert hasattr(browser_test_service, "prune_retained_artifacts")


# ---------- 실패·버그신고 판의 산출물 보존 ----------

def _run_dir(tmp_path, name="bt_artifacts_70_x"):
    d = tmp_path / name
    d.mkdir()
    (d / "console-2026-08-14T09-23-32-300Z.log").write_text("401 Unauthorized")
    (d / "page-2026-08-14T09-32-14-753Z.yml").write_text('heading "ログイン"')
    return d


def test_a_passing_run_still_throws_its_artifacts_away(tmp_path, monkeypatch):
    """검수 통과(0건) 판은 볼 이유가 없다 — 종전 동작 그대로 삭제한다."""
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", tmp_path / "keep")
    run = _run_dir(tmp_path)

    assert browser_test_service._finish_artifact_dir(run, 70, None) is None
    assert not run.exists()
    assert not (tmp_path / "keep").exists()


def test_a_failed_run_keeps_its_artifacts_on_disk(tmp_path, monkeypatch):
    """⚠️ 이 PR 의 요점. 2026-08-14 #70 은 워치독 타임아웃으로 끝났고, 401 의 원인을
    가릴 유일한 증거(console/page 스냅샷)가 **조사 중에** 사라졌다.
    """
    keep_root = tmp_path / "keep"
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", keep_root)
    run = _run_dir(tmp_path)

    dest = browser_test_service._finish_artifact_dir(run, 70, "no_result")

    assert dest is not None and dest.exists()
    assert not run.exists(), "원본은 tmpfs 이므로 복사가 아니라 이동이어야 한다"
    assert (dest / "console-2026-08-14T09-23-32-300Z.log").read_text() == "401 Unauthorized"
    assert dest.name.startswith("p70_") and dest.name.endswith("_no_result")


def test_a_bug_reporting_run_keeps_its_artifacts(tmp_path, monkeypatch):
    """신고가 오탐인지 가리는 근거가 콘솔 원문뿐인 경우가 있다(티켓 #3343)."""
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", tmp_path / "keep")
    run = _run_dir(tmp_path)

    dest = browser_test_service._finish_artifact_dir(run, 70, "bugs_found")

    assert dest is not None and dest.name.endswith("_bugs_found")


def test_every_non_passing_exit_marks_a_retain_reason():
    """세 갈래(응답 없음 / 예외 / 버그 신고)가 전부 보존되어야 한다.

    한 갈래라도 빠지면 그 판만 조용히 증거 없이 사라진다 — 고치려던 문제 그대로다.
    """
    src = inspect.getsource(BrowserTestService._test_project)
    for reason in ('"no_result"', '"error"', '"bugs_found"'):
        assert f"retain_reason = {reason}" in src, f"{reason} 갈래가 보존되지 않는다"


def test_an_empty_run_dir_is_not_worth_a_slot(tmp_path, monkeypatch):
    """빈 디렉터리는 보존 슬롯만 먹고 조사에는 쓸모가 없다."""
    keep_root = tmp_path / "keep"
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", keep_root)
    run = tmp_path / "bt_artifacts_70_empty"
    run.mkdir()

    assert browser_test_service._finish_artifact_dir(run, 70, "error") is None
    assert not run.exists()


def test_retention_failure_never_breaks_the_run(tmp_path, monkeypatch):
    """보존은 부가 작업이다 — 실패해도 원본은 정리되고 예외는 밖으로 안 나간다."""
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", tmp_path / "keep")
    run = _run_dir(tmp_path)

    def _boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr("shutil.move", _boom)

    assert browser_test_service._finish_artifact_dir(run, 70, "error") is None
    assert not run.exists(), "이동에 실패했으면 원본은 지워야 한다(tmpfs 를 물고 있으면 안 된다)"


def test_a_failed_move_leaves_no_half_copied_dir(tmp_path, monkeypatch):
    """⚠️ 리뷰 #218 2차 — 크로스디바이스면 `shutil.move` 는 copytree 폴백이라, 도중에
    실패하면 `dest` 가 **일부만 복사된 채로** 남는다. alpha 는 tmpfs → 디스크라 그
    폴백이 **기본 경로**이므로 이게 그 환경의 기본 실패 모양이다.

    반쪽인데 이름은 정상 보존물과 똑같아서, 조사하는 사람이 반쪽인 줄 모르고 슬롯도
    먹는다. 원본과 함께 지워야 한다.
    """
    keep_root = tmp_path / "keep"
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", keep_root)
    run = _run_dir(tmp_path)

    def _fail_midway(src, dst):
        # copytree 폴백이 절반쯤 복사한 상태를 그대로 흉내낸다.
        Path(dst).mkdir(parents=True, exist_ok=True)
        (Path(dst) / "partial.log").write_text("half")
        raise OSError("No space left on device")

    monkeypatch.setattr("shutil.move", _fail_midway)

    assert browser_test_service._finish_artifact_dir(run, 70, "no_result") is None
    assert not run.exists(), "원본은 지워야 한다(tmpfs 를 물고 있으면 안 된다)"
    leftovers = list(keep_root.iterdir()) if keep_root.exists() else []
    assert leftovers == [], f"반쪽 보존물이 남았다: {[p.name for p in leftovers]}"


def test_two_runs_finishing_in_the_same_second_do_not_collide(tmp_path, monkeypatch):
    """이름이 초 단위라 같은 초에 끝난 두 판이 서로를 덮어쓸 수 있다."""
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", tmp_path / "keep")

    a = browser_test_service._finish_artifact_dir(_run_dir(tmp_path, "run_a"), 70, "error")
    b = browser_test_service._finish_artifact_dir(_run_dir(tmp_path, "run_b"), 70, "error")

    assert a != b
    assert a.exists() and b.exists()


def test_a_stalled_run_is_not_evicted_by_its_own_stall(tmp_path, monkeypatch):
    """⚠️ 리뷰 #218 이 잡은 버그 — 정리 순서를 **보존 시각**으로 세워야 한다.

    `shutil.move` 는 디렉터리 mtime 을 **보존**한다(rename 도, 크로스디바이스 copytree
    폴백도). 그래서 mtime 을 그대로 정렬 키로 쓰면 그 값은 "언제 보존했나" 가 아니라
    "에이전트가 마지막으로 뭔가 쓴 게 언제인가" 다. 멈춘 판은 idle 감지가 꺼져 있어
    마지막 쓰기 이후 워치독 상한(2700s)을 통째로 채우고 끝나므로, **같은 시각에 끝난
    정상 판보다 45분 낡아 보인다** → 상한에 걸리면 **이 PR 이 남기려던 판이 가장 먼저
    쫓겨난다**.

    기존 테스트들이 이걸 못 잡은 이유: `os.utime` 으로 mtime 을 박고 시작해서, 이동이
    mtime 에 무슨 짓을 하는지가 테스트 밖에 있었다. 그래서 이 테스트는 `os.utime` 을
    **입력에만** 쓰고 `_finish_artifact_dir` 를 실제로 통과시킨다.
    """
    import os
    import time

    keep_root = tmp_path / "keep"
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", keep_root)
    monkeypatch.setattr(BrowserTestService, "_RETAINED_MAX_RUNS", 2)

    # 먼저 끝난 정상 판 2개.
    browser_test_service._finish_artifact_dir(_run_dir(tmp_path, "ok_a"), 70, "bugs_found")
    browser_test_service._finish_artifact_dir(_run_dir(tmp_path, "ok_b"), 71, "bugs_found")

    # 그 다음 끝난 멈춘 판 — 마지막 쓰기는 45분 전, 종료는 지금.
    stalled = _run_dir(tmp_path, "stalled")
    stale = time.time() - 45 * 60
    os.utime(stalled, (stale, stale))
    dest = browser_test_service._finish_artifact_dir(stalled, 90, "no_result")

    assert dest is not None and dest.exists(), "가장 최근에 보존한 판이 살아 있어야 한다"
    names = sorted(p.name for p in keep_root.iterdir())
    assert any(n.endswith("_no_result") for n in names), f"멈춘 판이 쫓겨났다: {names}"


def test_retained_dirs_are_capped_by_count(tmp_path, monkeypatch):
    """무한정 쌓지 않는다 — 10분마다 도는 실행이다."""
    keep_root = tmp_path / "keep"
    keep_root.mkdir()
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", keep_root)
    monkeypatch.setattr(BrowserTestService, "_RETAINED_MAX_RUNS", 3)

    import os
    import time
    for i in range(6):
        d = keep_root / f"p70_2026081{i}-000000_error"
        d.mkdir()
        (d / "x.yml").write_text("x")
        os.utime(d, (time.time() - (6 - i) * 60, time.time() - (6 - i) * 60))

    assert browser_test_service.prune_retained_artifacts() == 3
    assert len(list(keep_root.iterdir())) == 3
    # 남는 것은 **최신** 3개다(오래된 것부터 버린다).
    assert (keep_root / "p70_20260815-000000_error").exists()
    assert not (keep_root / "p70_20260810-000000_error").exists()


def test_retained_dirs_expire_by_ttl(tmp_path, monkeypatch):
    """개수 안에 들어도 오래되면 버린다."""
    import os
    import time

    keep_root = tmp_path / "keep"
    keep_root.mkdir()
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", keep_root)
    monkeypatch.setattr(BrowserTestService, "_RETAINED_TTL_DAYS", 7)

    old = keep_root / "p70_20260701-000000_error"
    old.mkdir()
    os.utime(old, (time.time() - 8 * 86400, time.time() - 8 * 86400))
    fresh = keep_root / "p70_20260814-000000_error"
    fresh.mkdir()

    assert browser_test_service.prune_retained_artifacts() == 1
    assert fresh.exists() and not old.exists()


def test_one_noisy_project_cannot_take_every_slot(tmp_path, monkeypatch):
    """⚠️ 전역 상한만 두면 시끄러운 프로젝트 하나가 자리를 다 먹는다(리뷰 #218 재현:
    p90 이 20개를 채우자 나머지 4개 프로젝트가 전멸). 조사해야 하는 건 보통 "지금 이상한
    프로젝트" 라서, 프로젝트별로도 자리를 남겨야 한다.
    """
    import os
    import time

    keep_root = tmp_path / "keep"
    keep_root.mkdir()
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", keep_root)
    monkeypatch.setattr(BrowserTestService, "_RETAINED_MAX_RUNS", 6)
    monkeypatch.setattr(BrowserTestService, "_RETAINED_MAX_RUNS_PER_PROJECT", 2)

    now = time.time()
    # p90 이 최신 6판을 전부 차지하고, 다른 프로젝트들은 그보다 오래됐다.
    for i in range(6):
        d = keep_root / f"p90_2026081{i}-000000_bugs_found"
        d.mkdir()
        (d / "x.yml").write_text("x")
        os.utime(d, (now - i, now - i))
    for j, pid in enumerate(("p70", "p71"), start=10):
        d = keep_root / f"{pid}_20260814-000000_no_result"
        d.mkdir()
        (d / "x.yml").write_text("x")
        os.utime(d, (now - j, now - j))

    browser_test_service.prune_retained_artifacts()

    kept = sorted(p.name.split("_")[0] for p in keep_root.iterdir())
    assert kept.count("p90") == 2, f"프로젝트별 상한이 안 걸렸다: {kept}"
    assert "p70" in kept and "p71" in kept, f"다른 프로젝트가 전멸했다: {kept}"


def test_total_bytes_are_bounded(tmp_path, monkeypatch):
    """디스크를 먹는 건 개수가 아니라 바이트다 — 총량에도 상한이 있어야 한다."""
    import os
    import time

    keep_root = tmp_path / "keep"
    keep_root.mkdir()
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", keep_root)
    monkeypatch.setattr(BrowserTestService, "_RETAINED_MAX_TOTAL_BYTES", 2500)

    now = time.time()
    for i in range(4):
        d = keep_root / f"p7{i}_20260814-00000{i}_no_result"
        d.mkdir()
        (d / "big.log").write_bytes(b"x" * 1000)
        os.utime(d, (now - i, now - i))

    assert browser_test_service.prune_retained_artifacts() == 2
    # 최신 2개(=2000B)만 남는다. 3번째를 더하면 3000B > 2500B.
    assert sorted(p.name for p in keep_root.iterdir()) == [
        "p70_20260814-000000_no_result",
        "p71_20260814-000001_no_result",
    ]


def test_a_single_oversized_run_is_still_kept(tmp_path, monkeypatch):
    """상한보다 큰 판 하나뿐이면 그거라도 남긴다 — 전부 버리면 기능이 없는 것과 같다."""
    keep_root = tmp_path / "keep"
    keep_root.mkdir()
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", keep_root)
    monkeypatch.setattr(BrowserTestService, "_RETAINED_MAX_TOTAL_BYTES", 10)

    d = keep_root / "p70_20260814-000000_no_result"
    d.mkdir()
    (d / "big.log").write_bytes(b"x" * 5000)

    assert browser_test_service.prune_retained_artifacts() == 0
    assert d.exists()


def test_unknown_dir_names_do_not_push_each_other_out(tmp_path, monkeypatch):
    """이름 모양이 다른 것들을 한 그룹으로 묶으면 서로 밀어낸다 = 조용한 삭제."""
    keep_root = tmp_path / "keep"
    keep_root.mkdir()
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", keep_root)
    monkeypatch.setattr(BrowserTestService, "_RETAINED_MAX_RUNS_PER_PROJECT", 1)

    for name in ("weird-one", "another-weird", "p70_20260814-000000_error"):
        d = keep_root / name
        d.mkdir()
        (d / "x.yml").write_text("x")

    assert browser_test_service.prune_retained_artifacts() == 0
    assert len(list(keep_root.iterdir())) == 3


def test_project_key_only_groups_what_it_can_actually_read():
    """⚠️ 리뷰 #218 2차 — 이 함수를 '항상 head 반환' 으로 바꿔도 스위트가 초록이었다.

    본문에서 명시적으로 고른 결정(모양이 다른 이름은 자기 이름을 키로 쓴다)이라 그
    회귀를 여기서 막는다. 위 테스트는 3개짜리 우연으로도 통과할 수 있어 부족했다.
    """
    key = BrowserTestService._retained_project_key
    assert key("p70_20260814-190647_no_result") == "p70"
    assert key("p3_x_y") == "p3"
    # 읽을 수 없는 모양은 **자기 이름 전체**가 키다 — head 로 뭉치면 서로 밀어낸다.
    assert key("weird-one") == "weird-one"
    assert key("another-weird") == "another-weird"
    assert key("px_20260814-000000_error") == "px_20260814-000000_error"
    assert key("weird-one") != key("another-weird")


def test_prune_log_names_which_cap_actually_bit(tmp_path, monkeypatch, caplog):
    """⚠️ 리뷰 #218 2차 — 사유별 카운트를 지워도 스위트가 초록이었다.

    상한이 넷이라 "N개 잘림" 만으로는 **어느 상한에 걸린 건지** 알 수 없고, 그러면
    상한을 조정할 근거가 없다. 로그가 그 근거이므로 로그를 고정한다.
    """
    import logging
    import os
    import time

    keep_root = tmp_path / "keep"
    keep_root.mkdir()
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", keep_root)
    monkeypatch.setattr(BrowserTestService, "_RETAINED_MAX_RUNS_PER_PROJECT", 1)

    now = time.time()
    for i in range(3):
        d = keep_root / f"p90_2026081{i}-000000_bugs_found"
        d.mkdir()
        (d / "x.yml").write_text("x")
        os.utime(d, (now - i, now - i))

    with caplog.at_level(logging.INFO, logger="app.services.browser_test_service"):
        assert browser_test_service.prune_retained_artifacts() == 2

    msg = "\n".join(r.getMessage() for r in caplog.records)
    assert "project_cap=2" in msg, f"어느 상한에 걸렸는지가 로그에 없다: {msg}"
    for other in ("ttl=0", "global_cap=0", "bytes=0"):
        assert other in msg, f"사유별 카운트가 빠졌다({other}): {msg}"


def test_prune_never_raises_and_is_wired_into_startup(tmp_path, monkeypatch):
    """기동 경로에 있으므로 실패가 서버를 못 띄우게 하면 안 된다."""
    monkeypatch.setattr(BrowserTestService, "_RETAINED_ARTIFACT_ROOT", tmp_path / "nope")
    assert browser_test_service.prune_retained_artifacts() == 0

    from app import main as app_main
    assert "prune_retained_artifacts()" in inspect.getsource(app_main._recover_host_wide_state)


def test_retained_artifacts_do_not_live_in_tmpfs():
    """⚠️ `/tmp` 는 alpha 에서 tmpfs(RAM 7.8G)다 — 거기 남기면 램을 먹는다.

    보존 자리는 실제 디스크여야 하고, `ai_outputs/` 는 이미 gitignore 대상이라
    보존물이 저장소로 새지 않는다.

    ⚠️ 판정을 `str(root).find(gettempdir())` 로 하면 **체크아웃을 임시 디렉터리 아래에
    두는 순간 코드와 무관하게 빨개진다**(리뷰 #218 에서 실제로 겪음 — 워크트리를 Windows
    temp 아래 만들었더니 이 테스트만 실패했다). 저장소 자체가 temp 안에 있으면 이 가드는
    아무 말도 할 수 없으므로, 그 경우엔 판정을 건너뛰고 자리만 확인한다.
    """
    root = BrowserTestService._RETAINED_ARTIFACT_ROOT.resolve()
    repo_root = Path(browser_test_module.__file__).resolve().parent.parent.parent

    # 자리는 언제나 저장소 안의 `ai_outputs/` 다.
    assert "ai_outputs" in root.parts
    assert root == repo_root / "ai_outputs" / "browser_test_artifacts"

    tmp_root = Path(tempfile.gettempdir()).resolve()
    repo_is_itself_in_temp = tmp_root == repo_root or tmp_root in repo_root.parents
    if not repo_is_itself_in_temp:
        assert tmp_root not in root.parents, "보존 자리가 tmpfs 안이다"


# ---------- 죽은 타임아웃 상수 (덤) ----------

def test_no_dead_timeout_constant_in_this_module():
    """⚠️ `BROWSER_TEST_TIMEOUT = 1800` 은 **어디서도 참조되지 않는** 상수였고, 값마저
    실제(diff 2700s / full 5400s)와 달랐다. 이걸 30분으로 알고 고치면 아무 일도 안 난다.

    실제 상한은 `claude_service._get_phase_watchdog` 의 phase 기본값이다.
    """
    import app.services.browser_test_service as mod

    assert not hasattr(mod, "BROWSER_TEST_TIMEOUT"), (
        "타임아웃 상수를 다시 두려면 실제로 참조되게 하라 — 안 그러면 다음 사람이 속는다"
    )


def test_the_real_timeout_lives_in_the_phase_watchdog():
    """상한이 어디 있는지 코드로 고정한다(주석만으로는 다음 사람이 못 찾는다)."""
    from app.services.claude_service import claude_service

    diff = claude_service._get_phase_watchdog("browser_test_diff")
    full = claude_service._get_phase_watchdog("browser_test_full")
    assert diff.timeout_seconds == 2700
    assert full.timeout_seconds == 5400
    # idle 감지는 없다 — 멈춘 판은 상한을 통째로 채운다(실측 #70 45분).
    assert not hasattr(diff, "idle_timeout_seconds")
