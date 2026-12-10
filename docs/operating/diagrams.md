# StarGate — diagrams

Canonical, renderable diagrams. Every diagram is Graphviz DOT in
[`docs/diagrams/`](../diagrams/), rendered to a committed SVG that GitHub and
Confluence both display. The `.dot` file is the source of truth — edit it, then
regenerate:

```sh
cd frontend && npm run diagrams
```

`docs/operating/architecture.md`, `docs/operating/workflows.md` and `docs/operating/workflow-architecture.md`
embed the same SVGs; this file holds the full set at a coarser grain, plus the
subsystems that are not stages of the failure pipeline.

---

## 1. Architecture

![StarGate fleet architecture — sources, collection, engine, surfaces, consumers](../diagrams/fleet-architecture.svg)

**Boundary:** StarGate holds a read-only `cluster-reader` credential and never
reads Secrets. Credential verification is an external, time-boxed audit that
posts counts and hashes only.

---

## 2. Event workflow — detect → classify → investigate → verify

![Event workflow — detect, classify, investigate, adjudicate, remediate, verify](../diagrams/event-workflow.svg)

---

## 3. Identity and joins

The three identifiers that make cross-source questions possible — and the
reason lab-level features need `lab_code` rather than run namespace.

![Identity and joins — guid to namespace to run to evidence to evaluation](../diagrams/identity-joins.svg)

**Join keys:** `lab_code` (property), `run_id` (scan), `evidence.run_id`
(observations), `credential sha256[:16]` (values, never stored), `guid`
(provisioning identity).

---

## 4. Deployment topology

![Deployment topology — namespace stargate on infra01](../diagrams/deployment.svg)

**Where the write path is:** the API is the only writer. Collectors hand
normalized evidence to `POST /runs/{id}/stages/{stage}/evidence`; nothing in
`collectors/` opens a database session. `stargate-postgres` is a single PVC and
the only stateful component. The scheduled jobs (`stargate-scheduler`,
`stargate-babylon-worker`) poll clusters; `stargate-beat` and `stargate-worker`
are present at zero replicas and are not part of a release.

---

## 5. Collectors — one flow per source family

The stage diagrams draw "collectors" as a box. They are nine read-only
collectors with different clocks, different credentials, and different failure
modes, and none of them writes to the database directly.

![Collectors — workload cluster tiers, OpenShift probes, control-plane REST collectors, and the self-observation jobs](../diagrams/collectors.svg)

**Reader, not writer.** Every collector ends at `normalized evidence`
(`CollectedEvidence`, tri-state keys) which travels the API write path. The two
exceptions are also read-only but write their own tables through the API:
`credential_health.py` (expiry and `days_left` for every kubeconfig and HTTP
target) and `rotation_sync.py` (Jira issues aggregated into provider buckets).

**Why the OpenShift probes exist.** `oc get` proves a Route exists and is
admitted; it cannot prove the application answers. `probe_route_health.py`
fetches the route once and records `health_endpoint_returns_200` as
`True`/`False`/unobserved. `probe_nested_api.py` does the same one layer down,
probing the nested cluster's own `/readyz` on 6443 — the only observation that
does not need credentials StarGate does not have. Both are the difference
between `INDETERMINATE` and a real answer; see
[evidence-observation-semantics.md](../intelligence/evidence-observation-semantics.md).

**`collectors/tekton/pipeline_simulator.py` is not a collector.** It runs the
SDF pipeline in-process against fixtures, with no cluster and no API server.

---

## 6. Event bus and consumers

The write path waits for nobody. That sentence is the whole design, and the
diagram is what it costs.

![Event bus — emit, nanoagent pipeline, synchronous persist, off-thread dispatch to five consumers](../diagrams/event-bus.svg)

**Two different guarantees.** The event row in `source_events` is written on the
caller's thread, before dispatch — so an event that was emitted is always
queryable. Delivery to Slack, GeoLux, a webhook, the log and the investigation
consumer is a `ThreadPoolExecutor` with 2 workers; when 500 deliveries are
already in flight the bus increments `dispatch_dropped` and skips *that*
forwarding. The event is still persisted. That asymmetry is deliberate: on 2 Dec
three `cluster-health` evaluations were lost because `/runs/.../evaluate` waited
on a GeoLux 429 retry.

