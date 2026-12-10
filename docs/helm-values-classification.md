# Helm values classification: the 43 differences, and where each one belongs

`docs/helm-reconciliation.md` measured the gap between the chart and production
as of 2026-11-21 and recommended posture (c): *make the chart correct for fresh
installs; never blind-upgrade production*. This document is the execution of
that recommendation's values half. It classifies every difference found by
rendering the chart with `values-infra01.yaml` and diffing the result against
the live Deployments, and it records which differences are now gone.

Measured 2026-12-09 against production at api build 367 / scanner
`14fea1f0…`, by rendering and diffing the full pod templates (not just env).

## Method

```
helm template stargate deploy/helm/stargate -f deploy/helm/stargate/values-infra01.yaml
oc get deploy <name> -n stargate -o json      # for each of the five
```

Compare container `image`, `imagePullPolicy`, `command`/`args`, `resources`,
`env` (name, value, secret ref), `volumeMounts`, probes, volumes, and
serviceAccountName. `tests/test_helm_values_fidelity.py` pins the file-level
properties so the next drift fails in CI rather than in a document.

## The 30 live-only env vars

These were set on the live API and absent from the rendered chart. The
disposition column is the decision, not a description.

### Core — belongs to StarGate wherever it runs

| Variable | Live value | Why it is core |
|---|---|---|
| `STARGATE_LLM_MODEL` | `llama-scout-17b` | classifier model; every install names its own |
| `STARGATE_AGENT_MODEL` | `claude-sonnet-4-6` | investigation model |
| `STARGATE_AUTO_INVESTIGATE` | `true` | whether investigations run unattended |
| `STARGATE_INVESTIGATE_MAX_ANOMALOUS_PER_DAY` | `200` | spend control, not site policy |
| `STARGATE_ADJUDICATION_ENABLED` | `true` | quality adjudication of classifications |
| `STARGATE_ADJUDICATION_JUDGE` | `llama-scout-17b` | judge model |
| `STARGATE_ADJUDICATION_REVIEWERS` | `granite-3-2-8b-instruct,qwen3-14b` | reviewer panel |
| `STARGATE_ADJUDICATION_DAILY_LIMIT` | `20` | spend control |
| `STARGATE_DRY_RUN` | `true` | **safety**: nothing is executed |
| `STARGATE_EXECUTION_TARGET` | `test` | **safety**: execution namespace class |
| `STARGATE_MEMORY_DIAGNOSTICS` | `true` | in-product memory instrumentation |
| `STARGATE_GITHUB_REPOS` | the four AgnosticV/AgnosticD repos | knowledge corpus scope |
| `STARGATE_JIRA_EMAIL` | operator address | Jira attribution |
| `STARGATE_API_KEY_LABELS` | JSON map of key prefix → person | audit labelling |
| `MALLOC_ARENA_MAX` | `2` | glibc arena cap; the API's RSS is arena-bound |

### Secret references — the chart names the key, never the value

| Variable | Secret key |
|---|---|
| `STARGATE_ADDITIONAL_API_KEYS` | `additional-api-keys` |
| `STARGATE_READONLY_API_KEYS` | `readonly-api-keys` |
| `STARGATE_LLM_HEALTH_TARGETS` | `llm-health-targets` |
| `STARGATE_GEOLUX_API_KEY` | `geolux-api-key` |
| `STARGATE_AAP_EVENT0_PASS` | `aap-event0-pass` |
| `STARGATE_AGNOSTICV_TOKEN` | `github-token` (second name, same key — live does this) |

These were the reason `extraEnv` had to exist. The old `api.env` was a literal
map, and a map cannot express `valueFrom.secretKeyRef`.

### RHDP overlay — leaves the OSS core at M4

