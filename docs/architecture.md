# StarGate Platform Architecture

## Overview

StarGate is a centralized validation layer for the Red Hat Demo Platform (RHDP).
It continuously collects evidence from live OpenShift clusters, evaluates that
evidence against YAML-defined rubrics, classifies failures, generates
provisioning recommendations via a policy engine, and surfaces the results
through a React dashboard and REST API. An LLM (routed through LiteLLM) provides
failure classification and executive summaries when deterministic rules are
insufficient. `STARGATE_LLM_MODEL` defaults to Granite 3.2 8B for local
development; production routes classification to `llama-scout-17b`, `ask`
synthesis to `qwen3-14b`, and investigations to a Sonnet-class model.

The system monitors five provisioning clusters (`ocpv03`, `ocpv06`–`ocpv09` by
default, configurable via `STARGATE_CLUSTERS`) from a deployment on infra01 and
integrates with the Babylon control plane (Poolboy, Anarchy, AgnosticV),
Labagator, and Demolition to produce a unified view of lab readiness.
Infrastructure clusters (infra01, infra02, ocp-us-east-1) are deliberately not
scanned; the gap detectors query them directly instead.

---

## Component Diagram

```mermaid
flowchart TB
  subgraph Sources["Sources — read-only"]
    C["5 OpenShift clusters<br/>ocpv03, ocpv06–09"]
    A["4 AAP controllers"]
    J["Jira · GitHub · Labagator"]
    B["Babylon / Anarchy · Sandbox API"]
  end
  COLL["Collectors and scanners<br/>scheduler 5–15 min · babylon 180 s"]
  API["FastAPI ingestion<br/>runs · stages · evidence · evaluations"]
  DB[("PostgreSQL<br/>evidence, evaluations, investigations,<br/>snapshots, mappings")]
  subgraph Engine["Evaluation and reasoning"]
    RUB["Rubric evaluator"]
    CLS["Classifier"]
    INV["Investigation agent"]
    ADJ["Adjudication"]
    CAP["Capacity and demand"]
  end
  subgraph Surfaces["Surfaces"]
    REST["REST API"]
    MCP["MCP server (29 tools)"]
    UI["React dashboard"]
  end
  Sources --> COLL --> API --> DB
  DB --> Engine --> DB
  DB --> Surfaces
```

Full set, including the event workflow and identity model:
[diagrams.md](diagrams.md).

## Data Flow

### 1. Evidence Collection

Scanners run on a tiered schedule against each cluster via `oc` commands:

| Tier | Interval | What                              | API calls |
|------|----------|-----------------------------------|-----------|
| 1    | 5 min    | Node metrics (`oc adm top nodes`) | 1         |
| 2    | 15 min   | Pod delta scan (`oc get pods -A`) | 1         |
| 3    | 5 min    | Namespace evidence (rotated batch) | 10+       |

Intervals are per deployment (`--tier1`, `--tier2`, `--tier3`); production runs
300 s / 900 s / 300 s. Workers stagger by 30 seconds so they never hit the API
server simultaneously. Tier 3 rotates through sandbox namespaces in batches
(production: 25), selecting the namespaces with the oldest attempt first.
Failing namespaces keep up to half a batch so a persistent failure is retried
without starving fresh coverage. For each namespace, the worker collects:
namespace, pods, services, endpoints, routes, deployments, VMs, VMIs,
DataVolumes, PVCs, and showroom HTTP health.

#### Evidence write path

One namespace evaluation writes one evidence row per collected object per stage.
A 55-user CNV namespace is 165 rows (3 stages × 55 objects). The scanner posts a
whole stage at a time instead of a request per row:

- `POST /runs/{run_id}/stages/{stage_id}/evidence` — one row
- `POST /runs/{run_id}/stages/{stage_id}/evidence/batch` — up to 500 rows, one
  transaction

Both paths insert the same rows and hand the rubric the same inputs; batching
removes round trips and commits, nothing else. Measured in-process on a 165-row
namespace: 165 requests in 450 ms became 3 requests in 40 ms, with 165 rows in
the table either way. Production's measured per-request cost is ~27 ms (p50), so
batching is worth roughly 4.5 s of the ~15 s a namespace takes to scan.

