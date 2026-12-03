"""
Tests for evolution_restart.sh constitution backup/restore logic.
Verifies that deployment_mode is preserved across git pull operations.
"""
import json
import os
import subprocess
import tempfile

import pytest

import sys

# Windows 에서만 실패하는 테스트에 붙인다. 팩토리는 리눅스에서 돌고, 이 실패들은
# `/bin/bash` 없음 · POSIX `ioctl` · 파일명 인코딩 같은 **플랫폼 아티팩트**다.
# ⚠️ 이걸 명시하지 않으면 "상시 빨간 기준선"이 되고, 그 안에 진짜 회귀가 숨는다 —
# 실제로 PR #201 에서 진짜 실패 4건 + 계약 감시 1건이 몇 주간 그렇게 묻혀 있었다.
_WIN_SKIP = "리눅스에서만 유효 — 팩토리는 리눅스에서 돈다 (PR #201 에서 플랫폼 분리 확인)"


class TestConstitutionBackupRestore:
    """Test that evolution_restart.sh preserves deployment_mode during git pull."""

    def _create_constitution(self, path, deployment_mode="auto"):
        """Helper to create a constitution file with given deployment_mode."""
        data = {
            "version": "1.0",
            "immutable_paths": [],
            "deployment_mode": {
                "mode": deployment_mode,
                "description": "test",
                "allowed_modes": ["dry_run", "auto"]
            }
        }
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(data, f, indent=2)
        return data

    def test_deployment_mode_preserved_after_git_pull_simulation(self, tmp_path):
        """Regression: deployment_mode should not reset to dry_run after git pull overwrites the file."""
        constitution_path = tmp_path / "data" / "evolution_constitution.json"

        # Setup: user has set deployment_mode to "auto"
        self._create_constitution(str(constitution_path), deployment_mode="auto")

        # Read current deployment_mode (backup step)
        with open(constitution_path) as f:
            original_data = json.load(f)
        saved_mode = original_data["deployment_mode"]["mode"]
        assert saved_mode == "auto"

        # Simulate git pull overwriting with default "dry_run"
        self._create_constitution(str(constitution_path), deployment_mode="dry_run")

        # Verify file was overwritten
        with open(constitution_path) as f:
            overwritten = json.load(f)
        assert overwritten["deployment_mode"]["mode"] == "dry_run"

        # Restore step (what the script should do)
        with open(constitution_path) as f:
            data = json.load(f)
        data["deployment_mode"]["mode"] = saved_mode
        with open(constitution_path, "w") as f:
            json.dump(data, f, indent=2)

        # Verify restoration
        with open(constitution_path) as f:
            result = json.load(f)
        assert result["deployment_mode"]["mode"] == "auto"

    def test_dry_run_mode_stays_dry_run(self, tmp_path):
        """If deployment_mode is already dry_run, it should remain dry_run after restore."""
        constitution_path = tmp_path / "data" / "evolution_constitution.json"

        self._create_constitution(str(constitution_path), deployment_mode="dry_run")

        with open(constitution_path) as f:
            saved_mode = json.load(f)["deployment_mode"]["mode"]

        # Simulate git pull (same value)
        self._create_constitution(str(constitution_path), deployment_mode="dry_run")

        # Restore
        with open(constitution_path) as f:
            data = json.load(f)
        data["deployment_mode"]["mode"] = saved_mode
        with open(constitution_path, "w") as f:
            json.dump(data, f, indent=2)

        with open(constitution_path) as f:
            result = json.load(f)
        assert result["deployment_mode"]["mode"] == "dry_run"

    def test_missing_constitution_file_handled_gracefully(self, tmp_path):
        """If constitution file doesn't exist, backup should produce empty string (no crash)."""
        constitution_path = tmp_path / "data" / "evolution_constitution.json"

        # Simulate the shell script's python3 -c extraction with missing file
        # Uses environment variable (not interpolation) matching the fixed script
        env = {**os.environ, "CONSTITUTION_FILE": str(constitution_path)}
        result = subprocess.run(
            [
                "python3", "-c",
                "import os, json\n"
                "try:\n"
                "    with open(os.environ['CONSTITUTION_FILE'], 'r') as f:\n"
                "        d = json.load(f)\n"
                "    print(d.get('deployment_mode', {}).get('mode', ''))\n"
                "except Exception:\n"
                "    print('')\n"
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        # Script handles missing file gracefully — prints empty string
        assert result.stdout.strip() == ""

    def test_backup_restore_preserves_other_fields(self, tmp_path):
        """Restoring deployment_mode should not affect other constitution fields."""
        constitution_path = tmp_path / "data" / "evolution_constitution.json"

        self._create_constitution(str(constitution_path), deployment_mode="auto")

        # Read backup
        with open(constitution_path) as f:
            saved_mode = json.load(f)["deployment_mode"]["mode"]

        # Simulate git pull adding new fields
        with open(constitution_path) as f:
            data = json.load(f)
        data["deployment_mode"]["mode"] = "dry_run"
        data["new_field_from_git"] = "new_value"
        with open(constitution_path, "w") as f:
            json.dump(data, f, indent=2)

        # Restore only deployment_mode
        with open(constitution_path) as f:
            data = json.load(f)
        data["deployment_mode"]["mode"] = saved_mode
        with open(constitution_path, "w") as f:
            json.dump(data, f, indent=2)

        with open(constitution_path) as f:
            result = json.load(f)
        assert result["deployment_mode"]["mode"] == "auto"
        assert result["new_field_from_git"] == "new_value"


class TestDeploymentModeInjectionPrevention:
    """Regression tests for code injection vulnerability in deployment_mode restore.

    The original script interpolated $SAVED_DEPLOYMENT_MODE directly into Python
    inline code, allowing arbitrary code execution if the constitution JSON contained
    a malicious value like: auto'\\nimport os; os.system('...')\\nx='
    """

    def _create_constitution(self, path, deployment_mode="auto"):
        """Helper to create a constitution file with given deployment_mode."""
        data = {
            "version": "1.0",
            "immutable_paths": [],
            "deployment_mode": {
                "mode": deployment_mode,
                "description": "test",
                "allowed_modes": ["dry_run", "auto"]
            }
        }
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(data, f, indent=2)

    def _run_restore_block(self, constitution_path, deployment_mode_value):
        """Run the restore block from evolution_restart.sh using env vars (fixed version)."""
        env = {
            **os.environ,
            "DEPLOYMENT_MODE": deployment_mode_value,
            "CONSTITUTION_FILE": str(constitution_path),
        }
        return subprocess.run(
            [
                "python3", "-c",
                "import os, json\n"
                "mode = os.environ['DEPLOYMENT_MODE']\n"
                "allowed = {'auto', 'dry_run'}\n"
                "if mode not in allowed:\n"
                "    raise ValueError(f'Invalid deployment mode: {mode}')\n"
                "constitution_file = os.environ['CONSTITUTION_FILE']\n"
                "with open(constitution_file, 'r') as f:\n"
                "    data = json.load(f)\n"
                "data['deployment_mode']['mode'] = mode\n"
                "with open(constitution_file, 'w') as f:\n"
                "    json.dump(data, f, indent=2, ensure_ascii=False)\n"
                "print(f'[Evolution] Restored deployment_mode to: {mode}')\n"
            ],
            capture_output=True,
            text=True,
            env=env,
        )

    def test_malicious_deployment_mode_is_rejected(self, tmp_path):
        """Regression: shell var interpolation into Python code allowed code injection."""
        constitution_path = tmp_path / "data" / "evolution_constitution.json"
        self._create_constitution(str(constitution_path), deployment_mode="auto")

        pwned_marker = tmp_path / "pwned"
        malicious_value = f"auto'\nimport os; os.system('touch {pwned_marker}')\nx='"

        result = self._run_restore_block(constitution_path, malicious_value)

        # Must reject invalid value
        assert result.returncode != 0
        # Must NOT have executed the injected code
        assert not pwned_marker.exists(), "Injected code was executed!"

    def test_python_code_injection_via_single_quotes(self, tmp_path):
        """Ensure single-quote breakout doesn't work with env var approach."""
        constitution_path = tmp_path / "data" / "evolution_constitution.json"
        self._create_constitution(str(constitution_path), deployment_mode="auto")

        malicious_value = "'; import sys; sys.exit(42); '"

        result = self._run_restore_block(constitution_path, malicious_value)

        # Must reject — not in allowed set
        assert result.returncode != 0
        # The file should remain unchanged
        with open(constitution_path) as f:
            data = json.load(f)
        assert data["deployment_mode"]["mode"] == "auto"

    def test_empty_deployment_mode_is_rejected(self, tmp_path):
        """Empty deployment mode should be rejected by whitelist validation."""
        constitution_path = tmp_path / "data" / "evolution_constitution.json"
        self._create_constitution(str(constitution_path), deployment_mode="auto")

        result = self._run_restore_block(constitution_path, "")

        # Empty string not in allowed set
        assert result.returncode != 0
        # File should remain unchanged
        with open(constitution_path) as f:
            data = json.load(f)
        assert data["deployment_mode"]["mode"] == "auto"

    @pytest.mark.skipif(sys.platform == "win32", reason=_WIN_SKIP)
    def test_valid_auto_mode_is_accepted(self, tmp_path):
        """Valid 'auto' mode should still work after security fix."""
        constitution_path = tmp_path / "data" / "evolution_constitution.json"
        self._create_constitution(str(constitution_path), deployment_mode="dry_run")

        result = self._run_restore_block(constitution_path, "auto")

        assert result.returncode == 0
        with open(constitution_path) as f:
            data = json.load(f)
        assert data["deployment_mode"]["mode"] == "auto"

    @pytest.mark.skipif(sys.platform == "win32", reason=_WIN_SKIP)
    def test_valid_dry_run_mode_is_accepted(self, tmp_path):
        """Valid 'dry_run' mode should still work after security fix."""
        constitution_path = tmp_path / "data" / "evolution_constitution.json"
        self._create_constitution(str(constitution_path), deployment_mode="auto")

        result = self._run_restore_block(constitution_path, "dry_run")

        assert result.returncode == 0
        with open(constitution_path) as f:
            data = json.load(f)
        assert data["deployment_mode"]["mode"] == "dry_run"

    def test_unknown_mode_is_rejected(self, tmp_path):
        """Unknown mode values (not in whitelist) should be rejected."""
        constitution_path = tmp_path / "data" / "evolution_constitution.json"
        self._create_constitution(str(constitution_path), deployment_mode="auto")

        result = self._run_restore_block(constitution_path, "dangerous_mode")

        assert result.returncode != 0
        # File should remain unchanged
        with open(constitution_path) as f:
            data = json.load(f)
        assert data["deployment_mode"]["mode"] == "auto"

    def test_newline_injection_is_rejected(self, tmp_path):
        """Newline characters in mode value should not allow code injection."""
        constitution_path = tmp_path / "data" / "evolution_constitution.json"
        self._create_constitution(str(constitution_path), deployment_mode="auto")

        malicious_value = "auto\nimport os"

        result = self._run_restore_block(constitution_path, malicious_value)

        assert result.returncode != 0
        with open(constitution_path) as f:
            data = json.load(f)
        assert data["deployment_mode"]["mode"] == "auto"

    @pytest.mark.skipif(sys.platform == "win32", reason=_WIN_SKIP)
    def test_shell_script_whitelist_grep_validation(self, tmp_path):
        """Test the bash-level whitelist validation used in the script."""
        # The script uses: [[ "$MODE" =~ [[:space:]] ]] || ! echo "auto dry_run" | grep -qw "$MODE"
        # Combined check: reject if contains spaces OR not a whole-word match

        validation_cmd = (
            'MODE="{mode}"; '
            '[[ "$MODE" =~ [[:space:]] ]] && exit 1; '
            'echo "auto dry_run" | grep -qw "$MODE"'
        )

        # Valid values should pass
        for valid in ["auto", "dry_run"]:
            result = subprocess.run(
                ["bash", "-c", validation_cmd.format(mode=valid)],
                capture_output=True,
            )
            assert result.returncode == 0, f"Valid mode '{valid}' was rejected by grep"

        # Invalid values should fail
        for invalid in ["", "evil", "manual", "auto;rm"]:
            result = subprocess.run(
                ["bash", "-c", validation_cmd.format(mode=invalid)],
                capture_output=True,
            )
            assert result.returncode != 0, f"Invalid mode '{invalid}' was accepted by grep"
