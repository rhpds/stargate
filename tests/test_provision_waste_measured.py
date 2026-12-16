"""Provisioning waste must be measured, not asserted.

`api/routers/admin/monitoring.py` used to compute provisioning waste as
`prov_failed_count * cost * (15 / 60)` with the 15 written inline, and returned
`"avg_wasted_minutes": 15` to API clients in a field whose `avg_` prefix promised a
statistic that nothing computed.

A read-only sweep of 28 real failed provisions on 2026-12-16 measured a mean of 58.3
min (median 46.9, p90 124.3, max 186.0) -- the constant understated it by 3.9x. These
tests pin the two halves of the fix:

  * the collector measures the failing attempt's wall clock, and says `None` rather
    than `0` when it cannot;
  * the API multiplies the measured value, and reports which value it multiplied.
"""

import json
from pathlib import Path

import pytest

from collectors.babylon.collect_anarchy_state import (
    collect_anarchysubject,
    failed_attempt_seconds,
    summarize_subjects,
)

FIXTURES = Path(__file__).parent.parent / "fixtures" / "oc"


def _failed_subject(state="provision-failed", start=None, end=None, action="provision"):
    """A failure with a recorded attempt, shaped like the live objects."""
    status = {"state": state, "conditions": []}
    if start and end:
        status["actions"] = {
            action: {"startTimestamp": start, "completeTimestamp": end, "state": "failed"}
        }
    return {
        "metadata": {"name": f"sandbox-{state}", "namespace": "babylon-anarchy-1"},
        "spec": {"vars": {"current_state": state, "desired_state": "started"}},
        "status": status,
    }


class TestTheCollectorMeasuresTheFailingAttempt:
    def test_a_provision_failure_carries_its_attempt_duration(self):
        ev = collect_anarchysubject(
            _failed_subject(start="2026-12-16T02:00:00Z", end="2026-12-16T03:00:00Z")
        )
        assert ev.observed["failed_action"] == "provision"
        assert ev.observed["failed_attempt_seconds"] == 3600.0

    def test_the_anchor_is_the_action_that_failed_not_always_provision(self):
        """A `start-failed` object's provision succeeded. Aging it from provision
        would report the provisioning time as the failure, which is a different
        number and can be a different order of magnitude."""
        ev = collect_anarchysubject(
            _failed_subject(
                state="start-failed",
                start="2026-12-16T02:00:00Z",
                end="2026-12-16T02:05:00Z",
                action="start",
            )
        )
        assert ev.observed["failed_action"] == "start"
        assert ev.observed["failed_attempt_seconds"] == 300.0

    def test_a_teardown_failure_is_measured_from_its_own_action(self):
        ev = collect_anarchysubject(
            _failed_subject(
                state="destroy-failed",
                start="2026-12-16T02:00:00Z",
                end="2026-12-16T02:30:00Z",
                action="destroy",
            )
        )
        assert ev.observed["failed_action"] == "destroy"
        assert ev.observed["failed_attempt_seconds"] == 1800.0

    def test_towerjobs_is_the_fallback_when_actions_has_expired(self):
        """`removeFinishedActions` retires `actions` after 12h. Without the fallback
        the oldest failures -- the ones that matter most -- would be unmeasurable."""
        subject = _failed_subject()
        subject["status"]["towerJobs"] = {
            "provision": {
                "startTimestamp": "2026-12-15T22:00:00Z",
                "completeTimestamp": "2026-12-15T23:00:00Z",
                "jobStatus": "failed",
            }
        }
        ev = collect_anarchysubject(subject)
        assert ev.observed["failed_attempt_seconds"] == 3600.0

    def test_actions_wins_over_towerjobs_when_both_exist(self):
        subject = _failed_subject(start="2026-12-16T02:00:00Z", end="2026-12-16T03:00:00Z")
        subject["status"]["towerJobs"] = {
            "provision": {
                "startTimestamp": "2026-12-16T02:00:00Z",
                "completeTimestamp": "2026-12-16T02:10:00Z",
            }
        }
        ev = collect_anarchysubject(subject)
        assert ev.observed["failed_attempt_seconds"] == 3600.0

    def test_a_missing_timestamp_is_none_not_zero(self):
        """Zero would silently deflate the mean, and the mean is multiplied by cost."""
        ev = collect_anarchysubject(_failed_subject())
        assert ev.observed["failed_attempt_seconds"] is None

    def test_a_healthy_subject_has_no_failed_attempt(self):
        ev = collect_anarchysubject(json.loads((FIXTURES / "anarchy-healthy" / "anarchysubject.json").read_text()))
        assert ev.observed["failed_action"] == ""
        assert ev.observed["failed_attempt_seconds"] is None

    def test_a_list_of_attempts_uses_the_latest_one(self):
        """Anarchy v2 records repeated attempts as a list; the last is the one that
        left the subject in its current failure state."""
        status = {
            "actions": {
                "provision": [
                    {"startTimestamp": "2026-12-16T01:00:00Z",
                     "completeTimestamp": "2026-12-16T01:01:00Z"},
                    {"startTimestamp": "2026-12-16T02:00:00Z",
                     "completeTimestamp": "2026-12-16T02:30:00Z"},
                ]
            }
        }
        assert failed_attempt_seconds(status, "provision") == 1800.0

    def test_a_reversed_interval_is_rejected_rather_than_negative(self):
        status = {
            "actions": {
                "provision": {"startTimestamp": "2026-12-16T03:00:00Z",
                              "completeTimestamp": "2026-12-16T02:00:00Z"}
            }
        }
        assert failed_attempt_seconds(status, "provision") is None

    def test_an_unparseable_timestamp_does_not_raise(self):
        status = {"actions": {"provision": {"startTimestamp": "not-a-time",
                                            "completeTimestamp": "2026-12-16T02:00:00Z"}}}
        assert failed_attempt_seconds(status, "provision") is None


