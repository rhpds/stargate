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
