# Absent evidence: how many stored failures are manufactured?

**Question.** P0.3 proposes that a rubric criterion with no evidence stop being
scored as `false` and become unknown. Before changing the scorer we measured how
much of today's failing corpus actually depends on that behaviour. This is the
result of one run over the 24 hours ending 2026-12-09 22:46 UTC. Every number
below comes from that run; none is carried over from an earlier handoff.

## Method

`evaluations.criteria_results` stores only `name/required/passed`, so it cannot
separate "observed false" from "never observed". The distinction survives only in
`evidence.observed`, and must be re-derived:

1. Sample 400 evaluations from the window where `json_typeof(criteria_results) =
   'array'`, `order by random() limit 400` (uniform, the specified method).
2. Export every `evidence` row for exactly those `(run_id, stage_id)` pairs,
   ordered by `timestamp, id`. The join to the sampled VALUES list must stay an
   index scan on `ix_evidence_run_id`; the script runs `EXPLAIN` first and aborts
   on a sequential scan of `evidence`.
3. Replay the rows through the repository's real `normalize_evidence(stage_id,
   …)` and `evaluate_rubric`, with rubrics loaded by `engine.rubric_loader`.
4. Mark a criterion **absent-derived** when its key appears in no raw `observed`
   row **and** the normalized value is falsy. An evaluation is a **manufactured
   failure** when its stored outcome is `fail`, at least one required criterion
   is stored failed, and every required failure is absent-derived.

A second, failure-enriched sample of 400 failing evaluations was taken. The
uniform sample contains only 11 failures at the observed 3.2% failure rate — too
few for a useful interval. The enriched sample is labelled as a supplement, not
as the specified method.

Run cost: 400 samples, ~18k evidence rows, ~8 s per sample including all three
`oc exec psql` calls. No query exceeded the 60 s limit and no plan scanned
`evidence`.

## Numbers

24 h census: **251,399** array-shaped evaluations, of which **8,001 failed**.
(The uniform export, minutes earlier, saw 8,002 failing; the rate is stable at
~8.0k/day.)

| sample | analysed | failures | manufactured | share | 95% interval* | extrapolated/day |
|---|---:|---:|---:|---:|---|---:|
| uniform 400 | 400 | 11 | 3 | 27.3% | 1.0%–53.6% | 2,182 (76–4,288) |
| failures-only 400 | 399 | 399 | 96 | **24.1%** | **19.9%–28.3%** | **1,925 (1,589–2,261)** |

\* normal approximation on the failure share; it ignores clustering within a run
and therefore understates uncertainty.

The two samples agree. The enriched sample is the defensible estimate:
**roughly one failing evaluation in four fails only because nothing was observed.**

Re-derivation matched the stored result for 100% of outcomes (399/399) and 99.7%
of criteria (1,022/1,025) in the failure sample; the uniform sample matched 99.0%
and 98.8%. The four uniform mismatches are all `cluster-health`, whose scheduler
path writes pre-normalized `cluster_metric` rows that `normalize_evidence`
discards; none is a failure, so the headline is unaffected.

### Where the manufactured failures live

| stage | sampled failures | manufactured | share | failing/day |
|---|---:|---:|---:|---:|
| showroom-healthy | 102 | 0 | 0% | 1,835 |
| route-ready | 92 | 12 | 13.0% | 1,842 |
| deployment-ready | 71 | 16 | 22.5% | 1,269 |
| vm-runtime-ready | 58 | 28 | 48.3% | 1,618 |
| storage-clone-ready | 49 | 28 | 57.1% | 926 |
| namespace-ready | 19 | 12 | 63.2% | 396 |
| nested-cluster-api-ready | 7 | 0 | 0% | 94 |
| cluster-health | 1 | 0 | 0% | 2 |

One `credential-health` sample was skipped: it has no platform rubric. Showroom
and nested-API failures are genuinely observed; the defect is concentrated in the
stages whose normalizers default structural keys to `false`.

Absent-derived required failures by criterion (an evaluation can fail on more
than one): `namespace_exists` 43, `datavolume_succeeded` 18, `vmi_running` 15,
`service_exists` 8, `deployment_exists` 8, `desired_replicas_ready` 8,
`datavolume_exists` 5, `route_exists` 4.

Two structural facts explain the mechanism:

- In **96 of 96** manufactured failures, the raw evidence set contains **zero
  rows of the resource kind that supplies the missing key** (no `Namespace` row,
  no `VirtualMachineInstance` row, …). The key is not merely false — the subject
  was never looked at, or its absence was never recorded.
- **58 of the 96** come from an evidence set of exactly **one row**
  (`ShowroomHealth`). Every other `oc get` in that run produced nothing, and five
  or six stages were still evaluated and failed from defaults. A collection
  failure is currently indistinguishable from a lab failure.

**Absent in 100% of samples:** `storage-clone-ready/clone_duration_acceptable`
(78/78 uniform, 24/24 failures). It is optional, absent from every raw row, and
normalized to `true` — so absence silently **passes** it. That is the same defect
with the sign flipped, and it means "make missing keys true" is not a fix.

## What this implies for P0.3

- P0.3's blast radius is about **1,925 evaluations/day**, not a rounding error:
  roughly a quarter of the failing corpus becomes `indeterminate`.
- The change is correct where the evidence set was truncated: a scorer must not
  assert a failure it cannot support. But absence currently carries two meanings
  — "the resource is not there" and "we did not look" — and the collector records
  both the same way. **P0.3 must be paired with explicit negative observations**
  (e.g. `namespace_exists: false` with a reason for a 404, versus a
  `resource_observed: false` for a timeout/permission error). Otherwise a deleted
  namespace stops failing and no one can tell why. `docs/intelligence/evidence-observation-semantics.md`
  already states this contract; production collectors do not meet it.
- Reclamation handling (`engine/lifecycle.py`) only covers `namespace_missing`.
  The vm/storage/deployment absence failures above are the same teardown signal
  leaking through other stages; extend the lifecycle tagging, or P0.3 will turn
  them indeterminate without telling anyone the lab was reclaimed.
- Do not invert the defaults. `clone_duration_acceptable` already shows that a
  missing key defaulting to `true` manufactures a pass, which is harder to notice
  than a manufactured failure.
- Surface collection completeness as its own signal. "Only `ShowroomHealth` was
  collected" should be an evaluation of the collector, not six failed stages.

## What this does not prove

- It cannot tell **"the resource does not exist"** from **"the collector did not
  look"**. A missing `Namespace` row may mean the lab was deleted; a missing
  `VirtualMachineInstance` row may mean the VM is stopped. The 24.1% is therefore
  the share of failures *not supported by any observation* — for some of them the
  underlying verdict may still be right, just unrecorded.
- It is **one 24 h window** on the current fleet. A provisioning wave or upgrade
  can dominate it; this is not a stable rate.
- The specified uniform sample has only 11 failures (interval 1%–54%). The tight
  interval comes from the failure-enriched supplement. That interval is the
  normal approximation on **n = 399 evaluated failures**, not on the 400 rows
  sampled — the denominator is the failures analysed, and one sample had no
  usable rubric. Because the failures cluster (next bullet), the reported
  interval is a **floor** on the uncertainty, not a planning-grade range.
- Merge order is approximated: the CLI stamps one timestamp per batch and ties
  are broken by row id, which reproduces insertion order, not necessarily the
  collector's ordering.
- Normalizers aggregate rows into one key (route health is existential over
  probes); the per-key absence test does not model that aggregation.
- A `present` key can itself be a collector-written default (`no_crashloop_pods`
  is seeded `true` before any pod list is read). Presence is not proof of
  observation.
- Failures cluster within runs: one truncated collection can fail five stages.
  The count of evaluations is therefore not the count of independent incidents,
  and the confidence interval understates the real uncertainty.
- Nothing here measures cost (paging, MTTR, operator time), only evaluation
  outcomes.

## Queries run

Sampling, census, evidence export and the plan gate are implemented in
`scripts/measure_absent_evidence.py`; `--export-cmd` prints the exact statements.
The parts that do not need a database — the truthiness mirror, the interval, the
SQL quoting, and the read-only property of every generated statement — are
covered by `tests/test_measure_absent_evidence.py`; the analysis loop itself
needs production data and is not faked.
The census and evidence shape:

```sql
-- denominator: 8,001 failures in 24 h
select count(*) as evaluations_total,
       count(*) filter (where json_typeof(criteria_results) = 'array') as array_total,
       count(*) filter (where json_typeof(criteria_results) = 'array'
                          and outcome = 'fail') as array_fail
from evaluations
where evaluated_at > now() - interval '24 hours';

-- per-stage denominator
select stage_id, count(*) as failing
from evaluations
where evaluated_at > now() - interval '24 hours'
  and json_typeof(criteria_results) = 'array' and outcome = 'fail'
group by 1 order by 2 desc;

-- evidence for the sampled pairs only (must be an Index Scan on ix_evidence_run_id)
select e.run_id, e.stage_id, e.id, e.type, e.source, e.observed::text, e.timestamp
from evidence e
join (values ('<run_id>', '<stage_id>'), ...) as s(run_id, stage_id)
  on e.run_id = s.run_id and e.stage_id = s.stage_id
order by e.run_id, e.stage_id, e.timestamp, e.id;
```
