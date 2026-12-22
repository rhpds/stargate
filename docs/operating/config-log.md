# Config log

Config changes are not releases (see `docs/operating/config-management.md`): a
ConfigMap/Secret edit or an `oc set env` costs no build and no new image, so it
may happen any day — but it has to be written down. This is that record. Image
rebuilds and rollouts to a new digest still belong in the Friday process.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 2026-11-21 ~05:50 | `deploy/stargate-scheduler`, `STARGATE_CLUSTERS` | `ocpv05,ocpv06,ocpv07,ocpv08,ocpv09` → `ocpv03,ocpv06,ocpv07,ocpv08,ocpv09` | `ocpv05`'s API host no longer resolves (`api.ocpv05.dal10.infra.demo.redhat.com: no such host`) and it had not been scanned since 2026-10-21. `ocpv03` is alive — 162 namespaces, 47 of them live `sandbox-*` labs — and had not been scanned since 2026-11-02. | `oc set env deploy/stargate-scheduler -n stargate STARGATE_CLUSTERS='{"ocpv05":"kubeconfig-ocpv05","ocpv06":"kubeconfig-ocpv06","ocpv07":"kubeconfig-ocpv07","ocpv08":"kubeconfig-ocpv08","ocpv09":"kubeconfig-ocpv09"}'` |
| 2026-11-21 ~05:53 | `deploy/stargate-scheduler`, container `scheduler`, `command` / `args` | `--clusters ocpv05,...` → `--clusters ocpv03,ocpv06,ocpv07,ocpv08,ocpv09`; `command` reduced to `["python3","-m","cli.scheduler"]` so the flags live only in `args` | The env change alone did nothing. `--clusters` is intersected with `STARGATE_CLUSTERS` and unknown names were dropped without a word, so `ocpv03` never started and the scheduler still reported `Clusters: 4`. Verified after the fix: `Clusters: 5`, `Started: ocpv03, ocpv06, ocpv07, ocpv08, ocpv09`, and `ocpv03` evaluations resumed within a minute. | Restore the previous `command` / `args` from the Deployment revision history. |

## Not a release

No image was rebuilt and no rollout to a new digest happened. The pod restarts
above are ordinary config-induced rolling restarts.

## 2026-11-23 — an out-of-band release, and a data repair

The opposite of everything above: two images were rebuilt and both Deployments
rolled to new digests on a Monday. It was explicitly approved, and it is
recorded here because the Friday rule is the only reason it needs recording.
The data repair in the third row has no other home.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 15:05 | `main` | `#161` squash-merged as `6e2720b` | Two write-path defects, both invisible until `#157` began logging lost writes. `runs.namespace` held the temp-dir basename (`sg-ocpv03-_44upomh`) instead of the lab, and two namespaces of the same family collected in the same second produced one `run_id`, so the second POST hit the 409 existence check and its whole evaluation was discarded. Measured just before the fix: **468 of 468** tier-3 rows in the last hour misnamed, 932 drops in 44 h (~21/hour, ~3,250 stage evaluations), still climbing. | `git revert 6e2720b` |
| ~15:10 | `deploy/stargate-api`, `deploy/stargate-scheduler` | Images re-pinned by digest: api `6aa9ffb8…`→`04cbfe69…`, scanner `c6b4a40e…`→`1b5a4b72…`. API rolled first, deliberately. | API first because the new `build_run_id` digests whatever namespace the caller sends — collisions stop before the scanner change lands. Both built from a clean `git archive 6e2720b` via `oc start-build --from-dir`, so the images provably match the merge commit. Scheduler `command`/`args` preserved verbatim. | `oc set image deploy/stargate-api -n stargate api=…stargate-api@sha256:6aa9ffb8a64a3374ec053617235f346b9ef0882bfed98a894e501d49bf09a570` and `oc set image deploy/stargate-scheduler -n stargate scheduler=…stargate-scanner@sha256:c6b4a40eda7fd1ca4f56104710bd2af6f94b15cf329857c07f46c02e8e4bdb96` |
| ~15:22 | `runs` table | `namespace := lab_code` for **550,155** tier-3 rows, single transaction, with an undo table `runs_ns_backfill_20261123` written in the same commit | The `sg-*` values are random and unrecoverable once overwritten, so the old value was captured rather than trusting a restore. Excluded by design: 43,923 tier-1 `scheduler` and 200 `credential-replication` rows, whose `namespace` genuinely is the cluster; and 6,219 rows with no recoverable namespace (`lab_code` of `ocp4-*`, `showroom-*`, `guid:*`, or null). | `UPDATE runs r SET namespace=b.old_namespace FROM runs_ns_backfill_20261123 b WHERE r.run_id=b.run_id;` |

Verified after the rollout, not inferred: the deployed scanner accepts
`--namespace`, the deployed API returns distinct run ids for two labs of one
demo in the same second, and every tier-3 row since the fix has
`namespace = lab_code` with zero 409s and zero errors in the new pod.

`scripts/deploy.sh` would have been a silent no-op here: it ends in
`oc rollout restart`, which does nothing against a digest-pinned Deployment.

Also merged at 15:41 on 2026-11-23, **not built**: `#162` `87391e1`, `#163`
`9a8d87e`, `#164` `227eea3`, `#165` `1e46bb4`. They change no running
deployment; they join the Friday build.

## 2026-11-23 ~18:56 — the scheduler was throttled, not slow

The cadence work so far (`#167`) had been reasoning about collector code and
batch size. The cgroup said the limit was neither.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~18:56 | `deploy/stargate-scheduler`, container `scheduler`, `resources` | requests `cpu: 500m` → `1`; limits `cpu: 1` → `3`; memory unchanged (requests `1Gi`, limits `2Gi`) | `/sys/fs/cgroup/cpu.stat` in the pod showed **89,823 of 118,206 CFS periods throttled (76%)**, `throttled_usec` 88,093 CPU-seconds (~24.5 CPU-hours) of running time lost, with usage pinned at 973m of a 1000m limit. Tier-3 collection is serial in-process, so a 1-CPU ceiling was the collection rate. The node was not the constraint: `ocp-infra01-worker03` has 95,500m allocatable and was 10% CPU-busy. | `oc set resources deploy/stargate-scheduler -n stargate --limits=cpu=1,memory=2Gi --requests=cpu=500m,memory=1Gi` |

The pod restarted at 18:55:50Z (`stargate-scheduler-85f89cfb45-7mgb7`); image,
`command`, and `args` were untouched, so this is a rollout of the same digest
`sha256:1b5a4b72…`.

Measured after, not inferred:

- Throttling since the restart: 1,633 of 7,189 periods (22.7%), and 213 of 609
  periods (35%) in a 60 s window taken mid-batch — the steady state moves with
  the scan phase, and 35% is the honest in-burst figure, not the 11.9% read in
  the first minutes.
- Per-lab collection cost `c = span/(n−1)` over tier-3 batches from `runs`
  (batch split at gaps > 120 s, `n ≥ 5`), same-day windows before and after the
  restart:

  | Cluster | `c` before | `c` after | avg batch span before → after |
  |---|---|---|---|
  | ocpv03 | 19.7 s | 9.6 s | 467 s → 180 s |
  | ocpv06 | 31.2 s | 13.7 s | 749 s → 305 s |
  | ocpv07 | 33.8 s | 17.1 s | 783 s → 285 s |
  | ocpv08 | 32.9 s | 15.6 s | 791 s → 275 s |
  | ocpv09 | 31.2 s | 16.1 s | 748 s → 262 s |

- The write path survived the restart: every tier-3 row since has
  `namespace = lab_code`.

`#169` carries the same numbers into `deploy/helm/stargate/values.yaml` so the
chart stops asking for the CPU that caused this. That chart change is **not**
the deploy path — the `stargate` Helm release has been `failed` since revision 7
and its image refs are `:latest` while the live Deployments are digest-pinned,
so a `helm upgrade` would unpin them. The live change above was made with
`oc set resources` and is the record of what is actually running.

## 2026-11-23 ~19:31 — tier-3 batch 25 → 50, and what it cost tier 1

`#167`'s lever table predicted 1,181 s cadence and 2.4 h on ocpv07 from this
change, as arithmetic on measured quantities. It was run live to replace the
arithmetic with a measurement. The measurement agrees with the arithmetic and
disagrees with the framing: the sweep did shorten, and the price was paid by
tier 1, because both run inside the same loop.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~19:31 | `deploy/stargate-scheduler`, container `scheduler`, `args` | `--batch 25` → `50` (JSON patch on `args/12`, preceded by a `test` op so a moved index cannot silently rewrite a different flag) | After the CPU change, `c` is 9.6–18.3 s and the fixed 300 s sleep is ~40% of the cycle, which makes batch size a real lever again where it had been a weak one at `c = 16–27 s` (`#167`). Predictions: 1,181 s cadence, 2.4 h on ocpv07. | `oc patch deploy stargate-scheduler -n stargate --type=json -p '[{"op":"replace","path":"/spec/template/spec/containers/0/args/12","value":"25"}]'` |
| ~20:25 | same | `--batch 50` → `25` | Measured below: it reaches 2.5 h, not 2 h, and takes tier 1 from 744 s to 1,218 s on ocpv07 — node metrics read once every 20 minutes against a 300 s target. It buys a freshness the target does not accept, with a cost the target does not allow. The structural fix is `#171`, not a bigger batch. | re-apply the row above |

Pod `stargate-scheduler-698d54d6cc-lsfvz` on `ocp-infra01-worker01`, started
19:31:16Z. Image, resources, and `command` untouched: same digest
`sha256:1b5a4b72…`. The restart also reset tier-1 continuity, which is why the
tick timestamps below begin here.

Two consequences of measuring on this digest rather than on the Friday build,
both of which bound what the numbers mean:

- The rotation policy under test is the **pre-`#164`** one. `#162`–`#165` are
  merged and not built, so the namespace-selection starvation fix is not in this
  pod. Batch size and tick shape are unaffected; which namespaces make up a
  batch is not.
- `#165`'s overrun warning is not in this image either, so the log is silent
  about cadence by construction. Every timing below is derived from `runs`, and
  the absence of a warning in `oc logs` is not evidence that the gate found
  nothing — the gate is not running.

Measured 19:31–20:24Z, two full batches on every cluster (`runs`, batches split
at gaps > 120 s; `c = span/(n−1)` over the completed batches only, since an
in-flight batch drags the average down):

| Cluster | batch `n` | spans | `c` | start-to-start | namespaces/h | sweep |
|---|---|---|---|---|---|---|
| ocpv03 | 30 (whole cluster) | 298, 275, 322, 270 | 10.4 s | 615 / 893 s | ~176 | 62 ns → 0.35 h |
| ocpv06 | 50 | 776, 750 | 15.6 s | 1,096 s | 164 | 320 ns → 1.95 h |
| ocpv07 | 50 | 899, 882 | 18.2 s | 1,225 s | 147 | 370 ns → 2.52 h |
| ocpv08 | 50 | 775, 807 | 16.1 s | 1,102 s | 163 | 329 ns → 2.02 h |
| ocpv09 | 50 | 757, 734 | 15.2 s | 1,075 s | 167 | 249 ns → 1.49 h |

ocpv07 predicted 1,225 s against 1,181 s of arithmetic — close enough that the
model holds. Four of five clusters come to roughly 2 h or better; **ocpv07 does
not**, and it is the largest, so the one cluster that matters most is the one
the change does not fix. ocpv03's two cadences are the interval-gate
quantisation again: its tick period is 555 s, below `TIER3_INTERVAL=600`, so
tier 3 skips a tick and alternates between 615 s and 893 s.

The cost, and it is not a side note:

| Cluster | tier-1 period, batch 25 | tier-1 period, batch 50 | vs the 300 s target |
|---|---|---|---|
| ocpv03 | 305 / 591 s | 635 s | 2.1× |
| ocpv06 | ~473 s | 1,094 s | 3.6× |
| ocpv07 | 744 s | 1,218 s | 4.1× |
| ocpv08 | ~503 s | 1,128 s | 3.8× |
| ocpv09 | ~487 s | 1,082 s | 3.6× |

The tick that carried a batch cost the batch plus the sleep: on ocpv07 the batch
was 918 s of work and the period came out at 1,218 s. A 50-namespace batch is
not free; its cost moved out of tier 3's cadence and into tier 1's period, where
nothing was watching for it.

CPU pressure rose with it: **42.5% of CFS periods throttled** in a mid-batch
60 s window (35% at batch 25), and `c` moved from 17.1 s to 18.2 s on ocpv07.
3 CPUs absorbed batch 25 with margin; batch 50 is leaning on it.

The write path survived: 390 of 390 tier-3 rows since the restart have
`namespace = lab_code`.

**What this settles.** Batch size is a lever, and it is the wrong one: it trades
tier-3 freshness against tier-1 freshness inside a loop where tier 3 should not
be. `#171` (`--tier3-independent`) takes the batch out of the tier-1 tick and
takes the 300 s sleep out of the tier-3 cadence, which is the only arrangement
in which both can meet their own targets. At the measured `c` a
25-namespace batch is ~455 s, so `max(TIER3_INTERVAL=300, 455)` is 455 s, which
puts ocpv07 at ~1.9 h — while tier 1 returns to ~305 s, because the sleep is
suddenly the only thing in the tick again.

## 2026-11-23 ~20:57 — the second release of the day, and the cadence change

Explicitly approved out of band ("merge and build and deploy the release"), like
the 15:05 one above, and recorded here for the same reason: the Friday rule is
the only reason it needs recording. `#166`–`#172` squash-merged into `main` at
`b681105`, and both images were rebuilt from that tree as **binary** builds
(`stargate-api-353`, `stargate-scanner-50`; `oc get build … -o json` reports
`source.type: Binary`, i.e. `oc start-build --from-dir`). Worth stating plainly:
OpenShift records **no git commit** for a binary build, so the link from digest
to commit is the tree that was sent, not a recorded sha. The 15:05 entry above
says "provably match the merge commit" — the digests are provable, the commit is
not, and the same caveat applies to these two.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 20:57 | builds | `stargate-api-353` → api `sha256:e6745fe6…`, `stargate-scanner-50` → scanner `sha256:c3a8c508…` | Seven merged PRs: `#166` this file for the 15:05 deploy, `#167`/`#170` fleet-inventory and snapshot completeness, `#168` one cluster registry, `#169` scheduler CPU limit in the chart, `#171` `--tier3-independent`, `#172` external-evidence attribution. | rebuild from `git archive 6e2720b` (see the 15:05 rows) |
| 20:59 | `deploy/stargate-api` | `sha256:04cbfe69…` → `sha256:e6745fe6…`, API first; pods `stargate-api-5454bd8496-*` | API first, as at 15:05: the new image is the one that accepts what the new scanner sends. `rollout status` completed before the scanner was touched. | `oc rollout undo deploy/stargate-api -n stargate` — the previous revision is api `sha256:04cbfe69…`. The full previous digest is not recorded in this file; read it from `oc rollout history` or the `stargate-api` ImageStream before undoing, not from a truncation. |
| 21:00 | `deploy/stargate-scheduler`, container `scheduler` | image `sha256:1b5a4b72…` → `sha256:c3a8c508…` **and** `args` `--batch 25` (tier 3 inside the tier-1 tick) → `--tier1 300 --tier2 900 --tier3 300 --batch 25 --tier3-independent`, in one JSON patch | `#171`. Batch size was measured and rejected earlier the same day (previous section): the batch was never the problem, its *placement* in the tier-1 tick was. Tier 3 now runs on its own thread so the 300 s sleep stays in tier 1 where it belongs. Image and args in **one** patch so the flag never runs against an image that does not know it. | `oc rollout undo deploy/stargate-scheduler -n stargate` — previous revision is image `sha256:1b5a4b72…` with the pre-`#171` args |
| 21:13 | `deploy/stargate-scheduler`, container `scheduler`, `limits.cpu` | `3` → `5`; pod `stargate-scheduler-944cc98cd-zsscm` | `#169` is the chart half; the live half is this. An independent tier-3 thread reads the same cluster more often, and the 3-CPU pod was at **50.9%** of CFS periods throttled. Cumulative since the restart at 21:13: `nr_throttled` 8,414 of 63,798 `nr_periods` — **13.2%**. | `oc set resources deploy/stargate-scheduler -n stargate --limits=cpu=3 -c scheduler` |

Each row leaves a ReplicaSet behind, so the times above are the deployment's own
record rather than recollection — `oc get rs -n stargate -o
custom-columns=…,CREATED:…,IMAGE:…,CPU:…`:

| ReplicaSet | created | image | CPU limit |
|---|---|---|---|
| `stargate-api-5454bd8496` | 20:59:39Z | `e6745fe6…` | 1 |
| `stargate-scheduler-599dffdfcd` | 21:00:34Z | `c3a8c508…` | **3** |
| `stargate-scheduler-944cc98cd` | 21:13:18Z | `c3a8c508…` | **5** |

The middle row is why image+args and the CPU limit are separate rows and not one
patch: at 21:00 the flag went live on three CPUs, and 13 minutes later the limit
changed under it. That 13-minute window is the "flag, still 3 CPU" line in the
fleet measurements below — the configuration that throttled 50.9% of CFS periods
— so it is recorded rather than quietly folded into one row.

Flags and CPU limit are **one change**, not two. `--tier3-independent` gives the
batch its own thread, but both threads draw on the same CFS quota: at 3 CPUs the
new thread would simply take the periods tier 1 used to get, moving the
throttling rather than removing it. The reasoning is in
`docs/operating/cluster-fleet.md`, "The real limit is CPU, not code" — the flag without the
limit is not half a fix, it is a regression waiting for a busy hour.

Verified after the rollout, not inferred: the running pod carries the digest
above with 0 restarts and the args shown, and tier 1 is back inside its target
on every cluster — median `cluster-health` tick period since the 21:13 restart,
from `stages` joined to `runs`:

| Cluster | ticks | median period |
|---|---|---|
| ocpv03 | 39 | 303 s |
| ocpv06 | 39 | 305 s |
| ocpv07 | 39 | 306 s |
| ocpv08 | 39 | 305 s |
| ocpv09 | 39 | 305 s |

The same reading before the change was **744 s on ocpv07** and 1,218 s at batch
50. Tier 3 also runs: 4,060 tier-3 runs since the restart, every one with
`namespace = lab_code`, so the `#161` write-path fix survived the rebuild.

## 2026-11-24 ~16:15 — sixteen PRs in one release, and the first scraped metrics

Approved out of band again (Tuesday, not Friday), because the queue had grown to
sixteen reviewed PRs and the freshness work is only true once deployed. All
sixteen merged through GitHub — no direct push to `main` — and `main` is
`c8cf85e`. Two had real conflicts, both resolved rather than force-merged:
`#177` kept main's freshly measured 3-CPU/5-CPU rows and inserted its own
"How the sweep is watched" after them, and `#176`/`#177` both appended a `##`
section before `## CORS` in `docs/operating/configuration.md`, so both survive.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 16:12 | build `stargate-api-354` | api `sha256:e6745fe6…` → `sha256:4c7781a6…` | Built from a clean `git archive c8cf85e` via `oc start-build --from-dir` (Binary source, like 353/50 — OpenShift records no commit for a binary build, so the link is the tree sent, not a stored sha). Contains `#177` freshness, `#178` oldest-first tier-3, `#181` run closing, `#183` fresh-install bootstrap, `#184` API CPU, `#185` rotation-sync refusal, `#187` argv-only pipes, `#188` docs. | rebuild from `git archive c8cf85e`; previous digest is api `e6745fe6…` (build 353) |
| 16:15 | `deploy/stargate-api` | image → `sha256:4c7781a6…` **and** `limits.cpu` `1` → `2` (`-c api`), in one rollout; ReplicaSet `stargate-api-7864db88b` | `#184`. The 1-CPU pod was throttled in **18.5% / 14.2%** of CFS periods (two replicas) while averaging 0.70 cores, which is what pushed `/evaluate` past the scanner's 10 s client timeout and orphaned the runs `#181` now closes. API first, as always. | `oc set image deploy/stargate-api -n stargate api=…stargate-api@sha256:e6745fe6e9e9ad7d4f56269c4956271eca33fc862e9bd25a6acec4822235383d` and `oc set resources deploy/stargate-api -n stargate -c api --limits=cpu=1` |
| 16:15 | `runs` table | `alembic_version` `r9a0b1c2d3e4` → `s0b1c2d3e4f5`; index `idx_runs_namespace_started_at` created | `#182`, applied by `init_db()` on API startup rather than by hand — the first release to use that path. Plain transactional `CREATE INDEX` (not `CONCURRENTLY`) on 627,567 rows / 323 MB; holds a SHARE lock for ~3 s, which blocks writes but not reads, and `runs` gains ~14 rows/min. The freshness probe measured 1,501 ms without it and 64.0 ms with it. | `DROP INDEX idx_runs_namespace_started_at; UPDATE alembic_version SET version_num='r9a0b1c2d3e4';` |
| 16:18 | `deploy/stargate-scheduler` | scanner `sha256:c3a8c508…` → `sha256:c0b38474…`; ReplicaSet `stargate-scheduler-64c8778f85` | Build `stargate-scanner-51`. `args` and `limits.cpu: 5` were left untouched by the patch and verified after: `--clusters ocpv03,ocpv06,ocpv07,ocpv08,ocpv09 --api-url … --no-babylon --tier1 300 --tier2 900 --tier3 300 --batch 25 --tier3-independent`. | `oc set image deploy/stargate-scheduler -n stargate scheduler=…stargate-scanner@sha256:c3a8c508af79ace347dfdf7743a2c8dcf2ecb3d912f8115d88241a8aaa4c42eb` |
| 16:21 | `svc/stargate-api` label, `servicemonitor/stargate-api`, `prometheusrule/stargate-alerts` | Service gained `app: stargate-api`; the two monitoring objects created | `#180`. Nothing had ever scraped StarGate: 356 `stargate_*` samples sat on `:8090/metrics` with no reader, and the cluster's `Default`/`Watchdog`/`Critical` receivers had zero integrations. Applied surgically from a digest-pinned `helm template` rather than by a full `helm upgrade`, because the release (see below) is stale. | `oc delete servicemonitor stargate-api prometheusrule stargate-alerts -n stargate` and `oc label svc stargate-api app-` |

Verified after the rollout, not inferred: both API pods are on `4c7781a6…` with
0 restarts at a 2-CPU limit, `/health` returns 200 with `tier3: ok`, the
migration log reads `Running upgrade r9a0b1c2d3e4 -> s0b1c2d3e4f5` with no error,
and the scheduler is on `c0b38474…` with the args and 5-CPU limit above and its
first tier-1 tick inside 60 s. The freshness signal is live and green — sweep age
per cluster against the 7,200 s target:

| Cluster | live namespaces | never scanned | sweep age |
|---|---|---|---|
| ocpv03 | 35 | 0 | 366 s |
| ocpv06 | 255 | 0 | 6,350 s |
| ocpv07 | 248 | 6 | 6,556 s |
| ocpv08 | 231 | 4 | ~5,900 s |
| ocpv09 | 237 | 4 | ~5,500 s |

And Prometheus now has the target: `up{job="stargate-api"}` is `1` for both
pods from `openshift-user-workload-monitoring/user-workload`, with
`stargate_tier3_*` labelled by cluster. The ServiceMonitor only matches because
the Service gained the `app` label it had never carried; the old Service had
none, so a ServiceMonitor alone would have selected nothing.

Three things this release did **not** fix, stated because they are the kind that
look fixed from a dashboard:

- The 495 rows still in `running` (oldest 2026-11-19) are the accumulated leak.
  `#181` stops new ones being orphaned; it does not sweep history. Five of them
  are from this rollout's own 16:00Z window — an API restart cuts in-flight
  `/evaluate` calls, which is the same failure shape at a smaller scale.
- The Helm release `stargate` is still revision 7, status **failed**, dated
  2026-07-17, with July values (`tier3: 3600`, a fleet that includes
  `ocpv-infra01/02` and `ocp-us-east-1`, `:latest` images). Everything since has
  been applied with `oc set image` / `oc set resources` / `oc patch`. A blind
  `helm upgrade` would therefore revert this section. `values-infra01.yaml` is
  now digest-pinned to prevent that, but the release still needs reconciling on
  a Friday, together with `oauth.cookieSecret`, which `values-infra01.yaml` does
  not carry even though the templates mount it.
- `stargate-beat` and `stargate-worker` still reference api `7d3e51fc…` at 0
  replicas. Scaling either up would run a pre-`#181`, pre-`#184` image.

## 2026-11-24 ~22:50 — the investigation feedback loop, and a verdict backfill

Approved out of band again (Tuesday, not Friday). `main` is `3d3ef9f`. This
release carries `#190` and `#191`: `#190` fixes verdict extraction, rolls
`cost_estimate` into the run detail, adds `evidence_sufficient` to
`trust_dimensions`, and closes the timeout race between `as_completed` and the
stuck sweeper; `#191` adds `scripts/backfill_investigation_verdicts.py` and the
`COPY scripts/ scripts/` line the image needs to ship it.

The defect being repaired is narrow and worth stating exactly. The agent's
dominant output shape is

```
### 6. Verdict

> **TRANSIENT**
```

