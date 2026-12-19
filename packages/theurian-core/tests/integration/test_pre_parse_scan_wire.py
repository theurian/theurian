"""The pre-parse scan over the wire: what it answers, and what it leaves alone
(#1256, #1257).

``daemon/server.py``'s ``PreParseScan`` sits between bearer auth and the SDK's
body parse. So the refusals here are the scan's own, the post-parse refusals it
must let through are ``mcp/validation.py``'s, and the session a refusal lands on
must stay usable.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

import pytest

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
from theurian.daemon.server import MAX_REQUEST_BODY_BYTES
from theurian.mcp.validation import (
    MAX_ENVELOPE_STRING_BYTES,
    MAX_PARAMS_NESTING,
    MAX_PARAMS_NODES,
    MAX_PARAMS_RENDERED_CHARS,
    OVERSIZED_REFUSAL,
)

from mcp_wire_session import (  # isort: skip
    INITIALIZE,
    PROTOCOL_VERSION,
    headers,
    mcp_session,
    open_client,
    payload,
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

OUTSIDE_ARGUMENTS: Final = tuple(sorted(set(POSITIONS) - {"arguments.query"}))

#: Per limit: a fragment past it, its refusal, and the positions it applies at --
#: every one but ``arguments.query`` for the envelope string cap.
LIMITS: Final[dict[str, tuple[bytes, str, tuple[str, ...]]]] = {
    "values": (
        b'["' + SENTINEL + b'"' + b",0" * (2 * MAX_PARAMS_NODES + 1024) + b"]",
        VALUES_REFUSAL,
        tuple(sorted(POSITIONS)),
    ),
    "nesting": (
        b"[" * (MAX_PARAMS_NESTING + 3) + b'"' + SENTINEL + b'"' + b"]" * (MAX_PARAMS_NESTING + 3),
        NESTING_REFUSAL,
        tuple(sorted(POSITIONS)),
    ),
    "envelope string": (
        b'"' + SENTINEL + b"a" * (MAX_ENVELOPE_STRING_BYTES + 1 - len(SENTINEL)) + b'"',
        STRING_REFUSAL,
        OUTSIDE_ARGUMENTS,
    ),
    "encoding": (b'"' + SENTINEL + b'\x00"', ENCODING_REFUSAL, tuple(sorted(POSITIONS))),
}

LIST_TOOLS: Final = b'{"jsonrpc":"2.0","id":3,"method":"tools/list"}'


@pytest.fixture
def registry(tmp_path: Path) -> ProjectRegistry:
    return ProjectRegistry(path=tmp_path / "projects.json")


def _placed(fragment: bytes, where: str) -> bytes:
    return POSITIONS[where].replace(b"@", fragment, 1)


def _refusal(message: str) -> dict[str, Any]:
    """The SDK's own shape for a request refused before it has an id;
    ``-32600`` is JSON-RPC's Invalid Request."""
    return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": message}}


