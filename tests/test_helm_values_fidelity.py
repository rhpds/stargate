"""The chart's values files must describe the templates that consume them.

`helm-reconciliation.md` had to be written because production drifted from the
chart for four months without anything failing. Two of the drift mechanisms are
pure file-level bugs, and both were live on 2026-12-09:

* `STARGATE_DB_SIZE_BUDGET_GB` and `STARGATE_SCAN_SNAPSHOT_*` sat in both
  values files while no template rendered them — configurable-looking knobs
  that reached nothing. The API read their code defaults, so the values were
  decoration.
* `values-infra01.yaml` pinned a six-cluster fleet and two image digests from
  the previous release while production ran eight clusters and newer images.

These tests read the chart as files. They do not need `helm` or a cluster, so
they run in CI, and they fail on the class of bug rather than on one instance.
"""

from collections import Counter
from pathlib import Path

import pytest
import yaml

PROJECT_DIR = Path(__file__).resolve().parent.parent
CHART = PROJECT_DIR / "deploy" / "helm" / "stargate"
TEMPLATES = CHART / "templates"
BASE_VALUES = CHART / "values.yaml"
INFRA01_VALUES = CHART / "values-infra01.yaml"


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def _template_text() -> str:
    return "\n".join(p.read_text() for p in TEMPLATES.glob("*.yaml"))


@pytest.fixture(scope="module")
def base() -> dict:
    return _load(BASE_VALUES)


@pytest.fixture(scope="module")
def infra01() -> dict:
    return _load(INFRA01_VALUES)


class TestFirstClassValuesAreRendered:
    """Every `api.env` key must be consumed by a template.

    A key that is not consumed is worse than a missing one: it reads as
    configuration and silently does nothing.
    """

    def test_every_api_env_key_is_referenced_by_a_template(self, base):
        rendered = set(_template_text().split("api.env.")[1:])
        rendered = {name.split()[0].strip('}"|\'') for name in rendered}
        declared = set(base["api"]["env"])
        assert declared, "values.yaml declares no api.env at all"

        dead = sorted(declared - rendered)
        assert not dead, (
            "these api.env keys are in values.yaml but no template renders "
            f"them, so they configure nothing: {dead}"
        )

    def test_infra01_overrides_only_names_the_chart_knows(self, base, infra01):
        rendered = set(_template_text().split("api.env.")[1:])
        rendered = {name.split()[0].strip('}"|\'') for name in rendered}
        unknown = sorted(set(infra01["api"]["env"]) - rendered)
        assert not unknown, (
            "values-infra01.yaml sets api.env keys the chart never renders, "
            f"so they have no effect: {unknown}"
        )


class TestEnvNamesAreUnique:
    """First-class env and extraEnv must not both name the same variable.

    Kubernetes keeps the *last* duplicate, so a name in both lists silently
    wins in a way nobody reading the values file would guess.
    """

    @pytest.mark.parametrize("values_file", [BASE_VALUES, INFRA01_VALUES])
    def test_no_api_name_appears_in_both_env_and_extra_env(self, values_file):
        api = _load(values_file)["api"]
        first = set(api.get("env") or {})
        extra = [e["name"] for e in api.get("extraEnv") or []]
        overlap = sorted(first & set(extra))
        assert not overlap, f"{values_file.name}: {overlap} defined twice"

    @pytest.mark.parametrize("values_file", [BASE_VALUES, INFRA01_VALUES])
    def test_no_duplicate_extra_env_entries(self, values_file):
        values = _load(values_file)
        sections = [("api", values.get("api") or {}),
                    ("scanner", values.get("scanner") or {}),
                    ("babylonWorker", values.get("babylonWorker") or {})]
        for label, section in sections:
            names = [e["name"] for e in section.get("extraEnv") or []]
            dupes = sorted(n for n, c in Counter(names).items() if c > 1)
            assert not dupes, f"{values_file.name}: {label}.extraEnv repeats {dupes}"


class TestExtraEnvShape:
    """extraEnv entries are raw Kubernetes env entries — shape them correctly.

    `extraEnv` exists so `valueFrom` can be expressed at all. An entry with
    both `value` and `valueFrom`, or with neither, is rejected by the API
    server at apply time, which is a bad place to find out.
    """

    @pytest.mark.parametrize("values_file", [BASE_VALUES, INFRA01_VALUES])
    def test_each_entry_has_exactly_one_source(self, values_file):
        values = _load(values_file)
        entries = []
        for section in (values.get("api"), values.get("scanner"), values.get("babylonWorker")):
            entries += (section or {}).get("extraEnv") or []
        for entry in entries:
            assert entry.get("name"), f"unnamed extraEnv entry: {entry}"
            sources = [k for k in ("value", "valueFrom") if k in entry]
            assert len(sources) == 1, (
                f"{entry['name']} needs exactly one of value/valueFrom, has {sources}"
            )

    def test_secret_refs_name_a_key_not_a_value(self, infra01):
        refs = [e for e in infra01["api"]["extraEnv"] if "valueFrom" in e]
        assert refs, "infra01 reads secrets through extraEnv; none were found"
        for entry in refs:
            ref = entry["valueFrom"]["secretKeyRef"]
            assert ref["name"] == "stargate-secrets", entry["name"]
            assert ref.get("key"), f"{entry['name']} has no secret key"


