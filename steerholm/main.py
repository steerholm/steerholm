import typer
import asyncio
import os
import sys
from pathlib import Path
from typing import List, NoReturn, Optional
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from . import __version__, admin
from .childenv import child_env
from .files import write_atomic
from .models import ServerType
from .updater import UpdateError, find_release, is_newer, run_update_installer

app = typer.Typer(
    help="Steerholm — an action plane for your agents, a control plane for you.",
    no_args_is_help=True,
)
console = Console()
err_console = Console(stderr=True)

# How often the "update available" check refreshes over the network.
_UPDATE_CHECK_INTERVAL = 86400  # 24h


def _version_callback(value: bool):
    if value:
        console.print(__version__, highlight=False)   # plain: the install scripts read it
        raise typer.Exit()


@app.callback()
def _root(
    ctx: typer.Context,
    version: bool = typer.Option(
        None, "--version", callback=_version_callback, is_eager=True,
        help="Show the installed Steerholm version and exit.",
    ),
):
    """Register a best-effort 'update available' hint after interactive commands."""
    if ctx.resilient_parsing:  # shell completion
        return
    # The CLI reads no stored data: a daemon that cannot use it says why, to
    # every command (gateway.run_daemon).
    if ctx.invoked_subcommand in (None, "update", "version", "serve", "spawner", "setup"):
        return
    # As root (sudo keeps HOME on macOS): no per-user cache written as root.
    if getattr(os, "geteuid", lambda: 1)() == 0:
        return
    ctx.call_on_close(_maybe_notify_update)


def _update_cache_path() -> Path:
    return _user_cache_dir() / "update-check.json"


def _user_cache_dir() -> Path:
    """Per user: the CLI runs as whoever types, and in the system install the
    stored data is the daemon's alone. The OS's cache folder for the user."""
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "steerholm"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "Steerholm"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "steerholm"


def _remember_update_check(check: bool) -> None:
    """The machine's setting, as this person's next check would read it: set
    now, so the hint stops at once rather than at the next daily refresh."""
    import json
    path = _update_cache_path()
    try:
        cache = json.loads(path.read_text())
    except Exception:
        cache = {}
    cache["check"] = check
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, json.dumps(cache))
    except Exception:
        pass


def _maybe_notify_update() -> None:
    """Print a hint if a newer release is available. The network check is throttled
    to once per interval with a short timeout; the rest of the time it reads a small
    cache. Best-effort — it never blocks meaningfully or fails the command."""
    import json
    import os
    import time
    from .updater import fetch_latest_tag, is_newer

    # A daemon of one's own: `holm update` is the system install's.
    if os.environ.get("STEERHOLM_NO_UPDATE_CHECK") or _own_daemon():
        return

    path = _update_cache_path()
    try:
        cache = json.loads(path.read_text())
    except Exception:
        cache = {}

    now = time.time()
    latest = cache.get("latest")
    check = cache.get("check", True)
    if now - cache.get("checked_at", 0) > _UPDATE_CHECK_INTERVAL:
        # The machine's setting first, from the daemon; the last one known
        # when it cannot say.
        try:
            check = admin.request("update_config")["check"]
        except Exception:
            pass
        # Refresh once per interval; on failure, back off for the full interval.
        if check:
            try:
                latest = fetch_latest_tag(timeout=2.0).lstrip("v")
            except Exception:
                latest = cache.get("latest")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(path, json.dumps({"checked_at": now, "latest": latest, "check": check}))
        except Exception:
            pass

    if check and latest and is_newer(latest, __version__):
        err_console.print(
            f"[yellow]A new release of Steerholm is available:[/yellow] "
            f"{__version__} -> {latest}. Run [bold]holm update[/bold]."
        )


# Verb-first sub-typers: `holm <verb> <resource>`.
add_app = typer.Typer(no_args_is_help=True, help="Add an agent or server to Steerholm.")
app.add_typer(add_app, name="add")

remove_app = typer.Typer(no_args_is_help=True, help="Remove an agent or server.")
app.add_typer(remove_app, name="remove")

list_app = typer.Typer(no_args_is_help=True, help="List agents or servers.")
app.add_typer(list_app, name="list")

show_app = typer.Typer(no_args_is_help=True, help="Show details for an agent or server.")
app.add_typer(show_app, name="show")

modify_app = typer.Typer(no_args_is_help=True, help="Change an existing server.")
app.add_typer(modify_app, name="modify")

rotate_app = typer.Typer(no_args_is_help=True, help="Rotate an agent's access key.")
app.add_typer(rotate_app, name="rotate")

# `log` is a group so it can carry `log config`/`log set`, but it still runs bare
# (`holm log`, `holm log -f`) via its invoke_without_command callback. No help=
# here on purpose: that would override the callback's docstring, which is where
# the command is actually explained.
log_app = typer.Typer(invoke_without_command=True)
app.add_typer(log_app, name="log")


def _ask_daemon(op: str, **args):
    """Send a request to the daemon, and exit with its reason if it can't answer."""
    try:
        return admin.request(op, **args)
    except (admin.DaemonNotRunning, admin.AdminError) as e:
        _daemon_failed(e)


def _daemon_failed(e: Exception) -> NoReturn:
    """Say why the daemon could not answer, and exit."""
    if isinstance(e, admin.DaemonNotRunning) and _own_daemon():
        console.print(f"[bold red]Error:[/bold red] No daemon is serving "
                      f"{escape(os.environ['STEERHOLM_CONFIG_DIR'])}. Start one with "
                      f"[bold]holm serve[/bold], or unset STEERHOLM_CONFIG_DIR to use the "
                      f"system install.")
    elif isinstance(e, admin.DaemonNotRunning):
        console.print("[bold red]Error:[/bold red] The daemon is not running. "
                      "Start it with [bold]holm start[/bold].")
    else:
        console.print(f"[bold red]Error:[/bold red] {escape(str(e))}")
    raise typer.Exit(code=1)


def _own_daemon() -> bool:
    """STEERHOLM_CONFIG_DIR is set: the CLI serves a daemon of its own
    (`holm serve`), not the system install."""
    return bool(os.environ.get("STEERHOLM_CONFIG_DIR"))


def _system_install_only(command: str) -> None:
    """The system install's commands refuse while STEERHOLM_CONFIG_DIR is set,
    rather than manage a daemon the rest of the CLI does not talk to."""
    if _own_daemon():
        err_console.print(f"[bold red]Error:[/bold red] holm {command} manages the system "
                          f"install and does not run while STEERHOLM_CONFIG_DIR is set. "
                          f"Unset it to use the system install.")
        raise typer.Exit(code=1)


