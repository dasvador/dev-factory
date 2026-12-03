"""로그 회전이 **재시작에 밀리지 않는가**.

배경(alpha, 2026-08-20 규명): 핸들러가 `when='D'` 였는데 `'D'` 의 기준점은 자정이 아니라
**핸들러 init 시점의 파일 mtime + 24시간**이다. `TimedRotatingFileHandler.__init__` 은
기동할 때마다 살아 있는 로그의 mtime 을 다시 읽어 `rolloverAt` 을 재계산하므로,
**재시작이 회전을 24시간 뒤로 민다.** 하루에 한 번 이상 재시작하는 서버에서는 그래서
회전 차례가 오지 않는다.

실측(alpha). **재시작 목록이 완전해야 이 증거가 성립한다**:

    08-17 20:20:29  **회전**(그 시각 스케줄러 기동 줄이 없다 = 재시작이 안 꼈다)
    08-18 15:25:18  재시작 → rolloverAt 08-19 15:25
    08-19 11:36:13  재시작 → 08-20 11:36   ← 08-19 15:25 회전을 가로챈다
    08-19 14:42:57  재시작 → 08-20 14:42
    08-19 15:36:09  재시작 → 08-20 15:36

가운데 둘을 빠뜨리면 `.2026-08-18` 이 있어야 하는데 없어서 **증거가 반증으로 읽힌다.**
그리고 08-17 20:20 은 반대쪽 증거다 — 재시작이 안 끼면 `'D'` 도 회전한다. 즉 문제는
"회전이 죽었다"가 아니라 **"재시작이 민다"** 이고, 그게 아래 두 테스트가 겨누는 것이다.

여기 테스트는 **자정 산술을 검증하지 않는다**(그건 표준 라이브러리의 일이고, 자정 경계에
돌면 흔들린다). 검증하는 것은 회귀의 정체 그 자체 — **mtime 이 달라져도 회전 시각이
움직이지 않는가** 다.
"""
import logging
import os
import time

import pytest

from app.core.logging import CleanupTimedRotatingFileHandler


def _handler(path, when):
    """살아 있는 로그가 이미 있는 상태에서 기동한 핸들러 하나(= 재시작 1회)."""
    h = CleanupTimedRotatingFileHandler(str(path), when=when, cleanup_days=7, encoding="utf-8")
    h.close()
    return h


def _same_day_mtimes():
    """같은 로컬 날짜 안의 서로 다른 두 시각. 자정을 넘지 않게 그날 01:00 / 07:00 을 쓴다."""
    lt = time.localtime()
    day = (lt.tm_year, lt.tm_mon, lt.tm_mday)
    early = time.mktime(day + (1, 0, 0, 0, 0, -1))
    late = time.mktime(day + (7, 0, 0, 0, 0, -1))
    return early, late


def test_a_restart_does_not_push_the_rollover(tmp_path):
    """**이 PR 의 핵심.** 재시작 시각이 달라져도 다음 회전 시각은 그대로여야 한다."""
    log = tmp_path / "app.log"
    log.write_text("", encoding="utf-8")
    early, late = _same_day_mtimes()

    os.utime(log, (early, early))
    first_boot = _handler(log, "midnight").rolloverAt

    os.utime(log, (late, late))          # 6시간 뒤 재시작 (파일은 그대로 살아 있다)
    second_boot = _handler(log, "midnight").rolloverAt

    assert first_boot == second_boot


def test_the_old_setting_is_what_pushed_it(tmp_path):
    """회귀의 정체를 고정한다 — `'D'` 였다면 재시작이 회전을 **정확히 그 간격만큼** 민다.

    이 테스트가 깨지면 표준 라이브러리 동작이 바뀐 것이니, 위 테스트의 전제를 다시 볼 것.
    """
    log = tmp_path / "app.log"
    log.write_text("", encoding="utf-8")
    early, late = _same_day_mtimes()

    os.utime(log, (early, early))
    first_boot = _handler(log, "D").rolloverAt

    os.utime(log, (late, late))
    second_boot = _handler(log, "D").rolloverAt

    assert second_boot - first_boot == pytest.approx(late - early, abs=1)


def test_the_default_when_is_midnight(tmp_path):
    """호출부가 `when` 을 빼먹어도 자정 회전이어야 한다(기본값이 'D' 면 같은 버그가 돌아온다)."""
    log = tmp_path / "app.log"
    h = CleanupTimedRotatingFileHandler(str(log), cleanup_days=7, encoding="utf-8")
    h.close()
    assert h.when == "MIDNIGHT"


def test_setup_uses_midnight():
    """실제 배선(`setup_logging` 이 만드는 핸들러)이 'midnight' 인가.

    ⚠️ 기본값만 보면 안 된다 — 버그는 **호출부가 `when='D'` 를 명시**해서 생겼다.
    """
    import inspect

    from app.core import logging as app_logging

    src = inspect.getsource(app_logging.setup_logging)
    assert "when='midnight'" in src
    assert "when='D'" not in src


