# OSS extraction plan: the portable core, then rhgaudi3r2

**Status:** proposal
**Owner:** StarGate
**Date:** 9 December 2026
**Motivated by:** two requests that share a path — deploy the StarGate
ecosystem into `rhgaudi3r2` (Folsom Labs, Gaudi 3 GPU + CPU), and figure out
what an OSS version of StarGate looks like. The recommendation is
**OSS first**, because the OSS artifact *is* the rhgaudi install path.

---

## 1. Why OSS-first, not rhgaudi-first

Installing today's StarGate into rhgaudi would work — the OpenShift collector
is generic and every RHDP-internal collector degrades to
`collection-unavailable` rather than crashing — but it would prove nothing
about portability and cost more than it looks:

- it drags nine dead integrations into a fresh environment,
- it creates a **third config-management story** (after the Helm drift and
  the hand-applied `oc set env` patches the config-log is full of), and
- it tests none of the install path an external user would experience.

The discipline gap that OSS fixes is already documented:
`docs/operating/helm-reconciliation.md` says the Helm release is *not* the source of
truth, because production config drifted into patches. An OSS release makes
the chart the only install path — the gap closes itself the moment someone
has to install from nothing. rhgaudi then becomes the first consumer of the
packaged artifact, which is the honest test.

## 2. Measured coupling (directory-level, 9 Dec 2026)

The collectors — the part that talks to the outside world — are **2:1
portable**:

| | LOC | |
|---|---|---|
| OpenShift scanning, cleanup, scheduler | 3,500 | generic |
| AAP, Babylon, Tekton, Sandbox API, Poolboy, Demolition, Labagator, Zerotouch, Showroom | 1,630 | RHDP-internal, one directory each |

A line-audit of the mixed packages (regex over imports, env reads, and
service-name literals, 9 Dec) puts a number on the stragglers:

| package | LOC | assessment |
|---|---|---|
| `api/` | 18,346 | mixed — routers generic, wiring internal |
| `engine/` | 17,508 | mixed — rubric/taxonomy core generic, ingestion paths internal |
| `cli/` | 5,069 | mixed — scheduler/worker generic |
| `db/` | 4,546 | mostly generic; `lab_identity` (sandbox-* conventions) is the seam |
| `events/` | 956 | generic |

