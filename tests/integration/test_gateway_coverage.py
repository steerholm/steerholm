"""Coverage for gateway branches: auth cache, reconcile edges, supervisor, serve."""
import errno
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from steerholm.process_manager import ServerHealth
from tests.conftest import make_gateway, make_mock_process


# ─── auth cache ─────────────────────────────────────────────────────


def test_auth_cache_evicts_oldest_over_cap(config_manager):
    t1 = config_manager.add_agent("a")
    t2 = config_manager.add_agent("b")
    t3 = config_manager.add_agent("c")
    gateway = make_gateway(config_manager)
    gateway._auth_cache_max = 2

    assert gateway._resolve_agent_from_token(t1) == "a"
    assert gateway._resolve_agent_from_token(t2) == "b"
    assert gateway._resolve_agent_from_token(t3) == "c"

    assert len(gateway._auth_cache) == 2  # oldest (a) evicted


def test_auth_cache_hit_returns_without_rebcrypt(config_manager, monkeypatch):
    import steerholm.gateway as gw
    token = config_manager.add_agent("a")
    gateway = make_gateway(config_manager)

    assert gateway._resolve_agent_from_token(token) == "a"  # populates cache
    spy = MagicMock(wraps=gw.bcrypt.checkpw)
    monkeypatch.setattr(gw.bcrypt, "checkpw", spy)
    assert gateway._resolve_agent_from_token(token) == "a"  # cache hit
    spy.assert_not_called()


def test_auth_cache_is_invalidated_when_the_stored_hash_goes(config_manager):
    # The cache is trusted only while the agent's stored hash is unchanged, so
    # a hash that disappears from the config invalidates the cached token at
    # once rather than letting it keep authenticating.
    token = config_manager.add_agent("a")
    gateway = make_gateway(config_manager)
    assert gateway._resolve_agent_from_token(token) == "a"  # populate cache

    with config_manager._change() as config:
        config.agents["a"].key_hash = None
    assert gateway._resolve_agent_from_token(token) is None  # invalidated, then miss


# ─── reconcile edge branches ────────────────────────────────────────


@pytest.mark.asyncio
async def test_reconcile_restarts_on_spec_change(config_manager):
    config_manager.add_server("srv", command="echo one")
    gateway = make_gateway(config_manager)

    async def start_side_effect(server):
        proc = make_mock_process(server.name, ["t"])
        proc.server_config = server
        gateway.daemon.shared_processes[server.name] = proc

    async def stop_side_effect(name):
        gateway.daemon.shared_processes.pop(name, None)

    gateway.daemon.start_shared_server = AsyncMock(side_effect=start_side_effect)
    gateway.daemon.stop_shared_server = AsyncMock(side_effect=stop_side_effect)

    await gateway.reconcile_servers()
    assert gateway.daemon.start_shared_server.await_count == 1

    # Change the server's command -> reconcile must stop + restart it.
    from steerholm.models import Server, ServerType
    config_manager.config.servers["srv"] = Server(
        name="srv", command="echo TWO", server_type=ServerType.stdio
    )
    result = await gateway.reconcile_servers()
    assert result["started"] == ["srv"]
    assert gateway.daemon.start_shared_server.await_count == 2
    gateway.daemon.stop_shared_server.assert_awaited()


@pytest.mark.asyncio
async def test_reconcile_reports_failed_start(config_manager):
    config_manager.add_server("broken", command="bad")
    gateway = make_gateway(config_manager)
    gateway.daemon.start_shared_server = AsyncMock(side_effect=RuntimeError("nope"))

    result = await gateway.reconcile_servers()
    assert result["failed"] == ["broken"]
    assert result["started"] == []


@pytest.mark.asyncio
async def test_reconcile_reports_failed_stop(config_manager):
    gateway = make_gateway(config_manager)
    gateway.daemon.shared_processes["ghost"] = make_mock_process("ghost", ["t"])
    gateway.daemon.stop_shared_server = AsyncMock(side_effect=RuntimeError("stuck"))

    result = await gateway.reconcile_servers()  # ghost not in config -> stop, which fails
    assert result["failed"] == ["ghost"]


# ─── supervisor / liveness ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_health_check_leaves_slow_server_alone(config_manager):
    gateway = make_gateway(config_manager)
    slow = make_mock_process("slow", ["t"])
    slow.session = MagicMock()

    async def hang():
        await asyncio.sleep(3600)

    slow.list_tools = AsyncMock(side_effect=hang)
    gateway.daemon.shared_processes["slow"] = slow
    gateway.daemon.stop_shared_server = AsyncMock()

    # Patch the timeout so the test doesn't actually wait 10s.
    import steerholm.gateway as gw
    orig_wait_for = gw.asyncio.wait_for

    async def fast_wait_for(coro, timeout):
        return await orig_wait_for(coro, 0.05)

    with pytest.MonkeyPatch().context() as mp:
        mp.setattr(gw.asyncio, "wait_for", fast_wait_for)
        await gateway._restart_unhealthy_servers()

    gateway.daemon.stop_shared_server.assert_not_called()  # slow != dead


