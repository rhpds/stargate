"""A fresh StarGate install has to be installable, not just renderable.

`helm-reconciliation.md` found the chart could not be installed at all: routes
were required with no default, the images were months old, and — the part that
`helm template` will happily print and Kubernetes will happily refuse — three
workloads mounted `secret/stargate-kubeconfigs`, which no template ever created.
A stock install reached `ContainerCreating` and stayed there.

The fix has two halves, and both are pinned here:

* the chart refuses to render until cluster credentials are supplied, because a
  scanner that starts with no credentials logs one line per cluster and then
  scans nothing — the failure mode `scripts/deploy-infra01.sh` exists to
  prevent;
* when they are supplied, every secret a pod mounts is one the render creates.

These tests run the real `helm`, so they skip where it is not installed. CI
installs it (see `.github/workflows/ci.yml`), which is what stops the chart
from going four months without being rendered again.
"""

import subprocess
import shutil

import pytest
import yaml

from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
CHART = PROJECT_DIR / "deploy" / "helm" / "stargate"
INFRA01_VALUES = CHART / "values-infra01.yaml"

HELM = shutil.which("helm")

# Captured before `tests/conftest.py` replaces `subprocess.Popen`.
_REAL_POPEN = subprocess.Popen

pytestmark = pytest.mark.skipif(HELM is None, reason="helm is not installed")


@pytest.fixture(autouse=True)
def _run_helm_for_real(monkeypatch):
    """Lift the no-subprocess guard for this module only.

    `helm template` is a local binary reading local files: no cluster, no
    network, no credentials. The guard exists to keep tests away from ambient
    services, and rendering the chart is exactly what CI has to prove works.
    """
    monkeypatch.setattr(subprocess, "Popen", _REAL_POPEN)


ROUTES = [
    "--set", "routes.frontend=stargate.example.com",
    "--set", "routes.api=api.stargate.example.com",
]
INSTALL_SECRETS = [
    "--set", "postgres.password=changeme",
    "--set", "secrets.adminApiKey=admin",
    "--set", "secrets.litellmApiKey=llm",
]

KUBECONFIG = """apiVersion: v1
kind: Config
clusters:
  - name: {name}
    cluster:
      server: https://{name}.example.com:6443
      insecure-skip-tls-verify: true
contexts:
  - name: {name}
    context:
      cluster: {name}
      user: {name}
current-context: {name}
users:
  - name: {name}
    user:
      token: placeholder
"""


def _render(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [HELM, "template", "stargate", str(CHART), *args],
        capture_output=True,
        text=True,
    )


def _kubeconfig_flag(tmp_path: Path, name: str) -> list[str]:
    path = tmp_path / f"kubeconfig-{name}"
    path.write_text(KUBECONFIG.format(name=name))
    return ["--set-file", f"secrets.kubeconfigs.clusters.{name}={path}"]


def _documents(result: subprocess.CompletedProcess) -> list[dict]:
    assert result.returncode == 0, result.stderr
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def _deployments(docs: list[dict]) -> dict[str, dict]:
    return {d["metadata"]["name"]: d for d in docs if d.get("kind") == "Deployment"}


def _mounted_secrets(deployment: dict) -> list[tuple[str, bool]]:
    """(secretName, optional) for every secret volume in a pod template."""
    volumes = deployment["spec"]["template"]["spec"].get("volumes", [])
    return [
        (v["secret"]["secretName"], bool(v["secret"].get("optional")))
        for v in volumes
        if "secret" in v
    ]


def _env(deployment: dict) -> dict[str, str]:
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e.get("value") for e in container.get("env", [])}


