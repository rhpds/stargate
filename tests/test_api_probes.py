"""The api probes must be cheap, and must not pretend to gate on anything.

Both api pods logged readiness-probe `context deadline exceeded` on 2026-12-11
(16 and 21 occurrences) while serving normally, with no restarts — because
`failureThreshold: 3` was never reached consecutively. The probe was pointed at
`/health`, which:

* never sets a status code. `api/routers/health.py` has no `HTTPException`; it
  computes `degraded` and `error` into the response body and returns 200
  regardless. So the readiness probe could not have been gating on database or
  scanner health in the first place.
* does three expensive things per call — `SELECT 1`, `subprocess.run(["oc",
  "whoami"])` and `urlopen` against the sandbox API — one of which reached
  0.84 s in production and another of which carries a 3 s internal timeout,
  against a 3 s probe budget.

`/healthz` is the probe target now: no dependencies, no I/O, and no chance of
answering non-200 while the process is up. `/health` remains the diagnostic
surface and keeps all of its checks.
"""

from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
API_TEMPLATE = PROJECT_DIR / "deploy" / "helm" / "stargate" / "templates" / "api.yaml"


def test_healthz_does_no_io():
    """The probe target must not touch a database, a subprocess or the network.

    A signature check is the honest version of this test: `db: Session =
    Depends(get_db)` would show up as a parameter, and the expensive helpers are
    only reachable from `health()`. Asserting "no I/O" by mocking three modules
    would pass even if a fourth were added.
    """
    from api.routers.health import healthz

    assert healthz.__code__.co_argcount == 0, (
        "healthz must not take dependencies; a probe target with a DB session "
        "is a readiness gate that fails when the database is down"
    )
    assert healthz() == {"status": "ok", "service": "stargate"}


def test_healthz_answers_200_through_the_whole_stack():
    """Not just registered — reachable after the routers and middleware build.

    `app.routes` is not the place to look: the FastAPI version here wraps
    included routers in `_IncludedRouter` until the app is built, so a naive
    iteration sees no health paths at all. Asking the app is the real check.
    """
    from fastapi.testclient import TestClient

    from api.app import app

    response = TestClient(app).get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "stargate"}

    # The diagnostic surface must survive: downgrading the probes is not a
    # reason to remove what dashboards and humans read.
    assert "/health" in app.openapi()["paths"]


def test_probe_traffic_is_not_logged_or_measured():
    """A 10-second readiness probe must not dominate the request log."""
    from api.app import _QUIET_PATHS

    assert "/healthz" in _QUIET_PATHS


def test_chart_probes_target_healthz():
    lines = [line.strip() for line in API_TEMPLATE.read_text().splitlines()]

    assert lines.count("path: /healthz") == 2, (
        "both the liveness and readiness probes must target /healthz"
    )
    assert "path: /health" not in lines, (
        "a probe still targets /health, which never returns non-200 and costs "
        "a DB round-trip plus a subprocess"
    )


def test_probe_timeouts_are_shorter_than_the_handler_they_left_behind():
    """Guard the intent, not just the path: no 3 s budget over a 3 s timeout."""
    text = API_TEMPLATE.read_text()
    probe_block = text[text.index("livenessProbe:"):text.index("{{- if .Values.oauth.enabled }}")]
    timeouts = [
        int(line.split(":")[1]) for line in probe_block.splitlines()
        if line.strip().startswith("timeoutSeconds:")
    ]
    assert timeouts == [2, 2], f"expected tight probe budgets, got {timeouts}"