| Variable | Live value | Leaves because |
|---|---|---|
| `STARGATE_AAP_EVENT0_URL` | `https://event0.apps.ocpv-infra01…` | AAP controller behind the RHDP deployment |
| `STARGATE_AAP_EVENT0_USER` | `monitor` | same |
| `STARGATE_DEMOLITION_URL` | `http://coordinator-api.demolition-prod.svc:8000/api/v1` | Demolition collector departs |
| `STARGATE_LABAGATOR_URL` | `http://labagator-backend.labagator-prod.svc:8080/api/v1` | Labagator collector departs |
| `STARGATE_SANDBOX_API_METRICS_URL` | `http://sandbox-api.babylon-sandbox-api.svc:8080/metrics` | Sandbox-API collector departs |
| `STARGATE_GEOLUX_URL` | `http://geolux-geolux.geolux.svc:8091` | GeoLux is an RHDP delivery bus |
| `STARGATE_ROTATION_SYNC_ENABLED` | `true` | RHDP credential-rotation dashboard |
| `STARGATE_ROTATION_LINKS` | JSON list of Google Drive/Sheets links | same, and the links are RHDP-internal |

They stay in `values-infra01.yaml` because fidelity is the goal of this PR.
`tests/test_helm_values_fidelity.py` asserts they never appear in the base
`values.yaml` and that everything below the overlay marker in the infra01 file
is in the overlay set — so the M4 move is a move, not a hunt.

## The 8 chart-only and 5 changed values

| Case | Difference | Disposition |
|---|---|---|
| 6 × `STARGATE_GATE_*` | chart renders `false`; live leaves five unset and sets `source_ingestion=true` | **changed**: `values-infra01.yaml` now sets `SOURCE_INGESTION: "true"`. The other five equal the code default (`False`), so they are identical in effect and stay as the chart's explicit safe default. |
| `STARGATE_JIRA_PROJECT` / `STARGATE_JIRA_ISSUE_TYPE` | chart `""` / `Task`; live unset | identical to code defaults; kept |
| `STARGATE_INVESTIGATE_MAX_PER_DAY` | chart `200`, live `400` | **changed** to 400 |
| `STARGATE_LITELLM_URL` | chart `https://litellm.example.com/...`, live the maas gateway | **changed** |
| `STARGATE_JIRA_URL` | chart `""`, live `https://redhat.atlassian.net` | **changed** |
| `STARGATE_CORS_ORIGINS` | chart default reached `http://localhost:3000` *by accident* (`""` fell through `default`) | **made explicit**: the value is written out, so it can no longer drift when someone "fixes" the empty string |

## Dead configuration found along the way

These were **in both values files and rendered into nothing**. They are worse
than missing values: they read as configuration.

| Key | Reality | Fix |
|---|---|---|
| `STARGATE_DB_SIZE_BUDGET_GB` | in `values.yaml`, `values-infra01.yaml`; no template rendered it | added to `api.yaml` (default 60, the code default) |
| `STARGATE_SCAN_SNAPSHOT_RETENTION_DAYS` | same; `api/app.py` reads it, nothing set it | added to `api.yaml` (default 7) |
| `STARGATE_SCAN_SNAPSHOT_CLEANUP_BATCH` | same | added to `api.yaml` (default 1000) |
| `STARGATE_DATABASE_URL` | `values.yaml` placeholder; template hard-codes the URL from `POSTGRES_PASSWORD` | removed from `values.yaml` — pointing at an external database is not supported by this chart, and the placeholder implied it was |
| `oauth.cookieSecret` | in both values files; no template read it. The two oauth-proxies mount `stargate-oauth-cookie` and nothing created it | `oauth.yaml` renders it, `cookieSecretExisting` references a hand-made one |

`tests/test_helm_values_fidelity.py::test_every_api_env_key_is_referenced_by_a_template`
now fails if an `api.env` key is not consumed by a template.

## What a fresh install was missing

`helm template` printed a Deployment and Kubernetes refused to start it. The
chart mounted secrets it never created, and no test rendered the chart, so
nothing caught it for four months. Three of them:

| Mounted by | Secret | Was | Now |
|---|---|---|---|
| API, scheduler, Babylon worker — **non-optional** | `stargate-kubeconfigs` | existed only because `deploy-infra01.sh` created it | `kubeconfigs.yaml` renders it from `secrets.kubeconfigs.clusters`, or references `existingSecret`, and refuses to render with neither |
| both oauth-proxies — **non-optional** | `stargate-oauth-cookie` | created by hand on infra01 on 2026-07-17 | `oauth.yaml` renders it from `oauth.cookieSecret`, or accepts `cookieSecretExisting`, and refuses to render an enabled proxy with neither |
| the API mounts it `optional: true` | `stargate-aap-controllers` | RHDP-only, absent elsewhere | unchanged: optional is correct here |