The two halves deploy in either order. An old API answers the batch route with
404 and the scanner falls back to one POST per row; a new API serves old scanners
unchanged. `STARGATE_EVIDENCE_BATCH` sets rows per request (default 100); 0 or 1
restores the per-row path without a rebuild.

The Babylon worker runs every 3 minutes and collects: ResourcePool capacity
(Poolboy), AnarchySubject provisioning state, CatalogItem counts, Workshop
status, summit lab-to-namespace mapping, Labagator lab and session data, and
Demolition smoke test results.

Scan results may be written to `scan-history/` as timestamped JSON files and are
persisted to `scan_snapshots`. Database snapshots have bounded retention; cleanup
runs in batches so history cannot grow without limit.

WorkshopProvision collection reports query health independently from query
results. An empty successful query is healthy; RBAC, API, timeout, and missing-CRD
failures become non-actionable `collection_unavailable` evaluations. Failed,
stalled, controller-lagged, and generation-stale provisions retain their
condition, reason, owner, catalog item, age, and observed-generation evidence.

### Durable failure-to-trend flow

AAP failures enter an idempotent `source_events` ledger. Evidence is sanitized,
bounded to 64 KiB, hashed, and identified by controller plus job-event ID (or a
stable fallback). Repeated collection updates observation time without creating
duplicate events or evaluations.

```
AAP/Babylon failure -> source event -> diagnosis claim -> reviewed finding
                    -> deduplicated Slack -> approved Jira
                    -> reviewed knowledge -> trend signal
```

The functional stages are independently disabled by default. Transactional
claims prevent two API replicas from diagnosing or delivering the same evidence.
Evidence changes, newer failed events, and explicit operator requests can reopen
an event. A representative investigation records every source event it covers.
Slack, Jira, knowledge retrieval, and trends are promoted only after a persisted
stage-gate receipt passes.

### 2. Rubric Evaluation

Evidence for each namespace is evaluated against YAML rubrics in
`rubrics/platform/`. Each rubric defines entry criteria, exit criteria, failure
classes, and allowed remediations.

**Pipeline stages** (13 total):

1. `cluster-health` -- Node CPU, memory, alerts
2. `run-created` -- Run exists, demo ID valid
3. `provision-complete` -- AnarchySubject started, no errors
4. `namespace-ready` -- Namespace exists, not terminating
5. `deployment-ready` -- Deployments exist, replicas ready
6. `storage-clone-ready` -- DataVolumes succeeded, PVCs bound
7. `route-ready` -- Routes exist, TLS valid, endpoints ready
8. `vm-runtime-ready` -- VMIs running, guest agent connected
9. `smoke-test-ready` -- Smoke test pass criteria
10. `showroom-healthy` -- Showroom pod, route reachable, content loaded
11. `model-endpoint-ready` -- InferenceService exists and ready, inference succeeds
12. `storage-catalog-health` -- Catalog storage classes and snapshot sources healthy
13. `destroy-complete` -- Teardown finished with no leaked resources

Outcomes: `pass`, `warn`, `fail`. Failed evaluations are classified into
specific failure classes (e.g., `showroom_not_reachable`, `namespace_missing`,
`deployment_missing`) by matching conditions against evidence.

### 3. Policy Recommendations

`engine/policy.py` generates allocation recommendations based on current state.
Five recommendation types:

| Type                  | Urgency  | Trigger                                     |
|-----------------------|----------|----------------------------------------------|
| `provision_blocked_lab` | critical | Sessions > 0, zero provisioning             |
| `cleanup_stuck`       | high     | AnarchySubjects in failed state             |
| `pool_exhaustion`     | high     | Pool available <= 1 with min > 0            |
| `cluster_capacity`    | medium/high | CPU > 70% or VMs/node > 80               |
| `smoke_test_failing`  | high/medium | Demolition fail + sessions scheduled      |

