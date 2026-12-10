# StarGate MCP Agent Guide

**Talk to the platform from any agent.** StarGate exposes its intelligence
surfaces through the Model Context Protocol (MCP) — any MCP-compatible agent
(Claude, Cursor, or your own) can query live lifecycle outcomes, causal
chains, the failure taxonomy, and the proof lab; ask questions in plain
English; and review diagnoses to build the platform's knowledge base.

- **Endpoint:** `https://stargate-api.apps.ocpv-infra01.dal12.infra.demo.redhat.com/mcp/`
- **Protocol:** MCP Streamable HTTP (stateless, JSON responses)
- **Trailing slash matters:** the mounted transport answers on `/mcp/`.
  A POST to `/mcp` returns `405 Method Not Allowed`, which looks like an auth
  or config failure in most clients. Verified 2026-11-17.
- **Auth:** platform API key (`X-API-Key` header) — request one from the
  StarGate owners; never commit it to a repo or paste it in shared channels
- **Mode:** read + review. Query everything, review diagnoses, comment on
  actions. **No execution** — nothing runs on any cluster, no remediation
  is triggered, no infrastructure is touched.

---

## Connecting your agent

**Keep the key out of configs, shell history, and process lists** — put it
in an environment variable and let the config expand it:

```bash
# once, in your shell profile (~/.zshrc / ~/.bashrc):
export STARGATE_API_KEY="your-key-here"
```

Most MCP clients accept a server config with env-var expansion
(`${VAR}` is expanded by Claude Desktop and Claude Code):

```json
{
  "mcpServers": {
    "stargate": {
      "type": "http",
      "url": "https://stargate-api.apps.ocpv-infra01.dal12.infra.demo.redhat.com/mcp/",
      "headers": {
        "X-API-Key": "${STARGATE_API_KEY}"
      }
    }
  }
}
```

For Claude Code (the URL is a positional argument — older CLI versions
used an `--url` flag that no longer exists):

```bash
claude mcp add --transport http stargate \
  https://stargate-api.apps.ocpv-infra01.dal12.infra.demo.redhat.com/mcp/ \
  --header "X-API-Key: ${STARGATE_API_KEY}"
```

For clients that need a command instead of a URL, wrap it with
`mcp-remote`; the endpoint speaks standard MCP (initialize → tools/list →
tools/call). Note the stdio wrapper passes the header as a process
argument, so the env-var form matters here too:

```bash
claude mcp add stargate -- npx -y mcp-remote \
  https://stargate-api.apps.ocpv-infra01.dal12.infra.demo.redhat.com/mcp/ \
  --header "X-API-Key: ${STARGATE_API_KEY}"
```

(Thanks to community feedback on the key-handling anti-pattern and the
stale CLI syntax — both fixed here. If you find another rough edge, the
repo is public: contributions welcome.)

## The tools (29 total — 27 query, 2 review)

For per-tool examples — the questions to ask, the arguments, and real
responses from production — see the **[MCP Tool
Cookbook](mcp-tool-cookbook.md)**. The tables below are the summary.

### Query tools (read-only)