def _parse_env(pairs: Optional[List[str]]) -> dict:
    """Parse repeated 'KEY=VALUE' options into a dict; values may contain '='.

    Keys are trimmed of surrounding whitespace (a whitespace-padded name is an
    invalid env var the child would silently drop). A repeated key is rejected
    rather than silently overwriting an earlier value.
    """
    result: dict = {}
    for item in pairs or []:
        key, sep, value = item.partition("=")
        key = key.strip()
        if not sep or not key:
            console.print(f"[bold red]Error:[/bold red] --env expects KEY=VALUE, got {escape(repr(item))}")
            raise typer.Exit(code=1)
        if key in result:
            console.print(f"[bold red]Error:[/bold red] --env got {escape(repr(key))} more than once")
            raise typer.Exit(code=1)
        result[key] = value
    return result


@app.command()
def version():
    """Show the installed Steerholm version."""
    console.print(__version__, highlight=False)   # plain: the install scripts read it


# `update` is a group so it can carry `update config` / `update set`, as `log`
# does, and still runs bare (`holm update`, `holm update --check`).
update_app = typer.Typer(invoke_without_command=True)
app.add_typer(update_app, name="update")


@update_app.callback(invoke_without_command=True)
def update(
    ctx: typer.Context,
    tag: Optional[str] = typer.Option(None, help="Release tag to install (default: latest)"),
    check: bool = typer.Option(False, "--check", help="Check for updates without installing"),
    reinstall: bool = typer.Option(False, "--reinstall", help="Reinstall the installed version, to repair it"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Install without confirmation"),
):
    """Update Steerholm from a GitHub release (latest by default)."""
    if ctx.invoked_subcommand is not None:
        return
    # Before anything else: --reinstall names the installed version itself, and
    # --check would then only compare it with itself.
    if reinstall and (tag is not None or check):
        other = "--tag" if tag is not None else "--check"
        console.print(f"[bold red]Error:[/bold red] --reinstall reinstalls the installed version, "
                      f"so it takes no {other}.")
        raise typer.Exit(code=1)
    if reinstall and "+" in __version__:
        # A build from main (X.Y.Z+dev) is no release: there is nothing to reinstall.
        console.print(f"[bold red]Error:[/bold red] {escape(__version__)} is not a release, "
                      "so it cannot be reinstalled.")
        raise typer.Exit(code=1)
    if reinstall:
        tag = f"v{__version__}"
    if not check:
        _system_install_only("update")
    try:
        info = find_release(tag=tag)
    except UpdateError as e:
        console.print(f"[bold red]Error:[/bold red] {escape(str(e))}")
        raise typer.Exit(code=1)

    if check:
        if info.update_available:
            console.print(f"[green]Update available:[/green] {__version__} -> {info.tag}")
        else:
            console.print(f"[green]Steerholm is up to date:[/green] {__version__}")
        return

    # A named tag (--tag, or --reinstall's installed version) is a request to
    # install that exact version, so only short-circuit "up to date" when none
    # was named. The latest can be older than a pre-release that is installed.
    if not info.update_available and tag is None:
        console.print(f"[green]Steerholm is already up to date:[/green] {__version__}")
        return

    # Steerholm never goes back to an older version: its stored data may
    # already be in a newer format that the older one cannot read.
    if is_newer(__version__, info.tag):
        console.print(f"[bold red]Error:[/bold red] {escape(info.tag)} is older than the installed "
                      f"{__version__}, and Steerholm does not go back to an older version.")
        raise typer.Exit(code=1)

    if not yes:
        typer.confirm(f"{'Reinstall' if reinstall else 'Install'} Steerholm {info.tag}?", abort=True)

    # The installer replaces the binary this process is running from. A frozen
    # build reads every module it has not loaded yet from that file, so the
    # first new import after the swap reads the NEW build's archive at the old
    # one's offsets and dies with zlib.error — after a successful update. Rich
    # rendering markup was that import, and the interpreter's own shutdown
    # would be another. So: plain writes, then leave before anything loads.
    import os
    import sys
    try:
        run_update_installer(info.tag)
    except UpdateError as e:
        code, line = 1, f"Error: {e}\n"
    else:
        code, line = 0, f"Updated Steerholm to {info.tag}.\n"
    sys.stdout.write(line)
    sys.stdout.flush()
    os._exit(code)


@update_app.command("config")
def update_config():
    """Show whether Steerholm looks for new releases on its own.

    Read-only — change it with `holm update set`.
    """
    check = _ask_daemon("update_config")["check"]
    console.print("[bold]Updates[/bold]")
    console.print(f"  Check for new releases:  {'on (once a day)' if check else 'off'}")
    console.print("\n[dim]Change it with [bold]holm update set[/bold], e.g. "
                  "[bold]holm update set --check off[/bold].[/dim]")


@update_app.command("set")
def update_set(
    check: Optional[str] = typer.Option(
        None, "--check", help="Look for new releases once a day: on or off"),
):
    """Change whether Steerholm looks for new releases on its own, for
    everyone on this machine. One person can turn it off for themselves with
    STEERHOLM_NO_UPDATE_CHECK=1. See the current value with `holm update config`.

    Examples:
      holm update set --check off
    """
    if check not in ("on", "off"):
        console.print("[bold red]Error:[/bold red] Give --check on or --check off.")
        raise typer.Exit(code=1)
    _ask_daemon("update_set", check=check == "on")
    if not _own_daemon():                  # the machine's setting, not a test daemon's
        _remember_update_check(check == "on")
    console.print(f"[bold green]Checking for new releases is {check}.[/bold green]")


# ─── Servers ─────────────────────────────────────────────────────────


@add_app.command("server")
def add_server(
    name: str,
    command: Optional[str] = typer.Option(None, help="Full command to run the server (stdio)"),
    url: Optional[str] = typer.Option(None, help="Server URL (streamable HTTP)"),
    env: Optional[List[str]] = typer.Option(
        None, "--env", help="Env var for a stdio server: 'KEY=VALUE' (repeatable)"
    ),
):
    """
    Connect a resource to Steerholm through its MCP server.

    Provide --command for stdio servers or --url for HTTP servers (not both).
    Pass config/secrets to a stdio server with --env (repeatable).

    Examples:
      holm add server git --command "uvx mcp-server-git"
      holm add server db --command "uvx postgres-mcp" --env "DATABASE_URI=postgresql://..."
      holm add server remote-api --url "http://localhost:8000/mcp"
    """
    plan = _ask_daemon("add_server", name=name, command=command, url=url,
                       env=_parse_env(env))
    console.print(f"[bold green]Added server '{escape(name)}'.[/bold green]")
    _print_plan(plan)
    console.print(f"Next: let an agent use it with [bold]holm grant <agent> {escape(name)}[/bold].")


@modify_app.command("server")
def modify_server(
    name: str,
    command: Optional[str] = typer.Option(None, help="New launch command (stdio)"),
    url: Optional[str] = typer.Option(None, help="New server URL (streamable HTTP)"),
    env: Optional[List[str]] = typer.Option(
        None, "--env", help="Set an env var: 'KEY=VALUE' (repeatable; merges)"),
    unset: Optional[List[str]] = typer.Option(
        None, "--unset", help="Remove an env var by name (repeatable)"),
):
    """
    Change a server without removing it.

    Only what you name changes: --env merges into the existing variables and
    --unset removes them. The server keeps its id and every agent's grants, which
    is what makes this different from removing and re-adding it.

    Examples:
      holm modify server git --command "uvx mcp-server-git --repository /srv/app"
      holm modify server db --env "DATABASE_URI=postgresql://..." --unset OLD_VAR
      holm modify server api --url "http://localhost:9000/mcp"
    """
    if command is None and url is None and not env and not unset:
        console.print("[bold red]Error:[/bold red] Give at least one change to make.")
        raise typer.Exit(code=1)

    changed = _ask_daemon("modify_server", name=name, command=command, url=url,
                          env=_parse_env(env), unset=list(unset or []))
    before, after = changed["before"], changed["after"]

    # Say what a transport switch discarded.
    if url is not None and before["type"] == ServerType.stdio.value:
        count = before["env_count"]
        dropped = f" and {count} env var{'' if count == 1 else 's'}" if count else ""
        console.print(f"[yellow]Switching '{escape(name)}' to a remote URL dropped its "
                      f"launch command{dropped}.[/yellow]")
    if command is not None and before["type"] == ServerType.http.value:
        console.print(f"[yellow]Switching '{escape(name)}' to a launch command dropped "
                      f"its URL.[/yellow]")

    console.print(f"[bold green]Modified server '{escape(name)}'.[/bold green]")
    for label, key in (("Command", "command"), ("URL", "url")):
        if before[key] != after[key]:
            console.print(f"  [bold]{label}:[/bold] {escape(before[key] or '(none)')} "
                          f"-> {escape(after[key] or '(none)')}")
    if changed["env"]:
        marks = ", ".join(("+" if e["set"] else "-") + escape(e["key"]) for e in changed["env"])
        console.print(f"  [bold]Env:[/bold] {marks}")

    grantees = changed["grantees"]
    if grantees:
        console.print(
            f"[yellow]Note:[/yellow] {len(grantees)} agent"
            f"{'' if len(grantees) == 1 else 's'} still "
            f"{'has' if len(grantees) == 1 else 'have'} grants on '{escape(name)}': "
            f"{', '.join(escape(g) for g in grantees)}."
        )
    _print_plan(changed["plan"])


@remove_app.command("server")
def remove_server(name: str):
    """Remove an MCP server, and every agent's grants on it.

    Grants go with the server: a name can be reused, so a grant that outlived it
    would silently apply to whatever is added under that name next. To change a
    server without losing its grants, use `holm modify server`.
    """
    removed = _ask_daemon("remove_server", name=name)
    affected = removed["revoked"]
    console.print(f"[bold green]Removed server '{escape(name)}'.[/bold green]")
    if affected:
        console.print(
            f"Also revoked grants on '{escape(name)}' for {len(affected)} agent"
            f"{'' if len(affected) == 1 else 's'}: "
            f"{', '.join(escape(a) for a in affected)}."
        )
    for agent in removed["unreadable"]:
        console.print(
            f"[yellow]Could not read the policy for '{escape(agent)}' to revoke its grants "
            f"on '{escape(name)}'; any it holds no longer apply to anything.[/yellow]"
        )
    _print_plan(removed["plan"])


def _print_plan(plan: dict) -> None:
    """Report what the daemon is doing about a change. It applies the change
    in the background — starting a server can take a while — so this is what
    it is doing, not how it ended."""
    stopping = plan.get("stopping") or []
    starting = plan.get("starting") or []
    if stopping:
        console.print(f"[green]Daemon is stopping:[/green] {', '.join(escape(s) for s in stopping)}")
    if starting:
        console.print(f"[green]Daemon is starting:[/green] {', '.join(escape(s) for s in starting)}")
        console.print(f"See when it is up with [bold]holm show server {escape(starting[0])}[/bold].")


def _format_uptime(seconds: Optional[float]) -> str:
    if seconds is None:
        return "-"
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m {s}s"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{h}h {m}m"
    d, h = divmod(h, 24)
    return f"{d}d {h}h"


def _status_markup(state: str) -> str:
    # ASCII-only: the output is captured/piped and decoded on other platforms
    # (Windows cp1252), so avoid glyphs that don't round-trip through every locale.
    return {
        "running": "[green]running[/green]",
        "starting": "[cyan]starting[/cyan]",
        "failed": "[red]failed[/red]",
        "stopped": "[yellow]stopped[/yellow]",
    }.get(state, "[dim]unknown[/dim]")


@list_app.command("servers")
def list_servers():
    """List all servers with their live status."""
    servers = _ask_daemon("list_servers")
    if not servers:
        console.print("No servers added yet. Add one with [bold]holm add server <name>[/bold].")
        return

    table = Table(title="Servers")
    table.add_column("Name", style="cyan")
    table.add_column("Owner")
    table.add_column("Command", style="magenta")
    table.add_column("Type", style="green")
    table.add_column("Status")
    table.add_column("Uptime", style="dim")
    table.add_column("Tools", justify="right")
    for server in servers:
        st = server["status"] or {}
        state = st.get("state", "stopped")
        table.add_row(
            escape(server["name"]),
            escape(server["owner"] or "-"),
            escape(server["command"] or server["url"]),
            server["type"],
            _status_markup(state),
            _format_uptime(st.get("uptime_seconds")),
            str(len(st.get("tools", []))) if state == "running" else "-",
        )
    console.print(table)


def _print_server_status(st: Optional[dict]) -> None:
    """Print live status + the tools a server provides (shared by `show server`)."""
    if st is None:
        console.print("[bold]Status:[/bold] [dim]unknown[/dim]")
        return

    console.print(f"[bold]Status:[/bold] {_status_markup(st['state'])}")
    if st.get("uptime_seconds") is not None:
        console.print(f"[bold]Uptime:[/bold] {_format_uptime(st['uptime_seconds'])}")
    if st.get("error"):
        console.print(f"[bold red]Error:[/bold red] {escape(str(st['error']))}")

    tools = st.get("tools") or []
    if tools:
        tools_table = Table(title=f"Tools ({len(tools)})")
        tools_table.add_column("Tool", style="cyan")
        tools_table.add_column("Description", style="white")
        for tool in tools:
            desc = (tool.get("description") or "").strip().split("\n")[0]
            tools_table.add_row(escape(tool["name"]), escape(desc))
        console.print(tools_table)
    elif st["state"] == "running":
        console.print("[dim]This server exposes no tools.[/dim]")


def _print_server_grantees(grantees: list) -> None:
    """Print which agents have been granted access to a server."""
    if not grantees:
        console.print("[dim]No agents have been granted access to this server.[/dim]")
        return
    table = Table(title="Agents with access")
    table.add_column("Agent", style="cyan")
    table.add_column("Tools", style="green")
    for grantee in grantees:
        table.add_row(escape(grantee["agent"]), escape(", ".join(grantee["tools"])))
    console.print(table)


@show_app.command("server")
def show_server(name: str):
    """Show a server: its config, live status, tools, and which agents can reach it."""
    server = _ask_daemon("show_server", name=name)

    # escape() the user-supplied values so a '[' in a name/command/url/env key
    # isn't parsed as Rich markup (which would misrender or raise and abort).
    console.print(f"[bold]Name:[/bold] {escape(server['name'])}")
    if server["id"]:
        console.print(f"[bold]ID:[/bold] {server['id']}")
    if server["owner"]:
        runs_as = " [dim](it runs as this account)[/dim]" if server["command"] else ""
        console.print(f"[bold]Owner:[/bold] {escape(server['owner'])}{runs_as}")
    if server["command"]:
        console.print(f"[bold]Command:[/bold] {escape(server['command'])}")
    if server["url"]:
        console.print(f"[bold]URL:[/bold] {escape(server['url'])}")
    if server["env_keys"]:
        # Which env vars are set; the daemon never sends their values.
        keys = ", ".join(f"{escape(k)}=***" for k in server["env_keys"])
        console.print(f"[bold]Env:[/bold] {keys}")
    console.print(f"[bold]Type:[/bold] {server['type']}")

    _print_server_grantees(server["grantees"])
    _print_server_status(server["status"])


@app.command()
def serve(
    host: str = typer.Option(None, help="Host to bind (default: 127.0.0.1)"),
    port: int = typer.Option(None, help="Port to bind (default: 4767)"),
):
    """Start the Steerholm daemon in the foreground."""
    from .gateway import run_daemon
    from .config import DEFAULT_HOST, DEFAULT_PORT
    import sys
    import logging

    _log_to_file_on_macos("daemon.log")
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)

    serve_host = host or DEFAULT_HOST
    serve_port = port or DEFAULT_PORT

    sys.stderr.write(f"Starting Steerholm daemon (http://{serve_host}:{serve_port}/mcp)...\n")
    asyncio.run(run_daemon(serve_host, serve_port))


