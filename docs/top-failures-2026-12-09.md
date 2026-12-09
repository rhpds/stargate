# Top lab failure classes — measurement, 9 December 2026

**Window:** 2–9 December 2026 (7 days ending 09 Dec 20:20 UTC), plus all-time
history for lab ages.
**Scope:** the six scanned clusters (ocpv03, 04, 06, 07, 08, 09). ocpv01/02
were onboarded 8 December and are reported separately in the annexe — folding
a one-day-cluster into a seven-day ranking would dilute every class it has not
had time to accumulate.
**Supersedes:** `top-failures-2026-12-08.md`.
**Method:** `scripts/top_failure_measurement.py` plus the lifecycle and warm-up
queries described below. Every number comes from a SELECT; nothing was written
to the database.
**Forwardable copy:** [`top-failures-2026-12-09.html`](top-failures-2026-12-09.html)
— the same measurement with the collapse and warm-up charts inline. This
Markdown file is the source of truth; the HTML is for circulating.

---

## TL;DR

The 8 December ranking was wrong in a second way, and this one deflates most
of it.

That document correctly removed **teardown** — labs evaluated after they were
deleted — and reported five "real" classes led by `showroom_not_reachable`
(955 labs) and `service_has_no_endpoints` (785). The missing filter is
**warm-up**: labs evaluated before they finish provisioning. Lab namespaces
are swept within minutes of appearing, and Showroom converges at a p90 of
**26.6 minutes**. A lab that is still coming up is indistinguishable, on the
current evidence, from a lab that is broken.

Apply both filters and the ranking collapses:

| Rank | Class | Labs (raw) | Labs surviving both filters |
|---|---|---|---|
| 1 | `vmi_not_running` | 553 | **206** |
| 2 | `nested_api_not_ready` | 390 | **197** |
| 3 | `destroy_failed` | 95 | **92** |
| 4 | `unclassified` | 84 | **74** |
| 5 | `workshop_provision_failed` | 40 | **29** |
| — | `teardown_stuck` | 121 | 26 |
| — | `service_has_no_endpoints` | 982 | 18 |
| — | `namespace_missing` | 1,511 | 15 |
| — | `showroom_not_reachable` | 1,128 | **13** |
| — | `datavolume_not_ready` | 1,372 | 4 |
| — | `pods_not_ready` | 277 | 2 |
| — | `deployment_missing` | 302 | 1 |
| — | `service_missing` | 895 | 1 |

`showroom_not_reachable` was 955 labs in the last report and is **13** labs
that are neither starting nor ending. `deployment_missing` is 1. Three of the
five classes the 8 December document recommended acting on were 98–99%
observation artifact.

What is left splits three ways, and only two of them are ours to fix in a lab:

- **Real lab defects:** `vmi_not_running` (206) and `nested_api_not_ready`
  (197). Everything else with volume is below 100.
- **Control plane:** `destroy_failed` (92 subjects stuck 64–500 hours),
  `teardown_stuck` (26), `workshop_provision_failed` (29). These are RHPDS and
  Babylon failures wearing lab-shaped names.
- **Our own classification:** `unclassified` (74) is StarGate failing to
  classify, not a lab failing.

The single largest available improvement is therefore still not a fix to any
lab. It is teaching the rubric the difference between *not ready yet* and
*broken* — the mirror of the teardown fix, and the same class of error.

---

## Method, and what changed

The 8 December method is unchanged: rank by distinct labs, not events; count
`fail` only (`warn` cannot fail a lab and is reported separately); split
composite `failure_class` values on `,`.

Two filters are now applied to every lab that failed:

- **Teardown** — a passing evaluation for the lab exists, and the *last* pass
  is at or before the first fail of the class. The lab finished while the
  sweep was still running.
- **Warm-up** — the first fail of the class lands within **60 minutes** of the
  lab's first-ever evaluation. The lab was still provisioning.

60 minutes is not arbitrary: p90 of healthy convergence is 26.6 minutes
(below), so the window is more than twice the p90. The conclusion does not
depend on it — at 30 minutes, 60 minutes, 2 hours and 6 hours the surviving
counts are 17/13/12/11 for `showroom_not_reachable` and 211/206/198/130 for
`vmi_not_running`. See *Sensitivity*.

### Warm-up evidence

