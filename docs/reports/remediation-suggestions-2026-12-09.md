# Remediation suggestions for the top five, 9 December 2026

Companion to `top-failures-2026-12-09.md`. That document settles what the
classes are; this one is about what to do, and every suggestion carries the
measurement that motivated it.

Read the framing before the list, because it decides most of the risk:

**StarGate is read-only on the eight lab clusters by design.** Every option
below is written for that constraint. "Remediation" here means three different
things and they must not be confused:

1. **Measure better** — change what a number means. No cluster access, no
   risk, reversible by revert. Most of this list.
2. **Act inside a lab** — delete a `virt-launcher` pod, restart a deployment.
   Writable cluster access, destroys state, needs gates.
3. **Act on the control plane** — force a teardown, re-provision. RHPDS owns
   it and StarGate cannot currently see the payload (D5).

Only two of the five classes have suggestions in category 2, and in both cases
category 1 comes first because without it the action would be blind.

---

## 1. `vmi_not_running` — 553 labs, 206 surviving

**Evidence.** 71% of affected labs passed `vm-runtime-ready` earlier in their
own life, so this is a regression, not a slow start. Cluster behaviour is two
different problems:

| Cluster | Labs | Occurrences | Fails per lab | Reading |
|---|---|---|---|---|
| ocpv03 | 186 | 472 | 2.5 | transient, recovers |
| ocpv08 | 103 | 1,130 | 11.0 | stuck |
| ocpv09 | 59 | 650 | 11.0 | stuck |
| ocpv06 | 81 | 432 | 5.3 | mixed |
| ocpv07 | 63 | 152 | 2.4 | transient |
| ocpv04 | 61 | 198 | 3.2 | transient |

The only recorded fact is `vmi_running: false`. Criteria results carry
`datavolume_succeeded: true`, `vm_exists: true`, `vmi_running: false`,
`guest_agent_connected: false`. Nothing about *why*.

### V1 — Record why the VMI is not running (measure better)

Add to the evaluation evidence: `virt-launcher` pod phase and restart count,
the VMI's `.status.conditions[].reason`, the scheduling node, the
`ResourceQuota` headroom in the namespace, and the last two events for the
VMI. Written into `criteria_results` as a nested `detail` object.

- **Cost:** one collector change, one rubric field, no migration.
- **Risk:** none — read-only, additive.
- **Reversible:** yes, revert.
- **Verification:** after 24 hours, ≥90% of new `vmi_not_running` rows carry a
  non-null `detail.reason`. Sample 20 rows and confirm each names a cause.
- **Unknown:** whether the RBAC StarGate holds can read `VMI.status` and pod
  events in every namespace. Needs a permission probe first.

This is the prerequisite for everything else here. Acting on a VMI failure
without it means restarting VMs by guessing.

### V2 — Split stuck from transient (measure better)

`ocpv03` fails 2.5 times per lab and recovers; `ocpv08`/`ocpv09` fail 11 times.
Those are different classes. Add a `sub_class` at evaluation time:
`vmi_not_running/stuck` when the same lab has failed the stage more than N
times without an intervening pass, `vmi_not_running/transient` otherwise.

- **Cost:** one classification rule; reuses the existing `sub_class` column.
- **Risk:** none.
- **Reversible:** yes.
- **Verification:** the 162 stuck-lab candidates on ocpv08/09 land in the
  `stuck` bucket; ocpv03's 186 spread across both.
- **Unknown:** N. Start at 3 and check that it does not simply re-derive
  "which lab is still running".

### V3 — Capacity check on ocpv08 and ocpv09 (act on infrastructure)

11 failures per lab across 162 labs is the signature of a VM that cannot be
scheduled and is retried by the reconciler. Before any restart logic, read
node allocatable vs requested for `kubevirt`, and the per-namespace
`ResourceQuota`, on those two clusters.

- **Cost:** read-only investigation, then a capacity change owned by whoever
  runs those clusters.
- **Risk:** none to read; a quota change is a control-plane change with its own
  review.
- **Reversible:** quota changes are reversible; node scaling less so.
- **Verification:** the share of `vmi_not_running/stuck` rows whose reason is
  `Unschedulable` drops.
- **Unknown:** whether ocpv08/09 are genuinely tighter or simply busier. The
  per-cluster lab counts are not equal, and neither is the VMI density.

### V4 — Recycle a stuck `virt-launcher` (act inside a lab)

If V1 shows `CrashLoopBackOff` or `ImagePullBackOff` on the `virt-launcher`
pod, delete that pod so KubeVirt recreates it.

- **Cost:** small — one gated action, similar shape to the existing action
  executor.
- **Risk:** **high.** Deleting `virt-launcher` for a running VM kills the guest
  and may leave the disk inconsistent. A student mid-exercise loses their work.
