# Installing StarGate

StarGate ships as one Helm chart: `deploy/helm/stargate`. This is the install
path for a deployment that is not RHDP infra01 — an OSS consumer, a lab of your
own, or a second instance. infra01 installs from this same chart but keeps its
credentials hand-managed; see [Helm Values Classification](helm-values-classification.md)
for the difference and [Helm Reconciliation](helm-reconciliation.md) for why.

**The chart is OpenShift-only.** It renders `route.openshift.io/v1` Routes
unconditionally, and the oauth-proxy mode expects OpenShift's OAuth server.
Vanilla Kubernetes is not supported.

## What it creates

| Object | Purpose |
|--------|---------|
| `stargate-api` Deployment | FastAPI: scans' results, rubric evaluation, LLM calls, MCP server |
| `stargate-scheduler` Deployment | `cli.scheduler`: sweeps the fleet on tiered intervals |
| `stargate-babylon-worker` Deployment | control-plane collector (RHDP only; harmless elsewhere) |
| `stargate-frontend` Deployment | the dashboard (nginx, or oauth-proxy in front of it) |
| `stargate-postgres` Deployment + 10Gi PVC | the only persistent state |
| `stargate-secrets` Secret | three required keys, rendered only when `secrets.create` |
| `stargate-kubeconfigs` Secret | cluster credentials, rendered or referenced |
| `stargate-oauth-cookie` Secret | cookie signing key, only when `oauth.enabled` |
| Routes, Services, ServiceAccounts, a Role, NetworkPolicy | wiring |

Database schema: the API creates or migrates it at startup (`init_db()`), so
there is no separate migration Job. A fresh database gets the schema created
from empty; a database with a recorded Alembic revision is upgraded.

## Prerequisites

- OpenShift 4.12 or newer, with cluster-admin on the target namespace
- `helm` 3.12 or newer
- A default StorageClass (two PVCs are created: Postgres 10Gi, scan history 5Gi)
- Egress from the cluster to every cluster you want scanned, plus your LLM
  endpoint
- Images the cluster can pull (below)

## Step 1 — Put the images somewhere

Four images are deployed. Three are published to GHCR on every push to `main`;
`postgres` is stock. The base values still name local images, so whichever route
you take — published or your own build — you set three of the four values.

| Value | Containerfile | What it is |
|-------|---------------|------------|
| `api.image` | `Containerfile` | Python API (also carries the built frontend) |
| `scanner.image` | `Containerfile.scanner` | the scan worker; needs `oc` in the image |
| `frontend.image` | `Containerfile.frontend` | nginx serving the built dashboard |
| `postgres.image` | — | stock `postgres:15` |

`babylonWorker.image` defaults to `scanner.image`; leave it.

### Images that are already published

Three of the four are built and pushed to GHCR on every push to `main`
(`.github/workflows/publish-images.yml`):

| Image | Tags |
|-------|------|
| `ghcr.io/rhpds/stargate-oss-api` | `latest`, `main`, `sha-<commit>` |
| `ghcr.io/rhpds/stargate-oss-scanner` | `latest`, `main`, `sha-<commit>` |
| `ghcr.io/rhpds/stargate-oss-frontend` | `latest`, `main`, `sha-<commit>` |

A released tag `vX.Y.Z` also publishes `X.Y.Z` and `X.Y`. The packages are
published from this public repository. Start here, and pin the commit rather
than the branch — `sha-<commit>` is immutable, `main` is not:

```bash
helm install stargate deploy/helm/stargate \
  --set api.image=ghcr.io/rhpds/stargate-oss-api:sha-<commit> \
  --set scanner.image=ghcr.io/rhpds/stargate-oss-scanner:sha-<commit> \
  --set frontend.image=ghcr.io/rhpds/stargate-oss-frontend:sha-<commit> \
  ...
```

`postgres.image` stays `postgres:15`. There is no published postgres image and
no reason for one.

### Or build them yourself

The base values name them `stargate-api:latest`, `stargate-scanner:latest`,
`stargate-frontend:latest` — no registry, so on OpenShift they resolve against
the namespace's ImageStreams. That works only if you built and tagged them in
this namespace. Anywhere else, set the four values to your registry:

```bash
podman build -t $REGISTRY/stargate-api:$TAG      -f Containerfile .
podman build -t $REGISTRY/stargate-scanner:$TAG  -f Containerfile.scanner .
podman build -t $REGISTRY/stargate-frontend:$TAG -f Containerfile.frontend .
podman push $REGISTRY/stargate-api:$TAG
podman push $REGISTRY/stargate-scanner:$TAG
podman push $REGISTRY/stargate-frontend:$TAG
```