class TestInfra01StaysFaithfulToWhatRuns:
    """The properties of this file that a no-op upgrade depends on."""

    def test_the_fleet_is_the_eight_clusters_production_scans(self, infra01):
        fleet = [c.strip() for c in infra01["scanner"]["clusters"].split(",")]
        assert len(fleet) == len(set(fleet)), "duplicate cluster in the fleet"
        assert "ocpv05" not in fleet, "ocpv05 is retired; its API host does not resolve"
        assert fleet == sorted(fleet), "keep the roster sorted so diffs stay readable"

    def test_images_are_pinned_by_digest_not_tag(self, infra01):
        for section in ("api", "scanner", "babylonWorker", "frontend"):
            image = infra01[section]["image"]
            assert "@sha256:" in image, f"{section}.image is not digest-pinned: {image}"
            assert not image.endswith(":latest"), section

    def test_postgres_storage_matches_the_bound_claim(self, infra01):
        # 300Gi, matching the claim (grown 2026-11-30). The previous 80Gi was
        # load-bearing, not harmless: helm's update pass patches every object
        # and collects the errors, then returns *before* deleting the objects
        # that left the manifest if it collected any (pkg/kube/client.go,
        # v3.17.3). The rejected shrink was the error that kept
        # Secret/stargate-secrets from being deleted.
        #
        # Matching the claim releases that brake, so the protection is now the
        # Secret's own helm.sh/resource-policy: keep (annotated 2026-12-10,
        # verified live before this value changed). A unit test cannot see the
        # cluster: if that annotation is ever removed, this value must go back
        # to 80Gi or the chart must stop leaving the Secret out of the render.
        # See docs/operating/helm-reconciliation.md §1.2.
        assert infra01["postgres"]["storage"] == "300Gi"

    def test_the_chart_never_renders_over_the_hand_managed_secret(self, infra01):
        # infra01's stargate-secrets has eleven keys; the values-driven Secret
        # carries three. Rendering it would delete the other eight.
        assert infra01["secrets"]["create"] is False

    def test_fresh_installs_do_get_a_secret(self, base):
        assert base["secrets"]["create"] is True

    def test_source_ingestion_is_on_because_production_runs_it(self, infra01):
        assert infra01["api"]["env"]["STARGATE_GATE_SOURCE_INGESTION"] == "true"

    def test_knowledge_retrieval_matches_the_decided_live_state(self, infra01):
        # Decided 2026-12-10: retrieve reviewed entries at claim time, so the
        # 9 re-keyed entries are actually exercised. This does NOT feed the
        # investigation prompt yet; that is a separate change.
        assert infra01["api"]["env"]["STARGATE_GATE_KNOWLEDGE_RETRIEVAL"] == "true"

    def test_remediation_stays_a_dry_run(self, infra01):
        env = {e["name"]: e["value"] for e in infra01["api"]["extraEnv"] if "value" in e}
        assert env["STARGATE_DRY_RUN"] == "true"
        assert env["STARGATE_EXECUTION_TARGET"] == "test"


class TestOverlayBoundaryIsVisibleInTheValues:
    """RHDP-only endpoints must be tagged, and never reach the base file.

    At M4 the overlay entries move to a separate values file. Keeping them out
    of `values.yaml` now means the split is a move, not a hunt.
    """

    OVERLAY_NAMES = {
        "STARGATE_AAP_EVENT0_URL",
        "STARGATE_AAP_EVENT0_USER",
        "STARGATE_AAP_EVENT0_PASS",
        "STARGATE_DEMOLITION_URL",
        "STARGATE_LABAGATOR_URL",
        "STARGATE_SANDBOX_API_METRICS_URL",
        "STARGATE_GEOLUX_URL",
        "STARGATE_GEOLUX_API_KEY",
        "STARGATE_GEOLUX_FORWARD_PASSED",
        "STARGATE_ROTATION_SYNC_ENABLED",
        "STARGATE_ROTATION_LINKS",
    }

    def test_infra01_values_carry_every_overlay_endpoint(self, infra01):
        names = {e["name"] for e in infra01["api"]["extraEnv"]}
        missing = sorted(self.OVERLAY_NAMES - names)
        assert not missing, f"overlay endpoints missing from values-infra01.yaml: {missing}"

    def test_the_base_chart_mentions_no_rhdp_endpoint(self):
        text = BASE_VALUES.read_text()
        leaked = sorted(name for name in self.OVERLAY_NAMES if name in text)
        assert not leaked, f"RHDP endpoints leaked into the base values: {leaked}"

    def test_the_base_chart_carries_no_rhdp_service_host(self):
        """A `.svc` host in the base values only resolves inside RHDP."""
        text = BASE_VALUES.read_text()
        hosts = [line.strip() for line in text.splitlines()
                 if ".svc" in line and not line.strip().startswith("#")]
        assert not hosts, f"RHDP service hosts leaked into the base values: {hosts}"

    def test_the_scanner_sandbox_url_ships_empty(self, base):
        """Empty is a supported mode: resolution is skipped, scanning is not."""
        assert base["scanner"]["sandboxApiUrl"] == ""

    def test_infra01_still_points_the_scanner_at_the_sandbox_api(self, infra01):
        """The empty base default must not have removed infra01's endpoint."""
        assert infra01["scanner"]["sandboxApiUrl"].endswith(
            "babylon-sandbox-api.svc:8080"
        )

    def test_the_overlay_group_is_announced_in_the_file(self):
        text = INFRA01_VALUES.read_text()
        marker = "--- RHDP overlay"
        assert marker in text, "the overlay entries need their M4 move-marker"
        # Everything after the marker that is an env name is overlay; this
        # catches an entry added below it by someone who meant it as core.
        tail = text.split(marker, 1)[1]
        listed = [line.split("name:", 1)[1].strip()
                  for line in tail.splitlines() if line.strip().startswith("- name:")]
        assert set(listed) <= self.OVERLAY_NAMES, (
            f"entries below the overlay marker are not overlay: {sorted(set(listed) - self.OVERLAY_NAMES)}"
        )
