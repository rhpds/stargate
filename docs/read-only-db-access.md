# Read-only database access for external review

StarGate's Postgres is the only copy of 90 days of lab evidence. The only role
that exists on it is `stargate`, which is a **superuser** — giving it to anyone
is giving them `DROP TABLE` on that copy. This role exists so a reviewer can
read the data without that.

Grant, re-apply after a migration, or rotate the password:

```bash
./scripts/grant-readonly-db.sh                     # role stargate_ro
STARGATE_RO_SECRET=alexey-ro-db \
  ./scripts/grant-readonly-db.sh alexey_ro         # a named role per reviewer
```

The script creates the role, applies `scripts/postgres/readonly_role.sql`, and
stores the password in the Secret named by `STARGATE_RO_SECRET` — default
`stargate-ro-db`, and `alexey-ro-db` for `alexey_ro`. It never prints the
password. One Secret per named role, so revoking one reviewer neither disturbs
another nor leaves two people holding the same credential.

Re-running the script **reuses** an existing Secret, so rotating a password
means deleting it first:

```bash
oc delete secret alexey-ro-db -n stargate
STARGATE_RO_SECRET=alexey-ro-db ./scripts/grant-readonly-db.sh alexey_ro
```

Only the password changes; the role is re-created with the same grants.

## What it can read

The failure/evaluation corpus and the cluster context around it — about 5 GB of
the 82 GB database:

| Table | Size | Rows | What it is |
|---|---|---|---|
| `source_events` | 919 MB | 519 k | AAP job events, stage events, external evidence |
| `evaluations` | 5.9 GB | 7.2 M | one row per rubric stage evaluated per run |
| `stages` | 765 MB | 3.4 M | stage results |
| `runs` | 432 MB | 953 k | one row per scan of one namespace |
| `scan_snapshots` | 1.0 GB | 4.7 k | per-cluster scan history |
| `pool_snapshots` | — | — | Poolboy pool state over time |
| `provisioning_snapshots` | — | — | AnarchySubject provisioning state |
| `investigations` | — | — | LLM investigations, verdicts, cost |
| `glx_*` (10 tables) | 8.7 GB | 9.9 M | GeoLux classifications, routing, hypotheses |
| `mv_*` (6 matviews) | — | — | pre-computed trends, MTTR, cluster summary |

Everything else in `public` is readable too — `adjudications`, `known_issues`,
`knowledge_entries`, `lab_mappings`, `trend_signals`, `receipts`,
`remediations`, `llm_metrics`, `aap_job_metrics`, `constraint_violations`,
`precision_digests`, `proposed_classifications`, `resolution_records`,
`event_log`, `sandbox_api_metrics`, `capacity_forecasts`, `llm_feedback`.

## What it cannot read, and why

| Table | Size | Why not |
|---|---|---|
| `evidence` | **59 GB / 146 M rows** | There is no index on `timestamp`. Every query is a 59 GB sequential scan against 128 MB of shared buffers, and our own queries already time out at 60 s. Live access would degrade the scanner, not the reviewer. Use the API or an export. |
| `rotation_credentials` | — | Credential inventory |
| `rotation_snapshots`, `rotation_tickets` | — | Credential rotation state and tickets |
| `audit_log` | — | Contains approved/executed action payloads and results |
| `notification_deliveries`, `external_tickets` | — | Slack/Jira delivery payloads and dedup keys |
| `pending_actions` | — | Queued writes with payloads |
| `mcp_calls`, `lab_remediation_config` | — | API key ids, request paths, action config |

If a reviewer genuinely needs rows from `evidence`, that is a **dump and send**,
not a grant:

```bash
oc exec -n stargate deploy/stargate-postgres -- psql -U stargate -d stargate \
  -c "\copy (select id, type, source, resource, observed, result, timestamp
             from evidence where timestamp > now() - interval '7 days') \
      to stdout with (format csv, header)" > evidence-7d.csv
```

Bound it by `id` or `timestamp` and accept that it reads the table once. Do not
point a dashboard at it.

## Guard rails on the role

Not privileges by good intentions — the role has `SELECT` and nothing else:

- `default_transaction_read_only = on` — belt and braces; a reviewer can turn
  the GUC back off and still cannot write, because no write privilege is granted.
- `statement_timeout = 60s`, `idle_in_transaction_session_timeout = 60s`.
- `work_mem = 16MB`, `temp_file_limit = 2GB` — a cartesian join spills and
  fails instead of filling the volume the app also writes to.
- Not superuser, no `CREATEDB`, no `CREATEROLE`, no `REPLICATION`, no BYPASSRLS.
- The grant is an **allowlist**. A new table is unreadable until somebody adds
  it to `readonly_role.sql`. `tests/test_readonly_role_sql.py` fails when
  `db/models.py` grows a table that is neither granted nor explicitly excluded,
  so the decision cannot be skipped silently.

