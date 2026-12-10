# StarGate Operations Runbook

## URLs

Production runs on `infra01`; the routes are set at deploy time
(`--set routes.api=... --set routes.frontend=...`).

| Service    | URL |
|------------|-----|
| API        | `https://stargate-api.apps.ocpv-infra01.dal12.infra.demo.redhat.com` |
| Health     | `https://stargate-api.apps.ocpv-infra01.dal12.infra.demo.redhat.com/health` |
| Metrics    | `https://stargate-api.apps.ocpv-infra01.dal12.infra.demo.redhat.com/metrics` |
| API Docs   | `https://stargate-api.apps.ocpv-infra01.dal12.infra.demo.redhat.com/docs` |
| ReDoc      | `https://stargate-api.apps.ocpv-infra01.dal12.infra.demo.redhat.com/redoc` |
| Dashboard  | set by `routes.frontend` (demo: `https://stargate-demo-stargate.apps.ocpv-infra01.dal12.infra.demo.redhat.com/`) |
| Console    | `https://console-openshift-console.apps.ocpv-infra01.dal12.infra.demo.redhat.com` |

---

## Admin API Authentication

Admin endpoints use a two-tier auth model:

- **Read-only GET endpoints** (metrics, status, audit trail): Accept same-origin
  browser requests (via `Sec-Fetch-Site: same-origin`) or API key or proxy auth.
  The dashboard works without an API key for viewing data.
- **Mutating endpoints** (execute, approve, start/stop, config changes): Require
  either an `X-API-Key` header or proxy auth (`x-forwarded-user` when
  `STARGATE_TRUST_PROXY_AUTH=true`).

The API key is stored in the `stargate-secrets` OpenShift secret as `admin-api-key`.

Usage:

```bash
curl -H "X-API-Key: <your-admin-key>" \
  -X POST https://stargate-api.apps.ocpv-infra01.dal12.infra.demo.redhat.com/admin/dry-run
```

---

## Deployment

### Prerequisites

- `oc` CLI logged into cluster-infra-1
- Kubeconfig files in `secrets/` with valid service account tokens
- LiteLLM API key (for LLM features)
- `podman` for image builds

### Full Deployment to infra01

```bash
# Dry run first to verify
./scripts/deploy-infra01.sh --dry-run

# Build images and deploy
./scripts/deploy-infra01.sh --build

# Read-only: does every cluster the scheduler is told to scan have a
# credential, locally or in the live secret?
./scripts/deploy-infra01.sh --verify-kubeconfigs
```

The script performs these steps:

1. Verifies cluster connection to infra01
2. Creates the `stargate` namespace
3. Checks that every cluster in `scanner.clusters` has a credential — a
   local `secrets/kubeconfig-<cluster>` or that key already in
   `stargate-kubeconfigs` — then **merges** the `secrets/kubeconfig-*` files
   into the secret. It never deletes and recreates it: a key it does not
   mention is left alone. A cluster with neither is a hard failure, because
   the scanner skips a cluster it cannot read without failing, and that
   cluster's namespaces then leave the sweep silently. `--verify-kubeconfigs`
   reports the same thing without writing.
4. Creates the `stargate-secrets` secret (PostgreSQL password, LiteLLM key, admin API key)
5. Sets up OAuth
6. Builds and pushes three container images to the internal registry (if `--build`)
7. Deploys via Helm chart (`deploy/helm/stargate/`)

### Build Images Only

```bash
# API server
make podman-build

# Scanner (includes oc binary)
make podman-build-scanner

# Frontend
make podman-build-frontend

# All scanner + frontend
make podman-build-all
```

### Local Development

```bash
# Start PostgreSQL
podman-compose -f podman-compose.yml up -d postgres

# Run API server with hot reload
make api-dev

# Run frontend dev server (separate terminal)
cd frontend && npm run dev
```

The API listens on port 8090. The frontend dev server proxies API requests to
`http://localhost:8090`.

---

## Start/Stop Scanners

### Via API (Recommended)

```bash
# Start all scanner workers
curl -X POST -H "X-API-Key: <key>" \
  "http://localhost:8090/admin/scheduler/start?tier1=300&tier2=900&tier3=3600&batch=5"

# Stop all scanner workers
curl -X POST -H "X-API-Key: <key>" \
  http://localhost:8090/admin/scheduler/stop

# Check scanner status (read-only, works from browser without key)
curl http://localhost:8090/admin/scheduler/status
```

