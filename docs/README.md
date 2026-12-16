# StarGate Documentation

StarGate collects evidence from the RHDP estate, evaluates it against rubrics,
and says what is actually wrong. These documents are organized by what you are
trying to do, not by when they were written:

| Directory | Holds |
|---|---|
| [`operating/`](operating/) | How the platform is installed, configured, and run |
| [`intelligence/`](intelligence/) | How it decides: classification, evidence semantics, product design |
| [`agents/`](agents/) | Calling StarGate from an MCP client or Slack |
| [`strategy/`](strategy/) | Positioning, integration decisions, extraction plans |
| [`reports/`](reports/) | Dated point-in-time records, frozen as written |
| [`diagrams/`](diagrams/) | Graphviz sources and rendered SVGs |
| [`rotation-page/`](rotation-page/) | The rotation page contract, method, and rubric |

**Living versus dated.** Everything outside `reports/` is maintained in place and
is expected to match `main`. Anything in [`reports/`](reports/) is a snapshot: it
keeps the numbers it was written with, even after they go stale, and a newer
report supersedes it rather than editing it. This index covers every document —
`tests/test_docs_consistency.py` fails if one is missing.

## Start here

| If you are… | Read, in order |
|---|---|
| Standing the platform up | [Install](operating/install.md) → [Configuration](operating/configuration.md) → [Runbook](operating/runbook.md) |
| Understanding how it works | [Architecture](operating/architecture.md) → [Workflows](operating/workflows.md) → [Workflow Architecture](operating/workflow-architecture.md) → [Diagrams](operating/diagrams.md) |
| Calling it from an agent | [MCP Agent Guide](agents/stargate-mcp-agent-guide.md) → [MCP Tool Cookbook](agents/mcp-tool-cookbook.md) |
| Catching up on state | [Handoff, 9 Dec](reports/handoff-2026-12-09.md) → [Top Failures, 9 Dec](reports/top-failures-2026-12-09.md) → [Classification Roadmap](intelligence/classification-roadmap.md) |
| Reviewing the design | [Reference Architecture](operating/reference-architecture.md) → [Evidence Semantics](intelligence/evidence-observation-semantics.md) → [Production Plan](operating/stargate-production-plan.md) |

## Operating the platform

| Document | Description |
|----------|-------------|
| [Install](operating/install.md) | Installing the chart: prerequisites, images, cluster credentials, the required secret keys, oauth, verification, and what the chart deliberately does not create |
| [Architecture](operating/architecture.md) | System design, component interactions, data flow |
| [Reference Architecture](operating/reference-architecture.md) | What is running in production today (as-is, dated) |
| [Diagrams](operating/diagrams.md) | The diagram set: architecture, event workflow, identity/joins, deployment topology, collectors, event bus, outcome contracts, MCP request path, tier-3 freshness. Sources and render command in [diagrams/](diagrams/README.md) |
| [Configuration](operating/configuration.md) | Environment variables, tuning, deployment options |
| [Config Management](operating/config-management.md) | The lighter path for config changes that are not releases |
| [Config Log](operating/config-log.md) | Record of every config change, with why and how to revert |
| [Helm Reconciliation](operating/helm-reconciliation.md) | Why the production Helm release is not the source of truth, and what closing that gap would cost |
| [Helm Values Classification](operating/helm-values-classification.md) | Every chart-vs-production difference, where each belongs (core, secret, RHDP overlay), and the dead values found |
| [Runbook](operating/runbook.md) | Operational procedures, troubleshooting, common tasks |
| [Read-only DB Access](operating/read-only-db-access.md) | The review role: what it can read, what it cannot, and how to revoke it |
| [Cluster Fleet](operating/cluster-fleet.md) | The measured provisioning fleet, the scan gap, and the method |
| [Workflows](operating/workflows.md) | Step-through event flows (scan → evaluate → investigate → review), provisioning and reclamation lifecycles |
| [Workflow Architecture](operating/workflow-architecture.md) | One diagram per pipeline stage: discover, evaluate, correlate, classify, investigate, RCA, remediate, verify — with the rule that constrains each. [HTML version](operating/workflow-architecture.html) adds the gates, thresholds and env vars per stage |
| [Investigation Workflow](operating/investigation-workflow.md) | The durable investigation lifecycle, budgets, and claim semantics |
| [Production Plan](operating/stargate-production-plan.md) | Deployment architecture, scaling, monitoring |
| [Functional Alignment](operating/functional-alignment-coverage.md) | Gate-by-gate implementation, test, deployment, and promotion status |
| [Summary Refresh Release](operating/summary-refresh-release.md) | The summary-refresh release procedure and writer handoff |

