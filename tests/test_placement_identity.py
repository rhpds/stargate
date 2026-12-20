"""The namespace ↔ lab-code bridge, without which C1 cannot see a reclaim.

C1 (`engine/lifecycle.py`) reclassifies a reclaimed lab from
`fail namespace_missing` to `pass` with `lifecycle_state='reclaimed'`. It reads
`resolution_records`, which is keyed by the lab code from the AAP destroy job
(`LB1284`, `ZT-RHEL-BU-LAB-DEVELOPER-CNV`), while the evaluated object is keyed
by namespace (`sandbox-274sv-ocp4-cluster`). Measured 2026-12-09: 4,785
absences in seven days, 0 explained, because nothing stored both identifiers.

The AnarchySubject has both while the lab is alive. This module (`lab_placements`
+ the collector that fills it) records the pair every cycle, and this file pins
the three things that can silently go wrong:

* the wrong string is extracted from a subject name (the ZT alias case, where
  the *shorter* match is the wrong one),
* a placement is rebound to a new lab and an old reclaim then excuses it,
* the bridge overwrites a `None` answer — absence without evidence must stay a
  failure, which is the whole reason C1 does not make labs indeterminate.
"""

from datetime import datetime, timedelta, timezone

import pytest

from collectors.babylon.collect_placement_identity import (
    _lab_namespace,
    _rows_from_output,
    collect_placements,
    lab_code_from_subject_name,
    placement_pairs,
    placement_pairs_from_rows,
)
from db.models import EvaluationRecord, LabPlacement
from db.repository import reclamation_state_for, upsert_lab_placements
from engine.lifecycle import RECLAIMED

NOW = datetime.now(timezone.utc)


def subject(name, namespace=None, **job_vars):
    vars_ = {"job_vars": dict(job_vars)}
    if namespace is not None:
        vars_["job_vars"]["sandbox_openshift_namespace"] = namespace
    return {"metadata": {"name": name}, "spec": {"vars": vars_}}


def _reclaim(db, lab_code, *, at, source_ref="job-1"):
    from db import repository
    return repository.record_reclamation_resolution(
        db, lab_code=lab_code, cluster="ocpv09", source="aap_destroy_job",
        source_ref=source_ref, occurred_at=at,
    )


def _placement(db, namespace, lab_code, *, first_seen, last_seen=None):
    db.add(LabPlacement(
        namespace=namespace, lab_code=lab_code,
        first_seen_at=first_seen, last_seen_at=last_seen or first_seen,
    ))
    db.commit()


def _pass(db, lab_code, *, at, run_id="run-pass"):
    db.add(EvaluationRecord(
        run_id=run_id, stage_id="namespace-ready", outcome="pass",
        failure_class=None, message="All criteria passed", criteria_results=[],
        lab_code=lab_code, cluster_name="ocpv09", evaluated_at=at,
    ))
    db.commit()


# ---------------------------------------------------------------------------
# Extracting the lab code — the step that fails quietly
# ---------------------------------------------------------------------------

class TestLabCodeFromSubjectName:
    def test_zt_alias_does_not_win_over_the_full_code(self):
        """`zt-rhelbu` is the event alias; reclamation rows use the full code.

        Taking the first regex match yields the alias and silently drops the
        largest reclamation population in `resolution_records` (7,272 rows).
        """
        assert lab_code_from_subject_name(
            "zt-rhelbu.zt-rhel-bu-lab-developer-cnv.event-22lmc"
        ) == "ZT-RHEL-BU-LAB-DEVELOPER-CNV"

    def test_lb_code_with_a_slug_is_still_just_the_code(self):
        assert lab_code_from_subject_name(
            "rh1-2027.lb1284-intro-ao-cnv.event-274sv-1"
        ) == "LB1284"

    def test_lb_code_with_a_letter_suffix(self):
        assert lab_code_from_subject_name(
            "rh1-2027.lb2062b-rhel-zero-cve.event-nrqwz"
        ) == "LB2062B"

    def test_other_zt_catalog(self):
        assert lab_code_from_subject_name(
            "zt-ansbu.zt-ans-bu-lab-developer-cnv.event-abc12"
        ) == "ZT-ANS-BU-LAB-DEVELOPER-CNV"

    def test_no_code_is_none_not_a_guess(self):
        assert lab_code_from_subject_name("rh1-some-subject.event-12345") is None

    def test_empty_name(self):
        assert lab_code_from_subject_name("") is None


