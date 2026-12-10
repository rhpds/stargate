# Helm reconciliation: what an upgrade would do, and why it is not Friday's job

> **Status 2026-12-10 — executed.** Revision 8, status `deployed`, at
> 16:22:39Z. The first successful revision in the release's history: revisions
> 1–7 all failed, 1 on 2026-06-12 and 7 on 2026-07-17.
> Command: `helm upgrade stargate deploy/helm/stargate -n stargate -f
> deploy/helm/stargate/values-infra01.yaml --take-ownership`. No
> `--reuse-values` (§5 step 6), and **no `--atomic`**: revision 7's stored
> Secret has **zero** data keys against eleven live, so a rollback would have
> blanked every credential on the next pod start. The only safe failure path
> was to fix forward with `~/stargate-secrets-2026-12-10.yaml` in hand.
>
> The doc's model of the upgrade held, in every part that was tested:
>
> | Prediction | Observed |
> |---|---|
> | ownership conflict unless `--take-ownership` | flag used on every run, so not re-triggered on the day; §1.1's source reading stands |
> | the delete pass runs **only** with zero collected errors | the upgrade succeeded, so zero — and the loop at `client.go:441` therefore executed |
> | `Secret/stargate-secrets` is in the delete set, and `keep` alone saves it | ran, skipped by the annotation, eleven keys intact |
> | a PVC request equal to the bound claim is a no-op | no patch, no rejection (§1.2) |
> | ten `api` env entries are all code defaults | verified in the running pod: `gate_enabled` returns `False` unset, retention/batch are 7/1000 |
>
> Verified after, not inferred: `Secret/stargate-secrets` intact with all
> eleven keys and `helm.sh/resource-policy: keep`; both PVCs `Bound` at `300Gi`
> / `10Gi`, matching their requests; all five Deployments at desired replicas,
> `api` on `sha256:e0125394…` (build 369 of `2cdab42`); database serving
> 8,488,183 evaluations and 1,178,609 runs, 110 GB, newest row 16:29:09Z.
>
> **Later the same day — revision 9, 19:19:54Z.** A values-only change (#271,
> `ba09555`) raised `STARGATE_INVESTIGATE_MAX_ANOMALOUS_PER_DAY` 25 → 200,
> applied with the same `--take-ownership` command and again without `--atomic`.
> It also carried #269's `strategy: Recreate`, which is now live on
> `stargate-postgres` — rev 8 had left it at `RollingUpdate`. `api` rolled,
> because an env *value* sits in the container spec; `postgres` did not, because
> only `spec.strategy` moved. §2's structural-stall analysis is unchanged; it
> now describes an applied fix rather than a pending one.
>
> **Revision 10, 19:53:41Z — the first image change under the reconciled
> chart.** #273/#274 merged as `bab8697`; api build 370 and frontend build 134
> were pinned by digest (#275) and applied with the same command shape. This is
> the first run that exercised §1.1's delete pass with images that differ from
> the pods' inherited ones: `api` and `frontend` rolled, `postgres` did not, and
> the eleven-key Secret survived a second time. Six seconds end to end.
>
> **Correction (2026-12-10 21:13Z, after rev 11): `--take-ownership` is no
> longer required.** The claim below — that the two adopted objects carry no
> `meta.helm.sh/*` annotations — held on rev 8 only. They now carry
> `meta.helm.sh/release-name`, `meta.helm.sh/release-namespace` and
> `app.kubernetes.io/managed-by: Helm`, which means Helm owns them and the
> conflict check that made the flag necessary no longer fires. §1.1 has the
> mechanism and the evidence. The flag is still harmless and still correct to
> pass, but it is no longer load-bearing.
>
> One thing this release exposed that the document did not predict: the
> `postgres` Deployment had no `strategy`, so it inherited `RollingUpdate` on a
> `ReadWriteOnce` claim and deadlocked on `Multi-Attach` the moment its pod
> template changed. The volume was freed by deleting the old pod by hand; the
> structural fix (`strategy: Recreate`, PR #269) is separate. §5 has the
> sequence as it ran.

Production in the `stargate` namespace was, until this release, not described by
the Helm release that claims to own it. That is now closed for the pod templates
and open for the rest: see §4 for the objects the release owns but no longer
renders, and §6 for what is still decided by hand.

> **Status 2026-12-09 — re-measured against the live namespace.** Posture (c)
> (fix the chart for installs, never upgrade production) has been executed for
> the pod templates: the chart now renders the same images and, except for ten
> env entries on `api`, the same pod templates as live. That is the good news,
> and it is why the upgrade looks tempting.
>
> The bad news is what the 21 November edition of this document could not see.
> A plain `helm upgrade` today fails immediately on an ownership conflict; the
> obvious flag to get past it (`--take-ownership`) then walks into a PVC whose
> request would **shrink** 300Gi to 80Gi; and correcting that one value — which
> looks like the harmless fix — removes the last obstacle between the release and
> a **silent deletion of `Secret/stargate-secrets`**. The upgrade also rolls `api`
> and `scheduler` *before* it reports failure, so "the upgrade failed, therefore
> nothing changed" is not true either.
>
> That Secret deletion is not hypothetical. The live `stargate-secrets` was
> created **2026-07-17T23:05:03Z — 34 minutes after revision 7 was marked
> failed**, while every Deployment this release manages dates from May–June. The
> namespace has already been through the delete-and-restore cycle this document
> warns about at least once.
>
> **Recommendation: do not run an upgrade on Friday.** Do the two preparatory
> changes (PVC adoption in the chart; `helm.sh/resource-policy: keep` on the live
> Secret), land #250 (the image pins) so the chart matches production, land the
> monitoring-threshold correction, and give the upgrade its own day with a clean
> `--dry-run=server` first. Sequence in [§5](#5-the-friday-sequence).
> **Overtaken on 2026-12-10:** the preparatory writes were done and the upgrade
> ran, out of band (§5, `docs/operating/config-log.md`).

## 1. What an upgrade does, in the order helm does it

Helm 3.17 runs three passes, and the ordering is the entire story. Sources are
read from the tag of the installed binary (`v3.17.3+ge4da497`):

| Pass | Where | Behaviour |
|---|---|---|
| 1. Ownership | `pkg/action/upgrade.go` → `existingResourceConflict` | For each object in the new manifest but *not* in the old one, if it exists and lacks this release's ownership metadata, **abort before writing anything** |
| 2. Update | `pkg/kube/client.go` → `Client.Update`, `target.Visit` | Patch every object in kind order (`pkg/releaseutil/kind_sorter.go: InstallOrder`). A rejected patch is **collected and the pass continues**; the upgrade is reported failed at the end |
| 3. Delete | `pkg/kube/client.go`, `original.Difference(target)` | Delete objects in the old manifest and not the new one — **only if pass 2 collected zero errors**, and delete failures are logged, never fatal |

That gives four surprises, in this order:

| # | Object | Pass | Result |
|---|---|---|---|
| 1 | `ServiceMonitor/stargate-api`, `PrometheusRule/stargate-alerts` | ownership | upgrade aborts, nothing written |
| 2 | `PVC/stargate-postgres-pvc` | update | patch rejected (it asks for a **shrink**), **pass continues** |
| 3 | `Deployment/stargate-api`, `Deployment/stargate-scheduler` | update | patched and **rolled**, even though the upgrade is then reported failed |
| 4 | `Secret/stargate-secrets` | delete | deleted, **silently**, and only if passes 1–3 all succeed |

The consequences are counter-intuitive and worth stating plainly:

- The PVC rejection is **not** a brake on the Deployments. It is only a brake on
  the delete pass. `PersistentVolumeClaim` sorts before `Deployment` in
  `InstallOrder`, but a rejected PVC patch does not stop the visit.
- Therefore every failed upgrade attempt that got as far as patching — revisions
  2 and 4 (an invalid `api` env entry), 3, 5 and 6 (the PVC) — also patched
  whatever sorted after the failing object. A `failed` release status does not
  mean nothing was written. Revisions 1 and 7 failed with `context deadline
  exceeded`, which says nothing about what ran.
- Revisions 3, 5 and 6 are **not** evidence that a plain upgrade hits the PVC.
  All three say `failed to replace object`, which Helm 3.17 emits only from the
  `--force` branch of `updateResource` (`helper.Replace`, a full PUT); a patch
  failure reads `cannot patch "x" with kind Y`. All seven revisions store the
  same 20Gi PVC in their manifests, so a patch between any two of them is empty
  and is skipped — which is what revision 7 did. The PVC brake is therefore
  **new**, created on 2026-11-30 when the live claim grew to 300Gi, and it is a
  shrink rejection, not an immutable-field rejection (§1.2).
- The only thing that fires today, on a plain upgrade, is the ownership conflict
  (§1.1), and it writes nothing. The PVC stack comes *after* someone gets past it
  with `--take-ownership`. But that PVC brake is one value away from being
  removed (see §1.2), so it is not a control anyone should rely on.

### 1.1 The ownership conflict (fires first, writes nothing)

`ServiceMonitor/stargate-api` and `PrometheusRule/stargate-alerts` were created
by hand on 2026-11-24, after the metrics review found 356 metric lines with
nothing scraping them (the template's own comment dates the finding to the 23rd;
the objects themselves say 24 Nov 16:20Z). The chart was taught to render them
later. Neither carries `meta.helm.sh/release-name` or
`app.kubernetes.io/managed-by`.

They are in the new manifest and not in revision 7's, so `existingResourceConflict`
examines them first and refuses:

```
Unable to continue with update: ServiceMonitor "stargate-api" in namespace
"stargate" exists and cannot be imported into the current release: invalid
ownership metadata
```

This has never actually fired, because `monitoring.enabled` postdates the last
upgrade attempt — the error is new, not a regression.

The hand-made `ServiceMonitor` is byte-identical to the chart's (labels and spec),
so adopting it is a no-op. The `PrometheusRule` is not identical — see §3 — and
that is a live bug independent of the upgrade.

`--take-ownership` is the documented escape hatch, and on the adopting revision
it is weaker than the name suggests. `requireAdoption`
(`pkg/action/validate.go`) only checks that the object exists; `performUpgrade`
then appends those **same target objects** to the "current" list
(`upgrade.go:356–362`). The update diff is old-manifest → new-render, so
appending the new object as the old one makes the patch `{}`: Helm logs "no
changes" and writes nothing. On that run the two objects are neither patched nor
stamped with the release's ownership.

The adoption does land on the **next** upgrade, though — see "Adoption is
deferred, not skipped" below. It also silently skips the `PrometheusRule`
correction the upgrade was supposed to carry; that correction was made by hand
instead (§3).

**Confirmed on rev 8 (2026-12-10).** After a successful upgrade that used the
flag, both objects still carry no `meta.helm.sh/release-name`,
`meta.helm.sh/release-namespace` or `app.kubernetes.io/managed-by`:

```
oc -n stargate get servicemonitor stargate-api  -o jsonpath='{.metadata.annotations}'
oc -n stargate get prometheusrule  stargate-alerts -o jsonpath='{.metadata.annotations}'
# both: only kubectl.kubernetes.io/last-applied-configuration
```

The `PrometheusRule`'s `last-applied` blob is a stale record of the 24 November
`kubectl apply` and still shows the old `< 5` threshold; the live `.spec` is
`< 8`, corrected by hand on 10 December (see `docs/operating/config-log.md`). Do not read
that annotation as current state.

#### Adoption is deferred, not skipped (corrected 2026-12-10 21:13Z)

The rev-8 reading above was right about rev 8 and wrong as a general rule. The
adoption does happen, one revision later, and nothing about the flag changes
between them. The reason is ordering inside `performUpgrade`:

1. `upgrade.go:328` runs `target.Visit(setMetadataVisitor(release, namespace,
   true))` on the **new render**, before any diff. That is where the
   `meta.helm.sh/*` annotations and the `app.kubernetes.io/managed-by: Helm`
   label come from on everything the chart creates.
2. Rev 8: the objects were absent from the rev-7 manifest, so they went through
   the `--take-ownership` path, were appended to "current" **with the
   annotations already set on them**, and the patch was `{}`.
3. Rev 9 is the first upgrade where the objects sit in the previous manifest.
   `current` is built from the rev-8 manifest, which has no annotations, while
   `target` carries them, so the ordinary three-way patch adds exactly those two
   annotations and one label. Nothing else differs.

Observed on the live cluster after rev 11 (`21:13Z`), i.e. after the deferred
patch had been applied:

```
$ oc -n stargate get servicemonitor stargate-api \
    -o jsonpath='{.metadata.annotations}{"\n"}{.metadata.labels}{"\n"}'
{"kubectl.kubernetes.io/last-applied-configuration":"…","meta.helm.sh/release-name":"stargate","meta.helm.sh/release-namespace":"stargate"}
{"app":"stargate-api","app.kubernetes.io/managed-by":"Helm"}
```

`PrometheusRule/stargate-alerts` carries the identical trio. The live
`PrometheusRule` `.spec` is `< 8`, matching the chart, so the deferred patch
changed metadata only — it introduced no alert-threshold drift.

Two consequences, and one limit on the evidence:

- **`--take-ownership` is not required for these two objects any more.**
  `existingResourceConflict`/`requireAdoption` only examine objects that are
  *absent from the previous release manifest*; once owned, they are ordinary
  updated resources. Rev 10 and rev 11 would have succeeded without the flag.
  Keep passing it: it is the flag that would be needed the next time a pre-chart
  object enters the render, and it costs nothing when there is none.
- **The chart now owns their spec.** A hand edit to either object is reverted by
  the next upgrade. That is the normal chart contract, and it is a change from
  the "adopted for one run" state the rest of this section describes.
- **Limit:** no annotation capture exists between rev 8 and rev 11, so rev 9 is
  named as the stamping revision from `upgrade.go:328` plus the verified-clean
  rev-8 state, not from a direct observation on rev 9. Rev 11's own dry-run and
  pod-spec diff confirm it changed nothing here (the only pod-template delta
  between rev 10 and rev 11 is one env value).

The practical warning that used to close this section — "the next upgrade
without `--take-ownership` aborts on these two objects" — no longer applies to
them. It applies to any future object that predates the chart and enters the
render without ownership metadata.


### 1.2 The postgres PVC (a shrink, and a weak brake)

Both PVCs predate the chart, which renders them unconditionally from
`postgres.storage` and `scanHistory.storage`, with no `storageClassName` in
either manifest:

| PVC | Old manifest (rev 7) | New render (`values-infra01`) | Live | Patch Helm sends |
|---|---|---|---|---|
| `stargate-postgres-pvc` | 20Gi, RWO, no class | 80Gi, RWO, no class | 300Gi, RWO, `ocs-storagecluster-ceph-rbd` | `storage: 20Gi → 80Gi` |
| `stargate-scan-history-pvc` | 10Gi, RWX, no class | 10Gi, RWX, no class | 10Gi, RWX, `ocs-storagecluster-cephfs` | `{}` — "no changes", skipped |

What Helm sends is a three-way merge patch between the **old release manifest
and the new render** (`pkg/kube/client.go: createPatch` →
`strategicpatch.CreateThreeWayMergePatch(oldData, newData, currentData, …)`), not
between the render and live. A field absent from both manifests — here
`storageClassName` — never enters the patch, so the live StorageClass is not
changed and does not need to be. `stargate-scan-history-pvc` is byte-identical in
the two manifests, so its patch is `{}`, Helm logs "no changes", and the object
is not touched at all.

That leaves one field on one object: the postgres claim asks to go from 20Gi to
80Gi while the live claim is 300Gi. It was expanded on 2026-11-30 (see
`docs/operating/config-log.md`) because the 90-day window did not fit in 80Gi. A bound
claim may grow and may not shrink, so the patch is rejected as a decrease and
pass 2 collects it. **This brake did not exist at revision 7**: the claim was
still 80Gi then, so the same patch would have been accepted as a grow.

The consequence is the part that matters. `postgres.storage: 300Gi` in
`values-infra01.yaml` — which the file's own comment at line 43 already says is
the right number — makes this object a no-op and removes the brake entirely.
That is a one-line, obviously-correct-looking change, and it is the change that
arms the delete pass. So the `keep` annotation (§5 step 3) has to land **before**
anyone corrects that value, not in the same window.

**Done in that order, and the order is what saved the Secret.** The annotation
was applied at 14:52Z on 10 December; the value changed to `300Gi` in #268
(`631c81f`); the upgrade ran at 16:22:39Z. Because the PVC patch became a no-op,
pass 2 collected **zero** errors and the upgrade returned success — which means
the delete loop at `client.go:441` actually executed, rather than being skipped
by the early return. `Secret/stargate-secrets` is in that set, and it survived
only because of `keep` (`client.go:452–455`). Verified after: eleven keys,
annotation intact.

That is the real test of §1.4, not a rehearsal. It also means the protection is
now the annotation alone; if it is ever removed, `postgres.storage` must go back
below the bound claim or the chart must stop leaving the Secret out of the
render. `tests/test_helm_values_fidelity.py` states that precondition next to the
assertion.

Adopting the claims is still the right chart change, but for a different reason:
`postgres.existingClaim` / `scanHistory.existingClaim`, rendered only when unset,
keep production's 300Gi and its StorageClass out of the chart's control instead
of hardcoding infra01 into it. It is not a workaround for an unchangeable field.

### 1.3 The Deployments roll anyway

Because pass 2 continues past the PVC error, the `api` and `scheduler` pod
templates are patched before the upgrade reports failure. `api` has 63 env
entries in the render versus 53 live (all ten are no-ops, §2), so the patch is
non-empty and the Deployment rolls. `scheduler` differs by one entry.

This is not dangerous by itself — the rendered templates are otherwise identical
— but it means the existing failure mode is not the pause button people assume
it is. Any future chart change to those two templates will reach production on
the next failed attempt.

### 1.4 The Secret (the reason not to "just add `--take-ownership`")

`Secret/stargate-secrets` is in revision 7's stored manifest, rendered by the
chart back when `secrets.create` defaulted to true. It contains three keys with
empty values:

```
admin-api-key, litellm-api-key, postgres-password
```

The live object is hand-managed, has **eleven** keys, and carries no release
annotations at all:

```
aap-event0-pass, additional-api-keys, admin-api-key, geolux-api-key,
github-token, jira-token, litellm-api-key, llm-health-targets,
postgres-password, readonly-api-keys, sandbox-api-token
```

Since 2026-11 (`values-infra01.yaml: secrets.create: false`) the chart renders no
Secret by that name. It is therefore in the delete set of every upgrade, and pass
3 removes it. Two properties make this the worst of the four:

- **It cannot fail.** Pass 3 logs a failed delete and moves on
  (`c.Log("Failed to delete %q, err: %s", …); continue`). No error, no rollback.
- **It is not the outage, it is the time bomb.** Every pod already has those
  values in its environment; Kubernetes does not re-read `secretKeyRef` for a
  running pod. Postgres keeps serving, the API keeps answering. The damage
  appears at the *next* pod start — a reschedule, a node drain, a rolling update,
  a `postgres` restart — which then fails with `CreateContainerConfigError` on
  `api`, `scheduler`, `babylon-worker` and `postgres` alike.

And `api`/`scheduler` are rolling in the same upgrade (§1.3), so the window
between "Secret deleted" and "first new pod needs it" is measured in seconds.
Under the default `RollingUpdate` strategy the old pods keep serving while the
new ones are stuck, so it presents as a rollout that never finishes rather than
an immediate blackout — which is worse for diagnosis: the release says
`deployed`, the chart no longer renders the Secret, and re-running the upgrade
does not bring it back.

There is direct evidence that this has already happened once. The live Secret's
`metadata.creationTimestamp` is **2026-07-17T23:05:03Z**. Revision 7 was marked
failed at 2026-07-17T22:30:45Z, and `Secret/stargate-oauth-cookie` was created at
22:37:50Z the same evening. The five Deployments this release manages and both
PVCs all date from 2026-05-26 to 2026-06-12, so nothing else in this namespace
was being rebuilt that night: the sequence was `stargate-kubeconfigs` at 22:11Z
(before the attempts), the upgrade attempts at 22:29–22:30Z, the OAuth cookie at
22:37Z, and `stargate-secrets` not until 23:05Z. The release history cannot say
why, because Helm records what it deployed and not what it deleted; but two
Secrets created in the 35 minutes after the last attempt, on an evening when
nothing else in the namespace was created, is a delete-and-restore cycle and not
a coincidence.

The naive fix — set `secrets.create: true` and let the chart own the object — is
worse than it looks. The template renders four keys. Helm's three-way merge would
null out the seven keys the manifest no longer mentions, including the AAP token
and the read-only API keys, and would write empty strings into the three it does
render unless every value is supplied.

**The cheap fix is an annotation, not a chart change.** Helm's delete pass skips
any object carrying

```
helm.sh/resource-policy: keep
```

(`pkg/kube/resource_policy.go`: `ResourcePolicyAnno = "helm.sh/resource-policy"`,
`KeepPolicy = "keep"`; checked in `Client.Update` before calling
`deleteResource`). Annotating the live Secret once makes every future
upgrade — and `helm uninstall` — leave it alone, permanently and without the
chart rendering it. That is the one production-side action this document
recommends doing *before* any upgrade attempt.

## 2. What the chart now matches, measured

Rendered with `helm template stargate deploy/helm/stargate -f deploy/helm/stargate/values-infra01.yaml`
and compared per container against `oc get deploy -o json`.

**Two renders matter here, and they differ.** `main` still pins the 2026-12-08
builds; the images running in production are the 2026-12-09 21:21Z rollout.
PR #250 (`pr/release-2026-12-09-images`, unmerged) exists to close exactly that
gap. Measured from `main`, an upgrade would roll `api` **backwards** to the
previous api digest and swap both scanner images for older digests — which is the
single strongest argument for landing #250 before attempting anything:

> **Superseded 2026-12-10.** `main` now pins build 369 of `2cdab42`
> (`sha256:e0125394…`), which is what is running. The table below is kept as the
> measurement that motivated the pin, not as current state. `scheduler`'s
> template has also gained the 4Gi limit (#266); the "one env entry differs" line
> is no longer the whole diff.

| Deployment | Image on `main` | With #250 = live | Pod template |
|---|---|---|---|
| `stargate-api` | `stargate-api@sha256:37ce1ea1…` (previous build) | `…@sha256:416f8fc0…` | 63 env vs 53 live; nothing else differs |
| `stargate-scheduler` | `stargate-scanner@sha256:14fea1f0…` | `…@sha256:653123da…` | one env entry differs |
| `stargate-babylon-worker` | `stargate-scanner@sha256:945cc2f3…` | `…@sha256:653123da…` | identical |
| `stargate-frontend` | `stargate-frontend@sha256:1eb63657…` | same | identical |
| `stargate-postgres` | `postgres:15` | same | identical |

Replicas, `imagePullPolicy`, `command`, `args` and resource requests/limits are
identical on all five. There are no checksum annotations on any pod template, so
a change to a ConfigMap or Secret does not roll anything by itself.

**The ten `api` additions are all no-ops.** Each equals the default the code
already applies when the variable is unset:

| Env | Value | Code default |
|---|---|---|
| `STARGATE_GATE_DIAGNOSIS_CLAIMS` … `_SLACK_DELIVERY`, `_TREND_DETECTION` (6) | `false` | falsy (`engine/functional_alignment.py:31`) |
| `STARGATE_JIRA_PROJECT` | `""` | `""` (`functional_alignment.py:511`) |
| `STARGATE_JIRA_ISSUE_TYPE` | `Task` | `Task` (`functional_alignment.py:514`) |
| `STARGATE_SCAN_SNAPSHOT_RETENTION_DAYS` | `7` | `7` (`api/app.py:1485`) |
| `STARGATE_SCAN_SNAPSHOT_CLEANUP_BATCH` | `1000` | `1000` (`api/app.py:1486`) |

The only *semantic* difference in the whole render is three secret references
gaining `optional: true` — `STARGATE_GITHUB_TOKEN` and `STARGATE_JIRA_TOKEN` on
`api`, `STARGATE_SANDBOX_API_TOKEN` on `scheduler`. All three keys exist, so this
changes the failure mode (a missing key no longer blocks the pod) and nothing
else.

### What the 21 November edition got wrong

Four claims in the previous version of this document are no longer true, and one
of them was described as "the single most dangerous line in the diff":

| 21 Nov claim | Measured 2026-12-09 |
|---|---|
| `STARGATE_DRY_RUN` is dropped, silently enabling execution | rendered with `value: "true"`, identical to live |
| images in stored values are `:latest` | stored values are `:latest`, but the render pins all four digests — they match the running pods once #250 is applied |
| `ServiceAccount/stargate-frontend` is rendered twice, with an oauth annotation pointing at a non-existent Route | rendered once, no annotation (revision 7's stored manifest does contain the duplicate — the chart has since been fixed) |
| `stargate-postgres-pvc`: chart asks 40Gi, live 80Gi | chart asks 80Gi, live **300Gi** — the patch is a rejected **shrink**, not a StorageClass change; `stargate-scan-history-pvc` is not patched at all |

The structural blocker the document named — `api.env` being a literal map with
no way to express `valueFrom` — is also fixed: `api.extraEnv` exists and the
live secret references are rendered from it.

The document was also wrong about ordering, in the reassuring direction: it
presented the upgrade as "the failure aborts everything". It does abort the
deletes, and it does not abort the Deployments.

## 3. What the upgrade did

Measured on rev 8 (2026-12-10). The pre-release prediction in the 9 December
edition of this section said `postgres`, `frontend` and `babylon-worker` would
not roll "because their pod templates are identical". That held for `frontend`
and failed for the other two: #266 had added memory limits, and a limit is part
of the pod template, so `postgres` rolled; `babylon-worker` rolled on an env
reordering alone. `postgres` then deadlocked (§5.1).

| Object | Predicted | Actual |
|---|---|---|
| `Deployment/stargate-api` (2) | rolls: 10 env entries | rolled, 2 pods on `sha256:e0125394…`, 0 restarts |
| `Deployment/stargate-scheduler` (1) | rolls: 1 env entry, 1 optional ref | rolled; 4Gi limit, 0 restarts, scanning all 8 clusters |
| `Deployment/stargate-postgres` (1) | **no roll** | rolled; deadlocked on `Multi-Attach`, old pod deleted by hand |
| `Deployment/stargate-babylon-worker` (1) | no roll | **rolled**, and the template diff was only the *order* of four env entries |
| `Deployment/stargate-frontend` (1) | no roll | did not roll; no new ReplicaSet |
| `PrometheusRule/stargate-alerts` | corrected to `< 8` | render is `< 8`; live is `< 8` from the 10 December hand correction; object **not** adopted (§1.1), so the upgrade neither patched nor stamped it |
| `ServiceMonitor/stargate-api` | adopted, no change | no change, not adopted (§1.1) |
| `Secret/stargate-secrets` | **deleted** unless annotated `keep` | annotated; delete pass ran; 11 keys intact |

The `babylon-worker` restart is worth its own line, because no value changed.
The two ReplicaSet templates differ only in where `STARGATE_API_URL`,
`STARGATE_ADMIN_API_KEY`, `STARGATE_DATABASE_URL` and `STARGATE_CLUSTERS` sit in
the list — the chart's render order against the order an earlier `oc set env` had
left in the live object. Kubernetes hashes the whole pod template, so a
semantically null reordering restarts the pod. The earlier "identical templates"
measurement compared env as a map, which is the right way to ask "did the
behaviour change" and the wrong way to ask "will the pod restart". Both questions
matter: the first decides whether it is safe, the second decides whether there is
an outage.

The two things worth carrying forward from the list the prediction got right:

- **`api` rolled even on a failure.** The image was correct here because #268
  pinned build 369 first; had the chart still pinned build 368, the same patch
  would have rolled two pods onto the previous code with no error to notice.
- **The `PrometheusRule` diff is invisible.** Because the object is adopted, not
  owned, a render that says `< 8` is not evidence the live rule says `< 8`. It
  happened to be right, from the hand correction. Read the live `.spec`, not the
  render, and not the stale `last-applied-configuration`.

## 4. Objects the release owns but no longer describes

These carry `meta.helm.sh/release-name: stargate` and are in neither revision 6's
nor revision 7's manifest. Helm will therefore neither update nor delete them;
they will outlive the upgrade as orphans.

| Object | State | Note |
|---|---|---|
| `Deployment/stargate-beat` | 0/0, celery beat | created with `kubectl apply`, adopted into the release, then scaled to zero. Dead. Its image is now the api digest; its last-applied config still says `:latest`. |
| `Deployment/stargate-worker` | 0/0, celery worker | same, and also mounts `stargate-kubeconfigs`. Dead. |
| `NetworkPolicy/allow-from-deepfield` | **live and effective** | empty `podSelector`, so it admits the whole `deepfield` namespace to every pod in `stargate`, on every port. NetworkPolicies are additive, so this widens `stargate-postgres-ingress` too: `deepfield` can still reach Postgres on 5432. `deepfield` was removed from the ecosystem in the README. |
| `NetworkPolicy/allow-from-launchpad` | live and effective | same shape, for `partner-ai-launchpad`; presumably intentional. |
| `NetworkPolicy/allow-geolux-to-postgres` | live and effective | **required functionality, not in the chart.** GeoLux reads the StarGate database. A greenfield install of this chart does not create this policy, so GeoLux is blocked on any fresh install and nothing in the chart says so. |

Not ours, and the chart is right not to touch them: `stargate-demo` (Deployment,
Service, Route, Secret — a separate app in the same namespace, 20 days old),
`NetworkPolicy/allow-from-platform-dashboard`, `NetworkPolicy/allow-from-router`
(both hand-created, no release annotation).

Rev 8 confirmed all of it: `stargate-beat` and `stargate-worker` are still at 0
replicas on the old api digest, and neither is in the render, so the upgrade did
not touch them. They remain the easiest deletion in the namespace — nothing in
the chart or the code path needs either.

## 5. The Friday sequence

**Executed on 2026-12-10.** This section is kept in the tense it was written in —
as the sequence someone would follow — and the actual run is recorded at the end,
including the two places it departed from the plan. Steps 1–2 are read-only.
Steps 3 and 5 were the production-side writes, approved and done ahead of the
upgrade; step 7 is what ran.

1. **Back up the Secret before anything else.** It is the only object here whose
   loss cannot be reconstructed from the chart.

   ```bash
   oc get secret stargate-secrets -n stargate -o yaml \
     > ~/stargate-secrets-$(date +%F).yaml   # contains credentials; keep it out of the repo
   ```

2. **Re-check the four landmines**, because the chart moves:

   ```bash
   helm template stargate deploy/helm/stargate -f deploy/helm/stargate/values-infra01.yaml > /tmp/render.yaml
   helm --namespace stargate get manifest stargate > /tmp/rev7.yaml
   # present in rev7, absent from render  -> helm deletes it
   # present in render, absent from rev7  -> helm creates or adopts it
   ```

   Today that is `Secret/stargate-secrets` (delete) and
   `ServiceMonitor/stargate-api`, `PrometheusRule/stargate-alerts` (adopt).

3. **Make the Secret un-deletable, first.** Before any upgrade is attempted:

   ```bash
   oc annotate secret stargate-secrets -n stargate helm.sh/resource-policy=keep --overwrite
   ```

   This is metadata only, changes no key, and takes effect for every future
   upgrade and uninstall. It is also the step that makes the rest safe to
   rehearse, so it should not wait for the upgrade decision.

4. **Adopt the PVCs rather than resize them.** Add `postgres.existingClaim` and
   `scanHistory.existingClaim` to the templates, default them empty (so
   greenfield installs still get PVCs), and set both to the live claim names in
   `values-infra01.yaml`. Do this for control, not because the PVC cannot be
   fixed: `postgres.storage: 300Gi` alone *would* work (the patch is a size
   change, and `storageClassName` is in neither manifest), and that is exactly
   why it must not be done before step 3.

5. **Correct the live `PrometheusRule` in the meantime**, since it is a real
   silent alert and a one-line change that needs no upgrade — but it *is* a
   production write, so it belongs in the same approval window as step 3.
   Confirm the live state first, then let either the reviewed `oc apply` or the
   upgrade (step 6, where the diff makes it explicit) carry the corrected
   expression:

   ```bash
   oc get prometheusrule stargate-alerts -n stargate \
     -o jsonpath='{range .spec.groups[*].rules[*]}{.alert}{.record}{"\t"}{.expr}{"\n"}{end}'
   ```

   Expect `StarGateClusterMissing   count(count by (cluster) (stargate_cluster_health)) < 8`.
   The `< 5` this step originally expected was drift: the chart renders the
   threshold from `scanner.clusters`, which is eight, so the stale value could
   have hidden three missing clusters. The live rule was corrected to `< 8` on
   10 December under the same approval, ahead of the upgrade; the upgrade should
   produce the same expression, and a diff here means the values file and the
   live object have diverged again. Recorded in
   [the config log](config-log.md#2026-12-10-1450--annotate-the-secret-then-correct-the-missing-cluster-threshold).

6. **Only then, dry-run server-side.** Two prerequisites, not one: the PVCs are
   adopted in the chart (step 4) *and* the ownership conflict of §1.1 is
   resolved by `--take-ownership`. `--take-ownership` is available on the
   installed helm (v3.17.3):

   ```bash
   helm upgrade stargate deploy/helm/stargate -n stargate \
     -f deploy/helm/stargate/values-infra01.yaml \
     --take-ownership --dry-run=server
   ```

   **Do not add `--reuse-values`.** Revision 7's stored values still contain
   `oauth.cookieSecret`, and `values-infra01.yaml` sets
   `oauth.cookieSecretExisting: true`. The chart refuses to render when both are
   set (`oauth.yaml`: *"oauth.cookieSecret and oauth.cookieSecretExisting are
   both set. Pick one"*), so `--reuse-values` fails the release at template time.
   The stored values also pin `:latest`, which is the drift #250 closes.

   The success condition is a diff containing only the `api`/`scheduler` env
   additions and the `PrometheusRule` expression: no ownership-conflict abort, no
   Secret delete, no PVC patch, no restart of `postgres`, no image change.

7. **The upgrade itself is a separate decision**, on a day with a quiet window,
   after #250 has landed. Nothing degrades by waiting: the drift is stable, and
   the chart is already faithful enough that the eventual diff is eleven env
   lines and an alert threshold.

### 5.1 What actually ran, and where it departed

| Step | Plan | What happened |
|---|---|---|
| 1 | back up the Secret | `~/stargate-secrets-2026-12-10.yaml`, mode 600, 11 keys, taken before the upgrade |
| 2 | re-check the landmines | render 23 objects; `Secret/stargate-secrets` absent from the render, both PVCs at their bound sizes, `StarGateClusterMissing` `< 8` |
| 3 | annotate the Secret | `helm.sh/resource-policy: keep` at 14:52Z, before anything else changed |
| 4 | adopt the PVCs in the chart | **not done.** `postgres.storage: 300Gi` was used instead, which the plan itself allows *after* step 3 |
| 5 | correct the live `PrometheusRule` | done by hand the same day, `< 5` → `< 8` |
| 6 | `--dry-run=server` | exit 0, twice; api env 10 added, 0 removed, 0 changed |
| 7 | upgrade | `helm upgrade … --take-ownership`, 16:22:39Z, revision 8, `deployed` |

**Departure 1 — step 4 skipped.** The plan preferred adopting the claims through
`postgres.existingClaim` / `scanHistory.existingClaim` so production's size and
StorageClass stay out of the chart. It was not done, and the value was matched to
the bound claim instead. The plan permits that ordering explicitly ("`300Gi`
alone *would* work … and that is exactly why it must not be done before step 3"),
and step 3 was done. The consequence is the one recorded in §1.2: the brake is
released and the annotation is now the only protection. Adoption is still the
better end state, because it removes that coupling rather than documenting it.

**Departure 2 — `postgres` rolled, and deadlocked.** The plan's success condition
said "no restart of `postgres`". It restarted, and not cleanly:

```
Multi-Attach error for volume "pvc-a99f0791-5118-42f2-970e-d2a01912cf64"
Volume is already used by pod(s) stargate-postgres-789985659d-s749s
```

The pod template changed (the 4Gi memory limit from #266), and the Deployment
had no `strategy`, so it rolled with `RollingUpdate`: new pod first, `RWO` claim
still attached to the old pod, and the old pod removed only once the new one was
`Ready`. Each side waited for the other. The old pod was deleted by hand
(`--grace-period=60`) to free the volume, and the new pod reached `1/1 Running`
in about 30 seconds; database integrity was then checked directly (8,488,183
evaluations, 1,178,609 runs, 110 GB, newest row 16:29:09Z). `strategy: Recreate`
is the structural fix (PR #269); the scheduler keeps `RollingUpdate` because its
claim is `ReadWriteMany`.

The success condition was wrong for a reason worth naming: §2 measured the pod
templates on 9 December, when the limits really were identical, and #266 landed
the day after. A release-time diff has to compare the render against live at
release time; reusing a day-old comparison is how "identical" survived a change
that altered two pod templates.

## 6. Open decisions

- ~~**Whether to upgrade production at all.**~~ **Answered on 2026-12-10:** yes,
  under the out-of-band instruction, after the two preparatory writes. Posture
  (a) is now the position, with the caveats above: the release owns the pod
  templates and the monitoring objects, it does not own the Secret by
  annotation alone, and `--take-ownership` is needed each time.
- **Whether `stargate-secrets` should be a release object at all.** With
  `helm.sh/resource-policy: keep` on the live object, the release can keep
  "owning" a Secret it never renders and the delete pass is inert. That is the
  least invasive end state; the alternative is a one-time manifest cleanup.
- **Whether the orphaned NetworkPolicies should be re-adopted or deleted.**
  `allow-geolux-to-postgres` is load-bearing and missing from the chart;
  `allow-from-deepfield` is a stale grant to a namespace that left the ecosystem.
- **Whether `beat`/`worker` should be deleted.** They are 0-replica,
  celery-era objects that no code path needs and the chart no longer describes.

## Appendix — how this was measured

Read-only against the cluster throughout; no `helm upgrade`, no `oc apply`, no
`--dry-run=server` against the live namespace.

```bash
helm -n stargate history stargate                     # revision 7 failed, 2026-07-17
helm -n stargate get manifest stargate    > /tmp/rev7.yaml
helm template stargate deploy/helm/stargate -f deploy/helm/stargate/values-infra01.yaml > /tmp/render.yaml
oc get deploy -n stargate -o json         > /tmp/live.json
oc get pvc,secret,servicemonitor,prometheusrule,networkpolicy -n stargate -o json
```

The per-Deployment comparison is a structural diff of `image`, `env` (by name,
comparing the whole entry including `valueFrom`), `command`, `args`,
`imagePullPolicy`, `resources` and `replicas`, container by container. The
manifest comparison is a set difference of `(kind, name)` between
`/tmp/rev7.yaml` and `/tmp/render.yaml`.

The pass ordering in §1 is not inferred from those diffs; it is read from the
helm source at the tag matching the installed binary
(`https://github.com/helm/helm/tree/v3.17.3`), files named per pass above. The
cluster is OpenShift 4.18.16 / Kubernetes v1.31.8; nothing in those three
functions is version-specific beyond helm 3.

§2's image column comes from rendering the chart twice — once from `main`, once
from `pr/release-2026-12-09-images` (#250) — and diffing both against
`oc get deploy -o json`. The env comparisons are identical in both renders.

The `stargate-secrets` creation timestamp is `metadata.creationTimestamp` from
`oc get secret stargate-secrets -n stargate -o json`; the revision timestamps are
`helm -n stargate history stargate -o json`; the `oauth.cookieSecret` trap in
step 6 is `helm -n stargate get values stargate --revision 7 -o json`, where
`oauth.cookieSecret` is set and every image is `:latest`.
