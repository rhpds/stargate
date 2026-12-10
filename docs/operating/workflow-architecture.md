# StarGate workflow architecture, stage by stage

One diagram per piece of the pipeline, and for each piece: what triggers it,
what it reads, what it writes, and the rule that constrains it. Every claim here
is anchored to a module; where the doc says "measured", the number came from the
running system rather than from arithmetic.

A rendered reading view lives beside this file —
[`workflow-architecture.html`](workflow-architecture.html) — with the gate
table, the environment variables and the numbers of record per stage. That page
was generated at a point in time and keeps its own diagram markup; this markdown
file is the source of truth, and its diagrams are the Graphviz sources in
[`docs/diagrams/`](../diagrams/) rendered to committed SVG. When a stage changes,
edit the `.dot` and regenerate — do not treat the HTML as the diagram source.

The stages, in the order evidence travels:

| # | Stage | One sentence | Code |
|---|---|---|---|
| 1 | **Discover** | Collect what is true about a namespace, a cluster, or a provisioning job | `cli/`, `collectors/` |
| 2 | **Evaluate** | Score that evidence against a rubric, tri-state | `engine/rubric_evaluator.py`, `rubrics/` |
| 3 | **Correlate** | Decide what this failure belongs to and whether it is one failure or many | `engine/lab_mapper.py`, `events/nanoagents.py`, `contracts/` |
| 4 | **Classify** | Name the fault, deterministically first, LLM second | `failure-classes/`, `engine/auto_llm.py` |
| 5 | **Investigate** | Spend tokens to find out *why*, only where it is worth it | `engine/investigation_agent.py`, `engine/attention_classifier.py` |
| 6 | **RCA & review** | Turn the investigation into a verdict, and grade the grader | `engine/adjudication.py`, `engine/known_issues.py` |
| 7 | **Remediate** | Propose, gate, approve, execute, and be able to undo | `api/action_executor.py`, `engine/catalog_loader.py` |
| 8 | **Verify & publish** | Prove the fix with the next evaluation, then tell people | `engine/proof_tracker.py`, `events/bus.py` |

A vocabulary warning before the diagrams: the code has its own six stage names
for the cross-system proof pipeline, `detect → hypothesize → classify →
recommend → prove → trust` (`engine/pipeline_rubric.py`, `STAGES`). They are
**not** the same axis as the table above — `hypothesize` is closer to Investigate
than to Correlate. This doc uses the operator vocabulary because it describes
what the software does in one pass; the proof matrix uses its own words because
it grades the same failure class across Deepfield, GeoLux and StarGate. Do not
treat one as a rename of the other.

---

## 0. The whole loop

![The whole loop, stage 1 through 8](../diagrams/stage-00-loop.svg)

The loop is deliberately **not** a straight line: a pass exits at Evaluate, and a
failed verification re-enters Investigate rather than looping through
classification again. Two stages can also be skipped entirely — Classify is
skipped for faults the deterministic taxonomy already named, and Investigate is
skipped for anything the attention classifier scores as expected behaviour.

---

## 1. Discover

Two collectors with different clocks and different failure modes: the scanner
(workload clusters, tiered) and the control-plane workers (AAP, Babylon,
Poolboy, Sandbox API, Showroom, Tekton, Labagator, Demolition, Zerotouch).

![Stage 1 Discover — scheduler threads, the scanner worker, and the API write path](../diagrams/stage-01-discover.svg)

**What it produces.** `runs` (one row per scan of one namespace, or per cluster
for a tier-1 stage), `stages`, `evidence`, and a scan-history snapshot per tick
that `/metrics` and `/health` read. Lab identity *is* the namespace — the scanner
passes `lab_code=ns` (`_collect_namespace`), because routing through `LabMapping`
resolved 621 namespaces to 6 lab codes and wrote 444 of them into one dead
namespace.

**The rule that bites.** Tier 2 builds its rotation from `oc get pods -A`, so a
lab with zero pods is invisible to it — measured 272 of 1,197 lab namespaces
(22.7%) on 3 Dec, which is why tier 3 now derives its inventory from
`oc get namespaces` and publishes `stargate_tier3_unobserved_namespaces` for the
difference. Discovery is measured, not assumed: the gap has a number and a
dashboard.