def test_cleanup_never_targets_the_live_log(tmp_path):
    """보존 정리가 살아 있는 로그를 지우면 안 된다. (회전이 멈춘 동안 그 파일만 커졌으므로,
    mtime 기준으로 지우는 정리가 그걸 물면 운영 로그가 통째로 사라진다.)"""
    log = tmp_path / "app.log"
    log.write_text("live", encoding="utf-8")
    rotated = tmp_path / "app.log.2020-01-01"
    rotated.write_text("old", encoding="utf-8")
    old = time.time() - 30 * 86400
    os.utime(log, (old, old))           # 살아 있는 파일도 충분히 오래된 상태로 만든다
    os.utime(rotated, (old, old))

    h = CleanupTimedRotatingFileHandler(str(log), cleanup_days=7, encoding="utf-8")
    try:
        h._cleanup_old_logs()
    finally:
        h.close()

    assert log.exists()                 # 살아 있는 로그는 남는다
    assert not rotated.exists()         # 오래된 회전본만 지워진다


def test_cleanup_runs_on_startup_not_only_on_rollover():
    """⚠️ 이걸 고정해 두는 이유: 조사 중에 "회전이 멈추면 7일 보존도 멈춘다"고 잘못 적었다.
    `setup_logging` 이 기동 시 `_cleanup_old_logs()` 를 직접 부르므로 그렇지 않다.
    이 호출이 사라지면 그 오독이 **사실이 된다.**"""
    import inspect

    from app.core import logging as app_logging

    assert "_cleanup_old_logs()" in inspect.getsource(app_logging.setup_logging)


def _emit(handler, msg):
    handler.emit(logging.makeLogRecord({"msg": msg, "levelno": logging.INFO, "levelname": "INFO"}))


def test_two_processes_on_one_log_keep_the_previous_day(tmp_path):
    """**여러 인스턴스가 한 파일에 쓴다**(스케줄러 + 워커). 자정에 두 번째 회전이 표준 구현대로
    `dev_factory.log.<어제>` 를 `os.remove()` 하면 첫 번째가 회전해 둔 **어제 하루치가 통째로
    사라지고**, 그 이름엔 자정 직후 몇 줄만 남는다. 핸들러 둘 = 프로세스 둘(각자 자기 fd)."""
    log = tmp_path / "app.log"
    first = CleanupTimedRotatingFileHandler(str(log), cleanup_days=7, encoding="utf-8")
    second = CleanupTimedRotatingFileHandler(str(log), cleanup_days=7, encoding="utf-8")
    try:
        _emit(first, "first-yesterday")
        _emit(second, "second-yesterday")
        first.rolloverAt = second.rolloverAt = int(time.time()) - 1      # 둘 다 자정을 넘었다
        _emit(first, "first-today")       # 첫 번째가 회전한다
        _emit(second, "second-today")     # 두 번째는 이미 회전된 것을 보고 다시 열기만 한다
        assert second.rolloverAt > time.time()
    finally:
        first.close()
        second.close()

    rotated = [p for p in tmp_path.iterdir() if p.name.startswith("app.log.")]
    assert len(rotated) == 1
    assert rotated[0].read_text(encoding="utf-8").split() == ["first-yesterday", "second-yesterday"]
    assert log.read_text(encoding="utf-8").split() == ["first-today", "second-today"]


def test_the_rollover_lock_is_not_a_cleanup_target(tmp_path):
    """잠금 파일이 보존 정리 glob(`app.log.*`)에 걸리면, 누가 잡고 있는 동안 지워져 잠금이 둘로 갈린다."""
    import glob

    log = tmp_path / "app.log"
    h = CleanupTimedRotatingFileHandler(str(log), cleanup_days=7, encoding="utf-8")
    try:
        h.rolloverAt = int(time.time()) - 1
        _emit(h, "x")
        lock = h._rollover_lock_path
    finally:
        h.close()
    assert os.path.exists(lock)
    assert lock not in glob.glob(os.path.join(str(tmp_path), "app.log.*"))


def test_an_unopenable_lock_file_still_rotates(tmp_path):
    """잠금 파일을 못 열면(다른 사용자가 남긴 파일 등) 잠금 없이라도 회전해야 한다 — 예외로 빠지면
    `rolloverAt` 이 안 움직여 자정 이후 모든 줄이 버려진다(리뷰 재현)."""
    log = tmp_path / "app.log"
    h = CleanupTimedRotatingFileHandler(str(log), cleanup_days=7, encoding="utf-8")
    lock = h._rollover_lock_path
    open(lock, "w").close()
    os.chmod(lock, 0)
    try:
        _emit(h, "yesterday")
        h.rolloverAt = int(time.time()) - 1
        _emit(h, "today-1")
        _emit(h, "today-2")
    finally:
        h.close()
        os.chmod(lock, 0o644)
    rotated = [p for p in tmp_path.iterdir() if p.name.startswith("app.log.")]
    assert [p.read_text(encoding="utf-8").split() for p in rotated] == [["yesterday"]]
    assert log.read_text(encoding="utf-8").split() == ["today-1", "today-2"]
