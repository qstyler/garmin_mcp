"""The server asks the MCP client for the Garmin MFA code via elicitation."""

import threading
from unittest.mock import Mock

import pytest
from mcp import types
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session

import garmin_mcp
from garmin_mcp import _PendingGarminClient, _ToolFilter
from garmin_mcp.mfa_elicitation import MfaBroker, MfaGate, register_submit_tool


def _login_needing_mfa(broker, accepted_code="123456", client=None):
    """A login function that asks the broker for a code like init_api does."""
    calls = {"count": 0, "codes": []}

    def login():
        calls["count"] += 1
        code = broker.request_code()
        calls["codes"].append(code)
        return client if code == accepted_code else None

    return login, calls


def _app_with_tool(client_holder):
    app = _ToolFilter(FastMCP("mfa-test"), set(), set())
    register_submit_tool(app._app, garmin_mcp._login_gate)

    @app.tool()
    async def get_full_name() -> str:
        """Return the user's name."""
        return client_holder.get_full_name()

    return app


def _elicitation(answer):
    """Client elicitation callback that answers with `answer` (list of results)."""
    asked = []

    async def callback(_context, params):
        asked.append(params.message)
        return answer.pop(0)

    return callback, asked


def _accept(code):
    return types.ElicitResult(action="accept", content={"code": code})


@pytest.fixture
def gate_setup(monkeypatch):
    broker = MfaBroker(wait_timeout=5)
    real = Mock()
    real.get_full_name.return_value = "Alice"
    pending = _PendingGarminClient(timeout=5)
    gate = MfaGate(pending, broker, settle_timeout=5, poll=0.01)
    monkeypatch.setattr(garmin_mcp, "_login_gate", gate)
    return broker, pending, real


async def test_tool_call_elicits_code_and_continues(gate_setup):
    broker, pending, real = gate_setup
    login, calls = _login_needing_mfa(broker, client=real)
    pending.start(login)
    app = _app_with_tool(pending)
    callback, asked = _elicitation([_accept(" 123456 ")])

    async with create_connected_server_and_client_session(
        app._app, elicitation_callback=callback
    ) as session:
        result = await session.call_tool("get_full_name", {})

    assert not result.isError, result.content
    assert result.content[0].text == "Alice"
    assert calls["codes"] == ["123456"]
    assert len(asked) == 1 and "security code" in asked[0]


async def test_declined_elicitation_reports_error_and_keeps_waiting(gate_setup):
    broker, pending, real = gate_setup
    login, calls = _login_needing_mfa(broker, client=real)
    pending.start(login)
    app = _app_with_tool(pending)
    callback, _ = _elicitation(
        [types.ElicitResult(action="decline"), _accept("123456")]
    )

    async with create_connected_server_and_client_session(
        app._app, elicitation_callback=callback
    ) as session:
        first = await session.call_tool("get_full_name", {})
        second = await session.call_tool("get_full_name", {})

    assert first.isError and "not provided" in first.content[0].text
    assert not second.isError and second.content[0].text == "Alice"
    assert calls["count"] == 1


async def test_wrong_code_restarts_login_on_next_call(gate_setup):
    broker, pending, real = gate_setup
    login, calls = _login_needing_mfa(broker, client=real)
    pending.start(login)
    app = _app_with_tool(pending)
    callback, _ = _elicitation([_accept("000000"), _accept("123456")])

    async with create_connected_server_and_client_session(
        app._app, elicitation_callback=callback
    ) as session:
        first = await session.call_tool("get_full_name", {})
        second = await session.call_tool("get_full_name", {})

    assert first.isError and "rejected" in first.content[0].text
    assert not second.isError and second.content[0].text == "Alice"
    assert calls["count"] == 2
    assert calls["codes"] == ["000000", "123456"]


async def test_client_without_elicitation_uses_submit_tool(gate_setup):
    broker, pending, real = gate_setup
    login, calls = _login_needing_mfa(broker, client=real)
    pending.start(login)
    app = _app_with_tool(pending)

    async with create_connected_server_and_client_session(app._app) as session:
        first = await session.call_tool("get_full_name", {})
        submitted = await session.call_tool("garmin_submit_mfa", {"code": "123456"})
        second = await session.call_tool("get_full_name", {})

    assert first.isError and "garmin_submit_mfa" in first.content[0].text
    assert not submitted.isError and "Signed in" in submitted.content[0].text
    assert second.content[0].text == "Alice"
    assert calls["codes"] == ["123456"]