### Via CLI (Standalone)

```bash
# All clusters with default intervals
python3 -m cli.scheduler --api-url http://localhost:8090

# Specific clusters
python3 -m cli.scheduler --api-url http://localhost:8090 \
  --clusters ocpv03,ocpv06,ocpv07,ocpv08,ocpv09   # provisioning clusters only

# Custom intervals
python3 -m cli.scheduler --api-url http://localhost:8090 \
  --tier1 300 --tier2 900 --tier3 3600 --batch 5

# Single cluster worker
python3 -m cli.worker --cluster ocpv06 --api-url http://localhost:8090

# One-shot scan (no persistence)
python3 -m cli.scan --cluster ocpv06
```

### Via podman-compose

```bash
# whole stack: postgres, migrations, api (8090), dashboard (3000), both scanners
podman-compose -f podman-compose.yml up -d

# or just the scanners, against a postgres and api you already run
podman-compose -f podman-compose.yml up -d scheduler babylon-worker
podman-compose -f podman-compose.yml logs -f scheduler
podman-compose -f podman-compose.yml logs -f babylon-worker
```

The `migrate` service runs `alembic upgrade head` once per `up`. Nothing in the
compose stack creates tables on its own, so an API started without it fails on a
fresh database. The stack runs with `STARGATE_DRY_RUN=true`: it records what it
would do and executes nothing.

### Tier Intervals

| Parameter | Default | Description                              |
|-----------|---------|------------------------------------------|
| `tier1`   | 300s    | Node metrics (oc adm top nodes)          |
| `tier2`   | 900s    | Pod delta scan (oc get pods -A)          |
| `tier3`   | 3600s   | Namespace evidence (batched, rotated)    |
| `batch`   | 5       | Namespaces per Tier 3 cycle              |

Workers stagger by 30 seconds between clusters. The Babylon control plane
worker starts after all cluster workers and runs every 3 minutes.

### Where tier 3 runs

By default a tier-3 batch runs *inside* the tier-1 tick, so its real cadence is
`tick_duration + tier1`, not `tier3`. Measured on the live scheduler on
2026-11-23, that sleep was 40% of the cycle on ocpv07 (744 s, of which 300 s was
the sleep) — which is why halving per-namespace cost only bought 1.46×
throughput.

`--tier3-independent` gives tier 3 its own thread, making the cadence
`max(tier3, batch_duration)`. It is off by default, so nothing changes until it
is passed:

```bash
python3 -m cli.scheduler --api-url http://localhost:8090 \
  --tier3 300 --batch 25 --tier3-independent
```

Note that `tier3` becomes the floor once the batch is out of the tick: with
`--tier3 600` and a 444 s batch the cadence is 600 s, not 444 s, so `tier3` has
to sit at or below the batch duration for the flag to buy anything. Ordering it
that way is deliberate — `max()` picks whichever is slower, so a batch that
overruns the interval still runs back-to-back.

The tier-1 loop is unchanged either way, so tier 1 keeps its own period and the
cadence warning in the log still refers to the tick only.

---

## Switch Evidence Modes

StarGate can use real cluster evidence or synthetic evidence from the emulator.

### Set to Synthetic

```bash
curl -X POST -H "X-API-Key: <key>" http://localhost:8090/admin/evidence-source \
  -H "Content-Type: application/json" \
  -d '{"source": "synthetic", "scenario": "gaudi_saturation"}'
```

Available scenarios: `healthy_baseline`, `gaudi_saturation`, `node_failure`,
`provision_blocked`, `memory_pressure`, `mixed_contention`, `xeon_underutil`.

### Set Back to Real

```bash
curl -X POST -H "X-API-Key: <key>" http://localhost:8090/admin/evidence-source \
  -H "Content-Type: application/json" \
  -d '{"source": "real"}'
```

### Check Current Source

```bash
curl http://localhost:8090/admin/evidence-source
```

---

## Enable/Disable Dry-Run

Dry-run mode prevents the action executor from performing any write operations.
When enabled, actions are logged and audit entries are written with status
`skipped_dry_run`.

### Enable Dry-Run

```bash
curl -X POST -H "X-API-Key: <key>" http://localhost:8090/admin/dry-run \
  -H "Content-Type: application/json" \
  -d '{"enabled": true}'
```

