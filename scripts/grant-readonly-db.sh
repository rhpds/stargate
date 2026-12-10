#!/usr/bin/env bash
# Create (or re-apply) the read-only Postgres role used for external review of
# StarGate data, and store its password in a Secret.
#
#   ./scripts/grant-readonly-db.sh [role-name]
#
# Defaults: role stargate_ro, namespace stargate, secret stargate-ro-db.
# Override with STARGATE_NAMESPACE / STARGATE_RO_SECRET.
#
# The password is generated once and reused on re-runs; it is never printed and
# never appears in argv (it goes to psql on stdin).
#
# Revoking: see docs/operating/read-only-db-access.md.

set -euo pipefail

ROLE="${1:-stargate_ro}"
NAMESPACE="${STARGATE_NAMESPACE:-stargate}"
SECRET="${STARGATE_RO_SECRET:-stargate-ro-db}"
HERE="$(cd "$(dirname "$0")" && pwd)"

POD=$(oc get pods -n "$NAMESPACE" -l app=stargate-postgres \
        -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
if [ -z "$POD" ]; then
    echo "error: no stargate-postgres pod in namespace $NAMESPACE" >&2
    exit 1
fi

if oc get secret "$SECRET" -n "$NAMESPACE" >/dev/null 2>&1; then
    echo "reusing the password already in secret/$SECRET"
    PW=$(oc get secret "$SECRET" -n "$NAMESPACE" -o jsonpath='{.data.password}' | base64 -d)
    NEW_SECRET=0
else
    PW=$(head -c 48 /dev/urandom | base64 | tr -d '/+=\n' | head -c 32)
    NEW_SECRET=1
fi

{
    printf "\\\\set ro_role '%s'\n" "$ROLE"
    printf "\\\\set ro_password '%s'\n" "$PW"
    cat "$HERE/postgres/readonly_role.sql"
} | oc exec -i -n "$NAMESPACE" "$POD" -- psql -U stargate -d stargate -f -

if [ "$NEW_SECRET" = "1" ]; then
    oc create secret generic "$SECRET" -n "$NAMESPACE" --from-literal=password="$PW" >/dev/null
    echo "password stored in secret/$SECRET (key: password)"
else
    echo "secret/$SECRET unchanged"
fi
unset PW

cat <<EOF

Role '$ROLE' is in place. Connection details:

  host      stargate-postgres.$NAMESPACE.svc.cluster.local
  port      5432
  database  stargate
  user      $ROLE
  password  oc get secret $SECRET -n $NAMESPACE -o jsonpath='{.data.password}' | base64 -d

The NetworkPolicy only admits the app's own pods, so reach it from a local
port-forward rather than from another namespace. That grant alone is not
enough: `oc port-forward` also does a `get pods` on the target before it opens
the tunnel, pinned per pod name by

  ./scripts/refresh-readonly-portforward.sh <user> <prefix>

which prints the exact `oc port-forward pod/...` line to hand over.

Read-only, 60s statement timeout, no access to evidence/ or the credential
tables. See docs/operating/read-only-db-access.md.
EOF
