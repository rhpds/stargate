"""The recoverable half of the AAP evidence gap.

The collector now appends ``rc``/``stderr``/``stdout``/per-item detail to a
failed job's message, but that only applies to jobs it re-touches. Events
already in the table keep the old boilerplate, and the evidence is not in the
row — ``raw_evidence`` never held ``res`` — so it has to be re-fetched from the
controller by ``job_id``.

These tests pin the decision that decides whether a re-fetch is allowed to
overwrite a stored message:

- a generic text plus a recovered detail becomes the new message
- a text that already has signal is never touched
- a re-fetch that returns the same boilerplate, or detail without a marker,
  is not an improvement
- a job whose controller is not in the inventory is not fetched at all
- ``--apply`` without ``--backup`` refuses to start

The database write itself is deliberately not exercised here: it is
Postgres-specific (``jsonb``, ``%s`` placeholders) and its undo log is the
reviewable artifact.
"""

import json

import pytest

from scripts import backfill_aap_evidence as bf

CONTROLLERS = [
    {"name": "prod0", "url": "https://prod0.apps.ocpv-infra01.example.com", "token": "t"},
    {"name": "event0", "url": "https://event0.apps.ocpv-infra01.example.com", "token": "t"},
]


def _events(msg):
    return [{"id": 1, "task": "Install", "event_data": {"res": {"msg": msg}}}]


class TestRecoveringAGenericMessage:
    def test_unknown_error_gains_the_real_failure_detail(self):
        outcome, new = bf.plan_enrichment(
            "Unknown error",
            _events("Unknown error (rc=2 | stderr=fatal: repository not found)"),
        )

        assert outcome == "enrich"
        assert "repository not found" in new

    def test_one_or_more_items_failed_gains_the_item_detail(self):
        outcome, new = bf.plan_enrichment(
            "One or more items failed",
            _events("One or more items failed (item=worker-2 rc=1 | msg=unschedulable)"),
        )

        assert outcome == "enrich"
        assert "worker-2" in new

    def test_a_non_zero_return_code_summary_is_generic(self):
        outcome, new = bf.plan_enrichment(
            "The command exited with a non-zero return code.",
            _events("stdout=Error: no space left on device"),
        )

        assert outcome == "enrich"
        assert "no space left" in new

    def test_an_empty_stored_message_can_be_filled(self):
        outcome, new = bf.plan_enrichment("", _events("rc=1 | stderr=boom"))

        assert outcome == "enrich"
        assert new == "rc=1 | stderr=boom"


class TestMessagesThatKeepTheirSignal:
    def test_a_specific_message_is_never_overwritten(self):
        outcome, new = bf.plan_enrichment(
            "Could not resolve host: registry.example.com",
            _events("rc=1 | stderr=something else"),
        )

        assert outcome == "specific"
        assert new is None

    def test_a_recovered_copy_of_the_same_text_is_unchanged(self):
        outcome, new = bf.plan_enrichment(
            "Unknown error (rc=2 | stderr=fatal)",
            _events("Unknown error (rc=2 | stderr=fatal)"),
        )

        # It is not generic, so the specific guard catches it first.
        assert outcome == "specific"
        assert new is None


class TestRefetchesThatAddNothing:
    def test_no_events_means_no_detail(self):
        assert bf.plan_enrichment("Unknown error", []) == ("no_detail", None)

    def test_an_empty_recovered_message_is_not_an_improvement(self):
        assert bf.plan_enrichment("Unknown error", _events("")) == ("no_detail", None)

    def test_the_same_boilerplate_is_not_an_improvement(self):
        assert bf.plan_enrichment("Unknown error", _events("Unknown error")) == (
            "unchanged", None,
        )

    def test_detail_without_a_marker_is_not_evidence(self):
        # A prose sentence carries no field the classifier can anchor on.
        assert bf.plan_enrichment(
            "Unknown error", _events("the task did not work")
        ) == ("no_detail", None)


class TestEvidenceMarkers:
    @pytest.mark.parametrize("text", [
        "rc=1", "stderr=x", "stdout=x", "item=x", "msg=x",
    ])
    def test_each_recovered_field_counts(self, text):
        assert bf._has_evidence(text)

    def test_plain_prose_does_not(self):
        assert not bf._has_evidence("something went wrong")


class TestControllerMatching:
    def test_a_trailing_slash_still_matches(self):
        assert bf.controller_for(
            "https://prod0.apps.ocpv-infra01.example.com/", CONTROLLERS,
        )["name"] == "prod0"

    def test_the_right_controller_is_chosen(self):
        assert bf.controller_for(
            "https://event0.apps.ocpv-infra01.example.com", CONTROLLERS,
        )["name"] == "event0"

    def test_an_unknown_url_is_not_fetched(self):
        assert bf.controller_for("https://gone.example.com", CONTROLLERS) is None

    def test_a_missing_url_is_not_fetched(self):
        assert bf.controller_for("", CONTROLLERS) is None


class TestTheUndoLog:
    def test_every_write_is_recorded_with_old_and_new(self, tmp_path):
        path = tmp_path / "undo.jsonl"
        entries = [{
            "source_event_id": 42, "job_id": "1234",
            "polls": 3, "old": "Unknown error", "new": "Unknown error (rc=2)",
        }]

        bf.write_backup(entries, str(path))

        line = json.loads(path.read_text().strip())
        assert line == {
            "source_event_id": 42, "job_id": "1234",
            "old": "Unknown error", "new": "Unknown error (rc=2)",
        }


class TestTheRawEvidenceWrite:
    def test_the_write_casts_through_jsonb_and_back_to_json(self):
        # `raw_evidence` is a `json` column: no `||` operator, and coalesce
        # against `'{}'::jsonb` cannot coerce. This pin exists because the first
        # production run failed exactly here.
        sql = " ".join(bf.SOURCE_UPDATE_SQL.split())

        assert "coalesce(raw_evidence::jsonb, '{}'::jsonb)" in sql
        assert "|| %s::jsonb" in sql
        assert ")::json" in sql


class TestApplyNeedsABackup:
    def test_apply_without_backup_exits_before_connecting(self):
        with pytest.raises(SystemExit) as err:
            bf.main(["--apply"])

        assert "--backup" in str(err.value)