### Disable Dry-Run

```bash
curl -X POST -H "X-API-Key: <key>" http://localhost:8090/admin/dry-run \
  -H "Content-Type: application/json" \
  -d '{"enabled": false}'
```

Dry-run can also be set at startup via the `STARGATE_DRY_RUN=true` environment
variable.

---

## Run Validation

The validation endpoint runs all 7 synthetic scenarios and compares outcomes
against expected results.

```bash
curl -X POST -H "X-API-Key: <key>" http://localhost:8090/admin/validate
```

Response:

```json
{
  "total": 7,
  "passed": 7,
  "failed": 0,
  "results": [
    {
      "scenario": "gaudi_saturation",
      "match": true,
      "expected_recommendations": ["cluster_capacity"],
      "stages_evaluated": 9,
      "mismatches": []
    }
  ]
}
```

The emulator project (`stargate-synthetic-client-emulator/`) must be present
as a sibling directory. If not found, the endpoint returns an error.

---

## Generate Receipts

Phase gate receipts are structured JSON files that provide machine-readable
evidence of each gate's pass/fail status.

```bash
python3 scripts/generate-receipts.py
```

This runs:

1. **Test summary** -- All test suites across platform, emulator, and mock cluster
2. **Phase A** -- Shadow mode feedback loop (7 scenarios resolve after action)
3. **Phase B** -- Mock cluster command validation
4. **Phase C** -- Real execution on `stargate-test` namespace
5. **Rubric matrix** -- 7 scenarios x 11 stages = 77 cells
6. **Substrate routing** -- 7 scenarios x Gaudi/Xeon6 decisions
7. **Infrastructure** -- Deployment inventory

Receipts are saved to `receipts/` directory. An `overall-summary.json` is
generated that aggregates all gate results.

---

## Database Backup/Restore

### Backup

```bash
# Manual backup
./scripts/db-backup.sh

# Or via make
make db-backup
```

Backups are saved to `backups/stargate-YYYYMMDD-HHMMSS.sql.gz`. The script
uses `pg_dump` from the Podman PostgreSQL container and automatically prunes
backups older than 7 days.

### Restore

```bash
# List available backups
./scripts/db-restore.sh

# Restore a specific backup
./scripts/db-restore.sh backups/stargate-20260511-120000.sql.gz

# Or via make
make db-restore FILE=backups/stargate-20260511-120000.sql.gz
```

The restore script prompts for confirmation before overwriting data. It uses
`gunzip` piped to `psql` in the Podman container.

### Database Migration

Migrations are managed by Alembic. On startup, `init_db()` brings the schema
to head, by one of two paths:

- **A database with a recorded `alembic_version`** (production) is migrated:
  `alembic upgrade head`. This is the only path that applies data migrations.
- **A database with no recorded revision** (a fresh environment, a restore
  that predates Alembic, or any database created by `create_all`) cannot be
  migrated and is not migrated: the schema is created from the models and the
  revision is **stamped** at head. `alembic_version` then records reality, and
  every later startup takes the first path.

The second path is not a convenience fallback. The baseline revision
`87394f2021f5` was autogenerated against a schema that already existed: it
contains no `create_table` calls, and its first statement drops `ix_cv_lab`
from a table that does not exist yet, so `alembic upgrade head` against an
empty database fails on statement one. Before this was fixed, that failure was
swallowed, `alembic_version` stayed empty, the failing chain replayed on every
startup, and every future migration was skipped silently.

If the upgrade *does* fail on a versioned database, the error is logged at
ERROR and the API still starts on the existing schema. The revision is left
alone on purpose, so the next startup retries the real migration instead of
believing a schema it did not build. **A failed migration will not apply itself
later** — treat the ERROR line as a release blocker.

```bash
# Manual migration
alembic upgrade head

# Create new migration
alembic revision --autogenerate -m "description"

# What does this database think it is?
alembic current
```

---

## Approval Queue

Low-confidence actions are queued for human review instead of being executed
automatically.

### View Pending Actions

```bash
curl http://localhost:8090/admin/approval-queue
```

### Approve an Action

```bash
curl -X POST -H "X-API-Key: <key>" http://localhost:8090/admin/approval-queue/42/approve
```

### Reject an Action

```bash
curl -X POST -H "X-API-Key: <key>" http://localhost:8090/admin/approval-queue/42/reject
```

### View Audit Trail