Each recommendation includes targeted evidence from the specific data sources
that informed it (source_labagator, source_babylon, source_poolboy,
source_agnosticv, source_cluster_scanner, source_demolition) plus a
decision_logic string. Recommendations are augmented with rubric context and
constraint violation correlations. All output is advisory -- no writes to any
external system.

### 4. Event Processing

The event bus (`events/bus.py`) processes events through a nanoagent pipeline:

```
Event --> FilterAgent --> CorrelateAgent --> TriageAgent --> ImpactAgent --> Consumers
```

- **FilterAgent**: Drops routine passes, deduplicates same failure class within
  15-minute window, applies custom suppress rules.
- **CorrelateAgent**: Detects systemic patterns (>20% same failure class on
  cluster), cross-cluster correlation.
- **TriageAgent**: Calculates priority 0-10 based on severity scores, boosts
  for systemic issues and upcoming sessions.
- **ImpactAgent**: Estimates blast radius (failing labs / total labs), escalates
  when >10 labs or >30% failure rate.

Events are persisted to the `event_log` database table.

### 5. Action Execution (Gated)

`api/action_executor.py` enforces five independent gates before any action:

1. **Namespace allowlist** -- Target namespace must match configured prefixes
   (`STARGATE_REMEDIATION_NS`). Prevents action on system namespaces.
2. **Lab execution mode** -- Per-lab config (`recommend_only`, `low_risk_auto`,
   `full_auto`) controls whether actions execute or only recommend.
3. **Risk assessment** -- Catalog entry risk level must be within the lab's
   allowed risk threshold.
4. **Rate limiting** -- Per-lab action count must be below configured
   `max_actions_per_hour`.
5. **Confidence gate** -- If confidence < threshold (default 0.8), queue to
   `pending_actions` for human approval.

All actions are logged to `audit_log` before and after execution. Dry-run mode
(`STARGATE_DRY_RUN=true`) logs without executing. The remediation playbook
endpoint routes through these same gates via `execute_action()`.

### 6. LLM Integration

The LLM (`api/llm.py`) is called through LiteLLM for:
- Failure classification (`prompts/classify.yaml`)
- Remediation suggestions (`prompts/remediation.yaml`)
- Executive summaries (`prompts/executive-summary.yaml`)

Calls are instrumented with: token counts, latency, cost estimation, circuit
breaker (5 failures = 60s cooldown), and full metrics persisted to `llm_metrics`
table. Proposed classifications go to `proposed_classifications` for HITL review.

---

## Projects

### Platform (this repository)

