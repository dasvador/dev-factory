"""`app.services.<name>` must be the submodule, never a singleton hiding it.

Re-exporting `claude_service` / `execution_logger` / … from the package under the
module's own name rebinds the package attribute to the instance. `mock.patch`
strings and `from app.services import <name>` then resolve to the instance, and 18
tests failed on it (2026-09-25). This pins the rule from both sides.
"""
import importlib
import types
from unittest.mock import patch

import pytest

SHADOW_PRONE = ("claude_service", "execution_logger", "scheduler", "ticket_executor", "settings_service")


@pytest.mark.parametrize("name", SHADOW_PRONE)
def test_package_attribute_is_the_module(name):
    import app.services as pkg

    importlib.import_module(f"app.services.{name}")
    attr = getattr(pkg, name)
    assert isinstance(attr, types.ModuleType), (
        f"app.services.{name} is {type(attr).__name__}, not the module — a singleton re-export in "
        "app/services/__init__.py is shadowing the submodule"
    )


def test_string_patch_targets_through_the_package_resolve():
    """The exact shapes the failing tests used."""
    from app.services.claude_service import claude_service

    async def fake(*a, **kw):
        return "patched"

    with patch("app.services.claude_service.claude_service._run_claude", new=fake):
        assert claude_service._run_claude is fake
    with patch("app.services.claude_service.warn_on_long_titles", new=lambda t, project_id=None: t):
        import app.services.claude_service as cs
        assert cs.warn_on_long_titles([1]) == [1]
    with patch("app.services.execution_logger.execution_logger.log_ticket_warning", new=lambda *a, **k: None):
        pass


def test_no_singleton_reexport_lines_in_the_package_init():
    import inspect
    import app.services as pkg

    src = inspect.getsource(pkg)
    for name in SHADOW_PRONE:
        assert f"import {name}\n" not in src and f"import {name}," not in src and f", {name}\n" not in src, (
            f"app/services/__init__.py re-exports `{name}` again"
        )
