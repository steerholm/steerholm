import asyncio
import errno
import hashlib
import logging
import os
import socket
import sys
import time
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import List, Optional

import bcrypt
import mcp.types as types
from mcp.server import Server
from mcp.server.streamable_http import MCP_SESSION_ID_HEADER
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Tool
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import __version__
from .admin import (
    AdminServer, ChannelInUse, account_name, is_system_account, refuse_if_taken, served_channel,
)
from .config import ConfigManager, UnusableStateError
from .errors import AUTHORIZATION_DENIED_CODE, authorization_denied, server_unavailable
from .events import DecisionEvent, EventLog, now_iso, read_events, summarize_args
from .models import AgentPolicy, Owner
from .permissions import PermissionEngine, glob_matches
from .process_manager import SteerholmDaemon
from .spawner import owner_refusal

logger = logging.getLogger("steerholm")


def _reason_from_exc(exc: Exception) -> str:
    """Pull a human-readable reason out of an McpError (or any exception)."""
    err = getattr(exc, "error", None)
    return getattr(err, "message", None) or str(exc)


def _is_authorization_denied(exc: Exception) -> bool:
    """True if the exception is a policy denial (vs a server-down/unexpected error)."""
    err = getattr(exc, "error", None)
    return getattr(err, "code", None) == AUTHORIZATION_DENIED_CODE


class SteerholmAuthenticatedStreamableHTTPApp:
    def __init__(self, gateway: "SteerholmGateway", manager: StreamableHTTPSessionManager):
        self.gateway = gateway
        self.manager = manager
        # Bounded: clients that disconnect without a DELETE never remove their
        # entry, so cap it (LRU) to avoid unbounded growth over the daemon's life.
        self._session_agents: "OrderedDict[str, str]" = OrderedDict()
        self._max_sessions = 4096

    async def __call__(self, scope, receive, send):
        headers = {
            key.decode("latin1").lower(): value.decode("latin1")
            for key, value in scope.get("headers", [])
        }
        agent_name = self.gateway._authenticate_authorization_header(
            headers.get("authorization")
        )
        if not agent_name:
            await self._send_auth_error(scope, receive, send)
            return

        request_session_id = headers.get(MCP_SESSION_ID_HEADER)
        if request_session_id:
            bound_agent = self._session_agents.get(request_session_id)
            if bound_agent and bound_agent != agent_name:
                await self._send_auth_error(scope, receive, send)
                return

        response_session_id = None

        async def send_with_session_binding(message):
            nonlocal response_session_id
            if message["type"] == "http.response.start":
                response_headers = {
                    key.decode("latin1").lower(): value.decode("latin1")
                    for key, value in message.get("headers", [])
                }
                response_session_id = response_headers.get(MCP_SESSION_ID_HEADER)
            await send(message)

        scope.setdefault("state", {})["steerholm_agent"] = agent_name
        await self.manager.handle_request(scope, receive, send_with_session_binding)

        if response_session_id:
            self._session_agents[response_session_id] = agent_name
            self._session_agents.move_to_end(response_session_id)
            while len(self._session_agents) > self._max_sessions:
                self._session_agents.popitem(last=False)
        if scope.get("method") == "DELETE" and request_session_id:
            self._session_agents.pop(request_session_id, None)

    async def _send_auth_error(self, scope, receive, send) -> None:
        response = JSONResponse(
            {"error": "Unauthorized"},
            status_code=HTTPStatus.UNAUTHORIZED,
            headers={"WWW-Authenticate": "Bearer"},
        )
        await response(scope, receive, send)


LOG_STATUSES = ("allowed", "denied", "error")
# How many decisions a `holm log --follow` may fall behind before its stream
# ends, and how often an idle stream says it is still there.
_FOLLOW_BACKLOG = 1000
_KEEP_ALIVE = 1.0


def _owner(identity: str) -> Owner:
    return Owner(id=identity, name=account_name(identity))


def _event_filter(args: dict):
    """The match for `holm log`'s filters: --agent and --server take a name or
    an id; --status is the recorded decision."""
    agent, server, status = args.get("agent"), args.get("server"), args.get("status")
    if status is not None and status not in LOG_STATUSES:
        raise ValueError(f"--status must be one of {', '.join(LOG_STATUSES)}.")

    def matches(e: dict) -> bool:
        return ((agent is None or agent in (e.get("agent"), e.get("agent_id")))
                and (server is None or server in (e.get("server"), e.get("server_id")))
                and (status is None or e.get("decision") == status))
    return matches


def upgrade_state() -> None:
    """Bring the stored data up to this build's schema, before anything reads it.

    The daemon does this, not the installer, so every way a new version
    arrives — the installer, `holm update`, a package manager — upgrades the
    data the same way: when the new daemon first starts. A failure leaves the
    data as it was, and the daemon gives the reason to every command.
    """
    from . import migrations
    from .config import CONFIG_DIR, SchemaError

    try:
        applied = migrations.run(CONFIG_DIR)
    except migrations.MigrationError as e:
        raise SchemaError(f"Could not upgrade the stored data in {CONFIG_DIR}: {e}") from e
    if applied:
        logger.info(f"Upgraded {CONFIG_DIR} to schema v{migrations.CURRENT_VERSION} "
                    f"({applied} step{'s' if applied != 1 else ''}).")
        kept = migrations.backup_path(CONFIG_DIR)
        if kept.exists():
            logger.info(f"The data as it was before is at {kept}, to compare if anything "
                        "looks wrong. It holds a copy of your config, secrets included, "
                        "and the next upgrade replaces it.")


