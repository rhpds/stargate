#!/usr/bin/env python3
"""Measure how many stored rubric failures are manufactured by absent evidence.

The defect (P0.3): ``evaluate_rubric`` scores a criterion that is missing from
the evidence dict as a hard failure — ``value = evidence.get(name)`` is None,
``_is_truthy(None)`` is False, and the stage fails. The normalizers make it
worse: ``ev.observed.get("x", False)`` turns a resource that was never observed
into an explicit False, so the absence is unrecoverable downstream.

``evaluations.criteria_results`` stores only ``name/required/passed``. It cannot
tell a criterion that was observed false from one that was never observed at
all. The distinction only survives in ``evidence.observed``, so this script
re-derives it:

  1. Sample evaluations from the last --hours where criteria_results is an
     array, using ``order by random() limit N``.
  2. Export the evidence rows for exactly those (run_id, stage_id) pairs,
     ordered by timestamp then id, so a list-of-rows replay reproduces the
     collection order the stage saw.
  3. Merge the observed dicts in that order, run the repository's own
     ``normalize_evidence`` (which dispatches on stage_id), load the real
     rubric with ``engine.rubric_loader``, and score the same evidence.
  4. For every stored criterion decide ``absent_derived``: the criterion's key
     appears in no raw ``observed`` row AND the normalized value is falsy. That
     is the population where a stored ``false`` is manufactured by absence.

A stored evaluation is a *manufactured failure* when its outcome is ``fail``,
at least one required criterion is stored as failed, and every one of those
required failures is absent-derived.

Read-only: every statement is a SELECT (plus ``set statement_timeout``). The
script never writes to the database. ``oc exec ... psql`` is the only network
call, and only in export mode.

Usage:
  # Export N=400 over 24 h, then analyse. Writes evaluations.csv,
  # evidence.csv and census.json into --outdir.
  python3 -m scripts.measure_absent_evidence --sample 400

  # Re-analyse an existing export with no database access at all.
  python3 -m scripts.measure_absent_evidence --csv /tmp/absent-export

  # Print the exact SQL this script runs, then exit.
  python3 -m scripts.measure_absent_evidence --export-cmd

  # Write a markdown copy of the report (the committed doc is hand-written
  # from the same numbers so the prose can explain the limits).
  python3 -m scripts.measure_absent_evidence --csv /tmp/absent-export \\
      --report /tmp/absent-report.md

Why the sample is merged rather than replayed through the API: the API stores
the raw collected evidence rows per stage and receives the *already normalized*
dict in the request body (see ``cli/stargate.py``). Re-normalizing from the
stored rows is therefore the only way to recover what the evaluator saw
without re-collecting a lab that is long gone.

Limits, stated up front:

  * ``order by random()`` is uniform over evaluations, but 24 h is only one
    window — a bad provisioning wave or a cluster upgrade can dominate it.
  * Evidence rows carry one timestamp per CLI batch. Ties are broken by row
    id, which reproduces insertion order, not the collector's own ordering.
    Producers that interleave batches may therefore merge two observations in
    an order the stage did not see.
  * Normalizers aggregate several rows into one key (``health_endpoint_returns_200``
    is existential over route probes). "Absent from every raw row" is a
    per-key test and does not see that aggregation.
  * A key can be present and still be a default written by a collector
    (``no_crashloop_pods: true`` is seeded before any PodList is seen). This
    measures absence, not whether the observation was meaningful.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import subprocess
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

RUBRIC_DIR = REPO_ROOT / "rubrics" / "platform"

OC_ARGS = [
    "oc", "exec", "-n", "stargate", "deploy/stargate-postgres", "--",
    "psql", "-q", "-U", "stargate", "-d", "stargate",
    "-v", "ON_ERROR_STOP=1", "-c", "set statement_timeout='60s'",
]

CENSUS_SQL = """\
select count(*) as evaluations_total,
       count(*) filter (where json_typeof(criteria_results) = 'array') as array_total,
       count(*) filter (where json_typeof(criteria_results) = 'array'
                          and outcome = 'fail') as array_fail