and the old extractor required the verdict word to be adjacent to "Verdict" via
`[:\s*]`, which the blank line and blockquote defeat. 563 of 848 null-verdict
rows mention "verdict" in that blockquote form; only 34 matched the old regex.
Everything downstream of the verdict — learned suppression (three `TRANSIENT`),
tri-state reporting, the Slack transient filter — was blind for those rows.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 22:48 | builds `stargate-api-355`, `stargate-scanner-52` | api `sha256:4c7781a6…` → `sha256:89d66ee5…` (102 s); scanner `sha256:c0b38474…` → `sha256:8b2b3860…` (52 s) | Both from a clean `git archive 3d3ef9f` via `oc start-build --from-dir` (Binary source, as with 353/50 — no commit is recorded for a binary build, so the digest proves the tree sent, not a stored sha). | rebuild from `git archive 3d3ef9f`; previous digests api `4c7781a6…` (355's predecessor) and scanner `c0b38474…` |
| 22:50 | `deploy/stargate-api` | image → `sha256:89d66ee5…`, revision 556 → 557, ReplicaSet `stargate-api-68cf8c67cb`; `limits.cpu: 2` and the `oauth-proxy` sidecar (100m/128Mi) left untouched | `#190` + `#191`. API first, as always. | `oc set image deploy/stargate-api -n stargate api=…stargate-api@sha256:4c7781a692eb32cdcf7be3c95c1ec8990c3dbf8fa9232cd048a406c9c538f8da` |
| 22:51 | `deploy/stargate-scheduler` | scanner `sha256:c0b38474…` → `sha256:8b2b3860…`, revision 63 → 64 | Build 52. `args` and `limits.cpu: 5` were not part of the patch and were verified after. | `oc set image deploy/stargate-scheduler -n stargate scheduler=…stargate-scanner@sha256:c0b38474b874792cc8438682e35dfc91bf884f20f7f444a58fcfd0a2c744a518` |
| 22:52 | `investigations.trust_dimensions` | 1,100 rows written (899 `verdict`, 979 `evidence_sufficient`, 0 `confidence`); rollback record `/tmp/verdicts.jsonl`, 1,100 lines, md5 `a9261778debacb85d3b902f024025482` | `#191`, run inside the new API pod (the image is the only place the script exists). Data-only: no workload restarted, no schema touched. | replay the rollback JSONL; each line carries `id`, `job_id`, `before`, `after` |

The backfill is deliberately narrow: only rows with **no** verdict are examined
at all, a populated field is never overwritten, and a row whose analysis
contains no verdict stays null. Dry run first (1,100 changes predicted), then
`--apply`, then `--apply` again, which reported `0 changed` — idempotent. The
arithmetic closes on a single run:

| Verdict | before | after | Δ |
|---|---|---|---|
| TRANSIENT | 822 | 1,502 | +680 |
| ACTIONABLE | 704 | 913 | +209 |
| UNKNOWN | 29 | 39 | +10 |
| null | 1,261 | 362 | −899 |

Verified after the rollout, not inferred: both API pods are on `89d66ee5…` with
0 restarts, `/health` is 200 with every component `ok` (`api`, `database`,
`scanners`, `llm`, `executor_kubeconfig`, `sandbox_api`), `init_db()` found
`alembic_version` already at `s0b1c2d3e4f5` and logged no migration, and the
scheduler reports all five clusters.

The verdict fix was also exercised end to end on a row created *after* the
deploy, rather than inferred from the backfill. A manual trigger on
`sandbox-pgxxx-zt-ansiblebu` (ocpv08, `service_has_no_endpoints`) produced
`inv-5c4c1725`: 12 iterations, verdict `TRANSIENT`, confidence 0.88,
`evidence_sufficient: true` — the blockquote shape that used to come back
NULL. That same run is what exposed the cost defect below. Freshness is inside target with
`never_scanned` at zero everywhere:

| Cluster | sweep age | never scanned |
|---|---|---|
| ocpv03 | 274 s | 0 |
| ocpv06 | 2,889 s | 0 |
| ocpv07 | 2,898 s | 0 |
| ocpv08 | 2,494 s | 0 |
| ocpv09 | 2,690 s | 0 |

**Why this shipped at 22:50 and not at 18:00.** It was ready to build four
hours earlier and could not be. A `compute` MachineConfigPool rollout rebooted
worker01 and worker02; both came back with `currentConfig == desiredConfig` and
then stopped answering (`virt-handler is not responsive`, CNV marking them
unresponsive). The single-replica image registry lived on worker01, and its
`ReadWriteOnce` ceph volume was pinned by `VolumeAttachment csi-f7a1973…`, so
the registry lost all endpoints and every pull cluster-wide failed with
`dial tcp 172.30.2.235:5000: i/o timeout` — 111 pods not Running, including
`stargate-scheduler`, `stargate-babylon-worker`, `stargate-demo` and the second
API replica. A binary build pushes into that registry, so building was not
possible either.

The recovery was **not** anything done here. The registry mounted the same PVC
on worker00 at ~21:16Z and pulls resumed; worker02 returned at 22:36:15Z and
worker01 at 22:38:36Z. Scan cadence shows the gap plainly: the 17:00Z bucket
has 190 runs instead of the usual 340–410, then nothing until 21:15Z (220),
then back to 407/409/400. The lesson is recorded because it contradicts what
was believed at the time: an RBD volume held by a dead node **can** be released
without a manual `oc delete volumeattachment`, and the registry did not need a
node to come back first — it needed the kubelet to be declared gone long enough.
The scheduled deploy overlapped the return of the nodes, so once both were back
the new API pods were scheduled onto worker01 and worker02 — the two nodes that
had been dead an hour earlier — at 22:50:21Z.

What this release does **not** fix, stated because it looks fixed from a
dashboard:

- 362 complete investigations still have no verdict. They are not a parser
  failure this time — their stored `analysis` contains no verdict section at
  all, and the backfill does not invent one.
- 810 rows still carry a null `evidence_sufficient`. Rows that already had a
  verdict were out of scope by design, so a null there stayed null.
- `cost_estimate` is still NULL on **every** investigation, new ones included —
  this release did not fix it, and the claim in `#190` that it did is wrong for
  the path that matters. `_call_llm_with_tools` prices the `llm_metrics` row
  inside a `finally` but returns the provider's raw `usage` dict, which carries
  tokens and no money, so `_spent()` reads a missing key and `total_cost` stays
  `0.0`. Verified at 23:27Z on a deliberately triggered investigation
  (`inv-5c4c1725`, 12 iterations): 12 `llm_metrics` rows, all 12 priced, and
  `investigations.cost_estimate` NULL. `#194` moves the pricing onto the
  returned dict. Historical NULLs stay NULL either way — `llm_metrics` has no
  `job_id`, so past spend cannot be attributed to past investigations.
- `scripts/backfill_investigation_verdicts.py` advertises `--dry-run` in its
  docstring but does not implement the flag — dry run is the default (omit
  `--apply`). Found while running it; the deployed image keeps the wart.
- The human-review backlog is untouched: 2,876 `unreviewed` and 279
  `needs_human_review`. Filling verdicts does not review anyone's judgement.

## 2026-11-25 — the writer fixed, and 50 verdicts it had already invented

Two more out-of-band API releases (Wednesday), approved, both on `main` =
`3d3ef9f`. No scanner image changed, because no scanner code changed: verdicts
are written by the API's own code, on whichever pod finishes the investigation.

`#190` fixed the extractor's *shape* problem — `### 6. Verdict`, a blank line, a
blockquote. It did not fix the *invention* problem. The same extractor fell
through to a bare-enum scan, and the agent's appended adjudication summary
carries its own classification line, so the last resort collected that instead
of nothing. Replayed over the 2,456 stored verdicts (2,818 complete
investigations), 50 could not be substantiated from the report at all: 48 lifted
from that appended block and 2 from upper-case prose adjectives ("the PVC is
primary — ACTIONABLE"; ids `2957` and `2867`). `#196` deletes the last resort
and strips the adjudication summary before section scanning, and now requires a
verdict-shaped body rather than a nearby mention — two real verdicts (`id=293`,
`id=2945`) were nearly dropped because a lower-case YAML `verdict:` key shadowed
the actual heading.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 01:05 → 01:07 | build `stargate-api-356` (104 s) | api `sha256:89d66ee5…` → `sha256:c5d396cb…` | `#194`. `_call_llm_with_tools` priced each call in a `finally` to fill `llm_metrics`, but returned the provider's raw `usage` dict, which carries tokens and no money, so `_spent()` read a missing key and `total_cost` stayed `0.0` — on the tool-calling path, which is most of the spend. The fix prices the dict once before returning it; the `finally` reads the value back instead of recomputing. | rebuild from `git archive 115b0d3`; previous digest is api `89d66ee5…` (build 355) |
| 01:07 | `deploy/stargate-api` | revision 557 → 558, ReplicaSet `stargate-api-6c44665f79`; `limits.cpu: 2` and the `oauth-proxy` sidecar (100m/128Mi) left untouched | `#194`, API only. | `oc set image deploy/stargate-api -n stargate api=…stargate-api@sha256:89d66ee518cef0bed2d556de2599dbcd5e9a843d63f902bf95f1ac7f529bcaa0` |
| 20:12 → 20:14 | build `stargate-api-357` (111 s) | api `sha256:c5d396cb…` → `sha256:34660f01…` | `#196`, the verdict extractor. Built from a clean `git archive a227222` via `oc start-build --from-dir`; the digest proves the tree sent, not a stored sha, as with every binary build here. | rebuild from `git archive a227222`; previous digest is api `c5d396cb…` (build 356) |
| 20:14 | `deploy/stargate-api` | revision 558 → 559, ReplicaSet `stargate-api-66ffcdc4bb`; `limits.cpu: 2`, memory 2Gi and the sidecar untouched | `#196`. | `oc set image deploy/stargate-api -n stargate api=…stargate-api@sha256:c5d396cbb3c30d848355371e34ff18ea32f11189803d42b17b4b0930e7b26fb9` |
| 20:15 | `investigations.trust_dimensions` | 50 rows: `verdict` `ACTIONABLE` → `null`. Rollback record 50 lines, md5 `aa58f20afb65aea5369c8c460a74df83`, copied out of the pod because `/tmp` dies with it | `#197`. A stored verdict the report does not state is wrong in a way a dashboard cannot see: it feeds learned suppression, the tri-state report and the Slack transient filter. Null is exactly what the writer stores for a verdict-less investigation, so the schema stays uniform. | replay the 50-line JSONL; each line carries `id`, `job_id`, `before`, `after` |

The repair is deliberately narrow. Only a row with **no** verdict is examined;
only `verdict` is written; a row whose report states a different verdict is
reported and never rewritten (that is not a call a script should make). It
re-derives with the deployed parser rather than a copy, and refuses to run on an
image that predates the fix, which is what caught the deployed `#197` script
lacking the `--dry-run` flag its docstring promised — amended before it ran
(`670dc524…`, byte-identical to `a16a9b9`). Dry run first: 50 predicted, 0
disagreements, and the list was identical to the independently derived 50.

| Verdict | before | after | Δ |
|---|---|---|---|
| TRANSIENT | 1,504 | 1,504 | 0 |
| ACTIONABLE | 914 | 864 | −50 |
| UNKNOWN | 39 | 39 | 0 |
| null | 367 | 417 | +50 |

All 50 were `ACTIONABLE`, all 50 already had `confidence = null` and
`evidence_sufficient = true`, and `usage_optimized` split 21/29 — every one of
those fields was read back against the rollback record and is unchanged. A
second `--apply` reported `0 written`, so the repair is idempotent rather than
merely finished.

`#194`'s cost fix was proved on a deliberately triggered investigation rather
than inferred: `inv-5e0ae4cc`, 2 iterations, `cost_estimate = 0.048723` where
the same window had been NULL for every row. Seven complete investigations carry
a cost, all created after 01:07Z. That is the whole population and it stays
small: `llm_metrics` has no `job_id`, so past spend cannot be attributed to past
investigations and those NULLs stay NULL. `inv-5e0ae4cc` happens to also be one
of the 50 repaired — its verdict came from the adjudication block under rev 558,
so the row that proved the cost fix also carried the defect that `#196` closed
an hour later.

Verified after the rollout, not inferred: rev 559 is 2/2 ready with 0 restarts,
`/health` is 200 with every component `ok`, the pod's `tasks/maintenance.py`
contains `_strip_adjudication_summary` and no last-resort scan, the scheduler is
still revision 64 on `8b2b3860…` with its args and 5-CPU limit, and the database
arithmetic closes — 2,824 complete, 2,407 with a verdict, 417 without.

This does not fix:

- 417 complete investigations still have no verdict: the 367 that never had one
  plus the 50 just nulled. The repair changes what the system believes, not what
  the agent said; those reports are still verdict-less.
- `#192`, `#193`, `#194`, `#195`, `#196` and `#197` are all still open, and
  `main` is still `3d3ef9f`. The running images come from branch commits.
- `values-infra01.yaml` is repinned here to the live pair (api `34660f01…`,
  scanner `8b2b3860…`), so the chart no longer describes a release the fleet is
  not running. The Helm release object itself is still revision 7, **failed**,
  dated 2026-07-17 — Friday's work, together with `oauth.cookieSecret`.
- The human-review backlog is unchanged: 2,876 `unreviewed`, 279
  `needs_human_review`. A verdict is not a review.

## 2026-11-25 ~20:20 — five credential literals moved into `stargate-secrets`

Not a release: no image was built and the digest is still `34660f01…`, but the
Deployment rolled once, because env values sourced from a Secret are only read
when a container starts.

The API carried 51 env vars, five of them literal credentials — the GeoLux key,
the AAP event-0 password, the 16-key additional-key list, the two read-only
keys, and the LLM health targets list, which embeds a provider `sk-` key. Those
values sat in the Deployment spec and in the pod template of every ReplicaSet in
its history, readable by anyone with read access to a ReplicaSet in the
namespace.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 20:18 | `secret/stargate-secrets` | five keys added — `geolux-api-key`, `aap-event0-pass`, `additional-api-keys`, `readonly-api-keys`, `llm-health-targets` — 6 keys → 11, the six existing untouched | Values copied from the live Deployment, never retyped, then compared back by SHA-256 in the Secret and again inside the pod. No key name collided. | `oc patch secret stargate-secrets --type json -p '[{"op":"remove","path":"/data/geolux-api-key"},{"op":"remove","path":"/data/aap-event0-pass"},{"op":"remove","path":"/data/additional-api-keys"},{"op":"remove","path":"/data/readonly-api-keys"},{"op":"remove","path":"/data/llm-health-targets"}]'` |
| 20:20 | `deploy/stargate-api`, container `api`, `env` | those five switched from `value:` to `valueFrom.secretKeyRef`; revision 559 → 560, ReplicaSet `stargate-api-547bd94b75` | A strategic merge alone is rejected — it keeps `value` next to `valueFrom` (`may not be specified when value is not empty`) — so the patch clears `value` explicitly and was server-dry-run first. | `oc rollout undo deploy/stargate-api --to-revision=559` (restores the literals), then remove the five Secret keys above |

`STARGATE_DATABASE_URL` was left as it was, deliberately. Its value is
`postgresql://stargate:$(POSTGRES_PASSWORD)@stargate-postgres:5432/stargate` —
not a literal credential, but a reference the kubelet expands from the
secret-backed `POSTGRES_PASSWORD` declared before it. Copying the resolved URL
into the Secret would write the database password under a second key, make
rotation a two-key operation, and reduce no exposure. The ordering constraint
behind "no pod starts without a DB URL" is already met: `POSTGRES_PASSWORD` is
env index 10, `STARGATE_DATABASE_URL` index 11.

Verified after the rollout, not inferred: 51 env vars still present; none of the
five has a `value`; the in-pod SHA-256 of each equals the Secret's
(`41ae8b0d5ab7`, `9fe681937388`, `3208c2a222c6`, `eb75120a5c57`,
`117a0b514c3d`); 2/2 pods with the `api` and `oauth-proxy` containers and the
2 CPU / 2 Gi limits intact; `/health` 200 with every component `ok`, `tier3`
included. Auth semantics are unchanged, checked in-process rather than by
guessing at HTTP codes: the admin key is valid, a bogus key is not, both
read-only keys are valid **and** flagged read-only, and all 16 additional keys
are valid. (An earlier probe reported 403 for "the read-only key" only because
that variable holds two comma-separated keys and the raw joined string is not
itself a key.)

What this does **not** do:

- The five literals still exist in the ten retired ReplicaSets (rev 550–559, all
  at 0 replicas); only rev 560's `api` container is clean — its `oauth-proxy`
  sidecar still carried all five, which is corrected under 2026-11-27 below.
  They were not deleted,
  because they are the rollback anchors. Rotating the five credentials is what
  retires those copies — until rotation, they are still readable in the
  namespace's ReplicaSet history.
- One pod (`7r5hl`) was `OOMKilled` at 20:22Z, `exitCode 137`, at the 2 Gi
  limit, while `/admin/llm/metrics` was read with the admin key. The request
  returned 200 first, and the other replica on the same spec did not restart,
  so the env change is not the cause. It was not reproduced on purpose: doing so
  kills a live API pod. The metrics aggregation exceeding the API's memory limit
  deserves its own fix.
- The rollout cuts in-flight `/evaluate` calls. None were in flight —
  `investigations` had 0 rows in `running` at the time — and the 500 stale
  `running` runs are the pre-existing leak, not new.

## 2026-11-27 ~19:32 — the sidecar the credential migration missed

This corrects the 25 Nov entry above, which claimed rev 560's template was
clean. It was clean for the `api` container only.

`oc set env` selects **every** container in the pod when `--containers` is not
given. Every env var ever set on this Deployment out of band therefore landed
twice: once in `api`, once in `oauth-proxy`. The 25 Nov migration then patched
only the `api` container, so all five credentials — GeoLux key, AAP event-0
password, the additional-key list, the two read-only keys, the LLM health
targets — remained as plaintext `value:` literals in the sidecar, in rev 560's
template and in all nine retired ReplicaSets. The proxy never read any of them;
it needs only its args.

Not a release: no image was built, the digest is still `34660f01…`.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 19:31 | `deploy/stargate-api`, container `oauth-proxy`, `env` | all 32 vars removed (`env: []`) via JSON patch; revision 560 → 561, ReplicaSet `stargate-api-75b6c5f9dd` | The proxy substitutes no env into its args (checked: zero `$(…)` references), so the vars were dead weight and pure exposure. Removing them is smaller than converting them to refs. Server-dry-run first, with `test` ops pinning container index 1 to `oauth-proxy` and env index 0 to `STARGATE_AAP_EVENT0_PASS` so the patch could not land on the wrong container. | `oc rollout undo deploy/stargate-api --to-revision=560` (restores the literals) |

Verified after the rollout, from the new ReplicaSet's template rather than from
the patch: sidecar `env` is empty; `api` still has 51 vars, 11 of them
`secretKeyRef`; sidecar args are the same 9, `--skip-auth-regex=^/mcp` included;
sidecar resources still 50m/64Mi → 100m/128Mi; `api` still 2 CPU / 2 Gi and
digest `34660f01…`; 2/2 pods, 0 restarts. `/health` inside the pod reports
`ok` — the route returns the oauth login page for `/health`, so the in-pod call
is the only real check. `/mcp` returns 401 rather than a redirect, which is the
`skip-auth-regex` still working; a normal path still goes to the proxy.

What this does **not** do:

- The five values remain in rev 560's ReplicaSet and the nine before it, all at
  0 replicas. Rev 561 is the first template in the Deployment's history with no
  credential literal in either container. Rotation is what retires the rest.
- During this session a credential diff printed four of these values into the
  terminal transcript (the AAP password, one additional key, the GeoLux key,
  and the start of a read-only key) before the output was narrowed to
  name-and-kind only. They were already exposed in the ReplicaSet history, so
  this widened the audience rather than creating the exposure — but it means
  rotation of these five is no longer optional, and the transcript should be
  treated as secret material.

## Still owed

- `STARGATE_INVESTIGATE_MAX_ANOMALOUS_PER_DAY=25` is set in the live API env
  but **no Python file reads it** — a repo-wide grep finds no reference. On
  2026-11-24, 72 `auto_anomalous` investigations were created against a nominal
  cap of 25. Either the throttle moved to a variable under another name or the
  cap has not been enforced since a rename. It reads like a safety control, so
  it should be either wired up or removed rather than left looking active.

- A Jira or AAP note, which is where the team's change record actually lives
  (`docs/operating/config-management.md`, "What counts as a release"). This file is the
  repo-side copy, not a replacement.
- `#173` landed **before** the next Helm apply: it is in `c8cf85e`, and
  `values.yaml`, `values-infra01.yaml` and the templates now agree with the live
  deployment (`tier3: 300`, scheduler `limits.cpu: "5"`,
  `--tier3-independent`, API `limits.cpu: "2"`, fleet `ocpv03,ocpv06–09`). The
  chart at `b681105` described the pre-21:00 deployment in three ways; a digest
  render from `c8cf85e` now reproduces the live args, resources and env. The
  remaining gap is not the chart but the failed release object itself, plus
  `oauth.cookieSecret`.
- The cadence change is live and now measured per namespace, not by aggregate
  rate: `stargate_tier3_sweep_age_seconds` has been scraped since 16:21Z on
  2026-11-24, and all five clusters sit under the 7,200 s target (worst is
  ocpv07 at 6,556 s, i.e. ~1.8 h — within the ~1.9 h projection). What is still
  unproven is a **full** sweep window after `#178` changed selection; the
  gauge, not this table, is what will answer that.
- The rotation's list-index defect is fixed by `#178`, deployed 16:18Z on
  2026-11-24: tier-3 batches now select oldest-attempt-first, so a lab cannot be
  skipped merely because the pod list re-sorted beneath the index. Its own
  effect is measured by the same gauge, and by `never_scanned` (currently 6/4/4
  on ocpv07/08/09, all new labs awaiting a first sweep).

- Coverage is still five clusters. `ocpv01` (dfw3, 244 labs), `ocpv02` (dfw3,
  77) and `ocpv04` (lon3, 8) are unscanned, blocked on `cluster-reader`
  kubeconfigs stored under the canonical names `kubeconfig-ocpv01`,
  `kubeconfig-ocpv02`, `kubeconfig-ocpv04` in the `stargate-kubeconfigs`
  secret. Nothing in the code needs to change for them; the kubeconfigs do not
  exist yet.
- The manifests used to disagree with production: `values.yaml`,
  `values-infra01.yaml` and `deploy/agnosticv/stargate-platform/prod.yaml` all
  listed `ocpv05` (retired — its API host no longer resolves) and omitted
  `ocpv03`. `#168` fixed that and is in `b681105`; all three now read
  `ocpv03,ocpv06,ocpv07,ocpv08,ocpv09`. The fleet list no longer needs editing
  in two places to mean one thing: `--clusters` is authoritative, where it used
  to be intersected with `STARGATE_CLUSTERS` and unknown names were dropped
  silently — which is the only reason a wrong list was survivable.

## 2026-11-30 ~15:35 — the Postgres volume was 94% full and retention could not save it

Friday's report flagged the volume at 85% (13 GB free) and predicted pruning
would start around 29 Nov. It did start. By Monday morning the number had gone
the wrong way — **74 GB used of 79 GB, 5.1 GB free, 94%** — because 90-day
retention deletes the *old* end of the table, and the old end is small.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~15:35 | PVC `stargate-postgres-pvc` | `spec.resources.requests.storage` 80Gi → **300Gi** | The 90-day window is unaffordable at current volume. Only **107 runs were older than 90 days**, so the pruner had almost nothing to remove: it is deleting days from early September, when the platform did ~6,800 runs/day, while adding days at ~37,000/day. Measured growth over the weekend was ~2.5 GB/day (67 GB → 74 GB since Friday), i.e. ~2 days to full. Deleting run detail cannot dig out of that; the window and the volume were irreconcilable inside 80 Gi. | **None — a PVC cannot be shrunk.** Capacity growth is one-way. |

The expansion was online and did not restart any pod: the PVC went
`Resizing=True` → `FileSystemResizePending=True` → `capacity=300Gi`, and the
mounted filesystem reports **296 G with 222 G free (25% used)**. The postgres
pod has been up since 2026-07-17 and was not touched. This is not a release —
no image, no digest, no rollout — but it is a production change on a Monday, so
it belongs in this record.

Projection at the measured 6.4 M evidence rows/day (231 GB evidence at 90 days,
plus ~21 GB of other tables): **252 GB of 322 GB usable, 78%, reached in ~70
days and flat afterwards.** That is why the retention window was left at 90
days rather than cut to 45 — with the volume expanded there is no longer a
reason to delete a month and a half of run detail. If the volume is ever
returned to 80 Gi, the window has to come down with it.

Two things worth knowing for the next time:

- **Deleting rows does not lower `df`.** Postgres reuses freed pages inside the
  table files, so retention buys runway without the usage figure falling. Do
  not read a flat `df` as "retention isn't working".
- **A large delete at 94% is itself dangerous.** WAL for a multi-GB delete has
  to fit in the free space. Expand first, then prune — the opposite order risks
  taking the database down with the thing meant to rescue it.

Retention was working throughout: `Run detail older than 90d deleted: 70812
rows`, and 14 deleting passes in six hours on the replica whose loop was alive.
The `Database size 121.4% of 60GB budget (critical)` warning fired 14 times in
the same window and reached nothing outside the pod — in-app only.

## 2026-11-30 ~15:42 — an out-of-band API rollout, approved, for a dead thread

The second Monday release in eight days, and for the same species of problem:
something that stopped working without saying so. Recorded here because the
Friday rule is the only reason it needs recording.

**Why not Friday:** one of the two API replicas had not refreshed anything
since 2026-11-27T19:38. Its MV-refresh thread was dead — 0 completions in the
pod's log window against 716 on its sibling — which meant `/health` served a
three-day-old Tier-3 measurement as `ok` on that replica, and only one replica
was running run-detail retention and the database-budget check. The 30 Nov
volume work (above) made that second consequence more than theoretical: half
the retention capacity was gone while the disk was at 94%.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 15:40:33 → 15:42:21 | build `stargate-api-358` (108 s) | new image `sha256:e7399b96…` | `#202`, built from a clean `git archive c12781d` via `oc start-build --from-dir`. Main carried both the loop fix and the volume log entry from earlier the same day. | rebuild from `git archive c12781d`; previous digest was api `34660f01…` (build 357) |
| 15:42:32 / 15:42:53 | `deploy/stargate-api` | api `sha256:34660f01…` → `sha256:e7399b96…`, revision **561 → 562** | The fix only takes effect on the running pods. Both replicas restart with it, so the dead one is replaced rather than restarted into the same image. | `oc set image deploy/stargate-api -n stargate api=image-registry.openshift-image-registry.svc:5000/stargate/stargate-api@sha256:34660f01a9446482526e1ca5492f425615bd362aaf07112ee365afbbb0576bf4` |

`stargate-scheduler` was not rebuilt and is untouched at revision 64,
`sha256:8b2b3860…`. API first remains the rule; here the scanner had no change
to carry.

Verified after the rollout, not inferred:

- 2/2 pods, both containers ready, **0 restarts**, rev 562.
- The container spec is byte-identical to the pre-rollout deployment for both
  containers apart from `image` — same 51 env entries on `api`, same 9 args and
  **0 env entries** on `oauth-proxy`, so the 27 Nov credential strip survived.
- Both replicas report fresh Tier-3 measurements (8 s and 20 s old) and agree;
  previously one served a three-day-old payload. The new `measurement_age_seconds`
  field makes that visible rather than inferred.
- 2 MV cycles per pod with 0 `MV refresh failed`, 0 `Scan-history cleanup failed`,
  0 tracebacks, 0 500s.

Retention was deliberately left at the 90-day default (`STARGATE_RUN_RETENTION_DAYS`
is not set). The volume expansion made that affordable; see the entry above.

## 2026-11-30 ~16:00 — the size budget now measures the volume, not a plan

`STARGATE_DB_SIZE_BUDGET_GB` was unset, so `api/app.py` used its default of
**60 GB** — against a **73 GB** database on a **300 Gi** volume. Every refresh
therefore logged `Database size 121.4% of 60GB budget (critical)`. The check
that would have caught the disk problem on Friday was, by Monday, permanently
red; a signal that never clears cannot report growth.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~16:00 | `deploy/stargate-api`, container `api` | `STARGATE_DB_SIZE_BUDGET_GB` unset → **`300`** | `check_db_size_budget` warns at 70% and is critical at 85% of the budget. At 300 GB the 73 GB database reads 24%; the 90-day plateau of 252 GB reads 84%, so warn arrives ~40 days out and critical at 255 GB is a genuine depart-from-plan tripwire. | `oc set env deploy/stargate-api -n stargate --containers=api STARGATE_DB_SIZE_BUDGET_GB-` |

Set with `oc set env --containers=api`, which is not optional: without the flag
it also rewrites the `oauth-proxy` sidecar, which is how the 27 Nov credential
strip leaked. Verified after the rollout: `api` carries **52** env entries (51 +
this one) and `oauth-proxy` still carries **0**. Deployment revision 563; the
digest was not rebuilt, so this is a config change and not a release.

The value is also recorded in `values-infra01.yaml`, so a future chart apply
does not silently drop it and return to 60.

## 2026-11-30 ~16:05 — the fleet alert was firing 64% of the week

Found while checking whether anything would have paged for the disk problem.
Nothing would — see the delivery note below — but the exercise turned up a rule
that could not have told anyone anything even if it had been routed.

`StarGateClustersUnhealthy` was `stargate_scanner_clusters_healthy <
<len(scanner.clusters)>`. That gauge counts only `status == "healthy"`, and
`cli/scheduler.py` sets `warning` for capacity pressure alone: avg CPU above
70%, any hot node, or more than 50 VMs per node. Measured over the preceding
seven days it was true in **89 of 139 hourly samples (64%)**, bottoming at **one**
healthy cluster of five. Separately, a tick that raised was recorded as
`healthy` — the failure produced no node or pod data, so every threshold
computed to zero — which means the alert was blind to the one condition it
existed to detect.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~16:05 | `PrometheusRule/stargate-alerts` (`stargate.scanner` group) | `StarGateClustersUnhealthy` replaced by `StarGateClusterCritical` (`min by (cluster) (stargate_cluster_health) < 1`, 15 m, critical) and `StarGateClusterMissing` (`count(count by (cluster) (stargate_cluster_health)) < 5`, 20 m, warning) | Availability and capacity are different conditions with different severities. Value `2` is healthy, `1` is a capacity warning that fires nothing, `0` is critical or error. The missing-cluster rule exists because a cluster that stops reporting drops its series entirely, which no label-based rule can see. | re-apply the previous rule object from the 30 Nov pre-change manifest, or `git revert` the chart change and re-apply |

Applied to the live object with `oc patch --type=merge`; the chart template is
updated to match. **The two new rules are inactive and silent until the next API
image deploys**, because `stargate_cluster_health` does not exist yet — an
absent metric makes a comparison return no series, so there is no false alarm in
the gap. That image is the Friday 4 Dec build; this entry does not authorise an
earlier one.

The noisy alert cleared from Alertmanager on apply. `StarGateEvidenceWriteErrors`
in the same group is untouched.

**Delivery is still not configured.** All three Alertmanager receivers
(`Default`, `Watchdog`, `Critical`) have no integration, and the in-app webhook
is unset, so `check_and_notify` returns `no webhook configured`. Every alert
above, including the one that was firing, reached nobody. That is a platform
routing decision, documented in `docs/operating/runbook.md` and deliberately not changed
here.

## 2026-11-30 ~17:03 — a second Monday rollout, because two merged signals were inert without it

`#205` and `#206` were merged at ~16:56 and changed what StarGate is able to
say. Neither took effect on the running pods, and one of them — the per-cluster
`stargate_cluster_health` gauge — is written only by a function that exists in
the new image. Shipping the key without the lock, so to speak.

**Why not Friday:** `#205` splits capacity pressure out of the failure verdict
and emits a per-cluster verdict; the rules in `templates/monitoring.yaml` that
consume it are meaningless while no series exists. `#206` stops counting
truncated or non-answer investigations as `complete` and starts pricing per
model — the audit it fixes covers the last seven days of production data and
grows by ~27 rows a day. Both were approved out of band with the same
instruction that produced the 15:42 rollout.

Only the *pressure* half of that split works on the running pods. A failed
tier-1 read was still graded `healthy` — the error is returned inside
`nodes`, not where the writer looked — and the gone-cluster rule cannot fire at
all, because a dead worker's last row is re-emitted into every new snapshot.
That is `#208`, not this repin. What this rollout actually delivered, verified
below, is the per-cluster gauge and the warn-versus-critical separation.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 17:00:23 → 17:02:21 | build `stargate-api-359` (118 s) | api `sha256:43d7f225…` | Clean `git archive e586b6a` (`#202`, `#204`, `#205`, `#206`) via `oc start-build --from-dir`. The merged tree was verified byte-identical to `f5e2387`, the head CI tested. | rebuild from `git archive e586b6a`; previous digest was api `e7399b96…` (build 358) |
| 17:02:26 → 17:03:19 | build `stargate-scanner-53` (54 s) | scanner `sha256:37e1521d…` | Same archive, so the scanner carries `#205`'s `healthy`/`warning`/`critical` classification alongside the API's gauge. | rebuild from `git archive e586b6a`; previous digest was scanner `8b2b3860…` (build 52) |
| 17:03:32 / 17:03:51 | `deploy/stargate-api` | api `e7399b96…` → `43d7f225…`, revision **563 → 564** | API first, as always: the new dashboard/repository code must be serving before the scanner starts sending it shapes it does not know. | `oc set image deploy/stargate-api -n stargate api=image-registry.openshift-image-registry.svc:5000/stargate/stargate-api@sha256:e7399b9671c5304b2e2f3956a4851cc37211fc967f11ab2a3ff188b44491d5a1` |
| 17:04:35 | `deploy/stargate-scheduler` | scanner `8b2b3860…` → `37e1521d…`, revision **64 → 65** | Only after the API reported healthy on the new image. | `oc set image deploy/stargate-scheduler -n stargate scheduler=image-registry.openshift-image-registry.svc:5000/stargate/stargate-scanner@sha256:8b2b3860772cdec22397362ee8d9c4a0f284d083fa253553b7847b7ef870c03a` |

Verified after the rollout, not inferred:

- API 2/2, scheduler 1/1, **0 restarts**, revisions 564 and 65.
- Container specs diffed against pre-rollout JSON: the only changed field on
  either Deployment is `image`. API keeps 52 env entries on `api` and **0** on
  `oauth-proxy` with its 9 args intact; the scheduler keeps 3 command, 14 args,
  10 env. The 27 Nov credential strip survived again.
- `:8090/metrics` now emits `stargate_scanner_clusters_healthy 3.0` and
  per-cluster `stargate_cluster_health{cluster=…}` — ocpv03/06/09 at **2**
  (healthy), ocpv07/08 at **1** (warning). Before this image the gauge had no
  producer at all.

One `Failed to persist cluster-health evaluation: timed out` appeared at
17:04:52, in the minute the old and new scheduler pods overlapped and both
scanned ocpv03. It is not new: the same warning string dates to `731cbda`, and
`runs` holds failed `cluster-health` rows on 11-09 (22), 11-10 (21), 11-19 (12),
11-25 (99), 11-26 (25), 11-27 (1). The row was closed `status='failed'` rather
than left open — the close-on-failure path `#202` added — and it triggered no
investigation.

`values-infra01.yaml` was repinned to these two digests in the same change, so
the chart keeps describing what is running. `STARGATE_INVESTIGATE_MAX_PER_DAY`
still reads `"200"` here against `400` live; that drift is known and left alone
rather than papered over in a digest bump.

## 2026-11-30 ~17:30 — two investigation knobs, one of which was never wired

An audit of the investigation pipeline (`#206`) found four defects; two of them
change what the numbers on the dashboard mean, and both take effect on the next
release rather than now.

| When | Where | Change | Why | Revert |
|---|---|---|---|---|
| next release | `api/llm.py` | New `STARGATE_LLM_PRICES` (JSON, `{"model": [prompt_per_1k, completion_per_1k]}`). **Left unset in production**, so behaviour is unchanged until real rates are supplied. | Every call was priced at a flat $0.003/$0.006 per 1K regardless of model, while `STARGATE_AGENT_MODEL` is `claude-sonnet-4-6`. Input matched the actual $3/M; completion was priced as a llama-class model and under-reported. Until the table is populated, every cost figure remains a floor. | Unset the env var — every model falls back to the flat pair again. |
| next release | `engine/attention_classifier.py` | `STARGATE_INVESTIGATE_MAX_ANOMALOUS_PER_DAY` is now read and enforced as step 7b. Live value **25**. `0` disables it. | The var was set on production and read by no Python file; `MAX_PER_DAY` (400) was the only cap, so one lab could spend the day's budget alone. | Set the var to `0` — the check is skipped entirely. |

The anomalous cap is not a no-op. `auto_anomalous` rows ran at ~27/day over the
seven days to 30 Nov (187 rows), so a cap of 25 will start refusing the tail of
a normal day. If that turns out to be too tight, `0` restores the previous
behaviour without a rebuild.

Two code changes in the same PR alter investigation volume without any env
var, and are worth knowing about before the next release is read:

- **`evaluation.warned` no longer triggers an investigation.** Every platform
  rubric defines `warn` as `optional_criteria_fail`, i.e. *no required
  criterion failed*, so a warned evaluation has no fault to diagnose. This fed
  a permanent loop: `sandbox-sg8nt-troshka` served HTTP **426** on its console
  health route — an optional criterion — and was investigated **106 times in a
  month** while passing 576 evaluations a day. Expect automatic investigation
  volume to fall, and specifically expect that lab to go quiet. That is the
  intended effect, not a signal loss: `evaluation.failed` still triggers, and
  the scanner path already selected only `outcome == 'fail'`.
- **A non-answer is no longer stored as `complete`.** 17 of 189 investigations
  in seven days were 98–391 characters of *"I need more data before I can
  write a complete analysis"* and were stored as complete, because the
  finalisation retry fired only on *empty* text. Those runs are now retried
  once and, if they persist, stored with `error='LLM returned an incomplete
  final analysis'`. Expect `status='complete'` counts to drop by roughly the
  same 9% and `status='error'` to rise correspondingly. The error rate was
  always there; it was being counted as success.

## 2026-11-30 ~18:39 — the gone-cluster signal, and the rule that had to be applied by hand

`#208` merged at ~18:29 (`744e290`). It fixes the two blockers named in the
17:03 entry: a failed tier-1 read is no longer graded `healthy`, and a cluster
that stops scanning is now observable. Approved out of band with the
instruction that produced the 15:42 and 17:03 rollouts.

**Why not Friday:** the 17:03 release made the per-cluster gauge exist but left
these two defects live, so the gauge could still say a dead cluster was
healthy. That is the failure mode the whole signal exists to catch.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 18:36:00 → 18:37:50 | build `stargate-api-360` (110 s) | api `sha256:38ae29d1…` | Clean `git archive 744e290` via `oc start-build --from-dir`. The archive is taken at the merge commit, so the image provably matches what CI tested at `238d946`. | rebuild from `git archive 744e290`; previous digest was api `43d7f225…` (build 359) |
| 18:37:56 → 18:38:50 | build `stargate-scanner-54` (54 s) | scanner `sha256:94a5eb10…` | Same archive. The writer side is the half that must stop stamping `scanned_at` from insert time. | rebuild from `git archive 744e290`; previous digest was scanner `37e1521d…` (build 53) |
| 18:39:27 | `deploy/stargate-api` | api `43d7f225…` → `38ae29d1…`, revision **564 → 565** | API first, as always. | `oc set image deploy/stargate-api -n stargate api=image-registry.openshift-image-registry.svc:5000/stargate/stargate-api@sha256:43d7f2254c27f525ddf69e639fa584ff4d011df206c5783525085caeace80191` |
| 18:39:46 | `deploy/stargate-scheduler` | scanner `37e1521d…` → `94a5eb10…`, revision **65 → 66** | Only after the API reported healthy on the new image. | `oc set image deploy/stargate-scheduler -n stargate scheduler=image-registry.openshift-image-registry.svc:5000/stargate/stargate-scanner@sha256:37e1521d97ee6ccf2a3fe34b062304ce243b8794ee3df694ebea27ee6f1b1eb1` |
| 18:47 | `PrometheusRule/stargate-alerts`, `ns stargate` | Added `StarGateClusterScanStale` (`time() - stargate_cluster_last_scan_timestamp_seconds > 900`, `for: 5m`, critical) | **Not shipped by the image rollout.** `oc set image` does not apply rules; the CR in the cluster matched the chart exactly except for this one alert. Rendered from `744e290` and applied on its own. | delete the rule from the PrometheusRule; the CR otherwise matches `stargate-alerts` at revision `744e290` |

Verified after the rollout, not inferred:

- API 2/2, scheduler 1/1, **0 restarts**, revisions 565 and 66. Both `/health`
  200 on both API replicas.
- Container specs diffed against pre-rollout JSON: the only changed field on
  either Deployment is `image`. API keeps 52 env entries on `api` and **0** on
  `oauth-proxy` with its 9 args intact; the scheduler keeps 3 command, 14 args,
  10 env.
- No tracebacks in either pod since the rollout. The only `ERROR`-level lines
  are the known GeoLux `429`s and a single `409 Conflict` on namespace
  persistence; two `llm_gateway_degraded` bursts at 18:41 are the startup
  health probe, and `/health` reports `llm: ok`.
- `stargate_cluster_last_scan_timestamp_seconds` now carries **five distinct**
  per-cluster stamps ~30 s apart (the stagger), each matching the async row in
  `scan_snapshots` to the microsecond — ocpv03 `…294.462694`, ocpv06
  `…324.648845`, ocpv07 `…057.131834`, ocpv08 `…083.793174`, ocpv09
  `…114.487518`. Ages at the reading were 106–374 s, all under 900.
- The rule is loaded in `thanos-ruler-user-workload-0` with `health: ok`,
  `state: inactive`, and 0 alerts. The operator scopes the expression to
  `namespace="stargate"`; the scraped series carry that label, so the selector
  matches rather than silently returning empty.

Two things worth knowing before this is read as fully done:

- **The first five-cluster snapshot after the restart did not exist until
  18:45:47.** Every snapshot written by build 53 has no per-cluster
  `scanned_at` at all (all 5 entries null), so between 18:39 and 18:45 the
  gauge fell back to `timestamp` and emitted five values written 170 µs apart
  in one loop — the old, wrong behaviour. It switched to real per-cluster
  stamps exactly when the first build-54 full write landed. Anything reading
  snapshots older than that cutoff still sees write time, not scan time.
- **A restart produces a partial snapshot.** `_run_history_writer` waits 60 s
  then writes only workers that have completed a tick, so the 18:40:47 write
  held 2 of 5 clusters. No false `StarGateClusterMissing` fired because
  `_newest_complete_scan` picks the newest snapshot with the *widest* cluster
  set, not simply the newest. That is load-bearing, not incidental.

`#206` is still unexercised: the last investigation started
`2026-11-30 14:38:16Z`, so there are no new rows to confirm non-NULL
`cost_estimate` or `evidence_hash` against. It will show on the next
investigation, not in this rollout.

## 2026-11-30 — ocpv04 joins the fleet, with a credential minted on the cluster

ocpv04 had no usable scanner credential. `parsec-dev/ocpv-kubeconfigs` holds
`ocpv05`–`ocpv10` and nothing for ocpv04; the only access on hand was a
human `cluster-admin` OAuth token, which is not a scanner credential. The
cluster is also the one that mattered most that day: ~20 minutes of nested-API
outage with every outer-namespace criterion green, and no StarGate stage able
to see it.

A dedicated read-only ServiceAccount was therefore minted on ocpv04 itself,
mirroring what ocpv06 and ocpv09 already use. This is a mutation on a lab
cluster, and was explicitly approved.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~22:30 | ocpv04, ns `default` | `ServiceAccount stargate-scanner`; ClusterRoleBindings `cluster-reader` and `cluster-monitoring-view` | Exact role set the existing scanner SAs hold on ocpv06/ocpv09 (`cluster-reader-0` → `cluster-reader`, `deepfield-monitoring-view` → `cluster-monitoring-view`). `cluster-reader` alone does not cover `oc adm top nodes`; `cluster-monitoring-view` does. | `oc -n default delete sa stargate-scanner` and delete both ClusterRoleBindings |
| ~22:31 | ocpv04, ns `default` | Secret `stargate-scanner-token` (`type: kubernetes.io/service-account-token`) | Non-expiring token for the SA. A bound token from `oc create token` expires, and the scanner has no rotation path for it. | `oc -n default delete secret stargate-scanner-token` |
| ~22:35 | `secret/stargate-kubeconfigs`, ns `stargate` | Added key `kubeconfig-ocpv04` | Canonical name for the cluster (`cli/kubeconfigs.py` resolves `kubeconfig-<cluster>` and nothing else). Mounted at `/opt/app-root/src/secrets/kubeconfig-ocpv04` in both API and scheduler. | `oc -n stargate set data secret/stargate-kubeconfigs --from-literal=... ` or `oc -n stargate patch secret stargate-kubeconfigs --type=json -p='[{"op":"remove","path":"/data/kubeconfig-ocpv04"}]'` |

Verified, from inside the scheduler pod with the mounted file — not from the
laptop, because the useful question is whether the *scanner* can reach the
cluster:

| Command | Result |
|---|---|
| `oc whoami` | `system:serviceaccount:default:stargate-scanner` |
| `oc get nodes --no-headers` | 50 |
| `oc adm top nodes --no-headers` | 50 |
| `oc get pods -A --no-headers` | 5,980 |
| `oc get vm -A --no-headers` | 197 |
| `oc get dv -A --no-headers` | 528 |
| `oc get pvc -A --no-headers` | 623 |
| `oc get cephcluster -n openshift-storage` | present |
| `oc get clusterversion` | `4.20.8 True False` |

Read-only confirmed by `oc auth can-i`: `create pods`, `delete pods`,
`patch deployments`, `create clusterrolebindings`, `delete namespaces` are all
`no`; `get secrets` is `no`; `get nodes` and `list pods --all-namespaces` are
`yes`. The credential is narrower than the human token it replaces.

Two notes for whoever reads this next:

- **`kubeconfig-ocpv04` uses `insecure-skip-tls-verify: true`**, matching every
  other scanner kubeconfig in the fleet. The API endpoint has no CA in the
  human kubeconfig either (only `server`), so there is nothing to pin.
- **The roster change is not live in this entry.** `deploy/helm/stargate/values-infra01.yaml`
  gained `ocpv04` in the same PR, but `STARGATE_CLUSTERS` is set on the
  Deployment and the chart change only lands on the next `helm upgrade`. Until
  then the file is mounted and unused. Adding the cluster is an `oc set env`
  away and needs no image.

Retire the human token this was bootstrapped from: it is a `*.*/*`
`OAuthAccessToken` in shell history, not in any secret.

## 2026-12-03 — read-only review access for one named reviewer

Not a release: no image, no rollout. A role in the database and a RoleBinding in
the namespace, both reversible in one command.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~15:30 | `stargate` database | `CREATE ROLE alexey_ro LOGIN` via `scripts/grant-readonly-db.sh alexey_ro`; `SELECT` on 43 of 54 relations, `default_transaction_read_only=on`, `statement_timeout=60s`, `work_mem=16MB`, `temp_file_limit=2GB` | Alexey Kazakov needs to review what StarGate has stored, for the failure-reason work. The only role that existed was `stargate`, and it is a superuser — handing that out is `DROP TABLE` on the only copy of 90 days of evidence. `evidence/` is excluded deliberately (59 GB, 146M rows, no index on `timestamp`); credential and payload tables are excluded too. See `docs/operating/read-only-db-access.md`. | `DROP OWNED BY alexey_ro; DROP ROLE alexey_ro;` after `pg_terminate_backend` for any open session |
| ~15:32 | `secret/alexey-ro-db` | Created, one key `password`, generated by the script and never printed | The role's credential lives next to the other ones rather than in a chat message | `oc delete secret alexey-ro-db -n stargate` |
| ~15:33 | `role/stargate-portforward`, `rolebinding/alexey-portforward` (both `stargate`) | `create` on `pods/portforward` only, bound to `alkazako@redhat.com` | The `stargate-postgres-ingress` NetworkPolicy admits only the app's own pods, so a reviewer's shell cannot reach the ClusterIP. A port-forward goes through the kubelet. Verified with `oc auth can-i create pods --subresource=portforward`: `yes`; `exec`: `no`; `get secrets`: `no`. | `oc delete rolebinding alexey-portforward -n stargate` and `oc delete role stargate-portforward -n stargate` |

The role was exercised before it was announced, with a throwaway `_ro_probe`
that was then dropped: `SELECT` on `source_events` returned 518,811,
`SELECT` on `evidence` was denied, and `INSERT` failed with `cannot execute
INSERT in a read-only transaction`. The probe is why the runbook says
`DROP OWNED BY` — plain `DROP ROLE` refuses while table privileges are held.

## 2026-12-03 ~16:05 → 16:23 — out-of-band release: eight PRs, ocpv04, and a probe that had to be turned back off

Approved by the operator for the same day, off the Friday cadence. Eight PRs
were merged and deployed in the order they were validated in: `#213`, `#214`,
`#215`, `#216`, `#209`, `#211`, `#212`, then `#210` rebased onto the result. The
train was merged and tested locally before anything touched `main`; the only
conflict in the set was `#215` and `#210` both appending to this file.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 16:07 → 16:10 | build `stargate-api-361` (2:01) | api `sha256:38ae29d1…` → `sha256:0e734763…` | Clean `git archive 2f43909` via `oc start-build --from-dir`, as with every binary build here — the digest proves the tree sent, not a stored sha. Carries `#211` (LLM degradation throttle), `#212` (async consumer fan-out), `#214` (external-evidence run id), `#209`'s collector, and `#213`'s harness. | rebuild from `git archive 2f43909`; previous digest is api `38ae29d1…` (build 360) |
| 16:11 → 16:12 | build `stargate-scanner-55` (59 s) | scanner `sha256:94a5eb10…` → `sha256:1d10c863…` | Same archive. | rebuild from `git archive 2f43909`; previous digest is scanner `94a5eb10…` (build 54) |
| 16:12 | `deploy/stargate-api` rev 565 → **566** | `api=…stargate-api@sha256:0e734763…` | API first, deliberately: the `#214` run-id change stops credential-audit collisions, and it must be live before the scanner starts sending the new shape. Rolled 2/2, `/health` 200 on both replicas, 0 restarts. | `oc set image deploy/stargate-api -n stargate api=…stargate-api@sha256:38ae29d1…` |
| 16:13 | `deploy/stargate-scheduler` rev 66 → **67** | `scheduler=…stargate-scanner@sha256:1d10c863…` | Image only. Fleet unchanged at this point, so the new code ran for a minute against the old roster — a rollout that cannot change what is scanned. | `oc set image deploy/stargate-scheduler -n stargate scheduler=…stargate-scanner@sha256:94a5eb10…` |
| 16:14 | `deploy/stargate-scheduler` rev → **68** | One strategic patch: `--clusters` → `ocpv03,ocpv04,ocpv06,ocpv07,ocpv08,ocpv09`; `STARGATE_CLUSTERS` JSON gains `ocpv04`; `STARGATE_NESTED_API_PROBE=true` | The roster lives in container **args**, not only in env, so this is a patch rather than `oc set env` — three places define the fleet (args, scheduler env, API env) and all three had to agree. Resources (5 CPU / 2Gi), probes and mounts verified intact after the patch. | reverse the same three fields; `oc set env deploy/stargate-scheduler -n stargate --containers=scheduler STARGATE_NESTED_API_PROBE=false` is the single-flag version |
| 16:16 | `deploy/stargate-api` rev → **567** | `STARGATE_CLUSTERS` gains `ocpv04` | Without it the API cannot resolve `kubeconfig-ocpv04`, so any investigation or remediation touching an ocpv04 namespace would fail to find a cluster. | `oc set env deploy/stargate-api -n stargate --containers=api STARGATE_CLUSTERS=ocpv03,ocpv06,ocpv07,ocpv08,ocpv09` |
| 16:21 | `deploy/stargate-scheduler` rev → **69** | `STARGATE_NESTED_API_PROBE=false` | See below. The probe was live for ~7 minutes and marked 80 healthy labs failing. | `oc set env … STARGATE_NESTED_API_PROBE=true` once the TLS fix is in the scanner image |

**ocpv04 is live and healthy** in the scheduler: 6 clusters, 380 VMs, 10
VM/node, 5% CPU on its first tick, `stargate-scanner` SA as minted on 30 Nov.
No scans had been lost to it before this — it simply was not in the roster.

**The nested-API probe failed on TLS, not on labs.** `#209` shipped with
`STARGATE_NESTED_API_PROBE=false` and this rollout enabled it. Within one tick
it produced 80 `fail` results per 25 minutes, every one of them
`nested_api_ready: false` with
`[SSL: CERTIFICATE_VERIFY_FAILED] … self-signed certificate in certificate
chain`. The nested control plane serves the *nested* cluster's own CA, and the
probe was verifying it against the system trust store — so a healthy lab was
reported as a dead control plane, on a **required** criterion.

The same request from the same pod with verification off returned **200**:

```
https://150.240.88.10:6443 verify=None  -> probe_error: CERTIFICATE_VERIFY_FAILED
https://150.240.88.10:6443 verify=False -> http_status: 200
```

So the labs were never broken. The probe was. Fails stopped at 16:23
(0 fails, indeterminate only) once the flag was turned off. The fix — default
`verify=False`, and map a TLS failure to *unobserved* rather than "not ready" so
the same mistake cannot become a fail again — is its own PR with tests, and the
flag goes back to `true` only when that image is running.

Two things to carry forward from this:

- **A new signal ships off until it has been seen against real data.** `#209`
  had 8 unit-test cases and still marked 80 healthy labs failing in its first
  tick, because no test could know what certificate a nested cluster serves.
  Enabling it in the same rollout as its image was the mistake.
- **The `stargate_*` metrics are in the user-workload Prometheus**
  (`prometheus-user-workload-0` in `openshift-user-workload-monitoring`), not
  `prometheus-k8s-0` in `openshift-monitoring`. Querying the latter returns zero
  series and looks like the metrics are broken. Alerting rules are evaluated in
  `thanos-ruler-user-workload`.

## 2026-12-03 ~16:05 — the 3 Dec release, and the probe that had to be withdrawn

Release day moved to Thursday by explicit operator approval. Eight PRs landed in
one train: `#213` (investigation qualification), `#214` (external-evidence run
id), `#215` (read-only DB access), `#216` (ownership case), `#209`
(nested-cluster-api-ready), `#211` (LLM-degraded throttle), `#212` (async
consumer dispatch), `#210` (ocpv04 credential, rebased over `#215`; the only
conflict was both appending to this file).

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~16:05 | builds | `stargate-api-361` → api `sha256:0e734763…ad67a0`; `stargate-scanner-55` → scanner `sha256:1d10c863…c9c546` | Clean `git archive 2f43909` via `oc start-build --from-dir` | rebuild from the previous merge commit |
| ~16:07 | `deploy/stargate-api` | rev 566, api image above | API before scanner, as always | `oc rollout undo` |
| ~16:10 | `deploy/stargate-api` | rev 567, **same image**; `STARGATE_CLUSTERS` gained `ocpv04` | `#210`'s roster edit lives in the chart, and the chart only lands on a `helm upgrade`; the file was already mounted, so the cluster was one `oc set env` away and needed no build. Confirmed by diffing the two ReplicaSets: the only env change is that variable. | `oc set env deploy/stargate-api -n stargate --containers=api STARGATE_CLUSTERS=ocpv03,ocpv06,ocpv07,ocpv08,ocpv09` |
| ~16:10 | `deploy/stargate-scheduler` | rev 67, scanner image above; rev 68 adds `STARGATE_NESTED_API_PROBE=true`; rev 69 sets it `false` | The nested stage from `#209` was switched on, then withdrawn ten minutes later — see below | `oc rollout undo deploy/stargate-scheduler` |

**What went wrong in those ten minutes.** The nested-API probe treated a TLS
handshake failure as "the nested API is not answering", so it marked healthy
labs failed. `nested_api_not_ready` appeared in exactly three five-minute
buckets — 7 at 16:10, **76** at 16:15, 34 at 16:20 — and **zero afterwards**,
because rev 69 disabled the probe at ~16:21. Those 117 rows are wrong and remain
in the table; they are not backfilled, deliberately, since rewriting evidence is
worse than a known-bad window. The fix is `#217`: `verify` defaults `False`, and
a TLS failure is graded `indeterminate` ("we did not learn the answer"), never
`fail`.

Final state after that release: api rev 567 (`0e734763…`), scheduler rev 69
(`1d10c863…`, probe `false`), 2/2 API pods, 0 restarts.

## 2026-12-03 ~17:30 — visibility release: #218 and #217, out of band

Again out of band, and again by explicit operator approval ("commit merge and
build and deploy"). Thursday, not Friday. Neither PR had been reviewed — the
review rule was overridden in the same instruction — so the trees were checked
against what CI had tested before building.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~17:28 | merges | `#218` then `#217`; `main` → `1192b5b` | Merge commits, as the rest of the history uses | `git revert -m 1 <merge>` |
| ~17:30 | builds | `stargate-api-362` → api `sha256:5def238bfc84…`; `stargate-scanner-56` → scanner `sha256:152ac16789de…` | Clean `git archive 1192b5b` via `oc start-build --from-dir`. The merged tree was verified: `git diff 2b91af9 3ed82a2` is empty (`#218`), and `main` differs from `5874f22` (`#217`) only by `#218`'s nine files. | rebuild from the previous merge commit |
| ~17:33 | `deploy/stargate-api` | rev 568, api image above | Gauge consumer first, so the producer never publishes into a process that cannot read it | `oc rollout undo deploy/stargate-api` |
| ~17:35 | `deploy/stargate-scheduler` | rev 70, scanner image above; rev 71 adds `STARGATE_NESTED_API_PROBE=true` (preserved `--containers=scheduler`) | The scanner is the coverage producer, and `#217` is what makes the probe safe to re-enable | `oc set env deploy/stargate-scheduler -n stargate --containers=scheduler STARGATE_NESTED_API_PROBE=false` |

Verified after the rollout, from inside the pods:

| Check | Result |
|---|---|
| `deploy/stargate-api` | rev 568, 2/2 containers ready, 0 restarts, `/health` `{"status":"ok"}` |
| `deploy/stargate-scheduler` | rev 71, 1/1, `md5sum cli/worker.py` identical to `1192b5b:cli/worker.py` |
| tier-3 sweeps resumed | 94–111 runs per cluster in the 20 minutes after the restart, latest 17:46 |
| scan snapshot `scan-20261203-174218.json` | 6 rows, all carrying `lab_namespaces` / `unobserved_namespaces` |
| `stargate_tier3_unobserved_namespaces` | ocpv03 39, ocpv04 1, ocpv06 57, ocpv07 82, ocpv08 41, ocpv09 60 |
| `/health` → `tier3_detail.clusters[]` | `unobserved` + `unobserved_sample` populated for all six |
| nested stage, 20 min after re-enable | **277 indeterminate, 49 pass, 0 fail** |
| DB migration | none — this release adds no Alembic revision |

Two things deliberately left alone: `stargate-beat` (api `7d3e51fc…`) and
`stargate-babylon-worker` (scanner `945cc2f3…`) keep their own pinned digests;
neither the coverage metric nor the probe fix touches them. And no alert rule
uses the new gauge yet — it ships dark until the number has been watched against
real fleet traffic (272–280 of ~1,197 lab namespaces on the day it was built).

## 2026-12-03 ~18:10 — the reviewer's access did not work, and the first fix would have leaked the superuser

The morning's grant (`~15:30` above) created the role, the Secret and the
portforward RoleBinding, and read as complete. It was not: nothing had been
tried from the reviewer's identity. Exercising it as `alkazako@redhat.com`
turned up two defects and one near-miss.

**Defect — the tunnel fails with `cannot get pods`.** `oc port-forward` does a
`get pods` on the target before it opens the tunnel, even when the pod name is
given explicitly. With only `create pods/portforward` the command is refused:

```
Error from server (Forbidden): pods "stargate-postgres-789985659d-s749s" is
forbidden: User "alkazako@redhat.com" cannot get resource "pods" ...
```

Handing over the pod name does not help — the check is the same. And
`oc auth can-i create pods/portforward --as=…` answers **no** while the raw
SubjectAccessReview answers **true**, because the 4.21 client mangles the
subresource against the 4.18 server; the `can-i` answer would have hidden the
working half of the grant.

**Near-miss — `get pods` cannot be granted namespace-wide.** Every deployment
that carries `STARGATE_DATABASE_URL` carries it as a literal env value, and it
is `user=stargate` with a 20-character password: the **superuser**. A broad pod
read would have handed over exactly the credential the role exists to avoid. The
grant is scoped with `resourceNames` to the postgres pod instead.

**Defect — the password is not the gate, and the Secret is unreachable anyway.**
`alexey_ro` has no `get secrets`, so `secret/alexey-ro-db` was never readable by
him. It turns out not to matter on this path: `pg_hba.conf` carries
`host all all 127.0.0.1/32 trust` and a port-forward arrives on loopback, so the
session is not challenged for a password at all — measured by logging in as
`alexey_ro` with an empty password. The boundary is the RBAC grant, not the
Secret. That is now written down rather than assumed.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~18:05 | `alexey_ro` (database) | Password rotated: Secret deleted, script re-run with `STARGATE_RO_SECRET=alexey-ro-db` (`18430d60…` → `1b6272bd…` on a sha256 of the value) | The value had been printed into a session twice by a redaction pattern that expects `: "` where the jsonpath emits `:"`. Rotation is cosmetic for the loopback path and correct for any future network-routed client. Role and 43-table grant re-applied unchanged. | delete the Secret and re-run the script |
| ~18:12 | `role/alexey-postgres-get` + `rolebinding/alexey-postgres-get` (`stargate`) | `get pods` with `resourceNames: [stargate-postgres-789985659d-s749s]`, bound to `alkazako@redhat.com` | The second half of the port-forward grant. Namespace-wide `get pods` would expose the superuser URL from four pod specs. | `oc delete role,rolebinding alexey-postgres-get -n stargate` |

The pinning is per pod name, so it goes stale on any postgres restart — this pod
has run 138 days, which is why it looked stable. `scripts/refresh-readonly-portforward.sh`
re-pins it and prints the exact `oc port-forward pod/...` line to hand over;
`docs/operating/read-only-db-access.md` now says to re-run it after a postgres rollout, and
its connect section no longer names `secret/stargate-ro-db`, `user=stargate_ro`,
or `deploy/stargate-postgres` (all three were wrong for a named role).

Verified end-to-end as the reviewer, through the tunnel, with the rotated
password:

| Check | Result |
|---|---|
| `oc port-forward pod/stargate-postgres-789985659d-s749s 15433:5432` as `alkazako@redhat.com` | `Forwarding from 127.0.0.1:15433 -> 5432` |
| `select current_user, count(*) from runs` | `alexey_ro`, 909,434 |
| `select count(*) from evidence` | `permission denied for table evidence` |
| `delete from runs where false` | `cannot execute DELETE in a read-only transaction` |
| `oc get pods` as the reviewer | still `Forbidden` — no pod specs, no superuser URL |
| `get secrets`, `create pods/exec` as the reviewer | `no`, `no` |

Not changed: the `stargate-postgres-ingress` NetworkPolicy (the tunnel goes
through the kubelet), and the 11 excluded relations.

## 2026-12-07 ~19:50 — an out-of-band rollout for a feed that only advanced when someone looked

Three PRs, merged in order and shipped the same evening because the second one
fixes a live blind spot rather than a cosmetic one: the reclamation feed had
been frozen since 3 Dec, so every investigation of a teardown ran without
lifecycle evidence.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 19:41–19:45 | `main` | `#220` → `cafb0cf`, `#221` → `e846682`, `#222` → `a02110f`, merged one at a time and each verified green before the next | `#222` schedules the AAP cache refresh and publishes three investigation metrics; `#220` fixes the reviewer's port-forward; `#221` is the workflow-architecture doc (static, no runtime surface). | `git revert -m 1 a02110f` (then `e846682`, `cafb0cf`) |
| 19:47 | build `stargate-api-364` | api `sha256:5def238b…` → `sha256:0de1400c…` (98 s) | Built at `a02110f` with `oc start-build --from-dir=.` from a clean checkout (`git status` empty), so the tree sent is the merge commit. Build 363 was the same tree via `git archive` + `--from-file` and **failed**: the binary builder received `stargate-src-a02110f.tar` as a single file and looked for `Containerfile` at the top of an unextracted archive. `--from-dir` is the form that works; the archive route is a dead end, recorded so nobody retries it. | rebuild from `a02110f`; previous digest api `sha256:5def238bfc84f1f3f368ed5d21d70c3ad835df68c604c86ac08a3a63b7d3e0ea` |
| 19:49 | `deploy/stargate-api` | image → `sha256:0de1400c…`, revision 568 → 569, ReplicaSet `stargate-api-55c587b4c8`; `limits.cpu: 2` and the `oauth-proxy` sidecar untouched | API first, as always. No scanner build: none of the three PRs touches `cli/`, `collectors/` or `engine/`, so `deploy/stargate-scheduler` was left at `sha256:152ac167…` deliberately — a rebuild would have been a no-op image with a new digest to trust. | `oc set image deploy/stargate-api -n stargate api=…stargate-api@sha256:5def238bfc84f1f3f368ed5d21d70c3ad835df68c604c86ac08a3a63b7d3e0ea` |

The change is small and the measurement is the point. Before the rollout, the
`_shared._aap_cache` that `_record_gap_detections` reads was written only at
startup and by a `/dashboard/deployments` page load, so reclamation ground
truth advanced when a human happened to look: 10 zero-days in the three weeks
to 7 Dec, and a batch of **1,325** `lifecycle_complete` records written at
**18:46** — during this session, by a page load, not by any schedule.

After the rollout, with no dashboard interaction at all:

| Check | Result |
|---|---|
| `_shadow_mode_loop` order in the running image | `_auto_resolve_incidents` → `_refresh_aap_cache` → `_record_gap_detections` (`inspect.getsource` inside the pod, so it is the deployed artifact and not the checkout) |
| first gap cycle after start (19:57) | `Gap detections: 348 evaluation records created, 1542 refreshed` |
| `lifecycle_complete` rows written since the new pods started | 506 |
| `stargate_lifecycle_outcome_age_seconds` | **3,798 s before**, **38 s after** — the gauge the feed cannot fake, because refreshed gap episodes keep their own timestamps current |
| `stargate_investigation_review_backlog` | 3,069 |
| `stargate_investigations_by_verdict` (7 d) | `TRANSIENT 76`, `ACTIONABLE 69`, `none 10`, `UNKNOWN 4` |
| pods / `/health` / restarts | 2/2 ready, 200 in 0.18 s, 0 restarts |

Not fixed by this rollout, and not claimed to be: `query_lifecycle_outcomes`
still matches on `lab_code`, and no gap record has ever carried a `sandbox-*`
lab_code, so a namespace still cannot find its own reclamation. The feed is now
current; it is not yet addressable. That is the namespace→lab_code identity
bridge, still an open decision.

## 2026-12-08 ~18:29–18:35 — ocpv01 and ocpv02 join the fleet, 8 clusters

Config only: no image was rebuilt — both Deployments kept their digests
(scheduler `152ac167…`, api `0de1400c…`) and the restarts are ordinary
config-induced rolls. What made it possible were writes to the two lab clusters
themselves, explicitly approved in session: a scanner identity on each,
matching the pattern the other six use
(`system:serviceaccount:default:stargate-scanner`, bound to `cluster-reader`).

The 8 Dec measurement (`docs/reports/top-failures-2026-12-08.md`) counted 321 labs
outside every number because these two clusters were absent from
`STARGATE_CLUSTERS`; at onboarding they held 295 and 45 live `sandbox-*`
namespaces respectively.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~18:29 | ocpv01, ocpv02 (on each cluster) | `oc create serviceaccount stargate-scanner -n default`; `oc adm policy add-cluster-role-to-user cluster-reader -z stargate-scanner -n default`; Secret `stargate-scanner-token` (type `kubernetes.io/service-account-token`) in `default` | Durable read-only credentials matching the fleet convention — every other cluster scans as `stargate-scanner`. Verified as the SA: `get pods`/`events`/`namespaces` cluster-wide = yes; `create deployments`, `delete namespaces` = no. The operator-supplied `oc login` tokens were OAuth user tokens with `expiresIn 86400` — good for a day, wrong for a deployment, and were not wired in. | per cluster: `oc delete secret stargate-scanner-token -n default`; `oc adm policy remove-cluster-role-from-user cluster-reader -z stargate-scanner -n default`; `oc delete serviceaccount stargate-scanner -n default` |
| ~18:32 | `secret/stargate-kubeconfigs` | +keys `kubeconfig-ocpv01`, `kubeconfig-ocpv02` (16 keys now) | The scheduler resolves `kubeconfig-<cluster>` from this mounted secret; a key without a roster entry is inert. | `oc patch secret stargate-kubeconfigs -n stargate --type=json -p '[{"op":"remove","path":"/data/kubeconfig-ocpv01"},{"op":"remove","path":"/data/kubeconfig-ocpv02"}]'` |
| ~18:33 | `deploy/stargate-scheduler`, container `scheduler`, `args` | `--clusters ocpv03,…` → `--clusters ocpv01,ocpv02,ocpv03,ocpv04,ocpv06,ocpv07,ocpv08,ocpv09` | The roster lives in args, not only env — the 2026-11-21 lesson that an env change alone does nothing. | `oc patch deploy stargate-scheduler -n stargate --type=strategic -p '{"spec":{"template":{"spec":{"containers":[{"name":"scheduler","args":["--clusters","ocpv03,ocpv04,ocpv06,ocpv07,ocpv08,ocpv09","--api-url","http://stargate-api:8090","--no-babylon","--tier1","300","--tier2","900","--tier3","300","--batch","25","--tier3-independent"]}]}}}}'` |
| ~18:33 | `deploy/stargate-scheduler`, env `STARGATE_CLUSTERS` | JSON dict 6 → 8 entries | Second of the three roster places. | `oc set env deploy/stargate-scheduler -n stargate --containers=scheduler 'STARGATE_CLUSTERS={"ocpv03":"kubeconfig-ocpv03","ocpv04":"kubeconfig-ocpv04","ocpv06":"kubeconfig-ocpv06","ocpv07":"kubeconfig-ocpv07","ocpv08":"kubeconfig-ocpv08","ocpv09":"kubeconfig-ocpv09"}'` |
| ~18:34 | `deploy/stargate-api`, container `api`, env `STARGATE_CLUSTERS` | CSV 6 → 8 names | Third roster place; the API reads the CSV form. Generations moved scheduler 77→79, api 576→577; images unchanged. | `oc set env deploy/stargate-api -n stargate --containers=api 'STARGATE_CLUSTERS=ocpv03,ocpv04,ocpv06,ocpv07,ocpv08,ocpv09'` |

Verified after rollout: scheduler reports `Clusters: 8` with all eight started,
ocpv01 and ocpv02 green on their first cycles; both kubeconfig files present
under `/opt/app-root/src/secrets/`; runs landing within two minutes (ocpv01 21
runs / 20 distinct namespaces, ocpv02 19 / 18). Watch item, not a blocker: the
tier3 threads are per-cluster and the scheduler's 5 CPU is shared, so ocpv04's
5.77 h sweep deserves a freshness re-check now that two more clusters contend —
it was degraded before this change and this change did not fix it.

## 2026-12-08 ~20:40–21:20 — an out-of-band release for the top-5 measurement, and a red merge that nothing stopped

Explicitly approved by the operator on a Tuesday: merge the PRs, build, deploy.
The runtime delta is zero — everything in this release is docs plus one
SELECT-only script — so the images are behaviorally identical to their
predecessors. They exist so that what runs is `main`, and so
`scripts/top_failure_measurement.py` is available inside the pod against the
in-cluster database (verified below). That trade is recorded here rather than
presented as an improvement.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 20:42 | `main` | `#223` → `cd10d26` (squash) | The 7 Dec config-log entry, read and approved. | `git revert cd10d26` |
| 20:44 | `main` | `#224` → `60ad90f` (squash) — **CI red at the moment of merge** | The top-5 measurement (docs, HTML, script). `test_docs_index_covers_every_top_level_doc` failed: the new doc was not linked from `docs/README.md`. Nothing enforces checks on merge — there is no branch protection — so `gh pr merge` went through on a red run. Recorded as a process gap, not a one-off: the same path merges the next red PR just as quietly. | `git revert 60ad90f` |
| 20:56 | `main` | `#225` → `0b3bae2` (squash), CI green | The one-row fix: link the doc from the docs index. Main was green again before anything was built. | `git revert 0b3bae2` |
| 21:01 | build `stargate-api-365` | api `sha256:0de1400c…` → `sha256:05778865…`, built `--from-dir` from a clean worktree of `0b3bae2` | The working `--from-dir` form, per the build-363 lesson. | rebuild from `0b3bae2`; previous digest api `sha256:0de1400c26dc275f9b97eee0aa0330baff6db8412e9438d209465390438f19c0` |
| 21:03 | `deploy/stargate-api` | image → `sha256:05778865…`, generation 578, 2/2 ready, `/health` 200 | API first, as always. | `oc set image deploy/stargate-api -n stargate api=…stargate-api@sha256:0de1400c26dc275f9b97eee0aa0330baff6db8412e9438d209465390438f19c0` |
| 21:05 | build `stargate-scanner-57` | scanner `sha256:152ac167…` → `sha256:14fea1f0…`, same clean worktree | Second of the pair. | rebuild from `0b3bae2`; previous digest scanner `sha256:152ac16789de2f39d3f7ae2ed5f55b58bb0cc03ecc7a4610dcf6789e9fad7f78` |
| 21:06 | `deploy/stargate-scheduler` | first attempt set `…stargate-scanner@14fea1f0…` — a digest with the `sha256:` algorithm prefix stripped. The kubelet refused it (`InvalidImageName`, 26 inspect failures) and the rollout stalled at the progress deadline. | The reference format requires the algorithm: `@sha256:<hex>`. The prefix was removed by a `sed` while composing the command. Meanwhile `maxUnavailable: 0` kept the old pod serving the whole time, so scanning never stopped — the stalled rollout was visible, not harmful. Recorded so nobody strips the prefix again. | corrected in place below |
| 21:17 | `deploy/stargate-scheduler` | image → `sha256:14fea1f0…`, generation 81, 1/1 ready | The corrected rollout. Startup log: `Clusters: 8`, all eight started, ocpv01 and ocpv02 green. | `oc set image deploy/stargate-scheduler -n stargate scheduler=…stargate-scanner@sha256:152ac16789de2f39d3f7ae2ed5f55b58bb0cc03ecc7a4610dcf6789e9fad7f78` |

Frontend (`sha256:1eb63657…`) and babylon-worker (`sha256:945cc2f3…`) were left
untouched: no code path changed for them, and rolling them would repeat the
identical no-op-image trade without even the in-pod script as a justification.

After the rollout `/health` is `degraded` on `tier3: stale` alone — the
pre-existing ocpv04 sweep condition, older than this deploy and older than
today's cluster additions. A scheduler restart also resets every cluster's
tier3 cycle, so some staleness in the first hours after a rollout is expected;
the honest check is the freshness gauge a few hours on, not the minute after.

End-to-end check that the deploy delivered what it existed for — the
measurement script running inside the api pod, in-cluster, no port-forward:

```
$ oc exec deploy/stargate-api -c api -- sh -c \
    'cd /opt/app-root/src && python3 -m scripts.top_failure_measurement \
     --days 1 --top 3 --database-url "$STARGATE_DATABASE_URL"'

Top failure classes — last 1 days
  6,661 failing evaluations · 924 labs · 18 clusters · 33 distinct classes
 1  showroom_not_reachable    424 labs
 2  service_has_no_endpoints  366 labs
 3  namespace_missing         197 labs
```

The 24-hour ranking is led by the real failure classes with the teardown
artefact pushed to third — the corrected ordering from the 8 Dec measurement,
now produced by the deployed image rather than by a laptop.

## 2026-12-09 ~01:00–01:30 — a second out-of-band release: four PRs, three verified live

Operator-approved. All four PRs merged one after another, each already green
independently; main CI on the final head (`5686767`) confirmed green before
anything was built.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~01:05 | `main` | `#226` → `6061758` (8 Dec release record), `#227` → `feb73c5` (credential cluster name), `#228` → `489462f` (AAP patterns), `#229` → `5686767` (runner-event signal) | #226 documents the previous release; #227 stops credential probes appearing as pseudo-clusters; #228+#229 shrink `unclassified`, driven by the audit of the unknown classifications. | `git revert 5686767 489462f feb73c5 6061758` |
| 01:11 | build `stargate-api-366` | api `sha256:05778865…` → `sha256:5ab3c09f…`, built `--from-dir` from a clean worktree of `5686767` | **API-only.** All three code changes run in the API pod: the AAP collection and `functional_alignment` ingestion, the credential-health loop, and the classifier reading `failure-classes/aap.yaml`. The scheduler imports none of the touched modules, and the babylon-worker's use of `collect_aap_jobs` is metrics-only (`save_aap_metrics` — counts, unaffected by the signal fix), so per the 7 Dec no-op-image doctrine the scanner image was deliberately left at `sha256:14fea1f0…` and babylon-worker at `sha256:945cc2f3…`. | rebuild from `5686767`; previous digest api `sha256:057788657009ad559a7a0ab56ef86bd42282e828d262538598874cb97915b055` |
| 01:13 | `deploy/stargate-api` | image → `sha256:5ab3c09f…`, generation 579, 2/2 ready, 0 restarts | API first, as always. | `oc set image deploy/stargate-api -n stargate api=…stargate-api@sha256:057788657009ad559a7a0ab56ef86bd42282e828d262538598874cb97915b055` |

Verified live, per fix:

- **#227** — a forced `run_credential_check` (14 credentials) wrote
  `cluster_name` as `ocpv01`…`ocpv09`, zero `kubeconfig:` prefixes, and
  ocpv01/ocpv02 **pass** on the 365-day tokens minted during onboarding.
  ocpv04 still fails `credential_no_expiry` — pre-existing, untouched.
- **#229** — the first post-rollout AAP ingestion touched 189
  previously-no-signal events and recovered a real failing task for 144 of
  them (`Install helm command`, `Enable and Start showroom service`,
  `Wait till VM is running`…) and a real error for 166. A manual collection
  in the pod shows **3 no-signal events per 24 h, down from ~96/day**.
- **#228** — brand-new failed events classify: `argocd_convergence_timeout`,
  `ansible_playbook_bug` (408 events in the re-ingested 24 h window — the
  `Finalization of task args` shapes with signal now flowing), and the new
  forward unclassified rate is **23%** on the first 13 new events, against
  ~60% before.

Two honest limits, both already noted in the PRs: healed events keep their
stored `unclassified` class because the `functional_alignment` update path
refreshes `normalized_error`/`raw_evidence` but never re-classifies — a
backfill is a separate decision; and 13 new events is a small morning sample,
so the 23% is direction, not a rate. `/health` remains `degraded` on
`tier3: stale` for ocpv04 alone — the pre-existing sweep arithmetic, older
than any of this.

## 2026-12-09 ~15:35–15:50 — two data repairs, both undo-kept

In the 23 Nov tradition: single-purpose, reversible, counts verified. No
image changed and no running code is touched by either.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~15:35 | `evaluations.cluster_name` | **2,862 rows** `kubeconfig:<cluster>` → `<cluster>`; undo table `evaluations_kc_rename_undo_20261209` | `#227` stopped writing the prefixed form at 01:13, but history kept it, so every cluster-grouped query still carried credential probes as pseudo-clusters. Verified: zero prefixed rows remain; the renamed rows now count under `ocpv01`…`ocpv09`. | `UPDATE evaluations e SET cluster_name=u.old_cluster_name FROM evaluations_kc_rename_undo_20261209 u WHERE e.id=u.id;` |
| ~15:50 | `source_events.failure_class` + linked `evaluations.failure_class` | **7,993 of 50,009** signal-bearing unclassified AAP events re-classified; `unclassified` 77,472 → 69,479; undo log `aap_class_undo.jsonl` (7,993 lines); human-corrected evaluations skipped by the script | `#229` healed the stored text but the ingest update path never re-classifies, and `#228`'s patterns only apply forward. Dry-run reviewed before applying: top gains `ansible_playbook_bug` 1,572, `json_decode_error` 1,276, `argocd_convergence_timeout` 820, `olm_installplan_timeout` 701; every touched row was state `new` — no reviewed or suppressed event affected. The remaining 42,016 signal-bearing rows match no pattern and stay unclassified honestly; the 27,463 no-signal rows are the collector-level gap that only upstream enrichment fixes. | replay the undo log per line: `UPDATE source_events SET failure_class=<old> WHERE id=<id>`, and the same class for evaluations linked through `source_event_id`. |

The re-classification is `scripts/backfill_aap_classification.py` (committed
with this entry): dry-run by default, `--apply --backup` writes the JSONL
undo log before updating, classification mirrors ingest exactly (registry
lookup on `error + failing_task + role`, source `aap2_grafana`).

## 2026-12-09 ~14:50–15:00 — a third out-of-band release: GeoLux retry and reclamation TTR

Operator-approved. `#230`, `#233`, `#232` merged in that order (`#232` rebased
over `#230`'s config-log append — the two 9 Dec sections now sit in
chronological order), main CI green on the final head `366c535` before
anything was built.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~14:50 | `main` | `#230` → `6190c52`, `#233` → `aeebe1d`, `#232` → `366c535` | The 8 Dec release record; reclamation TTR (the only resolution type still written had never carried a duration); the two data repairs with their script. | `git revert 366c535 aeebe1d 6190c52` |
| 14:53 | build `stargate-api-367` | api `sha256:5ab3c09f…` → `sha256:37ce1ea1…`, built `--from-dir` from a clean worktree of `366c535` | Carries the two API runtime changes that were waiting in main: `#231` (GeoLux Retry-After, merged at ~14:05) and `#233` (reclamation TTR). Scanner image deliberately untouched — no scanner-path code changed. | rebuild from `366c535`; previous digest api `sha256:5ab3c09f3b3111dcc4b3363798cc905aafa638b8453627299c67bf3c3ac77d5c` |
| 14:53 | `deploy/stargate-api` | image → `sha256:37ce1ea1…`, 2/2 ready, 0 restarts | API first, as always. | `oc set image deploy/stargate-api -n stargate api=…stargate-api@sha256:5ab3c09f3b3111dcc4b3363798cc905aafa638b8453627299c67bf3c3ac77d5c` |

Verified live within the first minute of the new pods:

- **GeoLux counters exist and count**: `stargate_geolux_delivered_total 60`,
  `stargate_geolux_delivery_failures_total{status="429"} 4`. The drop rate is
  a metric now. The 429s themselves persist — the rate limit is server-side
  (GeoLux), so the client fix stops the hammering and makes the loss visible,
  but does not change what the server allows.
- **Reclamation TTR**: no reclamation landed in the first minutes (they
  arrive with destroy jobs as labs finish); the behaviour is pinned by
  tests — episode-start detection, NULL for healthy teardowns — and the live
  confirmation will accumulate on its own.
- `/health` `degraded` on `tier3: stale` for ocpv04 alone — pre-existing,
  older than everything in this entry.

Correction to the previous entry: the two data repairs ran at **~14:35 and
~14:50 UTC**, not 15:35–15:50 as recorded — the writer converted CST to UTC
incorrectly, which is precisely the clock trap the fleet documentation warns
about. The `When (UTC)` values in that section should read `~14:35` and
`~14:50`.

## 2026-12-09 ~16:20 — pin the sandbox-api metrics URL before the default comes out of the code

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~16:20 | `deploy/stargate-api`, container `api`, env `STARGATE_SANDBOX_API_METRICS_URL` | unset → `http://sandbox-api.babylon-sandbox-api.svc:8080/metrics` | The collector has been running on this value only because it was **hardcoded as the code default** — the env var was never set on any deployment. The M1 gate fix (#236) removes the hardcoded default so foreign installs degrade to off instead of retrying an internal URL; pinning the RHDP value explicitly first means production behavior is identical before and after the code change. Verified: env present on the new pods, rollout clean, `/health` unaffected. | `oc set env deploy/stargate-api -n stargate --containers=api STARGATE_SANDBOX_API_METRICS_URL-` |

## 2026-12-09 ~21:20 — the Apache-2.0 / GHCR / placement-identity release

Out of band, on a Wednesday, at your explicit approval. `main` is `524557e`,
which carries `#244` (pull secrets as a value, RHDP defaults out of the chart),
`#245` (GHCR publishing in CI), `#246` (Apache-2.0), `#247` (C1 lifecycle
classification), `#248` (placement identity, the C1 evidence path) and `#249`
(warm-up in the top-failures measurement, plus its HTML copy).

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 21:12 → 21:19 | build `stargate-api-368` | api `sha256:37ce1ea1…` → `sha256:416f8fc0…` | Built at `524557e` with `oc start-build --from-dir=.` from a clean checkout, so the tree sent is the merge commit CI tested. | rebuild from `524557e`; previous digest `37ce1ea1…` (build 367) |
| 21:16 → 21:19 | build `stargate-scanner-58` | scanner `sha256:14fea1f0…` → `sha256:653123da…` | Same tree, same command. Carries `#248`'s Babylon placement collector, which runs in the scanner image. | rebuild from `524557e`; previous digest `14fea1f0…` (scanner 57) |
| ~21:20 | `deploy/stargate-api` | api `37ce1ea1…` → `416f8fc0…`, rolled first | API before scanner, as every release here does: the new API digests whatever namespace the caller sends, so collisions stop before the collector change lands. Rollout clean, 2/2 ready, 0 restarts, `/health` `200 ok`. | `oc set image deploy/stargate-api -n stargate api=…stargate-api@sha256:37ce1ea1ff762e0cf136c6038dc9e91cbd511c7e3b0b77d99aeea4bd8cca11b8` |
| ~21:22 | `deploy/stargate-scheduler`, `deploy/stargate-babylon-worker` | scanner `14fea1f0…` / `945cc2f3…` → `653123da…` | Both run the scanner image. Scheduler is scanning all eight clusters after the roll; the Babylon worker is collecting. | `oc set image deploy/stargate-scheduler -n stargate scheduler=…@sha256:14fea1f0d2a2d31cb79a344cb19847310fc9fb6beafb1baa4b5701a82869e4c1`; `oc set image deploy/stargate-babylon-worker -n stargate babylon-worker=…@sha256:945cc2f3bab73d1d563c4e52739d4f72d1f66a89e8ea9070613a495c72c1f895` |
| ~21:23 | `deploy/stargate-worker`, `deploy/stargate-beat` | api `7d3e51fc…` → `416f8fc0…` | Both are at **0 replicas**, so nothing runs differently today. They had been left on the pre-`#181` image since the November release; pointing them at build 368 means a future scale-up no longer starts stale code. | same `oc set image`, back to `7d3e51fc…` |
| ~21:14 | `alembic` | `s0b1c2d3e4f5` → `t1c2d3e4f5a6` → `u2d3e4f5a6b7` | Two migrations were pending, not one: `#247`'s `evaluations.lifecycle_state` and `#248`'s `lab_placements`. Ran from `524557e` over a port-forward, **before** any pod ran the new code, so a failure could not be hidden by `init_db()`'s `create_all` fallback. | no down migration was run; both are additive (`DROP COLUMN` / `DROP TABLE` are the downgrades) |
| ~21:25 | `scripts/grant-readonly-db.sh` | re-applied | `readonly_role.sql` now lists `lab_placements`; re-running grants it. Verified: `stargate_ro` has `SELECT` on `lab_placements` and `evaluations`, 44 table grants, no access to the credential tables. | see `docs/operating/read-only-db-access.md` |

### The migration was blocked, and the blocker is a standing defect

The first `alembic upgrade head` aborted with `LockNotAvailable` after 5 s. The
cause was not the migration: two sessions had been **idle in transaction for 391
and 314 seconds** holding `AccessShareLock` on `evaluations`, from both API pods
(`10.128.5.59`, `10.130.2.112`). `ADD COLUMN` needs `ACCESS EXCLUSIVE`, so those
two readers blocked it indefinitely.

`idle_in_transaction_session_timeout` is **`0`** (disabled) on this database.
With `statement_timeout=30s` and no idle-transaction timeout, any API request
that opens a transaction and then stalls pins a lock on `evaluations` until the
connection cycles — which also blocks autovacuum, not just DDL. The two sessions
were terminated (`pg_terminate_backend`, read-only transactions, nothing lost)
and the migration then applied on the first attempt with `lock_timeout=3000`.

Recommendation, not done today: set `idle_in_transaction_session_timeout` to
something bounded (5–10 min) so a stalled reader cannot pin a lock for six
minutes again. That is a server-level setting, so it belongs in its own change
with its own log entry, and it should be checked against the longest legitimate
transaction the API opens before being set.

### What this release does not do yet

- **`lab_placements` is empty at the time of writing.** The table exists and the
  code path is live, but the Babylon worker records placements near the end of a
  collection cycle, and a cycle spends ~200 `oc get resourceclaim` calls mapping
  GUIDS to catalog items — several minutes, unchanged from the old image. C1 is
  therefore still inert: it needs placements before it can reclassify a reclaim.
- **No `helm upgrade` was run.** The release is `oc set image` plus
  `values-infra01.yaml` pinned to the same digests. A straight `helm upgrade`
  would drop `STARGATE_DRY_RUN` (live `true`, code default `false`) and turn
  remediation from a dry run into an executing one — see
  `docs/operating/helm-reconciliation.md`. The release is still revision 7, status
  `failed`, and still needs reconciling on a Friday.
- **`scripts/deploy-infra01.sh` cannot run against these values.** It always
  passes `--set oauth.cookieSecret=…`, and `values-infra01.yaml` sets
  `oauth.cookieSecretExisting: true`; the chart's `oauth.yaml` fails on both
  being set. `helm template` with the values file and no `--set` renders; the
  script needs its OAuth branch fixed before it is the deploy path again.

### Update, 2026-12-10 ~03:45 UTC — C1 is live, and here is what it actually does

The paragraph above was true when written at 21:20 and stopped being true one
worker cycle later. Recorded rather than rewritten.

`lab_placements` filled at 21:27 (`456 namespace→lab-code pairs from 2899
subjects`) and has grown since: **745 placements, 13 distinct lab codes, 480
seen in the last 15 minutes**. The code count is small because placement is
concentrated in the large catalog items — `ZT-RHEL-BU-LAB-DEVELOPER-CNV` (384
namespaces), `LB2144` (181), `ZT-ANS-BU-LAB-DEVELOPER-CNV` (128) — one subject
per lab namespace.

C1 then fired. As of 03:43 UTC `evaluations` holds **165 rows with
`lifecycle_state='reclaimed'`**, all `outcome='pass'`, across 53 namespaces,
and **all 165 resolve to a placement row** — no row was tagged by inference.

The join is `evaluations.lab_code` (which contains the *namespace*, legacy
naming) → `lab_placements.namespace` → `lab_code` → `resolution_records`. That
last hop fans out: 745 placement rows sharing 13 codes against 41,785
resolution rows makes a naive count report **1,374,100**, which is not a number
of anything. Corrected with `count(DISTINCT r.id)` it is **9,302 of 41,785
resolution records (22%)** reachable through the placements stored so far.
Anyone quoting the first number would be quoting row multiplication.

What C1 does not cover, measured in the same window:

- **682 of the 2,291 namespaces evaluated in six hours have a placement row
  (30%).** The rest are invisible to C1 by construction: placements are
  observed from the control plane the Babylon worker reads, and labs
  provisioned elsewhere never appear there.
- Of 95 namespaces still failing `namespace_missing` over six hours, 9 had both
  a placement and a resolution record. All 9 are the documented exclusion
  working as designed — the lab's last pass is newer than the reclaim, or the
  reclaim postdates the failure and the lab has since run again.
- In the **last 30 minutes** all 12 remaining `namespace_missing` failures are
  namespaces with no placement row. There are currently no absences that C1
  should have reclassified and did not.

So the honest summary: C1 is correct where it can see and blind on 70% of the
fleet it evaluates. Closing that gap is a collector problem (observe placements
on every provisioning cluster, not one control plane), not a classification
problem.

## 2026-12-10 ~14:50 — annotate the Secret, then correct the missing-cluster threshold

Two production writes, approved on 10 December, both ahead of Friday's storage
change. Neither is a release: no build, no image, no rollout. The first is a
precondition for the change described in `docs/operating/helm-reconciliation.md`: live
`postgres` runs a **300Gi** PVC while the chart renders **80Gi**, so the
"storage fix" is a *shrink* that removes the brake, and the Secret has to be
protected before that can happen. The second is drift between the chart and the
live rule, silent in the direction that hurts: a threshold of `< 5` against an
eight-cluster fleet reports nothing when three clusters stop publishing.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~14:52 | `Secret/stargate-secrets`, namespace `stargate` | Added `helm.sh/resource-policy: keep`. Metadata only; no key changed, no pod restarted. | Helm skips deleting a resource carrying this annotation when it leaves the release. Without it, the `postgres.storage` change that removes the PVC brake would arm a Secret deletion on the next upgrade or uninstall — and the Secret is not recoverable from the chart. It must exist before that change, not after. | `oc annotate secret stargate-secrets -n stargate helm.sh/resource-policy-` |
| ~14:53 | `PrometheusRule/stargate-alerts`, group `stargate.scanner`, rule `StarGateClusterMissing` | `count(count by (cluster) (stargate_cluster_health)) < 5` → `< 8` | The chart renders this threshold from `scanner.clusters`, which holds eight names, so the live `< 5` was stale drift from an earlier five-cluster fleet. At five, three clusters could vanish for 20 minutes with no alert; the review that found it also found the rule's own description claiming it compares against `scanner.clusters`. | `oc -n stargate patch prometheusrule stargate-alerts --type=json -p '[{"op":"replace","path":"/spec/groups/2/rules/1/expr","value":"count(count by (cluster) (stargate_cluster_health)) < 5"}]'` (indices as of generation 4; re-derive them if the object changes) |

Verified after the writes, not inferred:

- `oc get secret stargate-secrets -o jsonpath='{.metadata.annotations}'` returns
  `{"helm.sh/resource-policy":"keep"}`.
- The `PrometheusRule` went from generation 3 to 4. Group and rule counts are
  unchanged (`stargate.availability` 2, `stargate.tier3` 2, `stargate.scanner` 4);
  exactly one expression differs.
- Thanos (`/api/v1/rules?type=alert`) serves the rule as
  `count(count by (cluster) (stargate_cluster_health{namespace="stargate"})) < 8`,
  `for` 1200s, state `inactive`, zero alerts. The injected `namespace` matcher is
  the operator's; the stored expr does not contain it. `inactive` at ~14:56 means
  all eight clusters are currently publishing.

The chart already renders `< 8` from `values-infra01.yaml`, so Friday's upgrade
should produce this same expression. A diff there means the values file and the
live object have diverged again — check it at step 5 of
`docs/operating/helm-reconciliation.md` rather than assuming the upgrade fixed it.

## 2026-12-10 ~16:22 — an out-of-band release: helm revision 8, the first that ever succeeded

Explicitly approved out of band ("merge in order and commit to main and build
and deploy"), on a Thursday. Unlike the 23 November entry, this one is a real
release: a new image digest, a new chart revision, a rollout of four of the five
Deployments. Revision 8 is the first successful revision in the release's
history — revisions 1 through 7 all failed, 1 on 2026-06-12 and 7 on 2026-07-17.

The upgrade command, complete:

```bash
helm upgrade stargate deploy/helm/stargate -n stargate \
  -f deploy/helm/stargate/values-infra01.yaml \
  --take-ownership
```

No `--reuse-values` (rev 7's stored `oauth.cookieSecret` collides with
`oauth.cookieSecretExisting: true` and fails at template time) and **no
`--atomic`**. Rev 7's stored `Secret/stargate-secrets` has **zero** data keys
against eleven live, so a rollback would have blanked every credential on the
next pod start. Fixing forward, with `~/stargate-secrets-2026-12-10.yaml`
(mode 600, eleven keys) taken beforehand, was the only safe failure path.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 16:22:39 | `helm` release `stargate` | Rev 7 (`failed`) → rev 8 (`deployed`), `--take-ownership` | The chart now describes the pod templates, the image pins match production (#268), the Secret is protected and the PVC no longer asks for a shrink. See `docs/operating/helm-reconciliation.md` §5.1 for the sequence as it ran. | **None.** A `helm rollback 8 7` would restore the zero-key Secret. Forward-fix only. |
| 16:22 | `Deployment/stargate-api` | Image `416f8fc0…` → `e0125394…` (build 369 of `2cdab42`, 12 MB `git archive` context), 10 env entries added at code defaults, 2Gi limit | The chart pinned build 368, which predates #267's `cluster_name` validator. All ten additions are inert: `gate_enabled()` returns `False` when unset (`engine/functional_alignment.py:30`), snapshot retention/batch defaults are already 7/1000 (`api/app.py:1492`). | `oc set image deploy/stargate-api -n stargate api=…stargate-api@sha256:416f8fc053ef917ea05e25bb7ca236b17093ebd3b6187fb6cfc1fb6debee4fad` |
| 16:22 | `Deployment/stargate-scheduler` | Memory limit 2Gi → 4Gi (#266) | Measured 7-day peak 1,864 MiB against the 2,048 MiB limit, four OOMKills on 10 December; the same process also runs Babylon collection, the scan-history writer and five cluster workers. | `oc -n stargate set resources deploy/stargate-scheduler --limits=memory=2Gi` |
| 16:22 | `Deployment/stargate-postgres` | Memory limit 2Gi → 4Gi (#266) **and a stalled rollout** | Working set pinned at 2,047 MiB for a day — page cache for Ceph RBD reads, not heap (`shared_buffers` 128 MiB, database 110 GB). The rollout then deadlocked on `Multi-Attach`: the chart sets no `strategy`, so `RollingUpdate` on a `ReadWriteOnce` claim creates the new pod before the old one releases the volume, and removes the old pod only once the new one is Ready. | `oc -n stargate set resources deploy/stargate-postgres --limits=memory=2Gi` (and see the strategy fix, PR #269) |
| 16:29 | `pod/stargate-postgres-789985659d-s749s` | Deleted with `--grace-period=60` to free `pvc-a99f0791-…` | The only way out of the deadlock, and it was taken deliberately: the intended restart happened, 30 seconds of database downtime, rather than a rollout that never completes. New pod `1/1 Running` in ~30 s. | n/a — the pod was the old ReplicaSet |
| 16:22 | `PersistentVolumeClaim/stargate-postgres-pvc` | Chart value only: 80Gi → 300Gi. **The claim was not touched.** | The bound claim has been 300Gi since 2026-11-30. Matching it turns the PVC patch from a rejected shrink into a no-op. That rejection had been the error which stopped helm's delete pass from reaching `Secret/stargate-secrets`; releasing it is safe only because the Secret carries `helm.sh/resource-policy: keep` (annotated 14:52Z, before this change). | Restore 80Gi in `values-infra01.yaml` only if the Secret's `keep` annotation is removed — never on its own |
| 16:22 | `PrometheusRule/stargate-alerts`, `ServiceMonitor/stargate-api` | Listed in the render, adopted for this run only. No annotation written. | `--take-ownership` appends the target objects to the "current" list, so the patch is `{}` and nothing is stamped. Verified after the upgrade: neither object has `meta.helm.sh/*`. **`--take-ownership` remains mandatory on every future upgrade** until they are adopted for real. | n/a |

Verified after the rollout, not inferred:

- `Secret/stargate-secrets`: eleven keys, `{'helm.sh/resource-policy': 'keep'}`
  intact. Helm's delete loop did run (pass 2 collected no errors, since the PVC
  patch became a no-op), so this is the annotation being tested for real.
- Both PVCs `Bound` at `300Gi` / `10Gi`, requests equal to capacity.
- All five Deployments at desired replicas; `api` 2 pods on
  `sha256:e0125394…`, `scheduler` and `postgres` 0 restarts, `babylon-worker`
  restarted on an env-list reordering only.
- Inside the running `api` pod: `sanitize_cluster_name("{{ x }}")` → `None`
  (with the warning log), `sanitize_cluster_name("ocpv06")` → `ocpv06`. The
  validator is in the image that is actually running.
- Live `StarGateClusterMissing` renders `count(count by (cluster)
  (stargate_cluster_health)) < 8`. The `last-applied-configuration` annotation
  still shows `< 5` — that is a stale record of the 24 November `kubectl apply`,
  not state.
- Database: 8,488,183 evaluations, 1,178,609 runs, 110 GB, newest row
  16:29:09Z — writers live after the restart.
- `/health`: `degraded`, `scanner_age_minutes: 1.0`, every component `ok` except
  `tier3: stale` on ocpv04/06/07/08. Pre-existing: those sweep ages are 7.9–13.2
  hours against a scheduler that had been up seven minutes, and ocpv01/02 at
  0.1–0.4 h show the tier-3 thread is working.

Not part of the release, and unchanged by it: `stargate-beat` and
`stargate-worker` still exist at 0 replicas on the old api digest — in neither
rev 7 nor the rev 8 render, so helm did not touch them.

Still open after the release: the `postgres` strategy fix (PR #269, in review),
and the 385 `evaluations` rows whose `cluster_name` is an unrendered template
(`cluster_name like '%{{%'`) — the validator stops new ones; the backfill needs
its own approval.

## 2026-12-10 ~16:40 — backfill: 385 template-valued `cluster_name`s to NULL

Approved after the release, as a data repair rather than a schema or config
change. `#267`'s `sanitize_cluster_name` stops *new* template values from being
stored; this fixes the rows written before it landed.

All 385 rows held one value:

```
{{ virt_bastion_ansible_host | default(base_bastion_ansible_host) }}
```

from `source-aap-*` runs, evaluated between 2026-11-10 10:10Z and
2026-12-10 05:26Z. An unrendered Jinja expression is not a cluster: it would
appear as its own series anywhere `cluster_name` is grouped, and it is exactly
what the validator now converts to `NULL` with a warning.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~16:40 | `evaluations.cluster_name` | `NULL` for the 385 rows matching `cluster_name LIKE '%{{%'`; everything else untouched | The value is an unrendered AAP template, not a cluster identity. New ones are rejected at write time by `db/cluster_identity.py`; these predate it. | Load `~/stargate-cluster-name-backfill-2026-12-10.csv` (mode 600, `id,run_id,cluster_name,evaluated_at`) into a temp table and `update evaluations e set cluster_name = b.cluster_name from b where e.id = b.id` |

Run as one transaction with an assertion, so a wrong row count rolls back
instead of committing:

```sql
DO $$
DECLARE n integer;
BEGIN
  UPDATE evaluations SET cluster_name = NULL WHERE cluster_name LIKE '%{{%';
  GET DIAGNOSTICS n = ROW_COUNT;
  IF n <> 385 THEN
    RAISE EXCEPTION 'expected 385 rows, got % — rolling back', n;
  END IF;
END $$;
```

Verified after the commit, not inferred: `NOTICE: updated 385 rows`;
`count(*) where cluster_name like '%{{%'` = **0** (was 385); total `NULL`
`cluster_name` 29 → **414** (+385, nothing else); the newest row kept advancing
(16:38:59Z), so writers were unaffected.

Not touched, and worth its own look later: **101,999 rows** carry an empty-string
`cluster_name` rather than `NULL`. That is a different pre-existing shape, and
grouping code may or may not distinguish the two; it was out of scope here.

## 2026-12-10 ~19:40 — the anomalous cap was the only cap, and 25 was starving it

A question about the Investigations page ("everything says 19h ago") led to the
budget, not the page. The queue was frozen because `auto_anomalous` is
effectively the only trigger left and its sub-cap is small.

Measured before the change:

- The 25 rows today are **24 distinct labs, one each**, created 00:00:42Z →
  09:02:50Z — a 9-hour burn, then a hard stop. Not one lab looping.
- Since that last row: **538 distinct failing labs** and **3,324 failing
  evaluations**, of which **0** were investigated.
- Attention across the 103 tracked namespaces: **85 anomalous, 18
  provisioning, 0 stuck**. 80 carry a `daily … budget` skip reason. The stuck
  path and its 400/day ceiling are idle — 7-day trigger mix is 90
  `auto_anomalous` to 2 `auto_stuck`.
- The page's "oldest waiting 19h ago" chip is
  `relativeTime(unreviewed[unreviewed.length-1].created_at)`, i.e. the oldest of
  a 25-row page that can no longer grow. It reads 19h because the page's oldest
  row is 00:00:41Z, not because anything is 19h stale per se.
- Unrelated to rev 8: the last investigation predates the release by 7 hours.

| When | Where | Change | Why | Revert |
|---|---|---|---|---|
| next helm upgrade | `deploy/helm/stargate/values-infra01.yaml` | `STARGATE_INVESTIGATE_MAX_ANOMALOUS_PER_DAY` **25 → 200** | 25/day cannot cover a fleet whose normal day produces ~27 `auto_anomalous` rows (the 2026-11-30 entry predicted exactly this tail refusal). At the measured $0.205/investigation, 200/day is ~$41 worst case, still under `STARGATE_INVESTIGATE_MAX_PER_DAY: "400"`. | Set the value back to `"25"` and re-upgrade; the budget resets at 00:00Z either way. `"0"` disables the sub-cap entirely. |

Two reporting gaps found while checking this, not fixed here:

- `/dashboard/investigations/stats` returns `anomalous_max: max_per_day`
  (`api/routers/dashboard/remediation.py:747`), so the page's header reads
  "25 of 400 daily budget" while the binding ceiling was 25. Any future cap
  change stays invisible for the same reason.
- `queue_depth` reports 0 while 25 investigations sit unreviewed — a different
  metric under a label that reads like the review queue.

Both gaps are fixed in revision 10, below.

### Applied the same evening — revision 9, 19:19:54Z

#271 merged as `ba09555` and upgraded with the rev 8 command shape
(`--take-ownership`, no `--atomic`, no `--reuse-values`). Revision 9 `deployed`
in six seconds.

**Correction to the PR text:** it said the upgrade "restarts nothing". That was
wrong. An env *value* is part of the container spec, so `stargate-api` rolled —
two replacement pods, rollout finished 19:20:20Z, about 30 seconds, both `2/2`
and ready. `stargate-postgres` did not restart: its pod template is unchanged,
only `spec.strategy` moved.

Verified after, not inferred:

- live `api` env: `STARGATE_INVESTIGATE_MAX_ANOMALOUS_PER_DAY=200`,
  `STARGATE_INVESTIGATE_MAX_PER_DAY=400`
- `stargate-postgres .spec.strategy` = `Recreate` — #269's fix is now live,
  seven hours after it merged; the postgres pod kept its 177-minute age
- `Secret/stargate-secrets` still eleven keys; both PVCs `Bound` at
  `300Gi` / `10Gi`

**The gate was the cap.** At 19:24:55Z and 19:24:58Z — the first scheduled scan
after the new pods started — two `auto_anomalous` investigations were created
for ocpv06 and both reached `complete` with no error. Today's count went 25 → 27.
`daily anomalous investigation budget: 25/25` no longer appears in the log; the
skips that remain are legitimate (`attention=provisioning: namespace is 0m old`,
`learned: … TRANSIENT in 4/5 past investigations`).

**What this makes visible, and does not fix:** 94 investigations are unreviewed
in the last 7 days, **0** reviewed, oldest unreviewed 2026-08-14. At 200/day the
diagnosis side runs and the review side becomes the constraint — the queue now
grows ~200/day with nobody draining it. Raising the cap did not create that; it
stopped hiding it. The stats gaps above still apply, so the page will read
"27 of 400".

## 2026-12-10 ~19:55 — revision 10: the page tells the truth, and the queue stops being an archive

Three problems from the same conversation, shipped together because they are
one story: the Investigations page reported numbers that were not the numbers
that bound it, knowledge was keyed on names that never come back, and the
review queue held every diagnosis ever produced rather than anything anyone
could decide.

- **#273** (`b5f27c4`) — `/dashboard/investigations/stats` reports the real
  `anomalous_max` and a real `unreviewed`; the queue's `total` is a count, not
  the length of the page.
- **#274** (`bab8697`) — knowledge signatures are
  `{catalog_item}:{failure_class}`; `scripts/rekey_knowledge_entries.py` and
  `scripts/archive_stale_reviews.py` ship in the api image.
- **#275** — the digest pins below.

Measured before anything was written:

- 3,227 investigations: **3,218 unreviewed**, 9 reviewed ever, **0** in 7 days.
- 2,017 distinct `lab_code`s among the unreviewed; **1,725 used exactly once**.
  A knowledge signature was `{lab_code}:{failure_class}`, and an unrepeatable
  key means `find_knowledge`'s exact branch never fired and
  `publish_reviewed_knowledge`'s version bump never ran — so approving added a
  near-duplicate rather than knowledge. 9 entries existed, all sandbox-keyed.
- 2,432 unreviewed rows older than 30 days (2,351 `complete`, 81 `error`).

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 19:50:21 | `stargate-api-370` | Image from `git archive bab8697` via `oc start-build --from-dir=.`; digest `sha256:323ee52098d2…` (was 369, `sha256:e0125394258e…`) | `engine/`, `db/`, `scripts/` all changed | Re-pin the previous digest from this file's history and re-upgrade |
| 19:52:14 | `stargate-frontend-134` | `sha256:57faa3504031…` (was 133, `sha256:1eb636578963…`) | `frontend/src/pages/Investigations.tsx` reads the new fields | Same |
| 19:53:41 | `helm` release `stargate` | Rev 9 → rev 10, `--take-ownership`, `--dry-run` first | The pins above | **No rollback.** Rev 7's stored Secret still has zero keys, so a rollback blanks credentials. Forward-fix only. |
| 19:55:35 | `knowledge_entries` | 9 entries re-keyed; 8 changed, **0 retired** | A sandbox key cannot recur; the catalog item can | `python -m scripts.rekey_knowledge_entries --revert <csv>` |
| 19:55:59 | `investigations` | 2,432 rows `unreviewed` → `archived` (cutoff `2026-11-10T19:55:26Z`) | 30-day-old rows are history, not pending decisions | `python -m scripts.archive_stale_reviews --revert <csv>` |

The upgrade took six seconds and rolled `stargate-api` (an image *change* is a
pod-template change): replacement ReplicaSet `58849c96cf`, pods at 19:53:46Z
and 19:54:10Z, both `2/2`, 0 restarts. `stargate-frontend` rolled to
`79b954c47b`. `stargate-postgres` was not touched — its pod kept its
3h31m age and 0 restarts, and `spec.strategy=Recreate` from rev 9 is intact.

Verified after, by asking the running services rather than reading the diff:

- `GET /dashboard/investigations/stats` →
  `{"today":29,"unreviewed":3219,"anomalous_max":200,"max_per_day":400,"enabled":true,"reviewed":9}`
  — the cap reads 200, not `max_per_day`.
- `GET /dashboard/investigations?include_total=true&review_state=unreviewed`
  → `total: 3219` with two rows returned. The count is a count.
- Re-key dry run *inside the new pod* printed the same plan as the local dry
  run, which is how the image was shown to carry the new code before it wrote
  anything.
- After the re-key: **9 entries, 9 distinct signatures, 9 active**, and every
  row carries `provenance.rekeyed_from` except the one entry
  (`showroom-soundcheck-dev:showroom_not_ready`) whose key genuinely did not
  change.
- `find_knowledge` on a sandbox that has never existed —
  `sandbox-newguid-ocp4-cluster` / `readiness_probe_failed` → **1.0** on
  `ocp4-cluster:readiness_probe_failed`; and
  `vmi_not_running, namespace_missing` → 1.0 on
  `ocp4-cluster:namespace_missing,vmi_not_running` plus 0.7 on
  `ocp4-cluster:namespace_missing`. That first line is the thing the old key
  made impossible.
- After the archive: `unreviewed` 3,219 → **787**, queue `total` **787**,
  `review_state=archived` **2,432**. Of the archived rows, **2,058 of 2,432
  keep a root cause**, `reviewed_by` is NULL on **all** of them, and the
  status split is unchanged (2,351 `complete`, 81 `error`). Nothing was
  rejected and nothing was deleted.
- `stargate_investigation_review_backlog` went 3,133 → **782** on the next
  60-second refresh. The gauge counts `status='complete'` only, which is why
  it is 782 and the queue is 787: five unreviewed rows are `error`, have no
  diagnosis to review, and stay in the queue because the archive selects on
  age, not status.

Rollback files, both written before the change and copied off the pod:

```
~/stargate-backups/knowledge-rekey-2026-12-10.csv      (9 rows)
~/stargate-backups/archived-reviews-2026-12-10.csv   (2,432 rows)
```

Operational detail worth keeping: the scripts write their CSV to the path you
give them, so `--backup /tmp/...` inside a pod is one restart away from gone.
Copy it out in the same breath (`oc cp -n stargate -c api <pod>:/tmp/… .`), or
run the script locally against a port-forward.

**What this does not fix.** The queue is 787, not empty: 136 distinct failure
classes still await a first human decision, and the review rate is still 0/day.
The archive made the backlog finite and the re-key made approving it pay off —
neither makes anyone review. The 429s in the api log (`GeoLux delivery failed
after 3 attempts`) are evaluation-event delivery, predate this release, and are
not caused by it.

## 2026-12-10 ~21:10 — revision 11: knowledge retrieval is on, and two older claims turn out to be stale

Three PRs merged first: **#276** (`4188abd`) recorded revision 10, **#277**
(`ee2bc5f`) swept doc and tool-description drift, and the gate flip went in as
**#279** (`a743a6c`) after GitHub auto-closed its original PR #278 — deleting
#277's base branch took #278 with it, so the same commit `f3e248e` was reopened
against `main`. Nothing about the diff changed; only the PR identity did.

The change itself is one value:

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 21:08:29 | `deploy/helm/stargate/values-infra01.yaml` | `STARGATE_GATE_KNOWLEDGE_RETRIEVAL` `false` → `true` | The 9 entries are catalog-keyed since #274, so an entry outlives its sandbox; nothing was reading them | Set it back to `false` and re-upgrade. No schema or data migration; existing `knowledge_match` values are left alone |
| 21:08:34 | `helm` release `stargate` | Rev 10 → rev 11, `--take-ownership`, `--dry-run` first | The value above | **No rollback.** Rev 7's stored Secret still has zero keys; forward-fix only |
| 21:08:35 | `deploy/stargate-api` | new ReplicaSet `57579dbf8`, same image `sha256:323ee52098d2…` | An env *value* is part of the pod template, so the api rolls on a values-only release — same as rev 9 | Same |

The pod-spec diff between rev 10's `58849c96cf` and rev 11's `57579dbf8` is
exactly one line: that `false` → `true`. `frontend` did not roll (its pod kept
its 74-minute age), `postgres` did not roll (4h45m, 0 restarts, `strategy:
Recreate` intact), both PVCs are `Bound` at `300Gi` / `10Gi`, and
`Secret/stargate-secrets` still has eleven keys.

Verified by asking the running pod, not the diff:

- `printenv` in `stargate-api-57579dbf8-dw7cp` →
  `STARGATE_GATE_SOURCE_INGESTION=true`,
  `STARGATE_GATE_KNOWLEDGE_RETRIEVAL=true`, everything else at the code default.
- `/health` → api, database, scanners, llm, executor, sandbox_api all `ok`;
  no tracebacks in the new pods; both pods `2/2`, 0 restarts.
- `investigations.knowledge_match` non-null: **0**, unchanged. Matching is not
  retroactive — it runs at claim time — and at 21:13Z no investigation had been
  created since the release (newest is 19:58:47Z, today's 32 are all
  `auto_anomalous`). The skips in the log are legitimate (`learned: … was
  TRANSIENT in 3/5`, `pattern covered for 2h`), so the first evidence for this
  gate will be the next genuinely new fault, not a scheduled tick.

**Drift found while verifying — `--take-ownership` is no longer required.** The
`ServiceMonitor` and `PrometheusRule` now carry `meta.helm.sh/release-name`,
`meta.helm.sh/release-namespace` and `app.kubernetes.io/managed-by: Helm`. Rev 8
verified they did not, and two documents turned that one-run observation into a
standing rule. The mechanism: `upgrade.go:328` stamps the ownership metadata on
the *new render* before the diff, so on the first upgrade where the objects are
already in the previous manifest (rev 9), the ordinary patch adds it. Adoption
was deferred by one revision, not skipped. `docs/operating/helm-reconciliation.md` §1.1
now says this, with the evidence and one honest limit: there is no annotation
capture between rev 8 and rev 11, so rev 9 is named from the source plus the
verified-clean rev 8 state, not from a direct observation.

**Also found while verifying, not caused by this release:** `/health` reports
`tier3: stale` for `ocpv04`. `sweep_age_seconds` is **597,672** (~6.9 days) for
its stalest live namespace, with 7 live namespaces unobserved and 32 never
scanned, while tier-1 is 3 seconds old. The measurement comes from `runs` and
the api holds no scan state, so a two-minute rollout cannot have produced a
7-day gap — the first post-restart `/health` read `ok` only because the endpoint
omits the tier-3 component until its 60-second refresh loop has run once. The
alert for this (`StarGateTier3SweepStale`, 7200s for 30m) has presumably been
firing for days. Not investigated here.

## 2026-12-10 ~22:01 — revision 12: the dashboard stops over-reporting, three images rebuilt

Two PRs merged: **#281** (`f977da9`, cluster health grading + frontend RAG)
and **#282** (`cadd588`, known-issue count and list window). Both were opened
and merged out of the normal Friday cadence on explicit approval. The merged
tree was checked against the PR heads CI tested before building — `git diff
cadd588 5e95f17` and `git diff cadd588 76f1445` over the respective file sets
are both empty.

The defect, measured at 21:13Z before the change: the API graded the fleet
5 warning / 3 healthy and the Overview page drew 7 green / 1 amber.
`cluster_snapshot_status` appended an issue for crashloops but never raised
`status`, and never received the failing-namespace share at all; the frontend
coloured from `health_rate` alone, with `?? 100` turning a missing measurement
into a perfect score. The Investigations page separately said "12 open issues"
over a list capped at five, because `summary["issues"]` counted the four
retired groups the endpoint had already filtered out.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 21:52 → 21:58 | builds `stargate-api-371`, `stargate-scanner-59`, `stargate-frontend-135` | api `sha256:3331f20d…`, scanner `sha256:bfee1683…`, frontend `sha256:71afce34…` | Clean checkout at `cadd588`, `oc start-build --from-dir=.` (the form that works; `git archive` + `--from-file` fails — see build 363). Scanner moved this time because the tier-1 verdict lives in `cli/scheduler.py`; frontend moved because the page colouring is client-side | Rebuild from `cadd588`; previous digests in `values-infra01.yaml` history |
| 22:01:16 | `deploy/helm/stargate/values-infra01.yaml` | three digests re-pinned, header rewritten | The build above | Restore `323ee520…` / `653123da…` / `57faa350…` |
| 22:01:16 | `helm` release `stargate` | Rev 11 → rev 12, `--take-ownership`, `--dry-run` first, **no `--atomic`**, no `--reuse-values` | Same contract as rev 11; rev 7's stored Secret is still unusable for rollback | **No rollback path.** Forward-fix only |
| 22:01 → 22:03 | `deploy/stargate-api`, `-scheduler`, `-frontend` | RS `57579dbf8`→`77cf5567d4`, `54f87d697d`→`69887fc769`, `79b954c47b`→`6fd64ddf65` | The digests above | Same |
| 22:06 | `deploy/stargate-beat`, `deploy/stargate-worker` | api image `416f8fc0…` → `3331f20d…`, by hand | These two are **not** in the chart manifest (see below); 0 replicas either way | `oc set image` back to `416f8fc0…` |

Verified by asking the running pods, not the diff:

- Tier-1, first full sweep after restart (`scan-20261210-220741.json`, 8 rows):
  ocpv01, ocpv02 `healthy`; ocpv03 `warning ['5/29 labs failing (17%)']`;
  ocpv04 `warning ['96.7 VMs/node (threshold: 50)']`; ocpv06 `warning ['4 nodes
  >80% CPU', '59.1 VMs/node (threshold: 50)']`; ocpv07 `warning ['2 nodes >80%
  CPU']`; ocpv08 `warning ['4 nodes >80% CPU', '57.4 VMs/node (threshold: 50)']`;
  ocpv09 `warning ['1 showroom CrashLoopBackOff']`. That is **2 healthy /
  6 warning**, as predicted from the pre-change snapshot. The message now says
  `threshold: 50`, matching the comparison.
- `/dashboard/overview` payload put through the new `clusterRag` rule:
  **2 green / 6 amber**. The same payload under the old rule was 7 green /
  1 amber. Backend and page now agree.
- `/dashboard/known-issues?window_hours=168` with the deployed router:
  `summary.issues` 7 against 7 rows; `include_retired=true` gives 11 and 11.
- Frontend bundle in `stargate-frontend-6fd64ddf65-p54ds` contains both new
  strings (`no health data`, `Show all … open issues (`), so the fix is what
  is being served, not just what is in git.
- Gates survived the rollout: `STARGATE_GATE_KNOWLEDGE_RETRIEVAL=true`,
  `STARGATE_GATE_SOURCE_INGESTION=true`, everything else `false`. Both api
  pods `2/2`, 0 restarts; scanner 1/1, 0 restarts; frontend 1/1. Postgres did
  not roll (197d), both PVCs `Bound` 300Gi / 10Gi, `Secret/stargate-secrets`
  still eleven keys. Tests before deploy: 75 passed (cluster/known-issues/
  scan/cadence), 54 passed (docs/helm/monitoring), 41 passed (values
  fidelity), frontend 45 passed, `tsc --noEmit` clean.

**`/health` is `degraded`, from one pre-existing cause.** `tier3: stale` names
only `ocpv04`, with `sweep_age_seconds` in the ~6.9-day range — the
`sandbox-p5hh2-zt-rhelbu` cross-cluster artifact recorded in the rev-11 entry,
not something this rollout produced (`measurement_age_seconds` is 9; tier-1 is
seconds old). Unchanged by this release; the fix is a `cluster_name` filter in
`api/tier3_freshness.py:compute()`, still to do.

**Two observations, neither a regression:**

1. The first snapshot after a scheduler restart is **partial**: at 22:02:40
   the file held 2 rows, because each worker ticks on its own stagger (30 s
   between clusters) and the writer ran before the rest had ticked. The
   restore to 8 rows took one writer interval. `StarGateClusterMissing` has a
   20-minute `for`, so a ~4-minute partial window cannot fire it — but a
   dashboard read in that window shows a short fleet, which is honest (no
   data) rather than wrong. Pre-existing; every rollout does this.
2. `stargate-beat` and `stargate-worker` are **not in the release manifest**.
   `helm get manifest stargate` lists neither; they are leftovers from an
   older chart that kept `meta.helm.sh/release-name`, so `helm upgrade` neither
   renders nor prunes them. The `values-infra01.yaml` header claimed they
   "render with api.image" — false, and now corrected. They were pinned by
   hand to build 371 so a future scale-up does not run a pre-#281 image; both
   remain at 0 replicas.

## 2026-12-10 ~23:31 — revision 13: a documentation move, and a build that proved its own corpus

Four PRs landed on `main` after revision 12: **#283** (`6f17494`, the rev-12
record itself), **#284** (`2ecdf7f`, Mermaid → Graphviz DOT), **#285**
(`9753eaf`, `docs/` reorganized into role directories) and **#286**
(`c820f28`, the absence-parity test baseline). Merged and released on explicit
approval, out of the Friday cadence.

**This release changes no behaviour.** The only code touched by #285 is path
strings: 50 comments and docstrings, `scripts/confluence_sync.py`'s mirror
list, and `engine/stargate_qa.py`'s `_DOC_FILES`. Nothing in `api/`, `engine/`
or `cli/` changed control flow — `git diff cadd588 c820f28 -- api/` is one
comment line. #284 adds `.dot`/`.svg` under `docs/diagrams/`. #286 is tests
only, and `tests/` never enters an image.

That makes the interesting question not "does it work" but **"does the image
still contain the corpus it claims to"** — `docs/` is copied wholesale into the
api image and `_DOC_FILES` was repathed in the same commit that moved the
files. A mismatch there fails silently: `ask` answers UNKNOWN instead of
erroring.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 23:10:58 → 23:25:56 | build `stargate-api-372` | **failed**, `FetchSourceFailed`, 14m58s | `oc start-build --from-dir=.` on this checkout. The tree is 293 MB: `.venv` 113 MB, `frontend/node_modules` 139 MB. `.dockerignore` excludes `node_modules/` and `tests/` but **not `.venv`**, so the upload carried it and gave out | n/a — superseded |
| 23:26:18 → 23:28:42 | build `stargate-api-373` | api `sha256:d3090af0e99aae0706d24f1e0f6ac8694a478a803719568dbb0a237dc8b8c17b` | Same tree, exported instead of copied: `git archive c820f28 \| tar -x -C <dir>` (13 MB) then `--from-dir=<dir>`. No secrets and no `.venv` by construction | Rebuild from `c820f28`; previous digest `3331f20d…` |
| 23:28:46 → 23:29:55 | build `stargate-scanner-60` | scanner `sha256:06dda470c7256d2d398e41e40c19eab9f6f57465d766f80f8d6b4971eb0e3024` | Same export. Moves because `cli/` and `collectors/` docstrings changed, not because behaviour did | `bfee1683…` |
| 23:29:56 → 23:30:52 | build `stargate-frontend-136` | frontend `sha256:138ae491301a7632d73c01bec0e153b8f0d786165d05308b26a99638bf82768d` | Same export; `frontend/` is unchanged since rev 12, so this is a rebuild, not a change | `71afce34…` |
| 23:31:00 | `deploy/helm/stargate/values-infra01.yaml` | three digests re-pinned, header rewritten with the export rule | The builds above | Restore the three previous digests |
| 23:31:44 | `helm` release `stargate` | Rev 12 → rev 13, `--take-ownership`, `--dry-run=server` first, **no `--atomic`**, no `--reuse-values` | Same contract as rev 11/12 | **No rollback path.** Forward-fix only |
| 23:31 → 23:32 | `deploy/stargate-api`, `-scheduler`, `-frontend`, `-babylon-worker` | RS `77cf5567d4`→`74ccb79d8b`, `69887fc769`→`99898bf8c`, `6fd64ddf65`→`6675ffbcd8`, `57c5c94867`→`799fb999c` | The digests above | Same |
| 23:32 | `deploy/stargate-beat`, `deploy/stargate-worker` | api image `3331f20d…` → `d3090af0…`, by hand | Not in the chart manifest (see the rev-12 entry); 0 replicas either way | `oc set image` back to `3331f20d…` |

Verified by asking the running pods, not the diff:

- **Only the images changed.** `oc get deploy -o json` before and after, diffed
  container by container: api, scheduler, frontend, babylon-worker, beat and
  worker each changed exactly one image and **no env var**; `command` and
  `args` identical on api and scheduler (the scheduler's cluster roster lives
  in `args`); `stargate-demo` and `stargate-postgres` untouched at rev 9.
- **The ask corpus survived the move.** In `stargate-api-74ccb79d8b-2nzn8`:
  `_knowledge_corpus()` returns **498 chunks, 381 of them doc chunks from 19
  files**. All 16 non-Confluence `_DOC_FILES` entries resolve — including
  `operating/config-log.md`, `reports/incident-validation-2026-10.md` and
  `rotation-page/METHOD.md` — plus two generated sources
  (`platform-overview`, `precision-digest:2026-W47`). The 27 `confluence/`
  entries are absent, which is correct: the mirror is gitignored and never
  shipped. `reports/review-2026-11-23.md` is **not** retrievable, as asserted.
  This is the check the release exists to prove: a stale `_DOC_FILES` path
  would have made `ask` answer UNKNOWN with no error anywhere.
- Pods: api ×2 `2/2`, scheduler, babylon-worker, frontend `1/1`, all
  **0 restarts**, still 0 after 12 hours. Postgres did not roll (20h).
- Gates survived: `STARGATE_GATE_KNOWLEDGE_RETRIEVAL=true`,
  `STARGATE_GATE_SOURCE_INGESTION=true`, the other five `false`.
- Tests on the tree that was built: `3286 passed, 20 skipped, 0 failed` in CI
  for #286, including all three new parity tests. Locally `3450 passed,
  1 failed` — the failure is
  `tests/test_emulator_bundled.py::…::test_containerfile_includes_emulator`,
  which asserts `emulator` appears in `Containerfile.combined`; it is absent on
  `main` too, pre-existing and unrelated to this release.
- Alembic is at head `u2d3e4f5a6b7` before and after. The only migration in the
  diff is a one-line comment change, so no schema work was needed or done.

**`/health` is `degraded`, same single pre-existing cause.** `tier3: stale`
names only `ocpv04`, with `measurement_age_seconds` 48 — the
cross-cluster `sandbox-p5hh2-zt-rhelbu` artifact recorded in the rev-11 entry.
Everything else is `ok`; `scanner_age_minutes` 5.3. Not a regression; the fix
is still the `cluster_name` filter in `api/tier3_freshness.py:compute()`.

**Three observations:**

1. `.dockerignore` does not exclude `.venv`. That is what turned a 2½-minute
   build into a 15-minute failure, and it will do it again to the next person
   who runs `--from-dir=.` from a developer checkout. The recorded working form
   is now the `git archive` export in the values-file header; the durable fix
   is one line in `.dockerignore`.
2. `docs/operating/config-log.md` is now the live record. #283 wrote to
   `docs/config-log.md`, and #285 moved it — this entry is the first written at
   the new path. Anything pointing at the old path is stale.
3. The Confluence mirror was repathed by #285 (18 entries, and
   `confluence_sync.py` prints `SKIP` rather than failing on a missing file, so
   the move would have silently stopped mirroring). It was **not** re-synced
   with this release: `STARGATE_CONFLUENCE_USER` and `STARGATE_CONFLUENCE_TOKEN`
   are not present in this environment. The next sync should be run and
   checked, not assumed.

## 2026-12-11 ~13:25 — the `.venv` line fixes the build context, not the upload

A correction to the rev-13 entry, which says build 372's durable fix is "one
line in `.dockerignore`". Adding `.venv/` there is right — a local build should
not ship the developer's 113 MB interpreter — but it would not have saved build
372, and saying so would leave the next person with a fix that does not fire.

`.dockerignore` governs `podman build`. It does not govern
`oc start-build --from-dir`, which streams the tree with its own `--exclude`
regular expression, documented as defaulting to `.git` and nothing else. (The
`oc` binary does contain `.dockerignore` strings, but they belong to its local
docker client, not to that upload path.) The upload needs either
`--exclude='(^|/)\.venv(/|$)'` or the `git archive` export already recorded in
the values-file header.

Measured both ways against this checkout, with a `COPY .venv/pyvenv.cfg` probe:
under `main`'s `.dockerignore` the copy **succeeds**, so `.venv` really is in
the context; under the new one it fails with "1 filtered out using
.dockerignore". The line does what it says, and only what it says.

## 2026-12-11 ~13:28 — the probes were pointed at an endpoint that cannot fail

Not a release. Known in the chart, shipped with the next one.

On 2026-12-11 both api pods logged readiness-probe timeouts:

| When | Pod | Probe | Count |
|---|---|---|---|
| 10:55 | `stargate-api-74ccb79d8b-2nzn8` | liveness | 4 |
| 12:20 | `stargate-api-74ccb79d8b-2nzn8` | readiness | 21 |
| 13:12 | `stargate-api-74ccb79d8b-ckjw6` | readiness | 16 |

All `Get "http://…:8090/health": context deadline exceeded`. No restarts: with
`failureThreshold: 3` they were never three-in-a-row.

Two things were wrong, and only one is about timeouts.

**The probe could not gate anything.** `api/routers/health.py:health()` has no
`HTTPException`. It computes `degraded` and `error` into the response *body* and
returns 200 either way — the kubelet reads the status code, not the JSON. So a
readiness probe on `/health` was a process-liveness check wearing a health
check's clothes. It could never have taken a sick pod out of the Service, which
also means removing it costs no gating.

**And it was expensive.** Per call: `SELECT 1`, `subprocess.run(["oc",
"whoami"])`, and `urlopen` to the sandbox API with `timeout=3`. Measured in the
pod: the subprocess is 0.09 s typical and **0.84 s at its tail**; the sandbox
call has a 3 s internal timeout and the readiness budget is 3 s. Steady-state
`/health` is 0.18–0.45 s, so the probe usually passed — and occasionally a slow
dependency plus the rest of the handler crossed 3 s while the pod was fine.

Fixed by giving the probe its own target: `/healthz`, no `Depends(get_db)`, no
subprocess, no HTTP, returning a constant dict. Liveness and readiness both
point at it, `timeoutSeconds` 2. `/health` is unchanged and stays the
diagnostic surface. `/healthz` is also added to the request-log/metrics
exclusion list, which is now a named `_QUIET_PATHS` so the next person finds it
rather than discovering probe spam in the log.

Deliberately **not** done: a `/readyz` that checks the database. That would make
readiness meaningful, and would also de-register every pod during a database
blip — turning a 500 that says what is wrong into a connection error that does
not. That is a behaviour change worth its own decision, not a probe tidy-up.

**This one is a code-and-chart change and must ship as one.** `/healthz` has to
exist in the image *before* the chart points a probe at it; the other order
gives every api pod a 404 on liveness and a restart loop every ~90 s. The
release form already prevents that — images are built from the merge commit and
`values-infra01.yaml` pins them in the same commit — but a chart-only
`helm upgrade` from a checkout whose image is older than this commit would
break production, so it is written down rather than assumed.

## 2026-12-11 ~16:05 — the Slack channel opens, and only diagnoses may speak in it

Not a release. The gate flips in the chart; the webhook is a Secret, created
when the channel's incoming webhook exists. Nothing posts until both are done.

The StarGate Slack channel is live. Before enabling anything, three senders were
measured against production data, and only one of them is fit for a channel with
a human in it:

| Sender | Trigger | 7-day volume |
|---|---|---|
| `SlackConsumer` (events bus) | raw `evaluation.failed` etc. at `priority >= 4.0` | 24,004 |
| `deliver_slack` (investigations) | diagnosed finding, verdict not TRANSIENT/UNKNOWN | 31 |
| `_notify_pending_approval` (actions) | remediation awaiting approval | ~0 |

**The priority bar is not a filter.** Severity is a score with a default of 5
for an unrecognised class, and a systemic event is `5 × 1.5 = 7.5`. Over the
last seven days the failures split 10,379 at 5, 8,627 at 7.5, 1,816 at 6, and
1,678 at 7 — nearly all of it above the 4.0 threshold. Enabling `SlackConsumer`
would post roughly 3,400 messages a day.

**The investigation path is a different population.** 106 investigations were
created in the window: 70 TRANSIENT and 5 UNKNOWN are already suppressed by the
existing verdict filter, leaving 31 that qualify — about five messages a day,
each carrying a root cause and a remediation. That is the feed production now
enables.

Changed:

- `api/templates/api.yaml` reads `STARGATE_SLACK_WEBHOOK_URL` from
  `stargate-secrets`/`slack-webhook-url` with `optional: true`, so installs
  without the Secret still render. The URL is a credential; it does not go in
  values.
- `values-infra01.yaml` sets `STARGATE_GATE_SLACK_DELIVERY: "true"`. The global
  default in `values.yaml` stays `"false"`.
- `queue_slack_delivery` now suppresses a repeat of the same
  `(lab_code, failure_class)` for 12 hours. A flapping lab re-runs the
  investigation and gets a new id, so per-investigation dedup alone would have
  posted the same finding again every cycle.
- Queueing is no longer gated; only delivery is. An investigation completes in
  `stargate-worker` and delivery runs in `stargate-api`, and `db/repository.py`
  used to require `STARGATE_GATE_SLACK_DELIVERY` in *both*. Turning the gate off
  discarded the finding rather than holding it. Rows now accumulate in
  `notification_deliveries` regardless, and the gate stops the POST.
- `deliver_slack` parks a row ten minutes out before the POST and clears it on
  success. A pod killed mid-send used to leave the row in `sending`, which no
  query collected, losing the message permanently; the loop now treats
  `sending` as retryable once that timestamp is due.
- The message gained `cluster` and `stage`, and drops the `?` placeholders when
  the source event is missing.

Deliberately **not** done: per-message approval. At five messages a day the
volume is already reviewable, and a `pending_approval` queue in front of it
would add a step without changing what reaches the channel. If the volume grows,
the gate is the place to stop it — and because queueing is ungated, stopping
delivery leaves the findings on disk rather than losing them.

Until this ships, the running worker image still gates its own queueing, so
enabling the feed on the current release also needs
`STARGATE_GATE_SLACK_DELIVERY=true` on `stargate-worker`, not just the api.
That is a config change (`oc set env`), not a release.

**16:40, parked.** The workspace does not allow members to create incoming
webhooks, so there is no URL to point the feed at. `values-infra01.yaml` keeps
`STARGATE_GATE_SLACK_DELIVERY: "false"` and the rest of this entry stands as
plumbing that is merged and inert: the Secret key is optional, queueing is
ungated and cheap (~5 rows/day), and delivery does nothing while the gate is
off. Flipping the gate to `"true"` is the whole enablement step, and it should
only be flipped once `stargate-secrets`/`slack-webhook-url` exists — with no
webhook every row fails permanently at delivery instead of waiting.

The measurement above is still the reason to be careful when it does get
enabled: the investigation feed is ~5/day, the raw event feed would be ~3,400.
If a workspace ever allows only bot tokens, `deliver_slack` posts to a webhook
URL as-is and would need a `chat.postMessage` path instead; nothing was built
for that.

## 2026-12-11 ~16:54 — revision 14: a failed poll keeps its evidence, and an approval lands

Three PRs merged on the Friday release day, then built and rolled out from
`dda69aa`:

| PR | Merge | Head | What |
|---|---|---|---|
| **#291** | `e18f24a` | `3c49776` | a failed AAP task keeps `rc`, `stderr`, `stdout` and its failed loop items, not just AAP's summary |
| **#292** | `9b294ef` | `ad4a9d8` | approving a proposed classification writes it back to `evaluations.failure_class`; the auto-LLM candidate query groups by message instead of taking the newest 60 rows |
| **#290** | `dda69aa` | `e198dd9` | Slack investigation delivery: optional webhook `secretKeyRef`, ungated queueing, 12 h per-signature dedup, `sending`-row retry. **Gate stays `"false"`** — no webhook exists |

All three were green in CI before merge (Tests + Lint, Secret Scan, Build API
Image), each on its own branch head.

**Why #291 and #292 exist.** Measured against production in the seven days to
2026-12-11: 2,068 of 39,966 failed polls were `failure_class = 'unclassified'`
(5.2%), **all of them at `aap-provisioning`**, over **344 distinct texts**. 70%
of that volume was three AAP wrapper strings that name no cause:

| Message | Rows (7d) |
|---|---|
| `Unknown error` | 702 |
| `The command exited with a non-zero return code.` | 419 |
| `One or more items failed` | 305 |

And the review queue was write-only: **1,618 proposals lifetime, 0 approved,
0 rejected**, 452 created in the last seven days. Even a perfect review shift
would have changed nothing downstream, because nothing wrote a proposed class
back to the evaluation.

The tail was also ongoing, not pre-fix backlog: `Unknown error` was 197 on
9 Dec, 112 on 10 Dec and 20 (partial) on 11 Dec.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 16:50:40 → 16:52:48 | build `stargate-api-374` | api `sha256:f146c25e85fac41c8d6c10f278b6784de7e52889cb4e787b647617ff7f59407c` (128 s) | `git archive dda69aa \| tar -x -C <dir>` (13 MB) then `oc start-build --from-dir=<dir>` — the recorded form, not `--from-dir=.` | Rebuild from `dda69aa`; previous digest `d3090af0…` |
| 16:50:40 → 16:51:43 | build `stargate-scanner-61` | scanner `sha256:0f2ffd924bcd5f2748a6c1b999c7d80d1e056588a7d9b2c8e2e497d156e9ebcf` (63 s) | Same export. The collector change is scanner code | `06dda470…` |
| 16:50:42 → 16:51:27 | build `stargate-frontend-137` | frontend `sha256:673f0694c85c870ea456ee6b7d3f577509e7f89971fd8009819b9614ab93036f` (45 s) | Same export; `frontend/` unchanged, so a rebuild | `138ae491…` |
| 16:54:05 | `deploy/helm/stargate/values-infra01.yaml` | three digests re-pinned, header rewritten | The builds above | Restore the three previous digests |
| 16:54:31 | `helm` release `stargate` | Rev 13 → rev 14, `--dry-run=server` first, `--take-ownership`, **no `--atomic`**, no `--reuse-values` | Same contract as rev 11–13 | **No rollback path.** Forward-fix only |
| 16:54:38 → 16:54:39 | `deploy/stargate-api`, `-scheduler`, `-frontend`, `-babylon-worker` | RS `74ccb79d8b`→`687f959666`, `99898bf8c`→`68d849fcf9`, `6675ffbcd8`→`f4ff7f777`, `799fb999c`→`7c6d9b895c` | The digests above | Same |
| 16:54:48 | `deploy/stargate-beat`, `deploy/stargate-worker` | api image `d3090af0…` → `f146c25e…`, by hand | Not in the chart manifest (see the rev-13 entry); 0 replicas either way | `oc set image` back to `d3090af0…` |

**The chart diff is 48 lines and contains only the three things it should.**
`helm get manifest --revision 13` vs the live manifest:

- the api, scanner (scheduler + babylon-worker) and frontend digests
- `STARGATE_SLACK_WEBHOOK_URL` as a `secretKeyRef` on
  `stargate-secrets`/`slack-webhook-url`, `optional: true` — renders with no
  Secret, so it is inert here
- liveness and readiness move from `/health` to `/healthz`, `timeoutSeconds`
  5/3 → **2**, with the comment explaining why

No env var, command, arg or replica count changed for any other container.

Verified by asking the running pods:

- `GET /healthz` → **200** inside the api pod (the endpoint rev 13's chart was
  prevented from probing; this release is the first where both sides exist).
- `GET /health` → `status: ok`, every component `ok` (`api`, `database`,
  `scanners`, `scanner_age_minutes` 1.9–2.0, `llm`, `executor_kubeconfig`,
  `sandbox_api`). No `tier3` entry: the tier-3 block is deliberately omitted
  until the first refresh after a rollout, so this reading was ~1 min too
  early to say anything about the pre-existing `ocpv04` staleness either way.
- api ×2 `2/2`, frontend `1/1`, scheduler, babylon-worker: all ready, **0
  restarts**. beat and worker remain at 0 replicas, now on `f146c25e…`.
- Gates: `STARGATE_GATE_SOURCE_INGESTION=true`,
  `STARGATE_GATE_KNOWLEDGE_RETRIEVAL=true`, the other five `false`
  (`DIAGNOSIS_CLAIMS`, `SLACK_DELIVERY`, `JIRA_DRAFTING`, `JIRA_EXECUTION`,
  `TREND_DETECTION`).
- The code that is now live, checked in the image rather than in the diff:
  `engine.auto_llm._uncovered_groups` exists and `run_auto_analysis` uses it;
  `collectors.aap.collect_aap._failure_detail` exists with five entries in
  `GENERIC_AAP_MESSAGES`.
- Alembic at head `u2d3e4f5a6b7` before and after. No migration in this release.
- Tests on the tree that was built: `3487 passed, 17 skipped, 0 failed` locally
  under CI's own selector (`-m "not integration"`). CI passed Tests + Lint on
  all three PRs.

**Four things worth writing down.**

1. **The fix is forward-only, and the number will not move on its own.** The
   2,068 rows already stored keep AAP's wrapper text; `_failure_detail` only
   affects polls collected after the scanner rolls. And approval is still
   manual: nothing auto-approves. Expect `unclassified` to keep landing, now
   with evidence attached, until someone works the queue.
2. **Approval now has a blast radius, deliberately.** It is a decision about a
   *message*: one click on `Unknown error → <class>` labels every classless
   poll carrying that text — 702 in the last seven days, and ~3,800 distinct
   texts lifetime in total, so the queue is realistically ~20 pattern-level
   decisions, not 344. It never overwrites a scanner-assigned class, and an
   empty `original_message` applies to nothing. The response reports
   `applied_to` so the size of a click is visible after the fact.
3. **A bare `pytest tests/` on a workstation is not the release gate.** Run
   without `-m "not integration"` it reports `11 failed, 12 errors`: the
   Phase C executor tests and `tests/workflows/test_workflow_matrix.py` are
   `pytest.mark.integration`, need a live cluster, and are stopped by
   `conftest.py`'s subprocess guard ("Unit tests must mock subprocess
   execution"). CI has always used the marker filter; use it locally too.
   The one remaining local-only failure,
   `tests/test_emulator_bundled.py::…::test_containerfile_includes_emulator`,
   is stale rather than broken: `Containerfile.combined` stopped copying the
   emulator in `8ec1a02` (9 Dec), and the module starts with
   `pytest.importorskip("emulator")`, so it only runs where the sibling
   checkout exists — which is why CI has never seen it. Worth fixing, not
   worth blocking a release over.
4. **Nothing was re-collected, and Slack is still parked.** Existing failure
   rows were not rewritten and no backfill was run. `STARGATE_GATE_SLACK_DELIVERY`
   stays `"false"` because the workspace still cannot create an incoming
   webhook; the plumbing is merged and inert, and enabling it is the Secret
   plus the gate (see the 16:05 entry). The Confluence mirror was again **not**
   re-synced: `STARGATE_CONFLUENCE_USER` and `STARGATE_CONFLUENCE_TOKEN` are
   still absent.

## 2026-12-11 ~17:24 — the evidence backfill: 666 stored AAP failures get their `rc` and `stderr`

Before revision 15 there was no way to know whether the new classifier could
have classified the stored `unclassified` tail, because the stored evidence
was AAP's wrapper text and nothing else. `#291` fixed the *collection*
path, which is forward-only. This entry is the one-time repair of what was
already stored.

The collector keeps `job_id` and `controller_url` on a failed AAP event, so
the missing evidence could be fetched rather than inferred: for every stored
`aap` event that failed and was still classless, the job's own event feed
was re-read and the failing runner's `rc` and `stderr` were written into
`normalized_error` — the field the classifier actually reads — in the same
shape ingest now produces.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~17:24 | `source_events.normalized_error` | 666 rows rewritten from AAP's wrapper text (`non-zero return code`, `One or more items failed`) to the failing runner's line, e.g. `non-zero return code (rc=2 \| stderr=Unable to use a TTY …)` | The stored text named no cause; the job feed still had the cause | Load `aap-evidence-20261211.jsonl` (one line per row: `source_event_id`, `job_id`, `old`, `new`; sha256 `7748dc6f…`) and restore `old` |
| same | `source_events.raw_evidence` | added `_backfilled_at`, `_previous_normalized_error` (and `controller_url`/`duration_minutes` where absent) | Audit trail on the row itself; additive keys only | Delete the `_`-prefixed keys |

Measured after the write: **456 of 666** now carry a `rc=` and **452** a
`stderr=`; the remainder had no failing runner event in the feed, or one
with no captured output. `failure_class` was **not** touched by this — all
666 were still classless afterwards, which is the point: evidence first,
classification later, and never a class in the same write.

The 666 are **not** the 9 Dec incident. They are a different population
(mostly `Step 004 Software` / `ocp4_workload_redhat_developer_hub_bootstrap`,
vault authentication), which is why the re-classification below finds
nothing new in most of them.

## 2026-12-11 ~18:47 — revision 15: an approval shows its reach, and a broken pin gets a name

Three PRs merged on the Friday release day, then built and rolled out from
`82c05a8`:

| PR | Merge | Head | What |
|---|---|---|---|
| **#293** | `05202c0` | `f382091` | an approval shows its blast radius before the click (`matching_rows` per proposal, `WIDE_APPROVAL_ROWS` = 100, a 409 until `expected_rows` is re-sent, 30 s impact cache, a 409 instead of approving into nothing when the message is gone); `scripts/backfill_aap_evidence.py`; the partial index that makes the count cheap |
| **#294** | `82c05a8` | `fe3e7ed` | `git_revision_not_found` — a content pin pointing at a ref git does not have |
| **#295** | `6d07e42` | `fafb272` | the revision-15 digest pins and the rewritten header block in `values-infra01.yaml` |

**Why `git_revision_not_found` exists.** On 9 Dec, 411 polls went
`unclassified` in one stage, one lab code, one day. All 411 died in
`Step 0000 Install Galaxy roles and collections`, task `Install collections
from requirements.yml`, in `rhpds/assisted_installer` pinned to
`fix/wait-for-hosts-create-cluster-safe-json` — a branch that does not exist
upstream. 352 were destroy jobs, 59 provision. The class is placed **ahead
of** `assisted_installer_failed` in `aap.yaml` because the more specific
cause wins: the installer never ran.

The blast radius was measured over all 8.7M evaluations before the pattern
was written: it matched the 411 classless rows and **zero** rows in any
other class.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~18:40 | `evaluations` index | alembic `u2d3e4f5a6b7` → `v3e4f5a6b7c8`; `idx_eval_classless_stage_msg` created on `(stage_id, substr(coalesce(message,''),1,100)) WHERE outcome='fail' AND (failure_class IS NULL OR failure_class='unclassified')` | The proposal list and the approve guard both filter that way; it was 8.4 s to count 70,416 classless rows out of 8.7M | `DROP INDEX idx_eval_classless_stage_msg; UPDATE alembic_version SET version_num='u2d3e4f5a6b7';` |
| 18:41:19 → 18:43:20 | build `stargate-api-375` | api `sha256:c35fb09032d2b19ec26e016f3686a463bb1436c71c74442494e58b99b062345f` (121 s) | `git archive 82c05a8 \| tar -x -C <dir>` (13 MB) then `oc start-build --from-dir=<dir>` — the recorded form, not `--from-dir=.` | Rebuild from `82c05a8`; previous digest `f146c25e…` (build 374) |
| 18:41:23 → 18:41:58 | build `stargate-frontend-138` | frontend `sha256:7d4e9de8ea05e1a91142c7f74e99066d36971d5ca2d3749c7577155882e35f05` (35 s) | Same export; `frontend/` only gained the client change for `matching_rows` | `673f0694…` (build 137) |
| — | scanner, **not rebuilt** | stays `sha256:0f2ffd924bcd…` (build 61) | Nothing that runs in that image changed: `failure-classes/`, the dashboard classification router, `alembic/`, two backfill scripts and the frontend client. The scanner copies `scripts/`, so a rebuild would ship two scripts nothing invokes there | n/a |
| 18:47:05 | `deploy/helm/stargate/values-infra01.yaml` | two digests re-pinned, header rewritten; scanner digest unchanged | The builds above | Restore `f146c25e…` / `673f0694…` |
| 18:47:06 | `helm` release `stargate` | Rev 14 → rev 15, `--take-ownership`, **no `--atomic`**, no `--reuse-values` | Same contract as rev 11–14 | **No rollback path.** Forward-fix only |
| 18:47:12 → 18:47:33 | `deploy/stargate-api`, `-frontend` | RS `687f959666` → `86c9468fbb`, `f4ff7f777` → `8555c97476` | The digests above | Same. `stargate-scheduler` did **not** roll: its digest is unchanged |
| 18:48 | `deploy/stargate-worker`, `deploy/stargate-beat` | api image `f146c25e…` → `c35fb090…`, by hand | Not in the chart manifest (see the rev-13 entry); 0 replicas either way | `oc set image` back to `f146c25e…` |

**The migration went in before the code, by hand, for the reason recorded
at 21:14 on 9 Dec:** `init_db()` swallows migration errors and falls back to
`create_all()`, so a failure inside pod startup is invisible. It ran from the
export over a port-forward with `PGOPTIONS="-c lock_timeout=3000"`. The index
is valid at 1,072 kB. The stage-filtered guard lookup — the shape a single
approve click runs — measured **0.082 ms / 3 shared buffers**, against
**10.9 s / 37,478 buffers** before.

**Verified by asking the running pods:** api 2/2 ready, 0 restarts, digest
`c35fb090…`; frontend 1/1 on `7d4e9de8…`; scheduler still on scanner build
61. `curl` inside the api pod returns `200` on `/health`; from the routes,
both return **403 with the oAuth proxy's sign-in page** (`_stargate_oauth`
cleared, `oauth-proxy` logging `mapping path "/" => upstream
"http://localhost:8090/"`). That 403 is the normal pre-auth answer, not an
app error.

## 2026-12-11 ~18:52 — re-classification: 441 stored AAP failures move, 416 of them to the new class

The class from `#294` only exists in the api image, and only the api image
classified, so this could not run until rev 15 was live. Dry run first, then
apply, from the api pod:

| Class | Rows |
|---|---|
| `git_revision_not_found` | **416** |
| `connection_refused` | 14 |
| `wait_condition_timeout` | 6 |
| `ec2_capacity_exhausted` | 2 |
| `aap_job_timeout` | 2 |
| `service_unavailable` | 1 |

- **411 + 5.** The 411 are the 9 Dec incident and match the measurement
  exactly. The other five are October rows that turn out to be the same
  cause in a different repo: a Showroom `git-cloner` init container pinned
  to branch `dev`, which the content repo does not have (`fatal: Remote
  branch dev not found in upstream origin`). They were classless too, so
  the "zero rows in any other class" measurement still holds.
- **Both stores moved together:** 441 `source_events.failure_class` and the
  441 linked `evaluations.failure_class`; zero of them are classless now and
  none had a `human_corrected_class`.
- The undo log is 441 lines (`id`, `old`, `new`, `state`), sha256
  `504bbc92…`, copied out of the pod to
  `~/…/opencode/aap_class_undo_20261211.jsonl`.

**A standing defect found while doing this, not fixed here.**
`Containerfile.scanner` never copies `failure-classes/`, and the scanner
image is what runs the scheduler and the scans. Asked directly, the
scheduler pod answers `len(get_all_classes()) == 0` and `sub_classify(...)
== {}` — it has no failure classes at all. That has been true for every
scanner build, so it changes nothing about **today's** output: AAP
ingestion and `run_all_miners` run in the api image (118 classes load
there), and across 40,266 failed evaluations in the last seven days
**zero** carry a `sub_class`, while none of the 14 classes that have
sub-rules fired at all. It is latent, not live — but it is wrong, it will
bite the first time a k8s-event class fires in a scan, and it wants a
forward-fix PR with a `tests/test_containerfiles.py` assertion rather than
a rebuild of a digest that was deliberately left alone today.

## 2026-12-11 ~19:37 — revision 16: the scanner gets the failure registry it has never had

Four PRs merged and built from `a3a7fa6`, then pinned by `#301` and rolled out
as helm revision 16:

| PR | Merge | Head | What |
|---|---|---|---|
| **#297** | `55598ed` | `6cf2dae` | `COPY failure-classes/` in `Containerfile.scanner` and `Containerfile.combined`; `tests/test_containerfiles.py` grows `test_failure_registry_travels_with_the_engine` |
| **#298** | `dd1e743` | `bfed4be` | tier-3 freshness pairs on `(namespace, cluster_name)` instead of namespace alone; three tests (another cluster's sweep, a shared name read by both clusters, a run with no `cluster_name`) |
| **#299** | `564bfe9` | `72c60a6` | `scripts/deploy-infra01.sh` builds the three images `--platform linux/amd64`, generates the throwaway admin key only when absent, and stops echoing it |
| **#300** | `a3a7fa6` | `2c1d387` | drops `tests/test_emulator_bundled.py`, which only passed on a workstation holding the emulator checkout; `test_the_emulator_is_never_a_build_context_path` replaces it |
| **#301** | `eb59e3b` | `96ae355` | the revision-16 digest pins and the rewritten header in `values-infra01.yaml` |

**#297 closes the standing defect recorded at 18:52 today.** The claim there
was that the scanner image has no failure classes at all; the fix is one line
per Containerfile and this is the first scanner image that carries them. Asked
the same two questions in the same pod, before and after:

| | build 61 (`0f2ffd92…`) | build 62 (`588c7724…`) |
|---|---|---|
| `len(get_all_classes())` | `0` | **118** |
| `ls failure-classes` | no such directory | **9** yaml files |
| `sub_classify("pods_crashlooping", "pod kubernetes-secret-generator-abc CrashLoopBackOff")` | `{}` | **`{'sub_class': 'crashloop_secret_generator', 'workload': 'infrastructure', 'auto_fix_confidence': 'high'}`** |

**What that does and does not prove.** The function answers correctly in the
image that runs the scans, which is the defect being fixed. It does not yet
show a stored row: **0** of the 9,284 evaluations written in the 40 minutes
after the rollout carry a `sub_class` (423 of them are classified at all). The
classes with sub-rules are the k8s-event ones and none of them fired in that
window, exactly as the 18:52 measurement (0 of 40,266 in seven days)
predicted. The next k8s-event class that fires in a scan is the first real
test.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 19:29:43 → 19:29:52 | `main` | `#298`, `#299`, `#300` merged onto `55598ed` (`dd1e743`, `564bfe9`, `a3a7fa6`); CI on `a3a7fa6` green (Tests + Lint 2m27s, both Containerfile jobs) | Disjoint files — `api/tier3_freshness.py`, `scripts/`, `tests/`, the two Containerfiles — so the merged tree is the union | Revert each merge commit |
| 19:30:19 → 19:32:15 | build `stargate-api-376` | api `sha256:b80e2e3e2570745ef6d88d889e77fa0be705395f3e19891dd00a632c6800c94a` (116 s) | `git archive a3a7fa6 \| tar -x -C <dir>` (13 MB) then `oc start-build --from-dir=<dir>` — the recorded form, not `--from-dir=.` | Rebuild from `a3a7fa6`; previous digest `c35fb090…` (build 375) |
| 19:30:23 → 19:31:22 | build `stargate-scanner-62` | scanner `sha256:588c7724f141912c6d212b0abe231ee752752a1b13c3994be22e318865e229aa` (59 s) | Same export. This is the point of the revision: first scanner image with `failure-classes/` | Previous digest `0f2ffd92…` (build 61) |
| — | frontend, **not rebuilt** | stays `sha256:7d4e9de8…` (build 138) | No commit in `a3a7fa6` touches `frontend/` or `Containerfile.frontend` — `git diff --name-only 82c05a8..a3a7fa6 -- frontend/` is empty | n/a |
| 19:37:26 | `deploy/helm/stargate/values-infra01.yaml` | api + scanner digests re-pinned; `babylonWorker.image` follows `scanner.image`; header rewritten to say what rev 16 changes at runtime | The builds above | Restore `c35fb090…` / `0f2ffd92…` |
| 19:37:32 | `helm` release `stargate` | Rev 15 → rev 16, `--take-ownership --wait --timeout 300s`, **no `--atomic`**, no `--reuse-values` | Same contract as rev 11–15 | **No rollback path.** Forward-fix only |
| 19:37:37 → 19:37:38 | `deploy/stargate-api`, `-scheduler`, `-babylon-worker` | RS `86c9468fbb` → `7654bb45b6`, `68d849fcf9` → `f48c66f94`, `7c6d9b895c` → `868c8fc9b6` | The digests above | Same. `stargate-frontend` did **not** roll: its digest is unchanged, pod still the 18:47 rev-15 one |
| 19:38:55 | `deploy/stargate-worker`, `deploy/stargate-beat` | api image `c35fb090…` → `b80e2e3e…`, by hand (`oc set image`, container names `worker` / `beat`) | Not in the chart manifest (see the rev-13 entry); 0 replicas either way | `oc set image` back to `c35fb090…` |

No schema change; Alembic stays at `v3e4f5a6b7c8`.

**Verified by asking the running pods:** api 2/2 ready, 0 restarts, digest
`b80e2e3e…`; scheduler 1/1 on `588c7724…`; babylon-worker 1/1 on the same
digest; frontend 1/1 on `7d4e9de8…`, unchanged since 18:47. The new scheduler
starts with `Clusters: 8` and `Started: ocpv01, ocpv02, ocpv03, ocpv04, ocpv06,
ocpv07, ocpv08, ocpv09`, and the snapshot under the new image was written at
19:43:01 — scanning is not merely up, it is producing.

`/health` returns `200` inside the api pod and reads `degraded` for one
reason, and that reason predates this release: `tier3` is `stale` because
**ocpv04** is 8.5–8.8 h into a sweep of ~600 live namespaces (598 scanned, 4
never) against the 2 h target. Every other cluster sits under 1.1 h. That is
the live signal recorded before the release, not something rev 16 introduced.

**The freshness signal fired on its first afternoon, and the rotation closed
it.** The 19:56 measurement called `ocpv01` stale at **20.81 h**, and it was
not `ocpv04`-style lag but one namespace: `sandbox-b7pmj-ocp4-cluster` was
last swept 2026-12-10 23:08 and then absent from every scan snapshot for
20.5 h (0 of 12 per hour), so it was not in the rotation to be swept at all.
It re-entered the live list around 19:47, and the 19:56 measurement reported
its real last sweep. `/health` read `degraded` from 19:56 to 20:02 — the
rotation swept it at 19:58:00 and the next measurement put `ocpv01` back at
0.21 h. The cluster scanned throughout (~320 runs/h, 54–90 namespaces an
hour), so this is one sandbox leaving and rejoining, not a stalled scanner.

**#298 changes identity, not today's arithmetic.** The measurement after the
rollout reads the same shape as before it — the pairing only matters for a
name that is live on two clusters at once, and of the 16 names that appear
under two clusters in `runs`, none is live on both today. What changed is that
the query can no longer let one cluster's sweep make the other's lab look
fresh, and three tests now fail if it regresses to namespace-only.

**One behaviour worth knowing before it looks like a missing component:**
`/health` omits `tier3` entirely until the first measurement exists, and the
loop that measures it runs the whole MV refresh — including an auto-LLM
classification pass of up to 20 calls — first. After this rollout the thread
started at 19:37:52 and the first tier-3 reading landed at 19:43:46, ~6 min
later; nothing was wrong, and both replicas then agreed to the second
(`computed_at` 19:45:06 / 19:45:14, measurement age 48 s / 42 s). Same code as
rev 15; the ordering is the loop's, not this release's.

## 2026-12-11 ~21:09 — revision 17: pending actions open, and a frontend-only build that proves it

One PR, one image. `#303` merged at 20:58 (`c54c955`) and touches exactly two
files, both under `frontend/`, so this revision rebuilds the frontend and
carries the api and scanner digests over from revision 16.

| PR | Merge | Head | What |
|---|---|---|---|
| **#303** | `c54c955` | `603b7ca` | Pending actions rows on Investigations expand into the full diagnosis; the collapsed row reads `parameters.root_cause` |
| **#304** | `176b6d1` | `f1329ce` | the revision-17 frontend digest pin and the header rewrite in `values-infra01.yaml` |

**The row was a dead end, and what it showed was the wrong field.** Pending
actions rendered a two-line clamp of one value and the two decision buttons:
nothing expanded, and nothing linked to the investigation or namespace behind
the action. Worse, the component only read `parameters.rca_output`, the
wrapper the proof system writes. Investigation-sourced actions keep the
diagnosis in `parameters.root_cause` as a plain string, so the fallback chain
dropped through to `remediation_suggestion` — the row printed the fix where
the cause belonged. In the live table, 523 of the 1,052 pending rows carry
`root_cause` and no `rca_output`, so this was the majority shape, not an edge.

The row now toggles open (the review-queue pattern): full root cause,
proposed remediation, the whole evidence chain, provenance (action id,
investigation id, job id, cluster, the catalog action that would run) and
**Open <namespace> in drawer**, which is the same `LabDrawerContent` the queue
rows use. Acknowledge and Dismiss stay one click and are siblings of the
toggle, not nested inside it.

| Time (UTC) | Object | Change | Source | Undo |
|---|---|---|---|---|
| 20:58:38 | `main` | `#303` merged onto `69bdd98` (`c54c955`); CI on `c54c955` green (Tests + Lint, Secret Scan, Build API Image) | `git diff --name-only 69bdd98..c54c955` is the page and its test — nothing else | Revert the merge commit |
| 21:03:12 → 21:03:49 | build `stargate-frontend-139` | frontend `sha256:386f55dffe4a3dd7b689f262bc4380e57b431e0e5a9d8e449287203d9a12f897` | `git archive c54c955 \| tar -x -C <dir>` then `oc start-build --from-dir=<dir>`, same form as rev 16 | Rebuild from `c54c955`; previous digest `7d4e9de8…` (build 138) |
| — | api, scanner, **not rebuilt** | api stays `b80e2e3e…` (376), scanner stays `588c7724…` (62) | No commit in `c54c955` touches anything outside `frontend/` | n/a |
| 21:07 | `deploy/helm/stargate/values-infra01.yaml` | frontend digest re-pinned; header now separates rev 16's digests from rev 17's | the build above | Restore `7d4e9de8…` |
| 21:09:15 | `helm` release `stargate` | Rev 16 → rev 17, `--take-ownership --wait --timeout 300s`, **no `--atomic`**, no `--reuse-values` | Same contract as rev 11–16 | **No rollback path.** Forward-fix only |
| 21:09:2x | `deploy/stargate-frontend` | RS `8555c97476` → `7bcb96d446`, deployment revision 159, pod 2/2 ready, 0 restarts | the digest above | Same. api, scheduler, babylon-worker, worker and beat did **not** roll |

No schema change; Alembic stays at `v3e4f5a6b7c8`. Worker and beat needed no
hand-pin this time: they run the api image, and that image did not change.

**Verified by asking the pod what it serves, not by reading the digest back.**
The route sits behind the oauth proxy, so an unauthenticated `curl` of the SPA
host answers 403 and proves nothing. Inside `stargate-frontend-7bcb96d446-9f44m`
the nginx root holds exactly `index-B_oEVDIm.js` and `index-Bcu1pP2_.css`,
`curl localhost:3000/` references that same bundle, and the bundle matches the
new UI:

| Check | Result |
|---|---|
| `grep -rlo 'click a row for the full diagnosis' /usr/share/nginx/html/assets` | `index-B_oEVDIm.js` |
| `grep -rlo 'investigation #' …` | same bundle — the provenance line is in the shipped JS |
| container `imageID` of the frontend container | `…@sha256:386f55df…` |
| `stargate-api-7654bb45b6-*`, `stargate-scheduler-f48c66f94-*` | unchanged, 92 min old, 0 restarts |

The first two checks were run against the image itself before it was pinned
(`oc run frontend-verify-139 --image=…@sha256:386f55df…`), then again inside
the rolled pod, so the pin cannot silently point at a build that predates the
change.

**What this revision does not do:** it does not touch the API. The pending
queue is still capped at 50 rows server-side, `proof_system` proposals still
make up 529 of the 1,052 pending rows (they are old and mostly stale), and the
approval semantics are unchanged — Acknowledge still executes nothing. Those
are queue-shape questions, not frontend ones.

## 2026-12-14 ~15:05–18:15 UTC — revisions 18 and 19: the CPU limit, then the batch, and a sweep that moved half as far as predicted

Two out-of-band config revisions on a Monday, both approved before they ran.
Neither rebuilds an image and neither touches the schema: `#307` and `#308`
change the scheduler's resource limit and its `--batch` argument, so the
scanner digest and the alembic revision stay where revision 17 left them.

| PR | Merge | Head | What |
|---|---|---|---|
| **#307** | `77be943` | `0ee92d2`… branch `pr/scheduler-cpu-12` | scheduler `limits.cpu` 5 → 12 |
| **#308** | `a488a01` | — | scheduler `--batch` 25 → 40 |

| Time (UTC) | Object | Change | Why | Undo |
|---|---|---|---|---|
| 15:05:32 | `deploy/stargate-scheduler`, container `scheduler`, `limits.cpu` | `5` → `12`; RS `5ccbc6c944`, deployment revision 82 (helm rev 18) | the scheduler was throttled in **42.1%** of CFS periods, so the CPU limit — not the work — set the per-namespace cost | `oc set resources deploy/stargate-scheduler -n stargate --limits=cpu=5 -c scheduler` |
| 15:37:33 | `deploy/stargate-scheduler`, `args` | `--batch 25` → `40`; RS `d5f6bb55f`, deployment revision 83 (helm rev 19), pod `stargate-scheduler-d5f6bb55f-4xcr6`, 0 restarts | at the `c≈9.9 s` measured that morning a 25-namespace batch is 248 s, *under* the 300 s interval, so the interval was the cadence floor and every cluster collected 25 namespaces per 300 s no matter its size | restore `batch: 25` in `values-infra01.yaml` and `helm upgrade` |

No other object changed. `stargate-api` stays on `…/stargate-api@sha256:b80e2e3e…`
and `stargate-scanner` on `…/stargate-scanner@sha256:588c7724…`, both carried
over from revision 17; Alembic stays at `v3e4f5a6b7c8`.

**Revision 18 worked and changed nothing visible.** Throttling fell from 42.1%
to 2.6% of periods, and `/health` still reported `ocpv02 sweep_h=2.32` — the
sweep did not move at all. It could not: the cadence is
`max(tier3, batch × c)`, and at 25 × 9.9 s the batch was the smaller term, so
the interval set the rate. That is what revision 19 was for.

**Revision 19 removed the floor, and the sweep moved about a third as far as
the arithmetic said it would.** Measured in the three hours after the rollout:

| What (ocpv02) | Revision 18 | Revision 19 | How |
|---|---|---|---|
| throttled share of CFS periods | 2.6% | **13.8%** | 90 s delta of `nr_throttled`/`nr_periods` in the pod's `cpu.stat` |
| inter-batch gaps | 300 s of idle in every period | **none > 120 s in 3 h** | consecutive `namespace-ready` ledger timestamps |
| per-namespace cost `c` | 9.9 s | **11.1 s** | 162 scans / 30 min, same source |
| namespace rate | 5.0/min (interval-capped) | **5.4/min** | 652 live / 7,237 s |
| full sweep | 2.32 h | **~2.1 h** | 652 × 11.1 s = 7,237 s — arithmetic from the measured cost and count; `sweep_age` cannot confirm it, see below |

The prediction in `#308` was `634 × 9.9 s ≈ 1.7 h`. The error is not in the
formula, it is in `c`: 9.9 s was measured while the pod was throttled 2.6% of
periods **and idling between batches**. Removing the idle raised saturation —
the pod now never stops — and the same 12 CPUs are shared by eight independent
tier-3 threads, so throttling rose to 13.8% and `c` rose with it to 11.1 s.
`652 × 11.1 s = 7,237 s`, which is 2.01 h against the 7,200 s target.

So the gain is 2.32 h → 2.1 h, not → 1.76 h. Batch 40 bought ~13 minutes, not
34. The idle interval was headroom, and spending it on work spent the
throughput too.

**`/health` reads `status: degraded` on `ocpv02` alone, and the cause is a lost
write, not a stalled sweep.** The number climbed while it was being watched —
7,207 s at 18:04:56 UTC, 7,453 s at 18:08:57, 7,711 s at 18:13:58 — rather than
peaking and coming back down.

`sweep_age` is `now - max(runs.started_at)` over the scanner's live namespaces,
with no producer filter (`api/tier3_freshness.py`), so *any* producer's run
counts. On ocpv02 that matters: 545 namespaces match `sandbox-*-zt-*`, and their
`runs` come from the ZeroTouch pipelines, not from the scheduler. The
stalest one is `sandbox-9j59j-zt-rhelbu` — Active since 03:00:05Z, two pods
running — and its last run is `zt-rhel-20261214-160338-dfa501` at 16:03:38Z,
from ZeroTouch. Nothing has written a run for it since.

The scanner did visit it during the pass and the write was lost:

```
17:57:58 Namespace sandbox-9j59j-zt-rhelbu evaluated but not persisted:
         <urlopen error [Errno 111] Connection refused>
```

One attempt, no run created, so there is nothing in `runs` to reset the age.
Four tier-3 writes were lost in the 3 h window, all four on `zt-*` namespaces,
two `Connection refused` and two `Connection reset by peer`. The API had two
healthy pods throughout (started 2026-12-11, no restarts), so this is a
write-path failure rather than an outage — but whatever the mechanism, the
visible effect is that the stalest namespace keeps its old timestamp and the
cluster's `sweep_age` grows monotonically until *some* producer manages a write.

So the number is not a plateau and it will not fall on its own; the next
scanner attempt on that namespace is due about 2.1 h after 17:57, and the
ZeroTouch pipeline writes for it on a 2.2–2.5 h cadence when it is running.

**What is *not* wrong:** the sweep itself. ocpv02 collected 162 namespaces in
the 30 minutes to 18:10, mean step 10.6 s, and there was no inter-`namespace-ready`
gap over 120 s in three hours. The other seven clusters read 0.1–0.85 h. What
crosses the 7,200 s line is one namespace's write, measured by a metric that
accepts any producer's timestamp.

The pattern is not unique to `ocpv02`, it is only visible there first: `ocpv04`
climbed 2,718 → 3,223 s in the same ten minutes, its stalest namespace's last
run is 17:18:27Z, and one of the four lost writes was that namespace. It is
still inside the target, so it does not change `/health` — but the same
mechanism is what will put it there.

**Two follow-ups this entry is not a fix for**, because both need their own
measurement: tier-3 write failures are logged once and dropped (4 in 3 h, on the
largest namespaces, where a lost write is exactly the one that matters), and
`sweep_age` counts every producer, so on ocpv02 the figure is mostly ZeroTouch
freshness and one lost scanner write pins the whole cluster to a ZeroTouch
timestamp.

**What this does not do:** it does not put the sweep inside 2 h, and it does not
look at the next lever, which is CPU again — 12 was sized against a
25-namespace batch and revision 19 made the pod continuously busy. That is a
change with its own measurement, not a footnote to this one.

## 2026-12-15 ~16:03 — revision 20: the AAP writer wakes up, and failures get a name

An out-of-band release on a Tuesday, on explicit approval. Two defects, one
release, because they share a file: a write path that had been effectively dead
since **2026-08-11**, and the reason the AAP failures in front of it could not
be told apart. The first is a mount; the second is a taxonomy.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| 09:54:48 | `main` | `#316` merged as `48f932a` | `api/routers/health.py` gains an `aap` component, `deploy/helm/stargate/templates/scanner.yaml` mounts `stargate-aap-controllers` into the Babylon worker and sets `STARGATE_AAP_CONTROLLERS_FILE`, and the `total_jobs > 0` skip stops being silent | `git revert -m1 48f932a` |
| 09:54:53 | `main` | `#317` merged as `4373802` (merge of `#316` and the taxonomy branch) | `collectors/aap/collect_aap.py` records `terminal_condition` / `terminal_reason` / `terminal_message` from the failing task's k8s conditions, plus the Assisted Installer shape as its own fields, and groups failures by `(role, failing_task)` | `git revert -m1 4373802` |
| 15:55:13 → 15:58:21 | builds `stargate-api-377`, `stargate-scanner-63` | api `sha256:a4eb732d2786f55c6c14cadc6299720eaf1625ea23fd3b590938f295d9066caf`, scanner `sha256:b24862d97b178c08e32098ea809c7b56e3fe6732952d6a6ecee13ba92579451e` | `git archive 4373802 \| tar -x -C <dir>` then `oc start-build --from-dir=<dir>`, **never `--from-dir=.`** — the built tree is the merge commit, not a working copy. CI was green on the branch head `a4d2f1d` once `c85c307` stopped the tier-3 health fixture from depending on a fresh AAP table — that failure was introduced by `#316`, not baseline noise | Rebuild from `4373802`; previous digests api `b80e2e3e…` (376), scanner `588c7724…` (62) |
| 09:58:37 | `deploy/helm/stargate/values-infra01.yaml` | api and scanner digests re-pinned; **both** `scanner:` and `babylonWorker:` move to the scanner digest | `#318` → `3b9cdfa`. The worker holds the AAP collection gate and the taxonomy, so pinning only the scheduler would ship half of `#316` and none of the observable behaviour | Restore `b80e2e3e…` / `588c7724…` |
| 16:03:26 | `helm` release `stargate` | Rev 19 → rev 20, `--take-ownership --wait --timeout 600s`, **no `--atomic`**, no `--reuse-values` | Same contract as rev 11–17 | **No rollback path.** Forward-fix only |
| 16:03:47 → 16:12:01 | `aap_job_metrics` | first new row since `2026-08-11T14:38:42Z` — 126 days | the mount above | n/a |

**The writer was never going to write.** `collect_aap_jobs()` answers from a
controller inventory file, and the worker process had none mounted. It fell
through to "no event controllers", returned zero jobs, and hit the
`if aap.get("summary", {}).get("total_jobs", 0) > 0` guard, which skips by
design and said nothing about why. So a table used by nothing in particular sat
at its 2026-08-11 contents for four months and no one found out until someone
tried to query AAP failure history for the RH1 2027 event. The guard is still
correct — a row of zeroes reads as a quiet fleet — but it now names the reason
and the per-controller statuses.

`/health` gained the counterpart question. `aap` reports `missing` (no
inventory of any kind), `stale` (newest row older than
`AAP_METRIC_STALE_SECONDS = 3600`), or `ok`, with `aap_age_minutes` beside it,
so a dead writer is visible without opening psql.

**The transition was predicted before the rollout and then observed.** The
release was deployed with the expectation that overall health would go *down*:
`ok` without an `aap` key on rev 19 was not health, it was the component not
existing yet.

| Time (UTC) | `/health` | Evidence |
|---|---|---|
| 16:04 | `degraded`, `aap: stale`, `aap_age_minutes: 181526.6` | 126.06 days — the arithmetic of the August row |
| 16:12:01 | `ok`, `aap: ok`, `aap_age_minutes: 1.5` | row `2026-12-15 16:12:00.860559+00` persisted |
| — | other components unchanged | `api`, `database`, `scanners`, `llm`, `executor_kubeconfig`, `sandbox_api` all `ok` throughout |

Where "verified" means asked the running pods, not inferred from the values
file:

| Check | Result |
|---|---|
| worker sees the inventory | `/var/run/secrets/stargate-aap/controllers.yaml` present, `STARGATE_AAP_CONTROLLERS_FILE` set to it |
| container `imageID` of all four pods | api ×2 on `…a4eb732d…`, worker and scheduler on `…b24862d9…` — the running container, not just the pod spec |
| worker warnings since rollout | none: no `AAP metrics not persisted`, no `AAP metrics persist failed` |
| persisted row | 4,624 jobs, 4,032 ok, 479 failed, 113 running, 87.2% success, provision SLI 73.8, `top_error = ocp4_workload_rhacs: Unknown error` — the role prefix is `#317` landing |

**The taxonomy answers a different question than the condition did.** A failed
`host_ocp4_assisted_*` task has no condition verdict worth recording; what it
has is a cluster that ran out of time in a particular stage. `adding-hosts
hosts=0` and `insufficient hosts=2` are not "ReconcileError" — they are the
same symptom at different points. Those are stored as
`cluster_status` / `cluster_status_info` / `cluster_hosts` / `cluster_stage`,
separate from `terminal_condition` / `terminal_reason` / `terminal_message`,
which only fire when the failing task carries a k8s condition (capped at 300
characters, secret-shaped strings redacted). Live output from the deployed API,
fleet-wide and including the `prod*` controllers:

| Role | Failing task | n | `terminal_reason` | `cluster_status` |
|---|---|---|---|---|
| `ocp4_workload_rhacs` | Wait for Central availability | 159 | `ReconcileError` | — |
| `host_ocp4_assisted_installer` | Wait for the hosts to be ready | 67 | — | `pending-for-input` |
| `host_ocp4_assisted_scale` | Wait for the hosts to be ready | 23 | — | `adding-hosts` |
| `ocp5_rhacs` | Require all child Applications and … | 13 | — | — |
| `ocp4_workload_advanced_developer_suite` | Deploy platform | 10 | — | — |
| `ocp4_days_workload_ztwim` | Stop before creating a Subscription | 10 | — | — |

`by_error` and `top_errors` are now provision-only, because destroy failures
diluting the provision SLI is how a fleet reads healthier than it is; destroy
counts get their own `destroy_failures_24h`. `by_lab` keeps `top_role` so a
per-lab failure points at the workload, not just the task.

**The number of record is smaller than the API's, and that is the honest
number.** The cycle that wrote the row hit `event1` returning HTTP 500 and 17
`Job events fetch failed: read operation timed out` on individual
`/job_events/` fetches. It persisted 4,624 jobs; a later API call with all four
controllers answering sees 5,383. So the row is a partial fleet, not a wrong
fleet — the collector degrades per controller instead of dropping the write,
which is the behaviour we want, but it means the first row after a four-month
gap should not be read as a baseline.

**What this revision does not do.** It does not fix the RHACS failures it now
names. `rh1-2027.lb1543-ocp-ops-day-cnv` pins
`rh1-2027-lb1543-1.0.10` at `event.yaml:22` and `test.yaml:22`, which resolves
to `5efd9dc` (2026-11-26) — three commits behind the `54a7f2eb` fix in
`rhpds/core_workloads#210`, because the same tag name exists in four repos and
the cut has to be coordinated. It does not widen the worker's live scope, does
not touch the dashboard/API work in `#309`–`#314` (left open and unmerged
deliberately: not event-critical), and does not repair the two tier-3 write
losses on `sandbox-9j59j-zt-rhelbu` / `sandbox-tbbgr-zt-ansiblebu`.

One probe error worth recording so it is not mistaken for a defect later:
`GET /api/v1/dashboard/aap` returns the SPA's `index.html`, because the
dashboard routes are mounted bare (`/dashboard/aap`) and the SPA catch-all
answers everything under `/api/v1/` that no route claims. The frontend calls
`/dashboard/aap` with an empty `API_BASE` and is unaffected. Unknown `/api/*`
paths answering HTML instead of a 404 is a wart, not a regression from this
release.

**A later health read is `degraded`, and it is not this release.** At 16:20:24
`/health` reported `degraded` with `aap: ok` and `tier3: stale` — the tier-3
component, which only appears once a sweep measurement lands, and the
measurement behind this one was computed at `16:16:58`, after the reads above.
It names one stale cluster: `ocpv02`, `sweep_age_seconds: 7201` against a
7200 s target, with `ocpv04` at 7039 right behind it. That age puts ocpv02's
last tier-3 write at **14:16:57**, 106 minutes *before* the 16:03:26 rollout,
and `ocpv04`'s at 14:19:39 — while the new scheduler sweeps `ocpv01` and
`ocpv03` normally (352 s and 524 s at the same instant). So the sweeps run, and
these two clusters are the known lost-write gap, not a regression from rev 20.
This is written down because the table above would otherwise read as "health
was ok when this was written", which stays true and stops describing the
endpoint eight minutes later.

## 2026-12-16 ~13:23–14:03 UTC — revisions 21 and 22: an uncollected block stops rendering as zero, and a staleness threshold stops being a sleep

Two rollouts fifteen minutes apart, authorised out of band on a Wednesday
("merge build deploy") rather than held for the Friday window that normally
gates a StarGate build and a rollout to the `stargate` namespace on infra01.
Revision 21 carries images. Revision 22 is values only.

| PR | Merge (UTC) | Squash | What |
|---|---|---|---|
| **#326** | — | `61cfa37` | `avg_wasted_minutes` computed from attempt timestamps, not the constant `15` |
| **#327** | — | `4089b49` | a test stopped writing `scan-history/babylon-*.json` into the corpus |
| **#328** | — | `af73018` | BabylOn freshness alarm, phase 1 |
| **#329** | 13:23:17 | `a27b21e` | a query that never ran is not zero failed, phase 2 |
| **#330** | — | `eae1f5a` | the staleness alarm wired to `/health`, phase 3a |
| **#331** | 13:41:36 | `fb0668d` | revision 21: pin the digests built from `9fe65cf` |
| **#332** | 13:47:25 | `17d28bd` | revision 21: re-pin to the tree that actually deploys |
| **#333** | 14:02:54 | `c055734` | the staleness threshold was the worker's sleep, not its cadence |

| Time (UTC) | Helm rev | Images | Note |
|---|---|---|---|
| 13:47:47 | 21 | api 381 / scanner 67 / frontend 141 | 22 s after `17d28bd` merged; `--wait` passed, which is what proves `init_db()` and the alembic upgrade ran |
| 14:03:13 | 22 | unchanged | values only, 19 s after `c055734`; api pods rolled at 14:03:20 and 14:03:31 |

| Component | Digest | Build |
|---|---|---|
| api, beat, worker | `sha256:6f9547909716…` | api 381 |
| scanner, scheduler, babylon-worker | `sha256:c23c27522d07…` | scanner 67 |
| frontend | `sha256:8bf7a99bde42…` | frontend 141 |

`stargate-beat` and `stargate-worker` survived both upgrades untouched, which
confirms the chart neither renders nor prunes them: they are live objects the
chart does not own, and `helm upgrade` leaves them alone.

**The migration.** `alembic_version` moved to `w4f5a6b7c8d9`. `lab_identities`
landed with **36,461** rows against a predicted ~36,454, backfilled in 15.4 s
inside `init_db()`.

**What changed on the wire, sampled before and after.** Five endpoints were read
either side of the rollout:

| Endpoint | Fields before → after | Difference |
|---|---|---|
| `/dashboard/overview` | 44 → 48 | `_cycle_errors: []` |
| `/dashboard/pools` | 16 → 17 | `_cycle_errors: []` |
| `/dashboard/provisioning` | 881 → 882 | `_cycle_errors: []` |
| `/dashboard/stuck-instances` | 11 → 12 | `_cycle_errors: []` |
| `/admin/scheduler/status` | 74 → 74 | nothing; 27 live scan values moved |

The count is **four**, not five. An earlier note during this release said five;
`/admin/scheduler/status` does not carry `_cycle_errors` and its 74-key shape is
unchanged. Of the *shape*, `_cycle_errors: []` is the only addition on each of
the four, and `/dashboard/provisioning` kept its 143 nulls — the Phase 2 null
path did not mis-fire on live data.

**`errors.systemic` fell 51 → 1.** Recorded because it is large and observed,
not because it is understood. `total_failures` moved only 449 → 437 while
`systemic` fell by 50, so the classification moved and the population did not;
`ssh_connection_failed` disappeared outright while `connection_refused`,
`datavolume_failed`, `datavolume_not_ready` and `pvc_not_bound` appeared. Nothing
in this release was designed to do that. Unattributed.

**Revision 22: the threshold was the worker's sleep.** `600` was not derived from
how often the BabylOn worker finishes an artifact. It was derived from
`babylonWorker.interval: 180` — the sleep between cycles. A scan that writes a
7-key mid-cycle artifact every ~2–3 minutes and a 17-key complete one every
8–14 minutes cannot be aged against its own sleep. Measured complete-artifact
gaps on 2026-12-16: **497 s, 839 s, 842 s**, plus 1,450 s under rollout load.
`2400` is 2.9x the worst clean gap and 1.65x the worst observed.

The false `stale` that prompted it was not a missed write either:
`_load_latest_babylon` skips an artifact whose `_cycle_complete` is `False`,
which is correct — those are mid-cycle saves — but it means the only artifact
`/health` ages is the complete one, and the complete one arrives on a different
schedule than "a new file appeared" does. The alarm was right about its input
and wrong about the interval it expected the input on.

Verified live after revision 22: `STARGATE_BABYLON_SCAN_STALE_SECONDS=2400` in
the running api pod, `/health` `babylon: ok` with
`babylon_detail {"age_seconds": 299, "stale_after_seconds": 2400.0}`, the age
climbing 299 → 833 s between 14:04:14Z and 14:13:07Z.

**`tier3` was missing from `/health` for seven minutes, and that is documented
behaviour running slower than its own comment.** Before the rollout `/health`
carried `tier3: "stale"` — a pod that had been up for hours. After it, `/health`
returned 11 components and `status: ok` with no `tier3` key at all. The component
is gated on a non-empty cache (`if clusters:`), and the cache fills only once
`tier3_freshness.refresh()` completes, so "not measured yet" renders as "not
there" instead of as `unknown`.

The measured first cycle was **424 s** — thread start 14:03:49, first `MV refresh
complete` 14:10:53, first tier-3 measurement cached 14:10:56 — against a code
comment that says the component is omitted "for the minute before the loop runs".
Seven minutes of `ok` with a check absent is the same shape as the defects this
release set out to end: absence rendered as health. It is not a regression from
revision 21; it is a pre-existing window that a restart makes visible.

**Two probe errors, recorded so nobody repeats them.**

1. `oc exec … python3 -c "tier3_freshness.cached()"` cannot measure the server.
   The command runs a *new* process with its own module-level `_cache`, so it
   returns `{"clusters": [], "computed_at": None}` whether or not the server has
   ever refreshed. Two replicas agreeing on `None` looked exactly like a dead
   cache and started a root-cause hunt; both were fresh interpreters. The only
   valid read of server state is an HTTP request to the server, or a log line it
   wrote.
2. The age watch printed `RESET OBSERVED` at 14:14:03 when nothing reset. `oc`
   had expired and returned nothing, and `awk` read the missing field as `0`,
   which is below the 200 s reset test. A missing measurement scored as a fresh
   one. The reset is still unproven — the age was climbing normally when the
   probe died.

**The Demolition call still returns 401.** Both calls inside the BabylOn worker
cycle fail with `HTTP Error 401: Unauthorized`, on old and new pods alike, so it
predates the release. It is written down because it now sits beside an alarm that
works: an auth failure that has been failing quietly should not be discovered by
the alarm that finally notices it.

**What these revisions do not do.** They do not change the production write path:
StarGate recommends, the Governor provisions. Phase 3b — a failed-collector
component on `/health`, and the `collect_all_instance_mapping()` residual that
returns `{}` rather than an error block — is still open, and its input
(`cycle_errors`) is merged but not yet consumed by any component. Reclamation
stays at 24 h with its review note and owner. Main moved twice more after
revision 22 (`#313`, `#334`, at `b01c2ca`) with no image change, so revision 22
is still the deployed tree; the provenance error in the revision-21 header —
builds 378 and 379 attributed to commits no build records — is corrected in
`#335`.

## 2026-12-16 ~14:43 UTC — phase 3b: a failed collector is not a healthy platform

Merged as `dd0b01d` (**#339**), 14:43:44 UTC. **Not deployed.** It changes two
Python files and no image digest, so it waits for the Friday window (Dec 18) on
its own; the tree deployed on infra01 is still revision 22.

**What the seven-minute window actually was.** The revision 21/22 entry above
records `/health` answering `ok` from 14:04:14 while `tier3` was absent, and
notes the component is gated on a non-empty cache. The rest of that observation
arrived at 14:26:36, when both replicas published their first Tier-3
measurement:

| Read | `status` | `tier3` | Non-`ok` components |
|---|---|---|---|
| 14:04:14 | `ok` | absent | none |
| 14:35 | `degraded` | `stale` | `tier3` only |

`computed_at` 14:26:36 on both replicas (14:26:36.606226+00:00 and .624329),
`measurement_age_seconds` 350 and 351, 14 components. The stale clusters are the
known lost-write gap already written up in the rev-20 entry: **ocpv02** at
187.6 h with 1332/1332 scanned, **ocpv04** at 4.0 h with 476/489. So the
condition underneath was true for the whole seven minutes. Nothing changed at
14:26 except that something finally measured it. A component that has not
reported contributes nothing to `all_ok`, so "we have not looked" rendered as
"we looked and it is fine" — the exact defect this release exists to end, in the
one place the release had not yet reached.

**The reset is now proven, and not by the probe that lied.** The entry above
records a false `RESET OBSERVED` at 14:14:03 and leaves the reset unproven. It
is proven now, by a measurement that cannot be forged: the age **fell**.

| Time (UTC) | `babylon_detail.age_seconds` | Complete artifact |
|---|---|---|
| 14:13:07 | 833 | `babylon-20261216-140539.json` |
| ~14:35 | 274 | `babylon-20261216-142812.json`, 2,835,990 bytes, 17-key |

An age can only fall below its predecessor if a newer complete artifact arrived;
`_load_latest_babylon` skips mid-cycle saves, so nothing else can lower it. The
writer wrote and `/health` picked it up.

**The change.** Two halves of one defect, shipped together:

* `api/routers/health.py` gains a `collectors` component fed by the existing
  `cycle_errors()` detector rather than a second copy of the rule. The
  vocabulary is now three words, not two: measured-and-failed is `error` (it
  degrades the platform but does not escalate, because only `api` and `database`
  are critical), not-measured is `unknown`, measured-and-clean is `ok`. Detail
  sits under `collectors_detail`, omitted entirely when there is no artifact,
  because `all_ok` reads every *string* component as a status.
* `cli/babylon_worker.py`: `collect_all_instance_mapping()` returned `{}` when
  `oc get anarchysubjects` failed. `_oc` returns `None` on failure and `""` on a
  successful query with zero rows, and `if not raw` collapsed the two, so an
  expired token stored "this fleet has no labs mapped" and every dashboard drew
  a quiet fleet. It now stores `{"error": ...}`. No dashboard needed changing:
  `instances_by_lab` already degraded that shape to `{}`, having been written
  for it.

**Recorded as still broken, not fixed here.** The same `if not raw: return {}`
collapse remains in `collect_pool_summary()`, `collect_catalog_items()`,
`collect_summit_namespace_mapping()` and `collect_guid_lab_mapping()`. Four
collectors can still store a failed query as a genuine empty result — that is,
the new component reports what the artifact contains, and for those four the
artifact permanently loses the distinction. A follow-up, not a widening of this
PR.

**Verification.** `tests/test_health_failed_collectors.py`, 13 tests, including
the writer-to-reader join: the worker's error block reaches `/health` as a
failed collector. Two existing fixtures (`test_babylon_health_alarm.py`,
`test_refresh_loop_resilience.py`) pin the collector verdict fresh for the reason
they already pinned `_babylon_scan_age`: a test about Tier-3 must not be decided
by an unrelated component's `unknown`. Full suite 3738 passed / 25 skipped;
`ruff check .` clean; CI `Build API Image (no push)`, `Secret Scan` and
`Tests + Lint` all pass.

It remains true that StarGate recommends and the Governor provisions: nothing
above touches the production write path.

## 2026-12-18 ~16:37 UTC — revision 23: the 90-day window, and an index that was only a prediction

Merged as `6d74518` (**#344**), 16:30:46 UTC; values pinned in `751d98c`
(**#351**). Helm revision **23**, deployed 16:36:44 → 16:37:55 UTC — 71 seconds,
`STATUS: deployed`, no rollback. This is the release the previous three entries
were waiting for: #339, #341, #342, #343 and #348 had all merged without a
deploy, and the tree on infra01 was still revision 22 from Dec 16.

**Three images, and only the ones that earned it.** Built from a clean
`git archive 6d74518 | tar -x -C <dir>`, never `--from-dir=.`:

| image | build | digest | forced by |
|---|---|---|---|
| api | 382 | `75db8c78…b72d0` | #344, #348, #339 |
| scanner | 68 | `67eb3a48…71373` | #339 (`cli/babylon_worker.py`) |
| frontend | 142 | `1a440e44…303a` | #344 (`TimeRangeContext`, `EcosystemHealth`) |

`helm template` renders exactly those three (api ×1, frontend ×1, scanner ×2 —
the scanner image is also `babylonWorker`). #340, #341, #342 and #343 are a
workflow test, docs and a pre-commit script and change no runtime directory.

`beat` and `worker` are not in this chart and were re-pinned by hand after the
upgrade, which is the promise the rev-21 entry records as having been broken
once already. Both are at the rev-23 api digest and both stay at 0 replicas.

**The index is real, and the honest-limits number in #344 was pessimistic.**
The migration `x5a6b7c8d9e0` ran on api startup through `init_db()`:

```
alembic_head          x5a6b7c8d9e0
idx_eval_fail_window  indisvalid=t  indisready=t  315 MB
CREATE INDEX … USING btree (evaluated_at)
  INCLUDE (failure_class, lab_code, cluster_name) WHERE outcome = 'fail'
```

It did **not** land INVALID. That was the specific risk: `init_db()` swallows
migration errors, so a failed build would have left an invalid index nobody
would notice. It is built without `CONCURRENTLY` as house rule requires, which
took an ACCESS EXCLUSIVE lock on `evaluations` for the build — a few seconds on
a 315 MB index, in a Friday window.

#344's commit message says the index should give "~0.8–1s at 90d, extrapolated
… not yet built in production". Measured on the deployed pods:

| Read | 90-day window |
|---|---|
| first call, cold cache | 3.07 s |
| warm, three consecutive | 0.53 s / 0.56 s / 0.47 s |
| before the index (commit's own measurement) | 14.13 s |

`EXPLAIN` confirms `Parallel Index Only Scan using idx_eval_fail_window`, and
`pg_stat_user_indexes` shows 12 scans and 1,038,064 tuples read. The window now
returns **259,464 failures across 54 classes** under the "top ten" cut. The SQL
rewrite alone was never going to do this — the commit said so, and the
measurement agrees.

**A fault found on arrival, not caused by this release.** Both api replicas had
been **OOMKilled** that morning:

| Pod | Killed (UTC) | Exit | Limit | RSS at death |
|---|---|---|---|---|
| `…qdwdd` | 10:48:03 | 137 | 2 GiB | 1.81 GiB |
| `…mlmss` | 11:34:48 | 137 | 2 GiB | 1.81 GiB |

Both had started at 2026-12-16T14:03Z with the revision 22 rollout, so both died
after ~45 h and within 47 minutes of each other. It is not a spike: the retained
samples sit flat at 1.78 → 1.81 GiB, and `python_bytes` is only 444 MB — the
memory is held outside Python's heap and never returned. RSS ratchets to the
limit and the next concurrent `POST /runs/…/stages/…/evaluate` burst kills the
pod. This release resets the clock on both replicas; **it does not fix the
cause.** Expect the same pair of OOMs around Sunday 2026-12-20 ~13:30 UTC unless
the limit is raised or the retention is addressed first.

**Verification.** `/healthz` 200 in 4.7 ms (the "probe timeout with
`timeoutSeconds: 2`" observed on Dec 17 is not reproduced); `/health` returns
`ok` in 291 ms with the `collectors` component from #339 present. Five
workloads rolled, zero restarts, `helm history` shows revision 23 as `deployed`.
The tree is `751d98c`.

**Held back deliberately.** **#346** (catalogue entities) is green and
undeployed. It also carries a migration, and two migrations in one window make a
rollback answer "which one" with no evidence to settle it. It goes next, alone.

It remains true that StarGate recommends and the Governor provisions: nothing
above touches the production write path.

## 2026-12-18 ~17:04 UTC — revision 24: five PRs in one roll-up, and a correction to revision 23

Five PRs merged in order and deployed together. Values pinned in `cf0f796`
(**#353**); Helm revision **24**, 17:03:56 → 17:04:39 UTC — 43 seconds,
`STATUS: deployed`.

| PR | commit | what it does | images |
|---|---|---|---|
| #345 | `6ef5273` | a refused Sandbox API call is not a success | api + scanner |
| #346 | `131bc78` | catalogue entity health | api |
| #347 | `33d3e41` | vite 8.3.5 → 8.4.4 | frontend |
| #349 | `b0d83c9` | action selection is a policy, not a sort | api + scanner |
| #350 | `d96e894` | the prompt gets 118 classes, not 8 | api |

**The correction first, because it is mine.** The revision 23 entry above says
#346 was held back because "it carries a migration, and two migrations in one
window make a rollback answer *which one*". **#346 has no migration.** It is four
files — `api/routers/dashboard/catalogue.py` (538 lines), its two-line import,
a 365-line test and a docs page — and no `alembic/versions/` entry of any kind.
I asserted the migration and the rollback argument in the values header, in this
log, and in the release reasoning, and none of it was checked against the diff.
Revision 23 was a sound deploy; the reason given for excluding #346 from it was
fiction. Both the values header (#353) and this entry now say so.

**Combined-tree CI, because five PRs each validated against an older `main`.**
`ci.yml` runs on `push`, so `d96e894` is the only commit where the five are
tested together: **StarGate CI**, **Secret Scan** and **Publish Images** all
succeeded on it. That is the evidence the combination holds, not the individual
green checks.

**Images.** Clean `git archive d96e894`, then `--from-dir=<dir>`:

| image | build | digest | duration |
|---|---|---|---|
| api | 383 | `ee7c9bb4…ad732` | 277 s |
| scanner | 69 | `fc285bea…01e222` | 59 s |
| frontend | 143 | `b1ee52e7…2ec114` | 40 s |

The api build jumped from 113 s to 277 s; nothing pathological, it is #346's 538
lines plus #350's module. The scanner is rebuilt although no collector changed:
`Containerfile.scanner` copies `engine/`, `db/` and `cli/` wholesale, so #345
(`engine/rhdp_client.py`) and #349 (`engine/action_selection.py`,
`db/repository.py`) alter its contents while nothing inside it reads that code.
`beat` and `worker` were re-pinned by hand again, per the standing warning.

**Verified in the running pods, not inferred from the diffs.**

* `/healthz` 200 in 16 ms, `/health` `ok` in 284 ms, 14 components, zero
  restarts across all five workloads.
* **#346**: `/dashboard/catalogue-entities` returns 234 entities over 332,623
  evaluations — `health_rate` 99.4, `success` 169 / `warning` 43 / `error` 22,
  with the `infrastructure` line separate at 130 entities, 5,081 evaluations and
  2,776 failed. Cold 7.85 s, warm 1.48 / 1.76 / 1.48 s. The three knobs keep
  their defaults; nothing was added to `extraEnv`.
* **#350**: `known_failure_classes_block()` renders **118 class lines** in
  production and `FALLBACK_CLASSES_BLOCK` is not in use. The silent 8-class
  fallback is gone, and the log line that would announce it exists.
* **#349**: no runtime proof is offered. It changes which action a *new*
  investigation queues, and no investigation has run since the deploy. The
  policy is `PREFER_READ_ONLY` with a stated risk/approval ordering, and the
  test that used to assert `cleanup_stuck` for `pods_crashlooping` now asserts
  that `cleanup_stuck` stays among the candidates and is *declined* with a named
  reason. That is a unit-level claim until a run exercises it.

**The OOM clock, reset for the second time today.** Revision 24 restarted both
api replicas at 17:04Z. Last known behaviour is a ~45 h ratchet to the 2 GiB
limit (revision 23's entry has the two kills). That puts the next pair around
**Sunday 2026-12-20 ~14:00 UTC** unless the limit or the retention is addressed.
Still unfixed, and now the only known fault with a countdown on it.

It remains true that StarGate recommends and the Governor provisions: nothing
above touches the production write path.

## 2026-12-18 ~21:17 UTC — revision 25: the gate stops counting its own verdicts as evidence, and GeoLux stops losing a third of its deliveries

Two PRs, both merged after revision 24 was deployed, so both rendered nothing
until this upgrade. Values pinned in `c69f1a2` (**#357**); Helm revision **25**,
21:17:04Z, `STATUS: deployed`.

| PR | commit | what it does | images |
|---|---|---|---|
| #355 | `05e5fd3` | GeoLux stops dropping events, the auto-LLM stops re-proposing a rejected group, the api limit doubles | api + scanner |
| #356 | `3d1202d` | the investigation gate stops suppressing on verdicts its own prompt invented | api + scanner + frontend |

**Images.** Clean `git archive 3d1202d`, then `--from-dir=<dir>`:

| image | build | digest | duration |
|---|---|---|---|
| api | 384 | `8e57b314…c2a0c` | 140 s |
| scanner | 70 | `5b88301e…e05400` | 83 s |
| frontend | 144 | `a551f81b…280b9a` | 34 s |

Both PRs reach the scanner although no collector changed:
`Containerfile.scanner` copies `engine/`, `db/` and `events/` wholesale, and both
PRs change `engine/` and `events/`. `beat` and `worker` were re-pinned by hand
again, per the standing warning. Neither PR carries an alembic revision.

### The gate, measured before and after

Before, on one api pod over 30 hours: **2,728 decisions, 0 queued, 2,700 of them
`learned: <class> on <catalog> was TRANSIENT`.** The verdicts behind those 2,700
came from a prompt rule that answered *missing namespace* with TRANSIENT — a rule
written when a vanished namespace plausibly meant a finished teardown, and kept
after 61 % of production destroys failed the same day. 253 of the stored
`namespace_missing` verdicts were TRANSIENT, 60 ACTIONABLE.

After, in the first **14.8 minutes** on two pods:

| | pod `…dwwdz` | pod `…jz97g` |
|---|---|---|
| decisions | 14 | 18 |
| queued | 3 | 3 |
| skipped | 11 | 15 |
| by reason | recent 5, provisioning 4, pattern-covered 2 | recent 11, provisioning 4 |
| `learned` | **0** | **0** |

Every one of those counts matches the pod's own log lines exactly (11 skips /
3 queues, and 15 / 3), so the tally is reporting the gate rather than a
re-derivation of it — the figures it replaced were a guess about which cap was
binding. `learned_decay_days` reads **7**, the new default, because
`STARGATE_INVESTIGATE_LEARNED_DECAY_DAYS` is not set in the values file.

Six investigations were created in that window, all `auto_anomalous`, six
**distinct** `(lab_code, failure_class)` pairs, five already `complete` and one
queued: `namespace_missing`, `nested_api_not_ready` ×2, `service_has_no_endpoints`
×2, `pvc_not_bound`. No duplicates across the two replicas, which is the part
worth checking — both pods run the gate concurrently and the namespace dedup is a
database read, not a lock.

The first investigation to complete under the new rule, `3433`, carries
`trust_dimensions.verdict_rule = 2` and `verdict = ACTIONABLE`. That is the
stamping path working end to end, not a unit test.

**What the five fixes were.** The prompt no longer derives TRANSIENT from a
missing namespace. `VERDICT_RULE_VERSION = 2` is stamped into `trust_dimensions`
by the maintenance worker and the gate's learned query filters on it as a SQL
JSON path, so a verdict produced by the withdrawn rule cannot authorise
suppression. Learned suppression now decays after
`STARGATE_INVESTIGATE_LEARNED_DECAY_DAYS`. The same-criterion override is scoped
to the failing `stage_id` on both creation paths, not to the whole lab. The scan
picks the dominant failure class by count instead of the alphabetically first
(`string_agg` without `ORDER BY` sorts by value). And the page reports the reason
it actually skipped, from `engine/gate_stats.py` — a pod-local, bounded deque,
labelled "this api process", with no new table and no write per decision.

**Retired, not migrated.** Of 3,284 investigations, **3,196 carry a
`trust_dimensions.verdict` and every one of them predates `3d1202d`** — 1,695
TRANSIENT, 998 ACTIONABLE, 455 empty, 48 UNKNOWN. Zero carry `verdict_rule = 2`
at deploy time. All 3,196 stop authorising suppression the moment this revision
is live. That is the intent, and the reason for a version number: the rows are
evidence produced by a rule that has been withdrawn, and rewriting them in place
would have destroyed the record of what that rule said.

### GeoLux: 51 of 51, and the pass filter is a boolean

GeoLux had been dropping 5,757 of 17,694 deliveries (32.5 %), every one a 429
against a 60 req/min/pod ceiling while the api emitted ~90. Measured over a
five-minute window on this revision, against `event_log` as the source of truth:

| | count |
|---|---|
| forwardable rows in window (lab namespace, not filtered, failed/warned/completed) | 51 |
| `GeoLux event delivered` lines in the same window | 51 |
| missing | **0** |
| extra | **0** |
| `429` responses | **0** |

The window offered about **10/min across both pods**, so it proves there is no
loss at *this* load; it does not prove the ceiling holds at 90/min, because the
fleet is not producing 90/min right now. The ceiling fix is a queue/limit change
verified by the absence of 429s, not by a load test.

The pass stream is now a **boolean** (`STARGATE_GEOLUX_FORWARD_PASSED`, `false`
on infra01), not a sampling percentage. A sampled pass stream would understate
GeoLux's pass *rate*, which is the one number a pass stream exists to report;
dropping the whole stream keeps the rate honest and removes the largest single
block of volume. In a four-minute sample, 566 of 613 events were `pass` and were
filtered.

### The auto-LLM jam, and the two rows that end it

The jam was measurable: 100 quality-gate rejections, all
`hwjlh/unclassified, outcome=red, red_dimensions=['edd']`, and **no row
written** — so `_uncovered_groups` kept offering the same text and the loop
re-proposed it roughly every two minutes, indefinitely.

A rejection now writes a negative-cache row: `proposed_class = '__gate_rejected__'`,
`quality_passed = false`. It is filtered out of the review list and approving it
is refused (409). Observed at 21:26:42Z and 21:26:56Z, one row per pod (both had
the same candidate), `quality_outcome = red`, from a model reply of literally
`OK (5447 bytes)`:

```
Auto-LLM: classified 0, rejected 1, errors 0, from 1 candidates
```

Four minutes and roughly four further cycles later, **still exactly two rows**.
The group stopped being retried, which is the behaviour that was missing: the old
code produced a log line and forgot it.

### The 4 GiB limit is a fuse extension, not a fix

The api limit went 2Gi → 4Gi. The growth is still unexplained: on revision 24,
replica `…974jt` went 125 → 445 MiB in ten minutes and then sat flat at 451–455
for 85 minutes, while `…q6rkj` climbed **+38 MiB/h** from 312 MiB — 2Gi in ~46
hours. `MALLOC_ARENA_MAX=2` was already set. At that slope 4Gi buys roughly **4.4
days** and records the growth as an open question instead of closing it. Sixteen
minutes in, the two replicas read 598 MiB and 226 MiB.

### What this entry does not claim

* **Learned suppression itself is not yet exercised under rule 2.** No rule-2
  TRANSIENT verdict exists, so what is shown is that the 3,196 withdrawn verdicts
  no longer authorise a skip — not that a correctly earned TRANSIENT verdict now
  behaves differently. The decay and the stage scoping are covered by tests; the
  production observation is absence.
* **The 100-minute restart check is outstanding.** Fifteen minutes in, both
  replicas are 0-restart with the 4Gi limit in place. The revision 24 pattern
  killed both replicas at ~45 h, so the meaningful read is 24 hours out, not now.
* **`/dashboard/investigations` was slow once.** One request took **18.4 s**
  immediately after start while the first scan ran. Warm, the same query returns
  in **144 / 155 / 312 ms**. Recorded rather than explained.
* **The auto-LLM's blast radius is still capped by a truncation.**
  `_uncovered_groups` takes the top 200 groups by count *before* excluding
  already-proposed texts. There are 3,323 unclassified failure groups in the
  database; only **3** are inside that top 200 and 2 are eligible, so 3,320 are
  unreachable by the current query. Grouping-first fixed the newest-60-rows trap,
  not the limit-before-filter one.
* `/healthz` 200 in **111 ms**, `/health` 200 in **1,741 ms** with 14 keys, every
  status entry `ok`; zero 5xx, zero tracebacks and zero `ERROR` lines in either
  pod over the window. The only recurring warning is the pre-existing
  `Demolition fetch failed: HTTP Error 401`.

### The secret scan false alarm

`Publish Images` failed on the merge commit `3d1202d` with
`curl: (7) Failed to connect to github.com port 443` while installing gitleaks,
and the same run hit 503s on checkout. Re-running all three workflows on the same
commit turned them green with no change to the tree. Independently, gitleaks with
the repository's `.gitleaks.toml` over the working tree (12.15 MB) and over the
commit range (34.88 KB) found no leaks; the only `.env` change is a commented
variable name with a default of `7`, and the values file references the GeoLux
key through `secretKeyRef` only.

**The LLM key in `STARGATE_LLM_HEALTH_TARGETS` is still inline JSON in the values
file, and rotating it is deliberately deferred by the operator.** That is a design
fault, not a scan miss: the health-probe targets carry `api_key` as a literal
where it belongs in `stargate-secrets`, and no scanner flags it because it looks
exactly like configuration.

It remains true that StarGate recommends and the Governor provisions: nothing
above touches the production write path.

## 2026-12-18 ~23:00 UTC — revision 27: the probe stops failing WebSocket endpoints, and lifecycle evidence becomes findable

Five PRs merged since revision 25. Values pinned in `1d35235` (**#364**); Helm
revision **27**, 23:00:51Z, `STATUS: deployed`. Revision **26** (23:00:03Z)
was a mistaken upgrade that deployed nothing: it ran with the values file from
the `4865aba` archive, which predated the `#364` merge and still carried the
revision-25 digests, so every Deployment was reconciled to the image it
already ran. The pods did not roll and revision 27 was deployed 48 seconds
later with the merged values. Recorded because a no-op revision is easy to
misread as a rollout in the history.

| PR | what it does | images |
|---|---|---|
| #359 | a 426 Upgrade Required is unobserved, not a failed health check — stops `health_check_failed` for healthy WebSocket-only labs (troshka VNC) | api + scanner |
| #360 | `query_lifecycle_outcomes` resolves the sandbox namespace through `lab_placements` to its Babylon workshop name — the join the Dec-10 `namespace_missing` family lacked | api |
| #361 | docs only: the CNV report withdrawal | none |
| #362 | `_uncovered_groups` filters already-proposed groups in SQL and drops the LIMIT — 3,320 of 3,323 candidate groups were unreachable | api + scanner |
| #363 | `complete_investigation` stamps `error`, not `complete`, when the run produced no final report — 396 rows in production read `complete` with an empty `root_cause` | api |

**Images.** Clean `git archive 4865aba`, then `--from-dir=<dir>`:

| image | build | digest | duration |
|---|---|---|---|
| api | 386 | `900b3427…e5dd7` | 278 s |
| scanner | 72 | `39fbc178…c1be0d` | 190 s |
| frontend | 146 | `0b912d54…afca4` | 82 s |

An earlier build set (385/71/145 from `git archive 896ff71`) was superseded
before deploy when #361–#363 merged; those images were never rolled out.
`beat` and `worker` were re-pinned by hand to the api digest, both 0 replicas,
per the standing warning. No alembic revision in this release.

### Verification

`/healthz` 200 in 11 ms from inside the pod; 2/2 api pods, 0 restarts;
gate queue depth 0; the only log errors are the known pre-existing Demolition
401. Gate decision counters reset with the pod (pod-local scope, as at rev
25). Still time-gated at this writing: 100-minute and 24-hour restart checks.

### Follow-ups held open

- The 396 empty-`root_cause` rows predate this fix and need a backfill
  decision (re-mark or re-run).
- #3453-class investigations should be re-checked now that the workshop-name
  join can find their teardown evidence.

## 2026-12-19 — post-rev-27 repairs: a stuck teardown cleared by hand, and 396 phantom diagnoses re-marked

No image was rebuilt; both rows are a production mutation and a data repair,
recorded here because neither has another home.

| When (UTC) | Where | Change | Why | Revert |
|---|---|---|---|---|
| ~00:40 | `sandbox-8fhjp-ocp4-cluster` on `ocpv01` | Removed the stale `foregroundDeleteVirtualMachine` finalizer from VMI `control-plane-cluster-8fhjp-2`; the namespace then completed teardown on its own | Stuck `Terminating` for 13+ hours (investigation #3468, approval-queue action #22945): the completed `virt-launcher` pod was never GC'd, so the VMI held its finalizer and the namespace controller reported 1 remaining pod. The finalizer was removed by `jkershaw@redhat.com` — the scanner SA is read-only by design. This is the 64th recorded instance of the pattern since Aug 25; the chronic KubeVirt finalizer deadlock is with the CNV team as a ticket candidate. | Not reversible and not wanted: the namespace was reclaimed cleanly (verified: no leaked PVs, no residual pods). |
| ~00:45 | `investigations` table | `status := 'error'` for **396** rows that were `complete` with an empty `root_cause`, single transaction, with an undo table `investigations_status_backfill_20261219` written in the same commit | These predate #363 (rev 27): `complete_investigation` stamped `complete` even when the run produced no final report. 102 carried a non-null error, 294 had none. Reviewers saw completed diagnoses that did not exist. Existing errors were preserved; the errorless rows got a note naming the pre-#363 pipeline. | `UPDATE investigations i SET status=b.old_status, error=NULL FROM investigations_status_backfill_20261219 b WHERE i.id=b.id;` — note this also clears the note on rows that had no error before. |

## 2026-12-19 ~01:55 UTC — revision 28: a Saturday deploy, approved in session, and the reason the Friday rule exists

An out-of-band release: #367 was requested built and deployed the day after
it was written, explicitly approved in session. Recorded here because the
Friday rule is the only reason it needs recording. Values pinned in #368
(`1d35235` successor); Helm revision **28**, `STATUS: deployed`.

| PR | what it does | images |
|---|---|---|
| #367 | `reclamation_state_for` falls back to a gap-detector `destroy-complete` pass episode when no resolution record is visible — the evaluator stops scoring reclaimed labs as `namespace_missing` (measured: investigation 3380's lab, episode at 12:59, failure at 19:35) | api + scanner |

**Images.** Clean `git archive 5984ecc`, then `--from-dir=<dir>`:

| image | build | digest | duration |
|---|---|---|---|
| api | 387 | `31554476…7bdda1` | 292 s |
| scanner | 73 | `880f359a…8c6ed3c` | 65 s |
| frontend | 147 | `3e69275e…853179b` | 90 s |

`beat` and `worker` re-pinned by hand to the api digest, both 0 replicas.
No alembic revision. Verification: `/healthz` 200 in 26 ms, 2/2 api pods,
0 restarts, the only log errors the known pre-existing Demolition 401.

**Why it could not wait for Friday:** the `namespace_missing` family was
regenerating on every scanner cycle against teardowns the evaluator could
not see — each one an investigation candidate and a review-queue row. The
fix stops the bleeding at the source; the backlog it leaves behind is what
review is for.

## 2026-12-22 ~00:10 UTC — revision 29: an idle-stopped lab is a lifecycle state, not a failure

Second out-of-band deploy in one week, again explicitly approved in session
(a Monday request that crossed midnight UTC). Values pinned in #371; Helm
revision **29**, `STATUS: deployed`.

| PR | what it does | images |
|---|---|---|
| #370 | the idle-stop controller's own breadcrumb (`sandbox.redhat.com/original-replicas`) becomes `lifecycle_state='idle_stopped'`: a failing stage whose evidence carries the signature evaluates as a tagged pass — D1's shape, same column as `reclaimed` | api + scanner |

**Images.** Clean `git archive b2ada62`, then `--from-dir=<dir>`:

| image | build | digest |
|---|---|---|
| api | 388 | `9c72191c…f5ab38` |
| scanner | 74 | `a57bb505…6edb9eb` |
| frontend | 148 | `c2be88bf…58ad4` |

`beat` and `worker` re-pinned by hand to the api digest, both 0 replicas. No
alembic revision.

**Why it could not wait for Friday:** measured 535 evaluations/day of
`showroom_not_reachable` on `zt-ansiblebu` alone, every one against a
deliberately idled namespace (investigation 3461, human-confirmed ACTIONABLE
2026-12-21). The knowledge entry stopped the investigations; this stops the
evaluator from re-failing the same labs each cycle, which is what every
failing-labs count inherits.

**Operational note:** the deploy commands ran with the infra01 context pinned
explicitly — the operator's kubeconfig current-context was switching between
infra01 and the flightpath cluster mid-session, and one unpinned `helm
upgrade` answered "no deployed releases" from the wrong cluster before being
re-run pinned. Recorded because silent context drift is how a release
appears to deploy while touching nothing.