For the 7,092 labs first observed inside this window:

| Stage | Labs passing it | p50 to first pass | p90 to first pass |
|---|---|---|---|
| `route-ready` | 4,698 | 0.0 min | 24.3 min |
| `deployment-ready` | 4,664 | 0.0 min | 26.8 min |
| `showroom-healthy` | 4,662 | 0.0 min | 26.6 min |
| `vm-runtime-ready` | 2,777 | 0.0 min | 0.1 min |

Most labs pass at their first observation. The failures are the tail:

| Class | Failing labs | Failed before the stage ever passed | Failed within 60 min of first observation |
|---|---|---|---|
| `showroom_not_reachable` | 1,113 | 1,080 (97%) | 1,088 |
| `service_has_no_endpoints` | 965 | 918 (95%) | 932 |
| `deployment_missing` | 301 | 301 (100%) | 301 |
| `pods_not_ready` | 277 | 277 (100%) | 276 |
| `vmi_not_running` | 463 | 135 (29%) | 114 |
| `nested_api_not_ready` | 323 | 87 (27%) | 176 |

Read the last two rows against the first four. A VMI that fails has usually
already run successfully — 71% of VMI labs passed `vm-runtime-ready` before
they failed. A Showroom that fails has usually never passed at all. They are
different phenomena that the current model reports identically.

`deployment_missing` is the clearest case: **0 of 301** labs ever passed
`deployment-ready` before the class fired, and 209 of 302 went on to pass it
later. The Deployment was not missing. It did not exist yet.

### `service_has_no_endpoints` is largely a shadow of Showroom

966 of the 982 `service_has_no_endpoints` labs also fail
`showroom_not_reachable`; 978 labs have the two within an hour of each other;
only **16 labs** fail it in isolation. It is one condition reported twice.

Worse, the condition it reports is often not a defect. In **3,456 of 4,741**
failing evaluations (73%), a health probe in the same namespace returned
**HTTP 200** — something in the lab was serving. The criterion takes the last
`Endpoints` object it observed in list order, and the failure message's
endpoint count is a sum across the whole namespace, so "21 ready endpoints"
says nothing about the service that was checked. The collector's own comment
notes that labs ship routes whose backends the student creates; those are
healthy labs failing a criterion about a service nobody needs yet.

`showroom_not_reachable` is not a missing route either: **5,290 of 5,290**
failures are HTTP 503.

---

## The ranking, in full

Window 2–9 December, six clusters: 32,317 failing evaluations, 3,545 failing
labs out of 8,427 observed, 45 distinct classes.

Lab-level lifecycle for those 3,545 labs: **2,118 recovered**, **1,188 ended
before the fail**, **239 never came up**. Of the 1,188, 1,020 had their last
fail within an hour of their last pass.

Raw ranking by distinct labs, before any filter:

| # | Failure class | Labs | Fail evals | Ends after pass |
|---|---|---|---|---|
| 1 | `namespace_missing` | 1,511 | 4,651 | 96.3% |
| 2 | `datavolume_not_ready` | 1,372 | 2,470 | 91.5% |
| 3 | `showroom_not_reachable` | 1,128 | 5,228 | 7.8% |
| 4 | `service_has_no_endpoints` | 982 | 4,742 | 3.8% |
| 5 | `service_missing` | 895 | 997 | 96.0% |

After the two filters, only two lab-side classes retain volume:

### 1. `vmi_not_running` — 553 labs, 206 survive

The VirtualMachine exists; the VMI does not run. This is the one large class
that was already mostly real in the previous report and it still is: 71% of
these labs ran successfully before failing, so it is a regression, not a slow
start.

| Cluster | Labs | Occurrences | Fails per lab |
|---|---|---|---|
| ocpv03 | 186 | 472 | 2.5 |
| ocpv08 | 103 | 1,130 | 11.0 |
| ocpv06 | 81 | 432 | 5.3 |
| ocpv07 | 63 | 152 | 2.4 |
| ocpv04 | 61 | 198 | 3.2 |
| ocpv09 | 59 | 650 | 11.0 |
| ocpv01 | 16 | 57 | 3.6 |
| ocpv02 | 5 | 11 | 2.2 |