async def run_daemon(host: str, port: int) -> None:
    """Upgrade the stored data, then serve. What `holm serve` and holmd run."""
    # Before touching the data: another daemon may be serving it — perhaps an
    # older version, which would then read data it does not understand. serve()
    # checks again when it takes the port and the channel.
    _refuse_if_port_taken(host, port)
    try:
        refuse_if_taken()
    except ChannelInUse as e:
        logger.error(str(e))
        raise SystemExit(1)
    try:
        upgrade_state()
        await SteerholmGateway().serve(host, port)
    except UnusableStateError as e:
        await _serve_unusable_state(str(e))


async def _serve_unusable_state(reason: str) -> None:
    """Stored data this daemon cannot use (from a newer version, or a
    config.json it cannot load): serve nothing but the reason, to every `holm`
    command, until stopped. Exiting instead would leave a person to find the
    reason in a service log, and every service manager restarts a daemon that
    exits — into the same refusal, in a loop."""
    logger.error("%s", reason)
    channel = AdminServer({}, refusal=reason)
    await channel.start()
    try:
        await asyncio.Event().wait()
    finally:
        await channel.close()


def _refuse_if_port_taken(host: str, port: int) -> None:
    """Exit if something already holds host:port: a listener. Connections
    still closing on it (TIME_WAIT, from a daemon that has ended) hold it on
    macOS only until the system releases them, which is waited for."""
    deadline = None
    said = False
    while True:
        try:
            _bind(host, port)
            return
        except OSError as e:
            if e.errno not in (errno.EADDRINUSE, 10048):    # 10048: Windows' own
                raise
        if deadline is None:
            deadline = time.monotonic() + _time_wait()
        if _listened_on(host, port) or time.monotonic() >= deadline:
            logger.error(f"Port {port} is already in use. Is another Steerholm instance running?")
            logger.error("Check with: holm status")
            logger.error("Or use a different port: holm serve --port <port>")
            raise SystemExit(1)
        if not said:
            logger.info(f"Port {port} is held by connections the system is still closing; "
                        "waiting for it.")
            said = True
        time.sleep(0.2)