@app.command("setup", hidden=True)
def setup_command():
    """Set the machine up for this build: run by the install scripts and
    `holm update`, elevated, on every install and upgrade."""
    from .config import system_store
    from .machine import is_elevated, services, setup
    from .migrations.per_user_install import Moved
    _system_install_only("setup")
    if not is_elevated():
        how = "from an elevated prompt" if os.name == "nt" else "as root: sudo holm setup"
        err_console.print(f"[bold red]Error:[/bold red] Run this {how}.")
        raise typer.Exit(code=1)
    try:
        moved, joined = setup(system_store())
    except Exception as e:
        err_console.print(f"[bold red]Error:[/bold red] {escape(str(e))} "
                          f"Run it again to finish.")
        raise typer.Exit(code=1)
    if isinstance(moved, str):
        console.print(f"[yellow]{escape(moved)}[/yellow]")
    elif isinstance(moved, Moved):
        console.print(f"Moved {moved.servers} server(s) and {moved.agents} agent(s) from "
                      f"{escape(str(moved.source))} into the system install. The old folder "
                      f"is kept at {escape(str(moved.kept_at))}.")
        if moved.without_key:
            console.print(f"[yellow]The keys of {escape(', '.join(moved.without_key))} were in "
                          f"your keyring and could not be carried. Reissue them with "
                          f"[bold]holm rotate agent <name>[/bold].[/yellow]")
    if services():
        _report_daemon()
    if joined:
        console.print(f"[yellow]You were added to the {admin.GROUP} group. Sign out and "
                      f"back in (or open a new login shell) to use Steerholm.[/yellow]")