And the keys inside `stargate-secrets`: the chart now fails the render when
`postgres-password`, `admin-api-key` or `litellm-api-key` has no value, instead
of letting Kube refuse to start the pods. The scheduler's `sandbox-api-token`
ref is `optional: true` because nothing rendered that key and only the RHDP
sandbox API needs it — `_resolve_lab_names` already returns early without it.

The fleet also has one source of truth now: `scanner.clusters` when set,
otherwise the keys of `secrets.kubeconfigs.clusters` (`stargate.scannerClusters`
helper). A cluster named in `scanner.clusters` with no credential fails the
render — it would otherwise be scanned as empty, which reads like a quiet fleet.

`tests/test_helm_install_path.py` renders the chart for real, and CI installs
helm so it cannot skip.

## Structural drift fixed in the same pass

| Thing | Was | Now |
|---|---|---|
| scheduler `command` | all flags in `command` | `command` + `args`, matching live |
| fleet in the scheduler env | a fourth hand-maintained copy (`STARGATE_CLUSTERS` JSON map) | **derived** from `scanner.clusters` in the template |
| `imagePullPolicy` | omitted on scheduler, frontend, both oauth-proxies | `Always` everywhere the live pods use it; postgres keeps `IfNotPresent` |
| postgres | no `PGDATA`, no pull policy | `PGDATA=/var/lib/postgresql/data/pgdata`, `IfNotPresent` |
| PVC | 40Gi | 80Gi in values, live **300Gi** since 2026-11-30 — the patch is a rejected shrink, so the value is deliberately left low until the Secret is un-deletable |
| duplicate `stargate-frontend` ServiceAccount | rendered twice, the second pointing at a Route that does not exist | once |
| oauth-proxy | no skip-auth | `--skip-auth-regex=^/mcp` (live has it; MCP clients otherwise get login redirects) |
| `stargate-secrets` | chart rendered three of the eleven keys | gated on `secrets.create`, `false` on infra01 |
| scheduler probes | absent from the chart | `STARGATE_NESTED_API_PROBE`, `STARGATE_ROUTE_PROBE`, `STARGATE_ROUTE_PROBE_TIMEOUT` as values |
| babylon scope | absent from the chart | `babylonWorker.clusters` (live: five clusters) and `workshopProvisionNamespaces` |
| images | api and scanner pinned to the previous release | current digests (api build 367, scanner `14fea1f0…`) |

## What a rendered chart still does not match

Stated so nobody reads the table above as "the chart is faithful now".

1. **Ten env entries that live does not carry.** Six gates, two Jira defaults,
   two snapshot settings. Every value equals the code default, so behaviour is
   identical — but an `helm upgrade` would still add ten env entries and roll
   the pods. That is the cost of a chart that states its safety defaults.
2. **`optional: true` on the Jira, GitHub and sandbox token refs.** Live
   requires them; the chart lets a pod start without them. Deliberate: a fresh
   install should not fail to boot because nobody configured Jira yet, and the
   sandbox token is RHDP-only — the scheduler skips lab-name resolution without
   it rather than refusing to start.
3. **`protocol: TCP` on ports.** The API server defaults it, so the rendered
   object and the live object differ textually and not semantically.
4. **Not described by the chart at all:** the `allow-from-*` /
   `allow-geolux-to-postgres` NetworkPolicies, `Role`/`RoleBinding
   stargate-scanner-portforward`, and the eight extra keys in
   `stargate-secrets`. A chart upgrade will not touch them. The two Secrets the
   pod *cannot* start without are now described, and referenced rather than
   rendered on infra01 (`secrets.kubeconfigs.existingSecret`,
   `oauth.cookieSecretExisting`), so an upgrade cannot rewrite them.
5. **`babylonWorker.clusters` is five clusters while the scheduler scans eight.**
   Live predates the ocpv01/02/04 onboarding. Copying the live value preserves
   the gap; widening it changes collection volume and is an operator decision.

## What this changes in practice

Nothing on infra01 today. No release is scheduled for this change: the chart is
not what deployed the running pods, and posture (c) says never blind-upgrade
production. The value is that a fresh install — starting with rhgaudi3r2 — now
gets a chart that renders a working deployment instead of a `routes.frontend
must be set` error and a June image.
