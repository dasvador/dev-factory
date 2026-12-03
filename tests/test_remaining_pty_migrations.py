import importlib.util
import sys
import types
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, relative_path: str):
    module_path = ROOT / relative_path
    spec = importlib.util.spec_from_file_location(name, module_path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_MISSING = object()
_TOUCHED_MODULES = (
    "app", "app.core", "app.core.config", "app.services",
    "app.services.claude_service", "app.services.isolated_git_service", "app.services.browser_test_service",
)
_TOUCHED_ATTRS = (("app", "core"), ("app", "services"), ("app.core", "config"), ("app.services", "claude_service"))


def _snapshot_modules():
    """These tests splice fake modules into `sys.modules` and onto the real `app*`
    packages. Without restoring them, every later test in the process imports the
    fakes (`from app.services.claude_service import claude_service` → a
    SimpleNamespace) — one of the 18 failures of 2026-09-25 was exactly that."""
    modules = {k: sys.modules.get(k, _MISSING) for k in _TOUCHED_MODULES}
    attrs = []
    for mod_name, attr in _TOUCHED_ATTRS:
        mod = sys.modules.get(mod_name)
        if mod is not None:
            attrs.append((mod, attr, getattr(mod, attr, _MISSING)))
    return modules, attrs


def _restore_modules(snapshot):
    modules, attrs = snapshot

    def _restore():
        for k, v in modules.items():
            if v is _MISSING:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        for mod, attr, v in attrs:
            if v is _MISSING:
                if hasattr(mod, attr):
                    delattr(mod, attr)
            else:
                setattr(mod, attr, v)
    return _restore


def _install_fake_settings():
    app_mod = sys.modules.setdefault("app", types.ModuleType("app"))
    core_mod = sys.modules.setdefault("app.core", types.ModuleType("app.core"))
    config_mod = types.ModuleType("app.core.config")
    config_mod.settings = types.SimpleNamespace(claude_model="default", ai_timeout=1800)
    sys.modules["app.core.config"] = config_mod
    app_mod.core = core_mod
    core_mod.config = config_mod


@unittest.skipUnless(sys.platform != "win32", "tests assume POSIX-like import paths")
class ConflictResolutionPhaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.addCleanup(_restore_modules(_snapshot_modules()))
        _install_fake_settings()
        sys.modules.setdefault("app.services", types.ModuleType("app.services"))
        self.module = _load_module("app.services.isolated_git_service", "app/services/isolated_git_service.py")

    async def test_merge_conflicts_use_primary_phase(self):
        service = self.module.IsolatedGitService()
        captured = []

        async def fake_run_phase(**kwargs):
            captured.append(kwargs["phase_name"])
            return "RESOLVED"

        service._run_conflict_resolution_phase = fake_run_phase
        conflict_state = {"count": 0}

        def fake_get_conflicts(working_dir):
            conflict_state["count"] += 1
            return ["app.py"] if conflict_state["count"] == 1 else []

        service._get_conflict_files = fake_get_conflicts
        service._separate_binary_conflicts = lambda files: (files, [])
        service._read_conflict_content = lambda working_dir, files: "conflict"
        service._run_git = lambda working_dir, *args, timeout=120: (True, "")

        result = await service._attempt_conflict_resolution("/tmp/repo", 42, is_rebase=False)

        self.assertTrue(result)
        self.assertEqual(captured, ["resolve_merge_conflicts"])

    async def test_rebase_conflicts_use_step_phase(self):
        service = self.module.IsolatedGitService()
        captured = []
        conflict_calls = {"count": 0}
        rebase_calls = {"count": 0}

        async def fake_run_phase(**kwargs):
            captured.append(kwargs["phase_name"])
            return "RESOLVED"

        def fake_get_conflicts(working_dir):
            conflict_calls["count"] += 1
            if conflict_calls["count"] == 1:
                return ["app.py"]
            if conflict_calls["count"] == 2:
                return []
            if conflict_calls["count"] == 3:
                return ["app.py"]
            return []

        def fake_run_git(working_dir, *args, timeout=120):
            if args[:2] == ("rebase", "--continue"):
                rebase_calls["count"] += 1
                if rebase_calls["count"] == 1:
                    return False, "conflict"
                return True, ""
            return True, ""

        service._run_conflict_resolution_phase = fake_run_phase
        service._get_conflict_files = fake_get_conflicts
        service._separate_binary_conflicts = lambda files: (files, [])
        service._read_conflict_content = lambda working_dir, files: "conflict"
        service._run_git = fake_run_git

        result = await service._attempt_conflict_resolution("/tmp/repo", 7, is_rebase=True)

        self.assertTrue(result)
        self.assertEqual(captured, ["resolve_merge_conflicts", "resolve_rebase_conflicts_step"])


class BrowserPhaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.addCleanup(_restore_modules(_snapshot_modules()))
        self.fake_claude_calls = []
        app_mod = sys.modules.setdefault("app", types.ModuleType("app"))
        services_mod = sys.modules.setdefault("app.services", types.ModuleType("app.services"))

        async def fake_run_text_phase_via_pty(**kwargs):
            self.fake_claude_calls.append(kwargs)
            phase_result = types.SimpleNamespace(
                status="success",
                session_id="sess123",
                failure_reason=None,
            )
            return "ok", phase_result

        fake_claude_module = types.ModuleType("app.services.claude_service")
        fake_claude_module.claude_service = types.SimpleNamespace(
            _run_text_phase_via_pty=fake_run_text_phase_via_pty
        )
        sys.modules["app.services.claude_service"] = fake_claude_module
        app_mod.services = services_mod
        services_mod.claude_service = fake_claude_module

        self.module = _load_module("app.services.browser_test_service", "app/services/browser_test_service.py")

    async def test_diff_mode_selects_diff_phase(self):
        service = self.module.BrowserTestService()
        result = await service._run_browser_test_phase(
            project_id=1,
            mode="diff",
            prompt="prompt",
            mcp_config_path="/tmp/mcp.json",
        )
        self.assertEqual(result, "ok")
        self.assertEqual(self.fake_claude_calls[0]["phase_name"], "browser_test_diff")
        # Browser-only run: mcp config plus the disallowed file/shell tools (so the
        # test can't reverse-engineer auth via the DB).
        self.assertEqual(
            self.fake_claude_calls[0]["extra_args"],
            ["--mcp-config", "/tmp/mcp.json",
             "--disallowedTools", "Bash", "Write", "Edit", "NotebookEdit"],
        )

    async def test_full_mode_selects_full_phase(self):
        service = self.module.BrowserTestService()
        result = await service._run_browser_test_phase(
            project_id=2,
            mode="full",
            prompt="prompt",
            mcp_config_path="/tmp/mcp.json",
        )
        self.assertEqual(result, "ok")
        self.assertEqual(self.fake_claude_calls[-1]["phase_name"], "browser_test_full")


if __name__ == "__main__":
    unittest.main()