Pin a digest or an immutable tag. `imagePullPolicy: Always` is set on all four,
so `:latest` means "whatever is there when the pod next restarts".

If your registry needs authentication, set `imagePullSecrets` once. It is
applied to every workload in the chart, including postgres — which has no
ServiceAccount to link against:

```bash
helm install stargate deploy/helm/stargate \
  --set 'imagePullSecrets[0].name=<pull-secret>' ...
```

Linking the secret to the app ServiceAccounts also works and is not needed if
you use the field:

```bash
for sa in stargate-api stargate-scanner stargate-frontend; do
  oc secrets link $sa <pull-secret> --for=pull -n <namespace>
done
# and stargate-oauth, if oauth.enabled is true
oc secrets link stargate-oauth <pull-secret> --for=pull -n <namespace>
```

With `oauth.enabled`, the oauth-proxy image comes from `registry.redhat.io`,
which a stock OpenShift cluster's global pull secret already covers. If yours
does not, set `oauth.image` to a mirror.

## Step 2 — Cluster credentials

This is the one thing an install cannot start without, and the chart refuses to
render until it is supplied. Three workloads mount the credentials Secret
non-optionally; a missing Secret means every pod sits in `ContainerCreating`.
Worse, a scanner that starts with no credentials runs happily and scans
nothing, which reads exactly like a quiet fleet.

There are two paths. Pick one.

### Path A — hand-managed Secret (recommended)

Keeps credentials out of the values file and out of Helm's stored release, and
keeps an upgrade from rewriting them.

```bash
oc create secret generic stargate-kubeconfigs -n <namespace> \
  --from-file=kubeconfig-cluster1=/path/to/cluster1.kubeconfig \
  --from-file=kubeconfig-cluster2=/path/to/cluster2.kubeconfig \
  --from-file=kubeconfig-executor=/path/to/executor.kubeconfig   # only for remediation
```

Then name it, and tell the chart which clusters to scan — it cannot read a
Secret it did not render:

```bash
--set secrets.kubeconfigs.existingSecret=stargate-kubeconfigs \
--set-string 'scanner.clusters=cluster1\,cluster2'
```

The `\,` matters: `--set` splits on commas, so an unescaped list becomes
several values and Helm mangles them.

### Path B — the chart renders the Secret

Easier for a first install. Keys are the fleet, so the cluster list is written
once:

```bash
--set-file secrets.kubeconfigs.clusters.cluster1=/path/to/cluster1.kubeconfig \
--set-file secrets.kubeconfigs.clusters.cluster2=/path/to/cluster2.kubeconfig
```

Each file becomes a `kubeconfig-<key>` entry, and the scanner fleet becomes
`cluster1,cluster2` automatically. `--set-file` keeps the contents out of the
values file, though they do land in the stored Helm release — that is why Path A
is the recommendation for anything long-lived.

The kubeconfig's user needs `get`/`list` on namespaces, pods, services,
endpoints, deployments, events and PVCs, plus the OpenShift types
`routes.route.openshift.io`, `datavolumes.cdi.kubevirt.io`,
`virtualmachines.kubevirt.io` and `virtualmachineinstances.kubevirt.io`. Grant
only the checks you want: a missing permission fails that check, it does not
stop the scan. Read-only is enough; StarGate never writes to a lab cluster
except through the separate executor credential when remediation is enabled.

Cluster names become Secret keys, so they have to survive a `--set-file` key
path: avoid dots and commas.

## Step 3 — The three required keys

`stargate-secrets` carries three keys that every workload reads without
`optional: true`. The chart validates them at render time rather than letting
Kubernetes refuse to start the pods:

| Value | Key | Notes |
|-------|-----|-------|
| `postgres.password` | `postgres-password` | also the DB password inside the cluster; changing it later requires a password change in Postgres too |
| `secrets.adminApiKey` | `admin-api-key` | `X-API-Key` for every admin endpoint. Make it random |
| `secrets.litellmApiKey` | `litellm-api-key` | your LLM gateway key |

`litellm-api-key` is required to start the API even if the LLM endpoint is
unreachable; classification degrades to "unavailable" at call time, it does not
crash. Set `api.env.STARGATE_LITELLM_URL` to your gateway.

Optional, RHDP only: `secrets.sandboxApiToken` (lab-name resolution). Leave it
empty elsewhere — the scheduler skips lab-name resolution rather than failing.

To manage this Secret yourself instead, set `secrets.create: false` and create
`stargate-secrets` with at least those three keys.

## Step 4 — Routes

Both Routes are required and have no default; the chart fails with a named
message rather than rendering an empty host:

```bash
--set routes.frontend=stargate.apps.example.com \
--set routes.api=stargate-api.apps.example.com
```

## Step 5 — OAuth (optional, recommended)