from evaluations
where evaluated_at > now() - interval '{hours} hours'
"""


def sample_sql(sample: int, hours: int, only_failures: bool = False) -> str:
    """The exact sampling statement. Random order is uniform over the window.

    ``only_failures`` is the optional failure-enriched stratum. The primary
    measurement is the uniform sample; the enriched one exists because a
    uniform 400-row sample contains only a dozen failures at the observed 3%
    failure rate, which is too few to estimate the manufactured share.
    """
    outcome_filter = "\n  and outcome = 'fail'" if only_failures else ""
    return f"""\
select id, run_id, stage_id, outcome, evaluated_at, criteria_results::text
from evaluations
where evaluated_at > now() - interval '{hours} hours'
  and json_typeof(criteria_results) = 'array'{outcome_filter}
order by random()
limit {sample}
"""


def census_sql(hours: int) -> str:
    return CENSUS_SQL.format(hours=hours)


def evidence_sql(pairs: Iterable[Tuple[str, str]]) -> str:
    """Export evidence for exactly the sampled (run_id, stage_id) pairs.

    The VALUES join keeps this on ``ix_evidence_run_id``: 59 GB with no
    timestamp index, so the only safe plan is "join the small sampled set".
    The order is the merge order — timestamp first, row id as the tie-break
    that reproduces the CLI's insertion order.
    """
    values = ",\n".join(
        "    ('{}', '{}')".format(_sql_literal(run_id), _sql_literal(stage_id))
        for run_id, stage_id in pairs
    )
    return f"""\
select e.run_id, e.stage_id, e.id, e.type, e.source,
       e.observed::text, e.timestamp
from evidence e
join (values
{values}
) as s(run_id, stage_id)
  on e.run_id = s.run_id and e.stage_id = s.stage_id
