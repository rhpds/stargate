"""StarGate CLI — collect evidence, evaluate rubrics, report results."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml

from engine.models import Rubric, StageOutcome
from engine.rubric_evaluator import EvaluationResult, evaluate_rubric
from engine.rubric_loader import load_rubric, load_rubrics_from_directory, RubricLoadError
from collectors.openshift.collect_resource_state import (
    CollectedEvidence,
    collect_from_data,
    collect_namespace_state,
)
from collectors.openshift.evidence_normalizer import normalize_evidence


RUBRIC_DIR = Path(__file__).parent.parent / "rubrics" / "platform"
DEMO_DIR = Path(__file__).parent.parent / "demo-definitions"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="stargate",
        description="StarGate — centralized validation layer CLI",
    )
    sub = parser.add_subparsers(dest="command")

    # validate-rubric
    p_vr = sub.add_parser("validate-rubric", help="Validate rubric YAML files")
    p_vr.add_argument("path", help="Path to rubric YAML file or directory")

    # evaluate
    p_ev = sub.add_parser("evaluate", help="Evaluate a fixture YAML file")
    p_ev.add_argument("fixture", help="Path to fixture YAML file")
    p_ev.add_argument("--format", choices=["text", "json"], default="text")

    # collect
    p_co = sub.add_parser("collect", help="Collect evidence from a live OpenShift namespace")
    p_co.add_argument("namespace", help="Target namespace")
    p_co.add_argument("--kubeconfig", help="Path to kubeconfig file")
    p_co.add_argument("--stages", help="Comma-separated stages to evaluate (default: all applicable)")
    p_co.add_argument("--output", help="Write collected evidence JSON to directory")
    p_co.add_argument("--format", choices=["text", "json"], default="text", dest="out_format")
    p_co.add_argument("--api-url", help="StarGate API URL to persist results (e.g. http://localhost:8080)")
    p_co.add_argument("--demo-id", help="Demo ID for the run record", default="live-collection")
    p_co.add_argument("--lab-code", help="Lab code (e.g. LB1088) for evidence bundle tracking")
    p_co.add_argument("--cluster-name", help="Cluster name for evidence bundle tracking")

    # collect-dir
    p_cd = sub.add_parser("collect-dir", help="Evaluate evidence from a directory of oc JSON files")
    p_cd.add_argument("directory", help="Path to directory of oc get -o json files")
    p_cd.add_argument("--stages", help="Comma-separated stages to evaluate")
    p_cd.add_argument("--format", choices=["text", "json"], default="text", dest="out_format")
    p_cd.add_argument("--api-url", help="StarGate API URL to persist results (e.g. http://localhost:8080)")
    p_cd.add_argument("--demo-id", help="Demo ID for the run record", default="dir-collection")
    p_cd.add_argument("--namespace", help="Namespace this directory was collected from (defaults to the directory name, which is a temp dir for the scanner)")
    p_cd.add_argument("--lab-code", help="Lab code (e.g. LB1088) for evidence bundle tracking")
    p_cd.add_argument("--cluster-name", help="Cluster name for evidence bundle tracking")

    # proof
    p_pf = sub.add_parser("proof", help="Synthetic remediation proof system")
    pf_sub = p_pf.add_subparsers(dest="proof_command")
    pf_run = pf_sub.add_parser("run", help="Run a proof cycle for a failure class")
    pf_run.add_argument("failure_class", help="Failure class to test (or 'all')")
    pf_run.add_argument("--mode", default="manual", choices=["manual", "auto"])
    pf_sub.add_parser("status", help="Show proof matrix summary")
    pf_hist = pf_sub.add_parser("history", help="Show cycle history for a failure class")
    pf_hist.add_argument("failure_class", help="Failure class to inspect")

    args = parser.parse_args(argv)

    if args.command == "validate-rubric":
        return _cmd_validate_rubric(args)
    elif args.command == "evaluate":
        return _cmd_evaluate(args)
    elif args.command == "collect":
        return _cmd_collect(args)
    elif args.command == "collect-dir":
        return _cmd_collect_dir(args)
    elif args.command == "proof":
        return _cmd_proof(args)
    else:
        parser.print_help()
        return 0


# --- Commands ---

def _cmd_validate_rubric(args) -> int:
    path = Path(args.path)
    if path.is_dir():
        try:
            rubrics = load_rubrics_from_directory(path)
            for r in sorted(rubrics, key=lambda r: r.id):
                criteria_count = len(r.exit_criteria)
                print(f"  {r.id} ({r.version}) — {criteria_count} exit criteria")
            print(f"Validated {len(rubrics)} rubrics.")
            return 0
        except RubricLoadError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
    elif path.is_file() and path.suffix in (".yaml", ".yml"):
        try:
            r = load_rubric(path)
            print(f"  {r.id} ({r.version}) — {len(r.exit_criteria)} exit criteria")
            return 0
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
    else:
        print(f"Error: {path} is not a valid YAML file or directory", file=sys.stderr)
        return 1


def _cmd_evaluate(args) -> int:
    path = Path(args.fixture)
    if not path.exists():
        print(f"Error: {path} not found", file=sys.stderr)
        return 1

    fixture = yaml.safe_load(path.read_text())
    rubrics = _load_all_rubrics()
    run_info = fixture.get("run", {})

    results = []
    any_failed = False

    for stage_def in fixture.get("stages", []):
        stage_id = stage_def["stage_id"]
        evidence = stage_def.get("evidence", {})
        expected = stage_def.get("expected_outcome")

        rubric = rubrics.get(stage_id)
        if not rubric:
            print(f"  [?] {stage_id}: no rubric found", file=sys.stderr)
            continue

        result = evaluate_rubric(rubric, evidence)
        matched = result.outcome.value == expected if expected else None
        icon = _outcome_icon(result.outcome)

        results.append({
            "stage_id": stage_id,
            "outcome": result.outcome.value,
            "failure_class": result.failure_class,
            "message": result.message,
            "expected": expected,
            "matched": matched,
        })

        if args.format == "text":
            line = f"  {icon} {stage_id}: {result.outcome.value}"
            if expected:
                line += " (expected)" if matched else f" (EXPECTED {expected})"
            print(line)
            if result.failure_class:
                print(f"      failure_class: {result.failure_class}")
            if result.outcome == StageOutcome.FAIL:
                print(f"      message: {result.message}")

        if result.outcome == StageOutcome.FAIL:
            any_failed = True

    if args.format == "json":
        print(json.dumps({"run": run_info, "results": results}, indent=2))

    if args.format == "text":
        passed = sum(1 for r in results if r["outcome"] == "pass")
        failed = sum(1 for r in results if r["outcome"] == "fail")
        warned = sum(1 for r in results if r["outcome"] == "warn")
        summary = f"\n{passed} passed, {failed} failed"
        if warned:
            summary += f", {warned} warned"
        unobserved = sum(1 for r in results if r["outcome"] == "indeterminate")
        if unobserved:
            summary += f", {unobserved} indeterminate"
        print(summary)

    if any_failed:
        return 1
    return 2 if any(r["outcome"] == "indeterminate" for r in results) else 0


def _cmd_collect(args) -> int:
    namespace = args.namespace
    kubeconfig = args.kubeconfig
    output_dir = Path(args.output) if args.output else None

    print(f"Collecting evidence from namespace: {namespace}")

    resources = _COLLECT_RESOURCES
    if args.stages:
        requested = set(args.stages.split(","))
        resources = {k: v for k, v in resources.items() if k in requested or v.get("always")}

    collected = []
    for resource_type, config in resources.items():
        oc_args = config["oc_args"]
        try:
            data = _oc_get(namespace, oc_args, kubeconfig)
            if data:
                if output_dir:
                    output_dir.mkdir(parents=True, exist_ok=True)
                    out_file = output_dir / f"{resource_type}.json"
                    out_file.write_text(json.dumps(data, indent=2))

                try:
                    evidence = collect_from_data(data)
                    collected.append(evidence)
                    print(f"  [+] {resource_type}: collected ({evidence.resource_kind})")
                except ValueError as e:
                    print(f"  [~] {resource_type}: skipped ({e})")
        except subprocess.CalledProcessError as e:
            print(f"  [X] {resource_type}: oc get failed ({e.returncode})")
        except Exception as e:
            print(f"  [X] {resource_type}: error ({e})")

    if not collected:
        print("\nNo evidence collected.")
        return 1

    rubrics = _load_all_rubrics()
    stages = args.stages.split(",") if args.stages else list(rubrics.keys())

    print(f"\nEvaluating {len(stages)} stages...")
    any_failed = False
    results = []

    for stage_id in stages:
        rubric = rubrics.get(stage_id)
        if not rubric:
            continue

        normalized = normalize_evidence(stage_id, collected)
        result = evaluate_rubric(rubric, normalized)
        icon = _outcome_icon(result.outcome)

        results.append({
            "stage_id": stage_id,
            "outcome": result.outcome.value,
            "failure_class": result.failure_class,
            "message": result.message,
        })

        if args.out_format == "text":
            print(f"  {icon} {stage_id}: {result.outcome.value}")
            if result.failure_class:
                print(f"      failure_class: {result.failure_class}")
                print(f"      message: {result.message}")

        if result.outcome == StageOutcome.FAIL:
            any_failed = True

    # Persist to API if --api-url provided
    run_id, persist_error, evidence_counts = None, None, {}
    if getattr(args, "api_url", None):
        run_id, persist_error, evidence_counts = _persist_to_api(
            api_url=args.api_url,
            demo_id=args.demo_id,
            namespace=namespace,
            lab_code=getattr(args, "lab_code", None),
            cluster_name=getattr(args, "cluster_name", None),
            collected=collected,
            results=results,
            out_format=args.out_format,
        )

    if args.out_format == "json":
        output = {"namespace": namespace, "results": results}
        if run_id:
            output["run_id"] = run_id
        if getattr(args, "api_url", None):
            # Callers must be able to tell "collected" from "stored". Silent
            # drops here are how a lab goes dark while the scanner reports a
            # clean cycle.
            output["persisted"] = run_id is not None
            if persist_error:
                output["persist_error"] = persist_error
            _add_evidence_counts(output, evidence_counts)
        print(json.dumps(output, indent=2))
    elif args.out_format == "text":
        passed = sum(1 for r in results if r["outcome"] == "pass")
        failed = sum(1 for r in results if r["outcome"] == "fail")
        warned = sum(1 for r in results if r["outcome"] == "warn")
        summary = f"\n{passed} passed, {failed} failed"
        if warned:
            summary += f", {warned} warned"
        unobserved = sum(1 for r in results if r["outcome"] == "indeterminate")
        if unobserved:
            summary += f", {unobserved} indeterminate"
        print(summary)

    if any_failed:
        return 1
    return 2 if any(r["outcome"] == "indeterminate" for r in results) else 0


def _route_probe_enabled() -> bool:
    return os.environ.get("STARGATE_ROUTE_PROBE", "").strip().lower() in ("1", "true", "yes", "on")


def _nested_api_probe_enabled() -> bool:
    from collectors.openshift.probe_nested_api import nested_api_probe_enabled

    return nested_api_probe_enabled()


def _with_nested_api_probe(
    collected: List[CollectedEvidence],
    stages: List[str],
    quiet: bool,
) -> List[CollectedEvidence]:
    """Attach a nested control-plane API probe for this namespace.

    The stage only runs when it was requested and ``STARGATE_NESTED_API_PROBE``
    is set. Like the route probe, this is opt-in: it issues a real HTTP request,
    and collection has historically been read-only topology. Without it,
    ``nested_api_ready`` stays unobserved and the stage resolves indeterminate.

    Namespaces with no LoadBalancer Service on 6443 are skipped. There is no
    nested cluster to probe, and that is not a readiness failure — the stage
    therefore stays indeterminate rather than failing a non-nested lab.
    """
    if "nested-cluster-api-ready" not in stages:
        return collected
    if not _nested_api_probe_enabled():
        return collected

    from collectors.openshift.probe_nested_api import (
        nested_api_probe_timeout,
        probe_nested_api,
        select_control_plane_service,
    )

    service = select_control_plane_service(collected)
    if service is None:
        return collected

    probe = probe_nested_api(service, timeout=nested_api_probe_timeout())
    if not quiet:
        status = probe.observed.get("nested_api_status")
        detail = (
            f"HTTP {status}"
            if status is not None
            else (probe.observed.get("nested_api_error") or "no answer")
        )
        print(f"  [probe] {probe.observed.get('nested_api_url')}: {detail}")
    return collected + [probe]


def _with_route_probes(collected: List[CollectedEvidence], quiet: bool) -> List[CollectedEvidence]:
    """Attach HTTP probe evidence for this namespace's Route.

    Disabled unless ``STARGATE_ROUTE_PROBE`` is set: a probe issues a real HTTP
    request, and collection has always been read-only topology. When enabled,
    the probe result becomes the sole source for ``health_endpoint_returns_200``;
    without it that criterion stays unobserved and route-ready resolves
    indeterminate (see docs/intelligence/evidence-observation-semantics.md).

    Routes with no ready endpoints are skipped — the request would only burn the
    timeout, and ``service_has_no_endpoints`` is already the observed failure.
    """
    if not _route_probe_enabled():
        return collected

    from collectors.openshift.probe_route_health import probe_route_evidence

    has_ready_endpoints = any(
        ev.resource_kind == "Endpoints" and ev.observed.get("service_has_ready_endpoints")
        for ev in collected
    )
    if not has_ready_endpoints:
        return collected

    try:
        timeout = float(os.environ.get("STARGATE_ROUTE_PROBE_TIMEOUT", "10"))
    except ValueError:
        timeout = 10.0

    probes: List[CollectedEvidence] = []
    for ev in collected:
        if ev.resource_kind != "Route" or not ev.observed.get("route_exists"):
            continue
        probe = probe_route_evidence(ev, timeout=timeout)
        if probe is None:
            continue
        probes.append(probe)
        if not quiet:
            status = probe.observed.get("http_status")
            detail = f"HTTP {status}" if status is not None else (probe.observed.get("probe_error") or "no answer")
            print(f"  [probe] {probe.observed.get('probed_url')}: {detail}")
    return collected + probes


def _cmd_collect_dir(args) -> int:
    directory = Path(args.directory)
    if not directory.is_dir():
        print(f"Error: {directory} is not a directory", file=sys.stderr)
        return 1

    collected = collect_namespace_state(directory)
    if not collected:
        print("No evidence files found.", file=sys.stderr)
        return 1

    is_json = args.out_format == "json"
    if not is_json:
        print(f"Collected {len(collected)} evidence items from {directory}")
        for ev in collected:
            print(f"  {ev.resource_kind}: {ev.resource_name}")

    rubrics = _load_all_rubrics()
    stages = args.stages.split(",") if args.stages else list(rubrics.keys())

    collected = _with_route_probes(collected, quiet=is_json)
    collected = _with_nested_api_probe(collected, stages, quiet=is_json)

    if not is_json:
        print(f"\nEvaluating {len(stages)} stages...")
    any_failed = False
    results = []

    for stage_id in stages:
        rubric = rubrics.get(stage_id)
        if not rubric:
            continue

        normalized = normalize_evidence(stage_id, collected)
        result = evaluate_rubric(rubric, normalized)
        icon = _outcome_icon(result.outcome)

        results.append({
            "stage_id": stage_id,
            "outcome": result.outcome.value,
            "failure_class": result.failure_class,
            "message": result.message,
        })

        if not is_json:
            print(f"  {icon} {stage_id}: {result.outcome.value}")
            if result.failure_class:
                print(f"      failure_class: {result.failure_class}")
                print(f"      message: {result.message}")

        if result.outcome == StageOutcome.FAIL:
            any_failed = True

    # Persist to API if --api-url provided
    run_id, persist_error, evidence_counts = None, None, {}
    if getattr(args, "api_url", None):
        # The directory is a temp dir (`sg-<cluster>-<random>`), so its name is
        # not the namespace. 527,133 of 571,563 runs in the live store carry a
        # temp-dir name in `runs.namespace` because of this: anything joining on
        # that column had been reading a random string. Callers that know the
        # namespace pass it; the directory name stays as a last resort.
        namespace = getattr(args, "namespace", None) or directory.name
        run_id, persist_error, evidence_counts = _persist_to_api(
            api_url=args.api_url,
            demo_id=args.demo_id,
            namespace=namespace,
            lab_code=getattr(args, "lab_code", None),
            cluster_name=getattr(args, "cluster_name", None),
            collected=collected,
            results=results,
            out_format=args.out_format if not is_json else "json",
        )

    if is_json:
        output = {"directory": str(directory), "results": results}
        if run_id:
            output["run_id"] = run_id
        if getattr(args, "api_url", None):
            output["persisted"] = run_id is not None
            if persist_error:
                output["persist_error"] = persist_error
            _add_evidence_counts(output, evidence_counts)
        print(json.dumps(output, indent=2))
    else:
        passed = sum(1 for r in results if r["outcome"] == "pass")
        failed = sum(1 for r in results if r["outcome"] == "fail")
        warned = sum(1 for r in results if r["outcome"] == "warn")
        summary = f"\n{passed} passed, {failed} failed"
        if warned:
            summary += f", {warned} warned"
        unobserved = sum(1 for r in results if r["outcome"] == "indeterminate")
        if unobserved:
            summary += f", {unobserved} indeterminate"
        print(summary)

    if any_failed:
        return 1
    return 2 if any(r["outcome"] == "indeterminate" for r in results) else 0


# --- API Persistence ---

#: Evidence rows per POST. A 55-user CNV namespace is 165 rows (3 stages x 55
#: objects) and each row used to be its own request; batching changes the
#: transport only. 0 or 1 keeps the legacy one-POST-per-row path.
_DEFAULT_EVIDENCE_BATCH = 100

#: Mirrors ``api.schemas.MAX_EVIDENCE_BATCH``. Clamping here means a typo in
#: the env var cannot produce a request the API will reject.
_MAX_EVIDENCE_BATCH = 500


def _evidence_batch_size() -> int:
    """Rows per evidence request, from ``STARGATE_EVIDENCE_BATCH``.

    A bad or oversized value falls back to something the API accepts rather
    than failing the scan; the env var is a kill switch (0/1 = one POST per
    row), not a tuning knob that should ever stop collection.
    """
    raw = os.environ.get("STARGATE_EVIDENCE_BATCH", "").strip()
    if not raw:
        return _DEFAULT_EVIDENCE_BATCH
    try:
        return min(max(0, int(raw)), _MAX_EVIDENCE_BATCH)
    except ValueError:
        return _DEFAULT_EVIDENCE_BATCH


def _submit_evidence_rows(client, run_id: str, stage_id: str, payloads: List[Dict],
                          batch_size: int) -> Tuple[int, int]:
    """Submit one stage's evidence rows, returning ``(created, failed)``.

    A batch that fails at the transport level — an API old enough not to have
    the endpoint, a proxy request cap — is retried row by row, so a deploy
    skew costs a little time instead of a stage's evidence.
    """
    if batch_size <= 1:
        chunks = [payloads]
    else:
        chunks = [payloads[i:i + batch_size] for i in range(0, len(payloads), batch_size)]

    created = failed = 0
    for chunk in chunks:
        if batch_size > 1:
            resp = client.submit_evidence_batch(run_id, stage_id, chunk)
            if not resp.get("error"):
                created += resp.get("created", 0)
                failed += len(resp.get("failed") or [])
                continue

        for payload in chunk:
            one = client.submit_evidence(
                run_id=run_id,
                stage_id=stage_id,
                evidence_type=payload["type"],
                source=payload["source"],
                observed=payload["observed"],
                result=payload["result"],
            )
            if one.get("error"):
                failed += 1
            else:
                created += 1
    return created, failed


def _add_evidence_counts(output: Dict, counts: Dict) -> None:
    """Record how many evidence rows the API actually kept.

    ``persisted`` only says a run exists. These numbers say whether the
    evidence the rubric read is the evidence the API stored — a stage whose
    rows were refused used to still report ``persisted: true``.
    """
    if not counts:
        return
    output["evidence_rows"] = counts.get("rows", 0)
    output["evidence_rejected"] = counts.get("rejected", 0)


def _persist_to_api(
    api_url: str,
    demo_id: str,
    namespace: str,
    lab_code: Optional[str],
    cluster_name: Optional[str],
    collected: List[CollectedEvidence],
    results: List[Dict],
    out_format: str,
) -> Tuple[Optional[str], Optional[str]]:
    """Submit evidence and evaluations to the StarGate API.

    Returns ``(run_id, error, evidence_counts)`` where ``evidence_counts`` is
    ``{"rows": stored, "rejected": refused_by_api}``. Persisting used to be
    gated on ``/health == ok``, which treated a ``degraded`` report — a stale
    scanner, an unconfigured LLM, an unreachable sandbox-api — as "do not
    persist" and silently discarded the whole namespace evaluation. ``_post``
    already returns ``{"error": ...}`` for an unreachable API, so the gate
    bought nothing and cost data.

    The counts exist because ``persisted`` only says a run exists; it does not
    say the evidence a rubric read is the evidence the API stored.
    """
    from cli.api_client import StarGateClient

    client = StarGateClient(api_url)

    run_resp = client.create_run(
        demo_id=demo_id,
        namespace=namespace,
        lab_code=lab_code,
        cluster_name=cluster_name,
    )
    run_id = run_resp.get("run_id")
    if not run_id:
        reason = run_resp.get("error") or str(run_resp)
        print(f"  Failed to create run: {reason}", file=sys.stderr)
        return None, reason, {}

    if out_format == "text":
        print(f"\n  Persisting to API ({api_url})...")
        print(f"  Run: {run_id}")

    batch_size = _evidence_batch_size()
    timestamp = datetime.now(timezone.utc).isoformat()
    created_evidence, failed_evidence = 0, 0

    for r in results:
        stage_id = r["stage_id"]
        client.start_stage(run_id, stage_id)

        payloads = [
            {
                "type": ev.resource_kind,
                "source": ev.source,
                "observed": ev.observed,
                "result": r["outcome"],
                "timestamp": timestamp,
            }
            for ev in collected
        ]
        created, failed = _submit_evidence_rows(client, run_id, stage_id, payloads, batch_size)
        created_evidence += created
        failed_evidence += failed

        # Preserve the same unobserved/null criteria used by local evaluation.
        client.evaluate_stage(run_id, stage_id, evidence=normalize_evidence(stage_id, collected))

    # Close the run. Without this it stays `running` forever, which is why
    # 98% of production runs had no completion time.
    client.complete_run(
        run_id, "failed" if any(r["outcome"] == "fail" for r in results) else "completed"
    )

    if out_format == "text":
        if failed_evidence:
            print(
                f"  Warning: the API rejected {failed_evidence} evidence rows.",
                file=sys.stderr,
            )
        print(
            f"  Persisted {len(results)} stages with {len(collected)} evidence items each "
            f"({created_evidence} rows)."
        )
        print(f"  View report: curl {api_url}/runs/{run_id}/report")

    return run_id, None, {"rows": created_evidence, "rejected": failed_evidence}


# --- Helpers ---

_COLLECT_RESOURCES = {
    "namespace": {"oc_args": ["get", "namespace", "{ns}", "-o", "json"], "always": True},
    "deployment": {"oc_args": ["get", "deployment", "-n", "{ns}", "-o", "json"]},
    "pods": {"oc_args": ["get", "pods", "-n", "{ns}", "-o", "json"]},
    "services": {"oc_args": ["get", "service", "-n", "{ns}", "-o", "json"]},
    "endpoints": {"oc_args": ["get", "endpoints", "-n", "{ns}", "-o", "json"]},
    "routes": {"oc_args": ["get", "route", "-n", "{ns}", "-o", "json"]},
    "events": {"oc_args": ["get", "events", "-n", "{ns}", "-o", "json"]},
    "anarchysubject": {"oc_args": ["get", "anarchysubject", "-n", "{ns}", "-o", "json"]},
}


def _oc_get(namespace: str, oc_args: List[str], kubeconfig: Optional[str] = None) -> Optional[Dict]:
    args = [a.replace("{ns}", namespace) for a in oc_args]
    cmd = ["oc"] + args
    env = None
    if kubeconfig:
        import os
        env = {**os.environ, "KUBECONFIG": kubeconfig}

    result = subprocess.run(
        cmd, capture_output=True, text=True, timeout=30, env=env,
    )
    if result.returncode != 0:
        return None

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def _load_all_rubrics() -> Dict[str, Rubric]:
    rubrics = {}
    if RUBRIC_DIR.is_dir():
        try:
            for r in load_rubrics_from_directory(RUBRIC_DIR):
                rubrics[r.stage] = r
        except RubricLoadError:
            pass
    return rubrics


def _outcome_icon(outcome: StageOutcome) -> str:
    if outcome == StageOutcome.PASS:
        return "[+]"
    elif outcome == StageOutcome.WARN:
        return "[~]"
    elif outcome == StageOutcome.INDETERMINATE:
        return "[?]"
    return "[X]"


def _cmd_proof(args) -> int:
    from engine.proof_tracker import ProofTracker

    if args.proof_command == "status":
        tracker = ProofTracker()
        matrix = tracker.get_matrix()
        fc_map = matrix.get("failure_classes", {})
        if not fc_map:
            print("No proof data yet. Run a proof cycle first.")
            return 0
        print(f"{'Failure Class':<35} {'Status':<12} {'Cycles':<8} {'Consecutive':<13} {'Gate':<15} {'Last Run'}")
        print("-" * 110)
        for name, data in sorted(fc_map.items()):
            print(f"{name:<35} {data.get('status', 'UNTESTED'):<12} {data.get('cycles_completed', 0):<8} "
                  f"{data.get('consecutive_passes', 0):<13} {data.get('gate', 'manual'):<15} {data.get('last_run', '--') or '--'}")
        summary = matrix.get("summary", {})
        if summary:
            print(f"\nTotal: {summary.get('total', 0)} | Proven: {summary.get('proven', 0)} | "
                  f"Verified: {summary.get('verified', 0)} | Untested: {summary.get('untested', 0)}")
        return 0

    elif args.proof_command == "run":
        from engine.proof_orchestrator import run_proof_cycle
        from engine.failure_injector import INJECTORS
        import os

        kubeconfig = os.environ.get("STARGATE_EXECUTOR_KUBECONFIG", "")
        if not kubeconfig:
            print("Error: STARGATE_EXECUTOR_KUBECONFIG not set", file=sys.stderr)
            return 1

        targets = list(INJECTORS.keys()) if args.failure_class == "all" else [args.failure_class]

        for i, fc in enumerate(targets):
            if fc not in INJECTORS:
                print(f"Unknown failure class: {fc}. Available: {', '.join(sorted(INJECTORS.keys()))}", file=sys.stderr)
                return 1
            print(f"[{i+1}/{len(targets)}] Running proof cycle: {fc}")
            try:
                result = run_proof_cycle(failure_class=fc, kubeconfig=kubeconfig, mode=args.mode)
                status = result.get("status", "unknown")
                print(f"  Result: {status}")
            except Exception as e:
                print(f"  Error: {e}", file=sys.stderr)
        return 0

    elif args.proof_command == "history":
        tracker = ProofTracker()
        matrix = tracker.get_matrix()
        fc_data = matrix.get("failure_classes", {}).get(args.failure_class)
        if not fc_data:
            print(f"No proof data for {args.failure_class}")
            return 1
        print(json.dumps(fc_data, indent=2, default=str))
        return 0

    else:
        print("Usage: stargate proof {run|status|history}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
