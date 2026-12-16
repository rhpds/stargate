"""The refresh loop must survive its own housekeeping, and say so when it does not.

On 2026-11-30 one API replica stopped refreshing for three days. The MV
refresh loop died on the last statement of an iteration -- ``_cleanup_scan_history``
-- because both replicas prune the same ``scan-history`` directory and a
sibling deleted a file between that function's ``glob()`` and ``stat()``.
The FileNotFoundError escaped every ``try`` in the loop, the thread ended,
and ``/health`` kept serving the last measurement as ``ok``.

Two properties are pinned here: cleanup tolerates files that vanish under
it, and a measurement that stopped updating ages out of ``ok``.
"""

import json
import os
import pathlib
import time
from datetime import datetime, timedelta, timezone

import pytest


class _StubDB:
    """Minimal session: health() only needs the SELECT 1 probe to succeed."""

    def execute(self, *args, **kwargs):
        return None


@pytest.fixture
def health_env(monkeypatch):
    """Make /health deterministic: no network, no real scan files."""
    from api.routers import health as health_mod

    monkeypatch.setattr(health_mod, "_load_latest_scan", lambda: [
        {"timestamp": datetime.now(timezone.utc).isoformat()}
    ])
    monkeypatch.setattr(health_mod, "_check_llm_status", lambda: "ok")
    monkeypatch.setattr(health_mod, "_check_executor_kubeconfig", lambda: "ok")
    monkeypatch.setattr(health_mod, "_check_sandbox_api", lambda: "ok")
    # Babylon scan age is read from whatever `scan-history` this checkout happens
    # to have, which is empty in CI and machine-dependent everywhere else. Pin it
    # fresh for the same reason AAP is pinned: a test about Tier-3 must not be
    # decoded by an unrelated component's `unknown`.
    monkeypatch.setattr(health_mod, "_babylon_scan_age", lambda: 60)
    # Phase 3b's `collectors` component reads the Babylon artifact itself, so it
    # needs the same treatment for the same reason: an absent artifact is
    # `unknown`, and a test about Tier-3 must not be decided by it. A clean,
    # complete artifact pins the component `ok`; `test_health_failed_collectors.py`
    # covers the failed and absent cases.
    monkeypatch.setattr(
        health_mod,
        "_load_latest_babylon",
        lambda: {"_cycle_complete": True, "pools": {"total_pools": 1}},
    )
    # AAP metric freshness asks the database for the newest row's age. This
    # suite's _StubDB cannot answer that (it only implements the SELECT 1
    # probe), and the `unknown` fallback would degrade the overall verdict in a
    # test whose subject is Tier-3. Pin it fresh, like the three checks above.
    from db import repository

    monkeypatch.setattr(repository, "latest_aap_metric_age", lambda db: 60.0)
    return health_mod


def _publish_tier3(monkeypatch, computed_at, sweep_age=60):
    """Point health at a cached Tier-3 payload measured at ``computed_at``."""
    from api import tier3_freshness

    payload = {
        "clusters": [{
            "cluster": "ocpv03",
            "live": 1,
            "scanned": 1,
            "never_scanned": 0,
            "sweep_age_seconds": sweep_age,
            "last_scan_age_seconds": 1,
        }],
        "target_seconds": 7200.0,
        "computed_at": computed_at.isoformat(),
    }
    monkeypatch.setattr(tier3_freshness, "cached", lambda: payload)


def test_health_reports_fresh_tier3_as_ok(health_env, monkeypatch):
    _publish_tier3(monkeypatch, datetime.now(timezone.utc) - timedelta(seconds=30))

    body = health_env.health(_StubDB())

    assert body["components"]["tier3"] == "ok"
    assert body["status"] == "ok"


def test_health_marks_a_dead_loop_stale_instead_of_repeating_ok(health_env, monkeypatch):
    # The exact shape seen in production: a payload frozen three days ago,
    # while every cluster in it still looks well within its sweep target.
    _publish_tier3(monkeypatch, datetime.now(timezone.utc) - timedelta(days=3))

    body = health_env.health(_StubDB())

    assert body["components"]["tier3_detail"]["stale_clusters"] == []
    assert body["components"]["tier3"] == "stale"
    assert body["components"]["tier3_detail"]["measurement_age_seconds"] > 900
    assert body["status"] == "degraded"


def test_cleanup_tolerates_files_vanishing_under_it(monkeypatch, tmp_path):
    """A sibling replica unlinking a file mid-scan must not kill the loop."""
    from api import app as app_mod

    scan_dir = tmp_path / "scan-history"
    scan_dir.mkdir()
    old = time.time() - 7200  # older than the 1h immunity window
    for name in ("old-a.json", "old-b.json", "old-c.json"):
        path = scan_dir / name
        path.write_text("{}")
        os.utime(path, (old, old))

    # api/app.py resolves scan-history as Path(__file__).parent.parent.
    monkeypatch.setattr(app_mod, "__file__", str(tmp_path / "api" / "app.py"))

    real_stat = pathlib.Path.stat

    def stat_with_a_vanishing_file(self, *args, **kwargs):
        if self.name == "old-b.json":
            # The sibling replica unlinks it, so stat() finds nothing left.
            self.unlink()
            raise FileNotFoundError(str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "stat", stat_with_a_vanishing_file)

    # Must not raise: this is what escaped the loop in production.
    app_mod._cleanup_scan_history(max_files=1)

    # The surviving files are still pruned down to the limit.
    remaining = sorted(p.name for p in scan_dir.glob("*.json"))
    assert "old-b.json" not in remaining
    assert len(remaining) == 1


def test_cleanup_still_prunes_to_the_limit(monkeypatch, tmp_path):
    """The hardening must not disable ordinary pruning."""
    from api import app as app_mod

    scan_dir = tmp_path / "scan-history"
    scan_dir.mkdir()
    old = time.time() - 7200
    for i, name in enumerate(("a.json", "b.json", "c.json", "d.json")):
        path = scan_dir / name
        path.write_text(json.dumps({"i": i}))
        os.utime(path, (old, old))

    monkeypatch.setattr(app_mod, "__file__", str(tmp_path / "api" / "app.py"))

    app_mod._cleanup_scan_history(max_files=2)

    assert len(sorted(scan_dir.glob("*.json"))) == 2
