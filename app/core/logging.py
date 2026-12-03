"""Logging configuration with daily rotation and automatic cleanup."""
import fcntl
import logging
import os
import glob
import time
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

# Log directory and file paths
LOG_DIR = Path(__file__).parent.parent.parent / "logs"
LOG_FILE = LOG_DIR / "dev_factory.log"

# Ensure log directory exists
LOG_DIR.mkdir(exist_ok=True)


class CleanupTimedRotatingFileHandler(TimedRotatingFileHandler):
    """TimedRotatingFileHandler that deletes old log files after specified days.

    ⚠️ **`when` 은 반드시 `'midnight'` 이다. `'D'` 로 되돌리지 말 것.**

    둘 다 "하루에 한 번"으로 읽히지만 기준점이 다르다. `'D'` 는 **핸들러 init 시점의
    파일 mtime + 24시간**이고, `'midnight'` 은 **다음 자정**이다. 그리고
    `TimedRotatingFileHandler.__init__` 은 **매 기동마다** 살아 있는 로그 파일의 mtime 을
    다시 읽어 `rolloverAt` 을 재계산한다. 그래서 `'D'` 에서는 **재시작이 회전 시각을
    24시간 뒤로 민다** — 하루에 한 번 이상 재시작하는 서버에서는 회전이 **영영 일어나지
    않는다.**

    실측(alpha, 2026-08-20 규명). **재시작 목록이 완전해야 이 증거가 성립한다** — 아래
    타임라인의 핵심은 "회전이 죽었다"가 아니라 **"재시작이 낄 때만 밀린다"** 이고, 그래서
    반대쪽 증거(재시작이 없던 회전)가 같이 있어야 한다.

        08-17 20:20:29  **회전**(직전 24h 안에 재시작이 없다 — 그 시각 스케줄러 기동 줄이
                        없고, 이 시각이 살아 있는 로그의 첫 줄이다) → `.2026-08-16` 생성.
                        rolloverAt = 08-18 20:20
        08-18 15:25:18  재시작 → rolloverAt **08-19 15:25** 로 밀림
        08-19 11:36:13  재시작 → **08-20 11:36**  ← 08-19 15:25 회전을 가로챈다
        08-19 14:42:57  재시작 → **08-20 14:42**
        08-19 15:36:09  재시작 → **08-20 15:36**

    ⚠️ **가운데 둘을 빠뜨리면 증거가 반증으로 읽힌다** — 08-18·08-19 두 번만 적으면
    08-19 15:25 에 회전이 떴어야 하고 `.2026-08-18` 이 있어야 하는데 없다. 실제로는
    08-19 에만 재시작이 3회다. 결과: 08-17 20:20 이후 회전 0회, 살아 있는 로그 한 파일에
    사흘치 14MB.

    ⚠️ 그러므로 정확한 서술은 "회전이 죽는다"가 아니라 **"회전이 재시작마다 24시간 뒤로
    밀린다"** 다. 재시작이 멈추면 결국 한 번 회전한다 — 다만 배포가 잦은 서버에서는 그
    "결국"이 오지 않는다.

    `'midnight'` 은 mtime 이 언제든 **그날의 다음 자정**으로 계산되므로 재시작에 밀리지
    않는다. 서버 TZ 가 `Asia/Seoul` 이라 그대로 KST 자정이다(`utc=False` 기본값이
    `time.localtime` 을 쓴다). CLAUDE.md 의 "Daily log rotation at midnight (KST)" 는
    원래 이 동작을 적은 것이고, 코드만 어긋나 있었다.

    ⚠️ **회전본의 날짜 접미사 의미가 바뀐다.** `doRollover` 는 `rolloverAt - interval` 을
    접미사로 쓰므로, `'D'` 에서는 그 파일 **내용의 시작일**이고 `'midnight'` 에서는 **끝난
    그 하루**다. 그래서 이 변경 후 **첫 회전본 하나는 여러 날치를 담은 채 마지막 날짜로
    굳는다**(alpha 의 경우 08-17~재시작일 누적분이 `dev_factory.log.{재시작일}` 하나로).
    날짜로 grep 하는 사람이 "그날 로그가 없다"로 읽을 수 있다 — 없는 게 아니라 **뒷날짜
    파일 안에 있다.** 이후로는 하루 = 한 파일로 정상화된다.

    ⚠️ **7일 보존은 이 버그의 피해가 아니다.** `_cleanup_old_logs()` 는 회전 때뿐 아니라
    `setup_logging()` 이 **기동 시에도 직접** 부른다. 회전이 멈춰도 오래된 회전본은
    정상적으로 지워진다 — 문제는 살아 있는 파일이 회전을 못 해 계속 커지는 것뿐이다.
    (`glob` 패턴이 `dev_factory.log.*` 라 살아 있는 파일은 삭제 대상이 아니다.)
    """

    def __init__(self, filename, when='midnight', interval=1, cleanup_days=7, **kwargs):
        """
        Initialize handler with cleanup capability.

        Args:
            filename: Log file path
            when: Rotation trigger. **'midnight', not 'D'** — see the class docstring.
            interval: Rotation interval value
            cleanup_days: Delete logs older than this many days
        """
        self.cleanup_days = cleanup_days
        # Don't use backupCount - we handle cleanup ourselves
        kwargs['backupCount'] = 0
        super().__init__(filename, when=when, interval=interval, **kwargs)

    def doRollover(self):
        """Perform rollover and cleanup old logs — once per period across every process.

        🔴 **Several processes write this one file** (scheduler + `FACTORY_ROLE=worker` instances
        and autoscaled workers all live in the same checkout). Each has its own handler and
        each reaches midnight, and the stdlib rollover of the SECOND one finds
        `dev_factory.log.<yesterday>` already there:
          - Python ≤3.11 **`os.remove()`s it** — the whole previous day, written by the first —
            then renames the first's fresh post-midnight file into that name;
          - Python 3.12 returns early without reopening, so that process keeps writing
            today's lines into yesterday's file.
        So under the lock, a process whose open file is no longer the live one (someone
        rotated it away) only reopens the live file and moves its next rollover; exactly one
        process renames.
        """
        lock_fd = None
        try:
            # O_RDONLY: flock needs no write access, so a lock file left by another user still works
            lock_fd = os.open(self._rollover_lock_path, os.O_RDONLY | os.O_CREAT, 0o644)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        except OSError:
            # no lock is a lost race guard; raising here would drop every line after midnight
            # (rolloverAt never moves, so each record retries and fails — review)
            if lock_fd is not None:
                os.close(lock_fd)
                lock_fd = None
        try:
            if self._rotated_elsewhere():
                if self.stream:
                    self.stream.close()
                self.stream = self._open()
                self.rolloverAt = self.computeRollover(int(time.time()))
            else:
                super().doRollover()
        finally:
            if lock_fd is not None:
                os.close(lock_fd)          # closing the descriptor releases the flock
        self._cleanup_old_logs()

    @property
    def _rollover_lock_path(self):
        # a dot file: `dev_factory.log.*` is the cleanup glob, and deleting the lock file
        # under a holder would split the lock in two
        log_dir, base = os.path.split(self.baseFilename)
        return os.path.join(log_dir, f".{base}.rotate-lock")

    def _rotated_elsewhere(self) -> bool:
        """True when the file this handler writes is no longer the one at `baseFilename`."""
        if self.stream is None:
            return False
        try:
            mine = os.fstat(self.stream.fileno())
            live = os.stat(self.baseFilename)
        except OSError:
            return False
        return (mine.st_dev, mine.st_ino) != (live.st_dev, live.st_ino)

    def _cleanup_old_logs(self):
        """Delete log files older than cleanup_days."""
        try:
            cutoff_time = time.time() - (self.cleanup_days * 86400)  # 86400 seconds = 1 day
            log_dir = os.path.dirname(self.baseFilename)
            base_name = os.path.basename(self.baseFilename)

            # Find all rotated log files (format: dev_factory.log.YYYY-MM-DD)
            pattern = os.path.join(log_dir, f"{base_name}.*")
            for log_file in glob.glob(pattern):
                try:
                    if os.path.isfile(log_file) and os.path.getmtime(log_file) < cutoff_time:
                        os.remove(log_file)
                        logging.getLogger(__name__).debug(f"Deleted old log file: {log_file}")
                except FileNotFoundError:
                    pass  # another process cleaned it up first
        except Exception as e:
            logging.getLogger(__name__).error(f"Error cleaning up old logs: {e}")