@pytest.mark.asyncio
async def test_reconcile_loop_runs_and_survives_errors(config_manager, monkeypatch):
    import steerholm.gateway as gw
    gateway = make_gateway(config_manager)
    gateway._restart_unhealthy_servers = AsyncMock()
    gateway.reconcile_servers = AsyncMock(side_effect=RuntimeError("transient"))

    calls = {"n": 0}

    async def fake_sleep(_):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr(gw.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        await gateway._reconcile_loop(interval=0)

    gateway._restart_unhealthy_servers.assert_awaited()
    gateway.reconcile_servers.assert_awaited()  # raised, was caught + logged


# ─── serve() ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_serve_runs_and_cancels_supervisor(config_manager, monkeypatch):
    import uvicorn
    gateway = make_gateway(config_manager)
    monkeypatch.setattr(gateway, "reconcile_servers", AsyncMock())
    monkeypatch.setattr(gateway, "create_asgi_app", lambda host, port: MagicMock())

    async def hang(interval=30.0):
        await asyncio.sleep(3600)

    monkeypatch.setattr(gateway, "_reconcile_loop", hang)

    fake_server = MagicMock()
    fake_server.serve = AsyncMock()
    monkeypatch.setattr(uvicorn, "Server", lambda config: fake_server)
    monkeypatch.setattr(uvicorn, "Config", lambda *a, **k: MagicMock())

    stopped = AsyncMock()
    monkeypatch.setattr(gateway.daemon, "stop_all_shared", stopped)
    await gateway.serve("127.0.0.1", 0)
    fake_server.serve.assert_awaited_once()
    stopped.assert_awaited_once()          # the daemon stops the servers it started


# ─── __init__, agent-context, tool error paths ─────────────────────


def test_gateway_real_init(config_manager):
    from steerholm.gateway import SteerholmGateway
    gw = SteerholmGateway()
    assert gw._auth_cache_max == 4096
    assert gw.session_server is not None


def test_current_agent_name_without_context_denies(config_manager):
    from mcp.shared.exceptions import McpError
    gateway = make_gateway(config_manager)
    with pytest.raises(McpError):
        gateway._current_agent_name()


@pytest.mark.asyncio
async def test_list_allowed_tools_logs_and_skips_on_error(config_manager):
    config_manager.add_server("srv", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "srv", tool="*")
    gateway = make_gateway(config_manager)
    proc = make_mock_process("srv", ["t"])
    proc.session = MagicMock()
    proc.list_tools = AsyncMock(side_effect=RuntimeError("boom"))
    gateway.daemon.shared_processes["srv"] = proc
    assert await gateway._list_allowed_tools("agent") == []


@pytest.mark.asyncio
async def test_resolve_tool_server_logs_and_returns_none_on_error(config_manager):
    config_manager.add_server("srv", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "srv", tool="*")
    gateway = make_gateway(config_manager)
    proc = make_mock_process("srv", ["t"])
    proc.session = MagicMock()
    proc.list_tools = AsyncMock(side_effect=RuntimeError("boom"))
    gateway.daemon.shared_processes["srv"] = proc
    # Not found among the servers that answered — and the one that failed is named.
    policy = gateway._load_agent_policy("agent")
    assert await gateway._resolve_tool_server(policy, "t") == (None, ["srv"])


@pytest.mark.asyncio
async def test_call_tool_server_unavailable_when_no_process(config_manager, monkeypatch):
    from mcp.shared.exceptions import McpError
    config_manager.add_server("srv", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "srv", tool="*")
    gateway = make_gateway(config_manager)
    monkeypatch.setattr(gateway, "_resolve_tool_server", AsyncMock(return_value=("srv", [])))
    with pytest.raises(McpError):
        await gateway._call_tool_for_agent("agent", "t", {})


@pytest.mark.asyncio
async def test_call_tool_wraps_generic_error(config_manager):
    from mcp.shared.exceptions import McpError
    config_manager.add_server("srv", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "srv", tool="*")
    gateway = make_gateway(config_manager)
    proc = make_mock_process("srv", ["t"])
    proc.session = MagicMock()
    proc.call_tool = AsyncMock(side_effect=RuntimeError("kaboom"))
    gateway.daemon.shared_processes["srv"] = proc
    with pytest.raises(McpError):
        await gateway._call_tool_for_agent("agent", "t", {})


@pytest.mark.asyncio
async def test_call_tool_reraises_mcp_error(config_manager):
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData
    config_manager.add_server("srv", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "srv", tool="*")
    gateway = make_gateway(config_manager)
    proc = make_mock_process("srv", ["t"])
    proc.session = MagicMock()
    proc.call_tool = AsyncMock(side_effect=McpError(ErrorData(code=-31001, message="denied")))
    gateway.daemon.shared_processes["srv"] = proc
    with pytest.raises(McpError):
        await gateway._call_tool_for_agent("agent", "t", {})


@pytest.mark.asyncio
async def test_restart_unhealthy_skips_none_session(config_manager):
    gateway = make_gateway(config_manager)
    dead = make_mock_process("dead", ["t"])
    dead.session = None
    gateway.daemon.shared_processes["dead"] = dead
    gateway.daemon.stop_shared_server = AsyncMock()
    await gateway._restart_unhealthy_servers()
    gateway.daemon.stop_shared_server.assert_not_called()


@pytest.mark.asyncio
async def test_restart_unhealthy_stop_failure_is_logged(config_manager):
    gateway = make_gateway(config_manager)
    broken = make_mock_process("broken", ["t"])
    broken.session = MagicMock()
    broken.list_tools = AsyncMock(side_effect=RuntimeError("dead"))
    gateway.daemon.shared_processes["broken"] = broken
    gateway.daemon.stop_shared_server = AsyncMock(side_effect=RuntimeError("cant stop"))
    await gateway._restart_unhealthy_servers()  # must not raise


# ─── serve() error branches ─────────────────────────────────────────


def _mock_bind_socket(errno):
    err = OSError()
    err.errno = errno
    sock = MagicMock()
    sock.__enter__ = lambda s: sock
    sock.__exit__ = lambda s, *a: False
    sock.bind = MagicMock(side_effect=err)
    return sock


@pytest.mark.asyncio
async def test_serve_port_in_use_exits(config_manager, monkeypatch):
    gateway = make_gateway(config_manager)
    monkeypatch.setattr(gateway, "reconcile_servers", AsyncMock())
    monkeypatch.setattr("socket.socket", lambda *a, **k: _mock_bind_socket(errno.EADDRINUSE))
    with pytest.raises(SystemExit):
        await gateway.serve("127.0.0.1", 4767)


@pytest.mark.asyncio
async def test_serve_other_bind_error_reraises(config_manager, monkeypatch):
    gateway = make_gateway(config_manager)
    monkeypatch.setattr(gateway, "reconcile_servers", AsyncMock())
    monkeypatch.setattr("socket.socket", lambda *a, **k: _mock_bind_socket(13))
    with pytest.raises(OSError):
        await gateway.serve("127.0.0.1", 4767)


# ─── session-agent binding eviction ────────────────────────────────


@pytest.mark.asyncio
async def test_session_agent_binding_evicts_oldest(config_manager):
    from steerholm.gateway import SteerholmAuthenticatedStreamableHTTPApp
    from mcp.server.streamable_http import MCP_SESSION_ID_HEADER

    gateway = make_gateway(config_manager)
    gateway._authenticate_authorization_header = MagicMock(return_value="agent")

    ids = iter(["s1", "s2"])

    async def handle_request(scope, receive, send):
        sid = next(ids)
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(MCP_SESSION_ID_HEADER.encode("latin1"), sid.encode("latin1"))]})

    manager = MagicMock()
    manager.handle_request = AsyncMock(side_effect=handle_request)
    app = SteerholmAuthenticatedStreamableHTTPApp(gateway, manager)
    app._max_sessions = 1

    async def recv():
        return {}

    async def snd(_):
        return None

    scope = {"headers": [(b"authorization", b"Bearer tok")], "method": "POST", "state": {}}
    await app(dict(scope), recv, snd)
    await app(dict(scope), recv, snd)

    assert list(app._session_agents.keys()) == ["s2"]  # s1 evicted


