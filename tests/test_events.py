"""Stage 4 — event bus and nanoagent pipeline tests."""

import pytest

from events.bus import EventBus
from events.models import Event
from events.nanoagents import (
    FilterAgent,
    CorrelateAgent,
    TriageAgent,
    ImpactAgent,
    create_default_pipeline,
)
from events.consumers import LogConsumer


class TestEventBus:
    def test_emit_stores_in_history(self):
        bus = EventBus()
        event = Event(event_type="evaluation.passed", run_id="test-1")
        bus.emit(event)
        assert len(bus.history) == 1

    def test_get_recent(self):
        bus = EventBus()
        for i in range(5):
            bus.emit(Event(event_type="evaluation.passed" if i < 3 else "evaluation.failed", run_id=f"r-{i}"))
        assert len(bus.get_recent()) == 5
        assert len(bus.get_recent(event_type="evaluation.failed")) == 2

    def test_consumer_receives_event(self):
        bus = EventBus()
        received = []

        class TestConsumer(LogConsumer):
            def deliver(self, event):
                received.append(event)

        bus.register_consumer(TestConsumer())
        bus.emit(Event(event_type="evaluation.failed", failure_class="pods_crashlooping"))
        assert bus.flush(timeout=5)
        assert len(received) == 1


class TestAsyncConsumerDispatch:
    """Consumers must not run on the emitting thread.

    `emit()` is called inline from request handlers; GeoLux delivery retries
    on 429 for up to 33s. On 2 Dec 2026 that blocked `/runs/.../evaluate` past
    the scanner's 10s x 3 client timeout and cost three cluster-health
    evaluations.
    """

    def test_emit_does_not_block_on_slow_consumer(self):
        import time as _time

        bus = EventBus()
        released = []

        class SlowConsumer(LogConsumer):
            def deliver(self, event):
                _time.sleep(0.4)
                released.append(event)

        bus.register_consumer(SlowConsumer())
        t0 = _time.monotonic()
        bus.emit(Event(event_type="evaluation.failed", failure_class="pods_crashlooping"))
        elapsed = _time.monotonic() - t0

        assert elapsed < 0.3, f"emit blocked for {elapsed:.2f}s"
        assert released == []  # still in flight
        assert bus.flush(timeout=5)
        assert len(released) == 1

    def test_backlog_cap_drops_instead_of_blocking(self, monkeypatch):
        import time as _time

        monkeypatch.setattr("events.bus.DISPATCH_MAX_PENDING", 1)
        bus = EventBus()
        gate = []

        class BlockedConsumer(LogConsumer):
            def deliver(self, event):
                gate.append(event)
                _time.sleep(0.5)

        bus.register_consumer(BlockedConsumer())
        e = Event(event_type="evaluation.failed", failure_class="pods_crashlooping")
        bus.emit(e)
        bus.emit(Event(event_type="evaluation.failed", failure_class="pods_crashlooping"))

        assert bus.dispatch_dropped == 1
        assert len(bus.history) == 2  # history and persistence are unaffected
        assert bus.flush(timeout=5)

    def test_sync_escape_hatch(self, monkeypatch):
        monkeypatch.setattr("events.bus._SYNC_DISPATCH", True)
        bus = EventBus()
        received = []

        class InlineConsumer(LogConsumer):
            def deliver(self, event):
                received.append(event)

        bus.register_consumer(InlineConsumer())
        bus.emit(Event(event_type="evaluation.failed", failure_class="pods_crashlooping"))
        assert len(received) == 1  # already delivered, no flush needed


