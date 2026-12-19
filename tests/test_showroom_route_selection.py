"""The showroom check must probe the showroom route — not the first route.

Found against 16 Nov evidence: failing runs probed `containerview-*` and even
`adminer-*`, while the showroom route was healthy. Deployment 1/1, pods ready,
endpoints ready, Service 8080→8080.
"""

from cli.worker import _pick_showroom_host


def test_showroom_probe_treats_426_as_unobserved(tmp_path, monkeypatch):
    """A WebSocket-only showroom route answers 426 by design — not a failure.

    Same tri-state as probe_route_health: we learned the route is served, not
    whether the showroom is healthy, so route_reachable must be None.
    """
    import subprocess
    import urllib.error
    from types import SimpleNamespace

    from cli.worker import ClusterWorker

    worker = ClusterWorker.__new__(ClusterWorker)
    worker._env = {}

    routes = subprocess.CompletedProcess(
        args=[], returncode=0,
        stdout="showroom=showroom-x.apps.ocpv06.rhdp.net\n",
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: routes)

    def _426(url, timeout=None, context=None):
        raise urllib.error.HTTPError(url, 426, "Upgrade Required", None, None)

    import urllib.request as urllib_req
    monkeypatch.setattr(urllib_req, "urlopen", _426)

    worker._check_showroom_health("sandbox-x-troshka", str(tmp_path))

    import json
    data = json.loads((tmp_path / "showroom_health.json").read_text())
    status = data["status"]
    assert status["http_status"] == 426
    assert status["route_reachable"] is None
    assert "websocket" in status["error"]


ROUTES = "\n".join([
    "adminer=adminer-z9vlb.apps.ocpv06.rhdp.net",
    "containerview=containerview-z9vlb.apps.ocpv06.rhdp.net",
    "showroom=showroom-z9vlb.apps.ocpv06.rhdp.net",
])


class TestPickShowroomHost:
    def test_ignores_adminer_and_containerview(self):
        assert _pick_showroom_host(ROUTES) == "showroom-z9vlb.apps.ocpv06.rhdp.net"

    def test_returns_empty_when_no_showroom_route_exists(self):
        assert _pick_showroom_host("adminer=a.example.com\nconsole=c.example.com") == ""

    def test_tolerates_blank_and_malformed_lines(self):
        assert _pick_showroom_host("\n\nshowroom=s.example.com\n") == "s.example.com"
