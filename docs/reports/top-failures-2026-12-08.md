# Top lab failure classes — measurement, 8 December 2026

> **Superseded on 9 December 2026.** This document separates teardown from
> failure but not **provisioning warm-up**: labs are swept within minutes of
> appearing, and Showroom converges at a p90 of 26.6 minutes. Applying both
> filters, `showroom_not_reachable` falls from 955 labs to 13 and
> `service_has_no_endpoints` from 785 to 18. See
> `top-failures-2026-12-09.md` for the corrected ranking and the reconciliation
> of the differing counts. The "median recovery" column below is time to last
> observed pass, not time to recover; `ttr_seconds` is NULL in every resolution
> record since 16 November, so no MTTR exists in this data.

**Window:** 1–8 December 2026 (7 days), plus 24 November onward for trend.
**Scope:** the six scanned clusters (ocpv03, 04, 06, 07, 08, 09). Read-only
queries against the production evidence store.
**Method:** `scripts/top_failure_measurement.py` plus the lifecycle queries
described below. Every number in this document comes from a SELECT; nothing
was written to the database.

---

## TL;DR

The raw ranking of failure classes is dominated by teardown, not failure.
Three of the raw top five — `namespace_missing` (97%), `service_missing`
(98%), and `datavolume_not_ready` (92%) — are labs that had **already passed
and never came back**: the scanner evaluated a namespace after it was deleted.
Across every class, 931 of 3,099 failing labs had their last failing check
within an hour of their last healthy one.

Once teardown is separated out, the real top five by labs affected is:

| # | Class | Labs | Recovered | Median recovery |
|---|---|---|---|---|
| 1 | `showroom_not_reachable` | 955 | 865 (91%) | 5.4 h |
| 2 | `service_has_no_endpoints` | 785 | 744 (95%) | 5.0 h |
| 3 | `vmi_not_running` | 513 | 289 (56%) | 16.9 h |
| 4 | `nested_api_not_ready` | 324 | 306 (94%) | 14.6 h |
| 5 | `pods_not_ready` | 302 | 302 (100%) | 4.0 h |

And the single largest improvement available is not a fix to any of them: it
is classifying teardown as lifecycle so that 931 labs stop being counted as
failures. That needs no access and no budget.

---

## Method

- **Unit of ranking: distinct labs, not events.** A class firing 40,000 times
  on one lab and a class firing 40 times on 40 labs are identical to
  `ORDER BY count(*)` and nothing alike to a person fixing them. Labs first,
  occurrences second.
- **Fail only.** `outcome = 'fail'`. Warn is excluded because a rubric
  criterion marked `required: false` produces `warn` when it misses — a
  warn-only class can never fail a lab. Ranking fail and warn together makes
  the largest optional-criteria signal (`guest_agent_not_connected`, 3,521
  labs) look like the largest defect. That exact mistake produced the first
  version of this ranking.
- **Composite classes split.** `failure_class` can hold comma-joined lists
  (127 events and 18 investigations as of the 23 Nov review, P1.4). Classes
  are split on `,` before any GROUP BY.
- **Lifecycle test.** For each lab that failed, compare the timestamps of its
  failing and passing evaluations:
  - **Recovered** — a passing evaluation for the same lab *after* its first
    fail. The lab was up, broke, and healed.
  - **Ended before the fail** — a pass *before* the fail and never after. The
    lab finished while the sweep was still running. Teardown signature.
  - **Never came up** — no passing evaluation at all in the window.

"Ended before the fail" is an ordering signature, not proof; a lab can also
end because its demo ended. The 18-minute median gap between last pass and
the fail is what makes teardown the likely reading, not certainty.

---

## 1. The raw ranking, and why it is misleading

| # | Failure class | Labs | Fail evals | Recovered | Ended before fail | Never up |
|---|---|---|---|---|---|---|
| 1 | `namespace_missing` | 1,451 | 4,572 | 17 | 1,403 (97%) | 31 |
| 2 | `datavolume_not_ready` | 1,316 | 1,951 | 84 | 1,209 (92%) | 23 |
| 3 | `showroom_not_reachable` | 955 | 8,086 | 865 | 82 (9%) | 8 |
| 4 | `service_missing` | 868 | 995 | 3 | 850 (98%) | 15 |
| 5 | `service_has_no_endpoints` | 785 | 5,914 | 743 | 33 (4%) | 9 |

Lab level, all classes: 3,099 labs failed at least once — 1,783 recovered,
1,066 ended after passing, 250 never came up. Of the 1,066, 931 had their
last fail within an hour of their last pass.

`namespace_missing` fires on three sequential stages (`namespace-ready`,
`storage-clone-ready`, `deployment-ready`) for the same missing namespace, so
its event count is also ~3× the number of labs. 1,418 of the 1,454 labs have
a passing evaluation elsewhere in the same window; 0 labs pass *after* the
`namespace_missing` fail.

---

## 2. The real top five

Same window, same unit — labs that were up and failing.

