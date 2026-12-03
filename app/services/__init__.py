"""app.services package.

⚠️ Do NOT re-export a submodule's singleton under the submodule's own name here
(`from .claude_service import claude_service`, `from .execution_logger import
execution_logger`, …). Doing so rebinds the package attribute `app.services.X` from
the module to the instance, and everything that resolves dotted paths by attribute
lookup then lands on the instance instead of the module:

- `mock.patch("app.services.claude_service.claude_service._run_claude")` walks
  `app.services` → `claude_service` and finds the *instance*, then fails with
  `ModuleNotFoundError: 'app.services.claude_service' is not a package`;
  `patch("app.services.claude_service.warn_on_long_titles")` fails with
  `AttributeError: <ClaudeService object> does not have the attribute …`.
- `from app.services import claude_service` silently gives the instance, so the
  same name means two different things depending on the import spelling.

Measured 2026-09-25: 18 tests across `test_code_review_service`, `test_code_review_gate`,
`test_structure_write_guard` and `test_ticket_title_rules` failed on exactly this.
Import singletons from their modules: `from app.services.claude_service import
claude_service`. `tests/test_services_package_exports.py` pins the rule.

The scheduler *functions* are still re-exported: their names do not collide with
any submodule.
"""
from .scheduler import setup_scheduler, start_scheduler, stop_scheduler, get_scheduler_status, update_executor_interval

__all__ = [
    "setup_scheduler",
    "start_scheduler",
    "stop_scheduler",
    "get_scheduler_status",
    "update_executor_interval",
]
