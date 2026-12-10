"""MCP caller identity must belong to the request, not the process (P0.2).

docs/reports/review-2026-11-23.md P0.2: the key that authenticated an /mcp request
was copied into ``os.environ["_MCP_CALLER_KEY"]`` so tool functions could
attribute their work to the caller. A process global carries no request
scope: concurrent callers overwrote each other, so a review could be signed
with — and a read-only key judged by — another request's key, and the value
survived the request.

These tests exercise the real path: the /mcp middleware validates the header,
binds the identity, and the mounted MCP app runs the sync tool on a worker
thread. ``perform_review`` is stubbed to echo the reviewer id it was handed,
so attribution is observable without writing reviews; the durable MCPCall
audit rows written by the middleware are checked in the database.

The key is audit attribution and scope, never authentication: every request
below still has to pass the X-API-Key check in the middleware first.
"""

import asyncio
import hashlib
import os
import threading

import httpx
import pytest

# Import the app at module import time: it pulls in api.mcp_server, which the
# suite's external-effects guard would otherwise block (mcp's import touches
# subprocess.Popen, patched to a function during tests).
from api.app import app

MCP_HEADERS = {"Accept": "application/json, text/event-stream"}

KEY_ONE = "caller-key-one"
KEY_TWO = "caller-key-two"


def key_id(api_key: str) -> str:
    return "mcp:" + hashlib.sha256(api_key.encode()).hexdigest()[:8]


def _arm(monkeypatch):
    """Two distinct write keys beyond the CI admin key."""
    from api.routers import _shared
    monkeypatch.setattr(_shared, "_ADDITIONAL_KEYS", [KEY_ONE, KEY_TWO])
    monkeypatch.setattr(_shared, "_ALL_VALID_KEYS", ["test-key-for-ci", KEY_ONE, KEY_TWO])
    monkeypatch.setattr(_shared, "_READONLY_KEYS", [])


@pytest.fixture
def mcp_db():
    """Create the schema and hand back a session factory for assertions."""
    from db import models  # noqa: F401
    from db.database import Base
    from tests.conftest import TestSession, test_engine

    Base.metadata.create_all(bind=test_engine)
    try:
        yield TestSession
    finally:
        Base.metadata.drop_all(bind=test_engine)


@pytest.fixture
def echo_review(monkeypatch):
    """Stub the review write, echoing the attribution the tool computed.

    ``review_diagnosis`` imports ``perform_review`` and calls ``_db`` at call
    time, so patching the module attributes reaches the HTTP path. The record
    also captures the environment as the tool sees it.
    """
    from api import mcp_server
    from engine import review_service

    seen = []

    class _NoDb:
        def close(self):
            pass

    def _capture(db, investigation_id, approved, notes, reviewer_id):
        seen.append({
            "reviewer_id": reviewer_id,
            "thread": threading.current_thread().name,
            "env_key": os.environ.get("_MCP_CALLER_KEY"),
        })
        return [reviewer_id]

    monkeypatch.setattr(mcp_server, "_db", lambda: _NoDb())
    monkeypatch.setattr(review_service, "perform_review", _capture)
    return seen


def _review_request(investigation_id: int, api_key: str):
    payload = {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {
            "name": "review_diagnosis",
            "arguments": {"investigation_id": investigation_id, "approved": True},
        },
        "id": investigation_id,
    }
    headers = {**MCP_HEADERS, "X-API-Key": api_key}
    return payload, headers


def _reviewed_as(response) -> str:
    assert response.status_code == 200, response.text
    return response.json()["result"]["content"][0]["text"]


async def _post_all(requests):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://stargate.test") as client:
        # First request starts the lazily-run MCP session manager; it is not
        # part of what these tests assert.
        warm_payload, warm_headers = requests[0]
        await client.post("/mcp/", json=warm_payload, headers=warm_headers)
        return await asyncio.gather(
            *(client.post("/mcp/", json=payload, headers=headers)
              for payload, headers in requests)
        )


class TestSequentialRequests:
    def test_two_requests_audit_their_own_hashed_key(self, monkeypatch, mcp_db, echo_review):
        _arm(monkeypatch)
        payload_one, headers_one = _review_request(1, KEY_ONE)
        payload_two, headers_two = _review_request(2, KEY_TWO)

        async def run():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://stargate.test"
            ) as client:
                first = await client.post("/mcp/", json=payload_one, headers=headers_one)
                second = await client.post("/mcp/", json=payload_two, headers=headers_two)
            return first, second

        first, second = asyncio.run(run())
        seen = echo_review

        assert _reviewed_as(first) == key_id(KEY_ONE)
        assert _reviewed_as(second) == key_id(KEY_TWO)
        assert [row["reviewer_id"] for row in seen] == [key_id(KEY_ONE), key_id(KEY_TWO)]

        # The durable audit trail agrees with the review attribution.
        from db.models import MCPCall
        session = mcp_db()
        try:
            audited = {
                row.key_id
                for row in session.query(MCPCall).filter(MCPCall.path == "/mcp/").all()
            }
        finally:
            session.close()
        assert {hashlib.sha256(KEY_ONE.encode()).hexdigest()[:8],
                hashlib.sha256(KEY_TWO.encode()).hexdigest()[:8]} <= audited

    def test_sync_tool_sees_the_request_identity_off_the_event_loop(
        self, monkeypatch, mcp_db, echo_review
    ):
        """The tool is sync, so MCP runs it on a worker thread. The request
        context must be copied there — otherwise attribution would be empty
        in the only place it is actually used."""
        _arm(monkeypatch)
        payload, headers = _review_request(3, KEY_ONE)

        async def run():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://stargate.test"
            ) as client:
                return await client.post("/mcp/", json=payload, headers=headers)

        response = asyncio.run(run())

        assert _reviewed_as(response) == key_id(KEY_ONE)
        assert len(echo_review) == 1
        assert echo_review[0]["reviewer_id"] == key_id(KEY_ONE)
        assert echo_review[0]["thread"] != "MainThread"