The spread matters more than the total. On ocpv03 each affected lab fails a
couple of times and recovers; on ocpv08 and ocpv09 the same labs fail eleven
times, which is a VM stuck, not a VM slow. ocpv03 and ocpv08/09 are different
problems with the same name.

The evidence does not say *why*: the evaluation records only
`vmi_running: false`. It carries no virt-launcher pod phase, no VMI
condition, no events, no node, no quota state. Six clusters' worth of VMI
failures and the reason is a single boolean.

### 2. `nested_api_not_ready` — 390 labs, 197 survive

The nested cluster's API never becomes reachable. Detection began 3 December,
so this is a six-day baseline, not a stable rate. It is also the most
threshold-sensitive class here — 299 labs at 30 minutes, 197 at 60, 167 at 2
hours — because nested installation is genuinely slower than the rest of the
lab. Treat the number as provisional until the class has a full month.

Spread across all six clusters plus ocpv01, led by ocpv03 (126 labs).

### 3. `destroy_failed` — 95 subjects, 92 survive

AnarchySubjects stuck in `destroy-failed` for **64 to 500 hours**. Not a lab
readiness class: these are RHPDS `agd-v2.*` and `ibm.sandbox-ibm.*` subjects,
outside the eight lab clusters, with `cluster_name = unknown`. They are
counted as failures on every sweep, so 95 stuck subjects produce a steady
stream of events indefinitely.

This is the D5 blocker in measurement form: without AAP payload access
StarGate can see that teardown failed and cannot see why.

### 4. `unclassified` — 84 labs, 74 survive

StarGate could not classify the evidence. 65 of the 84 labs have an empty
`cluster_name` and 1,589 occurrences carry no `sub_class` at all. This is a
defect in the classifier, not in a lab, and it should not appear in a ranking
of lab failure classes at all.

### 5. `workshop_provision_failed` — 40 labs, 29 survive

All 40 on `cluster_name = babylon`, 81 occurrences. Provisioning failed in the
control plane. Seeing why needs the Babylon payload StarGate cannot currently
read (D5).

`teardown_stuck` (121 labs, 26 surviving) belongs here too.

---

## Sensitivity

Surviving labs after the teardown filter and a warm-up window of the stated
length. Every row is one query over the same window.

| Class | 30 min | 60 min | 2 h | 6 h |
|---|---|---|---|---|
| `vmi_not_running` | 211 | 206 | 198 | 130 |
| `nested_api_not_ready` | 299 | 197 | 167 | 146 |
| `destroy_failed` | 92 | 92 | 92 | 92 |
| `unclassified` | 74 | 74 | 74 | 74 |
| `workshop_provision_failed` | 29 | 29 | 29 | 29 |
| `teardown_stuck` | 26 | 26 | 26 | 26 |
| `service_has_no_endpoints` | 22 | 18 | 17 | 17 |
| `namespace_missing` | 18 | 15 | 13 | 12 |
| `showroom_not_reachable` | 17 | 13 | 12 | 11 |
| `datavolume_not_ready` | 17 | 4 | 3 | 2 |
| `pods_not_ready` | 8 | 2 | 1 | 1 |
| `deployment_missing` | 1 | 1 | 1 | 0 |
| `service_missing` | 1 | 1 | 0 | 0 |

The classes that were artifacts stay artifacts at every threshold. The classes
that survive are stable except `nested_api_not_ready`, which is the one
judgement call in this document.

---

## Reconciling with the 8 December numbers

The previous document reported 3,099 failing labs with 931 whose last fail
came within an hour of their last pass. This document reports 3,545 and
1,020. Both are correct measurements of different things:

| | 8 December doc | 9 December doc |
|---|---|---|
| Window | 1–8 Dec | 2–9 Dec |
| Failing labs | 3,099 | 3,545 |
| Recovered | 1,783 | 2,118 |
| Ended after passing | 1,066 | 1,188 |
| Never came up | 250 | 239 |
| "Ended" predicate | last fail within 1 h of last pass | any fail at or after last pass |
| "Ended" count | 931 | 1,188 (1,020 within 1 h) |

Two things move the number. The windows differ by a day, and lab populations
turn over completely in that time — **7,092 labs were first observed inside
this seven-day window alone** — so a like-for-like comparison is not possible.
And the predicates differ: "within an hour" is a strictly smaller set than
"any fail at or after the last pass" (1,020 vs 1,188 in this window, the same
relationship as 931 vs 1,066 in the last).