@pytest.mark.asyncio
async def test_agent_without_an_id_is_denied_not_crashed(config_manager):
    # Grants key on the id, so an agent without one holds none. Synthesising a
    # policy from its name would put a reusable name in an id field.
    from mcp.shared.exceptions import McpError
    config_manager.add_agent("bob")
    config_manager.config.agents["bob"].id = None
    gateway = make_gateway(config_manager)

    with pytest.raises(McpError, match="no usable identity"):
        gateway._load_agent_policy("bob")


@pytest.mark.asyncio
async def test_a_grant_naming_a_server_that_is_gone_is_skipped(config_manager):
    # A policy can outlive its server if it is edited by hand or restored from a
    # backup taken before the server was removed.
    config_manager.add_server("srv", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "srv", tool="*")
    policy = config_manager.load_policy("agent")
    policy.permissions["srv_0000000000000000"] = policy.permissions[
        config_manager._server_id("srv")]
    gateway = make_gateway(config_manager)
    proc = make_mock_process("srv", ["t"])
    proc.session = MagicMock()
    gateway.daemon.shared_processes["srv"] = proc

    # Register a process under the key the unresolvable id would look up, so the
    # test fails if the "server is gone" guard is removed rather than passing
    # because get_shared_process(None) happens to return None.
    gateway.daemon.shared_processes[None] = proc

    reachable = [name for _sid, name, _p in gateway._iter_accessible_processes(policy)]
    assert reachable == ["srv"]