class TestAStockInstallRefusesToRender:
    """The chart names what is missing instead of deploying a blind scanner."""

    def test_no_credentials_fails_and_names_the_values(self):
        result = _render(*ROUTES, *INSTALL_SECRETS)

        assert result.returncode != 0
        assert "secrets.kubeconfigs" in result.stderr
        # The message has to say what to do, not just that something is empty.
        assert "--set-file" in result.stderr

    def test_a_named_existing_secret_still_needs_a_fleet(self, tmp_path):
        """The chart cannot read a Secret it does not render, so it asks."""
        result = _render(
            *ROUTES,
            *INSTALL_SECRETS,
            "--set", "secrets.kubeconfigs.existingSecret=stargate-kubeconfigs",
        )

        assert result.returncode != 0
        assert "No clusters to scan" in result.stderr

    def test_a_fleet_larger_than_the_credentials_fails(self, tmp_path):
        """A cluster with no kubeconfig scans as empty, which looks quiet."""
        result = _render(
            *ROUTES,
            *INSTALL_SECRETS,
            *_kubeconfig_flag(tmp_path, "alpha"),
            "--set-string", r"scanner.clusters=alpha\,beta",
        )

        assert result.returncode != 0
        assert "beta" in result.stderr
        assert "no credential" in result.stderr

    def test_both_credential_paths_at_once_is_refused(self, tmp_path):
        result = _render(
            *ROUTES,
            *INSTALL_SECRETS,
            *_kubeconfig_flag(tmp_path, "alpha"),
            "--set", "secrets.kubeconfigs.existingSecret=stargate-kubeconfigs",
        )

        assert result.returncode != 0
        assert "both set" in result.stderr


class TestASuppliedInstallRenders:
    def test_every_mounted_secret_is_one_the_render_creates(self, tmp_path):
        """The invariant the chart failed for four months.

        `helm template` printed a Deployment mounting a Secret nothing
        created, and only the cluster said no. Anything mounted without
        `optional: true` has to exist after the same render.
        """
        docs = _documents(_render(*ROUTES, *INSTALL_SECRETS, *_kubeconfig_flag(tmp_path, "alpha")))
        rendered = {d["metadata"]["name"] for d in docs if d.get("kind") == "Secret"}

        missing = {
            name: secret
            for name, deployment in _deployments(docs).items()
            for secret, optional in _mounted_secrets(deployment)
            if not optional and secret not in rendered
        }
        assert not missing, (
            "these Deployments mount a Secret that the chart does not render and "
            f"that is not optional, so the pod can never start: {missing}"
        )

    def test_the_kubeconfig_keys_are_the_cluster_names(self, tmp_path):
        docs = _documents(
            _render(
                *ROUTES,
                *INSTALL_SECRETS,
                *_kubeconfig_flag(tmp_path, "alpha"),
                *_kubeconfig_flag(tmp_path, "beta"),
            )
        )
        secret = next(
            d for d in docs
            if d.get("kind") == "Secret" and d["metadata"]["name"] == "stargate-kubeconfigs"
        )

        assert sorted(secret["stringData"]) == ["kubeconfig-alpha", "kubeconfig-beta"]
        assert "alpha" in secret["stringData"]["kubeconfig-alpha"]

    def test_the_fleet_is_derived_from_the_credentials(self, tmp_path):
        """One source of truth: name the clusters once, in the kubeconfigs."""
        docs = _documents(
            _render(
                *ROUTES,
                *INSTALL_SECRETS,
                *_kubeconfig_flag(tmp_path, "zeta"),
                *_kubeconfig_flag(tmp_path, "alpha"),
            )
        )
        deployments = _deployments(docs)

        assert _env(deployments["stargate-api"])["STARGATE_CLUSTERS"] == "alpha,zeta"
        # The scheduler's cluster→kubeconfig map is the same list, so the
        # filename it reads is always the one the chart wrote.
        assert _env(deployments["stargate-scheduler"])["STARGATE_CLUSTERS"] == (
            '{"alpha":"kubeconfig-alpha","zeta":"kubeconfig-zeta"}'
        )
        assert _env(deployments["stargate-babylon-worker"])["STARGATE_CLUSTERS"] == "alpha,zeta"

    def test_an_existing_secret_is_referenced_and_not_rendered(self):
        docs = _documents(
            _render(
                *ROUTES,
                *INSTALL_SECRETS,
                "--set", "secrets.kubeconfigs.existingSecret=my-credentials",
                "--set", "scanner.clusters=alpha",
            )
        )
        rendered = {d["metadata"]["name"] for d in docs if d.get("kind") == "Secret"}

        assert "my-credentials" not in rendered
        for name, deployment in _deployments(docs).items():
            for secret, _ in _mounted_secrets(deployment):
                assert secret != "stargate-kubeconfigs", (
                    f"{name} mounts the default secret name even though the values "
                    "name an existing one"
                )

    def test_the_executor_kubeconfig_is_optional(self, tmp_path):
        """Dry-run installs have no executor credential and must still start."""
        docs = _documents(_render(*ROUTES, *INSTALL_SECRETS, *_kubeconfig_flag(tmp_path, "alpha")))
        secret = next(
            d for d in docs
            if d.get("kind") == "Secret" and d["metadata"]["name"] == "stargate-kubeconfigs"
        )

        assert "kubeconfig-executor" not in secret["stringData"]


