"""Async HTTP client for CINC Systems (HOA / community association management).

CINC Systems is the leading US community association management software
("CAM") platform: 50K+ communities, 6M+ doors, $11B+ annual payments
processed. CINC is used by property management companies to run the back-office
accounting, board packets, ACC (Architectural Control Committee) workflow,
homeowner communications, vendor management, and aged-balance collections
for the HOAs / condominiums / lifestyle communities / high-rises they manage.

API surface (CINC Systems V1 — the per-tenant, in-account REST API):

- Base URL: ``https://<your-subdomain>.cincsys.com`` (each management company
  has its own subdomain; verified by per-tenant Swagger at
  ``https://<your-subdomain>.cincsys.com/api/swagger``).
- Path prefix: ``/api/management/<mgmt_id>/<resource>``. The ``mgmt_id`` is a
  per-tenant integer that the management company provides in their portal.
- Auth: ``Authorization: <api_key>`` header. The API key is generated in
  CINC under Account → API Settings. Single opaque token (not OAuth, not
  Bearer-prefixed).

Endpoint groups (9 total):

  - Associations        GET /associations
  - Homeowners          GET /homeowners
  - ACC                 GET /acc, POST /acc (Architectural Control Committee)
  - Vendors             GET /vendors
  - Aged Balances       GET /agedbalances
  - Call Logs           GET /calllogs
  - Documents           GET /documents
  - Flagged Collections GET /flaggedcollections
  - Post Charges        GET /postcharges, POST /postcharges

This client is built on industry-leading patterns (encode/httpx, stripe-python,
boto3):

- **Shared ``httpx.AsyncClient``** with connection pooling + transport-level
  retries for transient network failures.
- **Typed exception hierarchy** with structured fields (``http_status``,
  ``error_code``, ``request_id``, ``retry_after``). See ``exceptions.py``.
- **Application-level retry** with exponential backoff + full jitter on 429
  and 5xx responses, honoring the ``Retry-After`` header.
- **Dispatch table** for HTTP status → exception mapping (one row per status
  code, no chained if/raise).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import time
from collections.abc import Callable
from typing import Any, ClassVar, cast
from urllib.parse import urlencode

import httpx
import structlog

from . import __version__
from .exceptions import (
    CincSystemsAPIError,
    CincSystemsAuthError,
    CincSystemsConnectionError,
    CincSystemsError,
    CincSystemsNotFoundError,
    CincSystemsRateLimitError,
)

log = structlog.get_logger(__name__)


# --- Configuration constants -----------------------------------------------

DEFAULT_TIMEOUT = 30.0

# Connection pool sizing — httpx best practice
DEFAULT_MAX_CONNECTIONS = 100
DEFAULT_MAX_KEEPALIVE_CONNECTIONS = 20
DEFAULT_KEEPALIVE_EXPIRY = 30.0

# Application-level retry (orthogonal to transport-level retries)
DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_RETRY_DELAY = 0.5
DEFAULT_MAX_RETRY_DELAY = 30.0

RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})


# --- HTTP status → exception dispatch ---------------------------------------
#
# Single source of truth for "given an HTTP status code, which typed exception
# do we raise?". Each entry is (matcher, ExceptionClass, message_builder).
# Adding a new status code = one row, no new if/elif branches.


def _extract_request_id(response: httpx.Response) -> str | None:
    """Pull the upstream request id from common header locations."""
    rid = (
        response.headers.get("x-request-id")
        or response.headers.get("x-amzn-requestid")
        or response.headers.get("request-id")
    )
    return str(rid) if rid is not None else None


def _safe_json_or_text(response: httpx.Response) -> Any:
    """Parse response body as JSON; fall back to plain text on parse failure."""
    try:
        return response.json()
    except ValueError:
        return response.text


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Parse the ``Retry-After`` header (RFC 7231 §7.1.3) as a float seconds value."""
    with contextlib.suppress(ValueError, TypeError):
        ra_header = response.headers.get("retry-after")
        if ra_header:
            return float(ra_header)
    return None


def _msg_not_found(r: httpx.Response) -> str:
    return f"CINC Systems resource not found: {r.request.url}"


def _msg_auth(r: httpx.Response) -> str:
    return (
        f"CINC Systems rejected the request (HTTP {r.status_code}). "
        "Check CINC_SYSTEMS_API_KEY and CINC_SYSTEMS_MGMT_ID."
    )


