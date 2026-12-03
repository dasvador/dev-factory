"""Every global name a function in app/main.py reads must exist.

#24 moved the startup `browser_test_service` import into `_recover_host_wide_state`; the
shutdown path still said `await browser_test_service.shutdown()` — a NameError that aborted
every shutdown before the local-deploy stop, the workspace sweep and the sandbox reap. No test
ran the shutdown, so it shipped; a live fleet run found it (2026-10-03). There is no
pyflakes/ruff in this venv, so this uses the stdlib symbol table.
"""
import builtins
import symtable
from pathlib import Path

import app.main as app_main

SRC = Path(app_main.__file__).read_text(encoding="utf-8")


def _functions(table):
    for child in table.get_children():
        if child.get_type() == "function":
            yield child
        yield from _functions(child)


def test_no_function_in_main_reads_an_undefined_global():
    top = symtable.symtable(SRC, "app/main.py", "exec")
    missing = []
    for fn in _functions(top):
        for sym in fn.get_symbols():
            if not sym.is_referenced() or sym.is_local() or sym.is_parameter() or sym.is_free():
                continue
            if sym.is_global() and not hasattr(app_main, sym.get_name()) \
                    and not hasattr(builtins, sym.get_name()):
                missing.append(f"{fn.get_name()}: {sym.get_name()}")
    assert not missing, missing


def test_the_check_would_have_caught_the_regression():
    src = SRC.replace("    from app.services.browser_test_service import browser_test_service\n"
                      "    await browser_test_service.shutdown()",
                      "    await browser_test_service.shutdown()")
    assert src != SRC
    top = symtable.symtable(src, "app/main.py", "exec")
    lifespan = next(f for f in _functions(top) if f.get_name() == "lifespan")
    sym = lifespan.lookup("browser_test_service")
    assert sym.is_global() and not hasattr(app_main, "browser_test_service")
