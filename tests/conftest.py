import asyncio
import atexit
import os
import pytest
import tempfile
from collections import OrderedDict

# Never let the CLI's "update available" check hit the network during tests.
os.environ.setdefault("STEERHOLM_NO_UPDATE_CHECK", "1")

# Keep the suite off the developer's real credential store. Agent access keys
# are hashed into the system keyring, so without this every test that creates an
# agent needs a working desktop keyring — which a headless or SSH-only box does
# not have, and which fails in ways that look like test failures.
#
# An in-memory backend rather than a file one: it needs no dependency, no temp
# directory, and no XDG_DATA_HOME/LOCALAPPDATA juggling (keyring resolves those
# differently per platform, so a file backend is only isolated on some of them).
# CI selects a backend explicitly via PYTHON_KEYRING_BACKEND; leave that alone.
if not os.environ.get("PYTHON_KEYRING_BACKEND"):
    import keyring
    from keyring.backend import KeyringBackend

    class _InMemoryKeyring(KeyringBackend):
        """Test-only keyring. Never touches disk or the session keyring."""

        priority = 1
        _store: dict = {}

        def get_password(self, service, username):
            return self._store.get((service, username))

        def set_password(self, service, username, password):
            self._store[(service, username)] = password

        def delete_password(self, service, username):
            try:
                del self._store[(service, username)]
            except KeyError:
                raise keyring.errors.PasswordDeleteError(username)

    keyring.set_keyring(_InMemoryKeyring())

# Point the whole suite at a throwaway config dir BEFORE steerholm.config is
# imported, because CONFIG_DIR is resolved at import time. The per-test fixtures
# monkeypatch those module constants, but anything touching the config outside a
# fixture — a bare `import steerholm.main`, a CLI test without the `cli` fixture
# — would otherwise read and write the developer's real ~/.steerholm. This is
# the floor; the fixtures are the detail.
_SUITE_CONFIG_DIR = tempfile.TemporaryDirectory(prefix="steerholm-tests-")
os.environ["STEERHOLM_CONFIG_DIR"] = _SUITE_CONFIG_DIR.name
atexit.register(_SUITE_CONFIG_DIR.cleanup)

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

try:
    import allure
except ImportError:  # allure-pytest not installed
    allure = None


@pytest.fixture(autouse=True)
def _allure_grouping(request):
    """Group Allure results by OS (parentSuite) then test layer (suite) so the
    report reads OS -> Unit/Integration/E2E. parentSuite comes from ALLURE_OS
    (set per matrix leg in CI); suite is derived from the test's directory."""
    if allure is None:
        return
    os_label = os.environ.get("ALLURE_OS")
    if os_label:
        allure.dynamic.parent_suite(os_label)
    path = str(request.node.fspath).replace("\\", "/")
    for marker, suite in (("/unit/", "Unit"), ("/integration/", "Integration"), ("/e2e/", "E2E")):
        if marker in path:
            allure.dynamic.suite(suite)
            break


@pytest.fixture(autouse=True)
def _private_admin_channel(monkeypatch):
    """Every test gets its own admin socket path / pipe name, so a daemon a test
    starts never meets a real one on the machine. The socket lives in a short
    directory: macOS caps a Unix socket path at 104 bytes, which pytest's
    tmp_path can exceed."""
    import shutil
    import uuid
    from pathlib import Path
    from steerholm import admin

    if os.name == "nt":
        monkeypatch.setattr(admin, "PIPE_NAME", rf"\\.\pipe\steerholm-test-{uuid.uuid4().hex}")
        yield
        return
    directory = Path(tempfile.mkdtemp(prefix="holm", dir="/tmp"))
    monkeypatch.setattr(admin, "socket_path", lambda: directory / "admin.sock")
    # Never the machine's system install, if it has one.
    monkeypatch.setattr(admin._config, "system_runtime", lambda: directory / "no-system-install")
    yield
    shutil.rmtree(directory, ignore_errors=True)

@pytest.fixture
def system_install(monkeypatch):
    """The CLI as on a machine with the system install: the suite's
    STEERHOLM_CONFIG_DIR unset, which would make it a daemon of its own's. The
    state folder was read from it at import, so it stays the suite's."""
    monkeypatch.delenv("STEERHOLM_CONFIG_DIR", raising=False)