**Nanoagents are free.** `filter → correlate → triage → impact` are pure
functions with no LLM. Anything they drop is persisted with `filtered = true`
rather than discarded, so "we chose not to look at this" is auditable.

**Retries belong to the consumer.** `_retry_after_seconds(exc)` honours 429 and
5xx back-off; the bus does not retry on the consumer's behalf and does not hold
the caller while it happens.

---

## 7. Outcome contracts — provisioning and reclamation

`contracts/outcome_contracts.py` is where tri-state evidence becomes a bounded
vocabulary. Two resolvers, two closed enums, one rule: observed failure wins,
and everything unobserved is `INDETERMINATE` rather than `False`.

![Outcome contracts — tri-state evidence keys resolved into ProvisionOutcome and ReclamationOutcome](../diagrams/outcome-contracts.svg)

**Disappearance is not a verdict.** `RECLAIMED` requires either an explicit
destroy-job success or the full corroborated set — subject gone *and* namespace
gone *and* PVs observed released. A manually deleted namespace proves nothing
about the destroy job, so it resolves to `INDETERMINATE`, not success. `gone`
plus `pvs_released == False` is `RESOURCE_LEAK`, which is the only outcome that
says "the workload is gone but we still own something".

**Order matters.** `controller_lag` is checked before `stalled`, because a
`Ready=False` condition from a previous generation cannot be trusted to mean a
stall. That ordering is tested in the babylon worker and mirrored here.

**Versions are part of the contract.** `provisioning-outcome/v1` and
`reclamation-outcome/v1` are exported so DeepField can version-match rather than
guess at a vocabulary change.

---

## 8. MCP request path

`api/mcp_server.py` exposes the platform's read surfaces to any agent over
Streamable HTTP at `/mcp`. It is stateless — any replica serves any call.

![MCP request path — agent to oauth route to API key to stateless MCP server to read-only tools to the database](../diagrams/mcp-request-path.svg)

**Read-only by construction.** No tool mutates. There is no remediation, no
executor, no write verb on the surface. `oc_read` is not exposed here at all:
the MCP surface answers from StarGate's own tables, the scan snapshot, the
knowledge base and GitHub.

**The REST path is a sibling, not a parent.** Both read the same PostgreSQL; the
REST API is the write path, MCP is the query path.

**Answers are bounded.** Tool results are JSON-capped at 20 000 characters so a
wide query cannot blow an agent's context. `ask()` is the one natural-language
tool — grounded in live data with cited sources, and it says when it does not
know rather than synthesising.

See [stargate-mcp-agent-guide.md](../agents/stargate-mcp-agent-guide.md) and
[mcp-tool-cookbook.md](../agents/mcp-tool-cookbook.md) for the tool catalog.

---

## 9. Tier-3 freshness — "has every lab been looked at recently"

`/health`'s `scanners` component comes from the cluster-scan snapshot, which
answers a different question: *is tier 1 alive*. `api/tier3_freshness.py`
answers the expensive one, per namespace.

![Tier-3 freshness — live namespace set, max started_at per namespace, per-cluster sweep age, published gauges and the warning threshold](../diagrams/tier3-freshness.svg)

**The definition, and why it is phrased that way.**

```
sweep_age(cluster) = now - (last tier-3 run of the stalest live namespace)
```

**Three choices, each one preventing an inversion.**

- *Live set from the snapshot, not every namespace in `runs`.* A destroyed
  namespace stops counting the moment the next snapshot lands, instead of
  keeping the minimum alive until its last run falls out of retention.
- *No time cutoff on the runs query.* An earlier version looked back 24 h, which
  made a lab swept three days ago indistinguishable from one never touched — the
  worse the outage, the quieter the alert. Retention is the floor instead.
- *`unobserved` is `None`, never `0`.* A missing inventory call is missing data,
  not full coverage.

**Shipped dark.** `stargate_tier3_unobserved_namespaces` exists and is measured
but no alert rule uses it — a new signal is watched against real fleet traffic
before a threshold is allowed to page anyone.