- **Reversible:** **no.** The guest state is gone.
- **Gates required, all five, before this is allowed:** the lab has never
  passed `vm-runtime-ready` *or* is in `stuck` sub-class; the pod phase is
  `CrashLoopBackOff`/`ImagePullBackOff` and not `Running`; no console session
  is attached; the lab's owner has not touched it in the last 30 minutes;
  and a human approves the first N of them.
- **Verification:** the lab passes `vm-runtime-ready` within 10 minutes without
  a re-provision.
- **Unknown:** whether a recycled pod ever actually fixes the failure. Given
  none of these has a recorded cause today, expect the first deployment of
  this to be wrong.

### V5 — Do not do this yet

`stargate_remediated` has never fired. Turning on the first automatic
write action in production should not be against a class whose failure reason
is unknown. V1 and V2 first; revisit V4 when the reason distribution is known.

---

## 2. `nested_api_not_ready` — 390 labs, 197 surviving

**Evidence.** Detection started 3 December, so six days of history. 73% of the
labs failed after passing something else, and only 27% failed before the nested
stage ever passed — so this is not purely warm-up, but it is the class most
sensitive to the warm-up threshold: 299 labs at 30 minutes, 197 at 60, 167 at
2 hours. Nested installation is genuinely slower than the rest of the lab.
Spread across ocpv03 (126), ocpv04 (68), ocpv08 (60), ocpv06 (55), ocpv09 (46),
ocpv07 (35) — the most evenly distributed lab class in the ranking.

### N1 — Calibrate before acting (measure better)

Do not set a goal or a target for this class until it has 30 days of history.
Publish the number weekly with the caveat attached, and hold remediation until
there is a baseline that is not also the ramp.

- **Cost:** zero.
- **Risk:** none.
- **Reversible:** n/a.
- **Verification:** the 30-day window exists and the daily count is stable
  enough that a week-over-week change is not swamped by onboarding.
- **Unknown:** whether 30 days is enough. This is six days old; nothing here
  can be extrapolated.

### N2 — Capture the nested probe's failure mode (measure better)

The class records a boolean. The nested API probe already distinguishes DNS
failure, connection refused, TLS error, HTTP 401/403, and timeout — record
which one. A 401 on a nested API that is up is a different lab from one whose
API never bound.

- **Cost:** small; mostly plumbing existing evidence into the message.
- **Risk:** none.
- **Reversible:** yes.
- **Verification:** the message names a mode for ≥95% of new rows; the modes
  separate into "API absent" and "API present, auth wrong".
- **Unknown:** whether the probe currently distinguishes these or collapses
  them into a single exception. Read `collectors/openshift/probe_nested_api.py`
  before promising it.

### N3 — Suppress until the nested install finishes (measure better)

The kubeconfig for a nested cluster exists before its API is reachable. Gate
the stage on "nested install reported complete" (or on the nested kubeconfig
being non-empty *and* the install job succeeded), rather than on a timer.

- **Cost:** one rubric applicability rule, same shape as the C1 lifecycle work.
- **Risk:** none — it changes when a class can fire, not what it means.
- **Reversible:** yes.
- **Verification:** the surviving-lab count at 60 minutes falls toward the
  2-hour figure (197 → 167) without hiding any lab that later stays broken.
- **Unknown:** whether "install complete" is observable from the evidence
  StarGate already collects. If not, this needs a new collector field, not a
  rule.

### N4 — Re-provision instead of retrying forever (act on the control plane)

If the nested API is still absent 4 hours after install completion, the lab is
not going to heal. Flag for teardown and re-provision rather than continuing
to evaluate.

- **Cost:** medium — this is a category 3 action and needs Babylon/Poolboy
  write access.
- **Risk:** **high.** A re-provision destroys whatever the student did and can
  double-book capacity if the teardown is not confirmed first.
- **Reversible:** no.
- **Gate:** only after N1 has a baseline and only for labs older than 4 hours
  with a completed install and zero successful nested API probe.
- **Unknown:** whether re-provisioning fixes it or reproduces it. With 6 days
  of data and no cause, this could amplify a systemic fault across every lab.

### N5 — Check ocpv03 first (act on infrastructure)

126 of 390 labs are on one cluster. That is either where the nested labs are
scheduled or where the nested install is failing. Worth one hour of looking
before any code.

- **Cost:** one hour.
- **Risk:** none.
- **Verification:** a count of nested-lab share per cluster, compared with the
  share of `nested_api_not_ready` per cluster.

---

## 3. `destroy_failed` — 95 subjects, 92 surviving

**Evidence.** AnarchySubjects stuck in `destroy-failed` for **64 to 500
hours**: `agd-v2.ocp-field-asset-aws.prod-*` and `ibm.sandbox-ibm.prod-*`.
`cluster_name = unknown` on all of them — they are outside the eight lab
clusters. They are counted as failing on every sweep, so 95 subjects generate
a permanent stream of events and a permanent failure class.