| Tool | What it answers |
|---|---|
| **ask** | Anything, in plain English — grounded answers with cited sources; says when it doesn't know |
| **query_lifecycle_outcomes** | Provision/reclamation episodes for a workload: succeeded, failed, stalled, leaked |
| **list_reclamation_artifacts** | What a dying workload left behind: namespace, leaked PVs, placement, reclamation targets |
| **get_causal_chain** | The full evidence chain for an investigation: symptom → evidence → diagnosis → action → remediation → verification |
| **query_evaluations** | Recent evaluation history for a workload |
| **get_showroom_context** | Why a showroom failed: route URL, HTTP status, ready endpoints, catalog item — from stored evidence, so it works after the sandbox is deleted |
| **get_failure_classes** | The failure taxonomy: classes, patterns, severity, remediation guidance |
| **get_failure_precision** | Which failure classes are real: volume, labs affected, and the share that self-resolve in the window — the noise metric |
| **get_session_coverage** | Planned seats vs provisioned, ready, failing and missing labs for scheduled sessions |
| **get_lab_story** | One lab's whole loop as one object: state, classification, causal chain with missing legs, pending action, confirmed knowledge |
| **get_live_labs** | What is running now: state, failure class, owner, catalog, cluster, age and idle time per lab, with fleet totals |
| **get_lab_session** | One lab's life from stored data: owner/catalog, readiness, time-to-ready, flapping, failures, evidence, teardown — the environment timeline, not user behaviour |
| **get_mcp_usage** | Who has been using the MCP surface and which tools, from the durable audit record |
| **get_fleet_divergence** | Lab families passing on one cluster while failing on another — platform vs lab |
| **get_recovery_time** | First fail → next pass per class: median, p90, max, and labs that never recovered |
| **get_evidence_completeness** | Can we diagnose what we report? Per class, the share of failing runs carrying the evidence that class needs |
| **get_failure_owners** | Who owns the failing labs, from namespace annotations, with failure counts and top classes |
| **get_proof_matrix** | Proof-lab state: which failure classes are proven (remediation vs detection), gates, cycles |
| **get_recent_episodes** | Recent lifecycle episodes across the fleet |
| **get_cluster_saturation** | Which clusters show the capacity-saturation signature (rate spike + diverse symptoms + labs failing here while passing elsewhere), with severity and remediation guidance |
| **get_known_issues** | Fleet-level rollup: which failure classes span many namespaces with one shared root cause — platform, platform-self (StarGate's own fault), or lab-family (chart/config) bugs; the "one fix kills N failures" view |
| **get_recent_changes** | GitHub PRs (merged + in review) and Jira tickets, optionally correlated to a lab's failure onset — RHDP has no formal change management, so this IS the change record |
| **get_capacity_forecast** | Advisory capacity forecast (capacity-forecast/v1): projected per-hour VM-slot/AI-core demand from the session schedule and catalog profiles vs the fleet's demonstrated supply (observed peak density). Honest coverage — demand is a lower bound while unprofiled labs exist; green requires fully-observed demand under observed supply with no fallback sessions, partial evidence is amber, and a projected deficit is red |
| **get_event_forecast** | Event-grouped capacity demand (Summit/RH1-scale): per upcoming event, per day — session count, cohort bound, and distinct-room bound |
| **list_investigations** | The review queue: unreviewed (by default) completed diagnoses with id, lab, failure class, trigger, verdict, and excerpt — the discovery half of the review workflow |
| **list_pending_actions** | The human-approval queue for proposed remediation actions: type, target, confidence, proposer, age. Deepfield-sourced actions excluded (removed Nov 16 — scores non-predictive) |
| **get_provisioning_summary** | Fleet-wide provisioning health: totals, failure rate, notable AnarchySubject states, labs with the most failed subjects |

### Review tools (opinions only — no execution)

| Tool | What it does |
|---|---|
| **review_diagnosis** | Record your agreement or disagreement with an investigation's diagnosis. Approved diagnoses are published to the versioned knowledge base, keyed by catalog item and failure class; re-approval bumps the version. Retrieval is gated separately and off in production. |
| **comment_action** | Add a comment to a pending remediation action for the approver to see. Does NOT approve, reject, or execute anything. |

## Reviewing diagnoses

When you see an investigation's diagnosis (via `get_causal_chain` or `ask`),
you can review it:

```
review_diagnosis(
    investigation_id=2114,
    approved=true,
    notes="Yes, this matches what I've seen on ocpv07 — the CNV pods
           were stuck because of the storage class mismatch."
)
```

**What happens when you approve:**
- Your review is attributed to you (hashed key ID)
- If the investigation has a root cause and remediation suggestion, it's
  published to the **knowledge base** (versioned, attributed), keyed
  `{catalog_item}:{failure_class}` — not on the ephemeral sandbox name.
  Approving the same failure class again bumps the version and retires the
  previous entry.
- Retrieval of published entries is gated separately
  (`STARGATE_GATE_KNOWLEDGE_RETRIEVAL`, **off** in production). With the gate
  off, later investigations do not look up your entry, and even with it on the
  agent prompt does not yet consume the recorded match.

**What happens when you reject:**
- The diagnosis is marked for re-examination
- It will NOT be used as reference knowledge

**What does NOT happen (ever):**
- No remediation is executed
- No cluster is touched
- No infrastructure is changed
- No approval queue item is approved

## Commenting on pending actions

When you see a pending remediation (via `get_causal_chain`), you can add
context for whoever eventually approves it:

```
comment_action(
    action_id=42,
    comment="I've seen this pattern before — the fix works but needs
             the pod to be recreated first, not just restarted."
)
```

Your comment is visible to the approver in the dashboard. It does NOT
approve, reject, or execute anything.

## Performance

The `ask` tool has three response tiers:

| Question type | Response time |
|---------------|--------------|
| Simple taxonomy lookup ("what is X?") | **Instant** (no LLM — the retrieved entry is the answer) |
| Complex questions (first ask) | **~2 seconds** (qwen3-14b synthesis with cited sources) |
| Any question asked twice | **Instant** (5-minute cache) |

The synthesis model is configurable via `STARGATE_ASK_MODEL`
(default: `qwen3-14b`).

## Example sessions

### "What happened to my lab?"

> **You:** "Did sandbox-abc123 get reclaimed, and did anything leak?"
>
> **StarGate:** "Lifecycle outcomes for sandbox-abc123: destroy-complete |
> PASS | reclaimed | AAP destroy job 12345 succeeded. Reclamation
> artifacts: namespace gone, leaked PVs: none found. [source: gap-reclaim-...]"

### "Review a diagnosis"

> **You:** "Show me the causal chain for the latest investigation"
>
> **StarGate:** (returns the full chain with diagnosis and verdict)
>
> **You:** "review_diagnosis for that investigation — approved, this
>            matches what I've seen"
>
> **StarGate:** "Review recorded: APPROVED. Published to knowledge base
>                as sandbox-xyz:teardown_stuck v1. Future investigations
>                will reference this diagnosis."

### "What's the platform's health?"

> **You:** "What is the StarGate platform?"
>
> **StarGate:** "StarGate is a lifecycle intelligence platform for the
>                Red Hat Demo Platform (RHDP). It monitors lab environments
>                across multiple OpenShift clusters... [source: doc:platform-overview]"

## Answer semantics (what the platform guarantees)

- **Grounded answers**: the `ask` tool answers only from retrieved platform
  context and cites its sources (`[source: ...]`). When the context does not
  answer the question, it says what is missing — it does not guess.
- **Evidence discipline**: lifecycle outcomes distinguish *observed* from
  *unobserved*; a PASS reclamation outcome means an explicit destroy-job
  success or corroborated disappearance, never an inference. A FAILED
  destroy is a finding, not staleness.
- **Provenance**: causal chains are complete only when a verification eval
  proved resolution; `missing_legs` reports exactly what is not yet proven.
- **Review attribution**: your reviews are recorded with your hashed key ID;
  knowledge entries show who confirmed them.

## Security model

1. **API key required** — constant-time comparison, per-key rate limit
   (60 requests/minute), 401/429 otherwise. Per-user keys available via
   `STARGATE_ADDITIONAL_API_KEYS`. Store in your agent's secret store.
2. **Read + review, never execute** — query tools are read-only. Review
   tools write opinions to the feedback and knowledge tables only. There
   is NO tool that executes anything, touches a cluster, or triggers
   remediation. The execution boundary (dashboard approval + GeoLux
   precheck + gated executor) is unchanged.
3. **Audited** — every MCP request is logged (method, tool, hashed key id)
   in the platform logs; reviews are attributed; abuse is traceable.
4. **Transport** — TLS via the OpenShift route; the `/mcp` path bypasses
   the browser OAuth flow (agents have no cookies) and relies solely on
   the API key. Request bodies are capped at 4 MiB.
5. **Data exposure** — tools return operational data (namespaces, failure
   classes, messages). oc-based outputs pass the platform's redaction
   layer. Do not paste answers containing sandbox names into public
   channels if your event's naming is sensitive.

## Limitations (honest)

- `ask` synthesis uses the platform's production LLM (metered under
  `mcp-ask`, model: qwen3-14b); if the LLM is unreachable, you still get
  the retrieved context without synthesis.
