"""``daemon/server.py``'s ``PreParseScan`` over the wire (#1256, #1257): the
refusals it answers between bearer auth and the SDK's body parse, the post-parse
refusals it lets through, and the session a refusal lands on.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final
from unittest.mock import Mock, call

import pytest
from mcp.server.transport_security import RequestBodyLimitMiddleware

from theurian.application.project_service import ProjectRegistry
from theurian.daemon import server as daemon_server
from theurian.daemon.body_scan import (
    ENCODING_REFUSAL,
    NESTING_REFUSAL,
    STRING_REFUSAL,
    VALUES_REFUSAL,
    scan,
)
from theurian.daemon.runner import build_server
from theurian.daemon.server import MAX_REQUEST_BODY_BYTES, PreParseScan
from theurian.mcp.validation import (
    MAX_ENVELOPE_STRING_BYTES,
    MAX_PARAMS_NESTING,
    MAX_PARAMS_NODES,
    MAX_PARAMS_RENDERED_CHARS,
    OVERSIZED_REFUSAL,
)

from mcp_wire_session import (  # isort: skip
    INITIALIZE,
    headers,
    mcp_session,
    open_client,
    payload,
    refusal_envelope,
)

pytestmark = pytest.mark.integration

TOOL: Final = "knowledge.search"

#: Searched for across the whole response, so "echoes nothing" does not rest on
#: which field a test read.
SENTINEL: Final = b"sentinel-value-5c2e9a71"

#: A ``tools/call`` with ``@`` where a test places a JSON fragment.
POSITIONS: Final = {
    "arguments.query": (
        b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"knowledge.search",'
        b'"arguments":{"projectId":"demo","query":@}}}'
    ),
    "params.name": (
        b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":@,'
        b'"arguments":{"projectId":"demo","query":"q"}}}'
    ),
    "id": (
        b'{"jsonrpc":"2.0","id":@,"method":"tools/call","params":{"name":"knowledge.search",'
        b'"arguments":{"projectId":"demo","query":"q"}}}'
    ),
    "params._meta": (
        b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"_meta":{"x":@},'
        b'"name":"knowledge.search","arguments":{"projectId":"demo","query":"q"}}}'
    ),
    "a top-level member": (
        b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"knowledge.search",'
        b'"arguments":{"projectId":"demo","query":"q"}},"x":@}'
    ),
}

#: Per limit: a fragment past it, its refusal, and the positions it applies at --
#: every one but ``arguments.query`` for the envelope string cap.
LIMITS: Final[dict[str, tuple[bytes, str, list[str]]]] = {
    "values": (
        b'["' + SENTINEL + b'"' + b",0" * (2 * MAX_PARAMS_NODES + 1024) + b"]",
        VALUES_REFUSAL,
        sorted(POSITIONS),
    ),
    "nesting": (
        b"[" * (MAX_PARAMS_NESTING + 3) + b'"' + SENTINEL + b'"' + b"]" * (MAX_PARAMS_NESTING + 3),
        NESTING_REFUSAL,
        sorted(POSITIONS),
    ),
    "envelope string": (
        b'"' + SENTINEL + b"a" * (MAX_ENVELOPE_STRING_BYTES + 1 - len(SENTINEL)) + b'"',
        STRING_REFUSAL,
        sorted(set(POSITIONS) - {"arguments.query"}),
    ),
    "encoding": (b'"' + SENTINEL + b'\x00"', ENCODING_REFUSAL, sorted(POSITIONS)),
}

LIST_TOOLS: Final = b'{"jsonrpc":"2.0","id":3,"method":"tools/list"}'


@pytest.fixture
def registry(tmp_path: Path) -> ProjectRegistry:
    return ProjectRegistry(path=tmp_path / "projects.json")


def _placed(fragment: bytes, where: str) -> bytes:
    return POSITIONS[where].replace(b"@", fragment, 1)


def _holding_a_nul(size: int) -> bytes:
    skeleton = _placed(b'"\x00"', "arguments.query")
    body = skeleton.replace(b'"\x00"', b'"' + b"a" * (size - len(skeleton)) + b'\x00"', 1)
    assert len(body) == size
    return body


# -- AC8: what a refusal says ----------------------------------------------------


@pytest.mark.parametrize("limit", sorted(LIMITS))
def test_a_refusal_is_byte_identical_across_positions_and_echoes_nothing(
    limit: str, registry: ProjectRegistry, tmp_path: Path
) -> None:
    """A refusal that varied with where the limit was passed, or quoted what
    passed it, would tell the caller more than the limit (DoR §6). AC10c: the
    session then answers ``tools/list`` normally, so a refusal leaves it usable."""
    fragment, refusal, positions = LIMITS[limit]
    assert len(positions) >= 3

    with open_client(build_server(registry), tmp_path) as (client, session):
        answers = [
            client.post("/mcp", content=_placed(fragment, where), headers=headers(session))
            for where in positions
        ]
        listed = client.post("/mcp", content=LIST_TOOLS, headers=headers(session))

    assert [answer.status_code for answer in answers] == [400] * len(positions)
    assert {answer.headers["content-type"] for answer in answers} == {"application/json"}
    bodies = {answer.content for answer in answers}
    assert len(bodies) == 1, f"the {limit} refusal differs by position: {bodies}"
    (body,) = bodies
    assert json.loads(body) == refusal_envelope(refusal)
    assert SENTINEL not in body
    assert listed.status_code == 200, listed.text
    assert payload(listed)["result"]["tools"]


# -- AC7: the post-parse refusals the scan lets through ---------------------------


def _scalar_at_level(level: int) -> Any:
    """Arguments whose one scalar sits at ``level``, the arguments object being 1."""
    value: Any = 1
    for _ in range(level - 1):
        value = {"a": value}
    return value


#: ``_unbounded``'s three refusals, each driven by a body the scan admits:
#: ``MAX_PARAMS_NODES + 1`` values of ``{}``, two scan tokens each; the 24 MiB
#: ASCII leaf the DoR measured; and a scalar one level past
#: ``MAX_PARAMS_NESTING``, whose innermost object sits at body depth
#: ``MAX_PARAMS_NESTING + 2``, the scan's own limit.
POST_PARSE: Final[dict[str, tuple[Callable[[], Any], int, str]]] = {
    # The arguments object, the key and the list are three values.
    "values": (lambda: {"v": [{}] * (MAX_PARAMS_NODES - 2)}, MAX_PARAMS_NODES, "values"),
    "characters": (
        lambda: {"projectId": "demo", "query": "a" * (24 * 2**20)},
        MAX_PARAMS_RENDERED_CHARS,
        "characters of content",
    ),
    "nesting": (
        lambda: _scalar_at_level(MAX_PARAMS_NESTING + 1),
        MAX_PARAMS_NESTING,
        "levels of nesting",
    ),
}


@pytest.mark.parametrize("limit", sorted(POST_PARSE))
def test_a_post_parse_refusal_keeps_its_exact_message_behind_the_scan(
    limit: str, registry: ProjectRegistry, tmp_path: Path
) -> None:
    build, bound, unit = POST_PARSE[limit]

    with mcp_session(build_server(registry), tmp_path) as call:
        answer = call(TOOL, build())

    assert answer["result"]["isError"] is True, answer
    assert answer["result"]["content"][0]["text"] == OVERSIZED_REFUSAL.format(
        tool=repr(TOOL), limit=bound, unit=unit
    )


# -- AC10: what the scan never touches, and what a refusal leaves behind ----------


def test_an_unauthenticated_post_at_the_cap_is_answered_401_unscanned(
    registry: ProjectRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The authenticated post is the control that the spy sees the scan run."""
    spy = Mock(wraps=scan)
    monkeypatch.setattr(daemon_server, "scan", spy)
    wrong_token = {"Authorization": "Bearer not-the-token"}

    with open_client(build_server(registry), tmp_path) as (client, session):
        spy.reset_mock()
        at_cap = _holding_a_nul(MAX_REQUEST_BODY_BYTES)
        wrong = client.post("/mcp", content=at_cap, headers={**headers(session), **wrong_token})
        unauthenticated = list(spy.call_args_list)
        client.post("/mcp", content=LIST_TOOLS, headers=headers(session))

    assert wrong.status_code == 401
    assert unauthenticated == []
    assert spy.call_args_list == [call(LIST_TOOLS)]