async def test_submit_tool_wrong_code_then_new_code(gate_setup):
    broker, pending, real = gate_setup
    login, calls = _login_needing_mfa(broker, client=real)
    pending.start(login)
    app = _app_with_tool(pending)

    async with create_connected_server_and_client_session(app._app) as session:
        wrong = await session.call_tool("garmin_submit_mfa", {"code": "000000"})
        retry = await session.call_tool("get_full_name", {})
        right = await session.call_tool("garmin_submit_mfa", {"code": "123456"})
        done = await session.call_tool("get_full_name", {})

    assert wrong.isError and "rejected" in wrong.content[0].text
    assert retry.isError and "garmin_submit_mfa" in retry.content[0].text
    assert not right.isError
    assert done.content[0].text == "Alice"
    assert calls["count"] == 2


async def test_submit_tool_after_expired_login_asks_for_new_code(gate_setup):
    broker, pending, real = gate_setup
    login, calls = _login_needing_mfa(broker, client=real)
    pending.start(login)
    app = _app_with_tool(pending)

    async with create_connected_server_and_client_session(app._app) as session:
        await session.call_tool("garmin_submit_mfa", {"code": "000000"})
        stale = await session.call_tool("garmin_submit_mfa", {"code": "111111"})
        right = await session.call_tool("garmin_submit_mfa", {"code": "123456"})

    assert stale.isError and "new code" in stale.content[0].text
    assert not right.isError
    assert calls["codes"] == ["000000", "123456"]


async def test_submit_tool_when_already_signed_in(gate_setup):
    _, pending, real = gate_setup
    pending.start(lambda: real)
    app = _app_with_tool(pending)

    async with create_connected_server_and_client_session(app._app) as session:
        await session.call_tool("get_full_name", {})
        result = await session.call_tool("garmin_submit_mfa", {"code": "123456"})

    assert not result.isError and "Already signed in" in result.content[0].text


async def test_cancelled_elicitation_points_at_submit_tool(gate_setup):
    broker, pending, real = gate_setup
    login, _ = _login_needing_mfa(broker, client=real)
    pending.start(login)
    app = _app_with_tool(pending)
    callback, _ = _elicitation([types.ElicitResult(action="cancel")])

    async with create_connected_server_and_client_session(
        app._app, elicitation_callback=callback
    ) as session:
        result = await session.call_tool("get_full_name", {})

    assert result.isError and "garmin_submit_mfa" in result.content[0].text
    broker.submit("stop")


async def test_no_elicitation_when_login_needs_no_code(gate_setup):
    _, pending, real = gate_setup
    pending.start(lambda: real)
    app = _app_with_tool(pending)
    callback, asked = _elicitation([])

    async with create_connected_server_and_client_session(
        app._app, elicitation_callback=callback
    ) as session:
        result = await session.call_tool("get_full_name", {})

    assert result.content[0].text == "Alice"
    assert asked == []


def test_broker_times_out_without_code():
    broker = MfaBroker(wait_timeout=0.05)
    with pytest.raises(RuntimeError, match="not entered in time"):
        broker.request_code()
    assert not broker.needs_code()
    assert broker.attempted


def test_init_api_uses_mfa_provider(monkeypatch, tmp_path):
    from garminconnect import GarminConnectAuthenticationError

    first = Mock()
    first.login.side_effect = GarminConnectAuthenticationError("token file missing")
    first.client.login.return_value = ("needs_mfa", {"state": 1})
    second = Mock()
    monkeypatch.setattr(garmin_mcp, "Garmin", Mock(side_effect=[first, first, second]))
    provider = Mock(return_value="654321")

    result = garmin_mcp.init_api(
        "user@example.invalid",
        "unused-test-password",
        tokenstore=str(tmp_path / "tokens"),
        tokenstore_base64=str(tmp_path / "b64"),
        mfa_provider=provider,
    )

    provider.assert_called_once()
    first.resume_login.assert_called_once_with({"state": 1}, "654321")
    assert result is second


async def test_stateless_http_skips_elicitation(monkeypatch):
    broker = MfaBroker(wait_timeout=5)
    pending = _PendingGarminClient(timeout=5)
    gate = MfaGate(pending, broker, settle_timeout=5, poll=0.01, stateless_http=True)
    monkeypatch.setattr(garmin_mcp, "_login_gate", gate)
    login, _ = _login_needing_mfa(broker, client=Mock())
    pending.start(login)
    app = _app_with_tool(pending)
    callback, asked = _elicitation([])

    async with create_connected_server_and_client_session(
        app._app, elicitation_callback=callback
    ) as session:
        result = await session.call_tool("get_full_name", {})

    assert result.isError and "garmin_submit_mfa" in result.content[0].text
    assert asked == []
    broker.submit("stop")
