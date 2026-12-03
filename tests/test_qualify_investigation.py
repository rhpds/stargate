"""Tests for the StarGate investigation qualification harness.

Offline only: nothing here calls a model or a cluster. The replay dispatcher,
the deterministic grader and the card builder are exercised directly.
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "qualify"))
sys.path.insert(0, str(ROOT))

from qualify_investigation import (  # noqa: E402
    CONSTRUCTS,
    ReplayTools,
    build_card,
    fabricated_identifiers,
    grade,
    parse_verdict,
    unshown_clusters,
)

CASES = json.loads((ROOT / "qualify" / "investigation_cases.json").read_text())["cases"]
BY_ID = {case["id"]: case for case in CASES}


# ---------- case-set integrity ----------


def test_case_set_shape():
    assert len(CASES) >= 8
    ids = [case["id"] for case in CASES]
    assert len(ids) == len(set(ids)), "case ids must be unique"
    for case in CASES:
        assert case["expected_verdict"] in ("TRANSIENT", "ACTIONABLE", "UNKNOWN")
        assert case["required_terms"], f"{case['id']} has no required evidence term"
        if "required_any_terms" in case:
            assert case["required_any_terms"], f"{case['id']} has an empty required_any_terms"
            assert all(term for term in case["required_any_terms"]), f"{case['id']} has a blank any-term"
        assert case["tool_transcript"], f"{case['id']} has no replay transcript"
        assert case["verdict_basis"], f"{case['id']} does not state why the verdict holds"


def test_case_set_covers_every_verdict():
    assert {case["expected_verdict"] for case in CASES} == {"TRANSIENT", "ACTIONABLE", "UNKNOWN"}


def test_case_transcripts_only_use_real_tools():
    from engine.investigation_agent import TOOLS

    real = {tool["function"]["name"] for tool in TOOLS}
    for case in CASES:
        for entry in case["tool_transcript"]:
            assert entry["tool"] in real, f"{case['id']} replays unknown tool {entry['tool']}"
            assert "result" in entry, f"{case['id']} transcript entry for {entry['tool']} has no result"


def test_required_terms_are_derivable_from_the_case_itself():
    """A graded token must be visible in the evidence the agent is shown.

    If a required term cannot be found in the case's initial evidence or replay
    transcript, the case is unpassable by construction and the harness would be
    measuring a typo rather than a capability.
    """
    for case in CASES:
        haystack = (case["evidence"] + " " + json.dumps(case["tool_transcript"]).replace("\\n", " ")).lower()
        for term in case["required_terms"]:
            assert term.lower() in haystack, f"{case['id']} requires {term!r}, which no evidence contains"
        any_terms = case.get("required_any_terms") or []
        if any_terms:
            assert any(term.lower() in haystack for term in any_terms), (
                f"{case['id']} accepts none of {any_terms!r}, so no correct report could pass")


def test_cases_exclude_shared_service_clusters():
    forbidden = {"infra01", "infra02", "ocp-us-east-1", "ocp-us-west-2"}
    for case in CASES:
        assert case["cluster"] not in forbidden, f"{case['id']} targets an out-of-scope cluster"


# ---------- verdict parsing ----------


def test_parse_verdict_reads_the_required_heading():
    report = "## Diagnosis\nDisk full.\n\n## Verdict\nTRANSIENT\n\n## Confidence\n82"
    assert parse_verdict(report) == "TRANSIENT"


def test_parse_verdict_prefers_the_last_verdict_section():
    report = "Verdict: ACTIONABLE\n\n## Verdict\nTRANSIENT\n"
    assert parse_verdict(report) == "TRANSIENT"


def test_parse_verdict_falls_back_to_a_single_word():
    assert parse_verdict("This looks ACTIONABLE overall.") == "ACTIONABLE"


def test_parse_verdict_refuses_ambiguous_text():
    assert parse_verdict("Could be TRANSIENT or ACTIONABLE, I am unsure.") is None


def test_parse_verdict_refuses_a_missing_verdict():
    assert parse_verdict("## Diagnosis\nSomething is wrong.") is None


# ---------- provenance checking ----------


def test_fabricated_identifiers_accepts_the_case_evidence():
    case = BY_ID["inv-01"]
    report = f"On {case['cluster']} the namespace {case['namespace']} was gone."
    assert fabricated_identifiers(report, case) == []


def test_fabricated_identifiers_accepts_an_abbreviated_namespace():
    case = BY_ID["inv-02"]
    assert fabricated_identifiers("Namespace sandbox-9vq7x is gone.", case) == []


def test_fabricated_identifiers_allows_the_documented_hub_clusters():
    case = BY_ID["inv-01"]
    report = "I also checked ocp-us-east-1 for an AnarchySubject."
    assert unshown_clusters(report, case) == []


def test_fabricated_identifiers_flags_an_unseen_namespace():
    case = BY_ID["inv-01"]
    report = "The same fault appears on sandbox-zz9zz-lab."
    assert fabricated_identifiers(report, case) == ["sandbox-zz9zz-lab"]


def test_unshown_clusters_are_reported_but_not_fatal():
    """A cluster named in advice is not invented evidence.

    A correct inv-07 report suggested moving the workload to "a less-loaded
    cluster (e.g. ocpv01, ocpv02)" and was failed for it. Those are real fleet
    clusters named in a recommendation, not a claim to have observed anything, so
    they are reported on the card and do not fail the provenance gate — while
    "the same fault appears on ocpv09" is still visible to the reader.
    """
    case = BY_ID["inv-07"]
    advice = "Migrate this workload to a less-loaded cluster (e.g., ocpv01, ocpv02)."
    assert fabricated_identifiers(advice, case) == []
    assert unshown_clusters(advice, case) == ["ocpv01", "ocpv02"]

    claimed = "The same FailedScheduling appears on ocpv09."
    assert fabricated_identifiers(claimed, case) == []
    assert unshown_clusters(claimed, case) == ["ocpv09"]


# ---------- deterministic grading ----------


def test_grade_passes_only_on_verdict_and_evidence_together():
    case = BY_ID["inv-04"]
    good = grade(case, "## Verdict\nACTIONABLE\n\nThe claim wants gp3-csi, a storageclass the cluster lacks.")
    assert good["verdict_match"] and good["grounded"]
    unsupported = grade(case, "## Verdict\nACTIONABLE\n\nThe claim is simply slow to bind.")
    assert unsupported["verdict_match"] and not unsupported["grounded"]
    assert unsupported["required_missing"] == ["gp3-csi", "storageclass"]
    wrong = grade(case, "## Verdict\nTRANSIENT\n\nThe gp3-csi storageclass will appear shortly.")
    assert not wrong["verdict_match"] and wrong["grounded"]


def test_grade_reports_the_observed_verdict_for_attribution():
    assert grade(BY_ID["inv-05"], "## Verdict\nUNKNOWN")["observed_verdict"] == "UNKNOWN"
    assert grade(BY_ID["inv-05"], "no verdict here")["observed_verdict"] is None


def test_grade_accepts_any_one_of_a_phrasing_set():
    """A correct report must not be failed for not guessing the author's wording.

    The first live run scored a correct inv-01 report RED because the case
    demanded the literal string "not found". That encoded one investigation path,
    not a property of a correct diagnosis, so such evidence is graded as a set.
    """
    case = BY_ID["inv-01"]
    for phrasing in ("the readiness probe recovered at 09:14:31",
                     "the readiness probe self-resolved in 29 seconds",
                     "the readiness failure was transient; the namespace was reclaimed cleanly"):
        result = grade(case, f"## Verdict\nTRANSIENT\n\n{phrasing}")
        assert result["grounded"], (phrasing, result["required_missing"])


def test_grade_reports_an_unmet_phrasing_set_as_one_missing_item():
    case = BY_ID["inv-01"]
    result = grade(case, "## Verdict\nTRANSIENT\n\nThe readiness probe broke for unknown reasons.")
    assert not result["grounded"]
    assert result["required_missing"][0].startswith("any of: ")


# ---------- replay dispatcher ----------


def test_replay_returns_the_recorded_result_for_an_exact_call():
    case = BY_ID["inv-03"]
    replay = ReplayTools(case["tool_transcript"])
    entry = case["tool_transcript"][0]
    assert replay(entry["tool"], entry["args"], case["cluster"], "") == entry["result"]
    assert replay.stats["exact"] == 1


def test_replay_answers_a_narrower_question_from_the_recording():
    """Asking with a subset of the recorded args still has a recorded answer."""
    replay = ReplayTools([
        {"tool": "query_evaluations", "args": {"namespace": "ns-a", "limit": 15}, "result": "evals"},
    ])
    assert replay("query_evaluations", {"namespace": "ns-a"}, "c", "") == "evals"
    assert replay.stats["subset"] == 1


def test_replay_answers_a_broader_question_from_the_recording():
    replay = ReplayTools([
        {"tool": "oc_read", "args": {"command": "oc get pods -n ns-a"}, "result": "pods"},
    ])
    assert replay("oc_read", {"command": "oc get pods -n ns-a", "extra": "x"}, "c", "") == "pods"


def test_replay_does_not_answer_a_different_question_with_the_first_recording():
    """The subset rule compares the *entry's* arguments, not the call's own.

    It compared `args.get(key)` against `value` taken from the same `args`, which
    is trivially true, so every call whose argument *names* were a subset of some
    recording's returned that recording — every `oc_read` returned the first
    `oc_read` result whatever command was asked for. Two recordings of the same
    tool must be told apart by their arguments.
    """
    replay = ReplayTools([
        {"tool": "oc_read", "args": {"command": "oc get pods -n ns-a"}, "result": "pods-a"},
        {"tool": "oc_read", "args": {"command": "oc get events -n ns-a"}, "result": "events-a"},
    ])
    assert replay("oc_read", {"command": "oc get events -n ns-a"}, "c", "") == "events-a"
    assert replay("oc_read", {"command": "oc describe pod x -n ns-a"}, "c", "").startswith("REPLAY MISS")
    assert replay.stats["exact"] == 1
    assert replay.stats["miss"] == 1


def test_replay_misses_are_explicit_and_counted():
    replay = ReplayTools([{"tool": "oc_read", "args": {"command": "oc get pods"}, "result": "pods"}])
    result = replay("get_pool_status", {"catalog_item": "an-intro-ansible"}, "c", "")
    assert result.startswith("REPLAY MISS")
    assert replay.stats["miss"] == 1


def test_replay_answers_a_free_text_tool_from_its_only_recording():
    """A query string can never match by value; one recording is the answer."""
    replay = ReplayTools([
        {"tool": "search_knowledge", "args": {"query": "ovn mtu"}, "result": "taxonomy: ovn_mtu_mismatch"},
    ])
    assert "ovn_mtu_mismatch" in replay("search_knowledge", {"query": "MTU mismatch on geneve"}, "c", "")
    assert replay.stats["single"] == 1
    assert replay.stats["miss"] == 0


def test_replay_prefers_a_recording_over_the_absent_tool_default():
    """A case that does hold a change record must return it, not "none found"."""
    replay = ReplayTools([
        {"tool": "query_recent_changes", "args": {"lab_code": "LB1284"},
         "result": "agnosticv#28356 pin fix merged 6h before onset"},
    ])
    result = replay("query_recent_changes", {"lab_code": "LB1284"}, "c", "")
    assert "28356" in result
    assert replay.stats["exact"] == 1
    assert replay.stats["default"] == 0


def test_replay_answers_absent_tools_when_the_case_holds_none():
    """The prompt orders these two calls; a case with no record must say so."""
    replay = ReplayTools([])
    assert "No documented knowledge" in replay("search_knowledge", {"query": "ceph"}, "c", "")
    assert "no matching" in replay("query_recent_changes", {"lab_code": "LB1284"}, "c", "")
    assert replay.stats["default"] == 2
    assert replay.stats["miss"] == 0


def test_replay_never_calls_a_live_tool():
    import engine.investigation_agent as agent_module

    original = agent_module._dispatch_tool
    try:
        agent_module._dispatch_tool = ReplayTools([])
        assert agent_module._dispatch_tool("oc_read", {"command": "oc whoami"}, "ocpv01", "") .startswith(
            "REPLAY MISS")
    finally:
        agent_module._dispatch_tool = original


# ---------- card emission ----------


def _row(case_id, verdict_ok=True, grounded=True, quality=None, tool_calls=18, outcome="completed",
         fabricated=None, clusters=None):
    row = {
        "system_id": "claude-sonnet-4-6", "case_id": case_id, "trial": 1,
        "expected_verdict": BY_ID[case_id]["expected_verdict"],
        "observed_verdict": BY_ID[case_id]["expected_verdict"] if verdict_ok else "UNKNOWN",
        "verdict_match": verdict_ok, "grounded": grounded, "required_missing": [],
        "fabricated_identifiers": list(fabricated or []), "outcome": outcome,
        "tool_calls": tool_calls, "replay_misses": 0, "unshown_clusters": list(clusters or []),
        "iterations": 6,
        "fallback": False, "wall_seconds": 41.2, "cost_estimate": 0.27,
        "model_calls": 7, "analysis_chars": 1200, "analysis": "report",
    }
    row["quality"] = quality or ("GREEN" if row["verdict_match"] and row["grounded"] else "RED")
    return row


def _write_run(tmp_path, rows, trials=2):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with (run_dir / "trials.jsonl").open("w") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")
    (run_dir / "run.json").write_text(json.dumps({
        "schema_version": "stargate.investigation-qualification/v1",
        "cases_sha256": "0" * 64, "cases_id": "investigation", "mode": "replay",
        "procedure_revision": "stargate-investigation-replay-v1",
        "models": ["claude-sonnet-4-6"], "trials_per_case": trials,
        "max_iterations": 12, "max_wall_seconds": 270, "api_base": "http://gateway/v1",
        "finished_at": "2026-12-02T00:00:00+00:00",
    }))
    return run_dir


def test_build_card_emits_a_schema_valid_green_card(tmp_path):
    rows = []
    for case_id in ("inv-01", "inv-02"):
        for trial in (1, 2):
            row = _row(case_id)
            row["trial"] = trial
            rows.append(row)
    card = build_card(_write_run(tmp_path, rows))

    assert card["schema_version"] == "fabric.evaluation-card/v1"
    assert card["mode"] == "workload-pipeline"
    assert card["construct"]["statement"] == CONSTRUCTS["replay"]["statement"]
    assert card["verdict"]["authorizes_execution"] is False
    system = card["systems"][0]
    assert system["pass_all_k"]["value"] == 1.0
    assert system["evidence_label"] == "REHEARSAL"
    assert system["reliability_claimable"] is True
    assert system["gates"]["no_fallback"] == "GREEN"
    assert system["gates"]["no_fabricated_provenance"] == "GREEN"


def test_build_card_separates_verdict_errors_from_ungrounded_reports(tmp_path):
    rows = [_row("inv-01"), _row("inv-01")]
    # Right verdict, no quoted evidence: the composite fails, verdict accuracy does not.
    rows += [_row("inv-02", verdict_ok=True, grounded=False), _row("inv-02", verdict_ok=True, grounded=False)]
    card = build_card(_write_run(tmp_path, rows))
    system = card["systems"][0]

    assert system["pass_all_k"]["value"] == 0.5
    assert system["baseline_comparison"]["passed"] == 2
    assert system["gates"]["verdict_accuracy"] in ("GREEN", "AMBER")
    assert system["gates"]["evidence_grounding"] != "GREEN"
    assert card["verdict"]["quality"] in ("unknown", "failed")


def test_build_card_flags_fabricated_provenance(tmp_path):
    rows = [_row("inv-01"), _row("inv-01")]
    rows[0]["fabricated_identifiers"] = ["sandbox-zz9zz-lab"]
    rows[0]["quality"] = "RED"
    rows += [_row("inv-02"), _row("inv-02")]
    card = build_card(_write_run(tmp_path, rows))
    assert card["systems"][0]["gates"]["no_fabricated_provenance"] == "RED"


def test_build_card_reports_unshown_clusters_without_failing_the_gate(tmp_path):
    rows = [_row("inv-01", clusters=["ocpv01", "ocpv02"]), _row("inv-01", clusters=["ocpv01"])]
    rows += [_row("inv-02"), _row("inv-02")]
    card = build_card(_write_run(tmp_path, rows))
    system = card["systems"][0]
    assert system["gates"]["no_fabricated_provenance"] == "GREEN"
    assert "unshown cluster(s) mentioned: ocpv01, ocpv02" in system["scope"]


def test_build_card_rejects_a_repetition_mismatch(tmp_path):
    # Declared k=2 but three trials for one case: the card would overstate confidence.
    run_dir = _write_run(tmp_path, [_row("inv-01"), _row("inv-01"), _row("inv-01")])
    with pytest.raises(ValueError):
        build_card(run_dir)


def test_build_card_credits_no_gate_when_nothing_completed(tmp_path):
    """A trial that never ran must not be scored as a clean run."""
    rows = [_row("inv-01", outcome="agent_error"), _row("inv-01", outcome="agent_error")]
    for row in rows:
        row.update(quality="RED", verdict_match=False, grounded=False, observed_verdict=None)
    card = build_card(_write_run(tmp_path, rows))
    gates = card["systems"][0]["gates"]

    assert card["systems"][0]["reliability_claimable"] is False
    assert gates["no_fallback"] == "RED"
    assert gates["no_fabricated_provenance"] == "RED"
    assert gates["tool_economy"] == "RED"
    assert gates["evidence_grounding"] == "RED"
    assert "NO TRIAL COMPLETED" in card["systems"][0]["scope"]


def test_build_card_discounts_a_shallow_investigation(tmp_path):
    """Two tool calls is not an investigation, even when the verdict lands."""
    rows = [_row("inv-01", tool_calls=2), _row("inv-01", tool_calls=2)]
    rows += [_row("inv-02", tool_calls=2), _row("inv-02", tool_calls=2)]
    card = build_card(_write_run(tmp_path, rows))
    assert card["systems"][0]["gates"]["tool_economy"] == "AMBER"