class TestFilterAgent:
    def test_routine_pass_filtered(self):
        bus = EventBus()
        agent = FilterAgent()
        bus.register_nanoagent(agent)

        # First pass — not filtered (no previous)
        e1 = Event(event_type="evaluation.passed", lab_code="lab1", stage_id="ns-ready", outcome="pass")
        bus.emit(e1)
        assert not e1.filtered

        # Second pass same lab — filtered (routine)
        e2 = Event(event_type="evaluation.passed", lab_code="lab1", stage_id="ns-ready", outcome="pass")
        bus.emit(e2)
        assert e2.filtered

    def test_pass_after_fail_not_filtered(self):
        bus = EventBus()
        agent = FilterAgent()
        bus.register_nanoagent(agent)

        e1 = Event(event_type="evaluation.failed", lab_code="lab1", stage_id="ns-ready", outcome="fail")
        bus.emit(e1)

        e2 = Event(event_type="evaluation.passed", lab_code="lab1", stage_id="ns-ready", outcome="pass")
        bus.emit(e2)
        assert not e2.filtered  # Recovery — important event

    def test_duplicate_failure_deduplicated(self):
        bus = EventBus()
        agent = FilterAgent()
        bus.register_nanoagent(agent)

        e1 = Event(event_type="evaluation.failed", lab_code="lab1", failure_class="pods_crashlooping", cluster_name="ocpv06")
        bus.emit(e1)
        assert not e1.filtered

        e2 = Event(event_type="evaluation.failed", lab_code="lab1", failure_class="pods_crashlooping", cluster_name="ocpv06")
        bus.emit(e2)
        assert e2.filtered
        assert e2.deduplicated

    def test_different_failure_class_not_deduplicated(self):
        bus = EventBus()
        agent = FilterAgent()
        bus.register_nanoagent(agent)

        e1 = Event(event_type="evaluation.failed", lab_code="lab1", failure_class="pods_crashlooping", cluster_name="ocpv06")
        bus.emit(e1)

        e2 = Event(event_type="evaluation.failed", lab_code="lab1", failure_class="route_missing", cluster_name="ocpv06")
        bus.emit(e2)
        assert not e2.filtered

    def test_suppress_rule(self):
        bus = EventBus()
        agent = FilterAgent(suppress_rules=[
            {"failure_class": "guest_agent_not_connected"},
        ])
        bus.register_nanoagent(agent)

        e = Event(event_type="evaluation.failed", failure_class="guest_agent_not_connected")
        bus.emit(e)
        assert e.filtered


class TestCorrelateAgent:
    def test_systemic_failure_detected(self):
        bus = EventBus()
        agent = CorrelateAgent()

        # Seed history with failures
        for i in range(10):
            e = Event(
                event_type="evaluation.failed",
                cluster_name="ocpv06",
                failure_class="pods_crashlooping" if i < 5 else "other",
                lab_code=f"lab-{i}",
            )
            bus.history.append(e)

        # New event should detect systemic pattern
        event = Event(
            event_type="evaluation.failed",
            cluster_name="ocpv06",
            failure_class="pods_crashlooping",
            lab_code="lab-new",
        )
        result = agent.process(event, bus)
        assert result.systemic
        assert result.correlated

    def test_cross_cluster_detected(self):
        bus = EventBus()
        agent = CorrelateAgent()

        for cluster in ["ocpv06", "ocpv07", "ocpv08"]:
            bus.history.append(Event(
                event_type="evaluation.failed",
                cluster_name=cluster,
                failure_class="guest_agent_not_connected",
                lab_code=f"lab-{cluster}",
            ))

        event = Event(
            event_type="evaluation.failed",
            cluster_name="ocpv09",
            failure_class="guest_agent_not_connected",
            lab_code="lab-new",
        )
        result = agent.process(event, bus)
        assert result.correlated
        assert result.metadata.get("correlation", {}).get("cross_cluster")


class TestTriageAgent:
    def test_critical_failure_high_priority(self):
        agent = TriageAgent()
        bus = EventBus()

        event = Event(event_type="evaluation.failed", failure_class="pods_crashlooping")
        result = agent.process(event, bus)
        assert result.priority >= 8
        assert result.metadata["triage_level"] == "critical"

    def test_low_severity_low_priority(self):
        agent = TriageAgent()
        bus = EventBus()

        event = Event(event_type="evaluation.failed", failure_class="guest_agent_not_connected")
        result = agent.process(event, bus)
        assert result.priority < 4
        assert result.metadata["triage_level"] == "low"

    def test_systemic_boosts_priority(self):
        agent = TriageAgent()
        bus = EventBus()

        event = Event(event_type="evaluation.failed", failure_class="route_missing", systemic=True)
        result = agent.process(event, bus)
        assert result.priority > 4  # Boosted from 4


class TestImpactAgent:
    def test_blast_radius_calculated(self):
        bus = EventBus()
        agent = ImpactAgent()

        for i in range(10):
            bus.history.append(Event(
                event_type="evaluation.failed" if i < 3 else "evaluation.passed",
                cluster_name="ocpv06",
                lab_code=f"lab-{i}",
                outcome="fail" if i < 3 else "pass",
            ))

        event = Event(
            event_type="evaluation.failed",
            cluster_name="ocpv06",
            lab_code="lab-new",
            priority=6,
        )
        result = agent.process(event, bus)
        assert result.blast_radius is not None
        assert result.blast_radius["total_labs"] > 0

    def test_low_priority_skipped(self):
        agent = ImpactAgent()
        event = Event(event_type="evaluation.failed", priority=2, cluster_name="ocpv06")
        assert not agent.should_process(event)