class TestNoLeak:
    def test_unkeyed_request_does_not_inherit_the_previous_caller(
        self, monkeypatch, mcp_db, echo_review
    ):
        from api.caller_context import current_mcp_caller_key
        from engine.review_service import reviewer_id_from_key

        _arm(monkeypatch)
        payload, headers = _review_request(4, KEY_ONE)

        async def run():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://stargate.test"
            ) as client:
                keyed = await client.post("/mcp/", json=payload, headers=headers)
                unkeyed = await client.post(
                    "/mcp/", json=payload, headers={**MCP_HEADERS, "X-API-Key": ""}
                )
                return keyed, unkeyed

        keyed, unkeyed = asyncio.run(run())

        assert _reviewed_as(keyed) == key_id(KEY_ONE)
        assert unkeyed.status_code == 401
        # Back outside any request: the previous caller is gone, and a review
        # with no identity falls back exactly as before (hash of "unknown").
        assert current_mcp_caller_key() == ""
        assert reviewer_id_from_key(None) == "mcp:" + hashlib.sha256(b"unknown").hexdigest()[:8]

    def test_caller_key_is_never_written_to_the_process_environment(
        self, monkeypatch, mcp_db, echo_review
    ):
        monkeypatch.delenv("_MCP_CALLER_KEY", raising=False)
        _arm(monkeypatch)
        payload, headers = _review_request(5, KEY_TWO)

        async def run():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://stargate.test"
            ) as client:
                return await client.post("/mcp/", json=payload, headers=headers)

        response = asyncio.run(run())

        assert _reviewed_as(response) == key_id(KEY_TWO)
        # Not during the tool call ...
        assert echo_review[0]["env_key"] is None
        # ... and not after the request.
        assert "_MCP_CALLER_KEY" not in os.environ


class TestConcurrentRequests:
    def test_concurrent_requests_do_not_swap_identities(
        self, monkeypatch, mcp_db, echo_review
    ):
        """Under the old os.environ write, the last request to arrive set the
        identity every in-flight tool then read. Interleaved requests must
        each be attributed to their own key."""
        _arm(monkeypatch)
        rounds = 6
        requests = []
        expected = []
        for index in range(rounds):
            api_key = KEY_ONE if index % 2 == 0 else KEY_TWO
            requests.append(_review_request(100 + index, api_key))
            expected.append(key_id(api_key))

        responses = asyncio.run(_post_all(requests))

        assert [_reviewed_as(response) for response in responses] == expected
        # The stub records in completion order, not request order: what must
        # hold is that each key was attributed exactly as often as it called.
        # The first record belongs to _post_all's warm-up request.
        from collections import Counter
        warm_up = key_id(requests[0][1]["X-API-Key"])
        assert Counter(row["reviewer_id"] for row in echo_review) == Counter(
            expected + [warm_up]
        )

    def test_concurrent_readonly_and_write_callers_keep_their_scope(
        self, monkeypatch, mcp_db, echo_review
    ):
        """The same global also fed the read-only guard, so a read-only key
        could inherit a write key's scope. Concurrent calls must both be
        judged by their own key: the write key reaches the review path, the
        read-only key is refused."""
        from api.routers import _shared

        _arm(monkeypatch)
        readonly_key = "caller-key-readonly"
        monkeypatch.setattr(_shared, "_ADDITIONAL_KEYS", [KEY_ONE, readonly_key])
        monkeypatch.setattr(
            _shared, "_ALL_VALID_KEYS", ["test-key-for-ci", KEY_ONE, readonly_key]
        )
        monkeypatch.setattr(_shared, "_READONLY_KEYS", [readonly_key])

        requests = []
        for index in range(6):
            api_key = KEY_ONE if index % 2 == 0 else readonly_key
            requests.append(_review_request(200 + index, api_key))

        responses = asyncio.run(_post_all(requests))

        for index, response in enumerate(responses):
            text = _reviewed_as(response)
            if index % 2 == 0:
                assert text == key_id(KEY_ONE)
            else:
                assert text.startswith("ERROR")
                assert "read-only" in text.lower()