```
stargate-platform/
  api/
    app.py              FastAPI application shell
    llm.py              Instrumented LLM wrapper
    action_executor.py  Gated execution: dry-run, confidence, audit
    resilience.py       Circuit breaker
    metrics.py          Prometheus metrics
    schemas.py          Pydantic request/response schemas
    routers/
      admin/            Admin package (9 modules: scheduler, llm, approval,
                        proof, monitoring, analytics, precision, functional,
                        stateless_pilot)
      dashboard/        Dashboard package (9 routers: deployments, infra, ops,
                        classification, llm, remediation, rotation,
                        credentials, views)
      health.py         /health and /metrics
      integration.py    External evidence, HITL feedback, lab status
      runs.py           Run lifecycle: create, start stage, evidence, evaluate
      _shared.py        Shared state, caches, auth, config
  engine/
    models.py           Pydantic domain models (Run, Stage, Evidence, Rubric)
    rubric_evaluator.py Deterministic rubric evaluation
    rubric_loader.py    YAML rubric parser
    schema_validator.py JSON schema validation for evidence
    policy.py           Provisioning recommendation engine
    substrate_router.py Gaudi vs Xeon6 workload routing
    feedback_loop.py    Signal-Decision-Action-Verify-Learn cycle
    action_simulator.py Simulated action state transforms
    rollback.py         Rollback capture and restore
    oc_runner.py        Shared oc command runner (has_shell_metacharacters,
                        split_pipeline, run_pipeline, run_oc, run_oc_traced,
                        run_oc_stdin); pipes run as argv stages, never a shell
    namespace.py        Sandbox namespace parsing (extract_catalog_item, extract_guid)
  cli/
    scan.py             One-shot cluster scanner
    worker.py           Per-cluster evidence worker (tiered)
    scheduler.py        Multi-cluster scheduler with staggered offsets
    babylon_worker.py   Babylon control plane collector
    aap_replay.py       Replay AAP job history into the database
    replay.py           Replay Kafka topics for testing
    kubeconfigs.py      Kubeconfig resolution and validation
    stargate.py         CLI entry point
    api_client.py       HTTP client for API persistence
  db/
    database.py         SQLAlchemy engine, session, init
    models.py           ORM models (42 tables and views)
    repository.py       Data access layer
  events/
    bus.py              Event bus with nanoagent pipeline
    nanoagents.py       Filter, Correlate, Triage, Impact agents
    models.py           Event dataclass
    consumers.py        Log consumer
  collectors/
    openshift/          Pod, node, namespace collectors
    aap/                AAP controller job and event data
    babylon/            AnarchySubject state
    poolboy/            ResourcePool capacity
    labagator/          Lab and session data
    demolition/         Smoke test results
    showroom/           Showroom health checks
    sandbox_api/        Sandbox API health
    cluster_scheduler/  Cluster scheduling data
    tekton/             Pipeline run state
    zerotouch/          Zero-touch provisioning signals
    cleanup/            Reclamation and teardown evidence
    credential_health.py Rotation credential freshness
    dependency_health.py Upstream dependency probes
    llm_health.py       LLM endpoint health
    rotation_sync.py    Rotation data synchronisation
  constraints/
    agnosticv_loader.py AgnosticV constraint loading
  rubrics/
    platform/           13 stage rubrics (YAML)
    build/              Build pipeline rubrics (TDD contract/e2e/integration/unit)
    llm-quality/        Classification, integration, remediation quality rubrics
    remediation-proof/  Proof rubrics per development discipline
    proof-pipeline/     Proof pipeline stage definitions
  prompts/
    classify.yaml       LLM failure classification prompt
    remediation.yaml    LLM remediation prompt
    executive-summary.yaml  LLM executive summary prompt
  frontend/             React 19 + Vite + Tailwind 4 dashboard
  deploy/
    helm/stargate/      Helm chart for infra01
    openshift/          Raw OpenShift manifests
    tekton/             Tekton pipeline definitions
  scripts/
    deploy-infra01.sh   Deployment script
    db-backup.sh        Database backup (pg_dump, 7-day retention)
    db-restore.sh       Database restore
    generate-receipts.py Phase gate receipt generator
```

### Synthetic Client Emulator

Location: `stargate-synthetic-client-emulator/`

7 scenarios that generate synthetic cluster state and evidence for testing:

| Scenario            | What it simulates                               |
|---------------------|-------------------------------------------------|
| `healthy_baseline`  | All systems nominal                             |
| `gaudi_saturation`  | Gaudi accelerator utilization > 90%             |
| `node_failure`      | Failed compute nodes                            |
| `provision_blocked` | Labs with sessions but no provisioning          |
| `memory_pressure`   | High memory utilization across nodes            |
| `mixed_contention`  | Simultaneous crashloops, failures, stuck jobs   |
| `xeon_underutil`    | Xeon6 idle while Gaudi overloaded               |

Each scenario implements `generate_state()`, `generate_evidence()`,
`expected_recommendations`, and `validate_outcomes()`. The feedback loop engine
uses these to run closed-loop tests: generate before-state, evaluate rubrics,
apply simulated actions, evaluate after-state, verify resolution.

---

## Infrastructure

### Deployment Target

- **Cluster**: infra01 (Dallas 12 / `dal12`)
- **Namespace**: `stargate`
- **URL**: `https://stargate-api.apps.ocpv-infra01.dal12.infra.demo.redhat.com`
- **Internal registry**: `image-registry.openshift-image-registry.svc:5000/stargate`

### Scanner Clusters

Scanned today (2026-11-23):