@pytest.fixture(autouse=True)
def _private_update_cache(monkeypatch, tmp_path):
    """The update check's cache in a folder of the test's own, never the real
    user's: a stale "newer release" left there shows up in other tests."""
    import steerholm.main as main
    monkeypatch.setattr(main, "_update_cache_path", lambda: tmp_path / "update-check.json")


from mcp.server import Server as MCPServer
from mcp.server.lowlevel.server import request_ctx
from mcp.shared.context import RequestContext
from mcp.types import Tool, ListToolsResult, CallToolResult, TextContent, ListToolsRequest, CallToolRequest, CallToolRequestParams

from steerholm.events import EventLog
from steerholm.gateway import SteerholmGateway
from steerholm.models import Server
from steerholm.process_manager import SteerholmDaemon, ServerProcess


class HTTPDownstreamFixture:
    def __init__(self, server_name: str, tool_names: list[str], result_prefix: str = "http"):
        self.server_name = server_name
        self.tool_names = tool_names
        self.result_prefix = result_prefix
        self.calls: list[tuple[str, dict]] = []
        self.session = MagicMock()

    async def list_tools(self):
        return ListToolsResult(
            tools=[
                Tool(
                    name=name,
                    description=f"Mock {name}",
                    inputSchema={"type": "object", "properties": {}},
                )
                for name in self.tool_names
            ]
        )

    async def call_tool(self, name: str, arguments: dict):
        payload = arguments or {}
        self.calls.append((name, payload))
        return CallToolResult(
            content=[TextContent(type="text", text=f"{self.result_prefix}:{payload.get('message', '')}")]
        )


@pytest.fixture
def make_http_process():
    def factory(server_name: str, tool_names: list[str], result_prefix: str = "http"):
        proc = MagicMock(spec=ServerProcess)
        proc.server_config = Server(name=server_name, url="http://localhost:3001/mcp")
        fixture = HTTPDownstreamFixture(server_name, tool_names, result_prefix)
        proc.session = fixture.session
        proc.list_tools = AsyncMock(side_effect=fixture.list_tools)
        proc.call_tool = AsyncMock(side_effect=fixture.call_tool)
        proc.stop = AsyncMock()
        proc.http_fixture = fixture
        return proc

    return factory


@pytest.fixture
def http_gateway(config_manager):
    return make_gateway(config_manager)


@pytest.fixture
def attach_process(http_gateway):
    def factory(server_name: str, process: ServerProcess):
        http_gateway.daemon.shared_processes[server_name] = process
        return process

    return factory


@pytest.fixture
def http_agent(config_manager):
    config_manager.add_agent("agent")
    return "agent"


@pytest.fixture
def grant_http_permission(config_manager, http_agent):
    def factory(server_name: str, tool: str, *, arg_policies: list[str] | None = None):
        config_manager.grant_permission(
            http_agent,
            server_name,
            tool=tool,
            arg_policies=arg_policies,
        )

    return factory


@pytest.fixture
def setup_http_downstream(config_manager, http_gateway, make_http_process, attach_process, grant_http_permission):
    def factory(
        *,
        server_name: str = "downstream-http",
        tool_names: list[str] | None = None,
        allowed_tools: list[str] | None = None,
        arg_policy_by_tool: dict[str, list[str]] | None = None,
        result_prefix: str = "http",
    ):
        tool_names = tool_names or ["echo_http", "secret_http"]
        allowed_tools = allowed_tools or [tool_names[0]]
        arg_policy_by_tool = arg_policy_by_tool or {}

        config_manager.add_server(server_name, url="http://localhost:3001/mcp")
        process = make_http_process(server_name, tool_names, result_prefix)
        attach_process(server_name, process)

        for tool in allowed_tools:
            grant_http_permission(
                server_name,
                tool,
                arg_policies=arg_policy_by_tool.get(tool),
            )

        return http_gateway, process.http_fixture

    return factory


@pytest.fixture
def http_get_tools(http_gateway, http_agent):
    async def factory():
        return await get_tools(http_gateway.session_server, http_agent)

    return factory


