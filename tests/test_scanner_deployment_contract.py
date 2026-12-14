import math
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

#: Per-namespace tier-3 wall cost, measured on the live scheduler 2026-12-14
#: (p50 gap between `runs` rows on ocpv02 = 9.9 s, one `oc` probe set and one
#: evaluation per namespace). It is the constant the cadence arithmetic turns
#: on: a batch of B namespaces costs about B x this.
MEASURED_C_SECONDS = 9.9

#: ocpv02 is the cluster the 2 h target is measured against — 634 live
#: namespaces on 2026-12-14, six times the next largest.
LARGEST_CLUSTER_NAMESPACES = 634

#: `STARGATE_TIER3_FRESHNESS_TARGET_SECONDS` default; `/health` calls a cluster
#: stale above it.
TARGET_SWEEP_SECONDS = 7200


def test_dedicated_scheduler_persists_without_duplicate_babylon_owner():
    template = (ROOT / "deploy/helm/stargate/templates/scanner.yaml").read_text()

    assert '"--api-url"' in template
    assert '"--no-babylon"' in template
    assert "STARGATE_ADMIN_API_KEY" in template
    assert "key: admin-api-key" in template


def test_scheduler_credentials_are_secret_references():
    template = (ROOT / "deploy/helm/stargate/templates/scanner.yaml").read_text()

    assert "STARGATE_SANDBOX_API_TOKEN" in template
    assert "key: sandbox-api-token" in template
    assert "STARGATE_SANDBOX_API_TOKEN\n              value:" not in template
    assert template.count("key: admin-api-key") == 2


def test_infra01_namespace_refresh_fits_in_investigation_window():
    """Tier 3 has to refresh a namespace inside the investigation window, and
    it has to be on its own thread or the interval is not the cadence: inside
    the tick, `tick + tier1` dominates and 600 s bought a 2.5 h sweep."""
    values = (ROOT / "deploy/helm/stargate/values-infra01.yaml").read_text()

    tier3 = int(re.search(r"^\s*tier3:\s*(\d+)", values, re.M).group(1))
    assert tier3 <= 600, "namespace refresh must fit inside the investigation window"
    assert "tier3Independent: true" in values, "the interval is not the cadence without this"

    batch = int(re.search(r"^\s*batch:\s*(\d+)", values, re.M).group(1))

    # The cadence is `max(tier3, batch x c)`, so a batch that costs less than the
    # interval hands the cadence to the interval and makes every cluster
    # collect `tier3 / batch` namespaces per interval no matter how much CPU
    # the pod has. That is what happened on 2026-12-14: c fell to ~9.9 s, a
    # 25-namespace batch became 248 s, and raising the CPU limit 5 -> 12 moved
    # throttling from 42.1% to 3.0% without moving ocpv02's sweep at all.
    #
    # Note the trap this assertion exists to catch: `ceil(N/batch) x batch x c`
    # alone says 25 namespaces is a 6,435 s sweep, comfortably inside the
    # target, while the interval actually makes it 26 x 300 s = 7,800 s. The
    # floor is the whole question, so it is computed from both terms.
    batch_seconds = batch * MEASURED_C_SECONDS
    cadence = max(tier3, batch_seconds)
    sweep = math.ceil(LARGEST_CLUSTER_NAMESPACES / batch) * cadence
    assert sweep <= TARGET_SWEEP_SECONDS, (
        f"a {batch}-namespace batch costs {batch_seconds:.0f}s at "
        f"c={MEASURED_C_SECONDS}s, so the cadence is {cadence:.0f}s — "
        f"{'the interval, not the batch' if cadence == tier3 else 'the batch'} "
        f"— and {LARGEST_CLUSTER_NAMESPACES} namespaces sweep in {sweep:.0f}s, "
        f"over the {TARGET_SWEEP_SECONDS}s tier-3 freshness target. The batch "
        "has to outlast the interval before CPU headroom buys any throughput."
    )


def test_default_values_match_the_production_cadence():
    """values.yaml is what a plain `helm install` gets; it must not be the
    slower configuration that `values-infra01.yaml` had to override."""
    values = (ROOT / "deploy/helm/stargate/values.yaml").read_text()

    tier3 = int(re.search(r"^\s*tier3:\s*(\d+)", values, re.M).group(1))
    assert tier3 <= 600
    assert "tier3Independent: true" in values

    # The scheduler's CPU limit is part of the cadence model, not a sizing
    # preference: tier 3's per-namespace cost is a CPU budget, and the five
    # clusters the 5-CPU limit was sized for became eight. Measured 2026-12-14:
    # 42.1% of CFS periods throttled at 5. Never go below that floor again —
    # the throttle counter is what turns into a 2.2 h sweep.
    scanner = values.split("\nscanner:\n", 1)[1].split("\nbabylonWorker:\n", 1)[0]
    assert scanner, "the scanner block moved; this assertion is now blind"
    limits_cpu = int(
        re.search(r'^\s*limits:\s*\n\s*cpu:\s*"(\d+)"', scanner, re.M).group(1)
    )
    assert limits_cpu >= 5, "the scheduler is throttled below this ceiling"
