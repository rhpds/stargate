"""StarGate scheduler — manages distributed cluster workers with staggered offsets.

Spawns one worker per cluster in separate threads. Each worker runs on its own
schedule with a time offset so they never hit the API server simultaneously.

Usage:
  # Run all workers with default settings
  python3 -m cli.scheduler

  # With API persistence
  python3 -m cli.scheduler --api-url http://localhost:8090

  # Custom intervals
  python3 -m cli.scheduler --api-url http://localhost:8090 --tier1 300 --tier2 900 --tier3 3600

  # Subset of clusters
  python3 -m cli.scheduler --api-url http://localhost:8090 --clusters ocpv06,ocpv07,ocpv08
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from cli.worker import ClusterWorker
from cli.scan import CLUSTERS
from cli.kubeconfigs import canonical_name, resolve_kubeconfig

logger = logging.getLogger("stargate.scheduler")


def select_clusters(registry: Dict[str, str], requested: str = "") -> tuple:
    """Pick the clusters to start, and name the requested ones the registry lacks.

    ``--clusters`` *defines* the set; it is no longer intersected with the
    registry. The intersection was the bug: the Deployment hardcoded
    ``--clusters ocpv05,...`` while ``STARGATE_CLUSTERS`` carried
    ``ocpv06-09``, so the result was quietly four clusters, ``ocpv03`` was never
    started, and 47 live labs went unscored for 18 days while the scheduler
    reported a healthy cycle. "Four of the five names you asked for matched" is
    not a healthy cycle, and an intersection can never be larger than its
    smallest input.

    A requested name the registry does not carry is still started, with its
    canonical kubeconfig name, and returned in ``unknown`` so the caller can
    say the registry and the command line disagree. That is how a new cluster
    gets added without editing two places in lockstep: the scheduler tries it
    and logs the missing credential by path.
    """
    if not requested:
        return dict(registry), []

    selected: Dict[str, str] = {}
    for name in (n.strip() for n in requested.split(",")):
        if not name or name in selected:
            continue
        selected[name] = registry.get(name) or canonical_name(name)

    unknown = sorted(name for name in selected if name not in registry)
    return selected, unknown


class WorkerThread:
    """Wraps a ClusterWorker in a thread with offset scheduling."""

    def __init__(
        self,
        worker: ClusterWorker,
        offset_seconds: float,
        tier3_independent: bool = False,
    ):
        self.worker = worker
        self.offset = offset_seconds
        self.tier3_independent = tier3_independent
        self.thread: Optional[threading.Thread] = None
        self.tier3_thread: Optional[threading.Thread] = None
        self.running = False
        self.last_result: Optional[Dict] = None
        # Unix time of the last successful tick. This is what the snapshot
        # carries as `scanned_at`, and what separates "quiet" from "gone".
        self.last_tick_at: float = 0.0
        self.error_count = 0
        self.tick_count = 0
        self.tier3_count = 0
        self._last_cadence_warning = 0.0

    # A cadence warning is a standing condition, not an event: say it once per
    # half hour instead of on every tick.
    CADENCE_WARNING_INTERVAL = 1800

    def start(self):
        self.running = True
        self.thread = threading.Thread(
            target=self._run,
            name=f"worker-{self.worker.state.name}",
            daemon=True,
        )
        self.thread.start()
        if self.tier3_independent:
            self.tier3_thread = threading.Thread(
                target=self._run_tier3,
                name=f"worker-{self.worker.state.name}-t3",
                daemon=True,
            )
            self.tier3_thread.start()

    def stop(self):
        self.running = False

    def _run(self):
        # Initial offset — stagger startup
        if self.offset > 0:
            time.sleep(self.offset)

        # First tick: run Tier 1+2 immediately, defer Tier 3 to second tick
        self.worker.state.last_node_scan = 0
        self.worker.state.last_pod_scan = 0
        self.worker.state.last_ns_scan = time.time()

        while self.running:
            started = time.time()
            try:
                self.last_result = self.worker.tick()
                if self.tier3_independent and self.worker.last_tier3_result:
                    # Tier 3 runs elsewhere now; keep the tick result shaped the
                    # same way so the dashboard's NS column and the history
                    # writer do not go blank.
                    self.last_result["namespaces"] = self.worker.last_tier3_result
                self.tick_count += 1
                self.last_tick_at = time.time()
                self.error_count = 0
            except Exception as e:
                self.error_count += 1
                self.last_result = {
                    "cluster": self.worker.state.name,
                    "error": str(e),
                    "error_count": self.error_count,
                }
                # The attempt completed, so staleness keeps meaning "this loop
                # stopped running" rather than "the last few attempts failed".
                # A failing thread already shows up as an error verdict.
                self.last_tick_at = time.time()
                # Exponential backoff on errors: 30s, 60s, 120s, max 300s
                backoff = min(30 * (2 ** (self.error_count - 1)), 300)
                time.sleep(backoff)
                continue

            self._report_cadence(time.time() - started)

            # Sleep until next tier 1 interval
            time.sleep(self.worker.TIER1_INTERVAL)

    def _run_tier3(self):
        """Run tier-3 batches on their own schedule, outside the tick loop.

        `tick(); sleep(TIER1_INTERVAL)` makes a batch's cadence
        `tick_duration + TIER1_INTERVAL`, so a cheaper batch cannot shorten it —
        measured 2026-11-23: halving per-namespace cost moved ocpv07 from 1,084 s
        to 744 s, of which 300 s was the sleep. Here the cadence is the batch
        plus whatever is needed to reach `TIER3_INTERVAL`, i.e.
        `max(TIER3_INTERVAL, batch_duration)`.

        The first batch waits for the tier-1 tick to land, so a cluster is never
        hit by a node scan and a namespace batch at the same instant.
        """
        if self.offset > 0:
            time.sleep(self.offset)

        waited = 0.0
        while self.running and self.tick_count == 0 and waited < 120:
            time.sleep(5)
            waited += 5

        while self.running:
            started = time.time()
            try:
                self.worker.run_tier3_batch()
                self.tier3_count += 1
            except Exception as e:
                # run_tier3_batch already logs and returns the error; this
                # catches the impossible case so the thread cannot die.
                logger.error("Tier 3 thread for %s failed: %s", self.worker.state.name, e)
                time.sleep(60)
                continue

            time.sleep(tier3_sleep(self.worker.TIER3_INTERVAL, time.time() - started))

    def _report_cadence(self, tick_duration: float):
        """Say so when a tick overruns the tier-1 interval.

        The loop runs one tick, then sleeps `TIER1_INTERVAL`, so tier 1 — node
        metrics — actually refreshes every `tick_duration + TIER1_INTERVAL`.
        A tier-3 batch is part of that tick, and it is not cheap: measured on
        the live scheduler, ocpv06/07 tick every ~811-847s against a configured
        300s, a 2.7-2.8x deviation, with the startup banner still promising
        "Tier 1 (nodes): every 300s". Nothing reported the difference, so the
        only way to notice was to count dashboard ticks against the pod's age.
        """
        warn = cadence_warning(
            self.worker.state.name,
            tick_duration,
            self.worker.TIER1_INTERVAL,
            self.worker.TIER3_BATCH_SIZE,
        )
        if not warn:
            return
        now = time.time()
        if now - self._last_cadence_warning < self.CADENCE_WARNING_INTERVAL:
            return
        self._last_cadence_warning = now
        logger.warning("%s", warn)


def tier3_sleep(interval: float, batch_duration: float) -> float:
    """Seconds to wait before the next independent tier-3 batch.

    The cadence is `max(interval, batch_duration)`: a batch that overruns its
    interval is followed immediately by the next one rather than accumulating
    debt. Never negative, because `time.sleep` would raise.
    """
    return max(0.0, interval - batch_duration)


#: Share of sandbox namespaces with a pod off its happy path that marks a
#: cluster ``warning``. Ten percent is the point where a demo platform stops
#: looking like isolated bad luck: a user landing in that cluster has a
#: meaningful chance of hitting a broken lab.
SANDBOX_FAILING_SHARE_WARNING = 0.10


def cluster_snapshot_status(
    avg_cpu: float = 0,
    hot_nodes: int = 0,
    vms_per_node: float = 0,
    crashloops: int = 0,
    tick_error: Optional[str] = None,
    sandbox_active: int = 0,
    sandbox_failing: int = 0,
) -> tuple:
    """Grade one cluster from a single tier-1 tick.

    Returns ``(status, issues)`` where status is ``healthy``, ``warning``,
    ``critical`` or ``error``.

    Capacity pressure is a *warning*, never a failure: avg CPU above 70%, any
    hot node, or more than 50 VMs per node is ordinary load on a demo platform,
    and treating it as unhealthy made the fleet alert fire in 64% of hourly
    samples during the week to 2026-11-30.

    Pod health is also a *warning*, for the same reason. A crashlooping showroom
    or a tenth of the sandbox namespaces with a pod off its happy path is a
    real problem an operator should look at, but it is not availability loss:
    paging on it would train the reader to ignore the page. So these signals
    raise a cluster to ``warning`` and never past it — a capacity ``critical``
    stays ``critical``.

    Before this, ``crashloops`` appended an issue but never touched ``status``,
    and the failing-namespace share was not passed in at all. A cluster with a
    crashlooping showroom and 40% of its labs failing graded ``healthy``, which
    is how ocpv09 shipped to the dashboard as healthy while reporting
    ``sandbox_crashloop: 1``.

    A tick that raised carries no node or pod data, so every threshold computes
    to zero and the cluster would grade ``healthy``. That is the inversion this
    function exists to prevent — an unreachable cluster reported as fine — so
    ``error`` outranks whatever the zeroes would have produced.
    """
    if tick_error:
        return "error", [f"scan error: {tick_error}"[:200]]

    status = "healthy"
    issues = []

    def raise_to(level: str) -> None:
        """Raise ``status`` to ``level`` unless it is already more severe."""
        nonlocal status
        if level == "warning" and status == "healthy":
            status = "warning"

    if avg_cpu and avg_cpu > 80:
        status = "critical"
        issues.append(f"avg CPU {avg_cpu}%")
    elif avg_cpu and avg_cpu > 70:
        raise_to("warning")
    if hot_nodes > 0:
        raise_to("warning")
        issues.append(f"{hot_nodes} nodes >80% CPU")
    if vms_per_node > 50:
        raise_to("warning")
        issues.append(f"{vms_per_node} VMs/node (threshold: 50)")
    if crashloops > 0:
        raise_to("warning")
        issues.append(f"{crashloops} showroom CrashLoopBackOff")
    if sandbox_active > 0 and sandbox_failing > 0:
        failing_share = sandbox_failing / sandbox_active
        if failing_share >= SANDBOX_FAILING_SHARE_WARNING:
            raise_to("warning")
            issues.append(
                f"{sandbox_failing}/{sandbox_active} labs failing "
                f"({failing_share * 100:.0f}%)"
            )
    return status, issues


def scan_verdict(result: Dict) -> tuple:
    """Grade one worker's last tick result as ``(status, issues)``.

    One function decides this, so the scan-history files, the gauge published
    from them and the dashboard cannot disagree about what a cluster is.

    Two error shapes reach here and both mean "we could not scan":

    - ``result["error"]`` — an exception escaped ``tick()`` (``WorkerThread._run``
      stores that dict as ``last_result``).
    - ``result["nodes"]["error"]`` — ``_tier1_nodes`` caught the failure and
      returned it in place of the metrics.

    Missing both, a failed read computes to zero CPU, zero hot nodes and zero
    VMs per node, which ``cluster_snapshot_status`` grades ``healthy``. That
    inversion is the whole reason this exists.
    """
    if not result:
        return "error", ["no scan result"]

    nodes = result.get("nodes") or {}
    pods = result.get("pods") or {}
    compute_nodes = nodes.get("compute_nodes", 1) or 1
    total_vms = pods.get("total_vms", 0)

    return cluster_snapshot_status(
        avg_cpu=nodes.get("avg_cpu", 0),
        hot_nodes=nodes.get("hot_nodes", 0),
        vms_per_node=round(total_vms / compute_nodes, 1) if compute_nodes else 0,
        crashloops=pods.get("crashloops", 0),
        tick_error=result.get("error") or nodes.get("error"),
        sandbox_active=pods.get("sandbox_active", 0),
        sandbox_failing=pods.get("sandbox_failing", 0),
    )


def scan_row(wt) -> Dict:
    """One cluster's row for a scan-history snapshot.

    ``scanned_at`` is the time of the last completed tick, not the time this
    file was written. They diverge exactly when a cluster stops scanning: the
    writer keeps re-emitting the last result it has, so the write time says
    "now" while the data is hours old. The age of ``scanned_at`` is the only
    signal that still moves for a dead thread, and the snapshot is the only
    thing the API has when the scheduler is gone entirely.
    """
    r = wt.last_result
    nodes = r.get("nodes") or {}
    pods = r.get("pods") or {}

    compute_nodes = nodes.get("compute_nodes", 1) or 1
    total_vms = pods.get("total_vms", 0)
    sandbox_active = pods.get("sandbox_active", 0)
    sandbox_failing = pods.get("sandbox_failing", 0)
    avg_cpu = nodes.get("avg_cpu", 0)
    vms_per_node = round(total_vms / compute_nodes, 1) if compute_nodes else 0

    status, issues = scan_verdict(r)

    health_rate = 0
    if sandbox_active > 0:
        health_rate = round((sandbox_active - sandbox_failing) / sandbox_active * 100, 1)

    scanned_at = r.get("timestamp")
    if wt.last_tick_at:
        scanned_at = datetime.fromtimestamp(wt.last_tick_at, tz=timezone.utc).isoformat()

    return {
        "cluster": wt.worker.state.name,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "scanned_at": scanned_at,
        "nodes": nodes.get("total_nodes", 0),
        "compute_nodes": compute_nodes,
        "avg_cpu_pct": avg_cpu,
        "hot_nodes": nodes.get("hot_nodes", 0),
        "sandbox_active": sandbox_active,
        "sandbox_failing": sandbox_failing,
        "sandbox_crashloop": pods.get("crashloops", 0),
        "total_vms": total_vms,
        "ocp4_cluster_labs": pods.get("ocp4_labs", 0),
        "vms_per_node": vms_per_node,
        "health_rate": health_rate,
        "dns_warnings": 0,
        "status": status,
        "issues": issues,
        "new_failures": pods.get("new_failures", [])[:10],
        "recovered": pods.get("recovered", [])[:10],
        "all_sandbox_namespaces": list(getattr(wt.worker.state, "all_sandbox_namespaces", [])),
        # Inventory coverage. Tier 3's rotation is pod-derived, so a lab whose
        # workloads are all stopped is never a candidate; these three carry
        # how many such namespaces exist so the API can tell "not scanned"
        # apart from "nothing to scan". `None` means the lookup failed — which
        # is not the same as zero, and must not be published as if it were.
        "lab_namespaces": pods.get("lab_namespaces"),
        "unobserved_namespaces": pods.get("unobserved_namespaces"),
        "unobserved_sample": pods.get("unobserved_sample"),
    }


def cadence_warning(
    cluster: str,
    tick_duration: float,
    tier1_interval: float,
    batch_size: int = 0,
) -> Optional[str]:
    """Return a message when the tick loop cannot honour the tier-1 interval.

    Pure so it can be tested without a thread, a cluster, or a subprocess.
    """
    if tier1_interval <= 0:
        return None
    period = tick_duration + tier1_interval
    # 1.5x is the point where "every 5 minutes" is closer to "every 8-9", which
    # changes what a staleness threshold means. Below that it is jitter.
    if period <= tier1_interval * 1.5:
        return None
    return (
        f"{cluster}: tick took {tick_duration:.0f}s, so tier 1 runs every "
        f"~{period:.0f}s instead of {tier1_interval:.0f}s "
        f"({period / tier1_interval:.1f}x). Tier 3 collection is inside this "
        f"tick (batch of {batch_size} namespaces)."
    )


class Scheduler:
    """Manages multiple cluster workers with staggered scheduling."""

    STAGGER_SECONDS = 30  # offset between cluster scans
    SCAN_SAVE_INTERVAL = 300  # write scan-history file every 5 minutes

    def __init__(
        self,
        clusters: Dict[str, str],
        api_url: Optional[str] = None,
        tier1: int = 300,
        tier2: int = 300,
        tier3: int = 300,
        tier3_batch: int = 150,
        include_babylon: bool = True,
        tier3_independent: bool = False,
    ):
        self.workers: List[WorkerThread] = []
        self._shutdown = threading.Event()
        self._include_babylon = include_babylon
        self._babylon_running = False
        self._babylon_result = None

        for i, (name, kubeconfig) in enumerate(clusters.items()):
            kc_path = resolve_kubeconfig(name, kubeconfig)
            if not kc_path.exists():
                # Loud, not silent: a revoked or missing token used to drop a
                # cluster without a trace (found live 2026-11-16).
                logger.error(
                    "Cluster %s has no kubeconfig (looked for %s) — not scanned",
                    name, kc_path,
                )
                continue
            if kc_path.name != kubeconfig:
                logger.warning(
                    "Cluster %s resolved to legacy kubeconfig %s (configured: %s)",
                    name, kc_path.name, kubeconfig,
                )

            worker = ClusterWorker(name, kubeconfig, api_url)
            worker.TIER1_INTERVAL = tier1
            worker.TIER2_INTERVAL = tier2
            worker.TIER3_INTERVAL = tier3
            worker.TIER3_BATCH_SIZE = tier3_batch
            worker.TIER3_INDEPENDENT = tier3_independent

            offset = i * self.STAGGER_SECONDS
            self.workers.append(
                WorkerThread(worker, offset, tier3_independent=tier3_independent)
            )

    def start(self):
        """Start all workers including Babylon control plane."""
        available = []
        unavailable = []

        for wt in self.workers:
            if wt.worker.is_available():
                wt.start()
                available.append(wt.worker.state.name)
            else:
                logger.error(
                    "Cluster %s is configured but not reachable (%s) — not scanned",
                    wt.worker.state.name, wt.worker._kc_path,
                )
                unavailable.append(wt.worker.state.name)

        if self._include_babylon:
            self._babylon_thread = threading.Thread(
                target=self._run_babylon_worker,
                name="worker-babylon",
                daemon=True,
            )
            self._babylon_running = True
            self._babylon_thread.start()
            available.append("babylon-control-plane")

        # Start scan-history writer
        self._history_thread = threading.Thread(
            target=self._run_history_writer,
            name="worker-history",
            daemon=True,
        )
        self._history_thread.start()

        return available, unavailable

    def _run_babylon_worker(self):
        """Run Babylon control plane collection on its own schedule."""
        import os
        kc = str(resolve_kubeconfig("ocp-us-east-1"))
        if not os.path.exists(kc):
            logger.warning("Babylon worker disabled: no control-plane kubeconfig at %s", kc)
            return

        # Initial offset — let cluster workers start first
        time.sleep(self.STAGGER_SECONDS * len(self.workers))

        from cli.babylon_worker import run_collection
        while self._babylon_running:
            try:
                self._babylon_result = run_collection()
            except Exception as e:
                self._babylon_result = {"error": str(e)}
            # Run every 3 minutes
            time.sleep(180)

    def _run_history_writer(self):
        """Periodically write scan-history files from live worker data."""
        time.sleep(60)  # wait for first ticks to complete

        history_dir = Path(__file__).parent.parent / "scan-history"
        history_dir.mkdir(exist_ok=True)

        while not self._shutdown.is_set():
            scan_data = []
            for wt in self.workers:
                if wt.tick_count == 0 or not wt.last_result:
                    continue
                scan_data.append(scan_row(wt))

            if scan_data:
                ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
                scan_file = history_dir / f"scan-{ts}.json"
                scan_file.write_text(json.dumps(scan_data, indent=2))

                # Persist to database (extracted + logged: this path sat
                # silently dead in production for months — scan_snapshots
                # had zero rows — because the deployments lacked the DB URL
                # and the failure was swallowed. Found Nov 12 2026.)
                _persist_scan_snapshot(scan_data)

            self._shutdown.wait(self.SCAN_SAVE_INTERVAL)

    def stop(self):
        """Stop all workers."""
        for wt in self.workers:
            wt.stop()
        self._babylon_running = False
        self._shutdown.set()

    def wait(self):
        """Block until shutdown signal."""
        self._shutdown.wait()

    def status(self) -> List[Dict]:
        """Get current status of all workers."""
        results = []
        for wt in self.workers:
            status = {
                "cluster": wt.worker.state.name,
                "ticks": wt.tick_count,
                "errors": wt.error_count,
                "offset": wt.offset,
                "running": wt.running,
            }

            if wt.last_result:
                nodes = wt.last_result.get("nodes", {})
                pods = wt.last_result.get("pods", {})
                ns = wt.last_result.get("namespaces", {})

                status["avg_cpu"] = nodes.get("avg_cpu", 0)
                status["hot_nodes"] = nodes.get("hot_nodes", 0)
                status["node_status"] = nodes.get("status", "unknown")
                status["verdict"], status["issues"] = scan_verdict(wt.last_result)
                status["vms"] = pods.get("total_vms", 0)
                status["vms_per_node"] = pods.get("vms_per_node", 0)
                status["crashloops"] = pods.get("crashloops", 0)
                status["new_failures"] = len(pods.get("new_failures", []))
                status["recovered"] = len(pods.get("recovered", []))
                status["ns_scanned"] = ns.get("total_scanned", 0)
                status["ns_total"] = ns.get("total_available", 0)

            results.append(status)
        return results

    def format_dashboard(self) -> str:
        """Format a dashboard view of all workers."""
        lines = [
            f"StarGate Scheduler — {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
            "",
            f"{'Cluster':<14} {'Status':<10} {'Ticks':>5} {'CPU':>5} {'Hot':>4} {'VMs':>5} {'VM/N':>5} {'Crash':>5} {'New':>4} {'Rec':>4} {'NS':>8}",
            "-" * 85,
        ]

        for s in self.status():
            # The verdict, not the node-load status. A failed read has no node
            # status to report and used to render as an idle green cluster.
            if not s.get("running"):
                status_str = "STOPPED"
            else:
                status_str = s.get("verdict") or "pending"

            icon = (
                "🔴" if status_str in ("critical", "error")
                else "🟡" if status_str == "warning"
                else "🟢" if status_str == "healthy"
                else "⚪"
            )

            ns_str = f"{s.get('ns_scanned', 0)}/{s.get('ns_total', 0)}"

            lines.append(
                f"{icon} {s['cluster']:<12} {status_str:<10} "
                f"{s.get('ticks', 0):>5} "
                f"{s.get('avg_cpu', 0):>4.0f}% "
                f"{s.get('hot_nodes', 0):>4} "
                f"{s.get('vms', 0):>5} "
                f"{s.get('vms_per_node', 0):>5.0f} "
                f"{s.get('crashloops', 0):>5} "
                f"{s.get('new_failures', 0):>4} "
                f"{s.get('recovered', 0):>4} "
                f"{ns_str:>8}"
            )

        # Babylon control plane status
        if hasattr(self, '_babylon_result') and self._babylon_result:
            br = self._babylon_result
            if "error" not in br:
                pools = br.get("pools", {})
                prov = br.get("provisioning", {})
                summit = prov.get("summit_2026", {})
                lines.append("")
                lines.append("Babylon Control Plane:")
                lines.append(
                    f"  Pools: {pools.get('total_pools', 0)} total, "
                    f"{len(pools.get('exhausted', []))} exhausted, "
                    f"{len(pools.get('low', []))} low"
                )
                lines.append(
                    f"  Provisioning: {prov.get('total', 0)} subjects, "
                    f"{prov.get('started', 0)} started, "
                    f"{prov.get('failed', 0)} failed ({prov.get('failure_rate', 0)}%)"
                )
                if summit.get("total", 0) > 0:
                    lines.append(
                        f"  Summit 2026: {summit['total']} subjects, "
                        f"{summit['started']} started, "
                        f"{summit['failed']} failed"
                    )

        return "\n".join(lines)



def _persist_scan_snapshot(scan_data) -> bool:
    """Persist one cluster-scan snapshot to the database.

    Returns True on success. Failures LOG at warning level and return
    False — never raise, never pass silently: this exact path sat dead
    in production (scan_snapshots empty, no database URL on the
    scheduler deployment, `except: pass` hiding it) until Nov 12 2026.
    """
    import logging
    db = None
    try:
        from db.database import get_db
        from db import repository
        db = next(get_db())
        repository.save_scan_snapshot(db, "cluster_scan", scan_data)
        return True
    except Exception as exc:
        logging.getLogger("stargate.scheduler").warning(
            "scan snapshot DB persist failed: %s", exc)
        return False
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass


def build_parser() -> argparse.ArgumentParser:
    """The CLI surface, separate from `main` so a test can parse without running."""
    parser = argparse.ArgumentParser(
        prog="stargate-scheduler",
        description="StarGate distributed cluster scanner",
    )
    parser.add_argument("--api-url", help="StarGate API URL for persistence")
    parser.add_argument("--clusters", help="Comma-separated cluster names (default: all)")
    parser.add_argument("--tier1", type=int, default=300, help="Tier 1 interval (node metrics, default 300s)")
    parser.add_argument("--tier2", type=int, default=900, help="Tier 2 interval (pod delta, default 900s)")
    parser.add_argument("--tier3", type=int, default=3600, help="Tier 3 interval (namespace evidence, default 3600s)")
    parser.add_argument("--batch", type=int, default=5, help="Tier 3 namespace batch size (default 5)")
    parser.add_argument(
        "--tier3-independent",
        action="store_true",
        help=(
            "Run tier 3 on its own thread instead of inside the tier-1 tick. "
            "Cadence becomes max(--tier3, batch duration) instead of "
            "tick duration + --tier1."
        ),
    )
    parser.add_argument(
        "--no-babylon",
        action="store_true",
        help="Disable the embedded Babylon collector when a dedicated worker owns it",
    )
    parser.add_argument("--dashboard", type=int, default=60, help="Dashboard refresh interval in seconds (default 60)")
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    clusters, unknown = select_clusters(CLUSTERS, args.clusters or "")
    if unknown:
        print(
            f"NOTE: --clusters names not in STARGATE_CLUSTERS: {', '.join(unknown)} "
            f"— starting them with their canonical kubeconfig names",
            file=sys.stderr,
        )
    omitted = sorted(set(CLUSTERS) - set(clusters))
    if args.clusters and omitted:
        print(
            f"NOTE: --clusters omits {', '.join(omitted)} from STARGATE_CLUSTERS "
            f"— not scanned",
            file=sys.stderr,
        )
    if args.clusters and not clusters:
        print(f"No matching clusters. Available: {', '.join(CLUSTERS.keys())}", file=sys.stderr)
        return 1

    scheduler = Scheduler(
        clusters=clusters,
        api_url=args.api_url,
        tier1=args.tier1,
        tier2=args.tier2,
        tier3=args.tier3,
        tier3_batch=args.batch,
        include_babylon=not args.no_babylon,
        tier3_independent=args.tier3_independent,
    )

    # Handle Ctrl+C
    def handle_signal(sig, frame):
        print("\nShutting down workers...")
        scheduler.stop()

    signal.signal(signal.SIGINT, handle_signal)

    print("StarGate Scheduler")
    print(f"  Clusters: {len(clusters)}")
    print(f"  Tier 1 (nodes): every {args.tier1}s")
    print(f"  Tier 2 (pods): every {args.tier2}s")
    tier3_shape = (
        "own thread, cadence = max(interval, batch duration)"
        if args.tier3_independent
        else f"inside the tier-1 tick, so cadence = tick + {args.tier1}s"
    )
    print(
        f"  Tier 3 (namespaces): every {args.tier3}s, {args.batch}/batch "
        f"({tier3_shape})"
    )
    print(f"  Stagger: {Scheduler.STAGGER_SECONDS}s between clusters")
    if args.api_url:
        print(f"  Persisting to: {args.api_url}")
    print()

    available, unavailable = scheduler.start()
    print(f"  Started: {', '.join(available)}")
    if unavailable:
        print(f"  Unavailable: {', '.join(unavailable)}")
    print()

    # Dashboard loop
    try:
        while not scheduler._shutdown.is_set():
            time.sleep(args.dashboard)
            print("\033[2J\033[H")  # clear screen
            print(scheduler.format_dashboard())
            print(f"\nPress Ctrl+C to stop. Dashboard refreshes every {args.dashboard}s.")
    except KeyboardInterrupt:
        pass

    scheduler.stop()
    print("\nAll workers stopped.")

    # Final summary
    print()
    print(scheduler.format_dashboard())

    # Save final state
    history_dir = Path(__file__).parent.parent / "scan-history"
    history_dir.mkdir(exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    final_state = history_dir / f"scheduler-{ts}.json"
    final_state.write_text(json.dumps(scheduler.status(), indent=2))
    print(f"\nFinal state saved to {final_state}")


if __name__ == "__main__":
    sys.exit(main() or 0)