| Cluster   | Kubeconfig file        | Site   | Role                     |
|-----------|------------------------|--------|--------------------------|
| ocpv03    | kubeconfig-ocpv03      | dal10  | Lab workloads            |
| ocpv06    | kubeconfig-ocpv06      | dal10  | Lab workloads            |
| ocpv07    | kubeconfig-ocpv07      | wdc06  | Lab workloads (CNV)      |
| ocpv08    | kubeconfig-ocpv08      | dal10  | Lab workloads            |
| ocpv09    | kubeconfig-ocpv09      | dal13  | Lab workloads            |

Live but **not** scanned — no credentials exist for them (measured 2026-11-23):

| Cluster   | Site   | Started labs |
|-----------|--------|--------------|
| ocpv01    | dfw3   | 244          |
| ocpv02    | dfw3   | 77           |
| ocpv04    | lon3   | 8            |

`ocpv01` is the busiest provisioning cluster in the platform. Roughly a quarter
of running labs are unscored as a result. The full inventory, method and
caveats are in [`docs/cluster-fleet.md`](cluster-fleet.md); read that before
changing any cluster list.

`ocpv05` no longer resolves (`api.ocpv05.dal10.infra.demo.redhat.com` is
NXDOMAIN) and has not been scanned since 2026-10-21. Its kubeconfig is still in
`stargate-kubeconfigs`.

Infrastructure clusters (infra01, infra02, ocp-us-east-1) are **not** in the
scanner — they are not provisioning clusters (Nov 16 decision). The Babylon
control-plane (ocp-us-east-1) is queried directly by the gap detectors
(stuck teardowns) via STARGATE_GAP_KUBECONFIG; the leak detector uses a
worker-cluster kubeconfig via STARGATE_LEAK_KUBECONFIG.

Scanner service accounts have `cluster-reader` (read-only) access, with the
exception of `tenantclusterpools.babylon.gpte.redhat.com`, which is forbidden —
the scanner cannot enumerate the fleet.

### Test Namespace

- **Cluster**: infra01
- **Namespace**: `stargate-test`
- **Service Account**: `stargate-executor`
- **Role**: `stargate-executor-role` (namespace-scoped write for Phase C)

### Database

PostgreSQL 15 with deployment-configured persistent storage. ORM tables are
managed by Alembic migrations and include:

- `runs`, `stages`, `evidence` -- Run lifecycle
- `evaluations` -- Rubric evaluation results
- `investigations` -- AI investigation records
- `adjudications` -- Blind-review adjudication records
- `known_issues` -- Fleet-level rollups of investigations sharing a root cause
- `source_events` -- Idempotent sanitized external failure ledger
- `investigation_source_events` -- Diagnosis claims and covered-event links
- `notification_deliveries` -- Deduplicated Slack delivery attempts
- `external_tickets` -- Jira drafts, approved tickets, and synchronization state
- `knowledge_entries` -- Versioned operator-reviewed diagnoses
- `trend_signals` -- Durable rate and catalog-regression signals
- `resolution_records` -- Failure resolution tracking
- `event_log` -- Persistent event history
- `proposed_classifications` -- LLM proposals awaiting review
- `audit_log` -- Action audit trail
- `pending_actions` -- Actions queued for human approval
- `scan_snapshots` -- Persisted scan data
- `constraint_violations` -- AgnosticV constraint violations
- `llm_feedback` -- Human feedback on LLM responses
- `llm_metrics` -- LLM call instrumentation
- `remediations` -- Remediation tracking
- `lab_mappings` -- Babylon guid-to-lab-code mapping
- `lab_remediation_config` -- Per-lab execution mode
- `pool_snapshots` -- Poolboy capacity snapshots
- `provisioning_snapshots` -- Provisioning state snapshots
- `aap_job_metrics` -- AAP job statistics
- `sandbox_api_metrics` -- Sandbox API health metrics
- `capacity_forecasts` -- Advisory capacity projections
- `rotation_snapshots` -- Rotation page snapshots
- `rotation_tickets` -- Rotation ticket tracking
- `rotation_credentials` -- Rotation credential freshness metadata
- `precision_digests` -- Stored failure-precision digests
- `mcp_calls` -- Durable MCP usage audit (per key, tool, method)
- `receipts` -- Phase gate structured receipts
- `mv_cluster_summary` -- Materialized view: cluster health
- `mv_pipeline_stages` -- Materialized view: stage pass rates
- `mv_lab_eval_summary` -- Materialized view: lab evaluation health
- `mv_evaluation_trends` -- Materialized view: trend buckets
- `mv_mttr_by_class` -- Materialized view: MTTR by failure class
- `mv_overview_snapshot` -- Materialized view: platform overview