**Run the grant script after the migration, not before.** The script sets
`ON_ERROR_STOP on` and revokes every table privilege before it re-grants the
allowlist, so a run against a database that is missing a granted table aborts
partway through and leaves the role with *less* access than it had — possibly
none. After a release that adds a table, the order is: roll out the app (its
startup runs `alembic upgrade head`), then re-run `scripts/grant-readonly-db.sh`.
The script is idempotent, so if the order was wrong the fix is to run it again.

## Connecting

Two permissions are needed, and the second one is the one that gets missed.

The `stargate-postgres-ingress` NetworkPolicy only admits the app's own pods, so
a reviewer's own namespace cannot reach the ClusterIP. Use a port-forward, which
goes through the kubelet and is not subject to the policy:

```bash
oc port-forward -n stargate pod/<postgres-pod> 5433:5432
psql "host=localhost port=5433 dbname=stargate user=alexey_ro sslmode=disable"
```

`oc port-forward` performs a `get pods` on the target **before** it opens the
tunnel, even when the pod name is given explicitly. With only the portforward
grant the command fails with `cannot get pods`, which reads like the grant is
missing when it is not.

| Permission | Why |
|---|---|
| `create pods/portforward` | the tunnel itself |
| `get pods`, one name via `resourceNames` | the target check every `port-forward` does first |

`get pods` must **not** be granted namespace-wide. Several deployments carry
`STARGATE_DATABASE_URL` as a literal env value — `user=stargate`, the
**superuser** — so a broad pod read hands over exactly the credential this role
exists to avoid. `resourceNames` scopes it to the postgres pod, which also means
the grant goes stale when that pod is recreated. Pin both halves with:

```bash
./scripts/refresh-readonly-portforward.sh alkazako@redhat.com alexey
```

Re-run it after any postgres rollout, node drain, or restart. Otherwise the
reviewer's tunnel starts failing with a `get pods` error that looks like a
revocation but is only a stale pod name. The script prints the exact
`oc port-forward pod/...` line to hand over; the reviewer cannot derive it
themselves, because listing pods is (deliberately) not granted.

Creating the first half by hand, if you prefer the explicit form:

```bash
oc create role stargate-portforward -n stargate --verb=create \
  --resource=pods/portforward
oc create rolebinding alexey-portforward -n stargate \
  --role=stargate-portforward --user=alkazako@redhat.com
```

**On this path the password is not the gate.** `pg_hba.conf` carries
`host all all 127.0.0.1/32 trust`, and a port-forward arrives on loopback, so a
session through the tunnel is not challenged for a password at all — measured:
`alexey_ro` logs in over loopback with an empty password. The boundary is the
RBAC grant (one pod, `get` + `create pods/portforward`), not the Secret. Treat
the password as a real credential anyway: it is what a network-routed client
would authenticate with, and it is what you rotate if that tunnel grant ever
widens.

## Revoking

```bash
oc delete rolebinding alexey-portforward -n stargate
oc delete rolebinding alexey-postgres-get -n stargate
oc delete role alexey-postgres-get -n stargate
oc delete secret alexey-ro-db -n stargate
oc exec -n stargate deploy/stargate-postgres -- psql -U stargate -d stargate -c "
  SELECT pg_terminate_backend(pid) FROM pg_stat_activity
   WHERE usename = 'alexey_ro';
  DROP OWNED BY alexey_ro;
  DROP ROLE IF EXISTS alexey_ro"
```

All of it matters, not just the database half: dropping the role while the
tunnel grant stands leaves the reviewer holding working access they can no
longer use, which is fine, but dropping the tunnel while the role and Secret
stand leaves a live credential in the namespace. Remove both.

`DROP OWNED BY` is required: `DROP ROLE` refuses while the role still holds
table privileges, and drops any objects it created (there are none — the role
has no write grant). Terminating the sessions first matters because a live
session keeps working after the drop until it disconnects.

## Notes for whoever gets the credentials

- `raw_evidence` holds real namespace names, real error text and, for some
  events, an Ansible `extra_vars` dump with **template** references to
  passwords (`gitea_password: '{{ common_password }}'`). 480 of 142,178 rows in
  the last 30 days mention a credential-shaped string; the ones sampled were
  Jinja variables and task names, not resolved secrets. Treat the column as
  untrusted anyway.
- The data is real customer lab activity for 90 days, after which it is deleted.
- Load: queries are read-only and time-limited, but this is the production
  database with 128 MB of shared buffers on a 300 Gi volume. Prefer `mv_*`
  tables and aggregates over wide scans of `evaluations`.
