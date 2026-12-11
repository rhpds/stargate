"""Every Containerfile must be buildable from the repository as it is.

`Containerfile.combined` was not. It copied two paths that have never existed
in this repository — `normalizers/` and `stargate-synthetic-client-emulator/` —
so `podman build -f Containerfile.combined .` died on the first missing one and
never reached the frontend build. Nothing in CI builds that file (CI builds
`Containerfile`, `Containerfile.scanner`, `Containerfile.frontend`), which is
why it could stay broken indefinitely.

`Containerfile.scanner` was buildable but not runnable: no `CMD`, so a bare
`podman run` of the scanner image exited immediately. The chart sets `command`
explicitly, so production did not notice.

These tests read the Containerfiles as text and check the two properties that
fail without a registry or a network: every source a `COPY` names exists in the
build context, and every file ends with a command to run.
"""

import re
from pathlib import Path

import pytest

PROJECT_DIR = Path(__file__).resolve().parent.parent
CONTAINERFILES = sorted(PROJECT_DIR.glob("Containerfile*"))

# `COPY [--flag=value ...] src [src ...] dest`
COPY_RE = re.compile(r"^\s*COPY\s+(?P<args>[^\n]*?)\s*$", re.MULTILINE)


def _instructions(name):
    """Yield (verb, arguments) for each instruction, with continuations joined."""
    text = (PROJECT_DIR / name).read_text().replace("\\\n", " ")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        verb, _, args = line.partition(" ")
        yield verb.upper(), args.strip()


def _copy_sources(args):
    """(is_from_stage, [sources]) for a COPY instruction's argument string."""
    tokens = args.split()
    from_stage = any(token.startswith("--from=") for token in tokens)
    # Flags are not paths; the last token is always the destination.
    paths = [token for token in tokens if not token.startswith("--")]
    sources = paths[:-1] if len(paths) > 1 else []
    return from_stage, sources


def _containerfile_ids():
    assert CONTAINERFILES, "no Containerfile* found"
    return [path.name for path in CONTAINERFILES]


@pytest.mark.parametrize("name", _containerfile_ids())
def test_copy_source_exists(name):
    missing = []
    for verb, args in _instructions(name):
        if verb != "COPY":
            continue
        from_stage, sources = _copy_sources(args)
        if from_stage:
            continue  # sources come from an earlier build stage, not the context
        for source in sources:
            if source.startswith("/"):
                continue
            if any(char in source for char in "*?["):
                if not list(PROJECT_DIR.glob(source)):
                    missing.append(source)
                continue
            if not (PROJECT_DIR / source).exists():
                missing.append(source)
    assert not missing, f"{name} copies paths that are not in the repository: {missing}"


def test_the_emulator_is_never_a_build_context_path():
    """The emulator is an unpublished sibling checkout, not part of this repo.

    `Containerfile.combined` used to `COPY stargate-synthetic-client-emulator/emulator/`
    with a comment claiming it made `emulator.*` importable; in this tree the
    path never existed, so the combined image could not build (8ec1a02). The
    file is read as text rather than parsed so a `COPY` or `ADD` phrased
    differently still fails: `test_copy_source_exists` is the general rule, this
    is the reason it exists for this path.
    """
    for name in _containerfile_ids():
        text = (PROJECT_DIR / name).read_text().lower()
        assert "synthetic-client-emulator" not in text, (
            f"{name} references the sibling emulator checkout; it is not in the "
            "build context and the image must work without it "
            "(api.routers.admin.llm.validate_scenarios handles ImportError)"
        )


@pytest.mark.parametrize("name", _containerfile_ids())
def test_final_stage_has_a_command(name):
    verbs = [verb for verb, _ in _instructions(name)]
    assert "CMD" in verbs or "ENTRYPOINT" in verbs, (
        f"{name} has no CMD or ENTRYPOINT: `podman run` of the image would exit at once"
    )


def test_scanner_default_matches_the_chart():
    """The scanner's default command must be the one the chart runs."""
    text = (PROJECT_DIR / "Containerfile.scanner").read_text()
    assert '"cli.scheduler"' in text

    chart = (PROJECT_DIR / "deploy" / "helm" / "stargate" / "templates" / "scanner.yaml").read_text()
    assert '"cli.scheduler"' in chart


def _copied_directories(name):
    """Top-level context directories a Containerfile copies, without trailing slashes."""
    copied = set()
    for verb, args in _instructions(name):
        if verb != "COPY":
            continue
        from_stage, sources = _copy_sources(args)
        if from_stage:
            continue
        for source in sources:
            if any(char in source for char in "*?["):
                continue
            copied.add(source.rstrip("/"))
    return copied


@pytest.mark.parametrize("name", _containerfile_ids())
def test_failure_registry_travels_with_the_engine(name):
    """`engine/` without `failure-classes/` is an image that silently knows nothing.

    `engine/sub_classifier.py` opens `../failure-classes/sub-classes.yaml`
    next to the package and `engine/failure_class_loader.py` reads the class
    files beside it. Neither raises when the directory is missing: the loader
    returns an empty registry and `sub_classify()` returns `{}`, so every
    lookup just misses. That is how the scanner image shipped — it copied
    `engine/` but not `failure-classes/`, and the scheduler pod answered
    `len(get_all_classes()) == 0` for as long as it existed, because nothing
    that runs there failed loudly.
    """
    copied = _copied_directories(name)
    if "engine" not in copied:
        pytest.skip(f"{name} does not ship engine/")
    assert "failure-classes" in copied, (
        f"{name} copies engine/ but not failure-classes/: the failure registry "
        "would be empty at runtime and every lookup would silently miss"
    )