class TestFullPipeline:
    def test_default_pipeline_processes_event(self):
        bus = EventBus()
        for agent in create_default_pipeline():
            bus.register_nanoagent(agent)

        event = Event(
            event_type="evaluation.failed",
            failure_class="pods_crashlooping",
            cluster_name="ocpv06",
            lab_code="sandbox-test",
        )
        bus.emit(event)

        assert len(bus.history) == 1
        stored = bus.history[0]
        assert stored.priority > 0
        assert stored.metadata.get("triage_level")

    def test_routine_pass_filtered_in_pipeline(self):
        bus = EventBus()
        for agent in create_default_pipeline():
            bus.register_nanoagent(agent)

        delivered = []
        class Tracker(LogConsumer):
            def deliver(self, event):
                delivered.append(event)
        bus.register_consumer(Tracker())

        # First pass
        bus.emit(Event(event_type="evaluation.passed", lab_code="lab1", stage_id="s1", outcome="pass"))
        assert bus.flush(timeout=5)
        assert len(delivered) == 1

        # Second pass — filtered, consumer should NOT receive
        bus.emit(Event(event_type="evaluation.passed", lab_code="lab1", stage_id="s1", outcome="pass"))
        assert bus.flush(timeout=5)
        assert len(delivered) == 1  # Still 1

    def test_only_unclassified_would_reach_llm(self):
        bus = EventBus()
        for agent in create_default_pipeline():
            bus.register_nanoagent(agent)

        # Classified failure — handled deterministically
        e1 = Event(event_type="evaluation.failed", failure_class="pods_crashlooping",
                    cluster_name="c1", lab_code="l1")
        bus.emit(e1)
        assert not e1.filtered
        assert e1.metadata.get("triage_level")

        # Unclassified — this is what would go to LLM
        e2 = Event(event_type="failure.unclassified", failure_class=None,
                    cluster_name="c1", lab_code="l2")
        bus.emit(e2)
        assert not e2.filtered
        assert e2.metadata.get("triage_level")


class TestGeoLuxRetry:
    """GeoLux 429s were 8.4% of deliveries on 8-9 Dec 2026, and the loss was
    invisible: retries ignored Retry-After and hammered the rate limit, and
    nothing counted the dropped events. These pin the contract."""

    def _event(self):
        return Event(
            event_type="evaluation.failed", run_id="run-1", stage_id="vm-runtime-ready",
            lab_code="sandbox-abc123-ocp4-cluster", cluster_name="ocpv04",
            outcome="fail", failure_class="vmi_not_running",
        )

    def _http_error(self, code=429, retry_after=None):
        import urllib.error
        headers = {"Retry-After": str(retry_after)} if retry_after is not None else {}
        return urllib.error.HTTPError(
            "https://geolux.example/integration/events", code, "rate limited", headers, None)

    def _run_deliver(self, monkeypatch, outcomes, sleeps, failures):
        import events.consumers as consumers
        monkeypatch.setattr(consumers.urllib.request, "urlopen",
                            lambda *a, **kw: outcomes.pop(0)())
        monkeypatch.setattr(consumers.time, "sleep", lambda s: sleeps.append(s))
        monkeypatch.setattr(consumers, "_geolux_delivered", lambda: failures.append("delivered"))
        monkeypatch.setattr(consumers, "_geolux_failed",
                            lambda status: failures.append(f"failed:{status}"))
        consumers.GeoLuxConsumer(url="https://geolux.example").deliver(self._event())

    def test_retry_after_is_honoured(self, monkeypatch):
        """A 429 with Retry-After waits that long (plus jitter), not 1s/2s."""
        sleeps, seen = [], []
        err = lambda: (_ for _ in ()).throw(self._http_error(retry_after=4))
        ok = lambda: "delivered"
        self._run_deliver(monkeypatch, [err, err, ok], sleeps, seen)
        assert seen == ["delivered"]
        assert len(sleeps) == 2
        for s in sleeps:
            assert 4.0 <= s <= 4.5, s

    def test_retry_after_is_capped(self, monkeypatch):
        """An unbounded Retry-After must not stall the bus's dispatch workers."""
        sleeps, seen = [], []
        err = lambda: (_ for _ in ()).throw(self._http_error(retry_after=300))
        ok = lambda: "delivered"
        self._run_deliver(monkeypatch, [err, ok], sleeps, seen)
        assert len(sleeps) == 1
        assert sleeps[0] <= 30.5

    def test_exponential_backoff_without_retry_after(self, monkeypatch):
        sleeps, seen = [], []
        err = lambda: (_ for _ in ()).throw(self._http_error())
        ok = lambda: "delivered"
        self._run_deliver(monkeypatch, [err, err, ok], sleeps, seen)
        assert 1.0 <= sleeps[0] <= 1.5, sleeps
        assert 2.0 <= sleeps[1] <= 2.5, sleeps

    def test_final_failure_counted_by_status_and_logged(self, monkeypatch, caplog):
        import logging
        sleeps, seen = [], []
        err = lambda: (_ for _ in ()).throw(self._http_error(retry_after=0))
        self._run_deliver(monkeypatch, [err, err, err], sleeps, seen)
        assert seen == ["failed:429"]
        assert any(
            "event_type=stargate_evaluation_failed" in r.message and "run-1" in r.message
            for r in caplog.records
        ), [r.message for r in caplog.records]

    def test_network_error_labelled_network(self, monkeypatch):
        import urllib.error
        sleeps, seen = [], []
        err = lambda: (_ for _ in ()).throw(urllib.error.URLError("connection refused"))
        ok = lambda: "delivered"
        self._run_deliver(monkeypatch, [err, err, ok], sleeps, seen)
        assert seen == ["delivered"]

    def test_metrics_module_exposes_the_counters(self):
        from api.metrics import geolux_delivered_total, geolux_delivery_failures
        assert geolux_delivery_failures._labelnames == ("status",)