def get_kst_now():
    """Get current time in KST timezone (naive datetime for compatibility)."""
    return datetime.now(ZoneInfo("Asia/Seoul")).replace(tzinfo=None)


def setup_logging():
    """Configure application logging with daily rotation and 7-day cleanup."""
    global _logging_setup_done

    # Prevent duplicate setup
    if _logging_setup_done:
        return logging.getLogger()

    _logging_setup_done = True

    # Create formatter with KST timestamp
    formatter = logging.Formatter(
        fmt='%(asctime)s | %(levelname)-7s | %(name)s | %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S'
    )

    # Create file handler with daily rotation
    file_handler = CleanupTimedRotatingFileHandler(
        filename=str(LOG_FILE),
        when='midnight',  # ⚠️ 'D' 로 바꾸지 말 것 — 재시작이 회전을 무한히 민다(클래스 독스트링)
        interval=1,
        cleanup_days=7,  # Delete logs older than 7 days
        encoding='utf-8'
    )
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(formatter)

    # Create console handler
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(formatter)

    # Configure root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    # Remove ALL existing handlers from root logger to avoid duplicates
    root_logger.handlers.clear()

    # Add handlers
    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)

    # Clean up old logs on startup
    file_handler._cleanup_old_logs()

    # Suppress APScheduler job execution success logs
    logging.getLogger('apscheduler.executors.default').setLevel(logging.WARNING)

    return root_logger


# Execution logger for ticket/system events (replaces DB-based ExecutionLogger)
_execution_logger = None
_logging_setup_done = False


def get_execution_logger():
    """Get or create the execution logger."""
    global _execution_logger
    if _execution_logger is None:
        _execution_logger = logging.getLogger("execution")
    return _execution_logger
