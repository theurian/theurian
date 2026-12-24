"""The Theurian daemon (ADR-0002, ADR-0011).

A Starlette application exposing:

- ``GET /health`` — unauthenticated, liveness and identity only
- ``/mcp`` — the MCP server over Streamable HTTP, bearer-authenticated

Bearer authentication is a Starlette middleware rather than the SDK's
``AuthSettings``, which requires an ``issuer_url`` and a ``resource_server_url``
and would drag OAuth resource-metadata endpoints into a single-user loopback
daemon. ADR-0011 rejected full OAuth 2.1 locally for exactly that reason.
"""

from __future__ import annotations

from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final, override

from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import INVALID_REQUEST, ErrorData, JSONRPCError
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from theurian import __protocol_version__, __version__
from theurian.daemon.body_scan import scan
from theurian.security.paths import MAX_SOURCE_FILE_BYTES
from theurian.security.tokens import (
    AUTHORIZATION_HEADER,
    extract_bearer,
    verify_token,
)

#: Paths reachable without a credential, by the methods below only. Deliberately a
#: fixed set rather than a prefix match: a prefix would let `/healthcheck-admin`
#: through by accident.
UNAUTHENTICATED_PATHS: Final = frozenset({"/health"})

#: ``HEAD`` because Starlette adds it to a ``GET`` route. Exempting by path alone
#: let an unauthenticated ``POST /health`` fall through to the catch-all mount,
#: where :class:`PreParseScan` read its body up to the cap.
UNAUTHENTICATED_METHODS: Final = frozenset({"GET", "HEAD"})

_MCP_PATH: Final = "/mcp"