Neither figure is wrong. The 8 December number is a lower bound on the same
phenomenon, measured with a tighter predicate over an earlier window.

One number in the 8 December document is wrong and worth naming: it reported
**median recovery** of 4–17 hours per class. That was computed as last
observed pass minus first fail, which is bounded below by how long the lab
stayed in the window — not by how long it took to heal. There is no MTTR
anywhere in this data: `ttr_seconds` is NULL in all 21,313 `reclaimed`
resolution records since 16 November. Recovery times should be read as "still
passing at the end of its life", not "healed in N hours".

---

## Annexe — ocpv01 and ocpv02, first two days

Onboarded 8 December. A 2-day window, 579 failing evaluations, 125 failing
labs, 18 classes. Reported for visibility only — it is not comparable to the
table above and must not be added to it.

| # | Class | Labs | Fail evals |
|---|---|---|---|
| 1 | `namespace_missing` | 75 | 177 |
| 2 | `datavolume_not_ready` | 61 | 98 |
| 3 | `vmi_not_running` | 20 | 67 |
| 4 | `showroom_not_reachable` | 18 | 66 |
| 5 | `service_missing` | 17 | 18 |
| 6 | `nested_api_not_ready` | 16 | 21 |
| 7 | `service_has_no_endpoints` | 15 | 63 |
| 8 | `pods_not_ready` | 3 | 4 |
| 9 | `datavolume_failed` | 3 | 3 |
| 10 | `ansible_playbook_bug` | 2 | 4 |

The mix differs from the six-cluster ranking — VMI is third here and Showroom
fourth — but with two days of data and 125 labs, that is within noise. The
warm-up filter cannot be applied meaningfully yet: nearly every lab in this
window was born inside it, so warm-up and population are the same set.

---

## Limits of this measurement

- **`born_at` is first observation, not creation.** A lab created an hour
  before its first sweep looks younger than it is, and its early failures are
  counted as real. The bias is small (p50 from first observation to first pass
  is 0.0 minutes, so sweeps usually start immediately) but it runs in the
  direction of *over*-counting real defects, not under.
- **"Survives" is not "is a defect".** A genuine fault in a lab's first hour
  is filtered out with the warm-up tail. The surviving counts are a lower
  bound on real defects, and the largest class may be under-reported.
- **Warm-up and teardown are not the only lifecycle states.** A lab can be
  paused, or mid-reconfiguration. Neither has a signature in this data.
- **Cluster attribution is absent where it matters most.** `destroy_failed`,
  `teardown_stuck` and `workshop_provision_failed` report `unknown` or
  `babylon`; `unclassified` is empty for 65 of 84 labs. Cluster spread is
  meaningless for those classes.
- **No TTR.** `ttr_seconds` is NULL in all 21,313 `reclaimed` records since
  16 November. Nothing here says how long a failure lasted, only that a lab
  was passing at some point and failing at another.
- **`resolution_records` has zero rows for any class in this ranking**, and
  `stargate_remediated` has never fired. Detection is the whole of StarGate's
  contribution to these numbers today.

---

## Reproducing

```bash
# ranking, three clusters' worth of labs excluded for the annexe
python3 -m scripts.top_failure_measurement --days 7 --top 15 \
  --exclude-cluster ocpv01 --exclude-cluster ocpv02

# the annexe, on its own window
python3 -m scripts.top_failure_measurement --days 2 --top 10 \
  --cluster ocpv01 --cluster ocpv02
```

The lifecycle and warm-up queries are in the commands used to produce the
tables and are listed with the remediation suggestions in
`remediation-suggestions-2026-12-09.md`, because a suggestion without its
measurement is a guess.

Two fixes landed in the script while producing this document, both worth
knowing about:

- `--cluster` was bounded as a parameter instead of spliced into the SQL, so
  the summary line reported zeros while the ranking below it was computed from
  the same rows. Every cluster-restricted run before 9 December, including the
  `--cluster ocpv04` example in the previous document, has a bogus summary
  line.
- `--cluster` is now repeatable and `--exclude-cluster` exists, so the
  six-cluster ranking and the two-cluster annexe come from one tool rather
  than from a hand-edited query.