```bash
curl http://localhost:8090/admin/audit?limit=50
```

---

## LLM Administration

### View LLM Metrics

```bash
# Aggregated metrics
curl http://localhost:8090/admin/llm/metrics

# Hourly timeline (last 24h)
curl http://localhost:8090/admin/llm/metrics/timeline?hours=24

# Recent calls with details
curl http://localhost:8090/admin/llm/recent?limit=50
```

### Evaluation (Feedback Loop Quality)

```bash
curl http://localhost:8090/admin/llm/evaluation
```

Shows approval rate, confidence calibration buckets, and top corrections for
LLM-proposed failure classifications.

### Drift Detection

```bash
curl http://localhost:8090/admin/llm/drift
```

Compares last 7 days vs prior 7 days on latency, error rate, token usage, and
approval rate. Returns alerts when:
- Average latency increased >50%
- Error rate >5%
- Error rate doubled vs prior week
- Approval rate dropped >10 points

### Submit Feedback

```bash
curl -X POST -H "X-API-Key: <key>" http://localhost:8090/admin/llm/feedback \
  -H "Content-Type: application/json" \
  -d '{"llm_metric_id": 42, "endpoint": "classify", "helpful": true, "notes": "Correct classification"}'
```

### A/B Testing

```bash
curl http://localhost:8090/admin/llm/ab-test
```

Compares metrics by prompt version (pass `prompt_version` to `call_llm()` to
enable tracking).

---

## Troubleshooting

### Pod Crashes

**Symptom**: StarGate pods in CrashLoopBackOff or Error state.

```bash
# Check pod status
oc get pods -n stargate

# Check logs
oc logs -n stargate deployment/stargate-api --tail=100

# Check events
oc get events -n stargate --sort-by='.lastTimestamp'
```

**Common causes**:

- **Database connection refused**: PostgreSQL pod not ready. Check
  `oc get pods -n stargate | grep postgres`. Ensure PVC is bound.
- **Import error**: Missing dependency. Check Containerfile includes all
  required packages.
- **Kubeconfig missing**: Scanner pods fail if `stargate-kubeconfigs` secret
  is not mounted. Verify: `oc get secret stargate-kubeconfigs -n stargate`.
- **OOM killed**: Increase memory limits in Helm values.

### Scanner Stalls

**Symptom**: Dashboard shows stale data. Health endpoint reports scanners as
"stale" (data older than 10 minutes).

```bash
# Check health
curl http://localhost:8090/health

# Check scheduler status
curl http://localhost:8090/admin/scheduler/status

# Check scan-history files
ls -lt scan-history/scan-*.json | head -5
```

**Common causes**:

- **Expired tokens**: Service account tokens expire. Regenerate kubeconfigs
  and update the `stargate-kubeconfigs` secret.
  ```bash
  oc whoami --kubeconfig=secrets/kubeconfig-ocpv06
  ```
- **Network issues**: Cluster unreachable. Check `oc cluster-info` with the
  relevant kubeconfig.
- **Worker thread crashed**: The scheduler uses exponential backoff
  (30s, 60s, 120s, max 300s) on errors. Check logs for repeated errors on
  a specific cluster.
- **Stagger drift**: All workers start with staggered offsets. If the API pod
  restarts, workers need to be restarted too. Use the
  `POST /admin/scheduler/start` endpoint.

### LLM Failures

**Symptom**: LLM-dependent features return empty responses. Classification and
summary endpoints return generic fallbacks.

```bash
# Check LLM metrics
curl http://localhost:8090/admin/llm/metrics

# Check circuit breaker state (look for error_rate)
curl http://localhost:8090/admin/llm/drift

# Check recent calls for errors
curl http://localhost:8090/admin/llm/recent?limit=10
```

**Common causes**:

- **Missing API key**: `STARGATE_LITELLM_API_KEY` not set. Check the
  `stargate-secrets` OpenShift secret.
- **LiteLLM proxy down**: Check connectivity to
  `https://litellm.example.com`.
- **Circuit breaker open**: After 5 consecutive failures, the circuit breaker
  opens for 60 seconds. The LLM is temporarily unavailable. Check error types
  in `/admin/llm/recent`.
- **Rate limiting**: LiteLLM may rate-limit calls. Check for 429 errors in
  the LLM metrics.