#: How many bytes of one HTTP request body this daemon reads before answering
#: ``413``. This is the transport tier's own denial-of-service bound, and until
#: #669 it was a number nobody here chose: ``build_app`` called
#: ``streamable_http_app`` without ``max_request_body_size``, so the SDK's
#: ``DEFAULT_MAX_REQUEST_BODY_SIZE`` applied -- 4 MiB,
#: ``mcp/server/transport_security.py``, measured 2026-09-14 against
#: ``mcp==2.1.1``. What a caller past this bound gets is a bare ``413 Request
#: body too large`` (22 bytes, measured), emitted by the SDK's
#: ``RequestBodyLimitMiddleware`` before any MCP framing exists -- so it names no
#: tool, carries no remedy, and has no refusal shape. That is inherent to the
#: tier, which is why the bound is set where a legitimate request does not meet
#: it rather than left at a default.
#:
#: **Derived, not chosen.** The largest legitimate body this daemon is sized for
#: is a write-intent one -- the eight read-side tools sit far below this, so the
#: sizing is for the surface ADR-0032 designs and slice B4 registered, which
#: slice B5 joined additively
#: (``git grep -c '^    @_tool($' -- packages/theurian-core/src`` answers
#: ``mcp/tools.py:11``, 2026-12-08: eight read-side --
#: ``knowledge.search``/``.get``/``.status``/``.trace``, ``project.list``,
#: ``review.findings``/``.search``, ``system.capabilities`` -- plus the two
#: write-intent tools B4 registered, ``knowledge.proposeChange`` and
#: ``knowledge.generateMigrationDraft``, plus the one B5 added,
#: ``review.generateKnowledgeCandidate`` (ADR-0033), whose ``body`` is the same
#: inline text under the same cap. The pattern is anchored to the
#: decorator's own indentation because an unanchored one counts this very
#: sentence, which is how the first recording of it came to answer 8) -- and what
#: bounds such a body is its *landed* form:
#: :data:`~theurian.security.paths.MAX_SOURCE_FILE_BYTES` is the byte cap on the
#: file a proposal writes (ADR-0032 decision 3).
#:
#: The ``3 *`` is **the worst ratio of wire bytes to landed UTF-8 bytes that any
#: non-control text reaches**, derived from a complete enumeration by UTF-8 byte
#: length rather than from a sample of scripts someone judged realistic. That
#: distinction is the whole correction: the sample an earlier draft used returned
#: 2.0x while ordinary Cyrillic, Greek, Hebrew and Arabic prose was expanding at
#: 3.0x, because the ratio is a property of a character's UTF-8 length and not of
#: how ordinary its script is. Measured 2026-09-14 on CPython 3.13 through
#: ``json.dumps``, per class, under both encoder families (``ensure_ascii=True``,
#: the stdlib default, and raw UTF-8, which the official Python and JS clients
#: emit):
#:
#: * **1-byte printable ASCII** -- 1.0x escaped and raw. The seven characters
#:   JSON must escape are 2.0x under *both* encoders: ``"``, ``\``, and the
#:   five two-character control escapes ``\b`` ``\t`` ``\n`` ``\f`` ``\r``.
#: * **1-byte C0 other than those five** -- 6.0x (``\u0001``) under both
#:   encoders, since JSON mandates escaping U+0000-U+001F whatever
#:   ``ensure_ascii`` is set to. Raw is illegal, so there is no cheaper form.
#: * **1-byte DEL (U+007F)** -- 6.0x escaped, because ``ensure_ascii`` escapes
#:   everything outside U+0020-U+007E; 1.0x raw, which JSON permits.
#: * **2-byte (U+0080-U+07FF -- Latin supplements, Greek, Cyrillic, Hebrew,
#:   Arabic)** -- **3.0x** escaped, a 6-byte ``\uXXXX`` over 2 landed bytes;
#:   1.0x raw.
#: * **3-byte (CJK, kana, Hangul, Thai)** -- 2.0x escaped, 1.0x raw.
#: * **4-byte astral** -- **3.0x** escaped, a 12-byte surrogate pair over 4
#:   landed bytes; 1.0x raw.
#:
#: So the worst over that population, controls excepted, is **3.0x**, reached by
#: the 2-byte class and by the astral class under ``ensure_ascii``; raw UTF-8
#: never exceeds 2.0x. Swept over every non-control code point rather than
#: sampled inside the classes, so the class boundaries are measured too.
#:
#: **The residual is recorded, not closed**, and it is now two rows of that table
#: rather than a guess. Only the control classes exceed 3.0x, both at 6.0x, and
#: either can still meet this ``413`` at a landed size the store would accept:
#:
#: * **C0 other than** ``\b`` ``\t`` ``\n`` ``\f`` ``\r`` -- no remedy,
#:   because raw C0 is illegal JSON. Accepted rather than closed: text dense
#:   enough in control characters to reach 6.0x is not what a knowledge store
#:   lands.
#: * **DEL (U+007F)** -- the remedy is to send it raw rather than
#:   ``ensure_ascii``-escaped, which measures 1.0x.
#:
#: Nothing else exceeds 3.0x. Some residual is inherent to any finite byte bound
#: at a tier with no MCP framing to refuse through.
#:
#: **The ``+ 1 MiB`` is envelope slack inside the bound, not a coverage claim.**
#: It is not derived from a population and does not assert one: ADR-0032's
#: ``description``, ``evidence.*``, ``sourceAnchors[]``, ``labels[]`` and
#: ``scopePaths[]`` carry no published ``maxLength`` until slice B4, so nothing
#: could derive it yet. What makes that safe is that the addend sits *inside* a
#: hard total -- whatever the envelope costs, a caller cannot exceed
#: :data:`MAX_REQUEST_BODY_BYTES` -- so it buys a worst-case body room for its
#: JSON-RPC frame, tool name and sibling arguments without changing what this
#: daemon will read. Sizing those fields, and the pin that would recompute this
#: addend from them, is https://github.com/theurian/theurian/issues/968.
#:
#: **The unit is landed bytes.** ``ProposalService.draft`` refuses a body whose
#: UTF-8 is over ``MAX_SOURCE_FILE_BYTES``, which the ``body`` ``maxLength``, in
#: code points, over-approximates (#691).
#:
#: **What the bound costs, per request -- and it is not a single multiple of the
#: wire bytes, nor a function of the body alone.** Up to three terms are live
#: while one at-cap request is in flight: the transport's buffers, the parse,
#: and ``jsonschema``'s renders of the instance -- one held for each failing
#: keyword that renders it, and transient ones of a large value, valid or not
#: (#1305).
#: *Which* of them exist depends on the path the request takes, not on how big
#: it is. ADR-0031 composes them as a maximum rather than a sum, because the
#: parse's transient buffers are freed before ``jsonschema`` renders anything::
#:
#:     peak = max(
#:         2*wire + parse_peak,                          # while it parses
#:         2*wire + code_points*kind + 2*rendered*kind,  # while jsonschema renders
#:     )
#:
#: where ``kind`` is the *parsed* string's bytes per code point. **Read it as an
#: upper bound, not as a prediction**, for one large string leaf in
#: ``params.arguments.query`` on the default (``pydantic_core.from_json``) path,
#: and short of the request's fixed overhead, by which a measured peak sits above
#: it where it is tight. Other leaf counts and request positions are recorded per
#: transport path, as rows and not as one ceiling, in ADR-0031's *Amendment 2*
#: and T-6 (#1256, #1257, #1305): the default path's largest row the scan admits
#: is #1305's ``projectId`` body, 360.5 MiB with four renders at its peak, and
#: the 2026-07-28 path's rows from #1256 and #1257 measure requests that stop at
#: its envelope check after ``json.loads``. The measured terms, the three path
#: families and their rows are ADR-0031's *Amendment 1*, and how they move
#: between CPython versions is its addendum dated 2026-12-19. They are not
#: restated here: the parse term moves with the interpreter's UTF-8 decoder, and
#: the copy this comment carried went stale when it did (#1042).
#:
#: Raising this constant moves family (i)'s rows with it, while family (ii)'s
#: ratio-worst row is sized by the fixed render budget and does not move. The
#: derivation makes this constant track a *filesystem* one: raising
#: :data:`~theurian.security.paths.MAX_SOURCE_FILE_BYTES` for a reason about
#: files raises :data:`MAX_REQUEST_BODY_BYTES` by three times as much, and what
#: that does to a request's memory is recorded in ADR-0031's *Amendment 1*.
#: Nothing at the ``security/paths.py`` end says so, which is why it is recorded
#: here. The *number* of concurrent arrivals multiplies every path family and is
#: not bounded in-process at all -- that is T-6's recorded deferral, unchanged by
#: anything here, and the aggregate knob and its figures are on
#: https://github.com/theurian/theurian/issues/26#issuecomment-5661638879.
#:
#: **It sits above** ``mcp/validation.py``'s ``MAX_PARAMS_RENDERED_CHARS``
#: (12 MiB), deliberately: a request between the two caps arrives framed and
#: meets that seam's bounded refusal -- which names the tool and the limit it
#: passed -- rather than the bare ``413`` above. That ordering is no longer what
#: makes the render budget hold, though. ``_rendered_width`` charges every leaf
#: at least the characters that leaf contributes to the render -- including the
#: ``float`` and ``None`` leaves an earlier draft charged nothing -- so that
#: budget is enforced by the charge at *any* transport cap: moving this constant
#: moves how many bytes get buffered, never how much render work ``jsonschema``
#: can be made to do. One render a request can reach is the budget plus the
#: punctuation between its nodes, ``12,982,912`` characters, and a request can
#: hold several at its peak (T-6, #1305); the composition is recorded on
#: ``MAX_PARAMS_RENDERED_CHARS``.
#:
#: Read ``_rendered_width``'s own table before reasoning about the two together.
#: It counts *rendered characters per code point* under ``{instance!r}``, a
#: different question from the wire table above -- *wire bytes per landed UTF-8
#: byte* under ``json.dumps`` -- and conflating the two is exactly what produced
#: the "a request's rendered width never exceeds the bytes the caller sent"
#: premise that had to be withdrawn.
MAX_REQUEST_BODY_BYTES: Final = 3 * MAX_SOURCE_FILE_BYTES + 1024 * 1024