def _report_daemon() -> None:
    """The daemon's status once its service is started: running, or why not.
    Waited for as long as its service runs it (it may wait for its port, on
    connections still closing); one that ended is said at once. The limit is
    only for a daemon stuck. `holm setup` and `holm start`."""
    import time
    from .machine import services
    for _ in range(240):
        try:
            admin.request("ping")
            console.print("[bold green]Steerholm is running.[/bold green]")
            return
        except admin.NotAllowed as e:
            # The OS kept this session out before the daemon was reached: its
            # service manager tells what it can. A daemon that ends at once
            # shows as restarting within moments of its start.
            for _ in range(6):
                if _service_state() in ("restarting", "failed"):
                    break
                time.sleep(0.5)
            else:
                err_console.print(f"[yellow]The daemon was started, but this session cannot "
                                  f"check it:[/yellow] {escape(str(e))}")
                raise typer.Exit(code=4)    # LSB: status unknown, as `holm status`
            break
        except admin.AdminError as e:
            # It answered, and keeps this caller out by its own check: it runs.
            if str(e) == admin.NOT_ALLOWED:
                console.print("[bold green]Steerholm is running.[/bold green]")
                return
            err_console.print(f"[bold red]The daemon is running but cannot serve:[/bold red] "
                              f"{escape(str(e))}")
            raise typer.Exit(code=1)
        except admin.DaemonNotRunning:
            if _service_state() in ("restarting", "failed"):
                break
            time.sleep(0.5)
    err_console.print(f"[bold red]The daemon did not start.[/bold red] "
                      f"See: {escape(services().LOG_HINT)}")
    raise typer.Exit(code=1)


