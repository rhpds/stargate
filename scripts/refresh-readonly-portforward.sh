#!/usr/bin/env bash
# Let a named reviewer reach the database through a port-forward.
#
#   ./scripts/refresh-readonly-portforward.sh alkazako@redhat.com [alexey]
#
# Two permissions are needed, and the second one is not obvious:
#
#   create pods/portforward   the tunnel itself
#   get    pods               `oc port-forward` resolves and checks the target
#                             pod before it opens the tunnel, even when the name
#                             is given explicitly
#
# `get pods` cannot be granted namespace-wide: several StarGate deployments
# carry STARGATE_DATABASE_URL as a literal env value, so a broad pod read hands
# over the postgres superuser password. The grant is therefore scoped to a
# single pod name with RBAC `resourceNames`, which means it has to be re-pinned
# whenever the postgres pod is recreated — after a rollout, a node drain, or a
# restart. This script does that; re-running it is safe at any time.
#
# The other half, role/stargate-portforward (create pods/portforward), is
# documented in docs/operating/read-only-db-access.md and is not touched here.

set -euo pipefail

USER_NAME="${1:?usage: $0 <user> [prefix]}"
NAMESPACE="${STARGATE_NAMESPACE:-stargate}"
PREFIX="${2:-$(printf '%s' "${USER_NAME%%@*}" | tr 'A-Z' 'a-z' | tr -cd 'a-z0-9-')}"

POD=$(oc get pods -n "$NAMESPACE" -l app=stargate-postgres \
        -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
if [ -z "$POD" ]; then
    echo "error: no stargate-postgres pod in namespace $NAMESPACE" >&2
    exit 1
fi

ROLE="${PREFIX}-postgres-get"
BINDING="${PREFIX}-postgres-get"

oc apply -f - <<EOF
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: ${ROLE}
  namespace: ${NAMESPACE}
  labels:
    app.kubernetes.io/part-of: stargate
    stargate.io/purpose: readonly-review
rules:
  - apiGroups: [""]
    resources: ["pods"]
    resourceNames: ["${POD}"]
    verbs: ["get"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: ${BINDING}
  namespace: ${NAMESPACE}
  labels:
    app.kubernetes.io/part-of: stargate
    stargate.io/purpose: readonly-review
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: ${ROLE}
subjects:
  - apiGroup: rbac.authorization.k8s.io
    kind: User
    name: ${USER_NAME}
EOF

echo "pinned role/${ROLE} to pod/${POD} for ${USER_NAME}"
echo
echo "Hand the reviewer this, and nothing else:"
echo
echo "  oc port-forward -n ${NAMESPACE} pod/${POD} 5433:5432"
echo
echo "Re-run this script after the postgres pod is recreated; the pod name in"
echo "the pinned role goes stale and the tunnel fails with 'cannot get pods'."