class TestLabNamespace:
    def test_reads_sandbox_openshift_namespace(self):
        assert _lab_namespace(subject(
            "rh1-2027.lb1284-intro.event-x", "sandbox-274sv-ocp4-cluster"
        )) == "sandbox-274sv-ocp4-cluster"

    def test_falls_back_to_namespace_var(self):
        assert _lab_namespace(subject(
            "rh1-2027.lb1284-intro.event-x", namespace="sandbox-abc-zt-rhelbu"
        )) == "sandbox-abc-zt-rhelbu"

    def test_a_control_plane_namespace_is_never_the_lab(self):
        """Recording `babylon-anarchy-2` as a lab namespace would map the
        control plane itself to a lab and let a reclaim excuse it."""
        assert _lab_namespace(subject(
            "rh1-2027.lb1284.event-x", namespace="babylon-anarchy-2"
        )) == ""

    def test_no_namespace(self):
        assert _lab_namespace(subject("rh1-2027.lb1284.event-x")) == ""

    def test_missing_vars(self):
        assert _lab_namespace({"metadata": {"name": "x"}}) == ""


class TestPlacementPairs:
    def test_pairs_are_distinct_and_sorted(self):
        subjects = [
            subject("rh1-2027.lb1284-intro.event-a", "sandbox-a-ocp4-cluster"),
            subject("rh1-2027.lb1284-intro.event-a", "sandbox-a-ocp4-cluster"),
            subject("rh1-2027.lb1543-ops.event-b", "sandbox-b-ocp4-cluster"),
        ]
        assert placement_pairs(subjects) == [
            ("sandbox-a-ocp4-cluster", "LB1284"),
            ("sandbox-b-ocp4-cluster", "LB1543"),
        ]

    def test_subject_without_a_code_is_skipped(self):
        assert placement_pairs([
            subject("rh1-plain.event-a", "sandbox-a-ocp4-cluster"),
        ]) == []

    def test_subject_without_a_namespace_is_skipped(self):
        assert placement_pairs([subject("rh1-2027.lb1284.event-a")]) == []


class TestPlacementPairsFromRows:
    """The same rules, applied to what `oc` actually prints (3 tab fields)."""

    def test_go_template_missing_key_is_not_a_namespace(self):
        """`index` on a missing map key renders `<no value>`, which is truthy.

        Stored as a namespace it would create a placement that can never match
        an evaluation — a row that silently never fires.
        """
        assert placement_pairs_from_rows([
            ("rh1-2027.lb1284.event-a", "<no value>", "<no value>"),
        ]) == []

    def test_legacy_namespace_column_is_the_fallback(self):
        assert placement_pairs_from_rows([
            ("rh1-2027.lb1284.event-a", "<no value>", "sandbox-a-ocp4-cluster"),
        ]) == [("sandbox-a-ocp4-cluster", "LB1284")]

    def test_the_documented_key_wins_over_the_legacy_one(self):
        assert placement_pairs_from_rows([
            ("rh1-2027.lb1284.event-a", "sandbox-new", "sandbox-old"),
        ]) == [("sandbox-new", "LB1284")]

    def test_a_control_plane_namespace_in_either_column_is_refused(self):
        assert placement_pairs_from_rows([
            ("rh1-2027.lb1284.event-a", "babylon-anarchy-2", "anarchy-7"),
        ]) == []

    def test_malformed_rows_are_skipped_not_guessed(self):
        """Two or four columns is not the shape we asked for. Skipping costs
        one placement; inventing a namespace out of a shifted column would
        attribute a reclaim to the wrong lab."""
        text = "\n".join([
            "rh1-2027.lb1284.event-a\tsandbox-a",
            "rh1-2027.lb1543.event-b\tsandbox-b\t<no value>\textra",
            "rh1-2027.lb1601.event-c\tsandbox-c\t<no value>",
        ])
        assert placement_pairs_from_rows(_rows_from_output(text)) == [
            ("sandbox-c", "LB1601"),
        ]


