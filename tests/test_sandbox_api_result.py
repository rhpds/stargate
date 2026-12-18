"""A refused Sandbox API call is not a success.

The defect: ``sandbox_api_action`` mapped every sub-500 HTTP status to
``success: True``. A 401 (no credential), a 403 (not allowed), a 404 (the
placement is already gone) and a 409 (the placement is mid-transition) all came
back green, so the executor recorded a write that never happened. Only a 5xx
was ever reported as a failure.

These tests feed the real ``urllib.error.HTTPError`` the client would raise,
because the defect lives in how that exception is classified. A real 401/403/404
from a live server was confirmed separately to behave the same way; sockets stay
out of the unit suite by design (see the external-effects guard in conftest).
"""

import io
import json
import urllib.error

import pytest

PLACEMENT = "00000000-0000-0000-0000-000000000000"


class _Server:
    """Stands in for urlopen: records the request, answers with a status."""

    def __init__(self):
        self.status = 401
        self.requests = []

    def __call__(self, request, timeout=None, context=None):
        self.requests.append(request)
        if 200 <= self.status < 300:
            return _Response(self.status)
        body = json.dumps(
            {"error_code": self.status, "message": "refused"}
        ).encode()
        raise urllib.error.HTTPError(
            request.full_url,
            self.status,
            "refused",
            None,
            io.BytesIO(body),
        )


class _Response:
    def __init__(self, status):
        self.status = status

    def read(self):
        return b""


@pytest.fixture
def server(monkeypatch):
    stand_in = _Server()

    from engine import rhdp_client

    monkeypatch.setattr(rhdp_client, "SANDBOX_API_URL", "https://sandbox.test")
    monkeypatch.setattr(
        "urllib.request.urlopen", stand_in, raising=True
    )
    return stand_in


def _delete(server, status):
    from engine.rhdp_client import sandbox_api_action

    server.status = status
    return sandbox_api_action(PLACEMENT, action="delete")


@pytest.mark.parametrize("status", [401, 403])
def test_auth_refusal_is_not_success(server, status):
    """401/403: we were not allowed to act, so no write happened."""
    result = _delete(server, status)

    assert result["success"] is False, f"HTTP {status} was reported as a success"
    assert result["status_code"] == status
    assert result["retryable"] is False, "a refusal cannot be fixed by retrying"


def test_404_is_not_success(server):
    """404: "already gone" is not "we deleted it" — the caller must not record
    a deletion it did not perform."""
    result = _delete(server, 404)

    assert result["success"] is False
    assert result["status_code"] == 404
    assert result["retryable"] is False


def test_409_is_not_success(server):
    """409: the placement is mid-transition. The requested state was not
    reached, so the action did not take effect."""
    result = _delete(server, 409)

    assert result["success"] is False
    assert result["status_code"] == 409


def test_5xx_is_failure_and_retryable(server):
    """A server fault is a failure, and unlike a refusal it is worth retrying."""
    result = _delete(server, 503)

    assert result["success"] is False
    assert result["status_code"] == 503
    assert result["retryable"] is True


def test_429_is_retryable(server):
    result = _delete(server, 429)

    assert result["success"] is False
    assert result["retryable"] is True


@pytest.mark.parametrize("status", [200, 202, 204])
def test_2xx_is_success(server, status):
    result = _delete(server, status)

    assert result["success"] is True, f"HTTP {status} should be a success"
    assert result["status_code"] == status
    assert result["retryable"] is False


def test_the_delete_goes_to_the_placement_path(server):
    """Guard against the refusal tests passing for the wrong reason."""
    _delete(server, 403)

    sent = server.requests[-1]
    assert sent.get_method() == "DELETE"
    assert sent.full_url == f"https://sandbox.test/api/v1/placements/{PLACEMENT}"


def test_a_non_delete_action_puts_to_the_action_path(server):
    from engine.rhdp_client import sandbox_api_action

    server.status = 403
    sandbox_api_action(PLACEMENT, action="start")

    sent = server.requests[-1]
    assert sent.get_method() == "PUT"
    assert sent.full_url == (
        f"https://sandbox.test/api/v1/placements/{PLACEMENT}/action"
    )


def test_no_credential_is_sent_today(server):
    """Documents the second half of the defect (W3): the sandbox call carries no
    ``Authorization`` header at all, so against a real Babylon API the first
    response is always a 401 — which is why the mapping above decides every
    outcome this path can have. When the Babylon owners settle the credential,
    replace this with a test asserting the header is present."""
    _delete(server, 401)

    assert server.requests[-1].get_header("Authorization") is None