def test_a_hashless_agent_is_reported_once_not_per_attempt(config_manager, caplog):
    # The check sits in the authentication path, so warning on every attempt
    # would put a line in the daemon log per tool call.
    config_manager.add_agent("hashless")
    with config_manager._change() as config:
        config.agents["hashless"].key_hash = None
    gateway = make_gateway(config_manager)

    with caplog.at_level("WARNING"):
        for _ in range(25):
            gateway._resolve_agent_from_token("steer_sk_" + "z" * 32)

    assert caplog.text.count("has no stored key hash") == 1


@pytest.mark.asyncio
async def test_the_daemon_answers_while_its_servers_are_still_starting(config_manager, monkeypatch):
    # Started before the port opened, a slow server (an `npx` download on a cold
    # machine) kept the daemon silent, and the installer reported it as down.
    import contextlib
    import socket

    import httpx

    from steerholm import process_manager as pm

    config_manager.add_server("slow", command="never-connects")
    gateway = make_gateway(config_manager)
    started, cancelled = asyncio.Event(), []

    async def never_connects(self):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(self.server_config.name)
            raise

    monkeypatch.setattr(pm.ServerProcess, "start", never_connects)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    serving = asyncio.create_task(gateway.serve("127.0.0.1", port))
    try:
        await asyncio.wait_for(started.wait(), 10)
        answer = None
        async with httpx.AsyncClient() as client:
            for _ in range(200):
                try:
                    answer = await client.get(f"http://127.0.0.1:{port}/healthz")
                    break
                except httpx.ConnectError:
                    await asyncio.sleep(0.05)
        assert answer is not None and answer.json()["service"] == "steerholm"
        assert gateway.server_status()["slow"]["state"] == "starting"
    finally:
        serving.cancel()
        with contextlib.suppress(asyncio.CancelledError, SystemExit):
            await serving
    assert cancelled == ["slow"]      # shutting down mid-start does not leave it behind


@pytest.mark.asyncio
@pytest.mark.parametrize("down", ["process died", "not running"])
async def test_a_tool_on_a_server_that_is_down_is_unavailable_not_denied(config_manager, down):
    # A call to a crashed server's tool reported the tool as not found
    # and was logged as a policy denial.
    from mcp.shared.exceptions import McpError
    from steerholm.errors import SERVER_UNAVAILABLE_CODE
    config_manager.add_server("srv", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "srv", tool="*")
    gateway = make_gateway(config_manager)
    if down == "process died":
        proc = make_mock_process("srv", ["echo"])
        proc.session = MagicMock()
        proc.list_tools = AsyncMock(side_effect=BrokenPipeError("gone"))
        gateway.daemon.shared_processes["srv"] = proc

    with pytest.raises(McpError) as raised:
        await gateway._call_tool_for_agent("agent", "echo", {})
    assert raised.value.error.code == SERVER_UNAVAILABLE_CODE
    event = gateway.event_log.recent()[-1]
    assert (event.decision, event.server) == ("error", "srv")


@pytest.mark.asyncio
async def test_a_tool_no_answering_server_has_is_still_denied(config_manager):
    from mcp.shared.exceptions import McpError
    from steerholm.errors import AUTHORIZATION_DENIED_CODE
    config_manager.add_server("srv", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "srv", tool="*")
    gateway = make_gateway(config_manager)
    proc = make_mock_process("srv", ["echo"])
    proc.session = MagicMock()
    gateway.daemon.shared_processes["srv"] = proc

    with pytest.raises(McpError) as raised:
        await gateway._call_tool_for_agent("agent", "no-such-tool", {})
    assert raised.value.error.code == AUTHORIZATION_DENIED_CODE
    assert gateway.event_log.recent()[-1].decision == "denied"


