"""The OSS boundary acceptance test.

docs/strategy/oss-extraction-plan.md: seven RHDP-internal collectors
(sandbox_api, labagator, demolition, zerotouch, babylon, poolboy,
showroom) leave the OSS core for the RHDP overlay. The core must
import with those modules **absent** — not present-but-disabled,
absent.

Method: each target module is removed from ``sys.modules`` (a cached
import would pass vacuously — the conftest imports ``api.app`` long
before this file runs) and re-imported with the departing module names
poisoned (``sys.modules[name] = None`` is the standard import-block
idiom). A subprocess would be the gold standard for isolation, but the
conftest's external-effects guard denies process spawning in unit
tests, and this test respects that policy.

Two deliberate limits, stated rather than hidden:

- ``db.models`` is checked statically, not by re-import:
  re-executing a SQLAlchemy declarative module mid-session duplicates
  its mapper registry, which fails for reasons unrelated to the
  boundary. The module is pure table declarations; a source-level
  check that it references no collector is honest for that shape.
- Import-time cleanliness is what M1 claims. Runtime wiring is not:
  the warm loops still reference the collectors lazily and would log
  errors if called with the overlay absent — that wiring moves with
  the collectors to the overlay at M4, and the quickstart smoke test
  (M3) is where "serves, not just imports" gets proven.

This test is the M1 acceptance criterion, and it stays in CI so the
boundary cannot silently rot the way the Helm chart did.
"""

import importlib
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent

DEPARTING = [
    "collectors.sandbox_api",
    "collectors.sandbox_api.collect_sandbox_api",
    "collectors.labagator",
    "collectors.labagator.collect_labagator",
    "collectors.demolition",
    "collectors.demolition.collect_demolition",
    "collectors.zerotouch",
    "collectors.zerotouch.collect_zerotouch",
    "collectors.babylon",
    "collectors.poolboy",
    "collectors.poolboy.collect_poolboy",
    "collectors.showroom",
    "collectors.showroom.collect_showroom_health",
]


def _import_fresh(module_name: str):
    """Re-import a module with the departing collectors absent.

    Pops the target first so it cannot come back cached; restores the
    previous module objects afterwards so other tests are unaffected.
    """
    target = sys.modules.pop(module_name, None)
    saved = {}
    for m in DEPARTING:
        if sys.modules.get(m) is not None:
            saved[m] = sys.modules.pop(m)
        sys.modules[m] = None
    try:
        return importlib.import_module(module_name)
    finally:
        for m in DEPARTING:
            sys.modules.pop(m, None)
        sys.modules.update(saved)
        if target is not None:
            sys.modules[module_name] = target


def test_db_models_has_no_collector_references():
    """db.models is pure table declarations; verify by source, not
    re-import (re-executing a declarative module duplicates mappers)."""
    source = (REPO_ROOT / "db" / "models.py").read_text()
    for name in ("sandbox_api", "labagator", "demolition", "zerotouch",
                 "babylon", "poolboy", "showroom"):
        assert f"collectors.{name}" not in source, name


def test_the_poison_actually_blocks():
    """Harness sanity: a departing module must fail to import."""
    sys.modules["collectors.labagator.collect_labagator"] = None
    try:
        import collectors.labagator.collect_labagator  # noqa: F401
        raise AssertionError("poison did not block the import")
    except ImportError:
        pass
    finally:
        sys.modules.pop("collectors.labagator.collect_labagator", None)


def test_leaf_packages_import_without_overlay():
    for name in ("db.repository", "events.consumers", "events.bus",
                 "engine.failure_class_loader", "engine.rubric_evaluator"):
        _import_fresh(name)


def test_api_app_imports_without_overlay():
    """api.app is the aggregate: warm loops, routers, everything."""
    _import_fresh("api.app")


def test_scheduler_imports_without_overlay():
    """cli.scheduler runs the scanner fleet."""
    _import_fresh("cli.scheduler")


def test_no_module_level_import_of_departing_collectors():
    """The static companion: no core module imports a departing collector
    at module level (function-level lazy imports are the pattern that
    makes the boundary hold)."""
    pattern = re.compile(r"^from collectors\.(sandbox_api|labagator|demolition|"
                         r"zerotouch|babylon|poolboy|showroom)", re.M)
    offenders = []
    for pkg in ("api", "engine", "cli", "db", "events"):
        for f in (REPO_ROOT / pkg).rglob("*.py"):
            text = f.read_text()
            # strip docstrings crudely: only count imports at column 0
            if pattern.search(text):
                offenders.append(str(f.relative_to(REPO_ROOT)))
    assert offenders == [], f"module-level imports of departing collectors: {offenders}"
