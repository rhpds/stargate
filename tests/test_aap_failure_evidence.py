"""A failed task's summary is not its evidence.

`unclassified` has a tail because the stored message is AAP's wrapper text.
Measured against production for the week to 2026-12-11: 2,068 unclassified
failures over 344 distinct texts, of which 702 were literally "Unknown error",
419 "The command exited with a non-zero return code." and 305 "One or more
items failed". The cause sits in the same `res` dict as `rc`, `stderr` and
`stdout`; the collector kept only `msg`.
"""

import io
import json

from collectors.aap.collect_aap import (
    _failure_detail,
    _is_generic_failure_message,
    _fetch_job_events,
)


class TestGenericMessagesAreRecognised:
    def test_the_three_production_shapes(self):
        assert _is_generic_failure_message("Unknown error")
        assert _is_generic_failure_message("The command exited with a non-zero return code.")
        assert _is_generic_failure_message("One or more items failed")

    def test_a_real_message_is_not_generic(self):
        assert not _is_generic_failure_message("Could not find or access 'storagesystem.yaml.j2'")


class TestFailureDetail:
    def test_rc_and_stderr_survive(self):
        detail = _failure_detail({"rc": 2, "stderr": "Error: no such file", "stdout": ""})
        assert "rc=2" in detail
        assert "stderr=Error: no such file" in detail

    def test_stdout_is_kept_when_stderr_is_empty(self):
        detail = _failure_detail({"rc": 1, "stdout": "ERROR! couldn't resolve module"})
        assert "stdout=ERROR! couldn't resolve module" in detail

    def test_output_that_already_became_the_message_is_not_repeated(self):
        stderr = "fatal: [host]: FAILED! => {msg: boom}"
        detail = _failure_detail({"rc": 1, "stderr": stderr}, already=stderr)
        assert "stderr=" not in detail
        assert "rc=1" in detail

    def test_credentials_are_redacted(self):
        detail = _failure_detail({"rc": 1, "stderr": "curl -H token=abc123secret failed"})
        assert "abc123secret" not in detail
        assert "<redacted>" in detail

    def test_long_output_is_bounded(self):
        detail = _failure_detail({"rc": 2, "stderr": "x" * 5000})
        assert len(detail) < 600

    def test_nothing_to_say(self):
        assert _failure_detail({}) == ""
        assert _failure_detail({"rc": 0}) == ""
        assert _failure_detail(None) == ""


class _Response:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def read(self):
        return self._body

    def close(self):
        pass


def _events_payload(event_data):
    return {
        "results": [
            {"id": 1, "event": "playbook_on_stats", "counter": 9},
            {"id": 2, "event": "runner_on_failed", "counter": 5,
             "task": "Install operator", "play": "Provision", "role": "ocp4_workload_x",
             "event_data": event_data},
        ]
    }


class TestTheCollectorKeepsTheEvidence:
    def _fetch(self, monkeypatch, event_data):
        import collectors.aap.collect_aap as collect_aap

        monkeypatch.setattr(
            collect_aap.urllib.request, "urlopen",
            lambda *a, **k: _Response(_events_payload(event_data)),
        )
        monkeypatch.setattr(collect_aap, "_make_ssl_ctx", lambda: None)
        return _fetch_job_events({"name": "c", "url": "https://aap.example", "token": "t"}, 42)[0]

    def test_a_generic_message_gains_its_rc_and_stderr(self, monkeypatch):
        event = self._fetch(monkeypatch, {
            "res": {"msg": "The command exited with a non-zero return code.",
                    "rc": 2, "stderr": "error: unable to pull image"},
        })

        msg = event["event_data"]["res"]["msg"]
        assert "non-zero return code" in msg
        assert "rc=2" in msg
        assert "unable to pull image" in msg
        assert event["task"] == "Install operator"

    def test_a_specific_message_is_left_alone(self, monkeypatch):
        event = self._fetch(monkeypatch, {
            "res": {"msg": "Could not find or access 'storagesystem.yaml.j2'",
                    "rc": 2, "stderr": "irrelevant"},
        })

        msg = event["event_data"]["res"]["msg"]
        assert msg == "Could not find or access 'storagesystem.yaml.j2'"

    def test_an_empty_result_still_yields_the_best_available(self, monkeypatch):
        event = self._fetch(monkeypatch, {"res": {"rc": 1, "stdout": "fatal: host unreachable"}})

        msg = event["event_data"]["res"]["msg"]
        assert "rc=1" in msg and "host unreachable" in msg


class TestLoopFailures:
    """`One or more items failed` is a looped task: the evidence is per item.

    It was 305 of the 2,068 unclassified failures in the week to 2026-12-11,
    and the summary names no item and no cause. ``res.results`` holds one
    entry per item, each with its own label, msg and rc.
    """

    def test_failed_items_are_named_with_their_own_error(self):
        detail = _failure_detail({
            "msg": "One or more items failed",
            "results": [
                {"item": "kubevirt-hyperconverged", "failed": True, "rc": 1,
                 "msg": "CSV never reached Succeeded"},
                {"item": "odf-operator", "failed": True,
                 "msg": "subscription not found"},
            ],
        })

        assert "item=kubevirt-hyperconverged" in detail
        assert "CSV never reached Succeeded" in detail
        assert "item=odf-operator" in detail

    def test_successful_items_are_not_reported(self):
        detail = _failure_detail({
            "msg": "One or more items failed",
            "results": [
                {"item": "ok-one", "failed": False, "msg": "fine"},
                {"item": "bad-one", "failed": True, "msg": "boom"},
            ],
        })

        assert "ok-one" not in detail
        assert "bad-one" in detail

    def test_nested_results_do_not_recurse(self):
        detail = _failure_detail({
            "msg": "One or more items failed",
            "results": [{"item": "outer", "failed": True,
                         "results": [{"item": "inner", "failed": True, "msg": "deep"}]}],
        })

        assert "outer" in detail
        assert "inner" not in detail

    def test_loop_detail_is_bounded(self):
        detail = _failure_detail({
            "msg": "One or more items failed",
            "results": [{"item": f"i{n}", "failed": True, "stderr": "e" * 4000}
                        for n in range(10)],
        })

        assert len(detail) <= 900
        # The first few failures are the useful ones; ten is noise.
        assert "item=i3" not in detail

    def test_loop_output_still_redacts_credentials(self):
        detail = _failure_detail({
            "msg": "One or more items failed",
            "results": [{"item": "creds", "failed": True, "stderr": "export password=hunter2"}],
        })

        assert "hunter2" not in detail