@pytest.mark.asyncio
async def test_a_tool_on_two_servers_goes_to_the_one_whose_grant_matches(config_manager):
    # Both offer read_file; it is granted only on "b". It was listed from "b"
    # but routed to "a", and denied there.
    config_manager.add_server("a", command="echo")
    config_manager.add_server("b", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "a", tool="list_dir")
    config_manager.grant_permission("agent", "b", tool="read_file")
    gateway = make_gateway(config_manager)
    gateway.daemon.shared_processes["a"] = make_mock_process("a", ["read_file", "list_dir"])
    gateway.daemon.shared_processes["b"] = make_mock_process("b", ["read_file"])

    policy = gateway._load_agent_policy("agent")
    assert await gateway._resolve_tool_server(policy, "read_file") == ("b", [])
    result = await gateway._call_tool_for_agent("agent", "read_file", {})
    assert result.content[0].text == "result from b"
    assert gateway.event_log.recent()[-1].decision == "allowed"


@pytest.mark.asyncio
async def test_a_tool_on_a_granted_server_without_a_grant_for_it_is_not_allowed(config_manager):
    from mcp.shared.exceptions import McpError
    from steerholm.errors import AUTHORIZATION_DENIED_CODE
    config_manager.add_server("a", command="echo")
    config_manager.add_server("b", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "a", tool="list_dir")
    config_manager.grant_permission("agent", "b", tool="*")
    gateway = make_gateway(config_manager)
    gateway.daemon.shared_processes["a"] = make_mock_process("a", ["delete", "list_dir"])
    gateway.daemon.shared_processes["b"] = make_mock_process("b", ["read_file"])

    with pytest.raises(McpError) as raised:
        await gateway._call_tool_for_agent("agent", "delete", {})
    assert raised.value.error.code == AUTHORIZATION_DENIED_CODE
    assert "not allowed" in raised.value.error.message
    event = gateway.event_log.recent()[-1]
    assert (event.decision, event.server) == ("denied", "a")
    gateway.daemon.shared_processes["a"].call_tool.assert_not_called()


@pytest.mark.asyncio
async def test_a_down_server_with_a_grant_for_the_tool_is_unavailable(config_manager):
    # "a" has the tool but no grant for it; "b", which does, did not answer.
    from mcp.shared.exceptions import McpError
    from steerholm.errors import SERVER_UNAVAILABLE_CODE
    config_manager.add_server("a", command="echo")
    config_manager.add_server("b", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "a", tool="list_dir")
    config_manager.grant_permission("agent", "b", tool="read_file")
    gateway = make_gateway(config_manager)
    gateway.daemon.shared_processes["a"] = make_mock_process("a", ["read_file", "list_dir"])

    with pytest.raises(McpError) as raised:
        await gateway._call_tool_for_agent("agent", "read_file", {})
    assert raised.value.error.code == SERVER_UNAVAILABLE_CODE
    event = gateway.event_log.recent()[-1]
    assert event.server == "b"
    assert event.reason == ("No server that answered has tool 'read_file' with a "
                            "grant for it; b did not answer.")


@pytest.mark.asyncio
async def test_only_down_servers_with_a_grant_for_the_tool_are_named(config_manager):
    from mcp.shared.exceptions import McpError
    from steerholm.errors import SERVER_UNAVAILABLE_CODE
    for name in ("a", "b", "c"):
        config_manager.add_server(name, command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "a", tool="list_dir")
    config_manager.grant_permission("agent", "b", tool="read_file")
    config_manager.grant_permission("agent", "c", tool="list_dir")
    gateway = make_gateway(config_manager)
    gateway.daemon.shared_processes["a"] = make_mock_process("a", ["read_file", "list_dir"])

    with pytest.raises(McpError) as raised:
        await gateway._call_tool_for_agent("agent", "read_file", {})
    assert raised.value.error.code == SERVER_UNAVAILABLE_CODE
    assert gateway.event_log.recent()[-1].server == "b"


@pytest.mark.asyncio
async def test_an_unusable_tool_pattern_on_one_server_does_not_break_another(config_manager):
    from steerholm.models import ToolPermission
    config_manager.add_server("a", command="echo")
    config_manager.add_server("b", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "b", tool="read_file")
    policy = config_manager.load_policy("agent")
    policy.permissions = {config_manager._server_id("a"): [ToolPermission(name="[z-a]")],
                          **policy.permissions}   # as an older version could have written it
    config_manager.save_policy("agent", policy)
    gateway = make_gateway(config_manager)
    gateway.daemon.shared_processes["a"] = make_mock_process("a", ["read_file"])
    gateway.daemon.shared_processes["b"] = make_mock_process("b", ["read_file"])

    result = await gateway._call_tool_for_agent("agent", "read_file", {})
    assert result.content[0].text == "result from b"