| # | Class | Labs | Fail evals | Recovered | Median recovery | p90 | Labs vs prior week | Dominant cluster | Stage |
|---|---|---|---|---|---|---|---|---|---|
| 1 | `showroom_not_reachable` | 955 | 8,086 | 865 (91%) | 5.4 h | 31 h | +72% | ocpv04 · 344 | showroom-healthy |
| 2 | `service_has_no_endpoints` | 785 | 5,914 | 744 (95%) | 5.0 h | 20 h | +95% | ocpv04 · 345 | route-ready |
| 3 | `vmi_not_running` | 513 | 2,473 | 289 (56%) | 16.9 h | 61 h | −12% | ocpv03 · 179 | vm-runtime-ready |
| 4 | `nested_api_not_ready` | 324 | 414 | 306 (94%) | 14.6 h | 56 h | new | ocpv03 · 107 | nested-cluster-api-ready |
| 5 | `pods_not_ready` | 302 | 5,266 | 302 (100%) | 4.0 h | 16 h | +73% | ocpv06 · 69 | deployment-ready |

Next by labs: `deployment_missing` 194 (all recovered, 5 clusters),
`teardown_stuck` 120, `destroy_failed` 112, `unclassified` 97.

### What each one is

**`showroom_not_reachable` — 955 labs, 91% recover.** The Showroom route
stops serving. This is the demo's front door: the lab is provisioned and
otherwise healthy, but the attendee cannot open it. Nearly every affected lab
recovers, so it is transient — but the median takes 5.4 hours, longer than
most demo slots. ocpv04 holds 36% of affected labs.

**`service_has_no_endpoints` — 785 labs, 95% recover.** A Service exists with
no ready pod behind it. Usually the workload is running but failing readiness,
so the route resolves and then 503s — worse than a hard failure, because the
lab looks alive. Median recovery 5.0 h; ocpv04 is 44%. The shared dominant
cluster with Showroom suggests one readiness problem, not two.

**`vmi_not_running` — 513 labs, 56% recover.** The VirtualMachine is defined
but the VMI is not running. This is the one class that does not mostly heal:
223 labs never pass again, and the median recovery is 16.9 hours — a lab in
this state is broken until a human notices. ocpv03 carries 35%, and ocpv03 is
also the smallest cluster, so this is not a scale effect.

**`nested_api_not_ready` — 324 labs, 94% recover.** The nested cluster's API
never becomes reachable. Detection only started on 3 December — the nine days
before it are identically zero — so 324 is a starting baseline, not a spike.
Treat the first month as calibration, not as a target to halve.

**`pods_not_ready` — 302 labs, 100% recover.** Pods exist but never reach
Ready. Even spread across all six clusters (23% in the largest share) is what
a generic symptom looks like — probably the mechanism underneath several of
the classes above rather than an independent fault.

### Daily distinct failing labs

Distinct labs with ≥1 failing check per UTC day. 8 December is excluded
(partial). Daily counts do not sum to weekly totals: a lab failing on three
days counts three times here and once above.

| Day | showroom | no_endpoints | vmi | nested_api | pods |
|---|---|---|---|---|---|
| Nov 24 | 81 | 59 | 79 | 0 | 6 |
| Nov 25 | 156 | 104 | 194 | 0 | 18 |
| Nov 26 | 108 | 100 | 236 | 0 | 19 |
| Nov 27 | 31 | 28 | 73 | 0 | 6 |
| Nov 28 | 14 | 11 | 40 | 0 | 3 |
| Nov 29 | 40 | 38 | 30 | 0 | 6 |
| Nov 30 | 150 | 99 | 82 | 0 | 71 |
| Dec 1 | 262 | 177 | 71 | 0 | 144 |
| Dec 2 | 162 | 92 | 97 | 0 | 62 |
| Dec 3 | 51 | 38 | 98 | 123 | 12 |
| Dec 4 | 59 | 51 | 76 | 38 | 23 |
| Dec 5 | 35 | 31 | 57 | 28 | 13 |
| Dec 6 | 22 | 21 | 64 | 45 | 7 |
| Dec 7 | 223 | 204 | 114 | 70 | 39 |

Note the event-vs-labs divergence: `showroom_not_reachable` evaluations fell
39% week over week while affected labs rose 72% — fewer checks per lab, more
labs broken. Occurrences would have hidden that.

---

## 3. Response, not just detection

Detection is cheap and flattering. In the same 7 days:

- **96 investigations** opened (95 complete), from 37,655 failing evaluations
  — a **392:1** reduction in things a person must read.
- **91 of 96 carried a verdict** without a human (59 TRANSIENT, 28
  ACTIONABLE, 5 none, 4 UNKNOWN).
- **All 96 are unreviewed**, so those verdicts are model output, not
  confirmed conclusions.
- **$25.83** total LLM spend — $0.27 per investigation.

### There is no time-to-resolution to report