class TestCollectPlacements:
    def test_the_query_projects_fields_instead_of_pulling_objects(self, monkeypatch):
        """`-o json` is 93 MB and 67 s, and it drags `provision_data` — every
        lab credential — through this process to read a namespace. Pin the
        projection so a later edit cannot quietly put that back."""
        from collectors.babylon import collect_placement_identity as mod

        seen = {}

        class Result:
            returncode = 0
            stdout = ""
            stderr = ""

        def spy(args, **kwargs):
            seen["args"] = args
            return Result()

        monkeypatch.setattr(mod.subprocess, "run", spy)
        collect_placements(kubeconfig="/k")
        args = seen["args"]
        assert args[:4] == ["oc", "get", "anarchysubjects", "-A"]
        assert "-o" in args
        output = args[args.index("-o") + 1]
        assert output.startswith("go-template=")
        assert "json" not in output
        assert "provision_data" not in output

    def test_an_unreachable_control_plane_returns_an_error_not_an_exception(self, monkeypatch):
        import subprocess
        from collectors.babylon import collect_placement_identity as mod

        def boom(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd=["oc"], timeout=90)

        monkeypatch.setattr(mod.subprocess, "run", boom)
        result = collect_placements(kubeconfig="/nonexistent")
        assert "error" in result
        assert result["pairs"] == []
        assert result["subjects_scanned"] == 0

    def test_oc_failure_returns_stderr(self, monkeypatch):
        from collectors.babylon import collect_placement_identity as mod

        class Result:
            returncode = 1
            stdout = ""
            stderr = "no such kubeconfig"

        monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: Result())
        result = collect_placements()
        assert "no such kubeconfig" in result["error"]
        assert result["pairs"] == []

    def test_successful_read_reports_counts(self, monkeypatch):
        from collectors.babylon import collect_placement_identity as mod

        # What the go-template actually prints: name \t sandbox_ns \t namespace,
        # with `<no value>` where a var is absent.
        output = "\n".join([
            "rh1-2027.lb1284-intro.event-a\tsandbox-a-ocp4-cluster\t<no value>",
            "rh1-plain.event-b\tsandbox-b-ocp4-cluster\t<no value>",
            "rh1-2027.lb1543-ops.event-c\t<no value>\t<no value>",
            "",
        ])

        class Result:
            returncode = 0
            stdout = output
            stderr = ""

        monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: Result())
        result = collect_placements()
        assert result["pairs"] == [("sandbox-a-ocp4-cluster", "LB1284")]
        assert result["subjects_scanned"] == 3
        assert result["with_namespace"] == 2
        assert result["pairs_observed"] == 1

    def test_empty_output_is_not_an_error(self, monkeypatch):
        from collectors.babylon import collect_placement_identity as mod

        class Result:
            returncode = 0
            stdout = ""
            stderr = ""

        monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: Result())
        result = collect_placements()
        assert "error" not in result
        assert result["pairs"] == []
        assert result["subjects_scanned"] == 0


# ---------------------------------------------------------------------------
# Persisting the pair
# ---------------------------------------------------------------------------

class TestUpsertLabPlacements:
    def test_insert_sets_both_timestamps(self, db):
        stats = upsert_lab_placements(
            db, [("sandbox-a-ocp4-cluster", "LB1284")], now=NOW,
        )
        assert stats == {"inserted": 1, "refreshed": 0, "rebound": 0}
        row = db.query(LabPlacement).filter_by(namespace="sandbox-a-ocp4-cluster").one()
        assert row.lab_code == "LB1284"
        assert row.first_seen_at.replace(tzinfo=timezone.utc) == NOW
        assert row.last_seen_at.replace(tzinfo=timezone.utc) == NOW

    def test_repeat_cycle_only_moves_last_seen(self, db):
        upsert_lab_placements(db, [("sandbox-a-ocp4-cluster", "LB1284")], now=NOW)
        later = NOW + timedelta(minutes=5)
        stats = upsert_lab_placements(
            db, [("sandbox-a-ocp4-cluster", "LB1284")], now=later,
        )
        assert stats == {"inserted": 0, "refreshed": 1, "rebound": 0}
        row = db.query(LabPlacement).filter_by(namespace="sandbox-a-ocp4-cluster").one()
        assert row.first_seen_at.replace(tzinfo=timezone.utc) == NOW
        assert row.last_seen_at.replace(tzinfo=timezone.utc) == later

    def test_rebinding_a_reused_namespace_resets_first_seen(self, db):
        """The namespace outlived the lab. `first_seen_at` must describe the
        *current* placement, or an old reclaim of the previous lab code would
        excuse the new one."""
        upsert_lab_placements(db, [("sandbox-a-ocp4-cluster", "LB1284")], now=NOW)
        later = NOW + timedelta(hours=2)
        stats = upsert_lab_placements(
            db, [("sandbox-a-ocp4-cluster", "LB1543")], now=later,
        )
        assert stats == {"inserted": 0, "refreshed": 0, "rebound": 1}
        row = db.query(LabPlacement).filter_by(namespace="sandbox-a-ocp4-cluster").one()
        assert row.lab_code == "LB1543"
        assert row.first_seen_at.replace(tzinfo=timezone.utc) == later

    def test_incomplete_pairs_are_skipped_not_stored(self, db):
        stats = upsert_lab_placements(
            db, [("", "LB1284"), ("sandbox-a", ""), (None, None)], now=NOW,
        )
        assert stats == {"inserted": 0, "refreshed": 0, "rebound": 0}
        assert db.query(LabPlacement).count() == 0

    def test_one_namespace_twice_in_a_cycle_keeps_the_first(self, db):
        stats = upsert_lab_placements(
            db, [("sandbox-a", "LB1284"), ("sandbox-a", "LB1543")], now=NOW,
        )
        assert stats == {"inserted": 1, "refreshed": 0, "rebound": 0}
        assert db.query(LabPlacement).one().lab_code == "LB1284"

    def test_empty_input_is_a_no_op(self, db):
        assert upsert_lab_placements(db, [], now=NOW) == {
            "inserted": 0, "refreshed": 0, "rebound": 0,
        }
        assert upsert_lab_placements(db, None, now=NOW) == {
            "inserted": 0, "refreshed": 0, "rebound": 0,
        }