@pytest.mark.asyncio
async def test_a_tool_no_server_could_allow_is_denied_although_one_is_down(config_manager):
    # "a" answers without the tool; "b" is down, and its grants don't cover it.
    from mcp.shared.exceptions import McpError
    from steerholm.errors import AUTHORIZATION_DENIED_CODE
    config_manager.add_server("a", command="echo")
    config_manager.add_server("b", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "a", tool="*")
    config_manager.grant_permission("agent", "b", tool="list_dir")
    gateway = make_gateway(config_manager)
    gateway.daemon.shared_processes["a"] = make_mock_process("a", ["read_file"])

    with pytest.raises(McpError) as raised:
        await gateway._call_tool_for_agent("agent", "nosuch", {})
    assert raised.value.error.code == AUTHORIZATION_DENIED_CODE
    assert gateway.event_log.recent()[-1].decision == "denied"


@pytest.mark.asyncio
async def test_a_down_server_without_a_grant_for_the_tool_does_not_hide_a_denial(config_manager):
    # "a" has the tool but no grant for it; "b" is down and has no grant for it either.
    from mcp.shared.exceptions import McpError
    from steerholm.errors import AUTHORIZATION_DENIED_CODE
    config_manager.add_server("a", command="echo")
    config_manager.add_server("b", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "a", tool="list_dir")
    config_manager.grant_permission("agent", "b", tool="list_dir")
    gateway = make_gateway(config_manager)
    gateway.daemon.shared_processes["a"] = make_mock_process("a", ["delete", "list_dir"])

    with pytest.raises(McpError) as raised:
        await gateway._call_tool_for_agent("agent", "delete", {})
    assert raised.value.error.code == AUTHORIZATION_DENIED_CODE
    event = gateway.event_log.recent()[-1]
    assert (event.decision, event.server) == ("denied", "a")


@pytest.mark.asyncio
async def test_serve_refuses_when_another_daemon_has_the_admin_channel(config_manager, monkeypatch):
    from steerholm import admin

    gateway = make_gateway(config_manager)

    async def taken(self):
        raise admin.ChannelInUse("Another Steerholm daemon is already running for this account.")

    monkeypatch.setattr(admin.AdminServer, "start", taken)
    with pytest.raises(SystemExit):
        await gateway.serve("127.0.0.1", 0)



@pytest.mark.asyncio
async def test_serve_exits_cleanly_when_the_admin_channel_cannot_open(config_manager, monkeypatch, caplog):
    from steerholm import admin

    gateway = make_gateway(config_manager)

    async def fails(self):
        raise OSError("AF_UNIX path too long")

    monkeypatch.setattr(admin.AdminServer, "start", fails)
    with pytest.raises(SystemExit):
        await gateway.serve("127.0.0.1", 0)
    assert "Could not open the admin channel" in caplog.text


@pytest.mark.asyncio
async def test_serve_removes_the_old_control_token(config_manager, monkeypatch):
    import steerholm.config as config_mod
    from steerholm import admin

    stale = config_mod.CONFIG_DIR / "control-token"
    stale.write_text("steer_ctl_left_by_0.1.2\n", encoding="utf-8")
    gateway = make_gateway(config_manager)

    async def stop_here(self):
        raise admin.ChannelInUse("stop the test once startup has run")

    monkeypatch.setattr(admin.AdminServer, "start", stop_here)
    with pytest.raises(SystemExit):
        await gateway.serve("127.0.0.1", 0)
    assert not stale.exists()


def test_the_daemon_keeps_the_config_it_loaded(config_manager):
    # Every change goes through the daemon, so it does not re-read the file on
    # each request: an edit behind its back takes effect only on restart.
    import steerholm.config as config_mod

    key = config_manager.add_agent("coder")
    gateway = make_gateway(config_manager)
    config_mod.CONFIG_FILE.write_text('{"servers": {}, "agents": {}}', encoding="utf-8")
    assert gateway._authenticate_authorization_header(f"Bearer {key}") == "coder"


# ─── independent fixes ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_server_refusing_an_allowed_call_is_logged_as_an_error(config_manager):
    from mcp.shared.exceptions import McpError
    from mcp.types import ErrorData
    config_manager.add_server("srv", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "srv", tool="*")
    gateway = make_gateway(config_manager)
    proc = make_mock_process("srv", ["t"])
    proc.call_tool = AsyncMock(side_effect=McpError(ErrorData(code=-32000, message="nope")))
    gateway.daemon.shared_processes["srv"] = proc

    with pytest.raises(McpError):
        await gateway._call_tool_for_agent("agent", "t", {})
    assert gateway.event_log.recent()[-1].decision == "error"


