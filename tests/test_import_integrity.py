"""Every command module must be importable — Refs #3.

`python3 -m pytest tests/` executed **zero of 116 tests** and exited 2. One
unimportable module aborts collection for the entire suite:

    Interrupted: 1 error during collection

`0 collected` is the defect. A suite that cannot start is indistinguishable, to
a reader or to CI, from a suite with nothing to say — and `Interrupted: 1 error`
scrolls past far more easily than a wall of failures. Every guard in this repo
was inert, including `tests/test_environment_hosts.py`, which exists
specifically to prevent a regression to the dead `staging-api.ainative.studio`
host and had never once executed.

The cause was product code, not a test. `commands/sync_apply_enhanced.py`
guards its imports with a try/relative, except/absolute pair:

    try:
        from ..sync_planner import SyncPlanner      # and 3 more
        from .sync_enhanced import (...)
    except ImportError:
        from sync_planner import SyncPlanner        # and 3 more
        from sync_enhanced import (...)            # <-- wrong

The fallback strips the package prefix off all five imports uniformly. That is
correct for four of them — `sync_planner`, `sync_executor`,
`conflict_resolver` and `config` all live at the repo root, which the
`sys.path.insert` above makes importable. But `sync_enhanced` lives *inside*
`commands/`, so with the prefix stripped there is no such top-level module and
the fallback raises `ModuleNotFoundError`.

It is reproducible with no test runner involved::

    >>> import sys; sys.path.insert(0, '.')
    >>> import commands.sync_apply_enhanced
    ModuleNotFoundError: No module named 'sync_enhanced'

So the module is unimportable for any consumer that triggers the fallback path,
not merely under pytest.

These tests therefore assert two separate things:

1. Every module in `commands/` imports cleanly. This catches the next
   unimportable module too, rather than only the one that happened to break
   first — the fragility is the real finding, since any future import error
   silently re-zeroes the suite.
2. The specific asymmetry above cannot return: a fallback importing a
   `commands/`-local module must keep the `commands.` prefix.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMANDS_DIR = REPO_ROOT / "commands"

# The repo mixes root-level modules with a `commands` package, and the command
# modules rely on the root being importable (they do this themselves via
# sys.path.insert). Mirror that here so a failure means "this module is broken",
# not "the test did not set up the path".
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _command_module_names() -> list[str]:
    return sorted(
        f"commands.{p.stem}"
        for p in COMMANDS_DIR.glob("*.py")
        if p.stem != "__init__"
    )


COMMAND_MODULES = _command_module_names()


def test_there_are_command_modules_to_check():
    """Guards the guard: an empty glob would make every test below vacuous."""
    assert COMMAND_MODULES, f"no command modules discovered under {COMMANDS_DIR}"


@pytest.mark.parametrize("module_name", COMMAND_MODULES)
def test_command_module_imports(module_name):
    """
    An unimportable module here aborts collection for the WHOLE suite, so this
    is the test that keeps every other test in the repo reachable.
    """
    try:
        importlib.import_module(module_name)
    except ImportError as exc:
        pytest.fail(
            f"{module_name} is not importable: {type(exc).__name__}: {exc}\n"
            "An unimportable module under commands/ aborts pytest collection "
            "for the entire suite (Refs #3), taking all 116 tests to 0 "
            "executed — not just this one."
        )


class TestFallbackImportsKeepThePackagePrefix:
    """
    The specific defect from #3: a try/except import fallback that strips the
    package prefix from a module which only exists *inside* `commands/`.

    Checked by reading the source rather than by importing, because the
    `except ImportError` branch only executes under particular entry
    conditions — an import-based test can pass while the broken branch sits
    there waiting for the caller that triggers it.
    """

    @staticmethod
    def _local_module_names() -> set[str]:
        return {
            p.stem
            for p in COMMANDS_DIR.glob("*.py")
            if p.stem != "__init__"
        }

    @pytest.mark.parametrize(
        "path", sorted(COMMANDS_DIR.glob("*.py")), ids=lambda p: p.name
    )
    def test_no_bare_import_of_a_commands_local_module(self, path):
        local = self._local_module_names()

        offenders = []
        for lineno, line in enumerate(path.read_text().splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if not stripped.startswith("from "):
                continue

            # "from X import ..." -> X. A leading dot is a relative import,
            # which is correct by construction and not what this guards.
            target = stripped.split()[1]
            if target.startswith("."):
                continue

            root = target.split(".")[0]
            if root in local and not target.startswith("commands."):
                offenders.append(f"  line {lineno}: {stripped}")

        assert not offenders, (
            f"{path.name} imports a commands/-local module without the "
            f"'commands.' prefix:\n" + "\n".join(offenders) + "\n\n"
            "Modules inside commands/ are not importable as top-level names. "
            "A fallback that strips the prefix works for the repo-root modules "
            "(sync_planner, sync_executor, conflict_resolver, config) but not "
            "for these — that asymmetry took the suite to 0 executed tests "
            "(Refs #3)."
        )
