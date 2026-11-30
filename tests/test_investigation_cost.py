"""Per-investigation cost and evidence sufficiency.

Both fields were written on only some paths: `cost_estimate` was accepted by
`complete_investigation()` but never passed by either caller, and
`evidence_sufficient` was set only on the usage-canary early return, so every
normal investigation reported `false`. These tests pin the return contract of
the agent loop, which is what both callers read.
"""

import pytest

# A short report that still states a cause and a verdict counts as complete;
# the finalisation retry only fires on a non-answer. These tests are about cost
# accumulation and evidence sufficiency, not about finalisation, so they must
# not trip that retry.
_TERSE_REPORT = (
    "### 1. Diagnosis\n\nVMI never reached Running.\n\n"
    "### 2. Root Cause\n\nQuota too small for the virt-launcher pod.\n\n"
    "### 6. Verdict\n\n> **ACTIONABLE**\n"
)


def _tool_call(name: str) -> dict:
    return {
        "id": f"call-{name}",
        "type": "function",
        "function": {"name": name, "arguments": "{}"},
    }


def test_tool_call_usage_comes_back_priced(monkeypatch):
    """The provider reports tokens, not money; the agent must still get a cost.

    Regression: `_call_llm_with_tools` priced the metric row inside a
    `finally` but returned the provider's raw usage dict, which has no
    `cost_estimate` key. `_spent()` therefore read None, `total_cost` stayed
    0.0, and `investigations.cost_estimate` was NULL on every tool-calling
    round — the path that carries the bulk of agent spend. This exercises the
    real function, so the mock cannot hide the gap again.
    """
    import io
    import json

    import api.llm
    import engine.investigation_agent as agent

    monkeypatch.setattr(
        api.llm, "LLM_URL", "http://litellm.invalid/v1/chat/completions",
    )

    body = json.dumps({
        "choices": [{
            "message": {"role": "assistant", "content": None},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 11340, "completion_tokens": 342},
    }).encode()

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda req, timeout=None, context=None: _Resp(body),
    )

    result = agent._call_llm_with_tools(messages=[], tools=[], model="m", db=None)

    assert result["success"] is True
    assert result["usage"]["cost_estimate"] > 0
    assert agent._spent(result) > 0


def test_accumulates_cost_across_tool_and_final_calls(monkeypatch):
    import api.llm
    import engine.investigation_agent as agent

    monkeypatch.setattr(api.llm, "LLM_URL", "http://litellm.invalid/v1/chat/completions")
    monkeypatch.setattr(agent, "_usage_optimization_enabled", lambda job_id: False)
    monkeypatch.setattr(agent, "_dispatch_tool", lambda *args, **kwargs: "ok")

    replies = [
        {
            "success": True,
            "usage": {"cost_estimate": 0.011},
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    _tool_call(name) for name in (
                        "oc_read",
                        "query_evaluations",
                        "get_lab_identity",
                        "get_resolution_history",
                        "query_lifecycle_outcomes",
                    )
                ],
            },
        },
        {
            "success": True,
            "usage": {"cost_estimate": 0.024},
            "message": {"role": "assistant", "content": _TERSE_REPORT},
        },
    ]
    monkeypatch.setattr(agent, "_call_llm_with_tools", lambda **kwargs: replies.pop(0))

    result = agent._run_investigation(
        namespace="sandbox-ab12c-ocp4",
        cluster="ocpv03",
        failure_class="pods_crashlooping",
        initial_evidence="evidence",
    )

    assert result["cost_estimate"] == pytest.approx(0.035)
    assert result["iterations"] == 2
    assert result["error"] is None


def test_unpriced_calls_leave_cost_null_rather_than_zero(monkeypatch):
    """A provider that reports no usage must not look like a free investigation."""
    import api.llm
    import engine.investigation_agent as agent

    monkeypatch.setattr(api.llm, "LLM_URL", "http://litellm.invalid/v1/chat/completions")
    monkeypatch.setattr(agent, "_usage_optimization_enabled", lambda job_id: False)
    monkeypatch.setattr(agent, "_dispatch_tool", lambda *args, **kwargs: "ok")
    monkeypatch.setattr(agent, "_call_llm_with_tools", lambda **kwargs: {
        "success": True,
        "message": {"role": "assistant", "content": _TERSE_REPORT},
        "usage": {},
    })

    result = agent._run_investigation(
        namespace="sandbox-ab12c-ocp4",
        cluster="ocpv03",
        failure_class="pods_crashlooping",
        initial_evidence="evidence",
    )

    assert result["cost_estimate"] is None


def test_evidence_sufficiency_is_reported_on_the_normal_path(monkeypatch):
    """The non-canary return used to omit the key entirely, so callers saw False."""
    import api.llm
    import engine.investigation_agent as agent

    monkeypatch.setattr(api.llm, "LLM_URL", "http://litellm.invalid/v1/chat/completions")
    monkeypatch.setattr(agent, "_usage_optimization_enabled", lambda job_id: False)
    monkeypatch.setattr(agent, "_dispatch_tool", lambda *args, **kwargs: "ok")
    monkeypatch.setattr(agent, "_call_llm_with_tools", lambda **kwargs: {
        "success": True,
        "message": {"role": "assistant", "content": _TERSE_REPORT},
        "usage": {"cost_estimate": 0.001},
    })

    thin = agent._run_investigation(
        namespace="sandbox-ab12c-ocp4",
        cluster="ocpv03",
        failure_class="pods_crashlooping",
        initial_evidence="evidence",
    )

    assert thin["evidence_sufficient"] is False


def test_agent_wall_budget_stays_inside_the_sweeper_deadline():
    """A budget above the 300 s sweeper can never be reached: the row is failed first."""
    from engine.investigation_agent import MAX_WALL_SECONDS

    assert MAX_WALL_SECONDS < 300