@pytest.mark.asyncio
async def test_a_tool_on_a_server_not_granted_is_logged_as_not_granted(config_manager):
    from mcp.shared.exceptions import McpError
    config_manager.add_server("mine", command="echo")
    config_manager.add_server("theirs", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "mine", tool="*")
    gateway = make_gateway(config_manager)
    gateway.daemon.shared_processes["mine"] = make_mock_process("mine", ["read"])
    gateway.daemon.shared_processes["theirs"] = make_mock_process("theirs", ["delete"])

    with pytest.raises(McpError) as raised:
        await gateway._call_tool_for_agent("agent", "delete", {})

    # The agent is not told which server has it; the audit log is.
    assert "theirs" not in raised.value.error.message
    event = gateway.event_log.recent()[-1]
    assert event.decision == "denied"
    assert event.reason == "Tool 'delete' is on server 'theirs', which is not granted to this agent."


@pytest.mark.asyncio
async def test_a_tool_call_reads_the_policy_once(config_manager, monkeypatch):
    config_manager.add_server("srv", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "srv", tool="*")
    gateway = make_gateway(config_manager)
    gateway.daemon.shared_processes["srv"] = make_mock_process("srv", ["t"])
    reads = []
    real = config_manager.load_policy
    monkeypatch.setattr(config_manager, "load_policy", lambda name: reads.append(name) or real(name))

    await gateway._call_tool_for_agent("agent", "t", {})
    assert reads == ["agent"]


@pytest.mark.asyncio
async def test_servers_waiting_their_turn_read_as_starting(config_manager, monkeypatch):
    # The reconcile starts servers one at a time; the ones it has not reached yet
    # used to read "stopped".
    from steerholm import process_manager as pm

    release = asyncio.Event()

    async def slow_start(self):
        await release.wait()

    monkeypatch.setattr(pm.ServerProcess, "start", slow_start)
    config_manager.add_server("one", command="x")
    config_manager.add_server("two", command="y")
    gateway = make_gateway(config_manager)

    gateway._reconcile_in_background()
    await asyncio.sleep(0)
    status = gateway.server_status()
    assert (status["one"]["state"], status["two"]["state"]) == ("starting", "starting")

    release.set()
    await asyncio.gather(*gateway._background)


@pytest.mark.asyncio
async def test_a_server_being_restarted_reads_as_starting(config_manager, monkeypatch):
    from steerholm import process_manager as pm

    config_manager.add_server("srv", command="old")
    gateway = make_gateway(config_manager)
    gateway.daemon.shared_processes["srv"] = make_mock_process("srv", ["t"])
    seen = []

    async def stop_then_look(name):
        gateway.daemon.shared_processes.pop(name, None)
        gateway.daemon.server_health.pop(name, None)

    async def start_and_look(self):
        seen.append(gateway.server_status()["srv"]["state"])

    monkeypatch.setattr(gateway.daemon, "stop_shared_server", stop_then_look)
    monkeypatch.setattr(pm.ServerProcess, "start", start_and_look)
    config_manager.modify_server("srv", command="new")
    await gateway.reconcile_servers()
    assert seen == ["starting"]          # not "stopped" between the stop and the start


@pytest.mark.asyncio
async def test_a_granted_server_is_never_reported_as_not_granted(config_manager):
    # Its cached tool list can still name a tool it no longer offers.
    from mcp.shared.exceptions import McpError
    from mcp.types import ListToolsResult
    config_manager.add_server("mine", command="echo")
    config_manager.add_agent("agent")
    config_manager.grant_permission("agent", "mine", tool="*")
    gateway = make_gateway(config_manager)
    proc = make_mock_process("mine", ["gone"])
    proc.list_tools = AsyncMock(return_value=ListToolsResult(tools=[]))   # no longer offered
    gateway.daemon.shared_processes["mine"] = proc

    with pytest.raises(McpError):
        await gateway._call_tool_for_agent("agent", "gone", {})
    assert "not granted" not in gateway.event_log.recent()[-1].reason


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["uid:0", "S-1-5-18"])
async def test_a_server_cannot_be_added_by_root_or_system(config_manager, caller):
    gateway = make_gateway(config_manager)
    with pytest.raises(ValueError, match="does not run servers as root or a system account"):
        await gateway.admin_handlers()["add_server"](caller, {"name": "git", "command": "x"})
    assert config_manager.get_server("git") is None


