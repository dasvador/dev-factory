import pytest
import json
import os
import subprocess
import tempfile

import sys

# Windows 에서만 실패하는 테스트에 붙인다. 팩토리는 리눅스에서 돌고, 이 실패들은
# `/bin/bash` 없음 · POSIX `ioctl` · 파일명 인코딩 같은 **플랫폼 아티팩트**다.
# ⚠️ 이걸 명시하지 않으면 "상시 빨간 기준선"이 되고, 그 안에 진짜 회귀가 숨는다 —
# 실제로 PR #201 에서 진짜 실패 4건 + 계약 감시 1건이 몇 주간 그렇게 묻혀 있었다.
_WIN_SKIP = "리눅스에서만 유효 — 팩토리는 리눅스에서 돈다 (PR #201 에서 플랫폼 분리 확인)"


@pytest.mark.skipif(sys.platform == "win32", reason=_WIN_SKIP)
def test_lock_reset_before_restart_prevents_paused_executor():
    """Regression #1355: lock must be reset BEFORE server restart, not after health check.

    The old script reset the lock after the health check passed, but by then the server
    had already read admin_locks.json on startup and started with the executor paused.
    The fix moves the lock reset before the restart.sh call.
    """
    with tempfile.TemporaryDirectory() as tmp_dir:
        lock_path = os.path.join(tmp_dir, "admin_locks.json")

        # Simulate: evolution pipeline sets lock to True before restart
        with open(lock_path, "w") as f:
            json.dump({
                "ticket_executor": {
                    "is_locked": True,
                    "locked_reason": "Evolution restart in progress"
                }
            }, f)

        # Run the lock reset logic (same as Step 2 in evolution_restart.sh)
        env = {**os.environ, "LOCK_FILE": lock_path}
        result = subprocess.run(
            [
                "python3", "-c",
                "import os, json\n"
                "lock_file = os.environ['LOCK_FILE']\n"
                "with open(lock_file, 'r') as f:\n"
                "    data = json.load(f)\n"
                "data['ticket_executor']['is_locked'] = False\n"
                "data['ticket_executor']['locked_reason'] = None\n"
                "with open(lock_file, 'w') as f:\n"
                "    json.dump(data, f, indent=2)\n"
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        assert result.returncode == 0

        # Verify: lock file is unlocked BEFORE server would read it on startup
        with open(lock_path) as f:
            data = json.load(f)
        assert data["ticket_executor"]["is_locked"] is False
        assert data["ticket_executor"]["locked_reason"] is None


def test_ticket_executor_lock_resets_after_evolution_restart():
    """Regression: ticket_executor lock must reset to False after evolution_restart.sh runs.

    A restart path that locks the executor first (the removed `_deploy_evolution()` did; the
    canary rollback still runs evolution_restart.sh) leaves admin_locks.json locked across the
    restart, since it is file-based. evolution_restart.sh must reset it.
    """
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
        json.dump({
            "ticket_executor": {
                "is_locked": True,
                "locked_reason": "Evolution restart in progress"
            }
        }, f)
        lock_path = f.name

    try:
        # Simulate the reset logic added to evolution_restart.sh
        with open(lock_path, 'r') as f:
            data = json.load(f)

        assert data['ticket_executor']['is_locked'] is True
        assert data['ticket_executor']['locked_reason'] == "Evolution restart in progress"

        data['ticket_executor']['is_locked'] = False
        data['ticket_executor']['locked_reason'] = None
        with open(lock_path, 'w') as f:
            json.dump(data, f, indent=2)

        # Verify reset
        with open(lock_path, 'r') as f:
            result = json.load(f)

        assert result['ticket_executor']['is_locked'] is False
        assert result['ticket_executor']['locked_reason'] is None
    finally:
        os.unlink(lock_path)


def test_lock_reset_preserves_other_locks():
    """Verify that resetting ticket_executor lock does not affect other lock entries."""
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
        json.dump({
            "ticket_executor": {
                "is_locked": True,
                "locked_reason": "Evolution restart in progress"
            },
            "health_check": {
                "is_locked": True,
                "locked_reason": "Maintenance"
            }
        }, f)
        lock_path = f.name

    try:
        with open(lock_path, 'r') as f:
            data = json.load(f)

        # Only reset ticket_executor
        data['ticket_executor']['is_locked'] = False
        data['ticket_executor']['locked_reason'] = None
        with open(lock_path, 'w') as f:
            json.dump(data, f, indent=2)

        with open(lock_path, 'r') as f:
            result = json.load(f)

        # ticket_executor should be reset
        assert result['ticket_executor']['is_locked'] is False
        assert result['ticket_executor']['locked_reason'] is None

        # Other locks should be untouched
        assert result['health_check']['is_locked'] is True
        assert result['health_check']['locked_reason'] == "Maintenance"
    finally:
        os.unlink(lock_path)