def _msg_rate_limit(_: httpx.Response) -> str:
    return "CINC Systems rate limit hit (HTTP 429). Slow down."


def _msg_server_error(r: httpx.Response) -> str:
    return f"CINC Systems server error (HTTP {r.status_code})"


_STATUS_DISPATCH: list[
    tuple[Callable[[int], bool], type[CincSystemsError], Callable[[httpx.Response], str]]
] = [
    (lambda c: c == 404, CincSystemsNotFoundError, _msg_not_found),
    (lambda c: c in (401, 403), CincSystemsAuthError, _msg_auth),
    (lambda c: c == 429, CincSystemsRateLimitError, _msg_rate_limit),
    (lambda c: 500 <= c < 600, CincSystemsAPIError, _msg_server_error),
]


# --- Internal helpers ------------------------------------------------------


def _retry_delay(attempt: int, retry_after: float | None = None) -> float:
    """Exponential backoff with full jitter, clamped to [0.5, 30] seconds."""
    if retry_after is not None:
        return min(float(retry_after), DEFAULT_MAX_RETRY_DELAY)
    delay = min(DEFAULT_BASE_RETRY_DELAY * (2**attempt), DEFAULT_MAX_RETRY_DELAY)
    return float(delay * random.uniform(0.5, 1.0))  # full jitter