ENTRA = "S-1-12-1-1111-2222-3333-4444"


@pytest.mark.asyncio
async def test_where_the_spawner_starts_servers_one_it_never_could_is_refused_at_add(config_manager):
    # An Entra ID account has no logon the spawner can use: say so now, not
    # with a failed start after "Added".
    gateway = make_gateway(config_manager)
    gateway.daemon.spawner, gateway.daemon.privileged = "/run/steerholm/spawner.sock", True
    with pytest.raises(ValueError, match="Microsoft Entra ID"):
        await gateway.admin_handlers()["add_server"](ENTRA, {"name": "git", "command": "x"})
    assert config_manager.get_server("git") is None
    # A remote server is not started by the spawner.
    await gateway.admin_handlers()["add_server"](ENTRA, {"name": "api", "url": "http://x/mcp"})
    assert config_manager.get_server("api") is not None


@pytest.mark.asyncio
async def test_switching_a_server_to_a_command_checks_who_it_would_run_as(config_manager):
    from steerholm.models import Owner
    gateway = make_gateway(config_manager)
    gateway.daemon.spawner, gateway.daemon.privileged = "/run/steerholm/spawner.sock", True
    config_manager.add_server("api", url="http://x/mcp", owner=Owner(id=ENTRA, name="e"))
    # Changed by someone else: the owner, not the caller, is who it runs as.
    with pytest.raises(ValueError, match="Microsoft Entra ID"):
        await gateway.admin_handlers()["modify_server"]("uid:1000", {"name": "api", "command": "x"})
    assert config_manager.get_server("api").url == "http://x/mcp"


@pytest.mark.asyncio
async def test_a_daemon_of_ones_own_takes_servers_owned_by_its_account_only(config_manager):
    # `holm serve` by an Entra ID user: its own spawner runs servers as them,
    # so the privileged spawner's refusals do not apply — but a server owned
    # by anyone else it could never start, so that is refused at once.
    gateway = make_gateway(config_manager)
    gateway.daemon.spawner, gateway.daemon.privileged, gateway.daemon.account = "/tmp/s", False, ENTRA
    await gateway.admin_handlers()["add_server"](ENTRA, {"name": "git", "command": "x"})
    assert config_manager.get_server("git") is not None
    with pytest.raises(ValueError, match="can start servers only as"):
        await gateway.admin_handlers()["add_server"]("S-1-5-21-1-2-3-1001", {"name": "fs", "command": "x"})
    assert config_manager.get_server("fs") is None


@pytest.mark.parametrize("identity,refused", [
    ("uid:1000", None), ("uid:20", "system account"), (ENTRA, "Microsoft Entra ID"),
    ("S-1-5-21-1-2-3-1001", None), ("S-1-5-32-544", "not a person's account"),
])
def test_the_account_types_the_spawner_refuses(identity, refused):
    from steerholm.spawner import owner_refusal
    answer = owner_refusal(identity)
    assert (answer is None) if refused is None else (refused in answer)


def test_an_account_name_resolves_and_falls_back(monkeypatch):
    from steerholm import admin
    me = admin.own_identity()
    assert admin.account_name(me) not in ("", me)          # a real name, on every OS
    assert admin.account_name("uid:999999999") == "uid:999999999"


@pytest.mark.asyncio
async def test_the_owner_is_the_caller_not_what_the_request_says(config_manager):
    from steerholm.admin import own_identity
    gateway = make_gateway(config_manager)
    claim = {"id": "uid:4242", "name": "someone-else"}
    await gateway.admin_handlers()["add_server"](
        own_identity(), {"name": "git", "command": "x", "owner": claim})
    await gateway.admin_handlers()["add_agent"](own_identity(), {"name": "coder", "owner": claim})
    assert config_manager.get_server("git").owner.id == own_identity()
    assert config_manager.get_agent("coder").owner.id == own_identity()


@pytest.mark.asyncio
async def test_a_spawner_that_cannot_start_leaves_no_channel_open(config_manager, monkeypatch):
    import uvicorn
    from steerholm import admin
    gateway = make_gateway(config_manager)

    async def broken():
        raise RuntimeError("The daemon's own spawner did not start.")
    monkeypatch.setattr(gateway.daemon, "open_spawner", broken)
    monkeypatch.setattr(uvicorn, "Server", lambda config: MagicMock())
    monkeypatch.setattr(uvicorn, "Config", lambda *a, **k: MagicMock())
    with pytest.raises(RuntimeError, match="spawner did not start"):
        await gateway.serve("127.0.0.1", 0)
    with pytest.raises(admin.DaemonNotRunning):              # the channel closed with it
        admin.request("ping")