This is not a lab readiness class. It is teardown stuck in RHPDS.

### D1 — Report it as a separate population (measure better)

Remove control-plane subjects from the lab ranking. Keep `destroy_failed` in a
"control plane" section with subject age. A subject stuck 500 hours and one
stuck 2 hours are not the same signal and must not share a bar.

- **Cost:** small — a filter on `cluster_name IN ('unknown','babylon')` in the
  ranking, plus an age-bucketed table.
- **Risk:** none.
- **Reversible:** yes.
- **Verification:** lab ranking loses 95 subjects, gains no new ambiguity;
  control-plane table shows the age distribution 64–500 h.
- **Unknown:** whether there are other subject populations outside the eight
  clusters that the same filter would hide. Count first.

### D2 — Publish the stuck list and hand it over (measure better)

95 subjects, each with a name and an age, is a work item for RHPDS ops, not a
dashboard. Emit the list with subject name, catalog item, age, and last
transition — as a table someone can act on.

- **Cost:** one export.
- **Risk:** none.
- **Reversible:** n/a.
- **Verification:** the receiving team confirms each subject on the list still
  exists. Two of the oldest are at 500 hours, which suggests nobody is looking.
- **Unknown:** who owns it. StarGate has no `jira`/`aap` CLI and no payload
  access (D5), so it cannot check status or trigger teardown.

### D3 — Fix the *cause*, which we cannot see (blocked)

Why a teardown fails is in the AAP payload for the AnarchySubject. Without
access, StarGate can report "destroy failed" and nothing else. This is the
D5 decision, and it is a permissions question, not an engineering one.

### D4 — Force-teardown after N days (act on the control plane)

Consider deleting subjects stuck beyond some threshold.

- **Risk:** **high and asymmetric.** The AWS/IBM resources behind those
  subjects may still be running and billing. Force-deleting the subject can
  orphan them while making the dashboard green, which is worse than the
  current visible failure.
- **Reversible:** no.
- **Recommendation:** do not. D2 first.

---

## 4. `unclassified` — 84 labs, 74 surviving

**Evidence.** StarGate failed to classify the evidence. 65 of 84 labs have an
empty `cluster_name`; all 1,589 occurrences have `sub_class` NULL. This is not
a lab failure class and should not be ranked next to one.

### U1 — Take it out of the lab ranking (measure better)

Report it as a classifier-quality metric — "what share of evaluations did we
fail to classify" — not as a failure class that competes with
`vmi_not_running`.

- **Cost:** small; a section in the report.
- **Risk:** none.
- **Reversible:** yes.
- **Verification:** the lab ranking has no `unclassified` row; a classifier
  section reports 74 labs / 84.
- **Unknown:** whether any of the 74 is a real lab fault that happens to
  classify poorly. Sampling answers this.

### U2 — Fix the empty cluster attribution (measure better)

65 labs with no cluster is a data-plumbing gap, and it is the same gap that
makes `destroy_failed` unattributable. Find where `cluster_name` is dropped for
these evaluations and carry it through.

- **Cost:** medium — depends on where the loss is. Trace one row from
  `run_id` back to its collector.
- **Risk:** none.
- **Reversible:** yes.
- **Verification:** new `unclassified` rows carry a cluster; the 65 drop to
  near zero.
- **Unknown:** whether the loss is at collection or at classification. One
  row trace decides it, and that is the first hour of work here.

### U3 — Use the 74 as a labelling set (measure better)

74 labs is small enough to read by hand. Label them, and the labels become the
acceptance test for the C4/C5 classifier work and for any LLM change.

- **Cost:** a few hours of reading.
- **Risk:** none.
- **Verification:** a labelled set that a classifier change can be scored
  against, which does not exist today.
- **Unknown:** how many are genuinely unclassifiable from the evidence we
  collect.

### U4 — Emit evidence with the label (measure better)

When classification fails, persist the evidence that failed to classify. A
bare `unclassified` string is not reproducible by the next person.

- **Cost:** small.
- **Risk:** none — but check size limits; the same evidence object that
  carried 93.5 MB of lab credentials for the placement work is not something to
  store per row.

---

## 5. `workshop_provision_failed` — 40 labs, 29 surviving

**Evidence.** All 40 on `cluster_name = babylon`, 81 occurrences. Provisioning
failed in the control plane. StarGate sees the outcome and not the cause.

`teardown_stuck` (121 labs, 26 surviving, all `unknown`) is the same shape and
the same section.

### W1 — Separate control-plane classes from lab classes (measure better)

Same fix as D1, applied to the whole ranking: lab readiness, control-plane
health, and classifier quality are three reports, not one leaderboard.

