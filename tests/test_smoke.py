"""Smoke tests for cinc_systems_mcp — no live API calls required.

Built with ``respx`` (industry-standard httpx mocking) + ``pytest-asyncio``.
The pattern: each test sets up respx routes that intercept the actual
``httpx.AsyncClient``, then calls client methods and asserts on the request
shape (URL, headers, params) and the parsed response.

CINC Systems V1 API is per-tenant:
  Base URL: https://<subdomain>.cincsys.com
  Path:     /api/management/<mgmt_id>/<resource>
  Auth:     Authorization: <opaque-api-key>  (no Bearer prefix)
"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import respx
from hypothesis import given, settings
from hypothesis import strategies as st
from mcp.server.fastmcp.exceptions import ToolError

from cinc_systems_mcp import (
    CincSystemsAPIError,
    CincSystemsAuthError,
    CincSystemsClient,
    CincSystemsConnectionError,
    CincSystemsNotFoundError,
    CincSystemsRateLimitError,
)
from cinc_systems_mcp import server as _cinc_systems_mcp_server
from cinc_systems_mcp.audit import audit_tool_call
from cinc_systems_mcp.server import _format_error, _json

# --- Test constants --------------------------------------------------------

TEST_BASE_URL = "https://acme-mgmt.cincsys.com"
TEST_MGMT_ID = "1234"
TEST_API_KEY = "test-key-abc123"


# --- Fixtures --------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CINC_SYSTEMS_API_KEY", TEST_API_KEY)
    monkeypatch.setenv("CINC_SYSTEMS_MGMT_ID", TEST_MGMT_ID)
    monkeypatch.setenv("CINC_SYSTEMS_BASE_URL", TEST_BASE_URL)


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CincSystemsClient]:
    _env(monkeypatch)
    c = CincSystemsClient()
    try:
        yield c
    finally:
        await c.aclose()


def _url(resource: str) -> str:
    """Build the per-tenant URL CINC V1 API expects."""
    return f"{TEST_BASE_URL}/api/management/{TEST_MGMT_ID}/{resource}"


# --- Client construction --------------------------------------------------


def test_client_missing_api_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CINC_SYSTEMS_API_KEY", raising=False)
    monkeypatch.setenv("CINC_SYSTEMS_MGMT_ID", TEST_MGMT_ID)
    monkeypatch.setenv("CINC_SYSTEMS_BASE_URL", TEST_BASE_URL)
    with pytest.raises(CincSystemsAuthError) as exc_info:
        CincSystemsClient()
    assert "CINC_SYSTEMS_API_KEY" in str(exc_info.value)


def test_client_missing_mgmt_id_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CINC_SYSTEMS_API_KEY", TEST_API_KEY)
    monkeypatch.delenv("CINC_SYSTEMS_MGMT_ID", raising=False)
    monkeypatch.setenv("CINC_SYSTEMS_BASE_URL", TEST_BASE_URL)
    with pytest.raises(CincSystemsAuthError) as exc_info:
        CincSystemsClient()
    assert "CINC_SYSTEMS_MGMT_ID" in str(exc_info.value)


def test_client_missing_base_url_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CINC_SYSTEMS_API_KEY", TEST_API_KEY)
    monkeypatch.setenv("CINC_SYSTEMS_MGMT_ID", TEST_MGMT_ID)
    monkeypatch.delenv("CINC_SYSTEMS_BASE_URL", raising=False)
    with pytest.raises(CincSystemsAuthError) as exc_info:
        CincSystemsClient()
    assert "CINC_SYSTEMS_BASE_URL" in str(exc_info.value)


def test_client_uses_env_when_no_args(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    c = CincSystemsClient()
    assert c._api_key == TEST_API_KEY
    assert c._mgmt_id == TEST_MGMT_ID
    assert c._base_url == TEST_BASE_URL


@pytest.mark.asyncio
async def test_client_aclose_closes_underlying_httpx_client(
    client: CincSystemsClient,
) -> None:
    assert not client._client.is_closed
    await client.aclose()
    assert client._client.is_closed


# --- Auth header uses opaque token (NOT Bearer) ---------------------------


@pytest.mark.asyncio
@respx.mock
async def test_auth_header_is_opaque_not_bearer(client: CincSystemsClient) -> None:
    route = respx.get(_url("associations")).mock(return_value=httpx.Response(200, json=[]))
    await client.list_associations()
    sent = route.calls[0].request
    assert sent.headers["Authorization"] == TEST_API_KEY
    # CINC V1 REJECTS Bearer-prefixed tokens; make sure we don't send one.
    assert not sent.headers["Authorization"].startswith("Bearer ")


# --- HTTP status code mapping ---------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_404_raises_not_found(client: CincSystemsClient) -> None:
    respx.get(_url("associations")).mock(
        return_value=httpx.Response(404, json={"message": "no such thing"})
    )
    with pytest.raises(CincSystemsNotFoundError) as exc_info:
        await client.list_associations()
    assert exc_info.value.http_status == 404


@pytest.mark.asyncio
@respx.mock
async def test_401_raises_auth_error(client: CincSystemsClient) -> None:
    respx.get(_url("associations")).mock(return_value=httpx.Response(401, text="bad token"))
    with pytest.raises(CincSystemsAuthError) as exc_info:
        await client.list_associations()
    assert exc_info.value.http_status == 401


@pytest.mark.asyncio
@respx.mock
async def test_429_includes_retry_after(client: CincSystemsClient) -> None:
    respx.get(_url("associations")).mock(
        return_value=httpx.Response(429, headers={"retry-after": "2.5"}, text="slow")
    )
    with pytest.raises(CincSystemsRateLimitError) as exc_info:
        await client.list_associations()
    assert exc_info.value.retry_after == 2.5


@pytest.mark.asyncio
@respx.mock
async def test_500_captures_request_id(client: CincSystemsClient) -> None:
    respx.get(_url("associations")).mock(
        return_value=httpx.Response(500, headers={"x-request-id": "req-abc"}, text="boom")
    )
    with pytest.raises(CincSystemsAPIError) as exc_info:
        await client.list_associations()
    assert exc_info.value.request_id == "req-abc"


@pytest.mark.asyncio
@respx.mock
async def test_connection_error_wrapped(client: CincSystemsClient) -> None:
    respx.get(_url("associations")).mock(side_effect=httpx.ConnectError("DNS failure"))
    with pytest.raises(CincSystemsConnectionError):
        await client.list_associations()


# --- Retry with exponential backoff ---------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_429_is_retried_then_raises(client: CincSystemsClient) -> None:
    route = respx.get(_url("associations")).mock(return_value=httpx.Response(429, text="slow"))
    client._max_retries = 2
    with pytest.raises(CincSystemsRateLimitError):
        await client.list_associations()
    assert route.call_count == 3  # initial + 2 retries


@pytest.mark.asyncio
@respx.mock
async def test_5xx_eventually_succeeds_after_retry(client: CincSystemsClient) -> None:
    route = respx.get(_url("associations")).mock(
        side_effect=[
            httpx.Response(502, text="bad gateway"),
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, json=[{"assocCode": "HOA1", "Associationname": "Cypress Run"}]),
        ]
    )
    client._max_retries = 3
    result = await client.list_associations()
    assert result == [{"assocCode": "HOA1", "Associationname": "Cypress Run"}]
    assert route.call_count == 3


# --- Path includes mgmt_id ------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_path_includes_mgmt_id(client: CincSystemsClient) -> None:
    """Every API call must include /api/management/<mgmt_id>/<resource>."""
    route = respx.get(_url("associations")).mock(return_value=httpx.Response(200, json=[]))
    await client.list_associations()
    assert route.called
    # respx normalizes the URL — check the path component.
    sent_url = str(route.calls[0].request.url)
    assert f"/api/management/{TEST_MGMT_ID}/associations" in sent_url


@pytest.mark.asyncio
@respx.mock
async def test_list_associations_with_filter(client: CincSystemsClient) -> None:
    route = respx.get(_url("associations")).mock(
        return_value=httpx.Response(
            200, json=[{"Associationname": "Cypress Run", "Numberofunits": 142}]
        )
    )
    result = await client.list_associations(assoc_code="HOA042")
    assert len(result) == 1
    assert result[0]["Associationname"] == "Cypress Run"
    sent_url = str(route.calls[0].request.url)
    assert "assocCode=HOA042" in sent_url


@pytest.mark.asyncio
@respx.mock
async def test_list_homeowners_with_filters(client: CincSystemsClient) -> None:
    route = respx.get(_url("homeowners")).mock(return_value=httpx.Response(200, json=[]))
    await client.list_homeowners(assoc_code="HOA042", last_name="Smith")
    sent_url = str(route.calls[0].request.url)
    assert "assocCode=HOA042" in sent_url
    assert "lastName=Smith" in sent_url


@pytest.mark.asyncio
@respx.mock
async def test_list_acc_with_status_filter(client: CincSystemsClient) -> None:
    route = respx.get(_url("acc")).mock(return_value=httpx.Response(200, json=[]))
    await client.list_acc(assoc_code="HOA042", status="pending")
    sent_url = str(route.calls[0].request.url)
    assert "status=pending" in sent_url


@pytest.mark.asyncio
@respx.mock
async def test_create_acc_posts_body(client: CincSystemsClient) -> None:
    route = respx.post(_url("acc")).mock(
        return_value=httpx.Response(201, json={"id": 99, "status": "pending"})
    )
    body = {
        "assocCode": "HOA042",
        "homeownerId": "9876",
        "description": "Repaint front door navy blue",
        "requestType": "paint",
    }
    result = await client.create_acc(body=body)
    assert result == {"id": 99, "status": "pending"}
    sent_body = json.loads(route.calls[0].request.content)
    assert sent_body["assocCode"] == "HOA042"
    assert sent_body["requestType"] == "paint"


@pytest.mark.asyncio
@respx.mock
async def test_list_documents_with_type_filter(client: CincSystemsClient) -> None:
    route = respx.get(_url("documents")).mock(return_value=httpx.Response(200, json=[]))
    await client.list_documents(assoc_code="HOA042", doc_type="bylaws")
    sent_url = str(route.calls[0].request.url)
    assert "docType=bylaws" in sent_url


@pytest.mark.asyncio
@respx.mock
async def test_list_post_charges_with_since_filter(client: CincSystemsClient) -> None:
    route = respx.get(_url("postcharges")).mock(return_value=httpx.Response(200, json=[]))
    await client.list_post_charges(assoc_code="HOA042", since="2026-01-01")
    sent_url = str(route.calls[0].request.url)
    assert "since=2026-01-01" in sent_url


@pytest.mark.asyncio
@respx.mock
async def test_list_call_logs_with_days_filter(client: CincSystemsClient) -> None:
    route = respx.get(_url("calllogs")).mock(return_value=httpx.Response(200, json=[]))
    await client.list_call_logs(assoc_code="HOA042", days=7)
    sent_url = str(route.calls[0].request.url)
    assert "days=7" in sent_url


@pytest.mark.asyncio
@respx.mock
async def test_get_homeowner_404_raises_not_found(client: CincSystemsClient) -> None:
    respx.get(_url("homeowners/9999")).mock(
        return_value=httpx.Response(404, json={"message": "not found"})
    )
    with pytest.raises(CincSystemsNotFoundError):
        await client.get_homeowner("9999")


# --- Property-based test for JSON serialization ---------------------------


@given(st.dictionaries(st.text(min_size=1), st.integers() | st.text() | st.booleans(), max_size=10))
@settings(max_examples=50, deadline=None)
def test_json_serialization_round_trip(d: dict[str, Any]) -> None:
    try:
        json.loads(_json(d))
    except (TypeError, ValueError):
        pytest.skip("non-JSON value")
    assert json.loads(_json(d)) == d


# --- Server error helpers -------------------------------------------------


def test_format_error_auth_suggests_env_var() -> None:
    msg = _format_error(CincSystemsAuthError("bad"))
    assert "CINC_SYSTEMS_API_KEY" in msg
    assert "CINC_SYSTEMS_MGMT_ID" in msg
    assert "CINC_SYSTEMS_BASE_URL" in msg


def test_format_error_404_says_not_found() -> None:
    msg = _format_error(CincSystemsNotFoundError("missing"))
    assert "not found" in msg.lower()


def test_format_error_429_includes_retry_after() -> None:
    msg = _format_error(CincSystemsRateLimitError("slow", retry_after=5.0))
    assert "Retry in 5.0s" in msg or "Retry in 5s" in msg


def test_format_error_connection_says_network() -> None:
    msg = _format_error(CincSystemsConnectionError("dns"))
    assert "network" in msg.lower()


def test_format_error_generic() -> None:
    msg = _format_error(ValueError("nope"))
    assert "Unexpected" in msg


def test_error_repr_includes_structured_fields() -> None:
    err = CincSystemsAPIError("boom", http_status=500, error_code="oops", request_id="req-1")
    r = repr(err)
    assert "http_status=500" in r
    assert "error_code='oops'" in r
    assert "request_id='req-1'" in r


# --- Security regression: tools must raise (not return string) so FastMCP ---
# sets isError=true on the response. The Blackwell Systems audit (54 MCPs /
# 20 bugs, 9/25 default-input crashes) flagged the pattern of returning
# error messages as plain string content — agents can't distinguish a
# successful tool call returning an error-shaped string from a real failure,
# so they may retry indefinitely. FastMCP only sets ``isError: true`` when
# a tool raises. We verify our tools do NOT regress to that pattern.


@pytest.mark.asyncio
@respx.mock
async def test_tool_error_sets_iserror_true() -> None:
    """FastMCP must wrap the raised exception → sets isError=true over the wire."""
    os.environ["CINC_SYSTEMS_API_KEY"] = TEST_API_KEY
    os.environ["CINC_SYSTEMS_MGMT_ID"] = TEST_MGMT_ID
    os.environ["CINC_SYSTEMS_BASE_URL"] = TEST_BASE_URL

    respx.get(_url("associations")).mock(return_value=httpx.Response(401, text=""))

    with pytest.raises(ToolError) as exc_info:
        await _cinc_systems_mcp_server.mcp.call_tool("health_check", {})

    msg = str(exc_info.value)
    assert msg  # non-empty; the assertion just proves we raised (not returned a string)
    # When returning a string (OLD pattern), pytest.raises would NOT fire -
    # call_tool would return a TextContent with the message and isError=False.
    # The fact that we got here means the tool raised, which means FastMCP
    # will set isError=true on the wire response.


# --- Audit logger --------------------------------------------------------
# Each tool call writes a JSONL record to stderr (or a file via env var).
# We verify the context manager emits a valid record on success and on error.


def test_audit_emits_jsonl_on_success(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("noop", {"x": 1}) as audit:
        audit.set_result("done")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "noop"
    assert record["args"] == {"x": 1}
    assert record["result_size"] == len(b"done")
    assert record["is_error"] is False
    assert record["error_type"] is None
    assert isinstance(record["duration_ms"], int)
    assert record["duration_ms"] >= 0


def test_audit_records_error_type(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(RuntimeError), audit_tool_call("boom", {}):
        raise RuntimeError("kapow")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "boom"
    assert record["is_error"] is True
    assert record["error_type"] == "RuntimeError"


def test_audit_redacts_secret_fields(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("login", {"username": "alice", "api_key": "s3cret"}) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["args"]["username"] == "alice"
    assert record["args"]["api_key"] == "***REDACTED***"