def test_a_refused_initialize_opens_no_session(registry: ProjectRegistry, tmp_path: Path) -> None:
    """An accepted initialize on the same server is the control that the
    registry read here moves."""
    oversized = json.loads(json.dumps(INITIALIZE))
    oversized["params"]["clientInfo"]["name"] = "a" * (MAX_ENVELOPE_STRING_BYTES + 1)
    server = build_server(registry)

    with open_client(server, tmp_path) as (client, _):
        sessions = server.session_manager._server_instances
        before = set(sessions)
        refused = client.post("/mcp", json=oversized, headers=headers())
        after_refusal = set(sessions)
        accepted = client.post("/mcp", json=INITIALIZE, headers=headers())
        after_acceptance = set(sessions)

    assert refused.status_code == 400
    assert refused.json() == refusal_envelope(STRING_REFUSAL)
    assert "mcp-session-id" not in refused.headers
    assert after_refusal == before
    assert after_acceptance == before | {accepted.headers["mcp-session-id"]}


CHUNK: Final = 64 * 1024


def _drive(headers_: list[tuple[bytes, bytes]], total: int) -> tuple[int, int, int]:
    """POST ``total`` bytes to ``/mcp`` in :data:`CHUNK`-sized messages through
    ``PreParseScan`` around the SDK's body-limit middleware, over a counting
    ``receive``. The status, the bytes ``receive`` handed out, and its calls."""
    handed = {"bytes": 0, "calls": 0}
    sent: list[dict[str, Any]] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        raise AssertionError("an over-cap body reached the MCP app")

    async def receive() -> dict[str, Any]:
        handed["calls"] += 1
        size = min(CHUNK, total - handed["bytes"])
        handed["bytes"] += size
        return {"type": "http.request", "body": b"a" * size, "more_body": handed["bytes"] < total}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    app = PreParseScan(RequestBodyLimitMiddleware(inner, MAX_REQUEST_BODY_BYTES))
    scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": headers_}

    asyncio.run(app(scope, receive, send))

    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, handed["bytes"], handed["calls"]


