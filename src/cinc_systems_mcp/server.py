"""cinc_systems_mcp MCP server.

Exposes the CINC Systems (HOA / community association management) REST API
as MCP tools so Claude / Cursor / any MCP client can read and (for ACC and
vendors) write to the CINC account.

Quick start::

    pip install -e .
    export CINC_SYSTEMS_API_KEY=<opaque-token>
    export CINC_SYSTEMS_MGMT_ID=<integer>
    export CINC_SYSTEMS_BASE_URL=https://<subdomain>.cincsys.com
    cinc_systems_mcp
"""

from __future__ import annotations

import json
import sys
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

from .audit import audit_tool_call
from .client import CincSystemsClient
from .exceptions import (
    CincSystemsAPIError,
    CincSystemsAuthError,
    CincSystemsConnectionError,
    CincSystemsError,
    CincSystemsNotFoundError,
    CincSystemsRateLimitError,
)

log = structlog.get_logger(__name__)


def _format_error(e: Exception) -> str:
    """Render any CINC Systems error as a human-readable MCP tool response.

    NOTE: this is only used for the message returned via the exception
    path — the tools themselves raise (not return a string) so FastMCP
    sets isError=true on the wire. See ``test_tool_error_sets_iserror_true``.
    """
    if isinstance(e, CincSystemsAuthError):
        return (
            "Authentication failed against CINC Systems. "
            "Check CINC_SYSTEMS_API_KEY, CINC_SYSTEMS_MGMT_ID, and "
            "CINC_SYSTEMS_BASE_URL. Details: " + str(e)
        )
    if isinstance(e, CincSystemsNotFoundError):
        return f"Resource not found: {e}"
    if isinstance(e, CincSystemsRateLimitError):
        wait = f" Retry in {e.retry_after}s." if e.retry_after else ""
        return f"CINC Systems rate limit hit.{wait} Slow down."
    if isinstance(e, CincSystemsConnectionError):
        return f"Network failure talking to CINC Systems: {e}"
    if isinstance(e, CincSystemsAPIError):
        request_id = f" (request_id: {e.request_id})" if e.request_id else ""
        return f"CINC Systems API error (HTTP {e.http_status}){request_id}: {e}"
    if isinstance(e, CincSystemsError):
        return f"CINC Systems error: {e}"
    return f"Unexpected error: {e!r}"


def _json(data: Any) -> str:
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


mcp = FastMCP(
    "cinc_systems_mcp",
    instructions=(
        "Tools for CINC Systems — the leading US community-association-management "
        "(CAM / HOA / condo) platform. 50K+ communities and 6M+ doors. "
        "Read associations, homeowners, ACC (Architectural Control Committee) "
        "requests, vendors, aged balances, call logs, documents, flagged "
        "collections, and post charges. Create ACC requests and update vendors. "
        "All tools are scoped to a single management company "
        "(CINC_SYSTEMS_MGMT_ID). If you get a 401/403, the management_id, "
        "base URL, or API key is wrong — verify all three."
    ),
)


def _client() -> CincSystemsClient:
    return CincSystemsClient()


# --- Diagnostic ------------------------------------------------------------


@mcp.tool()
async def health_check() -> str:
    """Verify the CINC Systems credentials work.

    Use this first whenever any other tool fails. Calls the cheapest
    read endpoint (list_associations) so a 401/403 proves the auth is
    wired correctly, and a 200 proves the base URL + mgmt_id are valid.
    """
    with audit_tool_call("health_check", {}) as audit:
        try:
            result = await _client().list_associations()
        except CincSystemsError:
            # Re-raise so FastMCP sets isError=true on the wire response.
            # Returning the error string (OLD pattern) makes the agent
            # retry indefinitely because it can't tell the tool failed.
            raise
        out = _json({"status": "ok", "association_count": len(result)})
        audit.set_result(out)
        return out


# --- Associations ----------------------------------------------------------


@mcp.tool()
async def list_associations(assoc_code: str | None = None) -> str:
    """List all HOAs / condos / associations under the current management_id.

    Use when: "show me every association we manage", "list all our HOAs".
    Example: assoc_code=None returns all 50+ associations.
    If assoc_code is given, returns at most one matching association.

    Each record includes assoc code, name, address, manager, region,
    office, and unit count.
    """
    with audit_tool_call("list_associations", {"assoc_code": assoc_code}) as audit:
        try:
            result = await _client().list_associations(assoc_code=assoc_code)
        except CincSystemsError:
            raise
        out = _json(result)
        audit.set_result(out)
        return out