@app.command("spawner", hidden=True)
def spawner(
    daemon_account: str = typer.Option(..., help="The account the daemon runs as (name or uid)"),
):
    """Start MCP servers as their owners for the daemon. Run as root by the
    system install's service (Linux and macOS); not for people to run."""
    import logging
    import sys
    if os.name == "nt":
        logging.basicConfig(level=logging.INFO, stream=sys.stderr)
        _run_windows_spawner(daemon_account)
        return
    import anyio
    from .spawner import DEFAULT_SOCKET, prepare_runtime, run_spawner
    import pwd
    try:
        uid = (pwd.getpwuid(int(daemon_account)) if daemon_account.isdigit()
               else pwd.getpwnam(daemon_account)).pw_uid
    except KeyError:
        # Before the output goes to the log: said to whoever ran it.
        err_console.print(f"[bold red]Error:[/bold red] No account '{escape(daemon_account)}'.")
        raise typer.Exit(code=2)
    if sys.platform == "darwin":
        _log_to_file_on_macos("spawner.log")
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    prepare_runtime(uid)
    anyio.run(run_spawner, DEFAULT_SOCKET, uid)


def _system_daemon_on_macos() -> bool:
    """The system install's daemon on macOS, not a person's own `holm serve`."""
    from .config import is_steerholm_service, own_identity
    return sys.platform == "darwin" and is_steerholm_service(own_identity())


def _log_to_file_on_macos(name: str) -> None:
    """The system install's services on macOS: no journal keeps their output,
    and launchd cannot be told to reopen a file rotated under it."""
    from .config import system_logs
    if sys.platform != "darwin":
        return
    if name == "daemon.log" and not _system_daemon_on_macos():
        return                                  # a person's own `holm serve`
    from .daemonlog import to_file
    # Each in a folder of its own: the root spawner's is root's alone, as the
    # servers' stderr is in its log.
    to_file(str(system_logs() / ("spawner" if name == "spawner.log" else "daemon")), name)


def _run_windows_spawner(daemon_account: str) -> None:
    import threading
    import pywintypes
    import win32security
    from .spawner_win import WindowsSpawner
    try:
        sid, _, _ = win32security.LookupAccountName(None, daemon_account)
    except pywintypes.error:
        err_console.print(f"[bold red]Error:[/bold red] No account '{escape(daemon_account)}'.")
        raise typer.Exit(code=2)
    spawner = WindowsSpawner(win32security.ConvertSidToStringSid(sid)).start()
    # Until stopped. When this process ends, Windows closes its job objects and
    # so ends every server it started.
    stopped = threading.Event()
    try:
        while not stopped.wait(1):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        spawner.close()


@app.command()
def start(
    elevated: bool = typer.Option(False, "--elevated", hidden=True,
                                  help="The service step alone, run elevated by holm itself"),
):
    """Start the Steerholm daemon via the platform service manager."""
    import sys
    if not elevated:                        # the elevated step: checked before it
        _system_install_only("start")

    # The service manager returns once the service is started: whether the
    # daemon came up is the daemon's to say.
    if sys.platform == "linux":
        _systemctl("start", "steerholm")
    elif sys.platform == "darwin":
        _launchd("start")
    elif sys.platform == "win32":
        _windows_service("start", elevated)
        if elevated:
            return
    else:
        console.print("[bold red]Unsupported platform.[/bold red]")
        raise typer.Exit(1)
    _report_daemon()


def _systemctl(*args: str) -> None:
    """The system install's services: as root, asking for it with sudo."""
    import subprocess
    command = ["systemctl", *args]
    if getattr(os, "geteuid", lambda: 0)() != 0:
        command = ["sudo", *command]
    if subprocess.run(command, env=child_env()).returncode != 0:
        raise typer.Exit(code=1)


def _launchd(action: str) -> None:
    """The system install's LaunchDaemons: as root, asking for it with sudo
    once, for the whole command: a sudo refused is the command's failure."""
    import subprocess
    from . import machine_macos
    # As systemctl says of a unit that is not there, before asking for sudo.
    if not machine_macos.installed():
        err_console.print("[bold red]Error:[/bold red] No system install of Steerholm here: "
                          f"{escape(str(machine_macos.PLIST_DIR / (machine_macos.DAEMON + '.plist')))} "
                          "not found.")
        raise typer.Exit(code=1)
    if getattr(os, "geteuid", lambda: 0)() != 0:
        from .machine import binary
        raise typer.Exit(code=subprocess.run(["sudo", binary(), action], env=child_env()).returncode)
    try:
        getattr(machine_macos, action)()
    except RuntimeError as e:
        err_console.print(f"[bold red]Error:[/bold red] {escape(str(e))}")
        raise typer.Exit(code=1)


def _windows_service(action: str, elevated: bool) -> None:
    """The system install's services: as an administrator, asking for it with
    a UAC prompt (as sudo) for this step alone, `holm <action> --elevated`.
    Its window is hidden: what it failed with is left in the logs folder
    (administrators write it, the steerholm group reads it) and said here."""
    from . import machine_windows
    from .config import system_logs
    from .machine import is_elevated
    said = system_logs() / "holm.log"
    if not machine_windows.installed():
        err_console.print("[bold red]Error:[/bold red] No system install of Steerholm here: "
                          f"no {machine_windows.DAEMON_SERVICE} service.")
        raise typer.Exit(code=1)
    if not is_elevated():
        code = _run_elevated([action, "--elevated"])
        if code != 0:
            try:
                why = said.read_text(encoding="utf-8").strip()
            except OSError:
                why = ""
            err_console.print(f"[bold red]Error:[/bold red] The Steerholm services did not "
                              f"{action}{': ' + escape(why) if why else '.'} "
                              f"See: {escape(machine_windows.LOG_HINT)}")
            raise typer.Exit(code=1)
        return
    if elevated:
        _leave(said, "")                    # nothing said by an earlier run
    try:
        getattr(machine_windows, action)()
    except RuntimeError as e:
        err_console.print(f"[bold red]Error:[/bold red] {escape(str(e))}")
        if elevated:
            _leave(said, str(e))
        raise typer.Exit(code=1)


