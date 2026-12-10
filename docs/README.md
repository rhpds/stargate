# StarGate Documentation

## Operating the platform

| Document | Description |
|----------|-------------|
| [Install](install.md) | Installing the chart: prerequisites, images, cluster credentials, the required secret keys, oauth, verification, and what the chart deliberately does not create |
| [Architecture](architecture.md) | System design, component interactions, data flow |
| [Reference Architecture](reference-architecture.md) | What is running in production today (as-is, dated) |
| [Diagrams](diagrams.md) | The full diagram set: architecture, event workflow, identity/joins, deployment topology, collectors, event bus, outcome contracts, MCP request path, tier-3 freshness. Sources and render command in [diagrams/](diagrams/README.md) |
| [Configuration](configuration.md) | Environment variables, tuning, deployment options |
| [Config Management](config-management.md) | The lighter path for config changes that are not releases |
| [Config Log](config-log.md) | Record of every config change, with why and how to revert |
| [Helm Reconciliation](helm-reconciliation.md) | Why the production Helm release is not the source of truth, and what closing that gap would cost |
| [Helm Values Classification](helm-values-classification.md) | Every chart-vs-production difference, where each belongs (core, secret, RHDP overlay), and the dead values found |
| [Runbook](runbook.md) | Operational procedures, troubleshooting, common tasks |
| [Read-only DB Access](read-only-db-access.md) | The review role: what it can read, what it cannot, and how to revoke it |
| [Cluster Fleet](cluster-fleet.md) | The measured provisioning fleet, the scan gap, and the method |
| [Top Failures 2026-12-09](top-failures-2026-12-09.md) | The corrected top five: teardown and provisioning warm-up both removed. `showroom_not_reachable` falls from 955 labs to 13 — measurement, sensitivity, and reconciliation with the 8 Dec counts. [HTML version](top-failures-2026-12-09.html) with charts |
| [Remediation Suggestions 2026-12-09](remediation-suggestions-2026-12-09.md) | Multiple options per surviving class, each with its measurement, risk, reversibility and verification — and what not to do |
| [Top Failures 2026-12-08](top-failures-2026-12-08.md) | Superseded: the top five failure classes ranked by labs, not events, with teardown separated from failure. [HTML version](top-failures-2026-12-08.html) with charts |
| [Absent Evidence Measurement](absent-evidence-measurement.md) | How much of the observed failure rate is manufactured by evidence that was never collected: the 24-hour sample, the clustering, and the uncertainty that is a floor rather than a range |
| [Classification Roadmap](classification-roadmap.md) | The measured classification errors (lifecycle counted as failure, 503 labelled unreachable, one-probe verdicts, unclassified residue, split identity, invisible indeterminate, and the label that selects the action) and the phased plan to fix them, including the remediation contract — C1 (lifecycle) implemented and bridged for 36% of reclaims; C2–C7 are plan · [Review of the top five, 10 Dec](classification-roadmap-review-2026-12-10.html) |
| [Workflows](workflows.md) | Step-through event flows (scan → evaluate → investigate → review), provisioning and reclamation lifecycles |
| [Workflow Architecture](workflow-architecture.md) | One diagram per pipeline stage: discover, evaluate, correlate, classify, investigate, RCA, remediate, verify — with the rule that constrains each. [HTML version](workflow-architecture.html) adds the gates, thresholds and env vars per stage |
| [Investigation Workflow](investigation-workflow.md) | The durable investigation lifecycle, budgets, and claim semantics |
| [Production Plan](stargate-production-plan.md) | Deployment architecture, scaling, monitoring |

## Intelligence surfaces

| Document | Description |
|----------|-------------|
| [Capacity Forecaster Plan](capacity-forecaster-plan.md) | The advisory forecaster: demand projection, supply evidence, and the authority gate's scope declaration |
| [Proof Lab Ecosystem](proof-lab-ecosystem.md) | Detection-to-proven auto-remediation pipeline |
| [Functional Alignment](functional-alignment-coverage.md) | Gate-by-gate implementation, test, deployment, and promotion status |
| [Frontend Redesign Plan](frontend-redesign-plan.md) | The question-first IA: six pages, drawers, verdict banners |
| [Investigation Ownership](investigation-ownership-case.md) | 30 days of measurements, including the numbers that argue against it |

## Agent access (MCP)

| Document | Description |
|----------|-------------|
| [MCP Agent Guide](stargate-mcp-agent-guide.md) | Connecting an MCP-compatible agent: auth, tools, semantics, limits |
| [MCP Tool Cookbook](mcp-tool-cookbook.md) | Per-tool examples — what to ask, what each returns, worked sessions |

## Cascade (decision pending)

| Document | Description |
|----------|-------------|
| [Cascade Integration Design](cascade-integration-design.md) | The OSS/proof 2×2 integration design (status note: deepfield references are historical) |
| [Cascade Shadow Validation Plan](cascade-shadow-validation-plan.md) | Shadow-subject validation plan |
| [Cascade Phase 0 Backtest](cascade-backtest-2026-11.md) | The empirical results: hard gate PASS ×6, compression 46.8–84.7% |

## Integration & strategy

| Document | Description |
|----------|-------------|
| [GTM Strategy](gtm-strategy.md) | Go-to-market positioning, target users, rollout |
| [Pitch Kit](pitch-kit.md) | The 5-minute demo narrative and the numbers behind it |
| [Babylon Integration](post-summit-babylon-integration.md) | Babylon/Poolboy control plane integration |
| [Integration Findings](integration-findings.md) | Data source join reliability, gap analysis |
| [Evidence Observation Semantics](evidence-observation-semantics.md) | The tri-state evidence contract: observed / unobserved / indeterminate |
| [Taxonomy Registry Gap](taxonomy-registry-gap.md) | Proposed: one generated failure-class registry, enforced in CI (proposal) |
| [OSS Extraction Plan](oss-extraction-plan.md) | Proposed: the portable core as an OSS artifact, then rhgaudi3r2 as its first consumer |

## Rotation page

| Document | Description |
|----------|-------------|
| [Rotation Contract](rotation-page/CONTRACT.md) | What the rotation page promises and what it refuses to claim |
| [Rotation Method](rotation-page/METHOD.md) | How rotation state is derived |
| [Rotation Rubric](rotation-page/RUBRIC.md) | Scoring rules for rotation credentials and tickets |
| [Rotation Daily Audit](rotation-page/DAILY-AUDIT.md) | The daily rotation check |
| [Rotation Evidence](rotation-page/EVIDENCE.md) | Evidence requirements for rotation claims |

## Point-in-time reports

| Document | Description |
|----------|-------------|
| [Incident Validation (Oct 2026)](incident-validation-2026-10.md) | Retrospective accuracy audit: detection 4/4, attribution gaps quantified |
| [Status Update (Nov 2026)](status-update-2026-11.md) | The November platform status |
| [Summary Refresh Release](summary-refresh-release.md) | The summary-refresh release procedure and writer handoff |
| [Handoff (9 Dec 2026)](handoff-2026-12-09.md) | Where the platform stands after the 9 December release: live digests, the open Helm reconciliation, and the next work in order |
| [Handoff (19 Nov 2026)](handoff-2026-11-19.md) | Superseded: the November handoff, kept as history |
