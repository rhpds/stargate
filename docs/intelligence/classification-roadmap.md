# Classification accuracy: the measured errors, and the plan

**Status:** proposal, partly implemented. C1 is live in production (PR #247,
bridged by #248). C3's inputs merged on 10 December (#254, #255, #257, #258)
but it still has no reason code. C2, C4, C5, C6 and C7 are plan. The
[10 December review](../reports/classification-roadmap-review-2026-12-10.html) records
what is code, what is deployed, and which numbers those merges move.
**Measured:** 9 December 2026, one read-only pull against production. Window is
the preceding 7 days (2–9 Dec) unless a line says 30 days.
**Companion documents:** [Top failures, 8 Dec](../reports/top-failures-2026-12-08.md)
answers *what breaks*. This document answers *why the label we attach to it is
sometimes wrong* — and, for E7, *what that label authorizes*. [Taxonomy registry
gap](taxonomy-registry-gap.md) covers the
structural half (classes that exist but are not published); this one covers the
behavioural half (classes that are published but describe the wrong thing).

---

## TL;DR

Six defects in what a class *means*, and one in what a class *does* — all
measurable, none requiring new access:

| # | Error | Measured size (7 days) | Where it lives |
|---|---|---|---|
| E1 | Teardown counted as failure | 1,251 of 3,537 failing labs (35%) fail **only** after their last pass | evaluation admission + `rubric_evaluator` |
| E2 | Reachable-but-unhealthy labelled "not reachable" | 5,080 `showroom_not_reachable` fails, **100% HTTP 503** | `cli/worker._check_showroom_health`, showroom rubric entry gate |
| E3 | One probe, one verdict | 746 of 1,066 affected Showroom labs failed exactly once; 281 of those passed ≥5 times | `_check_showroom_health` (single request, 5 s, no retry) |
| E4 | Unclassified residue | 45% of AAP provisioning failures (6,807 of 15,137, 30 days) | `engine/aap_ingestion`, AAP pattern catalog |
| E5 | Cause and symptom in different key spaces | 0 of 15,137 AAP failures keyed to a namespace; 0 of 3,341 model-health failures | `aap_ingestion`, model health collection |
| E6 | Invisible "unobserved" | 34,565 indeterminate evaluations (93% one stage: `nested-cluster-api-ready`) | collector coverage, no reason taxonomy |
| E7 | The label selects the action | 148 catalog actions / 155 `failure_class ==` bindings; **0 actions ever executed against a lab**, 0 of 35,804 fail→pass resolutions attributed to StarGate | `remediations/catalog.yaml`, `api/action_executor.py` |

Two of these (E1, E2) account for most of the misleading ranking that every
dashboard inherits. E5 is why "root cause" cannot currently be joined to the lab
it broke. E7 is why the ranking also decides what the system is allowed to do to
a live demo — and why that decision has never been exercised.

> **Status of the first fix.** E1 shipped its mechanism inert (PR #247: 0 of
> 4,785 absences reclassified) because reclamation evidence is keyed by lab
> template and evaluations by namespace. The bridge landed separately (PR #248):
> the AnarchySubject carries both identifiers, and persisting that pair makes
> **8,800 of 24,638 reclaims (36%)** joinable, forward-only. The rest are RHPDS
> `agd-v2.*` catalog-keyed reclaims that need AAP payload access. The 1,251-labs
> figure is the size of the population, not a result. See §C1.
>
> *Measured again 2026-12-10 ~03:45 UTC, after the bridge had been running for
> six hours:* placements cover **682 of 2,291** namespaces evaluated (30%), and
> those placements reach **9,302 of 41,785** resolution records (22%). The
> numerator is bounded by placement coverage; the denominator grows ~1,000 rows
> a day, so this ratio falls while the absolute coverage holds. C1 reclassified
> 165 evaluations across 53 namespaces in that window, all `pass`, all resolved
> through a placement row, and none of the absences in the last 30 minutes were
> C1-eligible-but-missed. Treat 36% as "a third, at the time of measurement",
> not a fixed rate.

There is also no ground truth: **0 human corrections across 4.64M evaluations in
90 days**. Any accuracy claim in this document is an internal-consistency
argument (ordering, message content), not a labelled comparison. Fixing that is
part of the plan (C6), not a footnote.

---

## 1. How a class is decided today

```
collect (10 oc get per namespace, 1 HTTPS probe for Showroom)
  -> evidence dict            collectors/openshift/evidence_normalizer.py
  -> rubric evaluation        engine/rubric_evaluator.py
       entry criterion fails -> ENTRY_FAILURE_MAP[criterion]   (class = the criterion)
       exit criterion fails  -> rubric.failure_classes[].when  (class = the condition)
  -> sub_class                engine/sub_classifier.py
  -> investigation            engine/investigation_agent.py
  -> action lookup            remediations/catalog.yaml   (allowed_when: failure_class == X)
        -> gates              api/action_executor.py      (lab mode, dry run, risk, rate, confidence)
        -> execution          engine/oc_executor.py / sandbox-api / anarchy
        -> verification       resolution_records, remediations.verification_eval_id
```

Four properties of this chain matter for accuracy:

1. **A class is often just the criterion's name.** `namespace_missing` is a
   literal mapping from `namespace_exists == false`
   (`ENTRY_FAILURE_MAP`, `rubric_evaluator.py:184`). It records what was
   observed, not why. That is a defensible design, but it means any rubric that
   is asked at the wrong time publishes a confident-sounding cause.
2. **Entry criteria short-circuit exit criteria.** If an entry criterion fails,
   the evaluator returns before the rubric's own `failure_classes` are
   considered (`rubric_evaluator.py:66-84`). This is where E2 comes from.
3. **There are two independent classifiers.** Rubric classes (structural) and
   regex catalogs (AAP2, Alertmanager, k8s events, loaded by
   `engine/failure_class_loader.py`). They share a namespace of names but not a
   definition, a test, or a labelling standard. The registry plan in
   `taxonomy-registry-gap.md` addresses the naming half; it does not address
   whether the label is true.
4. **The class is also the routing key for action.** The remediation catalog
   selects an action with a string condition — `allowed_when: failure_class ==
   X`, 155 bindings over 148 actions. A class is therefore not only a vocabulary
   item; it is an authorization. Changing what a class means changes which
   actions become eligible, and in 8 cases that means `auto_execute`. That is E7.

---

## 2. The measured errors

### E1 — Teardown counted as failure

**Finding.** Of 3,537 labs that failed at least once in the window, **1,251
(35%) have every failure after their last passing evaluation** — the lab was
healthy, then gone, and StarGate kept evaluating the empty namespace. A further
229 never passed at all (some are real, some are pre-provision).

| Class | Labs | Fails | Labs failing only after last pass | Fails from those labs |
|---|---|---|---|---|
| `namespace_missing` | 1,561 | 4,756 | 1,515 (97%) | 4,607 (97%) |
| `service_missing` | 886 | 990 | 864 (98%) | 952 (96%) |
| `datavolume_not_ready` | 1,417 | 2,517 | 1,301 (92%) | 1,479 (59%) |
| `vmi_not_running` | 567 | 3,079 | 245 (43%) | 251 (8%) |
| `showroom_not_reachable` | 1,055 | 5,070 | 83 (8%) | 87 (2%) |
| `service_has_no_endpoints` | 922 | 4,606 | 38 (4%) | 42 (1%) |

Three stages ask a missing-namespace lab the same question —
`namespace-ready`, `storage-clone-ready`, `deployment-ready` — so one reclaimed
lab produces up to three `namespace_missing` rows per scan. That is why the
class that describes a *finished* lab is the largest class by occurrences.

**Why it is an error.** No lifecycle state is consulted at evaluation time. The
tier-3 batch is taken from a namespace snapshot
(`cli/worker.py::_tier3_namespaces`); a namespace deleted between snapshot and
`oc get namespace` observes `namespace_exists: false` and the rubric reports
`fail`. Nothing checks `deletionTimestamp`, and the only lifecycle evidence
(`query_lifecycle_outcomes`, provision/reclamation episodes) is available to
*investigations*, not to the evaluator.

**Decided (D1, 2026-12-09): a teardown-marked lab evaluates `pass` with a
lifecycle tag.** Not a new `outcome` value and not `indeterminate`. `outcome`
gains no fourth state — every consumer, the frontend and every historical query
keep working — and the lab stops being counted as failing, which is the whole
point: a reclaimed lab is not a broken lab. The tag is what keeps the pass
honest, and it is load-bearing rather than decorative: any claim of the form
"readiness improved" must exclude `lifecycle_state IS NOT NULL`, or it will
count 24,480 reclaims in 90 days as recoveries.

Mechanically the tag is a new nullable `evaluations.lifecycle_state`
(`reclaimed`, `provision_settled_failed`, `unknown`), not a value in
`sub_class` — `sub_class` is a facet of `failure_class`, and a row with
`outcome='pass'` and `failure_class IS NULL` carrying a sub-class would make the
next reader guess which axis they were looking at. One Alembic migration; no
index, because `ADD COLUMN` on the 8.0M-row table must stay metadata-only and
nothing filters on the tag in a hot path yet.

The evidence is read from `resolution_records`, not from the `gap-` episodes
this document originally proposed: the post-implementation check (below) showed
the `gap-` episode and the reclamation record are written in the same cycle, and
only the reclamation row carries "this was an explicit, successful teardown".
`query_lifecycle_outcomes` remains an investigation-side reader of the episodes;
the evaluator consults `reclamation_state_for()`.

**Ordering is a signature, not proof.** A lab can also stop passing because the
demo ended normally. The 18-minute median gap between last pass and first
post-pass fail (measured in the 8 Dec document) is what makes teardown the
likely reading. The plan treats it as one, not as certainty.

**Independent corroboration.** `resolution_records` — a different subsystem,
written for a different purpose — attributes 35,804 fail→pass transitions in 90
days: `reclaimed` 24,480 (68%), `namespace_recycled` 7,260 (20%),
`self_resolved` 4,048 (11%), `incident_acknowledged` 16. Most recovery in the
system is, by its own accounting, the lab being reclaimed: the same event the
evaluator scores as a failure.

### E2 — Reachable-but-unhealthy labelled "not reachable"

**Finding.** Every single `showroom_not_reachable` failure in the window is an
HTTP 503: **5,080 of 5,080**. The message already carries the observation, e.g.

```
https://showroom-wjxcr.apps.ocpv09.rhdp.net, HTTP 503, 1 ready endpoint
```

So the route resolved, TLS terminated and an upstream answered — the page is
unhealthy, not unreachable.

**Why it is an error.** `_check_showroom_health` sets
`route_reachable = (resp.status == 200)`. Any non-200 makes the rubric's *entry*
criterion `showroom_route_reachable` false, which returns
`showroom_not_reachable` before the rubric's own classes are considered. The
rubric already has the correct class — `showroom_not_ready` is defined as
`showroom_pod_running == true and readyz_returns_200 == false` — and it is
unreachable by construction for this observation.

The class has not been emitted since **19 November 2026 04:20 UTC** (29,903
records between 10 Sep and 19 Nov, zero after). That date is consistent with the
entry-gate change recorded in `rubric_evaluator.py:66-72`; it is not proof, but
the two facts agree and the code path explains both.

**Consequences.** The top-ranked lab failure class is misnamed; the remediation
catalog keys on the wrong class (`inspect_showroom_not_reachable` is offered for
an upstream 503); and any stakeholder reading "955 labs could not be reached"
is being told something the evidence contradicts.

**Not the same as**: a 502/504/timeout/TLS failure, which *is* a reachability
problem. The fix has to preserve those as a distinct class, not relabel
everything.

### E3 — One probe, one verdict

**Finding.** Showroom health is one HTTPS GET with a 5-second timeout, no
retry, no dwell (`_check_showroom_health`). In the window:

| Observation pattern | Labs | Fails |
|---|---|---|
| Exactly one fail, ≥5 passes | 281 | 281 |
| Exactly one fail, 1–4 passes | 399 | 399 |
| Exactly one fail, never passed | 66 | 66 |
| 2–5 fails | 270 | 708 |
| 6–20 fails | 12 | 91 |
| >20 fails | 38 | 3,538 |

Two thirds of the *occurrences* come from 38 chronic labs (3,538 of 5,080). But
two thirds of the *labs* failed once — and 281 of those were observed passing at
least five times in the same week. Those are single-sample verdicts promoted to
class-level findings.

**Why it is an error.** A rubric is a decision procedure; a one-shot probe makes
it a coin flip for transient conditions. The same shape appears in
`service_has_no_endpoints` (36 labs generate 3,289 of 4,615 fails, 71%) and
`pods_not_ready` (24 labs generate 1,391 of 1,675, 83%).

**Important asymmetry.** For `datavolume_not_ready`, 1,226 of 1,417 labs failed
exactly once and those are mostly honest: a DataVolume that has not finished
cloning is a real, observable state, and scanning cadence (not probe flakiness)
explains the single sample. A blanket "require 2 consecutive fails" rule would
throw away real detection. The rule has to apply to *probe-derived* criteria,
not rubric arithmetic.

### E4 — Unclassified residue

**Finding.** 45% of AAP provisioning failures over 30 days carry
`failure_class = 'unclassified'`: 6,807 of 15,137, across 160 labs. The
distribution of what we stored:

| Stored message | Occurrences | Labs |
|---|---|---|
| `Unknown error` | 3,487 | 131 |
| `One or more items failed` | 909 | 43 |
| `Task failed: Module failed: 'installation_disk_path'` | 519 | 1 |
| `The command exited with a non-zero return code.` | 184 | 14 |
| `Could not create API client: Invalid kube-config file...` | 176 | 6 |
| `Request failed:` | 142 | 2 |

**Why it is an error — and why more regexes will not fix it.** The first two
rows (4,396 of 6,807, 65%) are AAP *summary* envelopes. The failing task, module
and stderr that would identify the cause were never ingested. Adding patterns
for "Unknown error" would be inventing a class from the absence of evidence.
The fix is ingestion depth, and the plan treats it that way.

This matters more than its rank suggests: AAP failures are the *provisioning*
root cause. Today the most actionable class in the system is silent for half its
volume.

### E5 — Cause and symptom live in different key spaces

**Finding.** `EvaluationRecord.lab_code` is supposed to be the namespace
identity. It is not, for the two sources that carry root cause:

- **AAP provisioning:** 0 of 15,137 evaluations (30 days) have a
  `sandbox-*` key. All 180 distinct keys are job titles
  (`"RHPDS agd-v2.ai501-genaiops-aws"`, `LB1048`, …).
- **Model health:** 0 of 3,341 evaluations have a sandbox key; the "labs" are
  model names (`Docling`, `gpt-oss-120b`, `claude-sonnet-4-5`), mostly on
  `primary` and `racmaas`.
- The join key exists but is incomplete: `source_events` for AAP holds a
  `guid` (AnarchySubject) on 56,884 of 140,483 rows (40%), plus
  `catalog_item` (297 distinct) and `cluster`.

**Why it is an error.** "`pods_not_ready` is the symptom; the AAP task is the
cause" is the central claim of the investigation workflow, and it is currently
unjoinable by key. The investigation agent bridges it with prose reasoning; the
data does not support an aggregate join. Secondarily, model-endpoint health
masquerades as lab failure in every query that groups by `lab_code`.

This does not change the 8 Dec top five (those classes have ≤17 such keys), but
it distorts per-cluster totals (`racmaas`: 1,176 fails from 5 "labs") and it
makes `unclassified` count 97 "labs" that are not labs.

### E6 — Invisible "unobserved"

**Finding.** 34,565 evaluations were `indeterminate` in the window — more than
the 32,036 failures. Their distribution is almost entirely one stage:

| Stage | Indeterminate | Labs |
|---|---|---|
| `nested-cluster-api-ready` | 32,117 (93%) | 2,076 |
| `showroom-healthy` | 1,276 | 1,097 |
| `deployment-ready` | 1,170 | 967 |
| `route-ready` | 10 | 5 |

**Why it is an error.** Not because indeterminate is wrong — the tri-state
contract is right, and flipping these to PASS would be worse. Because it is
*invisible*: no class, no reason code, no ranking, no alert. The reason is
already stored in `criteria_results` (`nested_api_ready: passed: null`), so a
reason taxonomy is derivable without a schema change. 2,076 labs a week whose
nested cluster API could not be observed is a coverage finding nobody reads.

The one deliberate case is `showroom-healthy` with no route containing
"showroom" (1,097 labs) — that is correct behaviour and should be tagged as
such, not silently mixed with collector failures.

### E7 — The label selects the action

This one is not about a class being wrong. It is about a class being an
authorization.

`remediations/catalog.yaml` holds 148 actions with 155 `failure_class ==`
bindings; 8 are `auto_execute`. Three couplings from the errors above:

| Class | Bound actions | Why the binding is wrong |
|---|---|---|
| `namespace_missing` (1,561 labs/week — and 97% of them are teardown per E1) | `create_namespace` (`oc new-project`, low/recommend_only), `recreate_missing_namespace` (`sandbox-api:replace`, medium/manual), `reclaim_sandbox_placement` (`sandbox-api:delete`, medium/manual) | Absence does not distinguish teardown from a provision that has not finished from a real failure. All three actions are lifecycle mutations keyed on a symptom with three meanings |
| `showroom_not_reachable` (E2: 100% HTTP 503) | `inspect_showroom_not_reachable` — declared **risk: high**, sole command `oc get events` (read-only) | The risk label describes the confusion, not the blast radius. A read-only inspection that outranks a `rollout restart` in declared risk is a taxonomy bug with a policy consequence |
| `showroom_not_ready` (the class E2 wants to move 5,080 labels into) | `restart_showroom` — **`auto_execute`, risk: low**, `oc rollout restart deployment/showroom` | C2 silently converts 5,080 wrong labels into 5,080 newly auto-eligible restart targets. Only the per-lab mode gate (default `recommend_only`) stands between the fix and a live demo restart — configuration, not classification |

So the correctness fixes and the safety property are the same edits, in this
order:

- **C1 must land with** the re-keying of the three `namespace_missing` actions.
  Reclaiming a lab is a lifecycle decision, not a response to a missing
  namespace.
- **C2 must land with** E3's retry. A single 503 that triggers one restart of a
  working demo is precisely the failure mode E3 measures (281 labs failed once
  and passed ≥5 times).
- **The risk label must be re-derived** from the command set, once, for all 148
  entries.

And the execution posture, measured rather than assumed:

| Signal | Measured (single pull, 9 Dec) |
|---|---|
| `remediations` rows (executed action → verification; investigation-sourced only) | **0**, ever |
| `audit_log` | 21,701 `proposed`, **39 `executed`** — all 39 on `stargate-test`, all `proof_*` / `cleanup_stuck`, last on **2026-07-30** |
| `resolution_records`, 90 days | 35,804 fail→pass transitions; **0 `stargate_remediated`**. Causes: `reclaimed` 24,480, `namespace_recycled` 7,260, `self_resolved` 4,048, `incident_acknowledged` 16 |
| `pending_actions` | 22,763 total: 11,099 `auto_resolved`, **10,610 `dismissed`**, 1,033 `pending` (oldest 2026-07-30), 21 `approved` |
| `lab_remediation_config` | 3 labs, all `low_risk_auto`: `deepfield`, `intel-rh-demo`, `deepfield-e2e`. **No sandbox lab** |
| Defaults | `STARGATE_EXECUTION_TARGET=mock`, `STARGATE_DRY_RUN=false`, no executor kubeconfig |

The honest reading is not "remediation is untuned". It is: **no action has ever
been executed against a customer lab, and nothing in the system would have
noticed if it had been wrong** — there are no rows to be right or wrong about.
The 39 executions are the proof harness against `stargate-test`; they prove the
write path works, and they stop there. The 10,610 dismissed approvals are the
strongest human signal in this document: recommendations were surfaced, and
declined or ignored, ten thousand times.

This belongs in *this* document rather than a remediation strategy document
because the coupling is a single string. Every phase above rewrites either a
class or the population a class selects. A roadmap that changes the class
without changing the binding ships a safety change as a correctness change.

### Constraints, not defects

- **Warn is separate and must stay separate.** `guest_agent_not_connected`
  produced 70,677 warns across 4,502 labs. It is `required: false` and can never
  fail a lab. Any proposal that starts counting warns as failures would invert
  the ranking.
- **Composite class strings are fixed.** `failure_class LIKE '%,%'` matches
  **0** rows in the window (it was 127 events at the 23 Nov review). Split-on-
  comma stays in the measurement script as a guard; no roadmap work needed.
- **No ground truth.** `human_corrected_class` / `human_confirmed` are 0 across
  4.64M evaluations in 90 days, and 3,074 investigations are unreviewed. Until a
  labelling loop exists, "accuracy" here means internal consistency.

---

## 3. Priority

Ordered by (labs unblocked × confidence in the fix) ÷ cost. Nothing here needs
cluster access beyond what the scanner already has, except the C7 pilot, which
needs the executor kubeconfig.

| Order | Item | Why first | Effort | Risk |
|---|---|---|---|---|
| C1 | Lifecycle (E1) | 35% of failing labs are not failures; fixes the ranking every dashboard inherits | 2–3 days, forward-only (no backfill) | D1 decided; the placement bridge makes 36% of reclaims joinable, RHPDS `agd-v2.*` still are not (§C1); residual risk is the pass rate rising and being read as a recovery |
| C2 | Showroom semantics + probe confidence (E2, E3) | The #1 class is wrong 100% of the time; the fix is a rubric reorder and a retry | 1–2 days | Class rename ripples into remediation catalog and dashboards |
| C3 | Indeterminate reasons + nested collector (E6) | Largest invisible population; the reason is already in the row | 1–2 days | Low |
| C4 | AAP ingestion depth (E4) | Half of provisioning root cause is unclassifiable as stored | 2–4 days, needs AAP payload access | Medium — touches a source we do not own |
| C5 | Identity join (E5) | Root cause cannot be joined to the lab it broke | 3–5 days | Medium — guid coverage is 40% |
| C6 | Labelling loop | Without it, C1–C5 are unverifiable | 2 days + ongoing sample | Low |
| C7 | Remediation contract (E7) | The class routes the action; C1 and C2 change which actions are eligible | 2–3 days + a 2-week pilot | Medium–high — first execution path on a customer lab |

E1 and E2 are independent and can ship in parallel. C6 should start early even
though it ships last, because it needs calendar time to accumulate labels.

C7 is last in number and not last in time. Three of its parts are preconditions:
the `namespace_missing` re-keying ships **with** C1, the retry ships **with** C2,
and the dry-run default plus the risk-label audit ship **before either**. The
pilot is the only part that can wait.

No effectiveness claim about remediation appears in this document, because there
is nothing to claim from: 0 executed actions against a lab and 0 of 35,804
fail→pass resolutions attributed to StarGate (E7). The pilot's purpose is to
produce the first verified row, not to move a number.

---

## 4. The plan

Each phase has a gate: a test that fails today and passes when the change is
right. No phase is allowed to make a number improve by changing a threshold.

### C1 — Teardown is lifecycle, not failure

**Decided (D1).** A lab whose namespace no longer exists *and* whose
reclamation/provision-complete episode says the lifecycle ended evaluates
**`pass` with `lifecycle_state` set** — not a fourth outcome, not
`indeterminate`. A lab that never existed and has no lifecycle record stays
`indeterminate` (not fail).

Steps:

1. **Evaluation admission.** Before evaluating a batch, drop namespaces that
   carry `deletionTimestamp`, and re-check existence at evaluation time rather
   than trusting the snapshot. (`cli/worker.py::_tier3_namespaces`,
   `_collect_namespace`.)
2. **Classification.** In the evaluator, when the only observed fact is
   `namespace_exists == false`, look for a `gap-` episode in `evaluations`
   for that `lab_code`. Ended → `outcome='pass'` with
   `lifecycle_state='reclaimed'` (or `'provision_settled_failed'` when the
   episode says provisioning failed rather than completed); no episode →
   `indeterminate` with reason `namespace_absent_no_lifecycle_record`.
3. **Guard against stage multiplicity.** One missing namespace must produce one
   tagged record, not three failures. `storage-clone-ready` and
   `deployment-ready` must not re-answer a question already settled at
   `namespace-ready`.
4. **Backfill**, with an undo table, same pattern as
   `evaluations_kc_rename_undo_20261209`: rewrite rows matching the ordering
   signature (all fails after last pass, lifecycle episode present) and keep the
   original values in `<table>_undo_<date>`. Backfill only rows with a lifecycle
   record — never the ordering signature alone.

**Gate.** A fixture where a namespace disappears after a pass and a
reclamation episode exists must persist `outcome='pass'` with
`lifecycle_state='reclaimed'`, not `fail`; the same fixture without the episode
must persist `fail` (see the deviation below — not `indeterminate`). A
reclaimed lab produces one tagged *decision*; the row count per absence is
bounded by the number of stages that gate on `namespace_exists`.

**As implemented (2026-12-09, PR #247) — and why it did not fire.** What
landed differs from the steps above in three deliberate ways: the evidence
consulted is a `resolution_records` row (`reclaimed` + `lifecycle_complete`,
written by an AAP destroy job that reported success), not a `gap-` evaluation
episode; a lab with no lifecycle record stays `fail`, not `indeterminate`
(turning real absence signal into invisibility would hide 229 labs that never
passed); and there is no backfill (D4 is open, so the change is forward-only).
Stage multiplicity is handled at the lab level, so one absence can still be
reclassified on all four stages that observe it, not the single row step 3 asks
for.

The measurement taken read-only against production the same day was blunt:
**4,785 `namespace_missing` fail rows across 1,573 labs in seven days, and 0
would reclassify.** The join is on `lab_code`, and the two sides disagreed about
what that identifier means:

| Source | `lab_code` is | Example |
|---|---|---|
| `evaluations` (the side judged) | namespace | `sandbox-8mpgx-ocp4-cluster` |
| `resolution_records` reclaims | lab template | `LB1048`, `ZT-RHEL-BU-LAB-DEVELOPER-CNV` |

Zero of 24,527 reclamation rows are namespace-shaped and `lab_mappings` carries
no template→namespace edge, so C1 shipped as a correct label that never fired.
The prerequisite named here was "reclamation evidence must carry the
namespace".

**The bridge (2026-12-09, PR #248) — the prerequisite, without AAP access.**
The namespace and the lab code *do* appear together in one place: the
AnarchySubject. `job_vars.sandbox_openshift_namespace` holds
`sandbox-274sv-ocp4-cluster` and `metadata.name` holds
`rh1-2027.lb1284-intro-ao-cnv.event-274sv-1` — the same `LB1284` the reclaim
records use. Measured on the control plane the worker reads (`ocp-us-east-1`):
451 subjects carried both, covering 13 lab codes. Those codes account for
**8,800 of 24,638 reclamation rows (36%)**, so a third of reclamation evidence
becomes joinable without waiting for D5. (The 24,638 is a later pull than the
24,527 above; `resolution_records` grows as destroy jobs run, and the share is
unchanged at this rounding.)

The subject is deleted at teardown, so the pair cannot be looked up later — 2 of
1,581 currently absent labs appear in the live subject list. It has to be
recorded continuously, which is what `lab_placements` is for:

| Piece | Role |
|---|---|
| `lab_placements` (`namespace` PK, `lab_code`, `first_seen_at`, `last_seen_at`) | the observed pair, persisted |
| `collectors/babylon/collect_placement_identity.py` | reads AnarchySubjects each cycle; longest-match code extraction (a ZT name contains both `zt-rhelbu` and `zt-rhel-bu-lab-developer-cnv`, and only the latter is a reclaim key) |
| `db.repository.upsert_lab_placements` | insert / refresh `last_seen_at` / rebind on namespace reuse (resets `first_seen_at`) |
| `db.repository.reclamation_state_for` | when no reclaim is keyed by the namespace, resolve it through the placement; reject a reclaim older than `first_seen_at`, because that reclaimed the previous tenant |

Two honest limits survive the bridge. **`RHPDS agd-v2.*` reclaims (13,875 rows,
56% of the table) are still unmappable** — those records are keyed by catalog
name, which appears on no subject namespace, so only D5-class AAP payload access
can join them. And **the bridge is forward-only**: it explains absences whose
placement was recorded while the lab was alive, not the historical ones in the
4,785-row dry run (D4 is still open, and had nothing to rewrite before this
table existed).

The 1,251-labs figure therefore remains an upper bound, but a reachable one: the
ceiling on what the evidence path can join is the share of reclaims whose code
the control plane exposes. Coverage is a property of the placement table, so
"how much of C1 is live" is now measurable as `lab_placements` rows against
reclaims, not asserted.

**Metric.** Once the bridge has run for a week, failing labs/week should fall by
up to the joinable share of ~1,251 minus any true post-pass failures, and
`namespace_missing` stops being a fail class for reclaimed labs (it becomes a
lifecycle observation). Target: 0 fail rows attributable to a reclaimed lab
whose code the placement table can reach, and 100% of reclaimed rows carrying
the tag. Deliberately not a target: the raw pass rate, which that change would
raise — that is why the tag exists. Report coverage alongside the number, or the
residual will be misread as a regression.

**Rollback.** Undo table + a feature flag (`STARGATE_LIFECYCLE_CLASSIFICATION`),
so the write path can revert without a deploy.

**Coupling (E7).** `namespace_missing` is the routing key for three
lifecycle-mutating actions (`create_namespace`, `recreate_missing_namespace`,
`reclaim_sandbox_placement`). C1 must land with the re-keying, not before it:
after C1, whatever still evaluates `namespace_missing` is the *ambiguous*
residual — possibly mid-provision — and must not be able to authorize
`sandbox-api:delete`. Lifecycle actions key on a settled failed provision, which
is a different assertion from absence.

### C2 — Say what was observed (Showroom)

Steps:

1. **Distinguish transport from application.** Probe result becomes
   `route_reachable` (DNS + TLS + any HTTP response) plus `http_status`. Only
   transport failure is `showroom_not_reachable`. HTTP 4xx/5xx becomes
   `showroom_not_ready` (the class already defined) or `showroom_http_error`
   if 4xx needs to be distinct from upstream-unavailable.
2. **Reorder the rubric** so a non-200 response reaches the exit criteria
   instead of short-circuiting at the entry gate. Keep the entry criterion as a
   *transport* gate only.
3. **Probe confidence.** Two attempts 2 s apart before a fail is published;
   record `attempts` and `first_status` in evidence. Do not add a dwell timer to
   `datavolume`-style arithmetic criteria (see E3 asymmetry).
4. **Migrate the consumers** of the old name: `remediations/catalog.yaml`,
   `api/constants.py`, dashboards, known-issue patterns.

**Gate.** A 503 with ≥1 ready endpoint evaluates `showroom_not_ready`, never
`showroom_not_reachable`. A timeout/DNS failure still evaluates
`showroom_not_reachable`. A single failed probe that passes on retry produces
warn-with-evidence or pass, not fail. Tests use recorded fixtures from the
current 503 population.

**Metric.** 100% of `showroom_not_reachable` rows carry a transport-level error;
`showroom_not_ready` becomes the populated class; single-fail labs drop.

**Coupling (E7).** `showroom_not_ready` is bound to `auto_execute
restart_showroom`. Shipping the reclassification without the retry turns a
labelling fix into a restart licence: a single flaky 503 on a working demo
becomes an eligible auto-restart. Step 3 is therefore a precondition of step 1,
not a companion. The gate must fail if a single failed attempt can produce
`showroom_not_ready`.

### C3 — Give "unobserved" a reason

1. Derive a reason code from `criteria_results` at write time:
   `collector_unavailable`, `criterion_not_applicable` (e.g. no showroom route),
   `insufficient_evidence`. No schema change — the null criterion is already
   stored.
2. Surface it: one query, one counter (`indeterminate_by_reason`), and a
   threshold alert when `collector_unavailable` exceeds a baseline.
3. Close the biggest coverage hole separately: `nested-cluster-api-ready` is
   93% of indeterminate. Decide whether nested clusters without a control-plane
   Service should be `not_applicable` (like the troshka showroom case) rather
   than unobserved.

**Gate.** Every indeterminate row has a reason code; the no-showroom-route case
is `not_applicable`, not `collector_unavailable`; the `nested` reason split
matches a hand-audit of 20 namespaces.

**Metric.** 100% of indeterminate rows carry a reason; `nested-cluster-api-ready`
indeterminate drops to the population that genuinely lacks a control plane.

### C4 — Ingest enough to classify (AAP)

1. Capture the failing task, module and stderr/`result` payload from the AAP
   event, not only the job-level summary. The summary is why 65% of
   unclassified rows say "Unknown error".
2. Then classify from the task+module+message triple. Only after (1) does
   adding patterns make sense.
3. Keep `unclassified` as a metric with a threshold, not a class (same
   recommendation as the taxonomy plan).

**Gate.** A recorded replay of the 100 largest unclassified groups must classify
≥80% from captured payload; the pattern additions are justified by that replay,
not by guesswork.

**Metric.** AAP unclassified share < 10% (from 45%), with the residual dominated
by genuinely empty payloads rather than summary envelopes.

### C5 — One identity for a lab

1. Resolve AAP and model-health records to a namespace key. For AAP the join key
   is the AnarchySubject `guid` (present on 40% of `source_events`) plus
   `catalog_item`/`cluster` as a fallback; the Babylon collector already holds
   the guid→subject mapping.
2. Where a guid cannot be resolved, write `lab_code = NULL` with a
   `identity_unresolved` reason rather than a job title. A non-namespace value
   in `lab_code` is worse than a null: it ranks as a lab.
3. Decide whether model-endpoint health is a separate domain (see D3). It has
   its own rubric (`rubrics/platform/model-endpoint-ready.yaml`) and its own
   consumers; it should not be in lab rankings either way.

**Gate.** No `lab_code` in an evaluation violates `is_lab_namespace` unless the
row is explicitly marked as a non-lab domain; AAP rows with a resolvable guid
join to exactly one namespace; a query joining symptom to cause returns rows.

**Metric.** AAP→lab join coverage ≥ 70% (guid coverage is the ceiling); 0 model
rows in lab rankings.

### C6 — A labelling loop, so "accuracy" means something

1. Sample 200 investigations/failures per week, stratified by class and by
   "single-fail vs chronic".
2. Reviewer records verdict + corrected class using the existing
   `human_confirmed` / `human_corrected_class` fields (already in the model,
   never used).
3. Publish per-class precision from that sample; treat it as the accuracy
   metric for C1–C5, and as the seed corpus for any future supervised
   approach.

**Gate.** The loop runs for four consecutive weeks; a per-class precision
number exists for the top five classes; the sample is reproducible from a seed.

**Metric.** ≥150 reviewed rows/week; precision baseline published for each top
class (no target in the first month — the first month sets the baseline).

### C7 — The label selects the action

Not a feature: a contract, in the sense that each item is a property the system
must have before any execution is allowed at all.

1. **Two-key action.** An action needs a class *and* an evidence assertion. A
   missing namespace may not authorize `oc new-project`; require
   `provision_settled_failed == true` from the lifecycle store (C1). The class
   is the routing key; the evidence is the authorization. This is the general
   form of the C1 coupling, and it should be expressed as one catalog field
   (`requires_evidence:`), not as prose in three entries.
2. **Risk from commands, not from class.** Derive `risk` from the command set:
   read verbs → low; workload restart/delete → medium; namespace, PVC or
   placement mutation → high. Then re-audit all 148 entries against that rule.
   `inspect_showroom_not_reachable` (`oc get events`, declared high) and
   `restart_showroom` (`oc rollout restart`, declared low) are both wrong in
   opposite directions; they are unlikely to be the only two.
3. **Dry run is the default.** `STARGATE_DRY_RUN` currently defaults to `false`
   while `execution_target` defaults to `mock`. Make dry-run the default and
   require an explicit env flip **and** a per-lab `low_risk_auto` row. Two
   independent keys, neither of which is a class name.
4. **One pilot, one lab, one verified outcome.** Pick one reversible pair
   (`showroom_not_ready` → `restart_showroom` is reversible;
   `service_has_no_endpoints` → inspect is read-only), enable it for a single lab
   in `low_risk_auto` for two weeks. Success is not "it ran": it is a
   `remediations` row with `verification_eval_id` set and a
   `resolution_records.resolution_type = 'stargate_remediated'` pointing at the
   same action. That would be the first such row the system has ever had.
5. **Effectiveness is computed, never asserted.** Once (4) exists, per-class TTR
   and the resolution-type split become publishable. Before (4), every sentence
   about remediation effectiveness — in this document, in dashboards, in
   proposals — is a description of a catalog.

**Gate.** A test asserting no `auto_execute` entry has a destructive command
outside its declared risk class; a test asserting no lifecycle-mutating entry is
bound to an ambiguity class (`namespace_missing`, `showroom_not_reachable`); a
test asserting `STARGATE_DRY_RUN` defaults to true; and a query asserting
`stargate_remediated` appears only for a lab with a matching executed audit row.

**Metric.** 0 catalog entries whose declared risk understates their commands;
0 lifecycle-mutating actions on an ambiguity class; ≥1 sandbox lab with an
executed, verified, attributed action. That last number is 0 today, and the
phase is successful when it is 1 — honestly — not when it is large.

**Decision required (D6) before the pilot.** Whether remediation execution is in
scope at all this quarter. "No" is a valid answer and it still requires items
1–3, because C1 and C2 change what the catalog would be allowed to do.

---

## 5. Decisions

D1 is decided (2026-12-09) and implemented (PR #247), and its evidence path was
bridged the same day (PR #248). The rest are open; each row names the default
this document assumes until someone says otherwise. C1's effect is now bounded
by what the placement table can see: 36% of reclaims today, none of the RHPDS
catalog-keyed ones (§C1).

| # | Decision | Why it blocks | Proposed default |
|---|---|---|---|
| D1 | Teardown semantics: `lifecycle` outcome vs `indeterminate` vs lifecycle-tagged `pass` | Changes what a historical row means and what every dashboard counts | **Decided 2026-12-09: lifecycle-tagged `pass`** — `outcome='pass'` + `evaluations.lifecycle_state`, so no consumer learns a new outcome and every "readiness improved" claim filters the tag |
| D2 | Rename `showroom_not_reachable` → split `showroom_not_reachable` (transport) / `showroom_not_ready` (HTTP) | Affects remediation catalog, known issues, dashboards, agents | Split, keep the old name for transport only |
| D3 | Is model-endpoint health a lab failure domain? | Decides whether C5 excludes it or gives it its own key space | Separate domain, excluded from lab ranking |
| D4 | Backfill E1 history, or classify only forward? | Backfill changes published numbers; forward-only leaves two definitions in one table | **Shipped forward-only in PR #247**; backfill with an undo table is still open, and note that backfilling cannot help until the evidence carries a namespace, because there are 0 matches to rewrite |
| D5 | AAP payload access for C4 | We cannot capture task/stderr without it | Request read access to job event payloads |
| D6 | Is remediation execution in scope this quarter (recommend-only vs one verified pilot)? | C2 makes 5,080 labels newly eligible for `auto_execute restart_showroom`; without a decision the catalog decides | Items 1–3 of C7 regardless; pilot on one lab only if "yes" |

---

## 6. What we will not do

- **No regex for "Unknown error".** A class invented from a missing payload is
  fiction. C4 captures the payload first.
- **No threshold tuning to move a number.** Every phase's metric is a
  correctness property (a 503 is not unreachable; a reclaimed lab is not
  failing), not a count.
- **No flipping unobserved to PASS.** The tri-state contract stands; C3 adds a
  reason, not an outcome.
- **No counting warn as fail.** `guest_agent_not_connected` stays warn.
- **No reclassification without an undo table.** A write-path label change (C1 as
  shipped: forward-only, flag-reversible) rewrites nothing, so it needs a flag,
  not an undo table. Any change that rewrites existing rows needs the undo table
  before it runs.
- **No new alerting on the old classes while C2 is in flight**, or the rename
  will page twice for one condition.
- **No action keyed on an ambiguity class.** `namespace_missing` and
  `showroom_not_reachable` each cover several incompatible situations. An action
  attached to them is a coin flip with a blast radius.
- **No remediation before the retry.** Reclassifying into an `auto_execute` class
  is the only change in this document that can restart a running demo. E3 ships
  first.
- **No effectiveness claim from the catalog.** 148 actions and 0 executed rows
  is a plan, not a track record.

---

## 7. How success is measured

Baseline is the 2–9 Dec window. "Fail-labs" means distinct labs with at least
one failing evaluation, except C1 where the target is zero rows by construction.

| Measure | Baseline | Target | Proven by |
|---|---|---|---|
| Labs failing only after last pass (E1) | 1,251 of 3,537 | 0 **with a lifecycle record**, among labs whose reclaim the placement table can reach (36% of reclaims today) | lifecycle query, per week + `lab_placements` coverage |
| `showroom_not_reachable` rows that are HTTP 503 (E2) | 100% | 0 | message/status join |
| Single-fail Showroom labs with ≥5 passes (E3) | 281 | ≤50 | per-lab observation counts |
| AAP unclassified share (E4) | 45% | <10% | 30-day stage query |
| AAP rows keyed to a namespace (E5) | 0% | ≥70% | identity query |
| Indeterminate rows with a reason (E6) | 0% | 100% | reason column/counter |
| Reviewed classifications (ground truth) | 0 | ≥150/week | `human_confirmed` |
| Executed actions against a sandbox lab (E7) | 0 (39 executions, all `stargate-test`, last 30 Jul) | ≥1 verified end-to-end | `audit_log` + `remediations` + `resolution_records` |
| Resolutions attributed to StarGate (E7) | 0 of 35,804 in 90 days | sourced from the pilot action | resolution query |
| Catalog entries whose risk understates their commands (E7) | ≥1 known (`inspect_showroom_not_reachable`) | 0 | catalog risk test |

No target is expressed as "fewer failures" until C6 exists; the first month of
C6 sets the precision baseline that would make such a claim meaningful.

---

## 8. Reproducing the measurements

All read-only. See [Read-only DB Access](../operating/read-only-db-access.md); the queries
below were run through `oc exec deploy/stargate-postgres -- psql`.

```sql
-- E1: per-class, labs whose failures all follow their last pass
WITH w AS (SELECT lab_code, outcome, failure_class, evaluated_at
           FROM evaluations WHERE evaluated_at > now() - interval '7 days'),
     p AS (SELECT lab_code, max(evaluated_at) lp FROM w WHERE outcome='pass' GROUP BY 1),
     f AS (SELECT lab_code, failure_class, count(*) n, min(evaluated_at) ff
           FROM w WHERE outcome='fail' AND failure_class IS NOT NULL GROUP BY 1,2)
SELECT failure_class, count(*) labs, sum(n) fails,
       count(*) FILTER (WHERE p.lab_code IS NOT NULL AND f.ff > p.lp) post_pass_labs
FROM f LEFT JOIN p USING (lab_code) GROUP BY 1 ORDER BY 2 DESC;

-- E2: what the "unreachable" class actually observed
SELECT count(*), count(*) FILTER (WHERE message LIKE '%HTTP 503%')
FROM evaluations
WHERE evaluated_at > now() - interval '7 days'
  AND failure_class='showroom_not_reachable';

-- E4: AAP classifier coverage
SELECT count(*) total,
       count(*) FILTER (WHERE failure_class='unclassified') unclassified
FROM evaluations
WHERE evaluated_at > now() - interval '30 days' AND stage_id='aap-provisioning';

-- E5: does the cause carry the lab's key?
SELECT count(*), count(*) FILTER (WHERE lab_code LIKE 'sandbox-%')
FROM evaluations
WHERE evaluated_at > now() - interval '30 days' AND stage_id='aap-provisioning';

-- E6: unobserved, by stage
SELECT stage_id, count(*), count(DISTINCT lab_code) FROM evaluations
WHERE evaluated_at > now() - interval '7 days' AND outcome='indeterminate'
GROUP BY 1 ORDER BY 2 DESC;

-- E7: has the action side ever run, and what did it fix?
SELECT status, count(*), min(created_at)::date, max(created_at)::date
FROM audit_log GROUP BY 1 ORDER BY 2 DESC;
SELECT count(*) AS executed_remediations FROM remediations;
SELECT resolution_type, count(*) FROM resolution_records
WHERE detected_at > now() - interval '90 days' GROUP BY 1 ORDER BY 2 DESC;
SELECT status, count(*), min(proposed_at)::date FROM pending_actions GROUP BY 1;
SELECT lab_code, execution_mode FROM lab_remediation_config;
```

Counts move as ingestion continues; the numbers here are one pull on 9 December.

---

## 9. Limits

- **No labels.** Every "error" above is an internal-consistency argument. E1 is
  an ordering signature; E2 is a direct contradiction between the message and
  the class; E3 is an observation-count argument; E4/E5/E6 are structural. None
  is a human-scored accuracy measurement — that is C6.
- **Live table.** The same query run twice differs by tens of rows. All figures
  are single-pull, dated.
- **`showroom_not_ready` causality is inferred.** The class stops at 19 Nov and
  the code path explains it; we did not bisect the commit.
- **AAP payload access is assumed, not secured.** C4's effort estimate assumes
  the job event carries task/stderr; if it does not, C4 must start with a
  request to the AAP owners.
- **Guid coverage caps C5 at 40% today.** The ≥70% target assumes Babylon can
  resolve guids for historical rows; unverified.
- **Teardown detection is not teardown proof.** A lab whose demo ended without a
  recorded reclamation episode keeps failing under the shipped semantics
  (`fail`, not `indeterminate` — see §C1), which is honest but means the
  residual is not zero.
- **C1's effect is bounded by its bridge, and the bound is 36%.** Reclamation
  evidence is keyed by lab template while evaluations are keyed by namespace; the
  `lab_placements` table joins the 13 lab codes the AnarchySubject exposes, which
  cover 8,800 of 24,638 reclaims. The 13,875 `RHPDS agd-v2.*` reclaims are keyed
  by catalog name, appear on no subject namespace, and still need D5-class AAP
  payload access. The bridge is also forward-only, so the 4,785-row dry run stays
  unexplained. The 1,251-labs figure is an upper bound, not an outcome.
- **"0 rows" is a measurement, not an empty table.** `audit_log` is written by
  every `execute_action` call (21,701 `proposed`, 39 `executed`), which is how we
  know the trail works and the absence is real. `remediations` is narrower — only
  an investigation-sourced approval that actually executes writes a row
  (`api/routers/admin/llm.py:670-689`) — so its 0 is the same absence seen
  through a smaller window, not a stronger claim.
- **The 39 executions are the proof harness.** They ran against
  `stargate-test` under `proof_*` action types. "StarGate has executed an
  action" is true; "StarGate has remediated a lab" is false. This document only
  makes the second claim.
- **`pending_actions` is mostly not this loop.** ~19k of 22,763 are `deepfield_*`
  incident types written by a different producer; only a small slice
  (`inspect_showroom_health` 306) is the sandbox remediation path. Counting the
  whole table as remediation demand would overstate it by an order of magnitude.
- **Risk labels were audited by reading, not by running.** The two mismatches in
  E7 were established from the `commands` list. Whether every other entry's
  declared risk matches what the executor would actually do for that action type
  is suspected, not measured — that is item 2 of C7.