def _leave(path: Path, text: str) -> None:
    try:
        path.write_text(text, encoding="utf-8")
    except OSError:
        pass


def _run_elevated(args) -> int:
    """This holm with `args`, as an administrator: the UAC prompt, then its
    exit code. Refused, or with no desktop to prompt on (SSH), it fails."""
    import subprocess
    import pywintypes
    import win32con
    import win32event
    import win32process
    from win32com.shell import shell, shellcon
    if getattr(sys, "frozen", False):
        program, arguments = sys.executable, list(args)
    else:
        program, arguments = sys.executable, ["-m", "steerholm.main", *args]
    try:
        started = shell.ShellExecuteEx(fMask=shellcon.SEE_MASK_NOCLOSEPROCESS,
                                       lpVerb="runas", lpFile=program,
                                       lpParameters=subprocess.list2cmdline(arguments),
                                       nShow=win32con.SW_HIDE)
    except pywintypes.error:
        err_console.print("[bold red]Error:[/bold red] This needs an administrator: run it "
                          "from an elevated prompt.")
        raise typer.Exit(code=1)
    process = started["hProcess"]
    try:
        win32event.WaitForSingleObject(process, win32event.INFINITE)
        return win32process.GetExitCodeProcess(process)
    finally:
        process.Close()


@app.command()
def stop(
    elevated: bool = typer.Option(False, "--elevated", hidden=True,
                                  help="The service step alone, run elevated by holm itself"),
):
    """Stop the Steerholm daemon via the platform service manager."""
    import sys
    if not elevated:                        # the elevated step: checked before it
        _system_install_only("stop")

    if sys.platform == "linux":
        _systemctl("stop", "steerholm", "steerholm-spawner")
    elif sys.platform == "darwin":
        _launchd("stop")
    elif sys.platform == "win32":
        _windows_service("stop", elevated)
    else:
        console.print("[bold red]Unsupported platform.[/bold red]")
        raise typer.Exit(1)
    console.print("[bold green]Daemon stopped.[/bold green]")


def _service_state() -> str:
    """The daemon's service as its manager tells it: running, restarting (it
    ended, and is started again), failed, or stopped."""
    if sys.platform == "darwin":
        from . import machine_macos
        return machine_macos.state()
    if sys.platform == "win32":
        from . import machine_windows
        return machine_windows.state()
    import subprocess
    result = subprocess.run(["systemctl", "is-active", "steerholm"],
                            capture_output=True, text=True, env=child_env())
    # "activating": waiting out RestartSec after a failure.
    return {"active": "running", "activating": "restarting",
            "failed": "failed"}.get(result.stdout.strip(), "stopped")


@app.command()
def status():
    """Check if the Steerholm daemon is running."""

    # The daemon itself first: it can be running and unable to use its stored
    # data, which it says, and the service manager would call "active".
    try:
        admin.request("ping")
        console.print("[bold green]Daemon is running.[/bold green]")
        return
    except admin.SystemHoldsPipe as e:
        # Not the folder's daemon: none serves it.
        console.print(f"[yellow]{escape(str(e))}[/yellow]")
        raise typer.Exit(code=3)
    except admin.AdminError as e:
        # About the caller, not the daemon: kept out by the OS, or by the
        # daemon's own check of the account database.
        if isinstance(e, admin.NotAllowed) or str(e) == admin.NOT_ALLOWED:
            err_console.print(f"[bold red]Error:[/bold red] {escape(str(e))}")
            raise typer.Exit(code=4)        # LSB: status unknown (not allowed to tell)
        err_console.print(f"[bold red]The daemon is running but cannot serve:[/bold red] "
                          f"{escape(str(e))}")
        raise typer.Exit(code=1)
    except admin.DaemonNotRunning:
        if _own_daemon():
            # Not the system install's: no service to ask about.
            console.print(f"[yellow]No daemon is serving "
                          f"{escape(os.environ['STEERHOLM_CONFIG_DIR'])}.[/yellow]")
            raise typer.Exit(code=3)

    # It did not answer: what the service manager says of it, the same on
    # every OS, with the LSB status codes (0 running, 1 failed, 3 not running,
    # 4 unknown).
    if sys.platform in ("linux", "darwin", "win32"):
        state = _service_state()
    else:
        console.print("[bold red]Unsupported platform.[/bold red]")
        raise typer.Exit(1)
    from .machine import services
    if state == "stopped":
        console.print("[yellow]Daemon is not running.[/yellow]")
        raise typer.Exit(code=3)
    # Started, and not (yet) serving: on macOS, waiting for the spawner.
    said = {"running": "is running but not answering", "restarting": "is restarting after a failure",
            "failed": "has failed"}[state]
    err_console.print(f"[bold red]Daemon {said}.[/bold red] See: {escape(services().LOG_HINT)}")
    raise typer.Exit(code=1)


# ─── Agents ──────────────────────────────────────────────────────────


@add_app.command("agent")
def add_agent(name: str):
    """Add an agent and generate its access key."""
    access_key = _ask_daemon("add_agent", name=name)["key"]
    console.print(f"[bold green]Added agent '{escape(name)}'.[/bold green]")
    console.print(f"[bold]Access key:[/bold] {access_key}")
    console.print("[yellow]Store it now — it is shown only once.[/yellow]")
    console.print(f"Next: grant it access with [bold]holm grant {escape(name)} <server>[/bold].")


@rotate_app.command("agent")
def rotate_agent(name: str):
    """Generate a new access key for an agent, keeping its grants."""
    access_key = _ask_daemon("rotate_agent", name=name)["key"]
    console.print(f"[bold green]Rotated the access key for '{escape(name)}'.[/bold green]")
    console.print(f"[bold]New access key:[/bold] {access_key}")
    console.print("[yellow]The previous key no longer works. Update the agent's config.[/yellow]")


@list_app.command("agents")
def list_agents():
    """List all agents."""
    agents = _ask_daemon("list_agents")
    if not agents:
        console.print("No agents yet. Add one with [bold]holm add agent <name>[/bold].")
        return

    table = Table(title="Agents")
    table.add_column("Name", style="cyan")
    table.add_column("Owner")
    table.add_column("Access key", style="magenta")
    for agent in agents:
        table.add_row(escape(agent["name"]), escape(agent["owner"] or "-"), agent["key_prefix"])
    console.print(table)


