"""`podman-compose.yml` must describe a stack that can actually talk to itself.

The file claimed to be the "full stack" and could not run it. There was no API
service, so the dashboard proxied to `host.containers.internal:8090` where
nothing listened; the scanners carried `localhost` as the database host, which
inside a container is the container; and the fleet still named `ocpv05`, which
was retired in November.

These tests are file-level on purpose: they need no images and no network, so
they run in CI and fail on the class of bug (a service referring to a name that
does not exist, or to a host that only works on the host machine) rather than on
one instance.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlparse

import pytest
import yaml

PROJECT_DIR = Path(__file__).resolve().parent.parent
COMPOSE_FILE = PROJECT_DIR / "podman-compose.yml"
CHART_VALUES = PROJECT_DIR / "deploy" / "helm" / "stargate" / "values-infra01.yaml"
NGINX_CONF = PROJECT_DIR / "frontend" / "nginx.conf"


def _compose() -> dict:
    return yaml.safe_load(COMPOSE_FILE.read_text())


@pytest.fixture(scope="module")
def compose() -> dict:
    return _compose()


def _services(compose: dict) -> dict:
    return compose["services"]


def _database_host(service: dict) -> str | None:
    url = (service.get("environment") or {}).get("STARGATE_DATABASE_URL")
    if not url:
        return None
    return urlparse(url).hostname


class TestTopology:
    def test_the_stack_has_an_api(self, compose):
        assert "stargate-api" in _services(compose), (
            "no API service: the dashboard and the scanners had nothing to talk to"
        )

    def test_api_is_reachable_on_the_documented_port(self, compose):
        api = _services(compose)["stargate-api"]
        ports = [str(p) for p in api.get("ports", [])]
        assert any("8090" in p for p in ports)

    def test_every_build_dockerfile_exists(self, compose):
        for name, service in _services(compose).items():
            dockerfile = (service.get("build") or {}).get("dockerfile")
            if dockerfile:
                assert (PROJECT_DIR / dockerfile).is_file(), f"{name} builds {dockerfile}, which is missing"

    def test_dependencies_name_real_services(self, compose):
        services = _services(compose)
        for name, service in services.items():
            for dependency in service.get("depends_on") or []:
                assert dependency in services, f"{name} depends on {dependency}, which is not a service"


class TestNetworking:
    def test_database_clients_use_the_postgres_service(self, compose):
        for name, service in _services(compose).items():
            host = _database_host(service)
            if host is None:
                continue
            assert host == "postgres", (
                f"{name} points at {host!r}: inside a container only the compose "
                "service name resolves"
            )

    def test_no_localhost_database_url(self, compose):
        for name, service in _services(compose).items():
            url = (service.get("environment") or {}).get("STARGATE_DATABASE_URL", "")
            assert "localhost" not in url and "127.0.0.1" not in url, name

    def test_frontend_upstream_is_a_service(self, compose):
        """nginx hardcodes `http://stargate-api:8090`; that name must exist."""
        upstreams = set(re.findall(r"proxy_pass\s+http://([A-Za-z0-9_.-]+):\d+", NGINX_CONF.read_text()))
        assert upstreams, "frontend/nginx.conf proxies to nothing?"
        for upstream in upstreams:
            assert upstream in _services(compose), (
                f"nginx proxies to {upstream}, which is not a compose service"
            )

    def test_scanners_post_to_the_api_service(self, compose):
        services = _services(compose)
        for name in ("scheduler", "babylon-worker"):
            api_url = (services[name].get("environment") or {}).get("STARGATE_API_URL", "")
            assert "stargate-api" in api_url, f"{name} does not know where the API is"

    def test_dead_proxy_variable_is_not_advertised(self, compose):
        """API_PROXY_TARGET is read only by the Vite dev server (P1.8)."""
        assert "API_PROXY_TARGET" not in (_services(compose)["frontend"].get("environment") or {})


class TestFleet:
    def _chart_clusters(self) -> str:
        return yaml.safe_load(CHART_VALUES.read_text())["scanner"]["clusters"]

    def _compose_clusters(self, compose) -> str:
        command = _services(compose)["scheduler"]["command"]
        return command[command.index("--clusters") + 1]

    def test_compose_fleet_matches_the_chart(self, compose):
        assert self._compose_clusters(compose) == self._chart_clusters()

    def test_retired_cluster_is_gone(self, compose):
        assert "ocpv05" not in self._compose_clusters(compose), "ocpv05 is retired"

    def test_fleet_is_provisioning_clusters_only(self, compose):
        for host in ("ocpv-infra01", "ocpv-infra02", "ocp-us-east-1"):
            assert host not in self._compose_clusters(compose), (
                f"{host} is not a provisioning cluster and is not scanned"
            )


class TestDryRun:
    def test_local_stack_cannot_remediate(self, compose):
        """A laptop stack must never be the thing that executes an action."""
        for name, service in _services(compose).items():
            env = service.get("environment") or {}
            if "STARGATE_DRY_RUN" in env:
                assert str(env["STARGATE_DRY_RUN"]).lower() == "true", name