@pytest.fixture
def http_call_tool(http_gateway, http_agent):
    async def factory(name: str, arguments: dict | None = None):
        return await call_tool(http_gateway.session_server, name, arguments, http_agent)

    return factory


@pytest.fixture
def tmp_config_dir(tmp_path):
    config_dir = tmp_path / ".steerholm"
    config_dir.mkdir()
    (config_dir / "policies").mkdir()
    return config_dir


@pytest.fixture
def config_manager(tmp_config_dir, monkeypatch):
    import steerholm.config as config_mod

    monkeypatch.setattr(config_mod, "CONFIG_DIR", tmp_config_dir)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", tmp_config_dir / "config.json")
    monkeypatch.setattr(config_mod, "POLICIES_DIR", tmp_config_dir / "policies")
    monkeypatch.setattr(config_mod, "DEFAULT_HOST", "127.0.0.1")
    monkeypatch.setattr(config_mod, "DEFAULT_PORT", 0)

    from steerholm.config import ConfigManager

    return ConfigManager()


@pytest.fixture
def sample_server(config_manager):
    return config_manager.add_server("test-server", command="echo")


@pytest.fixture
def sample_http_server(config_manager):
    return config_manager.add_server("test-http-server", url="http://localhost:3001/mcp")


def make_gateway(config_manager) -> SteerholmGateway:
    """Create a gateway with mocked internals pointing at the test config."""
    gateway = SteerholmGateway.__new__(SteerholmGateway)
    gateway.config_manager = config_manager
    gateway.daemon = SteerholmDaemon()
    gateway.session_server = MCPServer("steerholm")
    gateway.event_log = EventLog()
    gateway._auth_cache = OrderedDict()
    gateway._auth_cache_max = 4096
    gateway._warned_no_hash = set()
    gateway._reconcile_lock = asyncio.Lock()
    gateway._background = set()
    gateway._log_followers = set()
    gateway._register_handlers()
    return gateway


def _set_request_agent(agent_name: str):
    request = SimpleNamespace(
        state=SimpleNamespace(steerholm_agent=agent_name)
    )
    return request_ctx.set(
        RequestContext(
            request_id="test",
            meta=None,
            session=MagicMock(),
            lifespan_context=None,
            request=request,
        )
    )


async def get_tools(session_server, agent_name: str = "agent") -> list:
    """Call list_tools on a session server and return the tool list."""
    token = _set_request_agent(agent_name)
    try:
        result = await session_server.request_handlers[ListToolsRequest](MagicMock())
        return result.root.tools
    finally:
        request_ctx.reset(token)


async def call_tool(session_server, name: str, arguments: dict = None, agent_name: str = "agent"):
    """Call a tool on a session server and return the raw handler result."""
    token = _set_request_agent(agent_name)
    try:
        handler = session_server.request_handlers[CallToolRequest]
        request = MagicMock()
        request.params = CallToolRequestParams(name=name, arguments=arguments or {})
        return await handler(request)
    finally:
        request_ctx.reset(token)


def make_mock_process(server_name: str, tool_names: list[str]) -> ServerProcess:
    """Create a mock ServerProcess with fake tools. Shared across integration tests."""
    proc = MagicMock(spec=ServerProcess)
    proc.server_config = Server(name=server_name, command="echo")
    proc.session = MagicMock()

    mock_tools = [
        Tool(
            name=name,
            description=f"Mock {name}",
            inputSchema={"type": "object", "properties": {}},
        )
        for name in tool_names
    ]

    proc.tools = mock_tools          # what a started server cached
    proc.list_tools = AsyncMock(return_value=ListToolsResult(tools=mock_tools))
    proc.call_tool = AsyncMock(
        return_value=CallToolResult(
            content=[TextContent(type="text", text=f"result from {server_name}")]
        )
    )
    proc.stop = AsyncMock()

    return proc


def in_process_admin(gateway: SteerholmGateway):
    """`admin.request` answered by `gateway` in this process: the daemon's real
    handlers and request handling, without a socket or pipe in between."""
    from steerholm import admin

    server = admin.AdminServer(gateway.admin_handlers())

    def request(op, **args):
        line = admin.encode_request(op, args)
        return admin.parse_answer(asyncio.run(server.answer(admin.own_identity(), line)))

    return request