@remove_app.command("agent")
def remove_agent(name: str):
    """Remove an agent, its access key, and its grants."""
    _ask_daemon("remove_agent", name=name)
    console.print(f"[bold green]Removed agent '{escape(name)}'.[/bold green]")


@show_app.command("agent")
def show_agent(name: str):
    """Show an agent: its access-key prefix, its grants, and how to connect."""
    agent = _ask_daemon("show_agent", name=name)

    console.print(f"[bold]Agent:[/bold] {escape(agent['name'])}")
    if agent["id"]:
        console.print(f"[bold]ID:[/bold] {agent['id']}")
    if agent["owner"]:
        console.print(f"[bold]Owner:[/bold] {escape(agent['owner'])}")
    console.print(f"[bold]Access key:[/bold] {agent['key_prefix']}")

    if not agent["access"]:
        console.print("[bold]Access:[/bold] [dim]none granted (default-deny)[/dim]")
    else:
        console.print("[bold]Access:[/bold]")
        for grant in agent["access"]:
            console.print(f"  [cyan]{escape(grant['server'])}[/cyan]")
            for tool in grant["tools"]:
                pol_str = ""
                if tool["policies"]:
                    pol_str = " -> " + ", ".join(
                        f"{p['arg']}={'re:' if p['type'] == 'regex' else ''}{p['pattern']}"
                        for p in tool["policies"]
                    )
                console.print(f"    - [green]{escape(tool['name'])}[/green]{escape(pol_str)}")

    from .config import DEFAULT_HOST, DEFAULT_PORT
    console.print(
        f"[dim]Connect: point the client at http://{DEFAULT_HOST}:{DEFAULT_PORT}/mcp "
        "with header 'Authorization: Bearer <access key>'.[/dim]"
    )


# ─── Grants ──────────────────────────────────────────────────────────


@app.command()
def grant(
    agent: str,
    server: str,
    tool: str = typer.Option("*", help="Tool name or glob pattern (default: *)"),
    args: Optional[List[str]] = typer.Option(
        None, help="Argument policy: 'arg=pattern' (glob) or 'arg=re:pattern' (regex); repeat for more"
    ),
):
    r"""
    Grant an agent access to a server's tools.

    Examples:
      holm grant my-agent filesystem
      holm grant my-agent filesystem --tool "read_*" --args "path=/home/user/**"
      holm grant my-agent db --tool "get_object_details" --args "schema_name=public" --args "object_name=re:^(orders|customers)\Z"
    """
    _ask_daemon("grant", agent=agent, server=server, tool=tool, args=list(args or []))
    console.print(f"[bold green]Granted[/bold green] '{escape(agent)}' access to '{escape(server)}' tool '{escape(tool)}'.")


@app.command()
def revoke(
    agent: str,
    server: str,
    tool: Optional[str] = typer.Option(
        None, help="Revoke only this tool grant (default: all access to the server)"
    ),
):
    """
    Revoke an agent's access to a server.

    With --tool, remove only that tool grant; without it, remove the agent's
    entire access to the server. --tool matches the exact pattern you granted
    (e.g. "read_*"), not a glob expansion of it.

    Examples:
      holm revoke my-agent filesystem
      holm revoke my-agent filesystem --tool "read_*"
    """
    removed = _ask_daemon("revoke", agent=agent, server=server, tool=tool)["removed"]
    what = f"tool '{tool}' on '{server}'" if tool else f"all access to '{server}'"
    if removed:
        console.print(f"[bold green]Revoked[/bold green] {escape(agent)}'s {escape(what)}.")
    else:
        target = f"tool '{tool}' on '{server}'" if tool else f"'{server}'"
        console.print(f"[yellow]Nothing to revoke: '{escape(agent)}' has no grant for {escape(target)}.[/yellow]")


# ─── Audit log ───────────────────────────────────────────────────────


def _event_time(ts: str) -> str:
    """ISO '2026-08-31T12:04:35.221+00:00' -> '12:04:35'."""
    return ts[11:19] if len(ts) >= 19 else ts


def _decision_markup(decision: str) -> str:
    return {
        "allowed": "[green]allowed[/green]",
        "denied": "[red]denied[/red]",
        "error": "[yellow]error[/yellow]",
    }.get(decision, f"[dim]{escape(decision)}[/dim]")


def _render_event_table(events: list, title: str = "Audit log") -> None:
    table = Table(title=title)
    table.add_column("Time", style="dim")
    table.add_column("Agent", style="cyan")
    table.add_column("Server", style="magenta")
    table.add_column("Tool")
    table.add_column("Decision")
    table.add_column("Reason", style="dim")
    for e in events:
        table.add_row(
            escape(_event_time(str(e.get("ts", "")))),
            escape(str(e.get("agent", ""))),
            escape(str(e.get("server") or "-")),
            escape(str(e.get("tool", ""))),
            _decision_markup(str(e.get("decision", ""))),
            escape(str(e.get("reason") or "")),
        )
    console.print(table)


def _event_line(e: dict) -> str:
    """One aligned line for a decision event (used by --follow)."""
    reason = str(e.get("reason") or "")
    if len(reason) > 60:
        reason = reason[:60] + "…"
    return (
        f"[dim]{escape(_event_time(str(e.get('ts', ''))))}[/dim]  "
        f"[cyan]{escape(str(e.get('agent', '')))}[/cyan]  "
        f"[magenta]{escape(str(e.get('server') or '-'))}[/magenta]  "
        f"{escape(str(e.get('tool', '')))}  "
        f"{_decision_markup(str(e.get('decision', '')))}"
        + (f"  [dim]{escape(reason)}[/dim]" if reason else "")
    )


def _limit_text(value: int, unit: str) -> str:
    return f"{value} {unit}" if value else "unlimited"


def _retention_summary(audit: dict) -> str:
    return (f"at most {_limit_text(audit['max_files'], 'files')}, "
            f"kept for {_limit_text(audit['max_age_days'], 'days')}")


