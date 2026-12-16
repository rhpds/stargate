"""Say what failed, not that something timed out.

On 2026-12-15 the AAP collection status for `event0` said `error_type: "timeout"`
in the same cycle that the worker logged `HTTP Error 500: Internal Server Error`
for that controller. The cause was an ordering mistake rather than a judgement
call: `urllib.error.HTTPError` subclasses `URLError`, so the old single
expression

    "authentication" if isinstance(e, HTTPError) and e.code in (401, 403) else
    "timeout" if isinstance(e, (TimeoutError, URLError)) else "api"

matched every 5xx on its second branch and named it a timeout.

The string matters beyond the label. `ingest_aap_collection_status` stores
`f"AAP collection unavailable: {error_type}"` as the day's `normalized_error`
for a controller, keyed by date (`collection-<date>`) rather than by occurrence,
so the first failure of the day fixes the wording — and a wrong wording is then
the only one that day's record ever carries.
"""

import urllib.error

import pytest

from collectors.aap.collect_aap import _collection_error_type


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://prod0.example/api/v2/jobs/", code=code,
        msg="Internal Server Error", hdrs=None, fp=None,
    )


def test_http_error_is_a_urlerror():
    """The premise of the bug: 5xx satisfies the timeout test if asked second."""
    assert isinstance(_http_error(500), urllib.error.URLError)


@pytest.mark.parametrize("code", (500, 502, 503, 504))
def test_server_error_is_not_a_timeout(code):
    assert _collection_error_type(_http_error(code)) == "api"


@pytest.mark.parametrize("code", (401, 403))
def test_auth_rejection_is_authentication(code):
    assert _collection_error_type(_http_error(code)) == "authentication"


def test_socket_timeout_is_a_timeout():
    assert _collection_error_type(TimeoutError("timed out")) == "timeout"


def test_wrapped_urlerror_timeout_is_a_timeout():
    """urllib sometimes wraps the socket timeout instead of raising it."""
    exc = urllib.error.URLError(TimeoutError("timed out"))
    assert _collection_error_type(exc) == "timeout"


def test_connection_refused_is_a_timeout():
    """A refused connection is still a transport failure, not an API answer."""
    exc = urllib.error.URLError(ConnectionRefusedError("Connection refused"))
    assert _collection_error_type(exc) == "timeout"


def test_anything_else_is_an_api_failure():
    assert _collection_error_type(ValueError("bad json")) == "api"
