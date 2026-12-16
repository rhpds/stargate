"""A cluster's tier-3 sweep is `namespaces x ~11 s`, and the batch size cannot change it.

Measured on the live scheduler on 2026-12-14, every cluster collected at
5.3 namespaces/min regardless of size:

    ocpv01   38 namespaces  0.10 h sweep
    ocpv08  143 namespaces  0.50 h sweep
    ocpv02  632 namespaces  2.18 h sweep   <- misses the 2 h target

The rate is flat because one namespace costs about 11 s of wall time and only
about 3 s of it is evaluation (`runs` rows average 2.8 s); the rest is ten
sequential `oc get`s plus the showroom probe. So:

- a bigger batch does not help. `--tier3 300 --batch 25` already spends ~283 s
  collecting per 300 s interval; growing the batch moves the cadence from
  `max(interval, batch)` to `batch` and leaves the sweep at `namespaces x 11 s`;
- the lever is the wall time per namespace, which is mostly waiting on
  subprocesses that do not depend on each other.

`STARGATE_TIER3_CONCURRENCY` (default 1) is that lever, and an unset variable
has to behave exactly like the sequential collector it replaces: same order,
same results, same exception behaviour.

These tests pin the equivalence, the overlap, and the two behaviours that only
exist above 1.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from cli.worker import ClusterWorker, _positive_int_env


def _worker(monkeypatch, *, concurrency=1, collect=None):
    """A real ClusterWorker with only `_collect_namespace` stubbed out."""
    worker = ClusterWorker.__new__(ClusterWorker)
    worker.state = SimpleNamespace(
        name="ocpv02",
        last_node_scan=0,
        last_pod_scan=0,
        last_ns_scan=0,
        scan_count=0,
        failing_namespaces=set(),
        scanned_namespaces=set(),
        all_sandbox_namespaces=[],
        last_scanned_at={},
        ns_outcomes={},
    )
    worker.api_url = "http://stargate-api:8090"
    worker.last_tier3_result = None
    worker.TIER1_INTERVAL = 10**9
    worker.TIER3_INTERVAL = 0
    worker.TIER3_BATCH_SIZE = 25
    worker.TIER3_CONCURRENCY = concurrency
    worker.NS_COLLECT_TIMEOUT = 30
    worker._resolve_lab_names = lambda uuid_map: None
    worker._collect_namespace = collect or (lambda ns, lab_code=None: {
        "run_id": f"run-{ns}",
        "service_uuid": f"uuid-{ns}",
        "results": [{"outcome": "pass"}],
    })
    return worker


def _batch(worker, names):
    worker.state.all_sandbox_namespaces = list(names)
    return worker._tier3_namespaces()


def test_concurrency_one_is_the_sequential_collector():
    """Default: every namespace collected once, in batch order."""
    order = []

    def collect(ns, lab_code=None):
        order.append(ns)
        return {"run_id": f"run-{ns}", "results": [{"outcome": "pass"}]}

    worker = _worker(None, concurrency=1, collect=collect)
    names = [f"sandbox-{i:03d}" for i in range(6)]

    result = _batch(worker, names)

    assert order == names, "selection order must be preserved, not rotated"
    assert result["persisted"] == 6
    assert result["batch_size"] == 6


def test_concurrency_does_not_change_the_result():
    """Same batch, same counters, whatever the concurrency."""
    names = [f"sandbox-{i:03d}" for i in range(12)]

    def collect(ns, lab_code=None):
        # Failing and passing namespaces, so the fold exercises both branches.
        bad = ns.endswith(("2", "7"))
        return {
            "run_id": f"run-{ns}",
            "service_uuid": f"uuid-{ns}",
            "results": [{"outcome": "fail" if bad else "pass", "failure_class": "showroom_not_reachable"}]
            if bad else [{"outcome": "pass"}],
        }

    sequential = _batch(_worker(None, concurrency=1, collect=collect), names)
    concurrent = _batch(_worker(None, concurrency=4, collect=collect), names)

    for key in ("batch_size", "persisted", "passed", "failed",
                "failure_classes", "persist_failures", "evidence_rejected"):
        assert concurrent[key] == sequential[key], key


def test_concurrency_actually_overlaps():
    """Not just a loop in a thread pool: collections are in flight together."""
    in_flight = 0
    peak = 0
    lock = threading.Lock()

    def collect(ns, lab_code=None):
        nonlocal in_flight, peak
        with lock:
            in_flight += 1
            peak = max(peak, in_flight)
        time.sleep(0.05)
        with lock:
            in_flight -= 1
        return {"run_id": f"run-{ns}", "results": [{"outcome": "pass"}]}

    worker = _worker(None, concurrency=4, collect=collect)
    names = [f"sandbox-{i:03d}" for i in range(12)]

    _batch(worker, names)

    assert peak > 1, "concurrency=4 collected nothing in parallel"
    assert peak <= 4, "the pool must not exceed the configured concurrency"


def test_results_are_folded_in_batch_order_even_when_they_finish_out_of_order():
    """`outcome_changes` is order-dependent, so completion order must not leak."""
    delays = {f"sandbox-{i:03d}": (12 - i) / 1000 for i in range(12)}

    def collect(ns, lab_code=None):
        time.sleep(delays[ns])
        return {"run_id": f"run-{ns}", "results": [{"outcome": "pass"}]}

    worker = _worker(None, concurrency=4, collect=collect)
    seen = []
    original = worker.state.ns_outcomes

    class _Recording(dict):
        def __setitem__(self, key, value):
            seen.append(key)
            super().__setitem__(key, value)

    worker.state.ns_outcomes = _Recording(original)
    names = list(delays)

    result = _batch(worker, names)

    assert result["persisted"] == 12
    assert seen == names, "the fold must see the batch in selection order"


def test_an_unset_variable_keeps_a_raising_namespace_fatal():
    """Concurrency 1 preserves the old abort: one raise costs the batch."""

    def collect(ns, lab_code=None):
        if ns.endswith("3"):
            raise RuntimeError("oc timed out")
        return {"run_id": f"run-{ns}", "results": [{"outcome": "pass"}]}

    worker = _worker(None, concurrency=1, collect=collect)

    with pytest.raises(RuntimeError):
        _batch(worker, [f"sandbox-{i:03d}" for i in range(6)])


def test_one_broken_namespace_does_not_cost_the_others_above_one():
    """With peers already in flight there is nothing to abort to; log and go on."""

    def collect(ns, lab_code=None):
        if ns.endswith("3"):
            raise RuntimeError("oc timed out")
        return {"run_id": f"run-{ns}", "results": [{"outcome": "pass"}]}

    worker = _worker(None, concurrency=4, collect=collect)
    names = [f"sandbox-{i:03d}" for i in range(6)]

    result = _batch(worker, names)

    assert result["persisted"] == 5
    assert result["batch_size"] == 6, "the failed namespace stays in the batch"


def test_every_attempt_is_stamped_including_failures():
    """The rotation orders by attempt, so a failed collection must still count."""

    def collect(ns, lab_code=None):
        return None  # collection failed: no result

    worker = _worker(None, concurrency=4, collect=collect)
    names = [f"sandbox-{i:03d}" for i in range(8)]
    worker.state.last_scanned_at = {"sandbox-000": 1.0}

    _batch(worker, names)

    assert set(worker.state.last_scanned_at) == set(names)
    assert worker.state.last_scanned_at["sandbox-000"] > 1.0


def test_the_concurrency_variable_is_read_defensively(monkeypatch):
    """A typo in a deployment env var is a warning, not a crashloop."""
    monkeypatch.setenv("STARGATE_TIER3_CONCURRENCY", "4")
    assert _positive_int_env("STARGATE_TIER3_CONCURRENCY", 1) == 4

    monkeypatch.setenv("STARGATE_TIER3_CONCURRENCY", "four")
    assert _positive_int_env("STARGATE_TIER3_CONCURRENCY", 1) == 1

    monkeypatch.setenv("STARGATE_TIER3_CONCURRENCY", "0")
    assert _positive_int_env("STARGATE_TIER3_CONCURRENCY", 1) == 1

    monkeypatch.setenv("STARGATE_TIER3_CONCURRENCY", "-3")
    assert _positive_int_env("STARGATE_TIER3_CONCURRENCY", 1) == 1

    monkeypatch.setenv("STARGATE_TIER3_CONCURRENCY", "")
    assert _positive_int_env("STARGATE_TIER3_CONCURRENCY", 1) == 1

    monkeypatch.delenv("STARGATE_TIER3_CONCURRENCY")
    assert _positive_int_env("STARGATE_TIER3_CONCURRENCY", 1) == 1


def test_the_default_is_one(monkeypatch):
    """Nothing that is deployed changes behaviour until the variable is set."""
    monkeypatch.delenv("STARGATE_TIER3_CONCURRENCY", raising=False)
    assert ClusterWorker.TIER3_CONCURRENCY == 1
