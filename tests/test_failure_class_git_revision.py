"""git_revision_not_found — a content pin pointing at a ref git does not have.

Measured shape, 9 December 2026: 411 AAP jobs for
RHPDS agd-v2.ocp-cluster-cnv-pools (352 destroy, 59 provision) died in the
first play, `Step 0000 Install Galaxy roles and collections`, task
`Install collections from requirements.yml`, because the playbook clones
rhpds/assisted_installer and switches it to
`fix/wait-for-hosts-create-cluster-safe-json` — a branch that does not exist
in that repo. All 411 evaluations were stored as `unclassified`.

The distinction this class has to keep: the clone worked and the checkout
did not, so *nothing ran*. That is not the installer failing
(`assisted_installer_failed`), and it is not a role that resolved to nothing
(`missing_role_content`).

Four dimensions:
  TDD — the real message and the git wordings that carry the same meaning
  EDD — a successful clone, and failures that happen after one, keep their
        own class
  CDD — a message that also names the Assisted Installer blames the pin
  BDD — case, regex escaping, newlines, and source scoping
"""

import re

import pytest

from engine.failure_class_loader import (
    classify_by_pattern,
    get_class,
    reload,
)

SOURCE = "aap2_grafana"

# Trimmed from production, ANSI colour codes removed. The temp directory
# differs per job; the error and the helper line do not.
REAL_ERROR = (
    "The command exited with a non-zero return code. (rc=1 | stderr=Cloning into "
    "'/home/runner/.ansible/tmp/ansible-local-3190ad3tmn6/tmp4zs16_3n/"
    "assisted_installer29uboq0n'... error: pathspec "
    "'fix/wait-for-hosts-create-cluster-safe-json' did not match any file(s) "
    "known to git [ERROR]: Failed to switch a cloned Git repo "
    "`https://github.com/rhpds/assisted_installer.git` to the requested revision"
)
REAL_TASK = "Install collections from requirements.yml"

CLASS = "git_revision_not_found"

# (dimension, message, expected_class)
MATRIX = [
    # ── TDD — genuine detections ─────────────────────────────────────
    ("tdd", f"{REAL_ERROR} {REAL_TASK}", CLASS),
    (
        "tdd",
        "error: pathspec 'feature/nope' did not match any file(s) known to git",
        CLASS,
    ),
    (
        "tdd",
        "Failed to switch a cloned Git repo "
        "`https://github.com/rhpds/assisted_installer.git` to the requested revision",
        CLASS,
    ),
    ("tdd", "fatal: Remote branch fix/x not found in upstream origin", CLASS),

    # ── EDD — evidence that must not be attributed to the pin ────────
    (
        "edd",
        "Cloning into '/home/runner/.ansible/tmp/x/assisted_installerabc'... done",
        "unclassified",
    ),
    (
        "edd",
        "Cloning into '/home/runner/.ansible/tmp/x/assisted_installerabc'... done "
        "TASK [Destroy cluster] Connection refused",
        "connection_refused",
    ),

    # ── CDD — the more specific cause wins ──────────────────────────
    (
        "cdd",
        "Assisted Installer failed. error: pathspec 'fix/x' did not match any "
        "file(s) known to git. Failed to switch a cloned Git repo "
        "`https://github.com/rhpds/assisted_installer.git` to the requested revision",
        CLASS,
    ),

    # ── BDD — boundaries ────────────────────────────────────────────
    ("bdd", REAL_ERROR.upper(), CLASS),
    # `file(s)` is literal in git's wording; a regex that degrades the
    # escaped parens to a group would also match "files".
    ("bdd", "error: pathspec 'x' did not match any files known to git", "unclassified"),
    (
        "bdd",
        "Failed to switch a cloned Git repo "
        "`https://github.com/rhpds/assisted_installer.git`\nto the requested revision",
        CLASS,
    ),
    ("bdd", "pathspec", "unclassified"),
]


@pytest.fixture(autouse=True, scope="module")
def _reload_classes():
    reload()


@pytest.mark.parametrize(
    "dimension,message,expected",
    MATRIX,
    ids=[
        f"{dim}-{exp}-{msg[:40].replace(' ', '_').replace('/', '-')}"
        for dim, msg, exp in MATRIX
    ],
)
def test_matrix_cell(dimension, message, expected):
    got, _ = classify_by_pattern(message, source=SOURCE)
    assert got == expected, (
        f"\n  Dimension: {dimension.upper()}"
        f"\n  Input:     {message[:160]}"
        f"\n  Expected:  {expected}"
        f"\n  Got:       {got}"
    )


class TestClassDefinition:
    def test_class_is_registered_under_aap(self):
        definition = get_class(CLASS)
        assert definition is not None, f"{CLASS} is not in the failure class registry"
        assert definition["_source"] == SOURCE
        assert definition["_source_file"] == "aap.yaml"

    def test_pattern_is_compilable_and_matches_production_text(self):
        pattern = get_class(CLASS)["pattern"]
        re.compile(pattern)
        assert re.search(pattern, REAL_ERROR, re.IGNORECASE)

    def test_severity_and_remediation_are_actionable(self):
        definition = get_class(CLASS)
        assert definition["severity"] == "high"
        assert definition["team"] == "lab-developer"
        remediation = definition["remediation"]
        assert len(remediation) >= 3
        joined = " ".join(remediation).lower()
        # The action is "fix the pin", not "retry the job".
        assert "pin" in joined
        assert "retry" in joined  # as a prohibition: do not retry before fixing

    def test_description_names_the_distinction(self):
        description = get_class(CLASS)["description"].lower()
        assert "revision" in description
        # Guards the boundary against the two nearest classes.
        assert "assisted_installer_failed" in description
        assert "missing_role_content" in description


class TestSourceScoping:
    def test_not_offered_to_k8s_events(self):
        """A Git pin break is an AAP-job fact; a k8s event stream should never
        resolve it."""
        got, _ = classify_by_pattern(REAL_ERROR, source="k8s_events")
        assert got != CLASS

    def test_global_lookup_finds_it(self):
        got, _ = classify_by_pattern(REAL_ERROR)
        assert got == CLASS