class TestTheSummaryCarriesTheMeanAndItsSampleSize:
    def test_the_mean_is_the_mean_not_the_median(self):
        """Bimodal on purpose: two instant rejections and two long timeouts. A median
        of the four is ~0.5 min; the mean is what the waste actually is."""
        subjects = [
            _failed_subject(start="2026-12-16T02:00:00Z", end="2026-12-16T02:00:06Z"),
            _failed_subject(start="2026-12-16T02:00:00Z", end="2026-12-16T02:00:12Z"),
            _failed_subject(start="2026-12-16T02:00:00Z", end="2026-12-16T03:00:00Z"),
            _failed_subject(start="2026-12-16T02:00:00Z", end="2026-12-16T04:00:00Z"),
        ]
        summary = summarize_subjects(subjects)
        # (6 + 12 + 3600 + 7200) / 4 / 60 = 45.075 -> 45.1
        assert summary["avg_wasted_minutes"] == 45.1
        assert summary["failed_with_timings"] == 4
        assert summary["failed"] == 4

    def test_a_partial_sample_reports_how_partial_it_is(self):
        subjects = [
            _failed_subject(start="2026-12-16T02:00:00Z", end="2026-12-16T03:00:00Z"),
            _failed_subject(),
        ]
        summary = summarize_subjects(subjects)
        assert summary["failed"] == 2
        assert summary["failed_with_timings"] == 1
        assert summary["avg_wasted_minutes"] == 60.0

    def test_no_timings_is_none_not_zero(self):
        summary = summarize_subjects([_failed_subject(), _failed_subject()])
        assert summary["avg_wasted_minutes"] is None
        assert summary["failed_with_timings"] == 0

    def test_a_healthy_fleet_has_no_waste_figure_and_does_not_crash(self):
        summary = summarize_subjects([{
            "metadata": {"name": "ok", "namespace": "babylon-anarchy-1"},
            "spec": {"vars": {"current_state": "started"}},
            "status": {"state": "started"},
        }])
        assert summary["failed"] == 0
        assert summary["avg_wasted_minutes"] is None

    def test_error_states_count_as_failures(self):
        """The Provisioning page's footnote always promised failed-OR-error; the old
        table parser counted only `*-failed` and the two disagreed."""
        summary = summarize_subjects([_failed_subject(state="start-error")])
        assert summary["failed"] == 1
        assert summary["provision_failed"] == 1


class TestTheApiMultipliesTheMeasuredValue:
    def _waste(self, prov, failed=10):
        from api.routers.admin.monitoring import _provisioning_waste

        return _provisioning_waste(prov, failed)

    def test_a_measured_value_is_used_and_attributed(self):
        waste = self._waste({"avg_wasted_minutes": 58.3, "failed_with_timings": 28})
        assert waste["avg_wasted_minutes"] == 58.3
        assert waste["avg_wasted_minutes_source"] == "measured_over_28_failed_subjects"
        assert waste["measured_failures"] == 28

    def test_the_fallback_is_named_and_never_silent(self):
        waste = self._waste({})
        assert waste["avg_wasted_minutes_source"].startswith("fallback_constant")
        assert waste["measured_failures"] == 0

    def test_a_zero_sample_is_not_treated_as_a_measurement(self):
        """A scan that recorded `avg_wasted_minutes: 0.0` over no subjects would make
        every failure look free."""
        waste = self._waste({"avg_wasted_minutes": 0.0, "failed_with_timings": 0})
        assert waste["avg_wasted_minutes_source"].startswith("fallback_constant")
        assert waste["avg_wasted_minutes"] > 0

    def test_the_hourly_cost_uses_the_measured_minutes(self):
        measured = self._waste({"avg_wasted_minutes": 60.0, "failed_with_timings": 5}, failed=10)
        fallback = self._waste({}, failed=10)
        assert measured["hourly_cost"] > fallback["hourly_cost"]
        # 10 failures x 1h x default profile cost, so the ratio is 60/15.
        assert measured["hourly_cost"] == pytest.approx(fallback["hourly_cost"] * 4, rel=1e-3)

    def test_no_failures_means_no_waste_cost(self):
        waste = self._waste({"avg_wasted_minutes": 58.3, "failed_with_timings": 0}, failed=0)
        assert waste["hourly_cost"] == 0.0
        assert waste["avg_wasted_minutes_source"] == "no_failures_to_measure"
