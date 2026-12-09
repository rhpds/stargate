# Classification accuracy: the measured errors, and the plan

**Status:** proposal. Nothing in this document has been implemented. It is a
plan for work that has not started.
**Measured:** 9 December 2026, one read-only pull against production. Window is
the preceding 7 days (2–9 Dec) unless a line says 30 days.
**Companion documents:** [Top failures, 8 Dec](top-failures-2026-12-08.md)
answers *what breaks*. This document answers *why the label we attach to it is
sometimes wrong*. [Taxonomy registry gap](taxonomy-registry-gap.md) covers the
structural half (classes that exist but are not published); this one covers the
behavioural half (classes that are published but describe the wrong thing).

---

## TL;DR

Six classification defects, all measurable, none requiring new access:

| # | Error | Measured size (7 days) | Where it lives |
|---|---|---|---|
| E1 | Teardown counted as failure | 1,251 of 3,537 failing labs (35%) fail **only** after their last pass | evaluation admission + `rubric_evaluator` |
| E2 | Reachable-but-unhealthy labelled "not reachable" | 5,080 `showroom_not_reachable` fails, **100% HTTP 503** | `cli/worker._check_showroom_health`, showroom rubric entry gate |
| E3 | One probe, one verdict | 746 of 1,066 affected Showroom labs failed exactly once; 281 of those passed ≥5 times | `_check_showroom_health` (single request, 5 s, no retry) |
| E4 | Unclassified residue | 45% of AAP provisioning failures (6,807 of 15,137, 30 days) | `engine/aap_ingestion`, AAP pattern catalog |
| E5 | Cause and symptom in different key spaces | 0 of 15,137 AAP failures keyed to a namespace; 0 of 3,341 model-health failures | `aap_ingestion`, model health collection |
| E6 | Invisible "unobserved" | 34,565 indeterminate evaluations (93% one stage: `nested-cluster-api-ready`) | collector coverage, no reason taxonomy |

Two of these (E1, E2) account for most of the misleading ranking that every
dashboard inherits. E5 is why "root cause" cannot currently be joined to the lab
it broke.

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
  -> investigation / remediation lookup