- **Cost:** small.
- **Risk:** none.
- **Verification:** the lab ranking contains only classes measured in a lab
  namespace.
- **Unknown:** none.

### W2 — Match failure to catalog item (measure better)

40 failures on Babylon; if they cluster on one catalog item or one Anarchy
template, that is a template bug and a five-minute fix for its owner. Group by
catalog item and template before escalating.

- **Cost:** small.
- **Risk:** none.
- **Verification:** the 40 either bunch onto one item or they do not, and
  either answer is actionable.
- **Unknown:** whether `catalog_item` is carried on these rows at all. It is
  absent from the messages sampled.

### W3 — Read the provision failure (blocked on D5)

The provision error text lives in the Babylon payload. StarGate can report
that 40 provisionings failed and cannot report why. Same permissions question
as D3.

---

## The classes that were artifacts — fix the measurement, not the lab

These are not remediations of lab defects. They are the reason the 8 December
document was wrong, and each one is cheap.

### A1 — Teach the rubric warm-up (measure better, highest value on this page)

1,088 of 1,113 Showroom failures land within 60 minutes of the lab's first
observation; healthy Showroom converges at p90 26.6 minutes; 97% of failing
Showroom labs never passed the stage at all. The rubric has no concept of a lab
that is still provisioning.

Add a lifecycle state — the same shape as the C1 teardown classification:
`outcome='pass'` is not right, and these should not be `fail` either. A lab
whose namespace is younger than a convergence window and which has never
passed the stage is `provisioning`, not broken.

- **Cost:** medium — a rubric applicability rule plus the same
  `lifecycle_state` plumbing C1 built.
- **Risk:** none to a cluster; the risk is hiding a real fault, which is why
  this is a *state* and not a suppression.
- **Reversible:** yes.
- **Verification:** Showroom's surviving count is unchanged (13); its raw
  count drops to roughly its real value; no lab that later stays broken is
  lost from the report.
- **Unknown:** the convergence window per stage. 26.6 minutes is Showroom's
  p90, not a universal constant. Measure per stage; do not reuse 60.

### A2 — Make `service_has_no_endpoints` mean something (measure better)

It fails on the *last* `Endpoints` object it saw, sums endpoint counts across
the namespace, and 73% of its failures had an HTTP 200 somewhere in the same
namespace. It is a duplicate of Showroom for 966 of 982 labs and has 16 labs of
its own.

Either scope it to the service whose route the rubric is about, or demote it
to a `warn` diagnostic on the Showroom entry criterion — which is what it
actually is.

- **Cost:** small.
- **Risk:** none.
- **Verification:** the 18 surviving labs remain visible; the 4,700-row
  duplicate disappears from the ranking.
- **Unknown:** which service the criterion *intends*. The code comment says
  labs ship routes the student creates, which argues for demotion.

### A3 — Give `deployment_missing` and `pods_not_ready` a precondition

**0 of 301** `deployment_missing` labs had ever passed `deployment-ready`
before the class fired; 209 passed it later. 1 lab survives both filters. The
stage is running before the Deployment exists.

- **Cost:** small — either an earlier-stage precondition or the A1 lifecycle
  state.
- **Verification:** `deployment_missing` falls to the 1 lab that is genuinely
  missing a Deployment, and that lab gets looked at.

### A4 — Do not report median recovery until there is a TTR

`ttr_seconds` is NULL in all 21,313 `reclaimed` records since 16 November.
The 8 December "median recovery 4–17 hours" was time-to-last-observed-pass, an
upper bound bounded by lab lifetime, not a recovery time.

- **Cost:** small — remove the column or rename it honestly.
- **Verification:** no number in the report claims to be a duration unless a
  start and an end were observed.

---

## What this list deliberately does not include

- **Automatic remediation of Showroom.** It is 13 real labs. The 1,088 that
  made it look urgent were warm-up. Acting on the raw number would have meant
  a write action against 1,088 healthy labs.
- **Restarting VMs.** V4 is written down and gated hard precisely so it is not
  reached for before V1 says what is broken.
- **Force-teardown of stuck subjects.** Orphans billable resources to make a
  dashboard green.
- **Anything requiring the AAP payload.** D3, W3 and the RHPDS half of the C1
  bridge all wait on D5.

## Suggested order

1. **A1** (warm-up state) — removes ~3,000 lab-failures from the count and is
   the same fix already scoped in C1. Highest ratio of truth gained to risk.
2. **V1** (VMI evidence) and **N2** (nested probe mode) — two collector
   changes, no cluster access, and they unblock every other VMI/nested option.
3. **U2** (empty cluster attribution) — it is also why control-plane failures
   are unattributable.
4. **D2** (publish the stuck subject list) — 95 subjects at 64–500 hours is a
   handoff, not a project.
5. Re-measure. The next ranking is the first one where the top classes are
   things a cluster can actually be blamed for.