#: Origins the browser may present. Anything else is a cross-origin attempt at a
#: loopback service, which is DNS rebinding (SEC-2, T-2).
def _allowed(host: str, port: int) -> TransportSecuritySettings:
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{host}:{port}", f"localhost:{port}", f"[::1]:{port}"],
        allowed_origins=[
            f"http://{host}:{port}",
            f"http://localhost:{port}",
            f"http://[::1]:{port}",
        ],
    )


@dataclass(frozen=True, slots=True)
class DaemonConfig:
    """Everything the daemon needs to serve."""

    token: str
    data_dir: Path
    host: str = "127.0.0.1"
    port: int = 7419
    started_at: str = ""

    def __post_init__(self) -> None:
        # Binding a non-loopback interface is not a supported configuration of
        # the OSS Core (SEC-1). A networked deployment needs TLS, OAuth 2.1,
        # audience validation, and tenant isolation -- none of which this
        # daemon implements, and shipping half of them would be worse than
        # shipping none.
        if self.host not in {"127.0.0.1", "localhost", "::1"}:
            msg = (
                f"Refusing to bind {self.host}. The OSS daemon is loopback-only; "
                f"see docs/architecture/cloud-ready-design.md for the hosted path."
            )
            raise ValueError(msg)


class BearerAuthMiddleware(BaseHTTPMiddleware):
    """Requires a bearer token on everything except ``GET`` and ``HEAD``
    ``/health``.

    ``/health`` is exempt so that the ``SessionStart`` hook and the
    single-instance probe can run without a credential. It returns liveness and
    version only -- nothing about projects or knowledge (ADR-0011).
    """

    def __init__(self, app: object, token: str) -> None:
        super().__init__(app)  # type: ignore[arg-type]
        self._token = token

    @override
    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if (
            request.method in UNAUTHENTICATED_METHODS
            and request.scope["path"] in UNAUTHENTICATED_PATHS
        ):
            return await call_next(request)

        presented = extract_bearer(request.headers.get(AUTHORIZATION_HEADER))
        if presented is None or not verify_token(presented, self._token):
            # The message names the fix, because "401 Unauthorized" on a tool
            # you just installed is otherwise a mystery. It reveals nothing: the
            # variable name is public, the token is not.
            return JSONResponse(
                {
                    "error": "unauthorized",
                    "detail": (
                        "Theurian requires a bearer token. Claude Code expands "
                        "${THEURIAN_MCP_TOKEN} in its MCP configuration; if that "
                        "variable is unset the literal text is sent instead. "
                        "Run `theurian doctor` for the fix."
                    ),
                },
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        return await call_next(request)


async def _read_within_cap(receive: Receive) -> tuple[deque[Message], bool]:
    """The messages read, and whether they hold the whole body within
    :data:`MAX_REQUEST_BODY_BYTES`. Reading stops one chunk past it, or when the
    client leaves."""
    messages: deque[Message] = deque()
    size = 0
    while size <= MAX_REQUEST_BODY_BYTES:
        message = await receive()
        messages.append(message)
        if message["type"] != "http.request":
            break
        size += len(message.get("body", b""))
        if not message.get("more_body", False):
            return messages, size <= MAX_REQUEST_BODY_BYTES
    return messages, False


def _declared_over_cap(scope: Scope) -> bool:
    """Whether ``content-length`` declares past :data:`MAX_REQUEST_BODY_BYTES`,
    parsed as the SDK's ``RequestBodyLimitMiddleware`` parses it before
    answering ``413`` from the header alone."""
    try:
        return int(Headers(scope=scope).get("content-length", "")) > MAX_REQUEST_BODY_BYTES
    except ValueError:
        return False


class PreParseScan:
    """Answers an authenticated POST body that
    :func:`~theurian.daemon.body_scan.scan` refuses before the mounted MCP app
    parses it (#1256, #1257).

    Mounted inside :class:`BearerAuthMiddleware`, which exempts no ``POST``, so
    no unauthenticated body is read. It scans every ``POST`` the router hands to
    the MCP mount, which is every request that can reach either SDK parse. For
    example, ``/a%0Ab``, which the mount does not match, gets :func:`build_app`'s
    router's ``404`` unread. A refused body posted to ``/nope`` gets the scan's
    ``400`` where a clean one gets the SDK app's router's ``404``, and one posted
    to ``/mcp/`` the ``400`` where a clean one gets that router's ``307`` to
    ``/mcp``. That is by decision: the refusal discloses nothing, the read is
    bounded by the same cap, and a guard with no path predicate cannot disagree
    with the router. An exact ``/mcp`` compare did: Starlette 1.10.0's ``^/mcp$``
    also matches ``/mcp%0A`` and routes on the path after ``root_path``, and both
    reached the SDK's parse unscanned.

    A body whose ``content-length`` declares past
    :data:`MAX_REQUEST_BODY_BYTES` is passed on unread, and one that only
    arrives past it is replayed as it came, so the SDK's
    ``RequestBodyLimitMiddleware`` still gives either the ``413``. A refusal is
    answered before the session manager sees the request, so it creates no
    session and leaves the caller's usable.

    It runs ahead of the SDK's Content-Type, Accept, Host and Origin checks, so
    a body the scan refuses gets its ``400`` where a clean one would get the
    SDK's ``400``, ``406``, ``421`` or ``403`` (measured 2026-12-19 against
    ``mcp==2.3.0``); the refusal names only public limits.

    Every body is replayed as the chunks it arrived in, the joined copy dropped
    after the scan: replaying the join as one chunk kept it alive beside the
    SDK's own two copies, +23 MiB measured at the cap over uvicorn.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or _declared_over_cap(scope):
            await self._app(scope, receive, send)
            return
        pending, whole = await _read_within_cap(receive)
        refusal = scan(b"".join(m.get("body", b"") for m in pending)) if whole else None
        if refusal is not None:
            await _refused(refusal)(scope, receive, send)
            return

        async def replay() -> Message:
            return pending.popleft() if pending else await receive()

        await self._app(scope, replay, send)


def _refused(message: str) -> Response:
    """The SDK's own shape for a request refused before it has an id
    (``StreamableHTTPServerTransport._create_error_response``).

    ``INVALID_REQUEST`` rather than ``PARSE_ERROR``: the body may be well-formed
    JSON, and ``-32700`` would say it is not.
    """
    error = JSONRPCError(
        jsonrpc="2.0", id=None, error=ErrorData(code=INVALID_REQUEST, message=message)
    )
    return Response(
        error.model_dump_json(by_alias=True, exclude_unset=True),
        status_code=400,
        media_type="application/json",
    )


def build_app(config: DaemonConfig, mcp: MCPServer) -> Starlette:
    """Assemble the ASGI application.

    The MCP app is mounted rather than used directly so that ``/health`` can sit
    beside it outside the authenticated path, and so the lifespan can own the
    session manager -- mounting disables the SDK's own lifespan, and forgetting
    to run the session manager makes every MCP request fail.
    """

    async def health(_: Request) -> Response:
        """Liveness and identity. Deliberately uninformative.

        Enough for a probe to decide whether to start a daemon and whether it is
        *this* daemon; nothing about projects or knowledge.
        """
        return JSONResponse(
            {
                "status": "ok",
                "version": __version__,
                "protocolVersion": __protocol_version__,
                "dataDir": str(config.data_dir),
                "startedAt": config.started_at,
            }
        )

    # The MCP app keeps the full `/mcp` path and is mounted at the root, rather
    # than being mounted *at* `/mcp` with an inner path of `/`. The latter makes
    # Starlette answer `/mcp` with a 307 to `/mcp/`, and a redirected POST loses
    # its body in some clients -- so the documented endpoint would work for some
    # callers and silently fail for others.
    # `max_request_body_size` is passed rather than left to default: omitting it
    # took the SDK's own 4 MiB, a bound this project never chose and never
    # recorded (#669). :data:`MAX_REQUEST_BODY_BYTES` carries what it is derived
    # from and what it leaves open.
    mcp_app = mcp.streamable_http_app(
        streamable_http_path=_MCP_PATH,
        host=config.host,
        max_request_body_size=MAX_REQUEST_BODY_BYTES,
        transport_security=_allowed(config.host, config.port),
    )

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            yield

    return Starlette(
        routes=[
            # Ordered: `/health` must match before the catch-all mount.
            Route("/health", health, methods=["GET"]),
            Mount("/", app=PreParseScan(mcp_app)),
        ],
        middleware=[Middleware(BearerAuthMiddleware, token=config.token)],
        lifespan=lifespan,
    )