# ---------------------------------------------------------------------------
# The resolution the worker's C1 label depends on
# ---------------------------------------------------------------------------

class TestReclamationStateForBridge:
    def test_resolves_the_namespace_through_the_observed_placement(self, db):
        _placement(db, "sandbox-274sv-ocp4-cluster", "LB1284", first_seen=NOW - timedelta(hours=1))
        _reclaim(db, "LB1284", at=NOW - timedelta(minutes=5))
        assert reclamation_state_for(
            db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW,
        ) == RECLAIMED

    def test_no_placement_means_no_evidence(self, db):
        _reclaim(db, "LB1284", at=NOW - timedelta(minutes=5))
        assert reclamation_state_for(db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW) is None

    def test_placement_without_a_reclaim_is_not_evidence(self, db):
        _placement(db, "sandbox-274sv-ocp4-cluster", "LB1284", first_seen=NOW - timedelta(hours=1))
        assert reclamation_state_for(db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW) is None

    def test_reclaim_older_than_the_placement_cannot_excuse_it(self, db):
        """The lab code was reclaimed before this namespace existed. The
        namespace is a new instance and its absence is a new episode."""
        _reclaim(db, "LB1284", at=NOW - timedelta(hours=2))
        _placement(db, "sandbox-274sv-ocp4-cluster", "LB1284", first_seen=NOW - timedelta(hours=1))
        assert reclamation_state_for(db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW) is None

    def test_a_lab_that_came_back_after_the_reclaim_still_fails(self, db):
        _placement(db, "sandbox-274sv-ocp4-cluster", "LB1284", first_seen=NOW - timedelta(hours=2))
        _reclaim(db, "LB1284", at=NOW - timedelta(hours=1))
        _pass(db, "sandbox-274sv-ocp4-cluster", at=NOW - timedelta(minutes=30))
        assert reclamation_state_for(db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW) is None

    def test_a_gap_episode_pass_does_not_count_as_coming_back(self, db):
        _placement(db, "sandbox-274sv-ocp4-cluster", "LB1284", first_seen=NOW - timedelta(hours=2))
        _reclaim(db, "LB1284", at=NOW - timedelta(hours=1))
        _pass(db, "sandbox-274sv-ocp4-cluster", at=NOW - timedelta(minutes=30),
              run_id="gap-reclaim-9f2c1d")
        assert reclamation_state_for(
            db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW,
        ) == RECLAIMED

    def test_directly_namespace_keyed_reclaims_still_work(self, db):
        """Some producers already key a reclaim by namespace. The bridge must
        not break the direct path."""
        _reclaim(db, "sandbox-274sv-ocp4-cluster", at=NOW - timedelta(minutes=5))
        assert reclamation_state_for(
            db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW,
        ) == RECLAIMED

    def test_a_same_key_placement_does_not_redirect_the_lookup(self, db):
        """A placement whose lab code equals the namespace adds nothing. The
        reclaim of a *different* code must not be reached through it."""
        _placement(db, "sandbox-274sv-ocp4-cluster", "sandbox-274sv-ocp4-cluster",
                   first_seen=NOW - timedelta(hours=1))
        _reclaim(db, "LB1284", at=NOW - timedelta(minutes=5))
        assert reclamation_state_for(
            db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW,
        ) is None

    def test_no_lab_code_is_none(self, db):
        assert reclamation_state_for(db, lab_code=None, at=NOW) is None
        assert reclamation_state_for(db, lab_code="", at=NOW) is None


