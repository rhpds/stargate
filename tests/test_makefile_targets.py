"""Every `python -m` in the Makefile must name a module that exists.

`make validate-rubrics` was broken for as long as anyone can remember: it ran
`python -m api.app.rubric_loader`, but `api.app` is a module, not a package, so
the target could only ever die with ModuleNotFoundError. `make build-report`
was worse — it ran `python -m reports.build_report` against a package that was
never in the repository at all, so the target was born dead and nobody noticed
because nobody ran it.

Both were found by reading, not by running. These tests run the resolution the
recipe does, on every `python -m` line in the Makefile, so a target that points
at nothing fails here instead of failing in someone's release checklist.
"""

import importlib.util
import re
from pathlib import Path

import pytest

PROJECT_DIR = Path(__file__).resolve().parent.parent
MAKEFILE = PROJECT_DIR / "Makefile"

# A recipe line is tab-indented; the module argument is the token after `-m`.
MODULE_RE = re.compile(r"^\t[^\n]*?\bpython3?\s+-m\s+([A-Za-z_][\w.]*)", re.MULTILINE)


def _recipes() -> list[str]:
    text = MAKEFILE.read_text()
    return [line for line in text.splitlines() if line.startswith("\t")]


def _module_arguments() -> list[tuple[str, str]]:
    """(module, recipe line) for every `python -m <module>` in the Makefile."""
    return [(m.group(1), m.group(0)) for m in MODULE_RE.finditer(MAKEFILE.read_text())]


def test_makefile_is_present():
    assert MAKEFILE.is_file()


def test_at_least_one_module_recipe_exists():
    # Guard against the regex silently matching nothing and the suite passing.
    assert _module_arguments(), "no `python -m` recipe lines found in the Makefile"


@pytest.mark.parametrize("module,line", _module_arguments(), ids=lambda v: v if isinstance(v, str) else "")
def test_python_m_module_resolves(module: str, line: str):
    try:
        spec = importlib.util.find_spec(module)
    except ModuleNotFoundError as exc:
        pytest.fail(f"{line.strip()!r} names a module that does not exist: {exc}")
    assert spec is not None, f"{line.strip()!r} does not resolve to a module"


def test_validate_rubrics_points_at_the_rubrics_directory():
    """The target must validate the rubrics we ship, not a stale path."""
    text = MAKEFILE.read_text()
    match = re.search(r"^validate-rubrics:\n((?:\t.*\n)+)", text, re.MULTILINE)
    assert match, "validate-rubrics target is missing"
    arguments = match.group(1).split()
    paths = [arg for arg in arguments if "/" in arg]
    assert paths, "validate-rubrics passes no directory"
    for path in paths:
        assert (PROJECT_DIR / path).is_dir(), f"validate-rubrics names a missing directory: {path}"
