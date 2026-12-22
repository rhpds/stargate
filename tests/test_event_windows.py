"""Declared event windows: baselines must not inherit rehearsal/event load.

RH1 (Jan 18-22 2027) is preceded by ~3 weeks of rehearsal-scale provisioning.
Every rolling baseline that compares against "recent" data inherits that load.
The windows are DATA (env-declared, W4 in the RH1 infra work plan); until one
is declared every consumer here must behave exactly as before.

Pinned behaviors:
* parsing is forgiving — malformed entries are skipped, never crash the caller
* a date-only ``end`` means the whole day (exclusive next-midnight boundary)
* ``build_catalog_baselines`` excludes window rows from the failure profile
* ``detect_cluster_saturation`` excludes window rows from the BASELINE read
  only — the current window keeps everything, because event-day capacity
  incidents are what the detector exists to catch
* the saturation report names the windows it excluded, so a reader can tell
  an event-excluded baseline from a clean one
"""

import json
from datetime import datetime, timedelta, timezone

from engine.event_windows import in_event_window, load_event_windows


def _env(monkeypatch, windows):
    if windows is None:
        monkeypatch.delenv("STARGATE_EVENT_WINDOWS", raising=False)
    else:
        monkeypatch.setenv("STARGATE_EVENT_WINDOWS", json.dumps(windows))


class TestParsing:
    def test_no_env_means_no_windows(self, monkeypatch):
        _env(monkeypatch, None)
        assert load_event_windows() == []
        assert in_event_window(datetime(2027, 1, 19, tzinfo=timezone.utc)) is None

    def test_date_only_end_is_the_whole_day(self, monkeypatch):
        _env(monkeypatch, [{"label": "rh1-event", "start": "2027-01-18", "end": "2027-01-22"}])
        windows = load_event_windows()
        assert len(windows) == 1
        assert windows[0].label == "rh1-event"
        # Jan 22 23:59 is inside; Jan 23 00:00 is not.
        assert in_event_window(datetime(2027, 1, 22, 23, 59, tzinfo=timezone.utc)) == "rh1-event"
        assert in_event_window(datetime(2027, 1, 23, tzinfo=timezone.utc)) is None

    def test_malformed_json_is_skipped(self, monkeypatch):
        monkeypatch.setenv("STARGATE_EVENT_WINDOWS", "not json")
        assert load_event_windows() == []

    def test_malformed_entries_are_skipped(self, monkeypatch):
        _env(monkeypatch, [
            {"label": "x", "start": "2027-01-18"},                       # no end
            {"label": "y", "start": "bad", "end": "2027-01-20"},          # bad start
            {"label": "z", "start": "2027-01-20", "end": "2027-01-18"},   # inverted
        ])
        assert load_event_windows() == []

    def test_env_change_is_reread(self, monkeypatch):
        _env(monkeypatch, [{"label": "a", "start": "2027-01-18", "end": "2027-01-19"}])
        assert load_event_windows()[0].label == "a"
        _env(monkeypatch, [{"label": "b", "start": "2027-01-18", "end": "2027-01-19"}])
        assert load_event_windows()[0].label == "b"


class TestExclusionConditionInert:
    def test_inert_without_windows(self, monkeypatch):
        from db.models import EvaluationRecord
        from engine.event_windows import exclusion_condition
        _env(monkeypatch, None)
        assert exclusion_condition(EvaluationRecord.evaluated_at) is None


class TestBaselineConsumers:
    def _seed_eval(self, db, lab, at, outcome="fail", fc="pods_not_ready"):
        from db.models import EvaluationRecord
        db.add(EvaluationRecord(
            run_id=f"run-{lab}-{at.isoformat()}-{fc}", stage_id="deployment-ready",
            outcome=outcome, failure_class=fc if outcome == "fail" else None,
            message="x", criteria_results=[], lab_code=lab,
            cluster_name="ocpv09", evaluated_at=at,
        ))
        db.commit()

    def test_catalog_baselines_exclude_declared_window_rows(self, db, monkeypatch):
        from engine.attention_classifier import build_catalog_baselines
        now = datetime.now(timezone.utc)
        # Outside the window: 4 passes. Inside: 96 fails.
        for i in range(4):
            self._seed_eval(db, "sandbox-a-lab", now - timedelta(days=4), outcome="pass")
        for i in range(96):
            self._seed_eval(db, "sandbox-a-lab", now - timedelta(days=1, minutes=i))

        _env(monkeypatch, None)
        dirty = build_catalog_baselines(db, hours=168)
        assert dirty["lab"]["total_evals"] == 100

        _env(monkeypatch, [{
            "label": "rh1-rehearsal",
            "start": (now - timedelta(days=2)).isoformat(),
            "end": now.isoformat(),
        }])
        clean = build_catalog_baselines(db, hours=168)
        # The 96 in-window fails drop out; the 4 outside-window passes remain.
        assert clean["lab"]["total_evals"] == 4

    def test_saturation_baseline_excludes_windows_and_reports_them(self, db, monkeypatch):
        from engine.cluster_saturation import detect_cluster_saturation
        now = datetime.now(timezone.utc)
        # Current window: elevated failures.
        for i in range(30):
            self._seed_eval(db, f"sandbox-s{i}-lab", now - timedelta(minutes=i * 5))
        # Baseline week: quiet volume outside the declared window.
        for i in range(200):
            self._seed_eval(db, f"sandbox-q{i}-lab", now - timedelta(days=4, minutes=i))

        _env(monkeypatch, [{
            "label": "rh1-rehearsal",
            "start": (now - timedelta(days=3)).isoformat(),
            "end": (now + timedelta(hours=1)).isoformat(),
        }])

        result = detect_cluster_saturation(
            db, window_end=now, window_hours=6, baseline_days=7,
            min_window_fails=5, min_window_total=10, min_baseline_total=20,
        )
        assert result["event_window_active"] == "rh1-rehearsal"
        assert "rh1-rehearsal" in result["baseline_excluded_windows"]
        # The current window is NOT excluded: all 30 window evaluations count.
        window_cluster = next(
            c for c in result["clusters"] if c["cluster"] == "ocpv09"
        )
        assert window_cluster["signals"]["rate_spike"]["window_total"] >= 30