class TestThePullSecretReachesEveryWorkload:
    """An authenticated registry is the normal case, not the exception.

    Before `imagePullSecrets` existed the install path told the operator to
    link the secret to the ServiceAccounts — which postgres does not have, so
    one workload could never pull from the same registry as the other four.
    """

    def test_a_supplied_pull_secret_lands_on_every_deployment(self, tmp_path):
        docs = _documents(
            _render(
                *ROUTES,
                *INSTALL_SECRETS,
                *_kubeconfig_flag(tmp_path, "alpha"),
                "--set", "imagePullSecrets[0].name=quay-pull",
            )
        )
        deployments = _deployments(docs)
        assert len(deployments) == 5, sorted(deployments)

        missing = [
            name for name, deployment in deployments.items()
            if deployment["spec"]["template"]["spec"].get("imagePullSecrets")
            != [{"name": "quay-pull"}]
        ]
        assert not missing, f"these Deployments cannot pull the release image: {missing}"

    def test_no_pull_secret_is_rendered_unless_one_is_supplied(self, tmp_path):
        """The chart must not invent a secret name an operator never created."""
        result = _render(*ROUTES, *INSTALL_SECRETS, *_kubeconfig_flag(tmp_path, "alpha"))

        assert "imagePullSecrets" not in result.stdout

class TestOAuthIsInstallable:
    """The proxies mount a cookie secret the chart used to never create.

    `oauth.cookieSecret` sat in both values files for months and no template
    read it, so an OCP-shaped install (oauth on) reached ContainerCreating for
    the same reason as the scanner: a mounted Secret nobody created.
    """

    def test_an_enabled_proxy_refuses_to_render_without_a_key(self, tmp_path):
        result = _render(
            *ROUTES,
            *INSTALL_SECRETS,
            *_kubeconfig_flag(tmp_path, "alpha"),
            "--set", "oauth.enabled=true",
        )

        assert result.returncode != 0
        assert "cookie" in result.stderr
        assert "cookieSecret" in result.stderr

    def test_an_enabled_proxy_renders_its_cookie_secret(self, tmp_path):
        docs = _documents(
            _render(
                *ROUTES,
                *INSTALL_SECRETS,
                *_kubeconfig_flag(tmp_path, "alpha"),
                "--set", "oauth.enabled=true",
                "--set", "oauth.cookieSecret=0123456789abcdef0123456789abcdef",
            )
        )
        rendered = {d["metadata"]["name"] for d in docs if d.get("kind") == "Secret"}

        assert "stargate-oauth-cookie" in rendered
        for name, deployment in _deployments(docs).items():
            for secret, optional in _mounted_secrets(deployment):
                assert optional or secret in rendered, f"{name} mounts missing {secret}"

    def test_an_existing_cookie_secret_is_mounted_not_rendered(self, tmp_path):
        docs = _documents(
            _render(
                *ROUTES,
                *INSTALL_SECRETS,
                *_kubeconfig_flag(tmp_path, "alpha"),
                "--set", "oauth.enabled=true",
                "--set", "oauth.cookieSecretExisting=true",
            )
        )
        rendered = {d["metadata"]["name"] for d in docs if d.get("kind") == "Secret"}

        assert "stargate-oauth-cookie" not in rendered