def _bind(host: str, port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        # SO_REUSEADDR lets the daemon rebind over a predecessor's TIME_WAIT
        # sockets on Linux. Not on macOS, where that takes SO_REUSEPORT on the
        # closing socket too: there they are waited for. Unix only: on Windows
        # SO_REUSEADDR has port-hijack semantics (uvicorn's own bind sets it
        # the same way).
        if os.name != "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))


def _listened_on(host: str, port: int) -> bool:
    """Whether a process listens there: it accepts, or is too busy to refuse.
    Windows refuses a port nothing listens on only after retrying for ~2s."""
    target = "127.0.0.1" if host in ("", "0.0.0.0") else host
    try:
        with socket.create_connection((target, port), timeout=5):
            return True
    except ConnectionRefusedError:
        return False
    except OSError:
        return True


def _time_wait() -> float:
    """How long closed connections may hold the port. Only on macOS, where
    binding over them takes SO_REUSEPORT: past twice the maximum segment
    lifetime (net.inet.tcp.msl, in ms), and past the 60s a connection the peer
    has not closed yet (FIN_WAIT_2) is kept, with a margin for the timers that
    expire them. Elsewhere the bind goes through them: none."""
    if sys.platform != "darwin":
        return 0.0
    import subprocess
    from .childenv import child_env
    twice_msl = 0.0
    try:
        twice_msl = 2 * int(subprocess.run(["/usr/sbin/sysctl", "-n", "net.inet.tcp.msl"],
                                           capture_output=True, text=True,
                                           env=child_env()).stdout) / 1000
    except (ValueError, OSError):
        pass
    return max(twice_msl, 60.0) + 5


class SteerholmGateway:
    def __init__(self):
        self.config_manager = ConfigManager()
        self.daemon = SteerholmDaemon()
        self.session_server = Server("steerholm")
        # Audit stream: every tool call the gateway evaluates records a decision.
        self.event_log = EventLog(**self.config_manager.audit_kwargs())
        # token sha256 -> (agent, stored key hash). Lets repeat requests skip the
        # per-request O(agents) bcrypt; invalidated when the stored hash changes.
        self._auth_cache: "OrderedDict[str, tuple[str, str]]" = OrderedDict()
        self._auth_cache_max = 4096
        # Agents already reported as having no key hash. The check sits in the
        # authentication path, so warning on every attempt would put a line in
        # the log per tool call — and once per hashless agent, not once per
        # attempt, is what an operator needs.
        self._warned_no_hash = set()
        # Serializes lifecycle reconciliation (startup, server changes, supervisor).
        self._reconcile_lock = asyncio.Lock()
        # Reconciles running behind the open port; kept so they are not garbage
        # collected mid-run, and so shutdown can cancel them.
        self._background: set = set()
        # One queue per `holm log --follow`; every recorded decision is put on each.
        self._log_followers: set = set()
        self._register_handlers()

    def _register_handlers(self) -> None:
        @self.session_server.list_tools()
        async def list_tools() -> List[Tool]:
            return await self._list_allowed_tools(self._current_agent_name())

        @self.session_server.call_tool(validate_input=False)
        async def call_tool(name: str, arguments: dict) -> types.CallToolResult:
            return await self._call_tool_for_agent(
                self._current_agent_name(), name, arguments
            )

    def _current_agent_name(self) -> str:
        try:
            request = self.session_server.request_context.request
            agent_name = request.state.steerholm_agent if request else None
        except (AttributeError, LookupError):
            agent_name = None
        if not agent_name:
            raise authorization_denied("Missing authenticated agent.")
        return agent_name

    def _resolve_agent_from_token(self, token: str) -> Optional[str]:
        token_hash = hashlib.sha256(token.encode()).hexdigest()

        cached = self._auth_cache.get(token_hash)
        if cached is not None:
            name, cached_key = cached
            agent = self.config_manager.config.agents.get(name)
            current_key = agent.key_hash if agent else None
            # Trust the cache only while the agent is still in config AND its
            # stored hash is unchanged, so a removed or rotated key invalidates the
            # cached token at once (config membership is the authoritative source,
            # matching the miss-loop below).
            if (
                current_key is not None
                and current_key == cached_key
                and name in self.config_manager.config.agents
            ):
                self._auth_cache.move_to_end(token_hash)
                return name
            self._auth_cache.pop(token_hash, None)

        for name, agent in self.config_manager.config.agents.items():
            hashed_key = agent.key_hash
            if not hashed_key:
                # Its hash never made it out of the OS keyring. It cannot
                # authenticate until the key is reissued, and this is the only
                # place that becomes visible — but say it once, not per attempt.
                if name not in self._warned_no_hash:
                    self._warned_no_hash.add(name)
                    logger.warning(
                        "Agent %r has no stored key hash; run `holm rotate agent %s`",
                        name, name)
                continue
            self._warned_no_hash.discard(name)   # reported again if it goes missing
            if bcrypt.checkpw(token.encode(), hashed_key.encode()):
                self._auth_cache[token_hash] = (name, hashed_key)
                self._auth_cache.move_to_end(token_hash)
                while len(self._auth_cache) > self._auth_cache_max:
                    self._auth_cache.popitem(last=False)
                return name
        return None

    def _extract_bearer_token(self, authorization: Optional[str]) -> Optional[str]:
        if not authorization:
            return None
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return None
        return token.strip()

    def _authenticate_authorization_header(self, authorization: Optional[str]) -> Optional[str]:
        token = self._extract_bearer_token(authorization)
        if not token:
            return None
        return self._resolve_agent_from_token(token)

    def _load_agent_policy(self, agent_name: str) -> AgentPolicy:
        policy = self.config_manager.load_policy(agent_name)
        if not policy:
            agent = self.config_manager.get_agent(agent_name)
            # Grants key on the id, so an agent without one cannot hold any.
            # Synthesising a policy from the name would put a reusable name in a
            # field the rest of the system reads as an immutable principal.
            if not agent or not agent.id:
                raise authorization_denied(
                    f"Agent '{agent_name}' has no usable identity; it cannot be "
                    "granted access. Re-add the agent."
                )
            return AgentPolicy(agent_id=agent.id, permissions={})
        return policy

    def _iter_accessible_processes(self, policy: AgentPolicy):
        """Yield (server id, name, process) for each granted, running server."""
        names = {s.id: s.name for s in self.config_manager.list_servers() if s.id}
        for server_id in policy.permissions:
            server_name = names.get(server_id)
            if server_name is None:
                continue  # the granted server no longer exists
            process = self.daemon.get_shared_process(server_name)
            if process and process.session:
                yield server_id, server_name, process

    async def _list_allowed_tools(self, agent_name: str) -> List[Tool]:
        policy = self._load_agent_policy(agent_name)
        all_tools = []

        for server_id, server_name, process in self._iter_accessible_processes(policy):
            try:
                server_tools = await process.list_tools()
                for tool in server_tools.tools:
                    for perm in policy.permissions.get(server_id, []):
                        if glob_matches(perm.name, tool.name):
                            all_tools.append(tool)
                            break
            except Exception as e:
                logger.error(f"Error listing tools from {server_name}: {e}")

        return all_tools

    async def _resolve_tool_server(self, policy: AgentPolicy, tool_name: str):
        """(the granted server that has `tool_name`, granted servers that did not
        answer and have a grant for the tool).

        The second matters when the first is None: a server that is down — its
        process gone, or not running at all — may be the one with the tool, so
        "not found" would report an outage as a policy denial.

        A server whose grants match the tool is the one, as in the tool list.
        One that has the tool but no grant for it is returned only when no
        other could be, so the call is denied as not allowed there. A server
        that did not answer counts only with a grant for the tool: without one
        it could not have allowed the call.
        """
        names = {s.id: s.name for s in self.config_manager.list_servers() if s.id}
        down_with_grant = []   # servers that did not answer and have a grant for the tool
        ungranted_tool = None
        for server_id, grants in policy.permissions.items():
            server_name = names.get(server_id)
            if server_name is None:
                continue  # the granted server no longer exists
            granted = any(glob_matches(perm.name, tool_name) for perm in grants)
            process = self.daemon.get_shared_process(server_name)
            if not (process and process.session):
                if granted:
                    down_with_grant.append(server_name)
                continue
            try:
                server_tools = await process.list_tools()
            except Exception as e:
                logger.error(f"Error listing tools from {server_name}: {e}")
                if granted:
                    down_with_grant.append(server_name)
                continue
            if any(tool.name == tool_name for tool in server_tools.tools):
                if granted:
                    return server_name, []
                ungranted_tool = ungranted_tool or server_name
        if down_with_grant:
            return None, down_with_grant
        if ungranted_tool:
            return ungranted_tool, []
        return None, []   # no server that did not answer could have allowed it

    def _ungranted_server_with_tool(self, policy: AgentPolicy, tool_name: str) -> Optional[str]:
        """A running server the agent is not granted that offers `tool_name`, from
        the tools it listed when it started — none of it is shown to the agent, so
        no server is asked. The granted ones were already searched."""
        granted = {s.name for s in self.config_manager.list_servers()
                   if s.id in policy.permissions}
        for server_name, process in self.daemon.shared_processes.items():
            if server_name in granted:
                continue
            if any(tool.name == tool_name for tool in process.tools):
                return server_name
        return None

    async def _call_tool_for_agent(
        self, agent_name: str, name: str, arguments: dict
    ) -> types.CallToolResult:
        started = time.monotonic()
        server_name: Optional[str] = None
        decision = "error"  # until adjudicated: a server-down / unexpected failure
        result_status = "error"
        reason: Optional[str] = None
        cancelled = False
        try:
            policy = self._load_agent_policy(agent_name)
            engine = PermissionEngine(policy)
            server_name, unreachable = await self._resolve_tool_server(policy, name)

            if not server_name and unreachable:
                # Logged as an error against that server, not as a denial.
                server_name = ", ".join(unreachable)
                reason = (f"No server that answered has tool '{name}' with a grant "
                          f"for it; {server_name} did not answer.")
                raise server_unavailable(server_name)
            if not server_name:
                # The agent is told only that it has no such tool: naming a server
                # it was not granted would describe what it may not see. The audit
                # log, which the user reads, says which server has it.
                ungranted = self._ungranted_server_with_tool(policy, name)
                reason = (f"Tool '{name}' is on server '{ungranted}', which is not "
                          "granted to this agent." if ungranted
                          else f"Tool '{name}' not found on any added server.")
                raise authorization_denied(
                    f"Tool '{name}' not found on any server this agent can use.")

            process = self.daemon.get_shared_process(server_name)
            if not process or not process.session:
                reason = f"Server '{server_name}' is not running."
                raise server_unavailable(server_name)

            granted = self.config_manager.get_server(server_name)
            engine.check_permission(granted.id if granted else None, name, arguments,
                                    server_name=server_name)
            decision = "allowed"

            logger.info(f"Routing tool '{name}' to server '{server_name}'")
            try:
                result = await process.call_tool(name, arguments)
                result_status = "ok"
                return result
            except Exception as e:
                # Allowed, then the server failed: an error, not an allowed call.
                decision = "error"
                if hasattr(e, "error"):
                    raise
                logger.error(f"Error calling tool '{name}' on '{server_name}': {e}")
                reason = f"Server '{server_name}' failed during the call: {e}"
                raise server_unavailable(server_name)
        except asyncio.CancelledError:
            # A disconnected / timed-out call was never adjudicated — don't record
            # a phantom decision for it.
            cancelled = True
            raise
        except Exception as e:
            if reason is None:
                reason = _reason_from_exc(e)
            # An authorization failure is a policy "denied"; anything else that
            # wasn't already allowed stays "error" (server down / unexpected).
            if decision != "allowed" and _is_authorization_denied(e):
                decision = "denied"
            raise
        finally:
            # Guard (not `return`) so we never swallow the in-flight exception —
            # a `return` in a finally suppresses a propagating raise, including the
            # CancelledError re-raised above.
            if not cancelled:
                agent = self.config_manager.get_agent(agent_name)
                server_cfg = (self.config_manager.get_server(server_name)
                              if server_name else None)
                self._record(DecisionEvent(
                    ts=now_iso(),
                    agent=agent_name,
                    agent_id=agent.id if agent else None,
                    tool=name,
                    server=server_name,
                    server_id=server_cfg.id if server_cfg else None,
                    decision=decision,
                    reason=reason,
                    result=result_status,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    args_summary=summarize_args(arguments),
                ))

    def _record(self, event: DecisionEvent) -> None:
        """Record a decision, and hand it to everyone following the log."""
        self.event_log.record(event)
        if not self._log_followers:
            return
        payload = event.model_dump(mode="json")
        for queue in list(self._log_followers):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                # This far behind, the follower is not reading. End its stream
                # rather than hold decisions for it without limit.
                self._log_followers.discard(queue)
                queue.lagged = True

    async def reconcile_servers(self) -> dict:
        """The daemon's single lifecycle primitive: make the running shared servers
        match the config — start newly added servers, stop removed ones,
        and restart servers whose spec changed or whose session died. Idempotent;
        driven at startup, by server changes over the admin channel, and periodically.
        """
        async with self._reconcile_lock:
            # Reconcile is the daemon's "apply the config" primitive, so pick up
            # changed audit retention here too — no restart needed after `set config`.
            self.event_log.configure(**self.config_manager.audit_kwargs())
            desired = {s.name: s for s in self.config_manager.list_servers()}
            plan = self._reconcile_plan()
            started, stopped, failed = [], [], []

            async def _stop(name: str) -> bool:
                try:
                    await self.daemon.stop_shared_server(name)
                    return True
                except Exception as e:
                    logger.error(f"Failed to stop server '{name}': {e}")
                    return False

            for name in plan["stopping"]:
                if await _stop(name):
                    stopped.append(name)
                else:
                    failed.append(name)

            for name in plan["starting"]:
                server = desired[name]
                if self.daemon.get_shared_process(name) is not None:
                    await _stop(name)  # changed or dead -> restart
                    self.daemon.mark_starting(name)   # stopping cleared it
                try:
                    await self.daemon.start_shared_server(server)
                    started.append(name)
                except Exception as e:
                    logger.error(f"Failed to start server '{name}': {e}")
                    failed.append(name)

            return {
                "started": started,
                "stopped": stopped,
                "failed": failed,
                "running": sorted(self.daemon.shared_processes.keys()),
            }

    def _reconcile_plan(self) -> dict:
        """What a reconcile would do now — the one place that decides it.

        `stopping`: running servers no longer in the config. `starting`: servers
        in the config not running with their current spec (new, changed, or
        whose session died), which a reconcile starts or restarts.
        """
        desired = {s.name: s for s in self.config_manager.list_servers()}

        def current(name, server):
            proc = self.daemon.get_shared_process(name)
            return proc is not None and proc.session is not None and proc.server_config == server

        return {
            "starting": [n for n, s in desired.items() if not current(n, s)],
            "stopping": [n for n in self.daemon.shared_processes if n not in desired],
        }

    def _reconcile_in_background(self) -> None:
        # The reconcile starts servers one at a time; until it reaches one, status
        # would read "stopped" for a server that is about to start.
        for name in self._reconcile_plan()["starting"]:
            self.daemon.mark_starting(name)
        task = asyncio.create_task(self._reconcile_logged())
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _reconcile_logged(self):
        """A reconcile nobody waits for: failures are logged, not raised."""
        try:
            await self.reconcile_servers()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            # The periodic reconcile tries again.
            logger.error(f"Applying the server configuration failed: {e}")

    async def start_shared_processes(self):
        # Backward-compatible name for the reconcile primitive.
        await self.reconcile_servers()

    def server_status(self) -> dict:
        """Live per-server status for the CLI: state, uptime, error,
        and the cached tool list. Reads in-memory daemon state — no network calls."""
        now = time.monotonic()
        result = {}
        for server in self.config_manager.list_servers():
            proc = self.daemon.get_shared_process(server.name)
            health = self.daemon.get_server_health(server.name)
            if proc is not None and proc.session is not None:
                result[server.name] = {
                    "state": "running",
                    "uptime_seconds": round(now - proc.started_at, 1) if proc.started_at else None,
                    "error": None,
                    "tools": [
                        {"name": t.name, "description": t.description} for t in proc.tools
                    ],
                }
            elif health is not None and health.state == "starting":
                result[server.name] = {
                    "state": "starting",
                    "uptime_seconds": None,
                    "error": None,
                    "tools": [],
                }
            elif health is not None and health.state == "failed":
                result[server.name] = {
                    "state": "failed",
                    "uptime_seconds": None,
                    "error": health.error,
                    "tools": [],
                }
            else:
                result[server.name] = {
                    "state": "stopped",
                    "uptime_seconds": None,
                    "error": None,
                    "tools": [],
                }
        return result

    def admin_handlers(self) -> dict:
        """The requests the admin channel serves, by op name."""
        return {
            "ping": self._admin_ping,
            "list_servers": self._admin_list_servers,
            "show_server": self._admin_show_server,
            "list_agents": self._admin_list_agents,
            "show_agent": self._admin_show_agent,
            "log_config": self._admin_log_config,
            "add_server": self._admin_add_server,
            "modify_server": self._admin_modify_server,
            "remove_server": self._admin_remove_server,
            "add_agent": self._admin_add_agent,
            "rotate_agent": self._admin_rotate_agent,
            "remove_agent": self._admin_remove_agent,
            "grant": self._admin_grant,
            "revoke": self._admin_revoke,
            "log": self._admin_log,
            "log_follow": self._admin_log_follow,
            "log_set": self._admin_log_set,
            "update_config": self._admin_update_config,
            "update_set": self._admin_update_set,
        }

    def _apply_server_changes(self) -> dict:
        """Answer a server change with what the daemon will do, and do it in the
        background: starting a server can take longer than the CLI waits (a
        first `npx` run downloads its package)."""
        plan = self._reconcile_plan()
        self._reconcile_in_background()
        return plan

    async def _admin_ping(self, caller: str, args: dict) -> str:
        """For `holm status`: the daemon is up and serving."""
        return "ok"

    async def _admin_add_server(self, caller: str, args: dict) -> dict:
        if is_system_account(caller):
            # A server runs as whoever adds it, and nothing runs as these.
            raise ValueError("The servers you add run as you, and Steerholm does not run "
                             "servers as root or a system account. Add it as the user it "
                             "should run as.")
        if args.get("command"):
            self._refuse_if_unrunnable(caller)
        self.config_manager.add_server(
            args.get("name"), command=args.get("command"), url=args.get("url"),
            env=args.get("env") or {}, owner=_owner(caller),
        )
        return self._apply_server_changes()

    def _refuse_if_unrunnable(self, owner: str) -> None:
        """A stdio server the daemon's spawner could never start as its owner
        is refused now, rather than added and then reported failed: the owner's
        account alone tells. A privileged spawner refuses kinds of account
        (system accounts, Entra ID); the daemon's own unprivileged one starts
        servers only as the daemon's account."""
        daemon = self.daemon
        if daemon.spawner is None:
            return                   # not serving yet
        if daemon.privileged:
            if refusal := owner_refusal(owner):
                raise ValueError(refusal)
        elif owner != daemon.account:
            name = account_name(daemon.account)
            raise ValueError(f"This Steerholm runs as {name}, so it can start servers only "
                             f"as {name}.")

    async def _admin_modify_server(self, caller: str, args: dict) -> dict:
        name = args.get("name")
        before = self.config_manager.get_server(name)
        if before is None:
            raise ValueError(f"Server '{name}' not found.")
        before = before.model_copy(deep=True)
        if args.get("command") and before.owner is not None:
            # It keeps its owner, who it would now be started as.
            self._refuse_if_unrunnable(before.owner.id)
        after = self.config_manager.modify_server(
            name, command=args.get("command"), url=args.get("url"),
            env=args.get("env") or {}, unset=list(args.get("unset") or []),
        )
        # Which variables were set or removed, by name: their values stay here.
        changed_env = sorted(
            set(before.env) ^ set(after.env)
            | {k for k in set(before.env) & set(after.env) if before.env[k] != after.env[k]}
        )
        return {
            "before": {"type": before.server_type.value, "command": before.command,
                       "url": before.url, "env_count": len(before.env)},
            "after": {"command": after.command, "url": after.url},
            "env": [{"key": k, "set": k in after.env} for k in changed_env],
            "grantees": self.config_manager.agents_with_grants(name),
            "plan": self._apply_server_changes(),
        }

    async def _admin_remove_server(self, caller: str, args: dict) -> dict:
        revoked, unreadable = self.config_manager.remove_server(args.get("name"))
        return {"revoked": revoked, "unreadable": unreadable,
                "plan": self._apply_server_changes()}

    async def _admin_list_servers(self, caller: str, args: dict) -> list:
        status = self.server_status()
        return [
            {
                "name": s.name, "id": s.id, "type": s.server_type.value,
                "command": s.command, "url": s.url, "status": status.get(s.name),
                "owner": s.owner.name if s.owner else None,
            }
            for s in self.config_manager.list_servers()
        ]

    async def _admin_show_server(self, caller: str, args: dict) -> dict:
        name = args.get("name")
        server = self.config_manager.get_server(name)
        if server is None:
            raise ValueError(f"Server '{name}' not found.")
        grantees = []
        for agent_name in self.config_manager.config.agents:
            policy = self.config_manager.load_policy(agent_name)
            if policy and server.id in policy.permissions:
                grantees.append({
                    "agent": agent_name,
                    "tools": [t.name for t in policy.permissions[server.id]],
                })
        return {
            "name": server.name, "id": server.id, "type": server.server_type.value,
            "command": server.command, "url": server.url,
            "owner": server.owner.name if server.owner else None,
            # Names only: the values are often secrets, and never leave the daemon.
            "env_keys": list(server.env or {}),
            "grantees": grantees,
            "status": self.server_status().get(server.name),
        }

    async def _admin_list_agents(self, caller: str, args: dict) -> list:
        return [
            {"name": name, "key_prefix": agent.key_prefix,
             "owner": agent.owner.name if agent.owner else None}
            for name, agent in self.config_manager.config.agents.items()
        ]

    async def _admin_show_agent(self, caller: str, args: dict) -> dict:
        name = args.get("name")
        agent = self.config_manager.get_agent(name)
        if agent is None:
            raise ValueError(f"Agent '{name}' not found.")
        policy = self.config_manager.load_policy(name)
        # Grants are stored by server id; report the name the user knows it by,
        # falling back to the id if the server is gone.
        names_by_id = {s.id: s.name for s in self.config_manager.list_servers() if s.id}
        access = [
            {
                "server": names_by_id.get(server_id, server_id),
                "tools": [
                    {
                        "name": tool.name,
                        "policies": [
                            {"arg": p.arg_name, "type": p.match_type, "pattern": p.pattern}
                            for p in tool.policies
                        ],
                    }
                    for tool in tools
                ],
            }
            for server_id, tools in (policy.permissions.items() if policy else [])
        ]
        return {"name": agent.name, "id": agent.id, "key_prefix": agent.key_prefix,
                "owner": agent.owner.name if agent.owner else None, "access": access}

    async def _admin_log_config(self, caller: str, args: dict) -> dict:
        from .config import CONFIG_DIR
        from .events import MAX_SEGMENT_BYTES, SEGMENT_PREFIX, SEGMENT_SUFFIX
        audit = self.config_manager.config.audit
        return {
            "files": str(CONFIG_DIR / f"{SEGMENT_PREFIX}*{SEGMENT_SUFFIX}"),
            "max_files": audit.max_files,
            "max_age_days": audit.max_age_days,
            "segment_bytes": MAX_SEGMENT_BYTES,
        }

    async def _admin_add_agent(self, caller: str, args: dict) -> dict:
        # The key exists only in this answer; the daemon keeps its hash.
        return {"key": self.config_manager.add_agent(args.get("name"), owner=_owner(caller))}

    async def _admin_rotate_agent(self, caller: str, args: dict) -> dict:
        return {"key": self.config_manager.rotate_agent_key(args.get("name"))}

    async def _admin_remove_agent(self, caller: str, args: dict) -> None:
        self.config_manager.remove_agent(args.get("name"))

    async def _admin_grant(self, caller: str, args: dict) -> None:
        self.config_manager.grant_permission(
            # Only an absent tool means every tool; an empty pattern matches none.
            args.get("agent"), args.get("server"), tool=args.get("tool", "*"),
            arg_policies=list(args.get("args") or []),
        )

    async def _admin_revoke(self, caller: str, args: dict) -> dict:
        removed = self.config_manager.revoke_permission(
            args.get("agent"), args.get("server"), tool=args.get("tool"))
        return {"removed": removed}

    async def _admin_log(self, caller: str, args: dict) -> dict:
        matches = _event_filter(args)
        # In a thread: the log can run to tens of megabytes, and agents' calls
        # must not wait on it.
        return await asyncio.to_thread(self._log_history, args, matches, None)

    async def _admin_log_follow(self, caller: str, args: dict):
        matches = _event_filter(args)
        queue = asyncio.Queue(maxsize=_FOLLOW_BACKLOG)
        # Subscribe and mark the log's end with nothing in between: a decision
        # is then either before the mark, in the history, or on the queue —
        # never both, never neither. The history is read only up to the mark.
        self._log_followers.add(queue)
        end = self.event_log.end()
        try:
            yield await asyncio.to_thread(self._log_history, args, matches, end)
            while not getattr(queue, "lagged", False) or not queue.empty():
                try:
                    event = await asyncio.wait_for(queue.get(), _KEEP_ALIVE)
                except TimeoutError:
                    yield None                       # keep-alive
                    continue
                if matches(event):
                    yield event
            raise ValueError("Stopped following: decisions came faster than they were read.")
        finally:
            self._log_followers.discard(queue)

    async def _admin_update_config(self, caller: str, args: dict) -> dict:
        return {"check": self.config_manager.config.updates.check}

    async def _admin_update_set(self, caller: str, args: dict) -> dict:
        check = args.get("check")
        if not isinstance(check, bool):
            raise ValueError("'check' must be true or false.")
        self.config_manager.set_update_check(check)
        return {"check": check}

    async def _admin_log_set(self, caller: str, args: dict) -> dict:
        audit = self.config_manager.set_audit_settings(
            max_files=args.get("max_files"), max_age_days=args.get("max_age_days"))
        self.event_log.configure(**self.config_manager.audit_kwargs())
        return {"max_files": audit.max_files, "max_age_days": audit.max_age_days}

    def _log_history(self, args: dict, matches, until) -> dict:
        """The last `number` matching decisions (0 for all), and the ids seen
        behind a filtered name — removing and re-adding reuses a name for a
        different agent or server, which the CLI points out."""
        number = args.get("number", 50)
        agent, server = args.get("agent"), args.get("server")
        kept = deque(maxlen=number or None)
        agent_ids, server_ids = set(), set()
        # The log's own directory, which `until` was measured in.
        for e in read_events(self.event_log.dir, until=until):
            if not matches(e):
                continue
            kept.append(e)
            if agent and e.get("agent") == agent and e.get("agent_id"):
                agent_ids.add(e["agent_id"])
            if server and e.get("server") == server and e.get("server_id"):
                server_ids.add(e["server_id"])
        return {"events": list(kept), "agent_ids": sorted(agent_ids),
                "server_ids": sorted(server_ids)}

    async def _reconcile_loop(self, interval: float = 30.0):
        """Supervisor backstop: periodically restart servers whose session died,
        retry failed starts, and correct any drift — all without a daemon restart."""
        while True:
            await asyncio.sleep(interval)
            try:
                await self._restart_unhealthy_servers()
                await self.reconcile_servers()
            except Exception as e:
                logger.error(f"Periodic reconcile failed: {e}")

    async def _restart_unhealthy_servers(self):
        """Best-effort liveness: probe each running server; if its session has
        broken (the child likely died), drop it so reconcile restarts it. A timeout
        is treated as 'busy but alive' so a merely-slow server is not restarted."""
        dead = []
        for name, proc in list(self.daemon.shared_processes.items()):
            if proc.session is None:
                continue
            try:
                await asyncio.wait_for(proc.list_tools(), timeout=10)
            except asyncio.TimeoutError:
                continue  # slow but alive
            except Exception as e:
                logger.warning(f"Server '{name}' failed its health check; will restart: {e}")
                dead.append(name)
        # Stop under the reconcile lock so this never races a concurrent
        # reconcile (a server change) mutating the same shared-process table.
        if dead:
            async with self._reconcile_lock:
                for name in dead:
                    try:
                        await self.daemon.stop_shared_server(name)
                    except Exception as e:
                        logger.error(f"Failed to stop unhealthy server '{name}': {e}")
        # reconcile_servers (next in the supervisor loop) restarts them.

    def _security_settings(self, host: str, port: int) -> TransportSecuritySettings:
        allowed_hosts = [
            host,
            f"{host}:{port}",
            "127.0.0.1",
            f"127.0.0.1:{port}",
            "localhost",
            f"localhost:{port}",
        ]
        return TransportSecuritySettings(allowed_hosts=allowed_hosts)

    def create_asgi_app(self, host: str, port: int) -> Starlette:
        manager = StreamableHTTPSessionManager(
            app=self.session_server,
            json_response=False,
            stateless=False,
            security_settings=self._security_settings(host, port),
        )
        http_app = SteerholmAuthenticatedStreamableHTTPApp(self, manager)

        async def health(_request):
            # Unauthenticated liveness probe. Loopback-only, so exposing the
            # service name + version here is acceptable and lets tooling confirm
            # it is Steerholm answering (not just any open port).
            return JSONResponse({"service": "steerholm", "version": __version__})

        @asynccontextmanager
        async def lifespan(app):
            async with manager.run():
                yield

        return Starlette(
            routes=[
                Route("/healthz", endpoint=health, methods=["GET"]),
                Route("/mcp", endpoint=http_app, methods=["GET", "POST", "DELETE"]),
            ],
            lifespan=lifespan,
        )

    async def serve(self, host: str, port: int):
        """Run the gateway over Streamable HTTP."""
        # entry_holmd.py starts the daemon without going through the CLI, so the
        # check the root callback does for commands has to happen here too.
        # Refuse rather than serve state this build may misread: an unmigrated
        # config reads as every agent having no grants.
        self.config_manager.verify_schema()
        # Loaded once, here. Every change goes through this daemon, which keeps
        # the configuration in memory and writes it; nothing else does.
        self.config_manager.reload()
        self.config_manager.verify_loaded()
        # Earlier versions left a credential here for the CLI; the admin channel
        # replaced it, so don't leave a secret lying around that nothing uses.
        from .config import CONFIG_DIR
        try:
            (CONFIG_DIR / "control-token").unlink(missing_ok=True)
        except OSError as e:
            logger.warning(f"Could not remove the old control token: {e}")

        _refuse_if_port_taken(host, port)

        app = self.create_asgi_app(host, port)

        import uvicorn

        logger.info(f"Listening on http://{host}:{port}/mcp")
        config = uvicorn.Config(app, host=host, port=port, log_level="info")
        server = uvicorn.Server(config)
        admin = AdminServer(self.admin_handlers())
        try:
            await admin.start()
        except ChannelInUse as e:
            logger.error(str(e))
            raise SystemExit(1)
        except OSError as e:
            logger.error(f"Could not open the admin channel at {served_channel()}: {e}")
            raise SystemExit(1)
        supervisor = None
        try:
            # Inside: if it cannot start, the channel still closes.
            await self.daemon.open_spawner()
            supervisor = asyncio.create_task(self._reconcile_loop())
            # The servers start behind the open port, not before it. Managing
            # them is one of the daemon's jobs, so it answers — health, status,
            # control — from the moment it listens, reporting each server as
            # starting until it is up. Started first, the port stayed closed for
            # as long as the slowest server took (an `npx` download on a cold
            # machine) and the installer reported a daemon that was simply busy
            # as not answering.
            self._reconcile_in_background()
            await server.serve()
        finally:
            await admin.close()
            for task in [t for t in (supervisor, *self._background) if t is not None]:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            # Stop the servers as MCP defines, rather than leave them to the
            # loop's teardown, which kills each one's main process only and
            # leaves what it started.
            await self.daemon.stop_all_shared()
            await self.daemon.close_spawner()