class TestDestroyEpisodeFallback:
    """A destroy-complete pass episode is the same observation the resolution
    record carries, recorded by the other collector.

    Production case (investigation 3380): the AAP per-namespace resolution
    write only landed 2026-12-14, and a job that names no namespace records
    only the catalog-keyed episode. sandbox-g5bfg-zt-ansiblebu was reclaimed
    on 2026-12-10 with a pass episode under the catalog code and no
    resolution record — its absence was scored namespace_missing.
    """

    def _episode(self, db, lab_code, *, at, outcome="pass",
                 failure_class=None, run_id="gap-reclaim-abc123"):
        db.add(EvaluationRecord(
            run_id=run_id, stage_id="destroy-complete", outcome=outcome,
            failure_class=failure_class,
            message="AAP destroy job 131996 succeeded (reclamation-outcome/v1: reclaimed)",
            criteria_results=[], lab_code=lab_code, cluster_name="",
            evaluated_at=at,
        ))
        db.commit()

    def test_episode_through_the_placement_bridge(self, db):
        _placement(db, "sandbox-g5bfg-zt-ansiblebu", "ZT-ANS-BU-LAB-DEVELOPER-CNV",
                   first_seen=NOW - timedelta(days=7))
        self._episode(db, "ZT-ANS-BU-LAB-DEVELOPER-CNV", at=NOW - timedelta(hours=6))
        assert reclamation_state_for(
            db, lab_code="sandbox-g5bfg-zt-ansiblebu", at=NOW,
        ) == RECLAIMED

    def test_episode_keyed_by_the_namespace_directly(self, db):
        self._episode(db, "sandbox-274sv-ocp4-cluster", at=NOW - timedelta(minutes=5))
        assert reclamation_state_for(
            db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW,
        ) == RECLAIMED

    def test_no_placement_no_episode_is_still_no_evidence(self, db):
        assert reclamation_state_for(db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW) is None

    def test_a_failed_episode_is_not_a_reclaim(self, db):
        """A stuck teardown is itself the finding (destroy_failed,
        teardown_stuck) — it must not excuse the absence it caused."""
        _placement(db, "sandbox-274sv-ocp4-cluster", "LB1284",
                   first_seen=NOW - timedelta(hours=2))
        self._episode(db, "LB1284", at=NOW - timedelta(hours=1), outcome="fail",
                      failure_class="teardown_stuck", run_id="gap-teardown-def456")
        assert reclamation_state_for(db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW) is None

    def test_episode_older_than_the_placement_cannot_excuse_it(self, db):
        _placement(db, "sandbox-274sv-ocp4-cluster", "LB1284",
                   first_seen=NOW - timedelta(hours=1))
        self._episode(db, "LB1284", at=NOW - timedelta(hours=2))
        assert reclamation_state_for(db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW) is None

    def test_episode_after_the_question_is_not_evidence_yet(self, db):
        _placement(db, "sandbox-274sv-ocp4-cluster", "LB1284",
                   first_seen=NOW - timedelta(hours=2))
        self._episode(db, "LB1284", at=NOW + timedelta(minutes=1))
        assert reclamation_state_for(db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW) is None

    def test_resolution_record_still_wins_before_the_fallback(self, db):
        """The resolution record is the richer record (source_ref, occurred_at);
        the episode is the fallback, not a replacement."""
        _placement(db, "sandbox-274sv-ocp4-cluster", "LB1284",
                   first_seen=NOW - timedelta(hours=2))
        _reclaim(db, "LB1284", at=NOW - timedelta(minutes=30))
        self._episode(db, "LB1284", at=NOW - timedelta(minutes=5))
        assert reclamation_state_for(
            db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW,
        ) == RECLAIMED

    def test_a_lab_that_came_back_after_the_episode_still_fails(self, db):
        _placement(db, "sandbox-274sv-ocp4-cluster", "LB1284",
                   first_seen=NOW - timedelta(hours=2))
        self._episode(db, "LB1284", at=NOW - timedelta(hours=1))
        _pass(db, "sandbox-274sv-ocp4-cluster", at=NOW - timedelta(minutes=30))
        assert reclamation_state_for(db, lab_code="sandbox-274sv-ocp4-cluster", at=NOW) is None


@pytest.mark.parametrize("at_offset", [timedelta(0), timedelta(seconds=1)])
def test_reclaim_at_the_boundary_is_honoured(db, at_offset):
    _placement(db, "sandbox-a-ocp4-cluster", "LB1284", first_seen=NOW)
    _reclaim(db, "LB1284", at=NOW)
    assert reclamation_state_for(
        db, lab_code="sandbox-a-ocp4-cluster", at=NOW + at_offset,
    ) == RECLAIMED
