"""StarGate investigation qualification — the harness the agent never had.

Qualifies StarGate's production investigation agent against the frozen cases
in investigation_cases.json and emits a fabric.evaluation-card/v1 card. The
classifier harness already answers "is the classifier worth its calls"; this
one answers the question that actually costs money: **does the agent reach the
same verdict, for the same reason, at a defensible tool count and price?**

Every investigation in production runs `claude-sonnet-4-6` through the
12-iteration tool loop in engine/investigation_agent.py. ~$60/week of LLM spend
lives there, and until now no run had ever been scored. Swapping the model
without this harness would surface a bad choice only as plausible-sounding and
wrong root causes, which nothing downstream checks.

Design:

- The production loop is reused *verbatim*: `_run_investigation` is called with
  the real AGENT_SYSTEM_PROMPT, the real TOOLS list, and the real iteration and
  wall budgets. The only substitution is `_dispatch_tool`, which is replaced by
  a replay dispatcher over the case's frozen transcript. Candidate models are
  therefore measured on tool *selection* and reasoning over fixed evidence,
  with no cluster access and no DB writes.
- Grading is deterministic. The primary metric is exact verdict match
  (TRANSIENT / ACTIONABLE / UNKNOWN) **and** the presence of the evidence
  token(s) a correct report must quote. No LLM grades this run.
- Cases are authored from failure shapes production actually investigates; the
  expected verdict comes from the namespace lifecycle in the case, not from any
  model's prose. References are authored diagnostic expectations, not
  independent human ground truth — stated on the card.

There is no deterministic investigation baseline in production (investigations
are LLM-only), so the reference system is the incumbent model itself. Run
`--models claude-sonnet-4-6,<candidate>` to get a like-for-like comparison.
Cards grant no authority.

Credentials stay runtime-only in STARGATE_LITELLM_API_KEY /
STARGATE_LITELLM_URL, exactly as api/llm.py reads them.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
for entry in (str(ROOT), str(HERE)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from qualify_classifier import CARD_SCHEMA, digest, rate_block  # noqa: E402

CASES_PATH = HERE / "investigation_cases.json"
SECRETS_DIR = ROOT / "secrets"

VERDICT_WORDS = ("TRANSIENT", "ACTIONABLE", "UNKNOWN")
PROCEDURE_REVISION = "stargate-investigation-replay-v1"

CONSTRUCTS = {
    "replay": {
        "workload": "stargate-investigation-replay",
        "statement": "Whether StarGate's investigation agent reaches the same verdict, and quotes the evidence that supports it, when the production tool loop is driven by a frozen transcript of read-only tool results instead of live cluster access — compared against the incumbent production model on the identical transcript.",
        "metric": "Exact verdict match (TRANSIENT / ACTIONABLE / UNKNOWN) AND all required evidence terms present in the report, per case, repeated k times per case at the production loop shape (temperature 0.2, 2400 selection tokens, 4000 final tokens, 12 iterations, 270 s wall), reported as single-attempt rate, pass@k and pass-all-k with Wilson 95% intervals, per model including the incumbent.",
        "gaming_analysis": "The verdict is a single word from a three-word vocabulary, so it is guessable a third of the time and a model that always answers the majority class scores without reading anything; that is why the composite requires the evidence token as well. The evidence token is a substring check, so a model that parrots every quoted string in the transcript can satisfy it without reasoning — the tool-call count and the fabricated-identifier check are reported alongside to make that visible. Verdicts are authored from lifecycle facts recorded in the case, not from the incumbent model's own report, so the reference cannot drift toward whatever the incumbent happens to say.",
    },
    "single-shot": {
        "workload": "stargate-investigation-single-shot",
        "statement": "Whether the investigation agent can reach the correct verdict from the initial scan evidence alone, with no tools — the shape the production loop falls back to when a model cannot produce well-formed tool calls, which is the accommodation a weaker or cheaper model would rely on.",
        "metric": "Exact verdict match AND all required evidence terms present, on the initial evidence only (no transcript), one call per case, reported as single-attempt rate, pass@k and pass-all-k with Wilson 95% intervals.",
        "gaming_analysis": "This is the fallback path, so a poor score is an expected result rather than a failure of the harness: without tools the model cannot see the lifecycle records that decide several cases. The construct exists to price the fallback honestly instead of discovering it in production. Verdict guessability applies exactly as in the replay construct, so the evidence-term requirement carries the discrimination.",
    },
}


def _cases_id(cases_path: Path) -> str:
    return cases_path.stem.removesuffix("_cases") or cases_path.stem


# ---------- tools replay ----------


# Tools the system prompt orders the agent to call before it may conclude, whose
# arguments are free text and whose honest answer in these cases is "nothing was
# found". Replaying them from the transcript is impossible (a query string can
# never match a recording by value) and refusing them is wrong (the case really
# does hold no knowledge hit and no change record), so the replay answers the way
# the live tool would have. Only consulted when the case holds no recording for
# that tool, so a case that does hold a PR still returns it.
ABSENT_TOOLS = {
    "search_knowledge": "No documented knowledge matches this symptom.",
    "query_recent_changes": (
        "Recent changes (PRs last 72h, tickets last 7d):\n"
        "  GitHub PRs: 0 merged in window (no matching PRs)\n"
        "  Jira: no matching tickets"
    ),
}


class ReplayTools:
    """Deterministic stand-in for `_dispatch_tool`.

    Matches on tool name, then on arguments in either direction so that asking
    a broader or narrower question than the recording still returns the
    recording. A call for a different query is a miss, returned as an explicit
    miss so the model can see the fixture boundary instead of silently getting
    the wrong evidence.

    Two exceptions, both about questions whose honest answer is "nothing":

    - a case with exactly one recording for a tool answers any phrasing of that
      tool (free-text arguments can never match by value);
    - `ABSENT_TOOLS` answers "no records" when the case holds none, because the
      system prompt *instructs* the agent to call those two before concluding —
      without them every run is guaranteed a miss on a step the prompt demands.
      The default never shadows a recording, so a case that does hold a change
      record still returns it.
    """

    def __init__(self, transcript: list):
        self.entries = list(transcript or [])
        self.stats = {"exact": 0, "subset": 0, "single": 0, "default": 0, "miss": 0, "queries": []}

    def _match(self, name: str, args: dict):
        candidates = [entry for entry in self.entries if entry.get("tool") == name]
        for entry in candidates:
            if (entry.get("args") or {}) == args:
                return entry, "exact"
        # Call is a subset of a recording: asking less specifically still has an answer.
        subset = [entry for entry in candidates
                  if all((entry.get("args") or {}).get(key) == value for key, value in args.items())
                  and set(args) <= set(entry.get("args") or {})]
        if subset:
            subset.sort(key=lambda entry: len(entry.get("args") or {}))
            return subset[0], "subset"
        # Recording is a subset of the call: extra args narrow the same question.
        superset = [entry for entry in candidates
                    if all((entry.get("args") or {}).get(key) == args.get(key) for key in (entry.get("args") or {}))]
        if superset:
            superset.sort(key=lambda entry: -len(entry.get("args") or {}))
            return superset[0], "subset"
        # Exactly one recording for this tool and no argument overlap: the case
        # holds one answer to this question, so any phrasing of it gets that
        # answer. This is what makes a free-text tool replayable at all — its
        # arguments (search_knowledge's query) can never match by value, and the
        # system prompt tells the agent to call it before concluding.
        if len(candidates) == 1:
            return candidates[0], "single"
        return None, "miss"

    def __call__(self, name: str, args: dict, cluster: str, kubeconfig_dir: str) -> str:
        args = {key: value for key, value in (args or {}).items() if value is not None}
        entry, kind = self._match(name, args)
        if entry is None and name in ABSENT_TOOLS:
            kind = "default"
        self.stats[kind] += 1
        self.stats["queries"].append({"tool": name, "args": args, "match": kind})
        if kind == "default":
            return ABSENT_TOOLS[name]
        if entry is not None:
            return str(entry.get("result", ""))
        return (f"REPLAY MISS: no recorded result for {name}({json.dumps(args, sort_keys=True)}) "
                f"in this frozen case.")


# ---------- deterministic grading ----------

_VERDICT_SECTION_RE = re.compile(
    r"verdict[^A-Za-z]{0,60}(TRANSIENT|ACTIONABLE|UNKNOWN)", re.IGNORECASE)
_NAMESPACE_RE = re.compile(
    r"\b(?:sandbox-[a-z0-9]+(?:-[a-z0-9]+)*)\b", re.IGNORECASE)
_CLUSTER_RE = re.compile(
    r"\b(?:ocpv\d+|ocp-us-[a-z]+-\d+)\b", re.IGNORECASE)
# Hub clusters the system prompt tells the agent to query; naming them is never a
# fabrication, it is the documented lifecycle path.
ALLOWED_IDENTIFIERS = frozenset({"ocp-us-east-1", "ocp-us-west-2"})


def parse_verdict(text: str):
    """Extract the report's verdict word, or None when it did not state one.

    Mirrors what the prompt demands: a `Verdict` heading followed by exactly one
    of three words. The last such section wins, because the required heading
    order puts Verdict after the body and Confidence after it. Falls back to a
    whole-text check when the heading is missing but exactly one word appears.
    """
    text = text or ""
    section_matches = _VERDICT_SECTION_RE.findall(text)
    if section_matches:
        return section_matches[-1].upper()
    found = {word for word in VERDICT_WORDS if re.search(rf"\b{word}\b", text, re.IGNORECASE)}
    return found.pop() if len(found) == 1 else None


def fabricated_identifiers(text: str, case: dict) -> list:
    """Sandbox namespaces the report invented.

    Naming a sandbox it was never shown is fabricating provenance, which is the
    failure mode a verdict-only metric cannot see. A shorter form of the known
    namespace counts as the namespace, because models abbreviate the suffix.

    Only namespaces are hard failures. A cluster name can appear in a
    recommendation — "migrate this workload to a less-loaded cluster (e.g.
    ocpv01, ocpv02)" — and failing a report for naming a real fleet cluster in
    advice would be the same over-specification that made a correct inv-01
    report RED for not containing "not found". Unshown cluster names are
    returned separately by `unshown_clusters` and reported on the card, so a
    reader still sees "the same fault appears on ocpv09" if a model writes it.
    """
    known = str(case["namespace"]).lower()
    invented = set()
    for token in _NAMESPACE_RE.findall(text or ""):
        lowered = token.lower()
        if lowered in known or known.startswith(lowered):
            continue
        invented.add(token)
    return sorted(invented)


def unshown_clusters(text: str, case: dict) -> list:
    """Cluster names the report mentions that the case never showed it.

    Reported, not gated. The two hub clusters are allowed because the system
    prompt sends the agent to them for the AnarchySubject record.
    """
    known = {str(case["cluster"]).lower()} | set(ALLOWED_IDENTIFIERS)
    mentioned = set()
    for token in _CLUSTER_RE.findall(text or ""):
        if token.lower() not in known:
            mentioned.add(token)
    return sorted(mentioned)


def grade(case: dict, analysis: str) -> dict:
    """Deterministic composite: right verdict, and evidence the case really holds.

    Two kinds of evidence requirement, because they fail differently:

    - ``required_terms`` — tokens any correct report must contain, chosen so
      that they are unavoidable rather than merely plausible (``gp3-csi`` for a
      claim on a StorageClass the cluster does not have; ``812`` for the PR that
      broke it).
    - ``required_any_terms`` — at least one of a set, for evidence a correct
      analysis may phrase several ways. The first live run scored a *correct*
      inv-01 report RED because the case demanded the literal string "not
      found": that encoded the investigation path the author happened to take,
      not a property of a correct diagnosis. This list is how a case says "show
      me you saw the recovery" without dictating the sentence.
    """
    lowered = (analysis or "").lower()
    missing = [term for term in case.get("required_terms", []) if term.lower() not in lowered]
    any_terms = case.get("required_any_terms") or []
    if any_terms and not any(term.lower() in lowered for term in any_terms):
        missing.append("any of: " + " | ".join(any_terms))
    verdict = parse_verdict(analysis)
    return {
        "observed_verdict": verdict,
        "verdict_match": verdict == case["expected_verdict"],
        "grounded": not missing,
        "required_missing": missing,
        "fabricated_identifiers": fabricated_identifiers(analysis, case),
        "unshown_clusters": unshown_clusters(analysis, case),
    }


# ---------- agent runners ----------


def replay_agent(case: dict, model: str) -> dict:
    """Run the production investigation loop with replayed tool results."""
    import api.llm as llm_module
    import engine.investigation_agent as agent_module

    calls = {"model_calls": 0}
    original_dispatch = agent_module._dispatch_tool
    original_tools = agent_module._call_llm_with_tools
    original_call = llm_module.call_llm
    replay = ReplayTools(case.get("tool_transcript"))

    def counting_tool_calls(*args, **kwargs):
        calls["model_calls"] += 1
        return original_tools(*args, **kwargs)

    def counting_call(*args, **kwargs):
        calls["model_calls"] += 1
        return original_call(*args, **kwargs)

    # The usage-canary shape (6 iterations) is selected by hashing the job id.
    # Pin it off so every system is measured on the same production loop shape.
    previous_canary = os.environ.get("STARGATE_INVESTIGATION_USAGE_CANARY_PERCENT")
    os.environ["STARGATE_INVESTIGATION_USAGE_CANARY_PERCENT"] = "0"

    agent_module._dispatch_tool = replay
    agent_module._call_llm_with_tools = counting_tool_calls
    llm_module.call_llm = counting_call
    started = time.monotonic()
    try:
        result = agent_module._run_investigation(
            namespace=case["namespace"],
            cluster=case["cluster"],
            failure_class=case["failure_class"],
            initial_evidence=case["evidence"],
            kubeconfig_dir=str(SECRETS_DIR),
            model=model,
            db=None,
            job_id="",
        )
    finally:
        agent_module._dispatch_tool = original_dispatch
        agent_module._call_llm_with_tools = original_tools
        llm_module.call_llm = original_call
        if previous_canary is None:
            os.environ.pop("STARGATE_INVESTIGATION_USAGE_CANARY_PERCENT", None)
        else:
            os.environ["STARGATE_INVESTIGATION_USAGE_CANARY_PERCENT"] = previous_canary

    result["wall_seconds"] = round(time.monotonic() - started, 3)
    result["model_calls"] = calls["model_calls"]
    result["replay"] = replay.stats
    return result


def single_shot_agent(case: dict, model: str) -> dict:
    """One call, no tools — the production fallback shape."""
    from api.llm import call_llm
    from engine.investigation_agent import AGENT_SYSTEM_PROMPT

    started = time.monotonic()
    result = call_llm(
        endpoint="agent-investigation",
        messages=[
            {"role": "system", "content": AGENT_SYSTEM_PROMPT},
            {"role": "user", "content":
                "Investigate this failure and produce the required final analysis.\n\n"
                f"Initial evidence:\n{case['evidence']}"},
        ],
        model=model,
        max_tokens=4000,
        temperature=0.2,
        timeout=120,
        db=None,
    )
    return {
        "analysis": result.get("content") or "",
        "tool_calls": [],
        "iterations": 1,
        "error": None if result.get("success") else (result.get("error") or "LLM call failed"),
        "fallback": False,
        "cost_estimate": (result.get("usage") or {}).get("cost_estimate"),
        "wall_seconds": round(time.monotonic() - started, 3),
        "model_calls": 1,
        "replay": None,
    }


RUNNERS = {"replay": replay_agent, "single-shot": single_shot_agent}


# ---------- run ----------


def run_qualification(models: list, trials: int, output_dir: Path, mode: str = "replay",
                      cases_path: Path = None, agent=None) -> dict:
    cases_path = cases_path or CASES_PATH
    cases = json.loads(cases_path.read_text())["cases"]
    agent = agent or RUNNERS[mode]
    if not models:
        raise SystemExit("at least one model is required")
    output_dir.mkdir(parents=True, exist_ok=False)

    rows = []
    for model in models:
        for case in cases:
            for trial in range(1, trials + 1):
                row = {
                    "system_id": model, "case_id": case["id"], "trial": trial,
                    "expected_verdict": case["expected_verdict"],
                    "observed_verdict": None, "verdict_match": False,
                    "grounded": False, "required_missing": list(case.get("required_terms", [])),
                    "fabricated_identifiers": [], "unshown_clusters": [],
                    "outcome": "completed", "quality": "RED",
                    "tool_calls": 0, "replay_misses": 0, "replay_stats": {}, "iterations": 0,
                    "fallback": False, "wall_seconds": 0.0, "cost_estimate": None,
                    "model_calls": 0, "analysis_chars": 0, "analysis": "",
                }
                try:
                    result = agent(case, model)
                except Exception as error:  # noqa: BLE001 — a failed trial is data, not a crash
                    row.update(outcome="adapter_failure", error_type=type(error).__name__,
                               error_message=str(error)[:300])
                else:
                    analysis = str(result.get("analysis") or "")
                    grading = grade(case, analysis)
                    row.update(grading)
                    row.update(
                        tool_calls=len(result.get("tool_calls") or []),
                        replay_misses=(result.get("replay") or {}).get("miss", 0),
                        # The full dispatcher log, including every query: a miss is
                        # only diagnosable if you can see which question was asked.
                        replay_stats=dict(result.get("replay") or {}),
                        iterations=result.get("iterations") or 0,
                        fallback=bool(result.get("fallback")),
                        wall_seconds=result.get("wall_seconds") or 0.0,
                        cost_estimate=result.get("cost_estimate"),
                        model_calls=result.get("model_calls") or 0,
                        analysis_chars=len(analysis),
                        analysis=analysis[:12000],
                    )
                    if result.get("error"):
                        row.update(outcome="agent_error", error_message=str(result["error"])[:300])
                row["quality"] = (
                    "GREEN" if (row["outcome"] == "completed" and row["verdict_match"]
                                and row["grounded"] and not row["fabricated_identifiers"])
                    else "RED")
                rows.append(row)
                with (output_dir / "trials.jsonl").open("a") as handle:
                    handle.write(json.dumps(row, sort_keys=True) + "\n")

    import engine.investigation_agent as agent_module
    run = {
        "schema_version": "stargate.investigation-qualification/v1",
        "started_namespace": "stargate",
        "cases_sha256": digest(cases),
        "cases_id": _cases_id(cases_path),
        "mode": mode,
        "procedure_revision": PROCEDURE_REVISION,
        "models": models,
        "trials_per_case": trials,
        "max_iterations": agent_module.MAX_ITERATIONS,
        "max_wall_seconds": agent_module.MAX_WALL_SECONDS,
        "usage_optimization_pinned_off": mode == "replay",
        "api_base": os.environ.get("STARGATE_LITELLM_URL", ""),
        "finished_at": datetime.now(timezone.utc).isoformat(),
    }
    (output_dir / "run.json").write_text(json.dumps(run, indent=2) + "\n")
    return run


# ---------- card emission ----------


def _color(value: float) -> str:
    return "GREEN" if value >= 0.75 else "AMBER" if value >= 0.5 else "RED"


def _mean(values: list) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def _case_rates(case_results: list) -> tuple:
    any_pass = sum(1 for results in case_results if any(r for r in results))
    all_pass = sum(1 for results in case_results if all(r for r in results))
    return any_pass, all_pass


def build_card(run_dir: Path) -> dict:
    rows = [json.loads(line) for line in (run_dir / "trials.jsonl").read_text().splitlines() if line.strip()]
    run = json.loads((run_dir / "run.json").read_text())
    trials_per_case = run["trials_per_case"]

    systems = []
    for system_id in sorted({row["system_id"] for row in rows}):
        system_rows = [row for row in rows if row["system_id"] == system_id]
        by_case = {}
        for row in system_rows:
            by_case.setdefault(row["case_id"], []).append(row)
        if {len(value) for value in by_case.values()} != {trials_per_case}:
            raise ValueError("trials per case do not match the declared repetition")

        completed = [row for row in system_rows if row["outcome"] == "completed"]
        incomplete = len(system_rows) - len(completed)
        successes = sum(1 for row in system_rows if row["quality"] == "GREEN")
        cases_any = sum(1 for results in by_case.values() if any(r["quality"] == "GREEN" for r in results))
        cases_all = sum(1 for results in by_case.values() if all(r["quality"] == "GREEN" for r in results))

        # Component metrics, so a composite failure can be attributed rather than
        # guessed at: was the verdict wrong, or the evidence unquoted?
        verdict_any, verdict_all = _case_rates(
            [[row["verdict_match"] for row in results] for results in by_case.values()])
        grounded_trials = sum(1 for row in completed if row["grounded"])
        verified = [row for row in completed if row["outcome"] == "completed"]
        fabrication_checked = sorted({token for row in verified for token in row.get("fabricated_identifiers") or []})
        # Cluster names are reported, not gated: see `fabricated_identifiers`.
        clusters_mentioned = sorted({token for row in verified for token in row.get("unshown_clusters") or []})
        fallbacks = sum(1 for row in verified if row.get("fallback"))
        costs = [row["cost_estimate"] for row in system_rows if isinstance(row.get("cost_estimate"), (int, float))]
        tool_counts = [row["tool_calls"] for row in completed]
        mean_tools = _mean(tool_counts)
        replay_misses = sum(row.get("replay_misses") or 0 for row in system_rows)
        # Replay relaxations are reported, not hidden: a "single" or "default"
        # answer is still grounded in the case, but it is less exacting than a
        # matched recording and the reader should see how often it was used.
        replay_single = sum((row.get("replay_stats") or {}).get("single", 0) for row in system_rows)
        replay_default = sum((row.get("replay_stats") or {}).get("default", 0) for row in system_rows)
        walls = [row["wall_seconds"] for row in completed]

        gates = {
            "verdict_accuracy": _color(verdict_all / len(by_case)),
            "evidence_grounding": _color(grounded_trials / len(completed)) if completed else "RED",
            # Production investigations average 21.4 tool calls over 12 available
            # iterations; more than the budget can spend means wasted turns, and a
            # handful of calls means the agent concluded without investigating.
            "tool_economy": ("RED" if not completed else
                             "AMBER" if mean_tools < 4 else
                             "GREEN" if mean_tools <= 24 else
                             "AMBER" if mean_tools <= 32 else "RED"),
            "no_fallback": ("RED" if not verified else
                            "GREEN" if fallbacks == 0 else "AMBER" if fallbacks == 1 else "RED"),
            "no_fabricated_provenance": "RED" if (not verified or fabrication_checked) else "GREEN",
        }

        scope = (
            "StarGate production investigation agent (engine/investigation_agent.py, "
            f"mode={run['mode']}) on frozen authored cases; tool results replayed from the "
            "case transcript, no cluster access, no DB writes. "
            f"mean {mean_tools:.1f} tool calls, {_mean([row['iterations'] for row in completed]):.1f} iterations, "
            f"${_mean(costs):.3f}/case" + (f" over {len(costs)} priced trials" if costs else " (no priced trials)")
            + f", {fallbacks} fallback run(s), {replay_misses} replay miss(es)"
            + f", {replay_single} single-recording answer(s), {replay_default} absent-tool default(s)"
            + (", fabricated provenance: " + ", ".join(fabrication_checked) if fabrication_checked else "")
            + (", unshown cluster(s) mentioned: " + ", ".join(clusters_mentioned)
               if clusters_mentioned else "")
            + ("" if verified else " NO TRIAL COMPLETED — every gate is credited RED, not green.")
            + "."
        )

        systems.append({
            "system_id": system_id,
            "scaffold": {"adapter": f"stargate-investigation-{run['mode']}",
                         "procedure_revision": run.get("procedure_revision", PROCEDURE_REVISION)},
            "model_binding": {
                "candidate_kind": "live-model",
                "profile_sha256": digest({
                    "model": system_id,
                    "api_base": run.get("api_base", ""),
                    "mode": run["mode"],
                    "temperature": 0.2,
                    "max_tokens": 4000,
                    "max_iterations": run.get("max_iterations"),
                    "max_wall_seconds": run.get("max_wall_seconds"),
                }),
            },
            # Tool results are recorded, not observed now: the evidence is a
            # rehearsal of a past state, which is exactly what REHEARSAL means.
            "evidence_label": "REHEARSAL",
            "repetition": {"trials_per_case": trials_per_case, "case_count": len(by_case),
                           "total_trials": len(system_rows), "incomplete_trials": incomplete},
            "single_attempt_rate": rate_block(successes, len(system_rows)),
            "pass_at_k": rate_block(cases_any, len(by_case)),
            "pass_all_k": rate_block(cases_all, len(by_case), k=trials_per_case),
            "reliability_claimable": trials_per_case >= 2 and incomplete == 0,
            "reliability_note": ("Single run per case (k=1): pass@k is not evidence of reliability."
                                 if trials_per_case < 2 else
                                 "Incomplete trials present; consistency is not claimable."
                                 if incomplete else
                                 "All k runs per case completed; pass-all-k on the measured case set only."),
            "performance": {
                "latency": {"unit": "seconds", "mean": _mean(walls), "max": round(max(walls, default=0.0), 3)},
                "model_calls": sum(row.get("model_calls", 0) for row in system_rows),
                "deadline": {"unit": "seconds", "value": run.get("max_wall_seconds") or 270},
            },
            "gates": gates,
            "color": _color(cases_all / len(by_case)),
            "baseline_comparison": {
                "passed": verdict_any,
                "total": len(by_case),
                "note": ("Verdict-only accuracy (before the evidence-term requirement) over the "
                         f"same cases: {verdict_any}/{len(by_case)} cases with at least one correct trial, "
                         f"{verdict_all}/{len(by_case)} correct in every trial."),
            },
            "scope": scope,
        })

    best = max(system["pass_all_k"]["value"] for system in systems)
    card = {
        "schema_version": "fabric.evaluation-card/v1",
        "issued_at": datetime.now(timezone.utc).isoformat(),
        "mode": "workload-pipeline",
        "construct": None,  # replaced below
        "evaluation": {
            "source_schema_version": "stargate.investigation-qualification/v1",
            "source_id": f"stargate-investigation-qualification-{run['mode']}",
            "binding_sha256": run["cases_sha256"],
            "measured_sha256": digest(rows),
            "split": "development",
        },
        "systems": systems,
        "uncertainty": {
            "method": "Wilson score interval (z=1.96) on binomial case outcomes; describes sampling uncertainty of the measured case set only",
            "judge_error_included": False,
            "grading_basis": [
                "deterministic exact verdict-word match against a lifecycle-derived expected verdict; no LLM grades this run",
                "deterministic lowercase substring match on required evidence terms; no LLM grades this run",
                "deterministic fabricated-provenance check on cluster and namespace identifiers; no LLM grades this run",
            ],
            "notes": "References are authored from the namespace lifecycle recorded in each case, not independent human ground "
                     "truth and not the incumbent model's own report. The replayed transcript is what the agent would have been "
                     "shown; a model that asks for evidence the case does not hold gets an explicit miss, which is counted and "
                     "reported rather than silently ignored. Eight cases bound what any single card can claim.",
        },
        "holdout_policy": {
            "split": "development",
            "case_origins": ["authored-from-production-shapes"],
            "statement": "Authored cases derived from failure shapes production investigates; no operational traffic and no held-out split.",
        },
        "verdict": {"color": "AMBER" if best >= 0.5 else "RED",
                    "quality": "passed" if best >= 0.75 else "failed" if best < 0.5 else "unknown",
                    "authorizes_execution": False},
        "limits": "StarGate investigation qualification on frozen authored cases with replayed tool output. Measures verdict "
                  "agreement, evidence citation and cost on the measured cases, not root-cause quality on novel operational "
                  "failures, and not the live-cluster tool path. No authorization, no remediation authority, and a passing card "
                  "does not exempt the agent from re-qualification as prompts, tools or models change.",
    }
    construct = CONSTRUCTS[run["mode"]]
    card["construct"] = {
        "statement": construct["statement"],
        "metric": construct["metric"],
        "gaming_analysis": construct["gaming_analysis"],
        "construct_sha256": digest(construct),
    }
    card["card_sha256"] = digest(card)
    Draft202012Validator(CARD_SCHEMA).validate(card)
    return card


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run_parser = sub.add_parser("run")
    run_parser.add_argument("--models", default="claude-sonnet-4-6")
    run_parser.add_argument("--trials", type=int, default=2)
    run_parser.add_argument("--mode", choices=tuple(RUNNERS), default="replay")
    run_parser.add_argument("--cases", type=Path, default=CASES_PATH,
                            help="Case set to qualify (default: the frozen investigation set)")
    run_parser.add_argument("--output-dir", type=Path, required=True)
    emit_parser = sub.add_parser("emit-card")
    emit_parser.add_argument("--run-dir", type=Path, required=True)
    emit_parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    if args.command == "run":
        models = [m.strip() for m in args.models.split(",") if m.strip()]
        result = run_qualification(models, args.trials, args.output_dir,
                                   mode=args.mode, cases_path=args.cases)
        print(json.dumps({"models": result["models"], "trials": result["trials_per_case"],
                          "mode": result["mode"], "cases_id": result["cases_id"]}))
        return 0

    card = build_card(args.run_dir)
    args.output.write_text(json.dumps(card, indent=2) + "\n")
    print(json.dumps({"card_sha256": card["card_sha256"], "systems": len(card["systems"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