With `oauth.enabled: true`, both proxies sit in front of the app and require an
OpenShift login. They read the cookie signing key from a file, so an enabled
proxy with no key is also a render error:

```bash
--set oauth.enabled=true \
--set oauth.cookieSecret=$(openssl rand -hex 16)
```

Passing it on the command line puts it in your shell history and in the Helm
release. To create it yourself instead:

```bash
oc create secret generic stargate-oauth-cookie -n <namespace> \
  --from-literal=cookie-secret=$(openssl rand -hex 16)
--set oauth.enabled=true --set oauth.cookieSecretExisting=true
```

A 16-byte value is the minimum; 24 and 32 are also valid lengths.

## Step 6 — Install

```bash
helm install stargate deploy/helm/stargate -n <namespace> --create-namespace \
  --set routes.frontend=stargate.apps.example.com \
  --set routes.api=stargate-api.apps.example.com \
  --set postgres.password=$(openssl rand -hex 16) \
  --set secrets.adminApiKey=$(openssl rand -hex 24) \
  --set secrets.litellmApiKey=$LITELLM_KEY \
  --set api.env.STARGATE_LITELLM_URL=https://litellm.example.com \
  --set api.image=$REGISTRY/stargate-api:$TAG \
  --set scanner.image=$REGISTRY/stargate-scanner:$TAG \
  --set frontend.image=$REGISTRY/stargate-frontend:$TAG \
  --set oauth.enabled=true \
  --set oauth.cookieSecret=$(openssl rand -hex 16) \
  --set-file secrets.kubeconfigs.clusters.cluster1=/path/to/cluster1.kubeconfig
```

Render first if you want to read the result — `helm template` runs every check
above and prints nothing if one fails:

```bash
helm template stargate deploy/helm/stargate -f <your-values.yaml>
```

## Verify

```bash
oc get pods -n <namespace>          # 5 pods Running, postgres 1/1
oc get route -n <namespace>         # stargate + stargate-api with hosts
curl -s https://stargate-api.apps.example.com/health
```

`/health` is unauthenticated and reports each component:

```json
{"status": "ok", "service": "stargate", "components": {"api": "ok", "database": "ok", "scanners": "unknown"}}
```

`scanners` is `unknown` until the first scan completes, then `ok` for ten
minutes after each scan. `executor_kubeconfig` is `not_configured` until you
supply the executor kubeconfig — that is expected on a dry-run install.

Then confirm the scan side. The scheduler logs the fleet it was given:

```bash
oc logs deploy/stargate-scheduler -n <namespace> | head -20
```

After the first tier-1 pass (5 minutes by default) `/health` flips `scanners`
to `ok`, and the dashboard's cluster list fills in.

## What the chart does not do

Named so the gap is not discovered at 2 a.m.:

- **No images, no ImageStreams.** You build and publish them.
- **No namespaces** other than what `--create-namespace` makes.
- **No `imagePullSecrets` you did not supply.** `imagePullSecrets` defaults to
  empty and the chart never invents a secret name.
- **No automated backups.** `scripts/db-backup.sh` and `db-restore.sh` exist for
  infra01 and are not part of the chart. The PVC is the only copy of the data.
- **No `stargate-aap-controllers` Secret.** The API mounts it `optional: true`,
  for the RHDP AAP collectors. Absent, those checks simply do not run.
- **No credential rotation.** Rotate the kubeconfigs and the cookie key
  yourself; the chart never rewrites a Secret it did not render.
- **No RHDP collectors or endpoints in the base values.**
  `scanner.sandboxApiUrl` ships empty, so lab-name resolution is skipped and the
  sandbox checks report nothing instead of timing out against a service that
  does not exist. `scanner.labagatorUrl` and `scanner.demolitionUrl` ship empty
  for the same reason. infra01 sets the sandbox URL in `values-infra01.yaml`.
- **No remediation credential.** `secrets.kubeconfigs.executor` and
  `kubeconfig-executor` are for a cluster StarGate is allowed to change. Leave
  them out and every remediation recommendation stays a recommendation.

## Upgrade

`helm upgrade` re-renders the workloads. It does **not** touch
`stargate-secrets`, `stargate-kubeconfigs` or `stargate-oauth-cookie` when they
are hand-managed (`secrets.create: false`, an `existingSecret`, or
`cookieSecretExisting: true`) — that is the point of those flags: an upgrade
must not rotate sessions or rewrite credentials.

Postgres data persists across upgrades. Schema changes apply at API startup, so
watch the new pod's logs if a release changes the schema.

## Uninstall

```bash
helm uninstall stargate -n <namespace>
```

PVCs are not annotated with `helm.sh/resource-policy: keep`, so they are deleted
with the release. Back the database up first if you want the scans back.