```

Three properties of this chain matter for accuracy:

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

**Not in scope for a code cleanup:** whether a teardown-marked lab should be
`lifecycle` (neither pass nor fail), `indeterminate`, or a `pass` with a
lifecycle tag. That is a semantics decision (D1 below), and it changes the
meaning of every historical row unless backfilled consistently.

**Ordering is a signature, not proof.** A lab can also stop passing because the
demo ended normally. The 18-minute median gap between last pass and first
post-pass fail (measured in the 8 Dec document) is what makes teardown the
likely reading. The plan treats it as one, not as certainty.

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
cluster access beyond what the scanner already has.

| Order | Item | Why first | Effort | Risk |
|---|---|---|---|---|
| C1 | Lifecycle (E1) | 35% of failing labs are not failures; fixes the ranking every dashboard inherits | 2–3 days + backfill | Semantics decision; historical rows change meaning |
| C2 | Showroom semantics + probe confidence (E2, E3) | The #1 class is wrong 100% of the time; the fix is a rubric reorder and a retry | 1–2 days | Class rename ripples into remediation catalog and dashboards |
| C3 | Indeterminate reasons + nested collector (E6) | Largest invisible population; the reason is already in the row | 1–2 days | Low |
| C4 | AAP ingestion depth (E4) | Half of provisioning root cause is unclassifiable as stored | 2–4 days, needs AAP payload access | Medium — touches a source we do not own |
| C5 | Identity join (E5) | Root cause cannot be joined to the lab it broke | 3–5 days | Medium — guid coverage is 40% |
| C6 | Labelling loop | Without it, C1–C5 are unverifiable | 2 days + ongoing sample | Low |

E1 and E2 are independent and can ship in parallel. C6 should start early even
though it ships last, because it needs calendar time to accumulate labels.

---

## 4. The plan

Each phase has a gate: a test that fails today and passes when the change is
right. No phase is allowed to make a number improve by changing a threshold.

### C1 — Teardown is lifecycle, not failure

**Decision required (D1) before code.** Proposed semantics: a lab whose
namespace no longer exists *and* whose reclamation/provision-complete episode
says the lifecycle ended is `lifecycle` — neither pass nor fail, excluded from
fail-lab counts, visible as its own outcome. A lab that never existed and has no
lifecycle record stays `indeterminate` (not fail).

Steps:

1. **Evaluation admission.** Before evaluating a batch, drop namespaces that
   carry `deletionTimestamp`, and re-check existence at evaluation time rather
   than trusting the snapshot. (`cli/worker.py::_tier3_namespaces`,
   `_collect_namespace`.)
2. **Classification.** In the evaluator, when the only observed fact is
   `namespace_exists == false`, consult the lifecycle store (provision/reclaim
   episodes, keyed by namespace or guid). Ended → `lifecycle_complete` /
   `lifecycle_reclaimed`; unknown → indeterminate with reason
   `namespace_absent_no_lifecycle_record`.
3. **Guard against stage multiplicity.** One missing namespace must produce one
   lifecycle record, not three failures. `storage-clone-ready` and
   `deployment-ready` must not re-answer a question already settled at
   `namespace-ready`.
4. **Backfill**, with an undo table, same pattern as
   `evaluations_kc_rename_undo_20261209`: rewrite rows matching the ordering
   signature (all fails after last pass, lifecycle episode present) and keep the
   original values in `<table>_undo_<date>`. Backfill only rows with a lifecycle
   record — never the ordering signature alone.

**Gate.** A fixture where a namespace disappears after a pass and a
reclamation episode exists must evaluate `lifecycle`, not `fail`; the same
fixture without the episode must evaluate `indeterminate`. A reclaimed lab must
produce exactly one record across all stages.

**Metric.** Failing labs/week drops by ~1,251 minus any true post-pass
failures; `namespace_missing` stop being a fail class at all (it becomes a
lifecycle observation). Target: 0 fail rows attributable to a reclaimed lab.

**Rollback.** Undo table + a feature flag (`STARGATE_LIFECYCLE_CLASSIFICATION`),
so the write path can revert without a deploy.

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

---

## 5. Decisions needed

| # | Decision | Why it blocks | Proposed default |
|---|---|---|---|
| D1 | Teardown semantics: `lifecycle` outcome vs `indeterminate` vs lifecycle-tagged `pass` | Changes what a historical row means and what every dashboard counts | New `lifecycle` outcome, excluded from fail-lab counts |
| D2 | Rename `showroom_not_reachable` → split `showroom_not_reachable` (transport) / `showroom_not_ready` (HTTP) | Affects remediation catalog, known issues, dashboards, agents | Split, keep the old name for transport only |
| D3 | Is model-endpoint health a lab failure domain? | Decides whether C5 excludes it or gives it its own key space | Separate domain, excluded from lab ranking |
| D4 | Backfill E1 history, or classify only forward? | Backfill changes published numbers; forward-only leaves two definitions in one table | Backfill with undo table, only where a lifecycle episode exists |
| D5 | AAP payload access for C4 | We cannot capture task/stderr without it | Request read access to job event payloads |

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
- **No reclassification without an undo table.**
- **No new alerting on the old classes while C2 is in flight**, or the rename
  will page twice for one condition.

---

## 7. How success is measured

Baseline is the 2–9 Dec window. "Fail-labs" means distinct labs with at least
one failing evaluation, except C1 where the target is zero rows by construction.

| Measure | Baseline | Target | Proven by |
|---|---|---|---|
| Labs failing only after last pass (E1) | 1,251 of 3,537 | 0 with a lifecycle record | lifecycle query, per week |
| `showroom_not_reachable` rows that are HTTP 503 (E2) | 100% | 0 | message/status join |
| Single-fail Showroom labs with ≥5 passes (E3) | 281 | ≤50 | per-lab observation counts |
| AAP unclassified share (E4) | 45% | <10% | 30-day stage query |
| AAP rows keyed to a namespace (E5) | 0% | ≥70% | identity query |
| Indeterminate rows with a reason (E6) | 0% | 100% | reason column/counter |
| Reviewed classifications (ground truth) | 0 | ≥150/week | `human_confirmed` |

No target is expressed as "fewer failures" until C6 exists; the first month of
C6 sets the precision baseline that would make such a claim meaningful.

---

## 8. Reproducing the measurements

All read-only. See [Read-only DB Access](read-only-db-access.md); the queries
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
  recorded reclamation episode stays indeterminate under the proposed semantics,
  which is honest but means the residual is not zero.