class TestGeoLuxPassFilter:
    """GeoLux's ingest ceiling is 60/min/pod; we were offering ~90.

    Measured on 2026-12-18, 100 minutes into revision 24: 5,757 of 17,694
    deliveries were shed after three attempts, every one a `429`, on both
    replicas independently (32.5% each). The mix was 10,822 delivered passes
    against 5,184 shed passes, and 37.2% of `evaluation_failed` was shed
    against 32.4% of `evaluation_passed` — the healthy case was crowding out
    the case GeoLux exists to classify. Filtering passes takes the offered load
    to ~8/min/pod, far under the ceiling.
    """

    def _consumer(self, monkeypatch, forward_passed=None):
        import events.consumers as consumers
        if forward_passed is None:
            monkeypatch.delenv("STARGATE_GEOLUX_FORWARD_PASSED", raising=False)
        else:
            monkeypatch.setenv("STARGATE_GEOLUX_FORWARD_PASSED", forward_passed)
        return consumers.GeoLuxConsumer(url="https://geolux.example")

    def _event(self, event_type):
        return Event(
            event_type=event_type, run_id="run-1", stage_id="vm-runtime-ready",
            lab_code="sandbox-abc123-ocp4-cluster", cluster_name="ocpv04",
            outcome="pass" if event_type == "evaluation.passed" else "fail",
        )

    def test_passes_are_forwarded_by_default(self, monkeypatch):
        c = self._consumer(monkeypatch)
        assert c.should_receive(self._event("evaluation.passed")) is True

    def test_passes_are_dropped_when_the_filter_is_on(self, monkeypatch):
        c = self._consumer(monkeypatch, "false")
        assert c.should_receive(self._event("evaluation.passed")) is False

    def test_failures_and_warnings_are_never_dropped(self, monkeypatch):
        c = self._consumer(monkeypatch, "false")
        assert c.should_receive(self._event("evaluation.failed")) is True
        assert c.should_receive(self._event("evaluation.warned")) is True

    def test_falsy_spellings_are_all_honoured(self, monkeypatch):
        for raw in ("0", "false", "no", "off", "FALSE"):
            c = self._consumer(monkeypatch, raw)
            assert c.should_receive(self._event("evaluation.passed")) is False, raw

    def test_enabled_spellings_keep_the_stream(self, monkeypatch):
        for raw in ("1", "true", "yes", "on", ""):
            c = self._consumer(monkeypatch, raw)
            assert c.should_receive(self._event("evaluation.passed")) is True, raw