**Line-audit totals (M1 spike, 9 Dec):** 46 files across the mixed packages
carry internal references — 21 in `api/`, 17 in `engine/`, 5 in `cli/`, 2 in
`db/`, 1 in `events/`. Of those, ~26 are hard `import`/module references to
the nine internal collectors (worst: `api/` at 17); the rest are env-var
wiring (~13 files, `AGNOSTICV` the most common) and name literals that M1
must triage into code, comment, or docstring. The nine "internal" collectors
split by a rule simpler than gating: **RHDP features leave the OSS repo
entirely** — sandbox_api (Babylon's sandbox API), labagator, demolition and
zerotouch are RHDP-internal services, and babylon/poolboy/showroom are
RHDP control-plane and demo-stack conventions. They move to the overlay,
not into a disabled core. The only network adapter with an OSS case is
**AAP** — a commercial product other organizations run, speaking a
standard v2 API. Tekton is a genuinely generic OSS framework, so its
adapter is a legitimate core citizen (it parses whatever pipelines exist
on the cluster). The M1 boundary is therefore thinner
than assumed: seven collectors move to the overlay, AAP is a
ship-or-overlay decision, and the tekton adapter stays.

**M1 triage (9 Dec, complete):** the full file inventory is 48 files — **40
load-bearing** (imports, env reads, or code literals), **8 cosmetic only**
(comments/docstrings, renamed at split). The load concentrates in whole
units rather than scattered edits: the dashboard routers (`ops` ×40,
`remediation` ×37, `views` ×30, `infra` ×32, `deployments`, `capacity`)
and whole RHDP-named engines (`rhdp_client`, `jira_changes`,
`github_changes`, `partner_visibility`, `stargate_qa` ×41,
`agent_evaluator` ×34) move **wholesale to the overlay**. The surgical
core edits are the remaining ~15 files (notably `api/app.py` ×27,
`api/routers/_shared.py` ×22, `engine/evidence_builder.py`,
`engine/functional_alignment.py`).

**One real gate defect found and fixed (#236):** `sandbox_api` hardcoded
the RHDP-internal service URL as its default — on a foreign cluster it
failed gracefully but noisily, retrying an internal URL every cycle. The
fix (empty default, skip, `status: disabled`, RHDP value pinned in config
first) is not the end state — the collector leaves the OSS core entirely —
but it is the mechanism: **off-able code is liftable code**. Pin config,
de-hardcode, then lift the file to the overlay at M4 with zero behavior
change. That sequence is now the pattern for all seven departing
collectors.

What is already portable in principle: the rubric evaluation engine
(YAML-driven), the failure-class taxonomy registry, the event bus and
consumers, the investigation pipeline, the LLM wiring (LiteLLM is
provider-agnostic by design), the SQLite path (the test suite runs on it),
and the whole metrics surface.

What is genuinely RHDP: the nine internal collectors, the identity
conventions in `db/lab_identity`, the internal service wiring
(AgnosticV, Launchpad, Jira, Confluence, Demolition, Labagator URLs and
tokens in the env inventory), and — decisively — this repository's history
and documentation, which are operational records of internal infrastructure.

## 3. Milestones

**M0 — decisions.** Section 5. Nothing downstream is stable until D1–D3.

**M1 — the collector plugin boundary.** The nine internal collectors move
behind a disabled-by-default boundary (an `stargate-internal` module or an
overlay image). Each is verified to degrade to *off*, not error, when its
config is absent — the AAP collector already demonstrates the pattern
(`collection-unavailable` is a monitoring state, not a crash). Straggler
internal references in `api/`/`engine/` get found here; the count above says
there will be some.

**M2 — the chart becomes the install path.** The chart installs a working
stack from zero: postgres, api, scanner, frontend, migrations, a secrets
template, sane resource defaults. The proof is migrating *this repo's own
production* to the chart — closing the `helm-reconciliation.md` gap for
real, on infra01, before any external user sees it.

**M3 — quickstart.** One kubeconfig, one LLM endpoint, SQLite or Postgres:
`helm install` on any OpenShift/k8s (or a compose file for laptop use), and
a first scan of a single cluster. Smoke-tested in CI so the install path
cannot silently rot — the same discipline `test_docs_consistency` gives the
docs.

**M4 — the repo split.** The extracted core moves to a **new public repo**;
this repository remains the RHDP deployment of it. The sync model (D4)
determines whether the RHDP side consumes the OSS chart and image directly
with internal collectors as an overlay, or vendors the core. The new repo
starts with clean history; nothing operational travels with it.

**M5 — rhgaudi3r2, first external consumer.** Installed from the chart, from
the OSS artifact, with its own kubeconfig (self-scanning to start). It
exercises the `model-endpoint-ready` rubric — already generic — against the
Gaudi inference workloads, and closes the racmaas integration gap already
on the books (no API key in the pod, noted 8 Dec). GPU/CPU capacity
reporting becomes the first genuinely new collector work, driven by a real
second environment instead of speculation.

## 4. What stays RHDP-only

The RHDP-internal service collectors (sandbox_api, labagator, demolition,
zerotouch) and the RHDP convention adapters (babylon, poolboy, showroom);
the config-log and every operational record in
`docs/`; the fleet-specific identity work (the namespace→lab_code bridge is
an RHDP convention question); GeoLux integration (its own product, its own
OSS decision); the Jira/Confluence/Slack wiring to internal instances
(generic in shape, internal in configuration).

## 5. Provisioning and lifecycle evidence without a control plane

Most installs will not have Babylon/Anarchy governors, Poolboy, or AAP. On
RHDP, those provide StarGate's lifecycle ground truth (destroy jobs →
reclamation records) and its provisioning-failure classification (Ansible
job output → source events). The OSS core needs an answer for both, and it
has one in three layers:

**Layer 1 — the core signals never needed the control plane.** Measured on
RHDP itself (8 Dec): the entire *real* failure top-5 —
`showroom_not_reachable`, `service_has_no_endpoints`, `vmi_not_running`,
`pods_not_ready` — comes from cluster evidence (routes, endpoints, VMIs,
pods) through rubrics. Scanning, evaluation, classification, and
investigation are control-plane-independent. An OSS install with nothing
but a kubeconfig gets the product's core loop.

**Layer 2 — cluster-native sources replace the control plane where it
matters.**

- *Lifecycle*: a namespace being torn down is visible **cluster-scope**
  before it and its events vanish — the `deletionTimestamp` on the
  Namespace object. Watching that produces the same reclamation-record
  contract the AAP destroy jobs feed today, with no control plane. It is
  not mined today (new, small collector work). The **evaluation-ordering
  heuristic** — pass-before-fail, never-passed-after, measured 8 Dec at 931
  labs/week — becomes the universal fallback and is already proven on RHDP
  data. RHDP keeps the authoritative control-plane truth; OSS gets
  k8s-native truth plus the heuristic.
- *Provisioning failures*: the `source_events` ingestion is
  source-agnostic by design (`source_system` + event id + error +
  failing task — any log source can feed it). OSS ships cluster-native
  adapters: Tekton pipeline failures (collector exists as a
  convention-coupled adapter) and k8s events (miner exists). Environments
  that provision by other mechanisms bring their own logs to the same
  interface.

**AAP specifically splits three ways.** The destroy-job half is already
answered above (the `deletionTimestamp` watcher replaces it as lifecycle
ground truth). The provision-failure half:

- **The taxonomy is the portable part.** Of the 28 classes, the bulk are
  workflow-generic failure shapes — playbook bugs, wait-condition
  timeouts, SSH failures, JSON decode errors, operator/CSV convergence —
  that match any Ansible-shaped automation output, not RHDP. Two or three
  encode RHDP conventions (`ocp_config_missing`'s console domain,
  `placement_pin_missing`'s selector rules) and stay in the overlay or
  get generalized. Everything learned in the 9 Dec unclassified work —
  the runner-event signal extraction, the measured patterns — ships with
  the core.
- **The API client is nearly portable.** AAP is a commercial product
  other organizations run, and the collector speaks its standard v2 API
  with a plain url+token inventory. It can ship in OSS as *the* Ansible
  Automation Platform adapter; the RHDP-specific parts are the job-name
  regex (`lb\d{4}|zt-…` lab-code extraction) and the mounted controller
  inventory, both of which become configuration.
- **Everyone without AAP** uses the source-events interface with the
  cluster-native adapters (Tekton, k8s events) as defaults.

On rhgaudi this lands as: no AAP, so runtime classification plus
k8s-native lifecycle, with provisioning-time failures remaining the
honest Layer-3 loss.

**Layer 3 — what is honestly lost.** Authoritative teardown attribution
(k8s says a namespace was deleted, not who asked or why); pre-namespace
provisioning failures (a failed install leaves nothing to scan — only the
install mechanism's own events know); and Poolboy pool/capacity projection
(replaced by generic node capacity, which the tier-1 scan already sees).

One consequence for the identity seam: the `sandbox-*` namespace
convention in `db/lab_identity` becomes a **configurable selector**
(label or regex) in the OSS core — which is the right change for RHDP
eventually too.

## 6. Decisions needed

| # | decision | recommendation |
|---|---|---|
| D1 | new public repo vs opening this one | **DECIDED (9 Dec): new repo** — this history is operational records of internal infra; a scrub is worse than a clean start |
| D2 | license | Apache-2.0 |
| D3 | what rhgaudi3r2 scans | itself first (self-scan proves the loop); Gaudi model endpoints second |
| D4 | sync model | OSS repo is upstream core; rhpds/stargate consumes it and adds the internal overlay |
| D5 | frontend in scope | yes — the dashboard is half the product's demonstrability |
| D6 | public name | **collision confirmed** for `stargate` (stargate.io, Cassandra data gateway) and `tollgate` (Go rate-limiting gateway); also ruled out: gatekeeper (OPA), lighthouse (Google), waypoint (HashiCorp), sentinel (Redis/Azure). Shortlist below; final GitHub/PyPI check at repo creation |

### D6 shortlist (9 Dec)

| candidate | why it fits | risk |
|---|---|---|
| **ReadyGate** | says exactly what the product does — a readiness gate — and speaks Kubernetes-native vocabulary (readiness probes) | plainest of the set; "gate" names are crowded |
| **Trilight** | the tri-state doctrine (red/amber/green, warn ≠ fail, unknown ≠ pass) as identity — the product's most distinctive idea | new word; needs the doctrine explained to land |
| **Drawbridge** | the gate that decides who crosses; evocative, infrastructure-flavoured | metaphor is indirect |
| **Winnow** | separating real failures from teardown noise — literally the platform's hardest-won measurement | obscure verb; pronunciation varies |
| **Verdict** | the investigation pipeline's output word; short and strong | likely contested on PyPI |
| **Portcullis** | certainly available, memorable castle-gate | hard to spell; tone choice |

Only `stargate` and `tollgate` collisions were verified by search; the rest
need a final GitHub/PyPI check at repo-creation time. The internal name
stays StarGate regardless.

## 7. Risks and honest limits

- The line-audit is regex-based, not a call graph: it counts files that
  reference internal names, not whether the reference is load-bearing. The
  46-file number is the ceiling of M1's triage work, and the ~26 import
  sites are the floor.
- M2 is the real lift. The Helm reconciliation gap is documented, dated, and
  still open; making the chart authoritative on infra01 is production work
  on a live system, scheduled like any release.
- A split repo is a permanent maintenance cost — two histories, sync
  discipline, and a boundary that will be tested by every "just one quick
  internal reference" PR.
- No estimate is attached to any milestone on purpose: M1 and M2 are
  measurable after a spike, not before.

## 8. What this is not

Not a rewrite. The core moves as-is; behavior changes are not part of
extraction. Anything that wants to behave differently gets its own PR in the
OSS repo, where it starts with a CI that installs from nothing.