- The knowledge corpus covers the failure taxonomy plus the indexed
  docs tree (workflows, architecture, configuration, runbook, the RHDP
  Confluence RCA record — post-mortems, troubleshooting guides, incident
  write-ups — and the incident-window validation study). It does not
  include every historical investigation; ask `get_causal_chain` for
  those.
- Rate limits are per-key and shared across your agent's sessions.
- MCP sessions are stateless: every call is independent; there is no
  conversation memory server-side (your agent holds the conversation).
- Review tools require the investigation to have a root_cause to publish
  to the knowledge base; investigations without a diagnosis are recorded
  but not published.

## Getting a key

Ask the StarGate owners for a platform API key. Keys are rotated by
re-deploying the `stargate-secrets` Secret; if you suspect a key has
leaked, report it immediately — the rate limit bounds scraping but does
not prevent data reads with a valid key.

## Troubleshooting

| Problem | Likely cause | Fix |
|---------|-------------|-----|
| 401 Unauthorized | Missing or wrong API key | Check the `X-API-Key` header |
| 405 Method Not Allowed | Wrong path (no trailing slash) | Use `/mcp/` not `/mcp` |
| 429 Too Many Requests | Rate limit (60/min) | Wait 60 seconds |
| Empty answer from `ask` | Question didn't match any context | Try naming a workload, failure class, or asking about provisioning/reclamation/proofs |
| Slow first answer | LLM synthesis in progress | Normal — ~2 seconds; cached on repeat |
| "already reviewed" | Investigation was previously approved | This is correct behavior — the review is already published |
| "no root_cause" on review | Investigation has no diagnosis | The review is recorded but nothing is published to the knowledge base |