- **SSL certificate**: If `STARGATE_SSL_VERIFY=true` (not default), certificate
  validation may fail for self-signed certs. Set to `false` for internal
  services.

### Database Issues

**Symptom**: API returns 500 errors. Health endpoint shows database as "error".

```bash
# Check PostgreSQL pod
oc get pods -n stargate | grep postgres
oc logs -n stargate deployment/stargate-postgres --tail=50

# Check connection from API pod
oc exec -n stargate deployment/stargate-api -- python3 -c \
  "from db.database import get_engine; print(get_engine().connect().execute(__import__('sqlalchemy').text('SELECT 1')).scalar())"

# Check PVC space
oc get pvc -n stargate
```

**Common causes**:

- **PVC full**: Persistent storage is full. Verify retention, take a backup, and
  expand the claim through the approved infrastructure change process if needed.
- **Connection pool exhausted**: Pool size is 20 with overflow 10. If >30
  concurrent connections are needed, increase `pool_size` in `db/database.py`.
- **Migration failure**: the API logs `Alembic upgrade failed; serving on the
  existing schema` at ERROR. The revision is unchanged, so the next startup
  retries — but do not assume it recovers on its own. Read the traceback, fix
  the migration, and treat it as a release blocker. See
  [Database Migration](#database-migration).
- **Corrupted data**: Restore from backup:
  ```bash
  ./scripts/db-restore.sh backups/stargate-YYYYMMDD-HHMMSS.sql.gz
  ```

### Materialized View Refresh Failures

**Symptom**: Dashboard shows stale aggregate data (cluster summaries, pipeline
stages, lab evaluations) even though raw data is current.

The MV refresh thread runs every 60 seconds. Check API logs for
`"MV refresh failed"` warnings. Common cause is a database lock timeout.
Restart the API pod if persistent.

### Scan History Disk Usage

Scan history files accumulate in `scan-history/`. Each file is a few KB but
thousands can accumulate over days.

```bash
# Count files
ls scan-history/scan-*.json | wc -l
ls scan-history/babylon-*.json | wc -l

# Total size
du -sh scan-history/

# Prune files older than 3 days
find scan-history/ -name "*.json" -mtime +3 -delete
```

---

## Investigation operations

### Finding is complete but details are missing

1. Confirm the investigation response has a diagnosis version, evidence hash,
   review state, and covered source-event IDs.
2. Query `/admin/functional/source-events/{id}/diagnosis` to confirm the event is
   linked to the completed investigation.
3. Check for a stale claim or a failed investigation before re-running it. Do not
   create a second investigation for unchanged evidence merely to refresh the UI.
4. If the API contains the finding but Operations does not, treat it as a display
   problem and inspect the frontend/API response contract.

### Skipped or rate-limited investigations

The daily budget, per-catalog hourly budget, per-scan queue cap, evidence
deduplication, pattern reuse, transient classification, and learned suppression
are separate reasons. Inspect the recorded release/suppression reason before
changing a limit. A shared-pattern result must list every covered source event.

Changing the daily budget affects future claims only; it does not reopen old,
reviewed, suppressed, or unchanged evidence. Reopen only for changed evidence, a
newer failed source event, or an explicit operator re-diagnosis request.

### WorkshopProvision collection gap

An empty successful result is not an error. Verify query health separately:
RBAC denial, unavailable API, timeout, or missing CRD must appear as a
non-actionable collection-unavailable evaluation. Then verify failed, stalled,
controller-lagged, and generation-stale fixtures produce Operations entries.

### Snapshot retention and database growth

Confirm snapshots older than the configured retention period are removed in
bounded batches. Normal PostgreSQL vacuum makes deleted space reusable but does
not reduce the volume's apparent file size. Do not use a full blocking vacuum
without a maintenance window and rollback plan.

### Operational boundary

StarGate deployment and recovery work is scoped to its designated infrastructure
cluster. Scanner access to workload clusters is observational unless a separately
approved remediation explicitly targets a namespace. Do not restore, restart, or
otherwise operate a workload cluster merely because its telemetry is stale.

---

## Running Tests

```bash
# Unit tests only
make test

# All tests including integration
make test-all

# Integration tests (requires podman-compose PostgreSQL)
make test-integration

# Coverage report
make test-cov

# Specific test suites
make test-schemas
make test-rubrics
make test-api
make test-db
```

---

## Monitoring Endpoints

### Health Check

```
GET /health
```

Returns component status for API, database, and scanners. Scanners are "stale"
if data is older than 10 minutes.

### Prometheus Metrics

```
GET /metrics
```

Unauthenticated and served on the container port (`:8090`), deliberately not
through the oauth proxy — the scraper is not a user. Metric names carry the
`stargate_` prefix (`api/metrics.py`).

- `stargate_http_requests_total{method, path, status}` — Request counter. `path`
  is the route template (`/runs/{run_id}/stages/{stage_id}/evidence`), not the
  resolved URL, so the cardinality is bounded.
- `stargate_http_request_duration_seconds{method, path}` — Request latency
  histogram
- `stargate_llm_calls_total{endpoint, success}` — LLM call counter
- `stargate_llm_call_duration_seconds{endpoint}` — LLM call latency
- `stargate_llm_tokens_total{endpoint, type}` — Token usage
- `stargate_cache_operations_total{cache, result}` — Cache hits and misses
- `stargate_mv_refresh_duration_seconds` — Last materialized-view refresh
- `stargate_scanner_clusters_healthy` — Healthy clusters in the latest tier-1
  snapshot
- `stargate_cluster_health{cluster}` — Per-cluster verdict from the same
  snapshot: `2` healthy, `1` capacity warning, `0` critical or error. Use this
  to tell pressure apart from failure; the aggregate above cannot.
- `stargate_cluster_last_scan_timestamp_seconds{cluster}` — Unix time of the
  last completed tier-1 tick, taken from the snapshot's `scanned_at`. It is a
  timestamp, not an age, so `time() - <metric>` keeps growing when publishing
  stops. `StarGateClusterScanStale` is the only signal that sees a cluster
  whose scan thread has died; its gauges keep the last values it saw.
- `stargate_tier3_sweep_age_seconds{cluster}` — Age of the stalest **live**
  namespace's last tier-3 attempt (see `docs/operating/cluster-fleet.md`)
- `stargate_tier3_never_scanned{cluster}` — Live namespaces with no tier-3
  attempt at all
- `stargate_tier3_live_namespaces{cluster}` — Denominator for the two above
- `stargate_tier3_unobserved_namespaces{cluster}` — Lab namespaces that exist
  but have no pods, so the tier-3 rotation cannot reach them. Not an error — an
  unstarted reservation looks like this — but it is the size of the fleet
  StarGate cannot answer for. Published only from snapshots that carry the
  measurement, so a missing series means "not measured", never zero. No rule
  uses it yet; see `docs/operating/cluster-fleet.md`

prometheus_client exports a labelled metric only once a series exists, so a
metric with no rows yet is absent from `/metrics` rather than zero. `curl` the
endpoint when in doubt; a missing family is not a bug.

#### Scraping

`deploy/helm/stargate/templates/monitoring.yaml` ships a `ServiceMonitor`
selecting the `stargate-api` Service on port `api`, `path: /metrics`,
`interval: 30s`. It is gated on `monitoring.enabled` — off in `values.yaml`,
**on** in `values-infra01.yaml` — because a ServiceMonitor on a cluster without
the Prometheus Operator CRDs fails the whole install, and those CRDs only exist
where monitoring is enabled.

The namespace does **not** need `openshift.io/cluster-monitoring: "true"`. That
label is for *cluster* monitoring; a ServiceMonitor in a namespace is picked up
by user-workload monitoring when `cluster-monitoring-config` sets
`enableUserWorkload: true`, which infra01 does.

Until 2026-11-23 nothing scraped StarGate at all: 356 `stargate_*` lines were
being served to nobody, because no ServiceMonitor existed anywhere on the
cluster and the Service had no label to select in the first place. Every metric
in the table above was write-only, including the tier-3 freshness gauges added
the same day. If `/metrics` looks fine but dashboards and alerts are empty,
check `up{namespace="stargate"}` first.

#### Alerts

The same template ships a `PrometheusRule` (`stargate-alerts`):

| Alert | Expression | For | Severity |
|---|---|---|---|
| `StarGateNotScraped` | `absent(up{namespace="stargate"})` | 15m | warning |
| `StarGateApiDown` | `up{namespace="stargate"} == 0` | 5m | critical |
| `StarGateTier3SweepStale` | `max by (cluster) (stargate_tier3_sweep_age_seconds) > 7200` | 30m | warning |
| `StarGateTier3NeverScanned` | `max by (cluster) (stargate_tier3_never_scanned) > 5` | 1h | info |
| `StarGateClusterCritical` | `min by (cluster) (stargate_cluster_health) < 1` | 15m | critical |
| `StarGateClusterMissing` | `count(count by (cluster) (stargate_cluster_health)) < <len(scanner.clusters)>` | 20m | warning |
| `StarGateClusterScanStale` | `time() - stargate_cluster_last_scan_timestamp_seconds > 900` | 5m | critical |
| `StarGateEvidenceWriteErrors` | `sum(rate(stargate_http_requests_total{path=~".*/evidence", status=~"5.."}[5m])) > 0.1` | 10m | warning |

Two of these are deliberately `absent()`/inert-shaped:

- `StarGateNotScraped` is the only alert that can report its own blind spot.
  `StarGateApiDown` cannot: if the target is gone, the series is gone, and
  `up == 0` matches nothing. The two are complementary — *no series* versus
  *series present and failing* — and are separate rules because they have
  different causes.
- `StarGateTier3SweepStale` and `StarGateTier3NeverScanned` match nothing until
  the gauges exist, which they do not in any image built before the tier-3
  freshness work. They start working on deploy with no rule edit.

The expected cluster count in `StarGateClusterMissing` is rendered from
`scanner.clusters` — the same value that becomes `--clusters` — so adding a
cluster does not silently move the threshold. The `7200` seconds in
`StarGateTier3SweepStale` cannot be: Prometheus rules cannot read the pod's
`STARGATE_TIER3_FRESHNESS_TARGET_SECONDS`. Keep `monitoring.tier3StaleSeconds`
in step with it by hand.

`StarGateClusterCritical` and `StarGateClusterMissing` replaced a single
`StarGateClustersUnhealthy` rule (`stargate_scanner_clusters_healthy <
<len(scanner.clusters)>`) on 2026-11-30. That rule was true in 64% of hourly
samples over the preceding week, bottoming at one healthy cluster of five,
because `scanner.healthy` means "no capacity pressure and no pod trouble" — avg
CPU above 70%, any hot node, more than 50 VMs per node, a crashlooping showroom,
or at least 10% of sandbox namespaces failing — and it was silent on a cluster
that failed outright, since a failed tick carried no node or pod data and every
threshold read zero. A permanently firing warning is indistinguishable from a
broken one, so the two conditions are now separate alerts with separate
severities: value `2` is healthy, `1` is capacity/pod warning (fires nothing),
`0` is critical or error.

`StarGateClusterScanStale` is what detects a cluster that has *stopped* being
scanned, which `StarGateClusterMissing` cannot. The scan-history writer
re-emits a dead worker's last result into every new snapshot, and those files
sit on the volume the API reads, so the published cluster count never drops and
the per-cluster gauges keep showing the last numbers the cluster saw. The one
field that cannot be re-emitted is the scan's own timestamp: each snapshot row
carries `scanned_at` (the last completed tick), the API republishes it as
`stargate_cluster_last_scan_timestamp_seconds{cluster}`, and the rule subtracts
it from `time()`. It is a timestamp and not a precomputed age on purpose — an
age series only changes when someone publishes it, and the failure being caught
is the publisher no longer running. `StarGateClusterMissing` still covers the
other direction: a snapshot that simply covers fewer clusters, or none.

The 900 s threshold is `monitoring.clusterStaleSeconds`, three tier-1
intervals. It cannot be the interval itself: scan-history is written every 300 s
from the last completed tick and the API caches the snapshot for 120 s, so a
healthy cluster's published timestamp can legitimately be around 700 s old.

**Delivery is not configured.** The rules are evaluated by the user-workload
**Thanos Ruler** (`openshift-user-workload-monitoring`,
`thanos-ruler-user-workload-*` — not the `prometheus-user-workload` pod, which
evaluates no alert rules) and are visible in the cluster Alertmanager UI
(`openshift-monitoring`, `alertmanager-main-*`), but its receivers (`Default`,
`Watchdog`, `Critical`) have no integration of any kind — no Slack, webhook,
email or PagerDuty. An alert firing today changes nothing for anyone who is not
looking at the UI. Routing is a platform-team configuration, not something this
chart should own.

### Scan History Timeline

```
GET /admin/scan-history?limit=50
```

Returns timestamped cluster health snapshots for trend analysis.