## Intelligence surfaces

| Document | Description |
|----------|-------------|
| [Classification Roadmap](intelligence/classification-roadmap.md) | The measured classification errors (lifecycle counted as failure, 503 labelled unreachable, one-probe verdicts, unclassified residue, split identity, invisible indeterminate, and the label that selects the action) and the phased plan to fix them, including the remediation contract — C1 (lifecycle) implemented and bridged for 36% of reclaims; C2–C7 are plan · [Review of the top five, 10 Dec](reports/classification-roadmap-review-2026-12-10.html) |
| [Evidence Observation Semantics](intelligence/evidence-observation-semantics.md) | The tri-state evidence contract: observed / unobserved / indeterminate |
| [Capacity Forecaster Plan](intelligence/capacity-forecaster-plan.md) | The advisory forecaster: demand projection, supply evidence, and the authority gate's scope declaration |
| [Proof Lab Ecosystem](intelligence/proof-lab-ecosystem.md) | Detection-to-proven auto-remediation pipeline |
| [Frontend Redesign Plan](intelligence/frontend-redesign-plan.md) | The question-first IA: six pages, drawers, verdict banners |
| [Taxonomy Registry Gap](intelligence/taxonomy-registry-gap.md) | Proposed: one generated failure-class registry, enforced in CI (proposal) |
| [Integration Findings](intelligence/integration-findings.md) | Data source join reliability, gap analysis |

## Agent access (MCP)

| Document | Description |
|----------|-------------|
| [MCP Agent Guide](agents/stargate-mcp-agent-guide.md) | Connecting an MCP-compatible agent: auth, tools, semantics, limits |
| [MCP Tool Cookbook](agents/mcp-tool-cookbook.md) | Per-tool examples — what to ask, what each returns, worked sessions |
| [Slack App Manifest](agents/slack-app-manifest.yaml) | The Slack app definition: bot scopes, slash command, event subscriptions |

## Strategy and integration

| Document | Description |
|----------|-------------|
| [GTM Strategy](strategy/gtm-strategy.md) | Go-to-market positioning, target users, rollout |
| Pitch Kit | The 5-minute demo narrative and the numbers behind it. `strategy/pitch-kit.md`, a local draft: gitignored, not published |
| [Babylon Integration](strategy/post-summit-babylon-integration.md) | Babylon/Poolboy control plane integration |
| [OSS Extraction Plan](strategy/oss-extraction-plan.md) | Proposed: the portable core as an OSS artifact, then rhgaudi3r2 as its first consumer |
| [Investigation Ownership](strategy/investigation-ownership-case.md) | 30 days of measurements, including the numbers that argue against it |

### Cascade (decision pending)

| Document | Description |
|----------|-------------|
| [Cascade Integration Design](strategy/cascade-integration-design.md) | The OSS/proof 2×2 integration design (status note: deepfield references are historical) |
| [Cascade Shadow Validation Plan](strategy/cascade-shadow-validation-plan.md) | Shadow-subject validation plan |
| [Cascade Phase 0 Backtest](reports/cascade-backtest-2026-11.md) | The empirical results: hard gate PASS ×6, compression 46.8–84.7% |

## Point-in-time reports

Newest first. Each is frozen at the numbers it was written with; a later report
supersedes it rather than editing it.