Materialized views are refreshed every 60 seconds by a background thread.

### LLM

- **Model**: Configurable via `STARGATE_LLM_MODEL` (default: Granite 3.2 8B Instruct for local development). Production routes classification to `llama-scout-17b`, `ask` synthesis to `qwen3-14b`, and investigations to a Sonnet-class model.
- **Proxy**: LiteLLM (configurable via `STARGATE_LLM_URL`)
- **Circuit breaker**: 5 failures = 60s cooldown

---

## Gated Execution

StarGate uses a four-phase gate model to progressively increase trust in
automated actions:

### Phase A: Shadow Mode

- Run synthetic scenarios through the feedback loop engine.
- Evaluate rubrics against emulator-generated evidence.
- Apply simulated actions (state transforms, no real execution).
- Verify all stages pass after simulated fix.
- **Gate**: All 7 scenarios resolve after simulated action.

### Phase B: Mock Cluster

- Validate `oc apply`, `oc scale`, `oc delete` commands against the mock
  cluster API.
- Verify audit log records all commands.
- Verify state diffs are tracked.
- **Gate**: All mock cluster commands validate correctly.

### Phase C: Test Namespace

- Execute real `oc` commands against `stargate-test` namespace on infra01.
- Use the `stargate-executor` service account with namespace-scoped write.
- Verify rollback: capture state, delete, restore.
- **Gate**: Real create/scale/delete and rollback verified.

### Phase D: Production

- Full production execution (future).
- Requires all prior gates passed.
- Currently placeholder in the receipt generator.

Phase gate results are captured as structured JSON receipts by
`scripts/generate-receipts.py` in the `receipts/` directory.

---

## Substrate Routing

`engine/substrate_router.py` decides workload placement between Intel Gaudi
accelerators and Intel Xeon6 processors based on cluster state:

| Condition                        | Routing           | Inference | Compute |
|----------------------------------|-------------------|-----------|---------|
| Normal operation                 | gaudi_preferred   | Gaudi     | Xeon6   |
| Gaudi saturated (>90%)          | xeon6_fallback    | Xeon6     | Xeon6   |
| Node failure                     | xeon6_fallback    | Xeon6     | Xeon6   |
| Workload contention (crashloops) | isolate           | Gaudi     | Xeon6   |
| Xeon6 idle, Gaudi busy          | rebalance_to_xeon6| Gaudi     | Xeon6   |
| Memory pressure (>80%)          | gaudi_preferred   | Gaudi     | Gaudi   |
| Provisioning issue               | no_change         | Default   | Xeon6   |

Routing decisions are included in feedback loop results and policy
recommendations for operator visibility.

---

## Container Images

| Image                 | Containerfile            | Contents                          |
|-----------------------|--------------------------|-----------------------------------|
| stargate-api          | Containerfile            | API server (uvicorn on :8090)     |
| stargate-scanner      | Containerfile.scanner    | Scanner CLI + oc binary           |
| stargate-combined     | Containerfile.combined   | API + scanner + frontend (single) |
| stargate-frontend     | Containerfile.frontend   | React dev server (node:22-alpine) |

Production on infra01 runs three separate images — `stargate-api`,
`stargate-scanner`, and the PostgreSQL StatefulSet — built by Tekton and
deployed by digest. The combined image (`Containerfile.combined`) is a
multi-stage convenience build for single-container demos: Node 22 Alpine for
the frontend, UBI9 Python 3.11 for the backend, with the `oc` client baked in.
It is not the production image.