def _empty_objects_to(size: int, where: str) -> bytes:
    """``[{},{},...]`` at ``where``, filling the body to within a few bytes of ``size``."""
    room = size - len(_placed(b"[]", where))
    body = _placed(b"[" + b",".join([b"{}"] * ((room + 1) // 3)) + b"]", where)
    assert size - 3 <= len(body) <= size, (len(body), size)
    return body


# -- AC8: one refusal per limit, whatever the position ----------------------------


@pytest.mark.parametrize("limit", sorted(LIMITS))
def test_a_refusal_is_byte_identical_across_positions_and_echoes_nothing(
    limit: str, registry: ProjectRegistry, tmp_path: Path
) -> None:
    """A refusal that varied with where the limit was passed, or quoted what
    passed it, would tell the caller more than the limit (DoR §6)."""
    fragment, refusal, positions = LIMITS[limit]
    assert len(positions) >= 3

    with open_client(build_server(registry), tmp_path) as (client, session):
        answers = [
            client.post("/mcp", content=_placed(fragment, where), headers=headers(session))
            for where in positions
        ]

    assert [answer.status_code for answer in answers] == [400] * len(positions)
    assert {answer.headers["content-type"] for answer in answers} == {"application/json"}
    bodies = {answer.content for answer in answers}
    assert len(bodies) == 1, f"the {limit} refusal differs by position: {bodies}"
    (body,) = bodies
    assert json.loads(body) == _refusal(refusal)
    assert SENTINEL not in body


def test_a_refused_id_comes_back_null_with_no_byte_of_its_leaf(
    registry: ProjectRegistry, tmp_path: Path
) -> None:
    """#1257's ``id`` face: the SDK echoes a string ``id`` it answers, so the
    scan's answer must carry ``null`` and none of the leaf in any spelling."""
    room = MAX_REQUEST_BODY_BYTES - len(_placed(b'""', "id"))
    leaf = "\x7f" * (room - 4) + "\U0001f600"
    raw = _placed(json.dumps(leaf, ensure_ascii=False).encode(), "id")
    assert len(raw) == MAX_REQUEST_BODY_BYTES

    with open_client(build_server(registry), tmp_path) as (client, session):
        answer = client.post("/mcp", content=raw, headers=headers(session))

    assert answer.status_code == 400
    assert answer.json()["id"] is None
    for spelling in (b"\x7f", b"\\u007f", "\U0001f600".encode(), b"\\ud83d"):
        assert spelling not in answer.content.lower(), spelling


# -- AC7: the post-parse refusals the scan lets through ---------------------------


def _scalar_at_level(level: int) -> dict[str, Any]:
    """Arguments whose one scalar sits at ``level``, the arguments object being 1."""
    value: Any = 1
    for _ in range(level - 1):
        value = {"a": value}
    assert isinstance(value, dict)
    return value


#: ``_unbounded``'s three refusals, each driven by a body the scan admits:
#: ``MAX_PARAMS_NODES + 1`` values of ``{}``, two scan tokens each; the 24 MiB
#: ASCII leaf the DoR measured; and a scalar one level past
#: ``MAX_PARAMS_NESTING``, whose innermost object sits at body depth
#: ``MAX_PARAMS_NESTING + 2``, the scan's own limit.
POST_PARSE: Final[dict[str, tuple[Callable[[], dict[str, Any]], int, str]]] = {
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
    """Bearer auth runs first, so a caller without the token never reaches the
    scan. The authenticated post is the control that the spy sees the scan run."""
    scanned: list[int] = []

    def spy(body: bytes) -> str | None:
        scanned.append(len(body))
        return scan(body)

    monkeypatch.setattr(daemon_server, "scan", spy)
    at_cap = _empty_objects_to(MAX_REQUEST_BODY_BYTES, "a top-level member")

    with open_client(build_server(registry), tmp_path) as (client, session):
        scanned.clear()
        wrong = client.post(
            "/mcp",
            content=at_cap,
            headers={**headers(session), "Authorization": "Bearer not-the-token"},
        )
        unauthenticated = list(scanned)
        client.post("/mcp", content=LIST_TOOLS, headers=headers(session))

    assert wrong.status_code == 401
    assert unauthenticated == []
    assert scanned == [len(LIST_TOOLS)]


def test_a_refused_initialize_opens_no_session(registry: ProjectRegistry, tmp_path: Path) -> None:
    """Refused before the session manager sees it. An accepted initialize on the
    same server is the control that the registry read here moves."""
    oversized = {
        **INITIALIZE,
        "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "a" * (MAX_ENVELOPE_STRING_BYTES + 1), "version": "1"},
        },
    }
    server = build_server(registry)

    with open_client(server, tmp_path) as (client, _):
        sessions = server.session_manager._server_instances
        before = set(sessions)
        refused = client.post("/mcp", json=oversized, headers=headers())
        after_refusal = set(sessions)
        accepted = client.post("/mcp", json=INITIALIZE, headers=headers())
        after_acceptance = set(sessions)

    assert refused.status_code == 400
    assert refused.json() == _refusal(STRING_REFUSAL)
    assert "mcp-session-id" not in refused.headers
    assert after_refusal == before
    assert after_acceptance == before | {accepted.headers["mcp-session-id"]}


@pytest.mark.parametrize("limit", sorted(LIMITS))
def test_a_session_answers_normally_after_each_kind_of_refusal(
    limit: str, registry: ProjectRegistry, tmp_path: Path
) -> None:
    fragment, refusal, _ = LIMITS[limit]

    with open_client(build_server(registry), tmp_path) as (client, session):
        refused = client.post(
            "/mcp", content=_placed(fragment, "params.name"), headers=headers(session)
        )
        listed = client.post("/mcp", content=LIST_TOOLS, headers=headers(session))

    assert refused.status_code == 400
    assert refused.json() == _refusal(refusal)
    assert listed.status_code == 200, listed.text
    assert payload(listed)["result"]["tools"]


def _holding_a_nul(size: int) -> bytes:
    skeleton = _placed(b'"\x00"', "arguments.query")
    body = skeleton.replace(b'"\x00"', b'"' + b"a" * (size - len(skeleton)) + b'\x00"', 1)
    assert len(body) == size
    return body


def test_the_scan_answers_up_to_the_body_cap_and_the_sdks_413_past_it(
    registry: ProjectRegistry, tmp_path: Path
) -> None:
    """A body past the cap is replayed unscanned to the SDK's
    ``RequestBodyLimitMiddleware``. Both bodies hold a NUL, which the scan
    refuses wherever it reads one."""
    with open_client(build_server(registry), tmp_path) as (client, session):
        at_cap = client.post(
            "/mcp", content=_holding_a_nul(MAX_REQUEST_BODY_BYTES), headers=headers(session)
        )
        past_cap = client.post(
            "/mcp", content=_holding_a_nul(MAX_REQUEST_BODY_BYTES + 1), headers=headers(session)
        )

    assert at_cap.status_code == 400
    assert at_cap.json() == _refusal(ENCODING_REFUSAL)
    assert past_cap.status_code == 413
    assert past_cap.content == b"Request body too large"