class TestInfra01KeepsItsHandManagedSecret:
    """The provider path must not start rendering over production."""

    def test_the_render_names_the_existing_secret(self):
        result = _render("-f", str(INFRA01_VALUES))
        docs = _documents(result)
        rendered = {d["metadata"]["name"] for d in docs if d.get("kind") == "Secret"}

        assert "stargate-kubeconfigs" not in rendered, (
            "values-infra01.yaml must not render the cluster credential Secret; "
            "scripts/deploy-infra01.sh creates and merges it"
        )
        mounted = {
            secret
            for deployment in _deployments(docs).values()
            for secret, _ in _mounted_secrets(deployment)
        }
        assert "stargate-kubeconfigs" in mounted

    def test_the_cookie_secret_is_not_rendered_either(self):
        """infra01's cookie secret was created with kubectl on 2026-07-17.

        Rendering it would rotate every session on the next upgrade.
        """
        docs = _documents(_render("-f", str(INFRA01_VALUES)))
        rendered = {d["metadata"]["name"] for d in docs if d.get("kind") == "Secret"}

        assert "stargate-oauth-cookie" not in rendered
        mounted = {
            secret
            for deployment in _deployments(docs).values()
            for secret, _ in _mounted_secrets(deployment)
        }
        assert "stargate-oauth-cookie" in mounted


class TestSingleWriterVolumesAreNotRolled:
    """A ReadWriteOnce volume and a default RollingUpdate deadlock.

    Observed on the 2026-12-10 upgrade: changing the postgres memory limit
    created the replacement pod before terminating the old one, and the new pod
    could never attach the claim —

        Multi-Attach error for volume "pvc-a99f0791-..."
        Volume is already used by pod(s) stargate-postgres-789985659d-s749s

    — while the old pod was only removed once the new one was Ready, so the
    rollout could not complete on its own. The volume had to be freed by hand.

    The rule is per-volume: whatever mounts a `ReadWriteOnce` claim must
    terminate before it starts. Anything on a shared claim keeps the default,
    because there a surge costs nothing.
    """

    def test_postgres_is_recreated_not_rolled(self):
        docs = _documents(_render("-f", str(INFRA01_VALUES)))
        postgres = _deployments(docs)["stargate-postgres"]

        strategy = postgres["spec"].get("strategy", {})
        assert strategy.get("type") == "Recreate", (
            "stargate-postgres mounts a ReadWriteOnce claim; with RollingUpdate "
            "its replacement pod stalls on Multi-Attach and the rollout never "
            "completes"
        )

    def test_the_read_write_once_claims_are_the_ones_that_recreate(self):
        """Every workload on an RWO claim is Recreate; none is left to chance."""
        docs = _documents(_render("-f", str(INFRA01_VALUES)))
        rwo = {
            d["metadata"]["name"]
            for d in docs
            if d.get("kind") == "PersistentVolumeClaim"
            and "ReadWriteOnce" in d["spec"].get("accessModes", [])
        }
        assert rwo == {"stargate-postgres-pvc"}, rwo

        for name, deployment in _deployments(docs).items():
            claims = {
                v["persistentVolumeClaim"]["claimName"]
                for v in deployment["spec"]["template"]["spec"].get("volumes", [])
                if "persistentVolumeClaim" in v
            }
            if not claims & rwo:
                continue
            assert deployment["spec"].get("strategy", {}).get("type") == "Recreate", (
                f"{name} mounts {sorted(claims & rwo)}, a ReadWriteOnce claim, "
                "but would roll pods"
            )