@log_app.command("config")
def log_config():
    """Show how much history the log keeps, and where it lives.

    Read-only — change these with `holm log set`.
    """
    audit = _ask_daemon("log_config")
    per_file = audit["segment_bytes"] // (1024 * 1024)

    console.print("[bold]Audit log[/bold]")
    # soft_wrap so a long path is never broken mid-filename (it must stay
    # copy-pasteable into grep/jq).
    console.print(f"  Files:         {escape(audit['files'])}", soft_wrap=True)
    console.print(f"  Max files:     {audit['max_files'] or 'unlimited'}")
    console.print(f"  Max age:       {_limit_text(audit['max_age_days'], 'days')}")
    total = per_file * audit["max_files"]
    console.print(
        f"  Disk ceiling:  {str(total) + ' MB' if total else 'unbounded (no file limit)'}"
        f" [dim]({per_file} MB per file)[/dim]")
    console.print("\n[dim]Change it with [bold]holm log set[/bold], e.g. "
                  "[bold]holm log set --max-files 10 --max-age-days 30[/bold].[/dim]")


@log_app.command("set")
def log_set(
    max_files: Optional[int] = typer.Option(
        None, "--max-files", help="How many log files to keep (0 = no limit)"),
    max_age_days: Optional[int] = typer.Option(
        None, "--max-age-days", help="Delete log files older than this (0 = no limit)"),
):
    """Change how much history the log keeps.

    Both limits apply: a log file is removed once it is past the file count OR
    older than the age limit — the count bounds disk use, the age sets how long
    history lives. See the current values with `holm log config`.

    Examples:
      holm log set --max-age-days 30    # keep a month of history
      holm log set --max-files 20       # allow more history on disk
      holm log set --max-age-days 0     # no age limit (count still applies)
    """
    if max_files is None and max_age_days is None:
        console.print("[bold red]Error:[/bold red] Give at least one setting to change.")
        raise typer.Exit(code=1)
    audit = _ask_daemon("log_set", max_files=max_files, max_age_days=max_age_days)
    console.print("[bold green]Updated the audit log's retention.[/bold green]")
    console.print(f"Keeping {_retention_summary(audit)}.")


def _warn_if_name_is_ambiguous(kind: str, name: Optional[str], ids) -> None:
    """Say so when a filtered name covers more than one principal.

    Takes the set of agent ids seen for that name, so the caller can collect them
    in its existing pass instead of materialising the whole log.

    Removing and re-adding an agent reuses the name for a different principal, so
    a name filter can silently mix two agents' histories. Point at the ids, which
    are what separate them.
    """
    if not name:
        return
    # Only real ids count. A missing id means the agent was already gone when the
    # call was adjudicated, which is not evidence of a second principal.
    ids = {i for i in ids if i}
    if len(ids) < 2:
        return
    shown = ", ".join(escape(str(i)) for i in sorted(ids))
    console.print(
        f"[yellow]Note:[/yellow] {len(ids)} different {kind}s have used the name "
        f"'{escape(name)}' (removed and re-added). Filter by id to separate them: {shown}"
    )


@log_app.callback(invoke_without_command=True)
def audit_log(
    ctx: typer.Context,
    number: int = typer.Option(50, "--number", "-n", min=0, help="Show the most recent N entries (0 for all)"),
    agent: Optional[str] = typer.Option(
        None, "--agent", help="Only this agent, by name or id"),
    server: Optional[str] = typer.Option(
        None, "--server", help="Only this server, by name or id"),
    status: Optional[str] = typer.Option(
        None, "--status", help="Only this outcome: allowed, denied, or error"),
    follow: bool = typer.Option(
        False, "--follow", "-f", help="Watch new calls as they are recorded (Ctrl-C to stop)"),
):
    """
    Show what your agents did and whether it was allowed.

    Steerholm records every tool call an agent makes through it — which agent,
    which server, which tool, and whether policy allowed it, denied it, or the
    server failed. The daemon reads that record for you.

    Filters combine, and --agent takes a name or an agent id (`holm show agent`
    prints the id). A name can be reused by removing and re-adding an agent, so
    filtering by id is what isolates one specific agent's history.

    Examples:
      holm log                                    # the 50 most recent calls
      holm log --status denied                    # only what was refused
      holm log --server git --agent coding-agent  # one agent, on one server
      holm log --follow                           # watch calls as they happen
    """
    if ctx.invoked_subcommand is not None:
        # A subcommand (e.g. `holm log config`) handles it. These options belong to
        # `holm log` itself, so reject them here rather than silently dropping them.
        # Derived from the callback's own parameters, so a renamed or newly added
        # option cannot silently escape the check. The source is compared by name
        # rather than importing click's enum: click is only transitive here (and
        # newer typer vendors its own copy, which would never compare equal).
        given = [p.name for p in ctx.command.params
                 if p.name != "help"
                 and getattr(ctx.get_parameter_source(p.name), "name", "DEFAULT") != "DEFAULT"]
        if given:
            console.print(
                f"[bold red]Error:[/bold red] {', '.join('--' + g for g in given)} "
                f"appl{'ies' if len(given) == 1 else 'y'} to [bold]holm log[/bold], "
                f"not [bold]holm log {ctx.invoked_subcommand}[/bold]."
            )
            raise typer.Exit(code=1)
        return
    filters = {"number": number, "agent": agent, "server": server, "status": status}
    if follow:
        _follow_log(filters, agent, server)
        return
    history = _ask_daemon("log", **filters)
    if not history["events"]:
        console.print("[dim]No matching activity in the audit log.[/dim]")
        return
    _render_event_table(history["events"])
    # Checked over the whole history, not just the shown window, or narrowing
    # with -n would hide the very conflation this warns about.
    _warn_if_name_is_ambiguous("agent", agent, history["agent_ids"])
    _warn_if_name_is_ambiguous("server", server, history["server_ids"])


def _follow_log(filters: dict, agent: Optional[str], server: Optional[str]) -> None:
    """Print the recent history, then each new decision as the daemon records it.
    The daemon hands over from one to the other, so nothing repeats or slips
    through between them."""
    results = admin.stream("log_follow", **filters)
    try:
        history = next(results, None)
        if history is None:
            raise admin.AdminError("The daemon hung up without answering.")
        for e in history["events"]:
            console.print(_event_line(e))
        _warn_if_name_is_ambiguous("agent", agent, history["agent_ids"])
        _warn_if_name_is_ambiguous("server", server, history["server_ids"])
        console.print("[dim]Watching for new decisions… (Ctrl-C to stop)[/dim]")
        for e in results:
            console.print(_event_line(e))
        console.print("[yellow]The daemon stopped, so this stopped following.[/yellow]")
    except KeyboardInterrupt:
        pass
    except (admin.DaemonNotRunning, admin.AdminError) as e:
        _daemon_failed(e)
    finally:
        results.close()


if __name__ == "__main__":  # pragma: no cover
    app()