@mcp.tool()
async def get_association(assoc_code: str) -> str:
    """Get one HOA / association by its code (e.g. "HOA001").

    Use when: "look up HOA 42", "what's the address for Cypress Run?".
    Example: assoc_code="HOA042" returns the full association record
    (address, manager, region, office, unit count).
    """
    with audit_tool_call("get_association", {"assoc_code": assoc_code}) as audit:
        try:
            result = await _client().get_association(assoc_code=assoc_code)
        except CincSystemsError:
            raise
        out = _json(result)
        audit.set_result(out)
        return out


# --- Homeowners ------------------------------------------------------------


@mcp.tool()
async def list_homeowners(
    assoc_code: str | None = None,
    last_name: str | None = None,
) -> str:
    """List homeowners under the current management_id.

    Use when: "show me every homeowner in HOA 42", "find homeowners
    with last name Smith". Returns basic records: name, address,
    association, contact info.
    """
    with audit_tool_call(
        "list_homeowners",
        {"assoc_code": assoc_code, "last_name": last_name},
    ) as audit:
        try:
            result = await _client().list_homeowners(assoc_code=assoc_code, last_name=last_name)
        except CincSystemsError:
            raise
        out = _json(result)
        audit.set_result(out)
        return out


@mcp.tool()
async def get_homeowner(homeowner_id: str) -> str:
    """Get one homeowner by their CINC homeowner ID.

    Use when: "open the record for homeowner 9876".
    """
    with audit_tool_call("get_homeowner", {"homeowner_id": homeowner_id}) as audit:
        try:
            result = await _client().get_homeowner(homeowner_id)
        except CincSystemsError:
            raise
        out = _json(result)
        audit.set_result(out)
        return out


# --- ACC (Architectural Control Committee) ---------------------------------


@mcp.tool()
async def list_acc(
    assoc_code: str | None = None,
    status: str | None = None,
) -> str:
    """List ACC (Architectural Control Committee) requests.

    ACC is the workflow for homeowner-initiated property modifications
    (paint, fences, additions, etc.) that the HOA board reviews.

    Use when: "what ACC requests are pending in HOA 42?",
    "show me the approved ACC requests this quarter".
    Status filter accepts values like "pending", "approved", "denied"
    (exact strings depend on the tenant config).
    """
    with audit_tool_call(
        "list_acc",
        {"assoc_code": assoc_code, "status": status},
    ) as audit:
        try:
            result = await _client().list_acc(assoc_code=assoc_code, status=status)
        except CincSystemsError:
            raise
        out = _json(result)
        audit.set_result(out)
        return out


@mcp.tool()
async def create_acc(body: dict[str, Any]) -> str:
    """Create a new ACC (Architectural Control Committee) request.

    Use when: "log an ACC request for homeowner 9876 in HOA 42 to
    repaint the front door navy blue". The body shape depends on the
    tenant config but typically includes: assocCode, homeownerId,
    description, requestType (e.g. "paint", "fence", "addition").

    Returns the created ACC record. Confirm the body shape with
    list_acc first if you're unsure which fields the tenant requires.
    """
    with audit_tool_call("create_acc", {"body": body}) as audit:
        try:
            result = await _client().create_acc(body=body)
        except CincSystemsError:
            raise
        out = _json(result)
        audit.set_result(out)
        return out


# --- Vendors ---------------------------------------------------------------


@mcp.tool()
async def list_vendors(assoc_code: str | None = None) -> str:
    """List vendors the management company works with.

    Use when: "show me all the landscapers we use",
    "list vendors in HOA 42". Vendors are contractors (landscapers,
    plumbers, pool service, etc.) tracked across all the associations
    the management company runs.
    """
    with audit_tool_call("list_vendors", {"assoc_code": assoc_code}) as audit:
        try:
            result = await _client().list_vendors(assoc_code=assoc_code)
        except CincSystemsError:
            raise
        out = _json(result)
        audit.set_result(out)
        return out


@mcp.tool()
async def update_vendor(vendor_id: str, body: dict[str, Any]) -> str:
    """Update a vendor's record (insurance, contact, status).

    Use when: "mark vendor 42's insurance as expired",
    "update the contact phone for vendor 88".
    The body shape depends on the tenant config.
    """
    with audit_tool_call(
        "update_vendor",
        {"vendor_id": vendor_id, "body": body},
    ) as audit:
        try:
            result = await _client().update_vendor(vendor_id=vendor_id, body=body)
        except CincSystemsError:
            raise
        out = _json(result)
        audit.set_result(out)
        return out


