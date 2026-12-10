"""What counts as a cluster name, in one place.

`evaluations.cluster_name` is a *scope* column, not only a cluster. The
dependency and credential probes record the host they probed
(`sso.redhat.com`, `api.openshift.com`), the LLM health probe records the
gateway (`racmaas`), and the management and control-plane collectors record
their own names (`ocpv-infra01`, `babylon`, `ocp-us-east-1`). Those are
deliberate and documented where they are written — see
`collectors/dependency_health.py`:

    Results persist as evaluations (stage dependency-health) with
    cluster_name = dependency host — degradation becomes a trend through
    dashboards, MTTR, event bus, and change correlation.

So a reader who wants "lab clusters only" has to filter; the column does not
promise that every value is a cluster. This module does not change that.

What is *not* a cluster name is an unrendered Ansible expression. Measured
2026-12-10, 385 evaluations carry the literal string

    {{ virt_bastion_ansible_host | default(base_bastion_ansible_host) }}

first seen 2026-11-10 and still arriving at 2026-12-10 05:26Z. It comes from
the AAP Grafana export's `cluster` field (`parse_aap_failure`), i.e. a lab
whose AgnosticV config was not rendered before the job ran. StarGate cannot
render it, and storing it makes one lab look like a cluster of its own in
every `group by cluster_name`, including the fleet summary.

The rule is deliberately one-sided: it rejects only values that cannot be an
identifier at all. Blank stays blank, `unknown` stays `unknown`, and odd but
real names (`primary`, `bastion`, `github:agnosticv`) are left alone. That is
the lesson from `db/lab_identity.py`, where a five-character sandbox code
looked plausible and would have hidden 1,894 real evaluations. A predicate
that drops real keys fails silently; one that admits a bad key shows up in a
group-by and costs a glance.

Applied at the ORM boundary (`db.models.EvaluationRecord`), so every writer
is covered — the collectors insert `EvaluationRecord` directly rather than
going through `repository.create_evaluation`.
"""

from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger("stargate.cluster_identity")

#: Substrings that only appear in an unrendered template. A real cluster name
#: cannot contain them; a lab config that failed to render always does.
UNRENDERED_MARKERS = ("{{", "}}", "{%", "%}")

#: Values already reported, so a bad lab config logs once per process instead
#: of once per evaluation. Bounded in practice by the number of distinct bad
#: configs, which was one when this was written.
_reported: set[str] = set()


def is_unrendered_template(value: str) -> bool:
    """True when *value* is template syntax rather than a rendered name."""
    return any(marker in value for marker in UNRENDERED_MARKERS)


def sanitize_cluster_name(value: Optional[str]) -> Optional[str]:
    """Return a value safe to store as a cluster/scope name, or ``None``.

    ``None`` means "this was never a name". It is not the same as ``""``,
    which callers use for "collected, but the source did not say" — that
    distinction is preserved rather than collapsed.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)

    stripped = value.strip()
    if is_unrendered_template(stripped):
        _report(value)
        return None
    if any(ord(ch) < 32 for ch in stripped):
        _report(value)
        return None
    return stripped


def _report(value: str) -> None:
    """Log a rejected value once per distinct value per process."""
    if value in _reported:
        return
    _reported.add(value)
    logger.warning(
        "cluster_name rejected as a template or binary value: %r — the source "
        "did not render it. Stored as NULL; the lab config needs fixing "
        "upstream.", value[:120],
    )