def test_a_declared_over_cap_body_reaches_the_sdk_unread() -> None:
    """The SDK answers ``413`` from ``content-length`` alone; reading the body
    first to scan it would spend up to the cap on a request it refuses anyway
    (#1261 round 1, code review)."""
    total = MAX_REQUEST_BODY_BYTES + CHUNK
    declared = [(b"content-length", str(total).encode())]

    status, _, calls = _drive(declared, total)

    assert (status, calls) == (413, 0)


def test_a_chunked_over_cap_body_is_read_no_further_than_the_cap_plus_one_chunk() -> None:
    """With no ``content-length`` the cap is only learned by reading, so the
    scan stops one chunk past it and replays what it read for the SDK's ``413``."""
    status, read, _ = _drive([], MAX_REQUEST_BODY_BYTES + 10 * CHUNK)

    assert status == 413
    assert read <= MAX_REQUEST_BODY_BYTES + CHUNK


def test_a_body_to_another_path_is_not_scanned(
    registry: ProjectRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scan belongs to ``/mcp``: a NUL body it would refuse, sent elsewhere,
    gets the router's answer. The ``/mcp`` post is the control that the spy sees
    the scan run."""
    spy = Mock(wraps=scan)
    monkeypatch.setattr(daemon_server, "scan", spy)
    nul = b'{"x":"\x00"}'

    with open_client(build_server(registry), tmp_path) as (client, session):
        spy.reset_mock()
        elsewhere = client.post("/nope", content=nul, headers=headers(session))
        unscanned = list(spy.call_args_list)
        control = client.post("/mcp", content=nul, headers=headers(session))

    assert elsewhere.status_code == 404
    assert unscanned == []
    assert control.status_code == 400
    assert spy.call_args_list == [call(nul)]


def test_the_scan_answers_up_to_the_body_cap_and_the_sdks_413_past_it(
    registry: ProjectRegistry, tmp_path: Path
) -> None:
    """A body past the cap is replayed unscanned to the SDK's
    ``RequestBodyLimitMiddleware``; both bodies hold a NUL, which the scan
    refuses wherever it reads one."""
    with open_client(build_server(registry), tmp_path) as (client, session):
        at_cap = client.post(
            "/mcp", content=_holding_a_nul(MAX_REQUEST_BODY_BYTES), headers=headers(session)
        )
        past_cap = client.post(
            "/mcp", content=_holding_a_nul(MAX_REQUEST_BODY_BYTES + 1), headers=headers(session)
        )

    assert at_cap.status_code == 400
    assert at_cap.json() == refusal_envelope(ENCODING_REFUSAL)
    assert past_cap.status_code == 413
    assert past_cap.content == b"Request body too large"
