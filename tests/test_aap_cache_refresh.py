"""The lifecycle feed must advance without a human watching a dashboard.

`_record_gap_detections` reads `_shared._aap_cache`. Before this change the
cache was written once at startup and thereafter only by a deployments
dashboard page load, so reclamation ground truth advanced when someone
happened to look — 10 zero-days in the three weeks to 2026-12-07, and no new
`lifecycle_complete` record after the 3 Dec deploy.
"""

import time

from api import app as stargate_app
from api.routers import _shared


def _payload(job_id="42"):
    return {
        "recent_events": [{
            "job_id": job_id, "type": "destroy", "outcome": "success",
            "lab_code": "RHPDS sandbox-open", "catalog_item": "RHPDS sandbox-open",
            "name": "RHPDS sandbox-open.destroy", "finished": "2026-12-07T17:00:00Z",
            "status": "successful",
        }],
        "collection_status": [],
    }


class TestRefreshAapCache:
    def test_a_stale_cache_is_replaced(self, monkeypatch):
        monkeypatch.setattr(
            "collectors.aap.collect_aap.collect_aap_jobs", lambda: _payload("99")
        )
        monkeypatch.setattr(
            _shared, "_aap_cache",
            {"data": _payload("1"), "ts": time.time() - 3600},
            raising=False,
        )

        stargate_app._refresh_aap_cache()

        assert _shared._aap_cache["data"]["recent_events"][0]["job_id"] == "99"
        assert time.time() - _shared._aap_cache["ts"] < 5

    def test_a_fresh_cache_is_left_alone(self, monkeypatch):
        calls = []

        def _collect():
            calls.append(1)
            return _payload("99")

        monkeypatch.setattr("collectors.aap.collect_aap.collect_aap_jobs", _collect)
        monkeypatch.setattr(
            _shared, "_aap_cache",
            {"data": _payload("1"), "ts": time.time() - 30},
            raising=False,
        )

        stargate_app._refresh_aap_cache()

        assert calls == []
        assert _shared._aap_cache["data"]["recent_events"][0]["job_id"] == "1"

    def test_an_empty_collection_does_not_blank_the_cache(self, monkeypatch):
        # An AAP outage must not erase the last known ground truth; the age
        # gauge is what reports the feed has stopped.
        monkeypatch.setattr(
            "collectors.aap.collect_aap.collect_aap_jobs", lambda: {}
        )
        monkeypatch.setattr(
            _shared, "_aap_cache",
            {"data": _payload("1"), "ts": time.time() - 3600},
            raising=False,
        )

        stargate_app._refresh_aap_cache()

        assert _shared._aap_cache["data"]["recent_events"][0]["job_id"] == "1"

    def test_an_empty_cache_is_initialised(self, monkeypatch):
        monkeypatch.setattr(
            "collectors.aap.collect_aap.collect_aap_jobs", lambda: _payload("7")
        )
        # Empty is what an unset cache looks like to the helper: getattr gives
        # None, `or {}` gives this, and an absent ts forces a fetch.
        monkeypatch.setattr(_shared, "_aap_cache", {}, raising=False)

        stargate_app._refresh_aap_cache()

        assert _shared._aap_cache["data"]["recent_events"][0]["job_id"] == "7"