**Each collector separately:** [diagrams.md §5](diagrams.md#5-collectors--one-flow-per-source-family)
draws all nine source families — the three cluster tiers, the OpenShift probes,
the control-plane REST collectors, and the two self-observation jobs.

---

## 2. Evaluate

The place where tri-state lives. A criterion is `pass`, `fail`, or *not known*,
and "not known" is never silently converted into either of the others.

![Stage 2 Evaluate — entry and exit criteria, tri-state outcomes](../diagrams/stage-02-evaluate.svg)

**Rubrics, not code.** `rubrics/platform/*.yaml` — fourteen files: `namespace-ready`,
`deployment-ready`, `route-ready`, `smoke-test-ready`, `showroom-healthy`,
`vm-runtime-ready`, `provision-complete`, `destroy-complete`,
`nested-cluster-api-ready`, `cluster-health`, `storage-catalog-health`,
`storage-clone-ready`, `model-endpoint-ready`, `run-created`. Adding a stage
means adding a file, not a branch.

**The rule that bites.** `warn` means *no required criterion failed*, so it is
not a fault and must not feed the investigation queue. The investigation consumer
triggers on `evaluation.failed` only, after a warned lab was investigated 106
times in a month for an optional criterion (an HTTP 426 on a console route)
while passing 576 evaluations a day. Tri-state discipline is what makes that
distinction expressible in the first place.

---

## 3. Correlate

The smallest stage and the one that decides how much the rest costs. Three
different correlations run at three different timescales.

![Stage 3 Correlate — identity, event correlation, cross-source joins](../diagrams/stage-03-correlate.svg)

**Identity is a join, not a guess.** `lab_mapper.refresh_lab_mappings()` runs in
the API refresh loop and fills `lab_mappings` (catalog item, base type,
namespace pattern, pool pattern, AgnosticV path). It is enrichment only — the
evaluator never asks it who the evidence belongs to.

**Lifecycle correlation is an outcome contract, not a heuristic.**
`contracts/outcome_contracts.py` defines `ProvisionOutcome` and
`ReclamationOutcome`; only explicit job statuses count. A running pod or a
deleted namespace never proves success. That is also the rule the investigation
agent has to follow: if the namespace is gone, `query_lifecycle_outcomes` runs
before any conclusion, and a PASS destroy episode means "stale evidence", not
"active fault".

**Event correlation is free.** The nanoagent pipeline runs before any consumer:
filter → correlate → triage → impact, all pure functions, no LLM. A systemic
signal is arithmetic — more than 5 events in the window and more than 20% of the
cluster sharing one failure class. Only what survives that is worth a token.

**The rule that bites.** Correlation must not mutate evidence. `CorrelateAgent`
annotates an event (systemic flag, rate, affected clusters); it does not rewrite
the evaluation. When correlation is wrong, the fix is a new signal, not a
backfill — the 117 bad `nested_api_not_ready` rows from 3 Dec are still in the
table on purpose.

---

## 4. Classify

Deterministic first, model second, and the model is not allowed to invent a
class that the taxonomy does not have.

![Stage 4 Classify — deterministic taxonomy first, quality-gated LLM second](../diagrams/stage-04-classify.svg)

**Where the taxonomy lives.** `failure-classes/*.yaml` — nine files, one per
source family (`infrastructure`, `k8s-events`, `aap`, `alertmanager`,
`reclamation`, `workshop-provision`, `summit`, `troshka`, `sub-classes`). Each
class carries a regex `pattern`, a `severity`, and human-readable `remediation`
steps. `engine/failure_class_loader.py` loads them; nothing is hardcoded in
Python.

**Why the LLM is second.** The deterministic path is exact, free, and
reproducible, and it covers the classes the taxonomy knows. The LLM exists for
the long tail — and it writes `ProposedClassification`, not `evaluations`, so a
bad classification is visible as a proposal rather than becoming the record.
Dedup is by `(run_id, stage_id)` and by `(stage_id, first 100 chars of message)`,
which is what keeps the same crashloop from being priced every five minutes.

**The rule that bites.** An obscure failure stays `unclassified` rather than
being forced into the nearest class. An empty class is a measurement; a wrong
class is a lie that propagates into every aggregate downstream.

---

## 5. Investigate

The only stage that spends money, so it is the only stage with an admission
controller.

![Stage 5 Investigate — nine admission checks, then the read-only agent](../diagrams/stage-05-investigate.svg)

**Admission is the architecture.** `attention_classifier.should_auto_investigate`
is a ladder of nine checks, laid out as steps 0–9 in the code (1 and 2 are one
attention test, 7b a sub-budget of 7), and every step is cheaper than the one
below it: ignore anything that is not an RHDP namespace; classify attention
against a 7-day baseline (`stuck`, `anomalous`, `provisioning`, `expected`); skip a
namespace investigated in the last 4 h; attach a recurrence to a known
ACTIONABLE diagnosis for the same class within 24 h instead of paying to
re-find it; then pattern dedup (2 h), per-catalog rate limit (3/h), the daily
budget (200/day, with a separate budget for `anomalous` that defaults to 0 and
is therefore off unless someone turns it on), a resolution-profile skip when
the class self-resolves at least half the time, and learned suppression when
three of the last five investigations of that class returned `TRANSIENT` —
overridden if the lab has had no passing evaluation for 4 h. A lab that fails
the same optional criterion every day is `expected`, and the whole point is
that it never reaches the model. The producers add their own caps on top —
`_scan_for_investigations` takes at most 10 per scan. Measured cost when a
failure does reach the model: 1,059 investigations in 30 days, $117.33, $0.11
each.

**Tools are read-only, and the prompt says so.** `oc_read` is the only path to a
cluster; the rest read StarGate's own tables, GitHub, Poolbagator, Babylon and
the knowledge base. The agent's "Shadow Remediation" section is documentation for
a human — never executed. That is the boundary that makes auto-investigation
safe to leave running.

**The rule that bites.** The verdict vocabulary is exactly three words —
`TRANSIENT`, `ACTIONABLE`, `UNKNOWN` — and `UNKNOWN` is a legitimate answer.
When the agent is unsure, an authored UNKNOWN is kept (inv-05 stayed UNKNOWN
even though both blind reviewers said TRANSIENT), because a verdict that
disagrees with its own evidence is worse than an admitted gap.

---

## 6. RCA and review

The investigation produces a diagnosis; this stage decides whether to believe it
and whether it is the same problem somebody already knows about.

![Stage 6 RCA and review — adjudication, known issues, causal chain](../diagrams/stage-06-rca.svg)

**Grading the grader.** Adjudication runs two blind reviewers and a judge only
when enabled (`STARGATE_ADJUDICATION_REVIEWERS` / `_JUDGE`, plus a
`STARGATE_ADJUDICATION_DAILY_LIMIT` of 20), because it costs money and its value
is in the disagreement rate, not the agreement. A reviewer's verdict is graded on
whether it can *cite* evidence, not on whether it sounds right: every pass must
mark observation, root cause and remediation as `supported`, `contradicted` or
`unknown`, citing only IDs from the supplied evidence set, and the judge's
agreement flag is itself checked against the two slots it reports. 52.9%
agreement over 346 adjudicated investigations is the number that says the
agent's verdict is a hint, not an authority — and it is published rather than
buried.

**Agreement is not verification.** The best possible outcome of this stage is
literally labelled `model_agreement_not_human_verification`. Three models
agreeing is a consistency signal; only a person reading the evidence can verify.
That is why `model_supported` still routes to human review before any action,
and why an `UNKNOWN` verdict is a passing answer rather than a failure.

**The causal chain is the artifact.** `build_causal_chain` assembles the whole
lineage for one investigation and *names the missing legs* instead of omitting
them. That is what makes "why did we do this?" answerable six weeks later
without trusting anyone's memory.

**The rule that bites.** Adoption is measured, not assumed: 4 of 1,059
investigations were actually reviewed in the 30-day window. A review process
nobody uses is a cost centre with a dashboard; the number is in the doc so it
cannot quietly become "we review these".

---

## 7. Remediate

Six independent checks across four numbered gates, in the order that fails
cheapest first.

![Stage 7 Remediate — six checks across four numbered gates](../diagrams/stage-07-remediate.svg)

**Two tiers of remediation.** Kubernetes-native actions run against the workload
cluster; RHDP-managed actions go through Anarchy/Poolboy. The lab's
`execution_mode` (`recommend_only`, `low_risk_auto`, `full_auto`) decides which
is even possible, and `recommend_only` is the default — a lab that has not opted
in cannot be touched by an automatic path. `full_auto` still caps at medium-risk
catalog commands; it is not an unbounded mode.

**The gates are ordered by cost of failure, not by code layout.** Six checks
across four numbered gates (the numbering really does start at −1, because the
allowlist was added ahead of an already-shipped gate): namespace allowlist first
(never remediate outside the RHDP ecosystem), then the lab's own mode, then the
risk ceiling, then rate limiting, then dry-run, then confidence. Each one writes
its reason into `audit_log` before returning, so a *blocked* action is as
auditable as an executed one. Note the ordering consequence: a `recommend_only`
lab never reaches the dry-run or confidence check, so its audit rows say
`skipped_recommend_only` and nothing else.

**The rule that bites.** Confidence below threshold does not execute and does not
disappear — it becomes a `pending_action` for a human. And a blast-radius
question is answered before the action, not after: `action_simulator` and the
GeoLux precheck exist so "what would this break?" is a row in the queue rather
than a postmortem.

---

## 8. Verify and publish

![Stage 8 Verify and publish — the proof join and the event bus](../diagrams/stage-08-verify.svg)

**Verification is a database join, not a promise.** `remediations.verification_eval_id`
points at the evaluation that passed afterwards; if none does, the row says so.
That is what makes the fix rate computable instead of anecdotal.

**Delivery is best-effort on purpose.** The event row is persisted
synchronously; forwarding runs on a 2-worker pool with a 500-item bound. On 2 Dec
three `cluster-health` evaluations were lost because `/runs/.../evaluate` held
for a GeoLux 429 retry — the fix was to stop making the write path wait for
somebody else's API.

**The rule that bites.** A new signal ships dark. The gauge or event exists and
is measured, but no alert rule and no threshold uses it until it has been watched
against real fleet traffic. `stargate_tier3_unobserved_namespaces` shipped that
way on 3 Dec and is still not wired to an alert.

**The bus in full:** [diagrams.md §6](diagrams.md#6-event-bus-and-consumers) has
the emit → nanoagent → persist → dispatch path with the backlog bound and the
per-consumer retry, and [diagrams.md §9](diagrams.md#9-tier-3-freshness--has-every-lab-been-looked-at-recently)
has the freshness measurement this rule refers to.

---

## 9. The loops that are not the failure pipeline

Several independent jobs share the same database and the same refresh loop. They
are not stages of the above and should not be read as such.

![The refresh-loop jobs that are not stages of the pipeline](../diagrams/stage-09-loops.svg)

Two of these deserve their own sentence because they are easy to mistake for the
main pipeline:

- **The proof lab** is the pipeline testing itself. `engine/failure_injector.py`
  injects a known failure in a test namespace, `proof_orchestrator` runs the
  cycle, `proof_tracker` records whether each stage did its job. It is the only
  place where a "miss" is unambiguous, because the ground truth was authored.
- **Capacity forecasting** is a different question with the same tables: not
  "is this lab healthy" but "how many more labs fit". It reads pool state,
  catalog demand and cluster saturation and writes `capacity_forecasts`; it never
  touches remediation.

---

## 10. Where the data lands

| Stage | Writes | Read by |
|---|---|---|
| Discover | `runs`, `stages`, `evidence`, scan-history JSON | Evaluate, `/metrics`, `/health` |
| Evaluate | `evaluations` (outcome, failure_class, sub_class, criteria_results) | Correlate, Classify, all aggregates |
| Correlate | `lab_mappings`, `source_events`, episode columns | Classify, Investigate, causal chain |
| Classify | `evaluations.failure_class`, `proposed_classifications` | Investigate, aggregates |
| Investigate | `investigations` (root_cause, verdict, confidence, cost) | RCA, adjudication |
| RCA | `adjudications`, `known_issues`, `precision_digests` | Remediate, dashboards |
| Remediate | `pending_actions`, `remediations`, `audit_log` | Verify, audit |
| Verify | `remediations.verification_eval_id`, receipts | Knowledge base, next cycle |

## 11. The invariants

These are the rules that hold across every stage, and each one has a scar behind
it in `docs/operating/config-log.md`:

1. **Unknown is not failure and not success.** Tri-state everywhere; optional
   criteria failing is `warn`, and `warn` is not a fault.
2. **Evidence is append-only.** Wrong rows are named, not rewritten.
3. **The write path waits for nobody.** Events dispatch off-thread; consumers
   retry on their own time.
4. **Read-only means read-only.** Investigation tools cannot write; the executor
   is the only writer, and it sits behind the gates in §7.
5. **A signal ships dark.** Measure first; alert rules come after real traffic.
6. **Every measurement has an owner and a number.** If a stage cannot say what it
   costs or how often it is wrong, it is not finished.

## See also

- [workflow-architecture.html](workflow-architecture.html) — this document as a
  styled page, with every stage's gates, env vars and numbers expanded
- [architecture.md](architecture.md) — components, deployment topology
- [diagrams.md](diagrams.md) — the same system at a coarser grain
- [workflows.md](workflows.md) — provisioning and reclamation lifecycles
- [investigation-workflow.md](investigation-workflow.md) — the agent in depth
- [evidence-observation-semantics.md](../intelligence/evidence-observation-semantics.md) — why
  "not observed" is a first-class answer