order by e.run_id, e.stage_id, e.timestamp, e.id
"""


def _sql_literal(value: str) -> str:
    """Quote a value for a single-quoted SQL literal.

    Doubling the quote is sufficient while ``standard_conforming_strings`` is
    on, which has been the server default since 9.1 and is the only setting
    this statement runs under. If it were ever turned off, a backslash in a
    run id would begin an escape sequence, so the assumption is written down
    rather than implied.
    """
    return value.replace("'", "''")


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def run_psql_copy(sql: str) -> str:
    """Run one \\copy to stdout inside the documented psql session."""
    cmd = OC_ARGS + ["-c", f"\\copy ({sql}) to stdout with (format csv, header)"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise SystemExit(
            "psql export failed (rc={}):\n{}".format(proc.returncode, proc.stderr.strip())
        )
    if proc.stderr.strip():
        # psql writes notices to stderr; surface them without hiding the data.
        print(proc.stderr.strip(), file=sys.stderr)
    return proc.stdout


def explain_check(sql: str, label: str) -> None:
    """Refuse to run a statement that plans a sequential scan of evidence.

    ``evidence`` is 59 GB with no timestamp index. A Seq Scan here would take
    the measurement (and production) down, so the plan is checked before the
    query is allowed to execute. The join to the sampled VALUES list must stay
    an Index Scan on ``ix_evidence_run_id``.
    """
    cmd = OC_ARGS[:-2] + ["-c", "set statement_timeout='60s'", "-c", f"explain {sql}"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    plan = proc.stdout + proc.stderr
    if proc.returncode != 0:
        raise SystemExit(f"EXPLAIN failed for {label}:\n{plan.strip()}")
    if "Seq Scan on evidence" in plan:
        raise SystemExit(
            f"refusing to run {label}: plan contains a sequential scan of evidence\n\n{plan}"
        )
    print(f"plan check ({label}): no sequential scan of evidence", file=sys.stderr)


def export(sample: int, hours: int, outdir: Path, only_failures: bool = False) -> None:
    outdir.mkdir(parents=True, exist_ok=True)

    stratum = "failures" if only_failures else "all"
    print(
        f"sampling {sample} evaluations ({stratum}) over the last {hours} h ...",
        file=sys.stderr,
    )
    evals_csv = run_psql_copy(sample_sql(sample, hours, only_failures))
    (outdir / "evaluations.csv").write_text(evals_csv)

    rows = list(csv.DictReader(io.StringIO(evals_csv)))
    if not rows:
        raise SystemExit(
            "the sample query returned no rows; check the window and that psql output reached the CSV"
        )
    pairs = [(r["run_id"], r["stage_id"]) for r in rows]
    print(f"exporting evidence for {len(pairs)} (run_id, stage_id) pairs ...", file=sys.stderr)
    evidence_sql_text = evidence_sql(pairs)
    explain_check(evidence_sql_text, "evidence export")
    evidence_csv = run_psql_copy(evidence_sql_text)
    (outdir / "evidence.csv").write_text(evidence_csv)

    print("counting the 24 h failure census ...", file=sys.stderr)
    census_csv = run_psql_copy(census_sql(hours))
    census = next(csv.DictReader(io.StringIO(census_csv)))
    census["hours"] = str(hours)
    census["sample_requested"] = str(sample)
    census["stratum"] = stratum
    (outdir / "census.json").write_text(json.dumps(census, indent=2) + "\n")

    print(
        f"wrote evaluations.csv ({len(rows)} rows), evidence.csv "
        f"({sum(1 for _ in io.StringIO(evidence_csv)) - 1} rows), census.json",
        file=sys.stderr,
    )


def print_export_cmd(sample: int, hours: int, only_failures: bool = False) -> None:
    """Print the exact statements, in a form an operator can paste one by one."""
    label = "failures only" if only_failures else "all array evaluations"
    print(f"# 1. sample evaluations ({label}; writes stdout as CSV)")
    print(
        "oc exec -n stargate deploy/stargate-postgres -- psql -q -U stargate -d stargate "
        "-v ON_ERROR_STOP=1 -c \"set statement_timeout='60s'\" \\"
    )
    print(
        "  -c \"\\copy ("
        f"{sample_sql(sample, hours, only_failures).strip()}"
        ") to stdout with (format csv, header)\""
    )
    print()
    print("# 2. census (the per-day denominator)")
    print(
        "oc exec -n stargate deploy/stargate-postgres -- psql -q -U stargate -d stargate "
        "-v ON_ERROR_STOP=1 -c \"set statement_timeout='60s'\" \\"
    )
    print(f"  -c \"\\copy ({census_sql(hours).strip()}) to stdout with (format csv, header)\"")
    print()
    print("# 3. evidence for the sampled pairs — substitute the VALUES list from the sample.")
    print(
        "oc exec -n stargate deploy/stargate-postgres -- psql -q -U stargate -d stargate "
        "-v ON_ERROR_STOP=1 -c \"set statement_timeout='60s'\" \\"
    )
    print(
        "  -c \"\\copy (select e.run_id, e.stage_id, e.id, e.type, e.source, "
        "e.observed::text, e.timestamp\n"
        "               from evidence e\n"
        "               join (values ('<run_id>', '<stage_id>'), ...) as s(run_id, stage_id)\n"
        "                 on e.run_id = s.run_id and e.stage_id = s.stage_id\n"
        "               order by e.run_id, e.stage_id, e.timestamp, e.id) "
        "to stdout with (format csv, header)\""
    )
    print()
    print("# inspect before running: this plan must stay an Index Scan on ix_evidence_run_id.")
    print(
        "oc exec -n stargate deploy/stargate-postgres -- psql -U stargate -d stargate "
        "-c \"set statement_timeout='60s'\" -c \"explain <the evidence query>\""
    )
    print()
    print("# The ('<run_id>', '<stage_id>') above are placeholders: substitute the sampled pairs.")
    print("# Named pairs are exported by the script itself; `--csv DIR` replays an export")
    print("# with no database access. Never scan evidence by timestamp; it has no such index.")


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def load_rubrics() -> Dict[str, Any]:
    from engine.rubric_loader import load_rubrics_from_directory

    return {rubric.id: rubric for rubric in load_rubrics_from_directory(RUBRIC_DIR)}


def load_evidence(path: Path) -> Dict[Tuple[str, str], List[Dict[str, Any]]]:
    by_pair: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            row["id"] = int(row["id"])
            row["observed"] = json.loads(row["observed"])
            if not isinstance(row["observed"], dict):
                continue
            # Parse rather than compare ISO strings: a producer with a different
            # UTC offset would otherwise sort into the wrong merge order.
            # psql renders "+00", which fromisoformat wants as "+00:00".
            raw_ts = row["timestamp"].strip()
            if len(raw_ts) >= 3 and raw_ts[-3] in "+-" and raw_ts[-2:].isdigit():
                raw_ts += ":00"
            # strptime's %f accepts the 1–6 fractional digits psql emits, which
            # Python 3.9's fromisoformat does not.
            try:
                row["timestamp"] = datetime.strptime(raw_ts, "%Y-%m-%d %H:%M:%S.%f%z")
            except ValueError:
                row["timestamp"] = datetime.strptime(raw_ts, "%Y-%m-%d %H:%M:%S%z")
            by_pair[(row["run_id"], row["stage_id"])].append(row)
    for rows in by_pair.values():
        rows.sort(key=lambda r: (r["timestamp"], r["id"]))
    return by_pair


def _truthy(value: object) -> bool:
    """Mirror engine.rubric_evaluator._is_truthy without importing it.

    Importing the evaluator is done anyway for the re-derivation; this local
    copy keeps the absence arithmetic testable if the evaluator moves.
    """
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value > 0
    if isinstance(value, str):
        return value.lower() in ("true", "yes", "1", "pass", "ok", "ready")
    return bool(value)


def _normal_interval(p: float, n: int) -> Tuple[float, float]:
    """Normal-approximation 95% interval, clipped to [0, 1].

    The doc says the interval is approximate. With n failures in the tens a
    Wilson interval would be better; this one is deliberately the simple form
    and is labelled as such wherever it is printed.
    """
    if n <= 0:
        return (0.0, 1.0)
    se = math.sqrt(max(p * (1.0 - p), 0.0) / n)
    return (max(0.0, p - 1.96 * se), min(1.0, p + 1.96 * se))


def analyse(evals_path: Path, evidence_path: Path, census: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    from engine.rubric_evaluator import evaluate_rubric
    from collectors.openshift.evidence_normalizer import normalize_evidence
    from collectors.openshift.collect_resource_state import CollectedEvidence

    rubrics = load_rubrics()
    evidence_by_pair = load_evidence(evidence_path)

    with evals_path.open(newline="") as fh:
        evals = list(csv.DictReader(fh))

    # stage -> criterion -> counters
    per_criterion: Dict[Tuple[str, str], Dict[str, int]] = defaultdict(
        lambda: {
            "required": 0,
            "evaluations": 0,
            "present": 0,
            "absent": 0,
            "normalized_false": 0,
            "absent_derived": 0,
            "stored_failed": 0,
            "absent_derived_failed": 0,
            "required_stored_failed": 0,
            "required_absent_derived_failed": 0,
        }
    )

    analysed = 0
    skipped_no_evidence = 0
    skipped_no_rubric = 0
    skipped_bad_json = 0
    outcome_agreement = 0
    outcome_compared = 0
    criteria_agree = 0
    criteria_compared = 0

    failures_analysed = 0
    manufactured_failures = 0
    mixed_failures = 0
    present_only_failures = 0
    failure_criteria_absent = 0
    failure_criteria_total = 0

    for row in evals:
        stage_id = row["stage_id"]
        rubric = rubrics.get(stage_id)
        if rubric is None:
            skipped_no_rubric += 1
            continue

        pair = (row["run_id"], stage_id)
        ev_rows = evidence_by_pair.get(pair) or []
        if not ev_rows:
            skipped_no_evidence += 1
            continue
        try:
            stored = json.loads(row["criteria_results"])
        except (TypeError, ValueError):
            skipped_bad_json += 1
            continue
        if not isinstance(stored, list) or not stored:
            skipped_bad_json += 1
            continue

        collected = [
            CollectedEvidence(
                resource_kind=ev_row["type"],
                resource_name="",
                namespace="",
                observed=ev_row["observed"],
                source=ev_row["source"],
            )
            for ev_row in ev_rows
        ]
        normalized = normalize_evidence(stage_id, collected)
        present_keys = set()
        for ev_row in ev_rows:
            present_keys.update(ev_row["observed"].keys())

        rederived = evaluate_rubric(rubric, normalized)
        rederived_passed = {c.name: c.passed for c in rederived.criteria_results}

        analysed += 1
        outcome_compared += 1
        if rederived.outcome.value == row["outcome"]:
            outcome_agreement += 1

        required_absent_failures = 0
        required_present_failures = 0
        required_failures = 0
        absent_criteria_this_eval = 0

        for criterion in stored:
            name = criterion.get("name")
            if not name:
                continue
            required = bool(criterion.get("required"))
            passed = criterion.get("passed")

            if name in rederived_passed:
                criteria_compared += 1
                if rederived_passed[name] == passed:
                    criteria_agree += 1

            absent = name not in present_keys
            normalized_value = normalized.get(name)
            normalized_false = not _truthy(normalized_value)
            absent_derived = absent and normalized_false

            counters = per_criterion[(stage_id, name)]
            # "required" is sticky: a criterion required by any rubric version
            # stays required in the table rather than taking the last row's
            # word for it.
            counters["required"] = max(counters["required"], 1 if required else 0)
            counters["evaluations"] += 1
            counters["present" if not absent else "absent"] += 1
            if normalized_false:
                counters["normalized_false"] += 1
            if absent_derived:
                counters["absent_derived"] += 1
                absent_criteria_this_eval += 1
            if passed is False:
                counters["stored_failed"] += 1
                if required:
                    counters["required_stored_failed"] += 1
                if absent_derived:
                    counters["absent_derived_failed"] += 1
                    if required:
                        counters["required_absent_derived_failed"] += 1

            if passed is False and required:
                required_failures += 1
                if absent_derived:
                    required_absent_failures += 1
                else:
                    required_present_failures += 1
                failure_criteria_total += 1
                if absent_derived:
                    failure_criteria_absent += 1

        if row["outcome"] == "fail" and required_failures:
            failures_analysed += 1
            if required_absent_failures == required_failures:
                manufactured_failures += 1
            elif required_absent_failures > 0:
                mixed_failures += 1
            else:
                present_only_failures += 1

    share = (manufactured_failures / failures_analysed) if failures_analysed else 0.0
    lo, hi = _normal_interval(share, failures_analysed)

    census = census or {}
    array_fail = _int_or_none(census.get("array_fail"))
    hours = _float_or_none(census.get("hours")) or 24.0
    per_day_fail = (array_fail * 24.0 / hours) if array_fail is not None else None
    per_day_manufactured = (per_day_fail * share) if per_day_fail is not None else None
    per_day_lo = (per_day_fail * lo) if per_day_fail is not None else None
    per_day_hi = (per_day_fail * hi) if per_day_fail is not None else None

    absent_100 = []
    for (stage, name), c in per_criterion.items():
        if c["evaluations"] and c["absent"] == c["evaluations"]:
            absent_100.append((stage, name, c["evaluations"], c["absent_derived_failed"]))

    return {
        "sample_requested": int(census.get("sample_requested") or len(evals)),
        "stratum": census.get("stratum", "all"),
        "sample_rows": len(evals),
        "analysed": analysed,
        "skipped_no_evidence": skipped_no_evidence,
        "skipped_no_rubric": skipped_no_rubric,
        "skipped_bad_json": skipped_bad_json,
        "outcome_agreement": outcome_agreement,
        "outcome_compared": outcome_compared,
        "criteria_agree": criteria_agree,
        "criteria_compared": criteria_compared,
        "failures_analysed": failures_analysed,
        "manufactured_failures": manufactured_failures,
        "mixed_failures": mixed_failures,
        "present_only_failures": present_only_failures,
        "failure_criteria_absent": failure_criteria_absent,
        "failure_criteria_total": failure_criteria_total,
        "share": share,
        "share_lo": lo,
        "share_hi": hi,
        "census": census,
        "array_fail": array_fail,
        "per_day_fail": per_day_fail,
        "per_day_manufactured": per_day_manufactured,
        "per_day_lo": per_day_lo,
        "per_day_hi": per_day_hi,
        "per_criterion": dict(per_criterion),
        "absent_100": sorted(absent_100, key=lambda t: (-t[2], t[0], t[1])),
    }


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float_or_none(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def render_text(report: Dict[str, Any]) -> str:
    lines = []
    add = lines.append
    add("Absent-evidence measurement")
    add("=" * 60)
    add(f"stratum                     {report.get('stratum', 'all')}")
    add(f"sampled rows                {report['sample_rows']} (requested {report['sample_requested']})")
    add(f"analysed                    {report['analysed']}")
    add(f"skipped (no evidence rows)  {report['skipped_no_evidence']}")
    add(f"skipped (no rubric)         {report['skipped_no_rubric']}")
    add(f"skipped (bad criteria)      {report['skipped_bad_json']}")
    if report["outcome_compared"]:
        add(
            "re-derivation outcome match {:.1f}% ({}/{})".format(
                100.0 * report["outcome_agreement"] / report["outcome_compared"],
                report["outcome_agreement"],
                report["outcome_compared"],
            )
        )
    if report["criteria_compared"]:
        add(
            "re-derivation criteria match {:.1f}% ({}/{})".format(
                100.0 * report["criteria_agree"] / report["criteria_compared"],
                report["criteria_agree"],
                report["criteria_compared"],
            )
        )
    add("")
    add(
        "failing evaluations analysed {}, manufactured {}, mixed {}, all-present {}".format(
            report["failures_analysed"],
            report["manufactured_failures"],
            report["mixed_failures"],
            report["present_only_failures"],
        )
    )
    add(
        "share of failures manufactured  {:.1%} (95% normal-approx {:.1%}-{:.1%})".format(
            report["share"], report["share_lo"], report["share_hi"]
        )
    )
    if report["per_day_fail"] is not None:
        add(
            "census: {} failing array evaluations in {} h -> {:.0f}/day".format(
                report["array_fail"], report["census"].get("hours", "?"), report["per_day_fail"]
            )
        )
        add(
            "extrapolated manufactured failures/day {:.0f} (95% {:.0f}-{:.0f})".format(
                report["per_day_manufactured"], report["per_day_lo"], report["per_day_hi"]
            )
        )
    add("")
    add("Per stage/criterion (sorted by absent-derived required failures):")
    header = (
        f"{'stage':28} {'criterion':32} {'req':>3} {'n':>6} {'present':>8} "
        f"{'absent':>7} {'nfalse':>7} {'absentD':>8} {'failAbs':>8} {'reqFailAbs':>10}"
    )
    add(header)
    add("-" * len(header))
    rows = sorted(
        report["per_criterion"].items(),
        key=lambda kv: (
            -kv[1]["required_absent_derived_failed"],
            -kv[1]["absent_derived"],
            kv[0],
        ),
    )
    for (stage, name), c in rows:
        add(
            f"{stage:28} {name:32} {'yes' if c.get('required') else 'no':>3} "
            f"{c['evaluations']:6d} {c['present']:8d} "
            f"{c['absent']:7d} {c['normalized_false']:7d} {c['absent_derived']:8d} "
            f"{c['absent_derived_failed']:8d} {c['required_absent_derived_failed']:10d}"
        )
    add("")
    if report["absent_100"]:
        add("Criteria absent in 100% of sampled evaluations:")
        for stage, name, n, failed in report["absent_100"]:
            add(f"  {stage:28} {name:32} n={n:<6} absent-derived failures={failed}")
    else:
        add("No criterion was absent in 100% of its sampled evaluations.")
    return "\n".join(lines) + "\n"


def render_markdown(report: Dict[str, Any]) -> str:
    c = report["census"]
    lines = []
    add = lines.append
    add("# Absent-evidence measurement — run output")
    add("")
    add("Generated by `python3 -m scripts.measure_absent_evidence`. Every number below")
    add("comes from this run against production; none are carried over from an earlier")
    add("handoff.")
    add("")
    add("## Sample")
    add("")
    add(f"- Stratum: **{report.get('stratum', 'all')}**")
    add(f"- Requested sample: **{report['sample_requested']}**")
    add(f"- Sampled evaluation rows: **{report['sample_rows']}**")
    add(f"- Analysed (evidence rows + rubric found): **{report['analysed']}**")
    add(f"- Skipped, no evidence rows: {report['skipped_no_evidence']}")
    add(f"- Skipped, no rubric: {report['skipped_no_rubric']}")
    add(f"- Skipped, unusable `criteria_results`: {report['skipped_bad_json']}")
    add("")
    add("## Re-derivation check")
    add("")
    add("The script re-scores the stored evidence with the repository's normalizer")
    add("and rubric. Agreement with the stored evaluation is a sanity check on the")
    add("reconstruction, not a success metric.")
    add("")
    if report["outcome_compared"]:
        add(
            "- Outcome matches stored: **{:.1f}%** ({}/{})".format(
                100.0 * report["outcome_agreement"] / report["outcome_compared"],
                report["outcome_agreement"],
                report["outcome_compared"],
            )
        )
    if report["criteria_compared"]:
        add(
            "- Criterion pass/fail matches stored: **{:.1f}%** ({}/{})".format(
                100.0 * report["criteria_agree"] / report["criteria_compared"],
                report["criteria_agree"],
                report["criteria_compared"],
            )
        )
    add("")
    add("## Headline")
    add("")
    add(
        f"- Failing evaluations analysed: **{report['failures_analysed']}**"
    )
    add(
        f"- Failed **only** on absent-derived required criteria: "
        f"**{report['manufactured_failures']}**"
    )
    add(f"- Failed on a mix of absent-derived and observed criteria: {report['mixed_failures']}")
    add(f"- Failed only on observed criteria: {report['present_only_failures']}")
    add(
        "- Share of analysed failures that are manufactured: **{:.1f}%** "
        "(95% normal-approximation interval {:.1f}%–{:.1f}% on n={})".format(
            100.0 * report["share"], 100.0 * report["share_lo"], 100.0 * report["share_hi"],
            report["failures_analysed"],
        )
    )
    if report["per_day_fail"] is not None:
        add(
            "- 24 h census: **{}** array-shaped failing evaluations = "
            "**{:.0f} failures/day**".format(report["array_fail"], report["per_day_fail"])
        )
        add(
            "- Extrapolated manufactured failures/day: **{:.0f}** "
            "(95% {:.0f}–{:.0f})".format(
                report["per_day_manufactured"], report["per_day_lo"], report["per_day_hi"]
            )
        )
    add("")
    add("## Per stage / criterion")
    add("")
    add("`n` = sampled evaluations which stored this criterion. `present` = key seen")
    add("in at least one raw `observed` row. `absent` = key seen in none. `nfalse` =")
    add("normalized value was falsy. `absentD` = absent **and** normalized falsy.")
    add("`failAbs` = stored as failed **and** absent-derived; `reqFailAbs` restricts")
    add("that to required criteria, which is what actually turns an evaluation into a")
    add("failure.")
    add("")
    add("| stage | criterion | req | n | present | absent | nfalse | absentD | failAbs | reqFailAbs |")
    add("|---|---|:--:|---:|---:|---:|---:|---:|---:|---:|")
    rows = sorted(
        report["per_criterion"].items(),
        key=lambda kv: (
            -kv[1]["required_absent_derived_failed"],
            -kv[1]["absent_derived"],
            kv[0],
        ),
    )
    for (stage, name), cr in rows:
        add(
            f"| {stage} | {name} | {'yes' if cr.get('required') else 'no'} | "
            f"{cr['evaluations']} | {cr['present']} | "
            f"{cr['absent']} | {cr['normalized_false']} | {cr['absent_derived']} | "
            f"{cr['absent_derived_failed']} | {cr['required_absent_derived_failed']} |"
        )
    add("")
    add("## Criteria absent in 100% of samples")
    add("")
    if report["absent_100"]:
        add("| stage | criterion | n | absent-derived failures |")
        add("|---|---|---:|---:|")
        for stage, name, n, failed in report["absent_100"]:
            add(f"| {stage} | {name} | {n} | {failed} |")
    else:
        add("None.")
    add("")
    add("## Method and limits")
    add("")
    add(
        "- Sample: `order by random() limit {}` over evaluations in the last {} h with "
        "`json_typeof(criteria_results) = 'array'`.".format(
            report["sample_requested"], c.get("hours", "?")
        )
    )
    add(
        "- Evidence rows for exactly those `(run_id, stage_id)` pairs were merged in "
        "`timestamp, id` order and replayed through `normalize_evidence` and the "
        "real rubric."
    )
    add(
        "- A criterion is **absent-derived** when its key appears in no raw `observed` "
        "row and its normalized value is falsy."
    )
    add(
        "- The interval is a normal approximation on the failure-share, not a Wilson "
        "interval, and it ignores clustering: evaluations within one run share "
        "evidence, so the effective sample is smaller than the count suggests."
    )
    add(
        "- Merge order is approximated. The CLI stamps one timestamp per batch; ties "
        "are broken by row id, which is insertion order, not necessarily the "
        "collector's ordering."
    )
    add(
        "- Normalizers aggregate several rows into a single key; the per-key absence "
        "test does not model that aggregation."
    )
    add(
        "- A `present` key can be a collector-written default (`no_crashloop_pods: true` "
        "is seeded before any pod list is read). Presence is not proof of observation."
    )
    add(
        "- This is one 24 h window. A provisioning wave or upgrade can dominate it; "
        "it does not establish a stable rate."
    )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sample", type=int, default=400, help="evaluations to sample (default 400)")
    parser.add_argument("--hours", type=int, default=24, help="lookback window in hours (default 24)")
    parser.add_argument(
        "--only-failures",
        action="store_true",
        help="optional failure-enriched stratum (adds outcome = 'fail' to the sample)",
    )
    parser.add_argument("--outdir", type=Path, default=Path("/tmp/absent-evidence-export"),
                        help="where export mode writes the CSVs (default /tmp/absent-evidence-export)")
    parser.add_argument("--csv", type=Path, help="replay an existing export directory; no DB access")
    parser.add_argument("--export-cmd", action="store_true", help="print the exact SQL and exit")
    parser.add_argument("--report", type=Path, help="write the markdown report to this path")
    parser.add_argument("--json", type=Path, help="write the machine-readable report to this path")
    args = parser.parse_args(argv)

    if args.export_cmd:
        print_export_cmd(args.sample, args.hours, args.only_failures)
        return 0

    if args.csv:
        export_dir = args.csv
        census_path = export_dir / "census.json"
        census = json.loads(census_path.read_text()) if census_path.exists() else None
        if census is None:
            print(
                "warning: no census.json in the export; per-day extrapolation is skipped",
                file=sys.stderr,
            )
    else:
        export(args.sample, args.hours, args.outdir, args.only_failures)
        export_dir = args.outdir
        census = json.loads((export_dir / "census.json").read_text())

    report = analyse(export_dir / "evaluations.csv", export_dir / "evidence.csv", census)
    text = render_text(report)
    print(text)

    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(render_markdown(report))
        print(f"wrote {args.report}", file=sys.stderr)
    if args.json:
        payload = {k: v for k, v in report.items() if k != "per_criterion"}
        payload["per_criterion"] = [
            {"stage": stage, "criterion": name, **counters}
            for (stage, name), counters in sorted(report["per_criterion"].items())
        ]
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(payload, indent=2) + "\n")
        print(f"wrote {args.json}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