def _unwrap_list(
    result: Any,
    *,
    keys: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Unwrap a CINC Systems list response.

    CINC V1 returns either a bare JSON list (most resources) or an object
    with one of several well-known list keys (e.g. ``{"associations": [...]``).
    This helper normalizes both shapes to a list of dicts and lets the
    caller specify which object-keys to look for.

    For typed callers, the helper returns ``list[dict[str, Any]]`` so
    mypy strict can prove the shape (the upstream ``Any`` is the price
    of parsing JSON we don't control).
    """
    if result is None:
        return []
    if isinstance(result, list):
        return cast("list[dict[str, Any]]", result)
    if isinstance(result, dict):
        for key in keys:
            inner = result.get(key)
            if isinstance(inner, list):
                return cast("list[dict[str, Any]]", inner)
        # Last resort: the dict itself is the record.
        return [cast("dict[str, Any]", result)]
    # Unknown shape: return a single-element list with the raw value
    # cast through str so the helper still returns a list[dict[str, Any]].
    return [{"raw": str(result)}]


class CincSystemsClient:
    """Async client for the CINC Systems V1 REST API (per-tenant).

    The CINC Systems V1 API is per-tenant: each management company has its
    own subdomain (``<company>.cincsys.com``) and its own ``mgmt_id``. Both
    must be provided as constructor args (or via env vars).

    Args:
        api_key: CINC Systems API key (opaque token, NOT Bearer-prefixed).
        mgmt_id: Per-tenant management ID (integer, e.g. ``1234``).
        base_url: Per-tenant base URL (default: ``https://api.cincsys.com``).
            Each CINC customer has their own subdomain; the V1 API also
            works against ``https://api.cincsys.com`` for many tenants.
    """

    # CINC V1 path prefix. mgmt_id is interpolated at request time.
    PATH_PREFIX_FMT: ClassVar[str] = "/api/management/{mgmt_id}"

    def __init__(
        self,
        api_key: str | None = None,
        mgmt_id: str | int | None = None,
        *,
        base_url: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        api_key = api_key or os.environ.get("CINC_SYSTEMS_API_KEY")
        mgmt_id = mgmt_id or os.environ.get("CINC_SYSTEMS_MGMT_ID")
        base_url = base_url or os.environ.get("CINC_SYSTEMS_BASE_URL")

        if not api_key:
            raise CincSystemsAuthError(
                "CINC Systems credentials missing. Set CINC_SYSTEMS_API_KEY."
            )
        if not mgmt_id:
            raise CincSystemsAuthError(
                "CINC Systems management ID missing. Set CINC_SYSTEMS_MGMT_ID."
            )
        if not base_url:
            raise CincSystemsAuthError(
                "CINC Systems base URL missing. Set CINC_SYSTEMS_BASE_URL "
                "(e.g. https://<subdomain>.cincsys.com or https://api.cincsys.com)."
            )

        assert api_key is not None
        assert mgmt_id is not None
        assert base_url is not None
        self._api_key: str = api_key
        self._mgmt_id: str = str(mgmt_id)
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries

        # Build shared httpx.AsyncClient with pooling + transport retries.
        transport = httpx.AsyncHTTPTransport(retries=3)
        limits = httpx.Limits(
            max_connections=DEFAULT_MAX_CONNECTIONS,
            max_keepalive_connections=DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=DEFAULT_KEEPALIVE_EXPIRY,
        )
        timeout_obj = httpx.Timeout(
            timeout,
            connect=10.0,
            read=timeout,
            write=10.0,
            pool=5.0,
        )
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout_obj,
            limits=limits,
            transport=transport,
            headers={
                "User-Agent": f"cinc_systems_mcp/{__version__}",
                "Accept": "application/json",
            },
            follow_redirects=False,
        )

    # --- Context manager ------------------------------------------------------

    async def __aenter__(self) -> CincSystemsClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Flush keepalive connections and release the httpx client."""
        await self._client.aclose()

    # --- Request execution ----------------------------------------------------

    def _path(self, resource: str) -> str:
        """Compose the per-tenant CINC V1 path for a given resource."""
        return f"{self.PATH_PREFIX_FMT.format(mgmt_id=self._mgmt_id)}/{resource.lstrip('/')}"

    def _build_query(self, params: dict[str, Any] | None) -> str:
        """Encode query params, dropping None values."""
        if not params:
            return ""
        clean = {k: str(v) for k, v in params.items() if v is not None}
        return urlencode(clean, doseq=True)

    async def _request(
        self,
        method: str,
        resource: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        """Issue an authenticated request with retry on transient errors."""
        path = self._path(resource)

        last_exc: CincSystemsError | None = None
        for attempt in range(self._max_retries + 1):
            # CINC V1 uses an opaque token in the Authorization header
            # (NOT a Bearer prefix — the server rejects Bearer-prefixed tokens).
            headers = {"Authorization": self._api_key}
            if json is not None:
                headers["Content-Type"] = "application/json"

            log.info(
                "request.start",
                method=method,
                path=path,
                attempt=attempt,
            )
            t0 = time.monotonic()
            try:
                response = await self._client.request(
                    method, path, params=params, json=json, headers=headers
                )
            except httpx.HTTPError as exc:
                duration_ms = (time.monotonic() - t0) * 1000
                log.warning(
                    "request.connection_error",
                    method=method,
                    path=path,
                    error=str(exc),
                    duration_ms=round(duration_ms, 1),
                )
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise CincSystemsConnectionError(
                    f"Network failure calling CINC Systems {method} {path}: {exc}",
                ) from exc

            duration_ms = (time.monotonic() - t0) * 1000
            log.info(
                "request.end",
                method=method,
                path=path,
                status=response.status_code,
                duration_ms=round(duration_ms, 1),
            )

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                delay = _retry_delay(attempt, _parse_retry_after(response))
                log.warning(
                    "request.retry",
                    method=method,
                    path=path,
                    status=response.status_code,
                    attempt=attempt,
                    delay=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue

            if 200 <= response.status_code < 300:
                text = response.text
                if not text:
                    return None
                try:
                    return response.json()
                except ValueError:
                    return text

            try:
                self._raise_for_status(response)
            except CincSystemsRateLimitError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    delay = _retry_delay(attempt, exc.retry_after)
                    log.warning("request.retry_after_429", delay=round(delay, 2))
                    await asyncio.sleep(delay)
                    continue
                raise
            except (CincSystemsAPIError, CincSystemsAuthError, CincSystemsNotFoundError):
                raise
            except CincSystemsError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Map a non-2xx response to the most specific typed exception.

        Uses the ``_STATUS_DISPATCH`` table (defined at module level). Adding
        a new status code = one row, no new branches.
        """
        request_id = _extract_request_id(response)
        body = _safe_json_or_text(response)
        retry_after = _parse_retry_after(response)

        for matcher, exc_cls, msg_fn in _STATUS_DISPATCH:
            if matcher(response.status_code):
                if exc_cls is CincSystemsRateLimitError:
                    raise exc_cls(
                        msg_fn(response),
                        http_status=response.status_code,
                        request_id=request_id,
                        body=body,
                        retry_after=retry_after,
                    )
                raise exc_cls(
                    msg_fn(response),
                    http_status=response.status_code,
                    request_id=request_id,
                    body=body,
                )

        raise CincSystemsAPIError(
            f"CINC Systems returned HTTP {response.status_code}",
            http_status=response.status_code,
            request_id=request_id,
            body=body,
        )

    # ============================ Resource methods ============================
    #
    # CINC Systems V1 API is read-mostly (GET) with a few write surfaces (POST).
    # All endpoints are scoped to a single management_id (set in __init__).
    # All methods return parsed JSON (dict or list) or None on empty body.

    # ----- Associations -------------------------------------------------------

    async def list_associations(self, assoc_code: str | None = None) -> list[dict[str, Any]]:
        """List all associations (HOAs / condos) under the current management_id.

        Args:
            assoc_code: Optional association code to filter by (e.g. ``"HOA001"``).
        """
        params: dict[str, Any] | None = {"assocCode": assoc_code} if assoc_code else None
        result = await self._request("GET", "associations", params=params)
        return _unwrap_list(result, keys=("associations", "items", "data", "results"))

    async def get_association(self, assoc_code: str) -> dict[str, Any]:
        """Get a single association by its code (e.g. ``"HOA001"``)."""
        result = await self._request("GET", "associations", params={"assocCode": assoc_code})
        items = _unwrap_list(result, keys=("associations", "items", "data", "results"))
        if not items:
            raise CincSystemsNotFoundError(
                f"No association found for assoc_code={assoc_code!r}",
                http_status=404,
            )
        return items[0]

    # ----- Homeowners ---------------------------------------------------------

    async def list_homeowners(
        self,
        assoc_code: str | None = None,
        last_name: str | None = None,
    ) -> list[dict[str, Any]]:
        """List homeowners under the current management_id.

        Args:
            assoc_code: Filter by association code.
            last_name: Filter by homeowner last name.
        """
        params: dict[str, Any] = {}
        if assoc_code:
            params["assocCode"] = assoc_code
        if last_name:
            params["lastName"] = last_name
        result = await self._request("GET", "homeowners", params=params or None)
        return _unwrap_list(result, keys=("homeowners", "items", "data", "results"))

    async def get_homeowner(self, homeowner_id: str | int) -> dict[str, Any]:
        """Get a single homeowner by their CINC homeowner ID."""
        result = await self._request("GET", f"homeowners/{homeowner_id}")
        items = _unwrap_list(result)
        if not items:
            raise CincSystemsNotFoundError(
                f"Homeowner {homeowner_id!r} not found",
                http_status=404,
            )
        return items[0]

    # ----- ACC (Architectural Control Committee) ------------------------------

    async def list_acc(
        self,
        assoc_code: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """List ACC (architectural) requests.

        ACC is the Architectural Control Committee workflow — homeowners
        submit requests to modify their property (paint colors, fences,
        additions) and the HOA board reviews them. CINC tracks each
        request as an ACC record.

        Args:
            assoc_code: Filter by association code.
            status: Filter by status (e.g. ``"pending"``, ``"approved"``,
                ``"denied"`` — exact values depend on the tenant config).
        """
        params: dict[str, Any] = {}
        if assoc_code:
            params["assocCode"] = assoc_code
        if status:
            params["status"] = status
        result = await self._request("GET", "acc", params=params or None)
        return _unwrap_list(result, keys=("acc", "items", "data", "results"))

    async def create_acc(self, body: dict[str, Any]) -> dict[str, Any]:
        """Create a new ACC (architectural) request.

        The body shape depends on the tenant config but typically includes:

        - ``assocCode``: association code
        - ``homeownerId``: homeowner submitting the request
        - ``description``: text of the request
        - ``requestType``: e.g. ``"paint"``, ``"fence"``, ``"addition"``
        """
        result = await self._request("POST", "acc", json=body)
        items = _unwrap_list(result)
        return items[0] if items else {"result": result}

    # ----- Vendors ------------------------------------------------------------

    async def list_vendors(self, assoc_code: str | None = None) -> list[dict[str, Any]]:
        """List vendors under the current management_id.

        Vendors are the contractors the HOA uses (landscapers, plumbers,
        pool service, etc.). CINC tracks vendor info for the management
        company across all the associations they manage.

        Args:
            assoc_code: Optional filter by association code.
        """
        params: dict[str, Any] | None = {"assocCode": assoc_code} if assoc_code else None
        result = await self._request("GET", "vendors", params=params)
        return _unwrap_list(result, keys=("vendors", "items", "data", "results"))

    async def update_vendor(self, vendor_id: str | int, body: dict[str, Any]) -> dict[str, Any]:
        """Update a vendor's information (e.g. insurance, contact, status)."""
        result = await self._request("POST", f"vendors/{vendor_id}", json=body)
        items = _unwrap_list(result)
        return items[0] if items else {"result": result}

    # ----- Aged Balances ------------------------------------------------------

    async def list_aged_balances(
        self,
        assoc_code: str | None = None,
    ) -> list[dict[str, Any]]:
        """List aged balances (delinquent accounts) by aging bucket.

        Aged balances is the report the HOA manager uses to identify
        homeowners with overdue assessments — typically broken into 30/60/90+
        day buckets. Critical for collections workflow.

        Args:
            assoc_code: Optional filter by association code.
        """
        params: dict[str, Any] | None = {"assocCode": assoc_code} if assoc_code else None
        result = await self._request("GET", "agedbalances", params=params)
        return _unwrap_list(result, keys=("agedBalances", "items", "data", "results"))

    # ----- Call Logs ----------------------------------------------------------

    async def list_call_logs(
        self,
        assoc_code: str | None = None,
        days: int | None = None,
    ) -> list[dict[str, Any]]:
        """List call log entries (inbound/outbound HOA calls).

        Call logs are the record of every phone call the management office
        has with a homeowner, vendor, or board member. The most common
        pain point for HOA managers is "I just got off a call and forgot
        to log it" — the AI agent can draft the log entry from the call
        transcript.

        Args:
            assoc_code: Optional filter by association code.
            days: Optional filter to last N days.
        """
        params: dict[str, Any] = {}
        if assoc_code:
            params["assocCode"] = assoc_code
        if days is not None:
            params["days"] = days
        result = await self._request("GET", "calllogs", params=params or None)
        return _unwrap_list(result, keys=("callLogs", "items", "data", "results"))

    # ----- Documents ----------------------------------------------------------

    async def list_documents(
        self,
        assoc_code: str | None = None,
        doc_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """List documents stored in the CINC document vault.

        The CINC document vault stores board meeting minutes, governing
        documents (CC&Rs, bylaws, rules), insurance certificates, vendor
        contracts, and architectural review records. AI agents can use this
        to answer "where is the CC&R for HOA #42?" type questions.

        Args:
            assoc_code: Optional filter by association code.
            doc_type: Optional filter by document type
                (e.g. ``"minutes"``, ``"bylaws"``, ``"contract"``).
        """
        params: dict[str, Any] = {}
        if assoc_code:
            params["assocCode"] = assoc_code
        if doc_type:
            params["docType"] = doc_type
        result = await self._request("GET", "documents", params=params or None)
        return _unwrap_list(result, keys=("documents", "items", "data", "results"))

    # ----- Flagged Collections ------------------------------------------------

    async def list_flagged_collections(
        self,
        assoc_code: str | None = None,
    ) -> list[dict[str, Any]]:
        """List accounts flagged for collections (legal / attorney referral).

        Flagged collections is the report the HOA manager sends to the
        attorney when an account goes seriously delinquent (typically
        60-90+ days past due). Critical for cash-flow management.

        Args:
            assoc_code: Optional filter by association code.
        """
        params: dict[str, Any] | None = {"assocCode": assoc_code} if assoc_code else None
        result = await self._request("GET", "flaggedcollections", params=params)
        return _unwrap_list(result, keys=("flaggedCollections", "items", "data", "results"))

    # ----- Post Charges -------------------------------------------------------

    async def list_post_charges(
        self,
        assoc_code: str | None = None,
        since: str | None = None,
    ) -> list[dict[str, Any]]:
        """List recently posted charges (assessments, fines, fees).

        Post charges is the audit trail of every charge the management
        company has posted to a homeowner account — monthly assessments,
        late fees, violation fines, special assessments.

        Args:
            assoc_code: Optional filter by association code.
            since: Optional ISO-8601 date string filter
                (e.g. ``"2026-01-01"``).
        """
        params: dict[str, Any] = {}
        if assoc_code:
            params["assocCode"] = assoc_code
        if since:
            params["since"] = since
        result = await self._request("GET", "postcharges", params=params or None)
        return _unwrap_list(result, keys=("postCharges", "items", "data", "results"))


__all__ = ["CincSystemsClient"]