| Document | Description |
|----------|-------------|
| [RH1 2027 Readiness Review 2026-12-16](reports/rh1-2027-provisioning-readiness-2026-12-16.html) | Revision of the 14 December review with its central verdict withdrawn: what blocks RH1 is catalog state (7 of 161 labs `ready`, 154 `planning`), not a CNV defect. The 14 pending VMIs were the dress-rehearsal scale run executed without attach networks. Two teardown defects remain, plus the Labagator/Demolition join measured both ways (20 sessions on the exact Babylon `workshop-id` chain, 44% of 1,379 assets still present after teardown; 81 of 244 by naming, 50 contradictions). Retains the 14 December text struck through, and the fix order with item 1 retired |
| [RH1 2027 Readiness Review 2026-12-14](reports/rh1-2027-provisioning-readiness-2026-12-14.html) | **Superseded 2026-12-16 — its blocking CNV verdict is withdrawn.** Why RH1 provisioning fails: one CNV defect (worker VMs created where their Multus NAD does not exist), the guest-API destroy leak, the fleet's held capacity, and the Labagator/Demolition join measured both ways — the exact Babylon `workshop-id` chain (20 sessions, 44% of 1,379 assets still present after teardown) and the naming fallback (81 of 244, 50 contradictions). Nine remediation items, each with owner and verification |
| [Top Failures 2026-12-09](reports/top-failures-2026-12-09.md) | The corrected top five: teardown and provisioning warm-up both removed. `showroom_not_reachable` falls from 955 labs to 13 — measurement, sensitivity, and reconciliation with the 8 Dec counts. [HTML version](reports/top-failures-2026-12-09.html) with charts |
| [Remediation Suggestions 2026-12-09](reports/remediation-suggestions-2026-12-09.md) | Multiple options per surviving class, each with its measurement, risk, reversibility and verification — and what not to do |
| [Absent Evidence Measurement](reports/absent-evidence-measurement.md) | How much of the observed failure rate is manufactured by evidence that was never collected: the 24-hour sample, the clustering, and the uncertainty that is a floor rather than a range |
| [Handoff (15 Dec 2026)](reports/handoff-2026-12-15.md) | Where the platform stands after the 15 December out-of-band release: two `provision-failed` QA seats that `autoDetach` never reclaimed and the LB1543 gap in today's live session, three AAP taxonomy gaps, tier-3 writes lost on two clusters, and why every AAP number moves with controller coverage |
| [Handoff (9 Dec 2026)](reports/handoff-2026-12-09.md) | Superseded: where the platform stood after the 9 December release, live digests and the open Helm reconciliation |
| [Top Failures 2026-12-08](reports/top-failures-2026-12-08.md) | Superseded: the top five failure classes ranked by labs, not events, with teardown separated from failure. [HTML version](reports/top-failures-2026-12-08.html) with charts |
| [Review and Plan (23 Nov 2026)](reports/review-2026-11-23.md) | A full static review of the tree at `b681105` with a prioritized plan. Internal: deliberately excluded from the `ask` corpus |
| [Status Update (Nov 2026)](reports/status-update-2026-11.md) | The November platform status |
| [Handoff (19 Nov 2026)](reports/handoff-2026-11-19.md) | Superseded: the November handoff, kept as history |
| [Incident Validation (Oct 2026)](reports/incident-validation-2026-10.md) | Retrospective accuracy audit: detection 4/4, attribution gaps quantified |

## Rotation page

| Document | Description |
|----------|-------------|
| [Rotation Contract](rotation-page/CONTRACT.md) | What the rotation page promises and what it refuses to claim |
| [Rotation Method](rotation-page/METHOD.md) | How rotation state is derived |
| [Rotation Rubric](rotation-page/RUBRIC.md) | Scoring rules for rotation credentials and tickets |
| [Rotation Daily Audit](rotation-page/DAILY-AUDIT.md) | The daily rotation check |
| [Rotation Evidence](rotation-page/EVIDENCE.md) | Evidence requirements for rotation claims |