`resolution_records` contains **zero rows for any of the five classes above**.
The recorder was also changed on 16 November: the older types
(`namespace_recycled`, `self_resolved`) wrote `ttr_seconds` consistently until
that date; the current `reclaimed` type has written 21,313 rows since, with
`ttr_seconds` NULL in every one. TTR was measurable three weeks ago and is not
now. StarGate can say a class is failing and that the lab later recovered, but
it cannot say what fixed it or how long the fix took.

---

## 4. What that is worth

At the 25-minute triage assumption used throughout:

- 91 verdicts × 25 min = **37.9 engineer-hours in one week** of triage not
  spent, for $25.83 of model spend.
- 3,074 completed investigations never reviewed (all time) × 25 min =
  **1,281 engineer-hours of debt** — about 160 working days. The tooling is
  ahead of the staffing that confirms it.

Two of the three value inputs are measured. The third — demos that did not
break — is not in this database at all. There is no demo calendar to join
against, so it stays a claim rather than a number until one exists.

---

## 5. Goals

Same unit as the baseline: distinct failing labs per week.

| Class or defect | Baseline | 30-day goal | Proving metric |
|---|---|---|---|
| `showroom_not_reachable` | 955 labs | ≤478 | distinct fail-labs/week; median recovery ≤2 h |
| `service_has_no_endpoints` | 785 labs | ≤393 | distinct fail-labs/week; median recovery ≤2 h |
| `vmi_not_running` | 513 labs | ≤385 | distinct fail-labs/week; median recovery ≤6 h |
| `nested_api_not_ready` | 324 labs (baseline set 3 Dec) | hold ≤324 | four full weeks of probe data before a reduction target |
| `pods_not_ready` | 302 labs | ≤151 | distinct fail-labs/week; median recovery ≤2 h |
| Teardown counted as failure | 931 labs | 0 counted | 100% of teardown recorded as `lifecycle_complete`, not fail |

---

## 6. The ask

1. **Classify teardown as lifecycle, not failure.** No access, no budget: one
   change that stops the scanner evaluating a namespace it has watched
   disappear. Removes 931 labs from the failure population and fixes the
   ranking every dashboard inherits. Highest-value item on the page, and it is
   ours.
2. **Read access to ocpv01 and ocpv02.** 321 labs (244 + 77) are outside every
   number in this report because those clusters are not in
   `STARGATE_CLUSTERS`. Roughly 10% of the estate with no measurement at all.
3. **A rate limit that does not drop evidence.** 612 of 15,214 GeoLux
   deliveries failed in 12 hours, all HTTP 429 — investigations that never
   reached the store, so the 96 above is undercounted by an unknown margin.
4. **Review capacity for 3,074 investigations.** 1,281 hours of unconfirmed
   verdicts is the difference between a system that classifies and one whose
   classifications can be trusted in a stakeholder briefing.
5. **A resolution recorder that survives a refactor.** Zero rows for the top
   five classes and 21,313 NULL-TTR rows since 16 November means no TTR and no
   way to prove a remediation worked rather than the lab simply ending.

---

## Limits of this measurement

- Six clusters scanned; ocpv01 (244 labs) and ocpv02 (77) are absent.
  *(Update, later on 8 Dec: both clusters were onboarded after this measurement
  — durable scanner service accounts and the roster updated in all three
  places; see `docs/operating/config-log.md`. Their labs are in none of the numbers
  above, and will appear in the next window's measurement.)*
- Warn is excluded throughout: 70,333 warn evaluations across 3,551 labs, led
  by `guest_agent_not_connected` at 3,521 labs / 64,805 warns — that criterion
  is `required: false` in `rubrics/platform/vm-runtime-ready.yaml` and can
  never fail a lab.
- 26,315 indeterminate evaluations are excluded from the ranking.
- The 25-minute triage figure is an assumption, not a measurement.
- "Ended before the fail" is an ordering signature; a lab can also end because
  its demo ended.
- `failure_class` still carries comma-joined composite values; classes are
  split before counting, and 18 investigations this week still have composite
  strings, so investigation counts per class are approximate.
- All 96 investigations this week are unreviewed; verdicts are model output.
- 8 December is partial and excluded from the daily table.

## Reproducing

```bash
oc port-forward deploy/stargate-postgres 5432:5432 -n stargate &
export PGPASSWORD="$(oc get secret stargate-secrets -n stargate -o jsonpath='{.data.postgres-password}' | base64 -d)"
python3 -m scripts.top_failure_measurement --days 7 --top 10 \
  --database-url "postgresql://stargate@127.0.0.1:5432/stargate"
```

The script is SELECT-only and splits composite classes before grouping. The
lifecycle columns (recovered / ended / never up) come from the window queries
documented in *Method*; see the canvas of the same name for the charts.

An interactive version of this document (ranking tables, stacked lifecycle
chart, daily trend) lives at
`~/.cursor/projects/Users-jkershaw-Documents-StarGate/canvases/top-5-lab-failures.canvas.tsx`.