# --- Aged Balances ---------------------------------------------------------


@mcp.tool()
async def list_aged_balances(assoc_code: str | None = None) -> str:
    """List aged balances (delinquent accounts by 30/60/90+ day buckets).

    The single most important collections report for an HOA manager.
    Use when: "who's overdue in HOA 42?", "show me accounts 90+ days
    past due across all our associations".

    Each record is broken into aging buckets (0-30, 31-60, 61-90, 90+)
    so the manager can prioritize collections actions.
    """
    with audit_tool_call("list_aged_balances", {"assoc_code": assoc_code}) as audit:
        try:
            result = await _client().list_aged_balances(assoc_code=assoc_code)
        except CincSystemsError:
            raise
        out = _json(result)
        audit.set_result(out)
        return out


# --- Call Logs -------------------------------------------------------------


@mcp.tool()
async def list_call_logs(
    assoc_code: str | None = None,
    days: int | None = None,
) -> str:
    """List call log entries (inbound / outbound HOA calls).

    Use when: "show me this week's call log for HOA 42",
    "what calls did we get yesterday?". Call logs are the audit trail
    of every phone call the management office has with a homeowner,
    vendor, or board member. Often the AI agent will draft a new
    call log entry from a call transcript (this is a read endpoint;
    create via the CINC web UI or contact CINC for the write API).
    """
    with audit_tool_call(
        "list_call_logs",
        {"assoc_code": assoc_code, "days": days},
    ) as audit:
        try:
            result = await _client().list_call_logs(assoc_code=assoc_code, days=days)
        except CincSystemsError:
            raise
        out = _json(result)
        audit.set_result(out)
        return out


# --- Documents -------------------------------------------------------------


@mcp.tool()
async def list_documents(
    assoc_code: str | None = None,
    doc_type: str | None = None,
) -> str:
    """List documents in the CINC document vault.

    Use when: "where are the CC&Rs for HOA 42?", "show me the latest
    board meeting minutes", "list all vendor contracts".

    Document types include "minutes", "bylaws", "contract", "rules",
    and "insurance". AI agents can read these to answer governing
    document questions, draft board packets, or summarize vendor
    contracts.
    """
    with audit_tool_call(
        "list_documents",
        {"assoc_code": assoc_code, "doc_type": doc_type},
    ) as audit:
        try:
            result = await _client().list_documents(assoc_code=assoc_code, doc_type=doc_type)
        except CincSystemsError:
            raise
        out = _json(result)
        audit.set_result(out)
        return out


# --- Flagged Collections ---------------------------------------------------


@mcp.tool()
async def list_flagged_collections(assoc_code: str | None = None) -> str:
    """List accounts flagged for attorney referral (serious delinquency).

    Use when: "who do we need to send to the attorney this month?",
    "show me accounts flagged for collections in HOA 42".

    Flagged collections is the report that drives the manager's
    decision to escalate a delinquent account to legal action.
    """
    with audit_tool_call("list_flagged_collections", {"assoc_code": assoc_code}) as audit:
        try:
            result = await _client().list_flagged_collections(assoc_code=assoc_code)
        except CincSystemsError:
            raise
        out = _json(result)
        audit.set_result(out)
        return out


# --- Post Charges ----------------------------------------------------------


@mcp.tool()
async def list_post_charges(
    assoc_code: str | None = None,
    since: str | None = None,
) -> str:
    """List recently posted charges (assessments, fines, fees).

    Use when: "what charges did we post this month?",
    "show me the January assessments in HOA 42".

    The post charges feed is the audit trail for every charge posted
    to a homeowner account — monthly assessments, late fees, violation
    fines, special assessments. Since filter accepts ISO-8601 dates
    like "2026-01-01".
    """
    with audit_tool_call(
        "list_post_charges",
        {"assoc_code": assoc_code, "since": since},
    ) as audit:
        try:
            result = await _client().list_post_charges(assoc_code=assoc_code, since=since)
        except CincSystemsError:
            raise
        out = _json(result)
        audit.set_result(out)
        return out


def main() -> None:
    try:
        mcp.run()
    except CincSystemsAuthError as e:
        log.error("server.auth_failed_on_start", error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
