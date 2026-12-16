"""The publish workflow is the install path's supply chain, so it is pinned.

`docs/operating/install.md` used to open with three `podman build` commands, which makes
an install a build-from-source project. `.github/workflows/publish-images.yml`
is what removes that: `ghcr.io/rhpds/stargate-oss-{api,scanner,frontend}`,
published on main, on a `v*` tag, and on demand.

Two properties matter more than the mechanics and are easy to lose in an edit:

* **A pull request never publishes.** `packages: write` on a `pull_request`
  trigger is how a fork gets to push to the org's registry. The trigger list is
  asserted rather than trusted.
* **A published image was tested.** `ci.yml` covers pushes to main and PRs, but
  a `v*` tag push and a `workflow_dispatch` reach no CI at all — and those are
  the runs whose output carries a stable name. The publish job must depend on a
  job that ran the suite.

These read the workflow as a file. No runner, no registry, no network.
"""

from pathlib import Path

import pytest
import yaml

PROJECT_DIR = Path(__file__).resolve().parent.parent
WORKFLOWS = PROJECT_DIR / ".github" / "workflows"
PUBLISH = WORKFLOWS / "publish-images.yml"

IMAGE_PREFIX = "ghcr.io/rhpds/stargate-oss-"
PUBLISHED = {"api", "scanner", "frontend"}


@pytest.fixture(scope="module")
def workflow() -> dict:
    return yaml.safe_load(PUBLISH.read_text())


def _triggers(workflow: dict) -> dict:
    # `on` is a YAML 1.1 boolean, so pyyaml hands it back as the key `True`.
    return workflow.get("on") or workflow.get(True) or {}


def _matrix(workflow: dict) -> list[dict]:
    publish = workflow["jobs"]["publish"]
    return publish["strategy"]["matrix"]["include"]


class TestAPullRequestCannotPublish:
    def test_the_workflow_never_triggers_on_a_pull_request(self, workflow):
        triggers = _triggers(workflow)
        assert not {"pull_request", "pull_request_target"} & set(triggers), (
            "an image anyone can helm install must not be built from unmerged "
            f"code, and packages: write is not for forks: {sorted(triggers)}"
        )

    def test_it_publishes_on_main_on_a_release_tag_and_on_demand(self, workflow):
        triggers = _triggers(workflow)
        push = triggers["push"]
        assert push["branches"] == ["main"]
        assert push["tags"] == ["v*"]
        assert "workflow_dispatch" in triggers

    def test_it_asks_for_exactly_the_permissions_it_needs(self, workflow):
        assert workflow["permissions"] == {
            "contents": "read",
            "packages": "write",
        }


class TestADocsOnlyChangeDoesNotPublish:
    """A docs-only merge must not rebuild images, but must not silence a release.

    Both halves matter and they pull in opposite directions. No Containerfile
    copies `docs/` or a markdown file, so a docs-only push republishes `latest`
    from code identical to what is already there; on 2026-12-16 three such
    pushes each paid for a verify plus three builds to move `latest` not at all.

    The filter is only safe because GitHub does not evaluate path filters for
    tag pushes (`paths` section of the workflow-syntax reference: "Path filters
    are not evaluated for pushes of tags"). A `v*` tag still publishes. If
    anyone moves this filter somewhere it also gates tags, releases stop
    publishing silently, which is why the tag trigger is asserted here and not
    only in the trigger test above.
    """

    def test_docs_and_markdown_are_ignored_on_a_branch_push(self, workflow):
        push = _triggers(workflow)["push"]
        assert push["paths-ignore"] == ["docs/**", "**/*.md"]

    def test_the_filter_does_not_use_paths_because_that_is_exclusive(self, workflow):
        # `paths` and `paths-ignore` cannot both be set for one event; setting
        # both is a workflow-file error, so this catches a partial edit.
        assert "paths" not in _triggers(workflow)["push"]

    def test_a_tag_push_is_still_unfiltered(self, workflow):
        push = _triggers(workflow)["push"]
        assert push["tags"] == ["v*"], (
            "GitHub skips path filters for tag pushes, which is the only reason "
            "`paths-ignore` is safe on this workflow. A filter that also gated "
            "tags would stop releases from publishing."
        )
        assert push["branches"] == ["main"]


class TestAPublishedImageWasTested:
    def test_publish_depends_on_the_verify_job(self, workflow):
        publish = workflow["jobs"]["publish"]
        assert publish["needs"] == ["verify"], (
            "a v* tag push and a workflow_dispatch reach no other CI, so the "
            "publish job has to carry its own gate"
        )

    def test_the_verify_job_runs_the_suite(self, workflow):
        commands = "\n".join(
            step.get("run", "") for step in workflow["jobs"]["verify"]["steps"]
        )
        assert 'pytest tests/ -q -m "not integration"' in commands
        assert "ruff check ." in commands


class TestEveryImageTheChartNeedsIsPublished:
    def test_the_matrix_names_the_three_images_the_chart_deploys(self, workflow):
        assert {entry["name"] for entry in _matrix(workflow)} == PUBLISHED

    def test_each_matrix_entry_points_at_a_containerfile_that_exists(self, workflow):
        missing = [
            entry["containerfile"]
            for entry in _matrix(workflow)
            if not (PROJECT_DIR / entry["containerfile"]).is_file()
        ]
        assert not missing, f"matrix builds a Containerfile that is not here: {missing}"

    def test_every_pushed_image_is_under_the_oss_prefix(self, workflow):
        images = [
            step["with"]["images"]
            for step in workflow["jobs"]["publish"]["steps"]
            if step.get("with", {}).get("images")
        ]
        assert images, "no step declares an image name"
        assert all(image.startswith(IMAGE_PREFIX) for image in images), images

    def test_the_build_pushes_and_is_amd64(self, workflow):
        build = next(
            step for step in workflow["jobs"]["publish"]["steps"]
            if step.get("with", {}).get("push") is True
        )
        # arm64 would ship an `oc` that cannot run: the Containerfile's client
        # tarball is amd64. Cross-building is a change to that layer.
        assert build["with"]["platforms"] == "linux/amd64"


class TestTheInstallDocNamesThePublishedImages:
    def test_install_md_references_each_published_image(self):
        text = (PROJECT_DIR / "docs" / "operating" / "install.md").read_text()
        missing = sorted(
            name for name in PUBLISHED if f"{IMAGE_PREFIX}{name}" not in text
        )
        assert not missing, f"install.md does not name the published image for: {missing}"

    def test_the_doc_no_longer_claims_nothing_is_published(self):
        text = (PROJECT_DIR / "docs" / "operating" / "install.md").read_text()
        assert "The chart does not build or publish images" not in text
