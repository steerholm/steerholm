"""Coverage for the CLI commands and helpers in steerholm.main."""
import json
import os
import platform
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

import steerholm.main as m
from steerholm.events import read_events
from steerholm.gateway import SteerholmGateway
from steerholm.main import app, _format_uptime, _status_markup

# The system install's CLI (see the fixture).
pytestmark = pytest.mark.usefixtures("system_install")

runner = CliRunner()


@pytest.fixture
def cli(config_manager, monkeypatch):
    """CliRunner bound to a temp-config CLI. Admin requests are answered by an
    in-process gateway; the HTTP side of the daemon is reported down (no network)
    so command output is deterministic."""
    from conftest import in_process_admin, make_gateway
    monkeypatch.setattr(m.admin, "request", in_process_admin(make_gateway(config_manager)))
    return config_manager


@pytest.fixture
def daemon_down(monkeypatch):
    def request(op, **args):
        raise m.admin.DaemonNotRunning()
    monkeypatch.setattr(m.admin, "request", request)


# ─── Pure helpers ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "seconds,expected",
    [(None, "-"), (0, "0s"), (5, "5s"), (59, "59s"), (60, "1m 0s"),
     (125, "2m 5s"), (3600, "1h 0m"), (3661, "1h 1m"), (86400, "1d 0h"), (90061, "1d 1h")],
)
def test_format_uptime(seconds, expected):
    assert _format_uptime(seconds) == expected


@pytest.mark.parametrize(
    "state,needle",
    [("running", "running"), ("failed", "failed"), ("stopped", "stopped"), ("weird", "unknown")],
)
def test_status_markup(state, needle):
    assert needle in _status_markup(state)


# ─── add / remove server ────────────────────────────────────────────


def test_add_server_and_reports_the_start(cli, monkeypatch):
    result = runner.invoke(app, ["add", "server", "fs", "--command", "echo hi"])
    assert result.exit_code == 0
    assert "Added server" in result.output
    assert cli.get_server("fs") is not None
    assert "Daemon is starting: fs" in result.output


def test_add_server_invalid_shows_error(cli):
    # Neither --command nor --url -> add_server raises -> _handle prints + Exit(1).
    result = runner.invoke(app, ["add", "server", "bad"])
    assert result.exit_code == 1
    assert "Error" in result.output


def test_add_server_with_env(cli, monkeypatch):
    result = runner.invoke(app, [
        "add", "server", "db", "--command", "uvx x",
        "--env", "DATABASE_URI=postgresql://u:p@h/db", "--env", "LOG=debug",
    ])
    assert result.exit_code == 0
    assert cli.get_server("db").env == {
        "DATABASE_URI": "postgresql://u:p@h/db", "LOG": "debug"
    }


def test_add_server_env_bad_format_errors(cli):
    result = runner.invoke(app, ["add", "server", "db", "--command", "uvx x", "--env", "NOEQUALS"])
    assert result.exit_code == 1
    assert "KEY=VALUE" in result.output


def test_show_server_masks_env_values(cli):
    cli.add_server("db", command="uvx x", env={"DATABASE_URI": "secret://token"})
    result = runner.invoke(app, ["show", "server", "db"])
    assert result.exit_code == 0
    assert "DATABASE_URI" in result.output          # key is shown
    assert "secret://token" not in result.output    # value is masked
    assert "***" in result.output


def test_add_server_env_value_with_equals(cli, monkeypatch):
    # The '=' in the value must survive — parsing splits on the FIRST '=' only.
    dsn = "postgresql://u:p@h/db?sslmode=require&opt=1"
    result = runner.invoke(app, ["add", "server", "db", "--command", "uvx x", "--env", f"DSN={dsn}"])
    assert result.exit_code == 0
    assert cli.get_server("db").env == {"DSN": dsn}


def test_add_server_env_empty_value_ok(cli, monkeypatch):
    # 'KEY=' is a deliberate set-to-empty, not a format error.
    result = runner.invoke(app, ["add", "server", "db", "--command", "uvx x", "--env", "FLAG="])
    assert result.exit_code == 0
    assert cli.get_server("db").env == {"FLAG": ""}


def test_add_server_env_empty_key_errors(cli):
    result = runner.invoke(app, ["add", "server", "db", "--command", "uvx x", "--env", "=value"])
    assert result.exit_code == 1
    assert "KEY=VALUE" in result.output


def test_add_server_env_duplicate_key_errors(cli):
    result = runner.invoke(app, [
        "add", "server", "db", "--command", "uvx x", "--env", "K=1", "--env", "K=2",
    ])
    assert result.exit_code == 1
    assert "more than once" in result.output


def test_add_server_env_key_whitespace_trimmed(cli, monkeypatch):
    result = runner.invoke(app, ["add", "server", "db", "--command", "uvx x", "--env", "  K  =v"])
    assert result.exit_code == 0
    assert cli.get_server("db").env == {"K": "v"}


def test_add_server_env_rejected_with_url_via_cli(cli):
    result = runner.invoke(app, ["add", "server", "bad", "--url", "http://x", "--env", "K=v"])
    assert result.exit_code == 1
    assert "stdio" in result.output


def test_show_server_command_shown_literally_not_as_markup(cli):
    # Without escaping, Rich consumes "[core]" as a (dropped) markup tag and would
    # display just "serve"; the command must render literally. (Env keys can't hold
    # brackets after validation, so the unvalidated command is the realistic surface.)
    cli.add_server("db", command="serve [core]")
    result = runner.invoke(app, ["show", "server", "db"])
    assert result.exit_code == 0
    assert "serve [core]" in result.output           # shown intact, not mangled


def test_show_server_survives_malformed_markup_in_command(cli):
    # A malformed tag like "[/]" in a stored value raises MarkupError and would
    # abort `show server` if printed unescaped.
    cli.add_server("db", command="uvx [/]")
    result = runner.invoke(app, ["show", "server", "db"])
    assert result.exit_code == 0
    assert "uvx [/]" in result.output


def test_add_server_env_key_portable_name_allowed(cli, monkeypatch):
    # A portable name with '.' and '-' (valid under the K8s rule) goes through.
    result = runner.invoke(app, [
        "add", "server", "db", "--command", "uvx x", "--env", "my.env-name=1",
    ])
    assert result.exit_code == 0
    assert cli.get_server("db").env == {"my.env-name": "1"}


def test_add_server_env_key_internal_space_errors(cli):
    result = runner.invoke(app, ["add", "server", "db", "--command", "uvx x", "--env", "FOO BAR=v"])
    assert result.exit_code == 1
    assert "Invalid environment variable name" in result.output


def test_add_server_env_key_leading_digit_errors(cli):
    # Notable K8s-rule consequence users may hit: a name can't start with a digit.
    result = runner.invoke(app, ["add", "server", "db", "--command", "uvx x", "--env", "2FA=x"])
    assert result.exit_code == 1
    assert "digit" in result.output


def test_remove_server(cli, monkeypatch):
    cli.add_server("fs", command="echo")
    result = runner.invoke(app, ["remove", "server", "fs"])
    assert result.exit_code == 0
    assert "Removed server" in result.output
    assert cli.get_server("fs") is None


# ─── add / list / remove / rotate agent ─────────────────────────────


def test_add_agent_shows_key(cli):
    result = runner.invoke(app, ["add", "agent", "agent"])
    assert result.exit_code == 0
    assert "steer_sk_" in result.output
    assert "agent" in cli.config.agents


def test_add_agent_duplicate_errors(cli):
    cli.add_agent("agent")
    result = runner.invoke(app, ["add", "agent", "agent"])
    assert result.exit_code == 1
    assert "Error" in result.output


def test_list_agents_empty(cli):
    result = runner.invoke(app, ["list", "agents"])
    assert "No agents" in result.output


def test_list_agents_populated(cli):
    cli.add_agent("agent")
    result = runner.invoke(app, ["list", "agents"])
    assert "agent" in result.output


def test_remove_agent(cli):
    cli.add_agent("agent")
    result = runner.invoke(app, ["remove", "agent", "agent"])
    assert result.exit_code == 0
    assert "Removed agent" in result.output
    assert "agent" not in cli.config.agents


def test_rotate_agent_shows_new_key(cli):
    import re
    first = cli.add_agent("agent")
    result = runner.invoke(app, ["rotate", "agent", "agent"])
    assert result.exit_code == 0
    new_key = re.search(r"steer_sk_\w+", result.output).group(0)
    # compare full keys, not the 15-char display prefix (only 4 random chars)
    assert new_key != first


def test_rotate_agent_not_found_errors(cli):
    result = runner.invoke(app, ["rotate", "agent", "ghost"])
    assert result.exit_code == 1
    assert "Error" in result.output


# ─── grant / revoke / show agent ────────────────────────────────────


def test_grant_errors_when_server_not_added(cli):
    # A grant records the server's id, so there is nothing to point at.
    cli.add_agent("agent")
    result = runner.invoke(app, ["grant", "agent", "ghost"])
    assert result.exit_code == 1
    assert "not found" in result.output
    assert "Granted" not in result.output


def test_grant_agent_not_found_errors_before_server_warning(cli):
    # error-ordering fix: an unknown agent errors out, and the server-not-added
    # warning is never printed.
    result = runner.invoke(app, ["grant", "nobody", "ghost"])
    assert result.exit_code == 1
    assert "Agent 'nobody' not found" in result.output


def test_grant_added_server(cli):
    cli.add_agent("agent")
    cli.add_server("fs", command="echo")
    result = runner.invoke(app, ["grant", "agent", "fs", "--tool", "read_*",
                                 "--args", "path=/home/**"])
    assert result.exit_code == 0
    assert "Granted" in result.output


def test_revoke_removes_grant(cli):
    cli.add_agent("agent")
    cli.add_server("fs", command="echo")
    cli.grant_permission("agent", "fs", tool="read_*")
    result = runner.invoke(app, ["revoke", "agent", "fs", "--tool", "read_*"])
    assert result.exit_code == 0
    assert "Revoked" in result.output


def test_revoke_nothing_to_revoke(cli):
    cli.add_agent("agent")
    result = runner.invoke(app, ["revoke", "agent", "fs"])
    assert result.exit_code == 0
    assert "Nothing to revoke" in result.output


def test_revoke_agent_not_found_errors(cli):
    result = runner.invoke(app, ["revoke", "ghost", "fs"])
    assert result.exit_code == 1
    assert "not found" in result.output


def test_show_agent_no_grants(cli):
    cli.add_agent("agent")
    result = runner.invoke(app, ["show", "agent", "agent"])
    assert result.exit_code == 0
    assert "none granted" in result.output


def test_show_agent_not_found_errors(cli):
    result = runner.invoke(app, ["show", "agent", "ghost"])
    assert result.exit_code == 1
    assert "not found" in result.output


def test_show_agent_with_regex_and_glob(cli):
    cli.add_agent("agent")
    cli.add_server("db", command="echo")
    cli.grant_permission("agent", "db", tool="query", arg_policies=["sql=re:^SELECT", "env=prod"])
    result = runner.invoke(app, ["show", "agent", "agent"])
    assert "db" in result.output
    assert "query" in result.output
    assert "re:" in result.output  # regex prefix rendered


def test_show_agent_arg_pattern_with_brackets_shown_literally(cli):
    # A regex arg policy like ^[a-z]+ contains '[...]'; without escaping Rich
    # consumes it as a (dropped) markup tag and renders "sql=re:^+". Common input.
    cli.add_agent("agent")
    cli.add_server("db", command="echo")
    cli.grant_permission("agent", "db", tool="query", arg_policies=["sql=re:^[a-z]+"])
    result = runner.invoke(app, ["show", "agent", "agent"])
    assert result.exit_code == 0
    assert "^[a-z]+" in result.output      # pattern shown intact, not mangled


# ─── list servers / show server ─────────────────────────────────────


def test_list_servers_empty(cli):
    result = runner.invoke(app, ["list", "servers"])
    assert "No servers added" in result.output


def test_list_servers_daemon_down(cli, daemon_down):
    cli.add_server("fs", command="echo")
    result = runner.invoke(app, ["list", "servers"])
    assert result.exit_code == 1
    assert "daemon is not running" in result.output
    assert "holm start" in result.output


def test_list_servers_shows_the_daemons_refusal(cli, monkeypatch):
    def request(op, **args):
        raise m.admin.AdminError("This daemon belongs to another account.")
    monkeypatch.setattr(m.admin, "request", request)
    result = runner.invoke(app, ["list", "servers"])
    assert result.exit_code == 1
    assert "another account" in result.output


def test_list_servers_command_with_brackets_shown_literally(cli):
    # The command cell renders as Rich markup; a '[' must show literally, not be
    # parsed as a (dropped) markup tag.
    cli.add_server("db", command="serve [core]")
    result = runner.invoke(app, ["list", "servers"])
    assert result.exit_code == 0
    assert "[core]" in result.output


def test_show_server_not_found_bracket_name_does_not_crash(cli):
    # The not-found error interpolates the name from argv; a malformed tag like
    # "[/]" must not abort the command with a Rich markup error.
    result = runner.invoke(app, ["show", "server", "[/]"])
    assert result.exit_code == 1          # not found -> clean exit, not a crash
    assert "not found" in result.output   # message printed (a crash would skip it)


def test_show_server_grantee_tool_pattern_brackets_shown_literally(cli):
    # The grantees table shows granted tool patterns; a glob class like [abc] must
    # render literally rather than be consumed as (dropped) Rich markup.
    cli.add_agent("agent")
    cli.add_server("db", command="echo")
    cli.grant_permission("agent", "db", tool="log_[abc]")
    result = runner.invoke(app, ["show", "server", "db"])
    assert result.exit_code == 0
    assert "log_[abc]" in result.output


def test_list_servers_daemon_up_running(cli, monkeypatch):
    cli.add_server("fs", command="echo")
    monkeypatch.setattr(SteerholmGateway, "server_status",
                        lambda self: {"fs": {"state": "running", "uptime_seconds": 5,
                                             "tools": [{"name": "t", "description": "d"}]}})
    result = runner.invoke(app, ["list", "servers"])
    assert "running" in result.output
    assert "5s" in result.output


def test_list_servers_a_server_not_started_shows_stopped(cli):
    cli.add_server("fs", command="echo")
    result = runner.invoke(app, ["list", "servers"])
    assert result.exit_code == 0
    assert "stopped" in result.output


def test_show_server_not_found(cli):
    result = runner.invoke(app, ["show", "server", "ghost"])
    assert result.exit_code == 1
    assert "not found" in result.output


def test_show_server_daemon_down(cli, daemon_down):
    cli.add_server("fs", command="echo")
    result = runner.invoke(app, ["show", "server", "fs"])
    assert result.exit_code == 1
    assert "daemon is not running" in result.output


def test_show_server_lists_grantees(cli):
    cli.add_agent("agent")
    cli.add_server("fs", command="echo")
    cli.grant_permission("agent", "fs", tool="read_*")
    result = runner.invoke(app, ["show", "server", "fs"])
    assert "Agents with access" in result.output
    assert "agent" in result.output
    assert "read_*" in result.output


def test_show_server_running_with_tools(cli, monkeypatch):
    cli.add_server("fs", command="echo")
    monkeypatch.setattr(SteerholmGateway, "server_status",
                        lambda self: {"fs": {"state": "running", "uptime_seconds": 12,
                                        "error": None,
                                        "tools": [{"name": "read", "description": "Read a file"}]}})
    result = runner.invoke(app, ["show", "server", "fs"])
    assert "running" in result.output
    assert "read" in result.output


def test_show_server_running_no_tools(cli, monkeypatch):
    cli.add_server("fs", command="echo")
    monkeypatch.setattr(SteerholmGateway, "server_status",
                        lambda self: {"fs": {"state": "running", "uptime_seconds": 1, "error": None, "tools": []}})
    result = runner.invoke(app, ["show", "server", "fs"])
    assert "no tools" in result.output.lower()


def test_show_server_unknown_status(cli, monkeypatch):
    cli.add_server("fs", command="echo")
    monkeypatch.setattr(SteerholmGateway, "server_status",
                        lambda self: {})  # daemon up but server absent
    result = runner.invoke(app, ["show", "server", "fs"])
    assert "unknown" in result.output.lower()


def test_version_flag(cli):
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert m.__version__ in result.output


# ─── start / stop / status (platform branches) ──────────────────────


@pytest.mark.skipif(os.name == "nt", reason="geteuid")
@pytest.mark.parametrize("root", [True, False])
@pytest.mark.parametrize("command, units", [("start", ["steerholm"]),
                                            ("stop", ["steerholm", "steerholm-spawner"])])
def test_the_system_services_linux(monkeypatch, root, command, units):
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0 if root else 1000)
    run = MagicMock(return_value=MagicMock(returncode=0))
    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr(m.admin, "request", lambda op: None)                    # it answers
    result = runner.invoke(app, [command])
    said = "daemon stopped" if command == "stop" else "steerholm is running"
    assert result.exit_code == 0 and said in result.output.lower()
    assert run.call_args.args[0] == ([] if root else ["sudo"]) + ["systemctl", command, *units]


@pytest.mark.skipif(os.name == "nt", reason="geteuid")
@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_start_says_a_daemon_that_did_not_come_up(monkeypatch, platform):
    # The service manager started it; the daemon ended at once (its port held,
    # a bad environment file): not "started".
    monkeypatch.setattr("sys.platform", platform)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    from steerholm import machine_macos
    monkeypatch.setattr(machine_macos, "installed", lambda: True)
    monkeypatch.setattr(machine_macos, "start", lambda: None)
    monkeypatch.setattr("subprocess.run", MagicMock(return_value=MagicMock(returncode=0)))
    monkeypatch.setattr(m, "_service_state", lambda: "restarting")
    result = runner.invoke(app, ["start"])
    assert result.exit_code == 1 and "did not start" in result.output
    assert "running" not in result.output.lower()


@pytest.mark.skipif(os.name == "nt", reason="geteuid")
def test_start_by_someone_the_daemon_keeps_out_says_it_runs(monkeypatch):
    # Started with sudo by an administrator outside the group, reaching the
    # daemon: its own refusal is an answer.
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr("subprocess.run", MagicMock(return_value=MagicMock(returncode=0)))

    def refused(op):
        raise m.admin.AdminError(m.admin.NOT_ALLOWED)
    monkeypatch.setattr(m.admin, "request", refused)
    result = runner.invoke(app, ["start"])
    assert result.exit_code == 0 and "Steerholm is running" in result.output


@pytest.mark.skipif(os.name == "nt", reason="geteuid")
@pytest.mark.parametrize("state, code, said", [
    ("running", 4, "cannot check it"), ("restarting", 1, "did not start"),
    ("failed", 1, "did not start")])
def test_start_by_someone_the_os_keeps_out_asks_the_service(monkeypatch, state, code, said):
    # Just added to the group, not signed in again: the OS refuses the
    # connection, so the daemon's state is its service's.
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr("subprocess.run", MagicMock(return_value=MagicMock(returncode=0)))
    monkeypatch.setattr(m, "_service_state", lambda: state)
    monkeypatch.setattr("time.sleep", lambda s: None)

    def refused(op):
        raise m.admin.NotAllowed(m.admin.JOINED_AFTER_SIGN_IN)
    monkeypatch.setattr(m.admin, "request", refused)
    result = runner.invoke(app, ["start"])
    assert result.exit_code == code and said in result.output
    assert "Steerholm is running" not in result.output


@pytest.mark.skipif(os.name == "nt", reason="geteuid")
def test_start_kept_out_by_the_os_waits_to_see_a_daemon_that_ended(monkeypatch):
    # systemd says active for a moment before a daemon that exited at once
    # (its port held) shows as restarting.
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr("subprocess.run", MagicMock(return_value=MagicMock(returncode=0)))
    states = iter(["running", "running", "restarting"])
    monkeypatch.setattr(m, "_service_state", lambda: next(states))
    monkeypatch.setattr("time.sleep", lambda s: None)

    def refused(op):
        raise m.admin.NotAllowed(m.admin.JOINED_AFTER_SIGN_IN)
    monkeypatch.setattr(m.admin, "request", refused)
    result = runner.invoke(app, ["start"])
    assert result.exit_code == 1 and "did not start" in result.output


@pytest.mark.skipif(os.name == "nt", reason="geteuid")
def test_a_refused_systemctl_fails_the_command_linux(monkeypatch):
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr("subprocess.run", MagicMock(return_value=MagicMock(returncode=1)))
    assert runner.invoke(app, ["start"]).exit_code == 1


@pytest.mark.parametrize("command", ["start", "stop", "status"])
@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_service_commands_give_the_service_manager_the_users_environment(
        monkeypatch, command, platform):
    # Not the frozen binary's: with its bundled OpenSSL, systemctl failed to load
    # on Ubuntu 26.04 and status printed "Daemon is .".
    import sys
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI12345")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    monkeypatch.setattr("sys.platform", platform)
    from steerholm import machine_macos
    monkeypatch.setattr(machine_macos, "installed", lambda: True)
    run = MagicMock(return_value=MagicMock(returncode=0, stdout="active\n", stderr=""))
    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr("time.sleep", lambda *_: None)
    runner.invoke(app, [command])
    assert run.called
    for call in run.call_args_list:
        assert "LD_LIBRARY_PATH" not in call.kwargs["env"]


@pytest.fixture
def launchd(monkeypatch):
    """launchd, with the services loaded or not, and every command recorded."""
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr("time.sleep", lambda *_: None)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)    # as `sudo holm …` runs
    from steerholm import machine_macos
    monkeypatch.setattr(machine_macos, "installed", lambda: True)
    monkeypatch.setattr(machine_macos, "_uid", lambda account: 299)
    loaded, commands = set(), []

    def run(command, **kwargs):
        commands.append(command)
        bare = command
        if bare[0] == "pgrep":                  # its processes end with the job
            return MagicMock(returncode=1, stdout="", stderr="")
        if bare[1] == "print":
            up = bare[2][7:] in loaded
            return MagicMock(returncode=0 if up else 113, stdout="\tstate = running\n" if up else "")
        if bare[1] == "bootstrap":
            loaded.add(Path(bare[3]).stem)
        if bare[1] == "bootout":
            loaded.discard(bare[2][7:])
        return MagicMock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", run)
    return loaded, commands


@pytest.mark.skipif(os.name == "nt", reason="the system install's services on macOS")
def test_start_darwin(launchd, monkeypatch):
    loaded, commands = launchd
    monkeypatch.setattr(m.admin, "request", lambda op: None)                    # it answers
    assert "steerholm is running" in runner.invoke(app, ["start"]).output.lower()
    boots = [c for c in commands if "bootstrap" in c]
    assert [Path(c[-1]).stem for c in boots] == ["dev.steerholm.spawner", "dev.steerholm.daemon"]
    commands.clear()
    runner.invoke(app, ["start"])                                   # already running
    assert not [c for c in commands if "bootstrap" in c]


@pytest.mark.skipif(os.name == "nt", reason="the system install's services on macOS")
@pytest.mark.parametrize("command", ["start", "stop"])
@pytest.mark.parametrize("code", [0, 1])
def test_as_a_person_darwin_the_command_runs_again_with_sudo(monkeypatch, command, code):
    # Once, for the whole command: sudo refused (no terminal, Ctrl-C, no
    # rights) is the command's failure, not "Daemon stopped."
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    monkeypatch.setattr("steerholm.machine.binary", lambda: "/usr/local/steerholm/holm")
    monkeypatch.setattr("steerholm.machine_macos.installed", lambda: True)
    run = MagicMock(return_value=MagicMock(returncode=code))
    monkeypatch.setattr("subprocess.run", run)
    result = runner.invoke(app, [command])
    assert [c.args[0] for c in run.call_args_list] == [["sudo", "/usr/local/steerholm/holm", command]]
    assert result.exit_code == code
    assert "daemon st" not in result.output.lower()                 # the elevated run says it


@pytest.mark.skipif(os.name == "nt", reason="the system install's services on macOS")
@pytest.mark.parametrize("command", ["start", "stop"])
def test_without_a_system_install_darwin_it_fails_before_sudo(monkeypatch, command):
    # As systemctl fails for a unit that is not there; not "Daemon stopped."
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    monkeypatch.setattr("steerholm.machine_macos.installed", lambda: False)
    run = MagicMock()
    monkeypatch.setattr("subprocess.run", run)
    result = runner.invoke(app, [command])
    assert result.exit_code == 1 and "No system install" in result.output
    run.assert_not_called()


@pytest.fixture
def windows(monkeypatch, tmp_path):
    """The Windows services, stood in for: what was asked of them, and whether
    this holm runs elevated."""
    import types
    import steerholm
    from steerholm import machine
    done = []
    services = types.SimpleNamespace(
        DAEMON_SERVICE="Steerholm", LOG_HINT=r"C:\ProgramData\Steerholm\logs",
        installed=lambda: True, state=lambda: "running",
        start=lambda: done.append("start"), stop=lambda: done.append("stop"))
    monkeypatch.setitem(sys.modules, "steerholm.machine_windows", services)
    monkeypatch.setattr(steerholm, "machine_windows", services, raising=False)
    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setattr(machine, "is_elevated", lambda: True)
    monkeypatch.setattr(m.admin, "request", lambda op, **a: {})
    monkeypatch.setattr("steerholm.config.system_logs", lambda: tmp_path)
    return services, done


@pytest.mark.parametrize("command, said", [("start", "Steerholm is running"),
                                           ("stop", "Daemon stopped")])
def test_start_and_stop_win32_as_an_administrator(windows, command, said):
    services, done = windows
    result = runner.invoke(app, [command])
    assert result.exit_code == 0 and said in result.output
    assert done == [command]


@pytest.mark.parametrize("command", ["start", "stop"])
def test_start_and_stop_win32_ask_for_an_administrator_for_the_service_step(
        windows, monkeypatch, command):
    from steerholm import machine
    services, done = windows
    monkeypatch.setattr(machine, "is_elevated", lambda: False)
    asked = []
    monkeypatch.setattr(m, "_run_elevated", lambda args: asked.append(args) or 0)
    result = runner.invoke(app, [command])
    assert result.exit_code == 0 and asked == [[command, "--elevated"]] and done == []


def test_start_win32_elevated_is_the_service_step_alone(windows, monkeypatch):
    services, done = windows
    monkeypatch.setattr(m.admin, "request", MagicMock(side_effect=AssertionError("reported")))
    result = runner.invoke(app, ["start", "--elevated"])
    assert result.exit_code == 0 and done == ["start"]


def test_start_win32_refused_elevation_or_failed_says_so(windows, monkeypatch):
    from steerholm import machine
    monkeypatch.setattr(machine, "is_elevated", lambda: False)
    monkeypatch.setattr(m, "_run_elevated", lambda args: 1)
    result = runner.invoke(app, ["start"])
    assert result.exit_code == 1 and "did not start" in result.output


def test_start_win32_says_what_the_elevated_step_failed_with(windows, monkeypatch):
    # The elevated holm's window is hidden: what it failed with comes back
    # through the logs folder.
    from steerholm import machine
    services, done = windows

    def elevated(args):
        def refused():
            raise RuntimeError("The Steerholm service did not start: disabled")
        services.start = refused
        monkeypatch.setattr(machine, "is_elevated", lambda: True)
        code = runner.invoke(app, args).exit_code
        monkeypatch.setattr(machine, "is_elevated", lambda: False)
        return code

    monkeypatch.setattr(machine, "is_elevated", lambda: False)
    monkeypatch.setattr(m, "_run_elevated", elevated)
    result = runner.invoke(app, ["start"])
    assert result.exit_code == 1
    assert "did not start: The Steerholm service did not start: disabled" in " ".join(result.output.split())


def test_start_win32_without_the_system_install_says_so(windows):
    services, done = windows
    services.installed = lambda: False
    result = runner.invoke(app, ["start"])
    assert result.exit_code == 1 and "No system install" in result.output and done == []


def test_start_unsupported(monkeypatch):
    monkeypatch.setattr("sys.platform", "sunos")
    result = runner.invoke(app, ["start"])
    assert result.exit_code == 1
    assert "Unsupported" in result.output


@pytest.mark.skipif(os.name == "nt", reason="the system install's services on macOS")
def test_start_darwin_that_launchd_refuses_says_so(launchd, monkeypatch):
    import subprocess
    run = subprocess.run
    monkeypatch.setattr("subprocess.run", lambda command, **kw: MagicMock(returncode=5)
                        if command[1] == "bootstrap" else run(command, **kw))
    result = runner.invoke(app, ["start"])
    assert result.exit_code == 1 and "launchctl bootstrap failed" in result.output


@pytest.mark.skipif(os.name == "nt", reason="the system install's services on macOS")
def test_stop_darwin(launchd):
    loaded, commands = launchd
    loaded.update({"dev.steerholm.daemon", "dev.steerholm.spawner"})
    assert "stopped" in runner.invoke(app, ["stop"]).output.lower()
    assert [c[-1] for c in commands if "bootout" in c] == [
        "system/dev.steerholm.daemon", "system/dev.steerholm.spawner"]
    assert not loaded


@pytest.mark.skipif(os.name == "nt", reason="the system install's services on macOS")
def test_stop_darwin_that_does_not_stop_says_so(launchd, monkeypatch):
    from steerholm import machine
    launchd[0].update({"dev.steerholm.daemon"})
    monkeypatch.setattr(machine, "runs", lambda uid, binary, command: True)   # never ends
    result = runner.invoke(app, ["stop"])
    assert result.exit_code == 1 and "did not stop" in result.output


def test_stop_unsupported(monkeypatch):
    monkeypatch.setattr("sys.platform", "sunos")
    assert runner.invoke(app, ["stop"]).exit_code == 1


def test_status_answering(monkeypatch):
    monkeypatch.setattr(m.admin, "request", lambda op, **a: {})
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0 and "Daemon is running." in result.output


_SHOWN = {"linux": {"running": "active\n", "restarting": "activating\n", "failed": "failed\n",
                    "stopped": "inactive\n"},
          "darwin": {"running": "\tstate = running\n", "restarting": "\tstate = spawn scheduled\n",
                     "stopped": "\tstate = not running\n"}}


# The same words and LSB exit codes on every OS: 1 failed, 3 not running.
@pytest.mark.skipif(os.name == "nt", reason="the system install's services")
@pytest.mark.parametrize("platform, state, said, code", [
    (p, state, said, code) for p in ("linux", "darwin")
    for state, said, code in (("running", "Daemon is running but not answering.", 1),
                              ("restarting", "Daemon is restarting after a failure.", 1),
                              ("failed", "Daemon has failed.", 1),
                              ("stopped", "Daemon is not running.", 3))
    if state in _SHOWN[p]])
def test_status_when_the_daemon_does_not_answer(daemon_down, monkeypatch, platform, state, said, code):
    monkeypatch.setattr("sys.platform", platform)
    run = MagicMock(return_value=MagicMock(returncode=0, stdout=_SHOWN[platform][state]))
    monkeypatch.setattr("subprocess.run", run)
    result = runner.invoke(app, ["status"])
    assert result.exit_code == code and said in result.output
    if platform == "linux":
        assert run.call_args.args[0] == ["systemctl", "is-active", "steerholm"]  # the system unit


@pytest.mark.parametrize("state, said, code", [
    ("running", "Daemon is running but not answering.", 1),
    ("restarting", "Daemon is restarting after a failure.", 1),
    ("stopped", "Daemon is not running.", 3)])
def test_status_win32_when_the_daemon_does_not_answer(windows, daemon_down, state, said, code):
    services, _ = windows
    services.state = lambda: state
    result = runner.invoke(app, ["status"])
    assert result.exit_code == code and said in result.output


@pytest.mark.parametrize("command", [["start"], ["stop"], ["setup"], ["update", "--yes"]])
def test_the_system_installs_commands_refuse_beside_a_daemon_of_ones_own(command, monkeypatch, tmp_path):
    monkeypatch.setenv("STEERHOLM_CONFIG_DIR", str(tmp_path))
    service = MagicMock()
    for name in ("subprocess.run", "steerholm.main.find_release",
                 "steerholm.main.run_update_installer", "steerholm.main._report_daemon",
                 "os._exit"):
        monkeypatch.setattr(name, service)
    result = runner.invoke(app, command)
    assert result.exit_code == 1
    assert "STEERHOLM_CONFIG_DIR is set" in " ".join(result.output.split())
    service.assert_not_called()


@pytest.mark.parametrize("command", ["start", "stop"])
def test_the_elevated_step_is_not_refused_again(command, monkeypatch, tmp_path):
    # Windows: the UAC child's environment is the account's saved one, which
    # may name a folder the person's session does not; the parent checked.
    monkeypatch.setenv("STEERHOLM_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr("sys.platform", "win32")
    service = MagicMock()
    monkeypatch.setattr(m, "_windows_service", service)
    assert runner.invoke(app, [command, "--elevated"]).exit_code == 0
    service.assert_called_once_with(command, True)


def test_a_data_command_says_the_system_installs_daemon_holds_the_pipe(monkeypatch, tmp_path):
    monkeypatch.setenv("STEERHOLM_CONFIG_DIR", str(tmp_path))

    def request(op, **args):
        raise m.admin.SystemHoldsPipe(m.admin.SYSTEM_HOLDS_PIPE)
    monkeypatch.setattr(m.admin, "request", request)
    result = runner.invoke(app, ["list", "servers"])
    assert result.exit_code == 1
    assert "holds the admin channel" in " ".join(result.output.split())


def test_update_check_runs_beside_a_daemon_of_ones_own(monkeypatch, tmp_path):
    monkeypatch.setenv("STEERHOLM_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr("steerholm.main.find_release",
                        lambda **kw: MagicMock(update_available=False))
    assert runner.invoke(app, ["update", "--check"]).exit_code == 0


def test_status_of_a_daemon_of_ones_own_asks_no_service(monkeypatch, tmp_path):
    monkeypatch.setenv("STEERHOLM_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(m, "_service_state", MagicMock(side_effect=AssertionError))
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 3
    assert "No daemon is serving" in result.output


def test_status_with_the_system_installs_daemon_on_the_pipe(monkeypatch, tmp_path):
    # Windows, STEERHOLM_CONFIG_DIR set: no daemon serves the folder.
    monkeypatch.setenv("STEERHOLM_CONFIG_DIR", str(tmp_path))

    def request(op, **args):
        raise m.admin.SystemHoldsPipe(m.admin.SYSTEM_HOLDS_PIPE)
    monkeypatch.setattr(m.admin, "request", request)
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 3
    assert "holds the admin channel" in " ".join(result.output.split())


def test_status_unsupported(monkeypatch):
    monkeypatch.setattr("sys.platform", "sunos")
    assert runner.invoke(app, ["status"]).exit_code == 1


# ─── serve ──────────────────────────────────────────────────────────


def test_serve_runs_the_daemon_on_the_port_given(monkeypatch):
    ran = {}

    async def run_daemon(host, port):
        ran.update(host=host, port=port)

    monkeypatch.setattr("steerholm.gateway.run_daemon", run_daemon)
    result = runner.invoke(app, ["serve", "--port", "5001"])
    assert result.exit_code == 0
    assert ran == {"host": "127.0.0.1", "port": 5001}


# ─── remaining branches ─────────────────────────────────────────────


def test_root_callback_branches(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)   # as a person
    # completion (resilient parsing) and skip-list commands register nothing.
    for resilient, sub in [(True, "list"), (False, "version"), (False, "serve")]:
        ctx = MagicMock(resilient_parsing=resilient, invoked_subcommand=sub)
        m._root(ctx)
        ctx.call_on_close.assert_not_called()
    # an interactive command registers the update hint.
    ctx = MagicMock(resilient_parsing=False, invoked_subcommand="list")
    m._root(ctx)
    ctx.call_on_close.assert_called_once_with(m._maybe_notify_update)


def test_no_update_hint_as_root(monkeypatch):
    # `sudo holm stop` on macOS keeps HOME: root would make the person's cache root's.
    monkeypatch.delenv("STEERHOLM_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    ctx = MagicMock(resilient_parsing=False, invoked_subcommand="stop")
    m._root(ctx)
    ctx.call_on_close.assert_not_called()


def test_notify_update_falls_back_to_cache_on_fetch_error(tmp_path, monkeypatch):
    from steerholm import config
    monkeypatch.delenv("STEERHOLM_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(m, "_update_cache_path", lambda: tmp_path / "update-check.json")
    (tmp_path / "update-check.json").write_text(json.dumps({"checked_at": 0, "latest": "9.9.9"}))
    monkeypatch.setattr("steerholm.updater.fetch_latest_tag",
                        MagicMock(side_effect=OSError("offline")))
    mock_console = MagicMock()
    monkeypatch.setattr(m, "err_console", mock_console)
    m._maybe_notify_update()
    assert mock_console.print.called  # hints from the cached latest despite the fetch error


def test_no_update_hint_beside_a_daemon_of_ones_own(tmp_path, monkeypatch):
    monkeypatch.delenv("STEERHOLM_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setenv("STEERHOLM_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(m, "_update_cache_path", lambda: tmp_path / "update-check.json")
    (tmp_path / "update-check.json").write_text(json.dumps({"checked_at": 9e12, "latest": "9.9.9"}))
    mock_console = MagicMock()
    monkeypatch.setattr(m, "err_console", mock_console)
    m._maybe_notify_update()
    mock_console.print.assert_not_called()


def test_notify_update_cache_write_failure_is_silent(tmp_path, monkeypatch):
    from steerholm import config
    monkeypatch.delenv("STEERHOLM_NO_UPDATE_CHECK", raising=False)
    not_a_dir = tmp_path / "afile"
    not_a_dir.write_text("x")  # CONFIG_DIR is a file -> cache read + write both fail, swallowed
    monkeypatch.setattr(config, "CONFIG_DIR", not_a_dir)
    monkeypatch.setattr("steerholm.updater.fetch_latest_tag", lambda timeout=2.0: "v9.9.9")
    monkeypatch.setattr(m, "err_console", MagicMock())
    m._maybe_notify_update()  # must not raise


def test_update_check_up_to_date(monkeypatch):
    from steerholm.updater import ReleaseInfo
    info = ReleaseInfo(tag="v0.0.1", update_available=False)
    monkeypatch.setattr("steerholm.main.find_release", MagicMock(return_value=info))
    result = runner.invoke(app, ["update", "--check"])
    assert "up to date" in result.output.lower()


def test_show_server_url_server(cli):
    cli.add_server("api", url="http://localhost:9000/mcp")
    result = runner.invoke(app, ["show", "server", "api"])
    assert "http://localhost:9000/mcp" in result.output


def test_show_server_failed_shows_error(cli, monkeypatch):
    cli.add_server("fs", command="echo")
    monkeypatch.setattr(SteerholmGateway, "server_status",
                        lambda self: {"fs": {"state": "failed", "uptime_seconds": None,
                                        "error": "connection refused", "tools": []}})
    result = runner.invoke(app, ["show", "server", "fs"])
    assert "connection refused" in result.output


# ─── audit log (holm log) ───────────────────────────────────────────

_TS = "2026-08-31T12:04:35.000+00:00"


def _write_events(config_dir, events):
    (config_dir / "events-000001.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n"
    )


def test_log_shows_events_from_the_file(cli, tmp_config_dir):
    # Works with the daemon down (cli fixture reports it down) — reads the file.
    _write_events(tmp_config_dir, [
        {"ts": _TS, "agent": "cursor", "server": "git", "tool": "git_log",
         "decision": "allowed", "reason": None},
        {"ts": _TS, "agent": "cursor", "server": "fs", "tool": "write_file",
         "decision": "denied", "reason": "not allowed"},
    ])
    result = runner.invoke(app, ["log"])
    assert result.exit_code == 0
    for needle in ("cursor", "git_log", "write_file", "allowed", "denied", "12:04:35"):
        assert needle in result.output


def test_log_no_file_reports_empty(cli):
    result = runner.invoke(app, ["log"])
    assert result.exit_code == 0
    assert "No matching activity" in result.output


def test_log_filters_by_agent(cli, tmp_config_dir):
    _write_events(tmp_config_dir, [
        {"ts": _TS, "agent": "a", "tool": "t_a", "decision": "allowed", "server": "s"},
        {"ts": _TS, "agent": "b", "tool": "t_b", "decision": "allowed", "server": "s"},
    ])
    result = runner.invoke(app, ["log", "--agent", "a"])
    assert "t_a" in result.output
    assert "t_b" not in result.output


def test_log_filters_by_decision(cli, tmp_config_dir):
    _write_events(tmp_config_dir, [
        {"ts": _TS, "agent": "a", "tool": "t_ok", "decision": "allowed", "server": "s"},
        {"ts": _TS, "agent": "a", "tool": "t_no", "decision": "denied", "server": "s"},
    ])
    result = runner.invoke(app, ["log", "--status", "denied"])
    assert "t_no" in result.output
    assert "t_ok" not in result.output


def test_log_limit_shows_most_recent(cli, tmp_config_dir):
    _write_events(tmp_config_dir, [
        {"ts": _TS, "agent": "a", "tool": f"t{i}", "decision": "allowed", "server": "s"}
        for i in range(5)
    ])
    result = runner.invoke(app, ["log", "-n", "2"])
    assert "t3" in result.output and "t4" in result.output
    assert "t0" not in result.output


def test_log_bracketed_reason_not_markup(cli, tmp_config_dir):
    # A regex reason like ^[a-z]+ must render literally, not mangle as Rich markup.
    _write_events(tmp_config_dir, [
        {"ts": _TS, "agent": "a", "server": "db", "tool": "query",
         "decision": "denied", "reason": "sql=re:^[a-z]+"},
    ])
    result = runner.invoke(app, ["log"])
    assert result.exit_code == 0
    assert "^[a-z]+" in result.output


def test_log_skips_blank_and_torn_lines(cli, tmp_config_dir):
    # A blank line and a torn final line (crash mid-write) are skipped, not fatal.
    (tmp_config_dir / "events-000001.jsonl").write_text(
        json.dumps({"ts": _TS, "agent": "a", "tool": "good",
                    "decision": "allowed", "server": "s"}) + "\n"
        "\n"                        # blank line
        '{"ts": "2026-08-31T12:0'   # torn JSON, no newline/close
    )
    result = runner.invoke(app, ["log"])
    assert result.exit_code == 0
    assert "good" in result.output


def test_log_skips_non_dict_lines(cli, tmp_config_dir):
    # A valid-JSON non-object line (tamper/corruption) is skipped, not fatal.
    (tmp_config_dir / "events-000001.jsonl").write_text(
        "null\n42\n[1,2]\n"
        + json.dumps({"ts": _TS, "agent": "a", "tool": "good",
                      "decision": "allowed", "server": "s"}) + "\n"
    )
    result = runner.invoke(app, ["log"])
    assert result.exit_code == 0
    assert "good" in result.output


def test_log_tolerates_invalid_utf8(cli, tmp_config_dir):
    # A torn multibyte char (crash mid-write) must not abort the whole read.
    path = tmp_config_dir / "events-000001.jsonl"
    good = json.dumps({"ts": _TS, "agent": "a", "tool": "good",
                       "decision": "allowed", "server": "s"})
    path.write_bytes(good.encode() + b"\n" + b"\xff\xfe not utf-8\n")
    result = runner.invoke(app, ["log"])
    assert result.exit_code == 0
    assert "good" in result.output


def test_log_tolerates_non_string_fields(cli, tmp_config_dir):
    # A corrupted dict with numeric ts/decision must render without crashing.
    (tmp_config_dir / "events-000001.jsonl").write_text(
        json.dumps({"ts": 123, "agent": "a", "tool": "t", "decision": 7, "server": "s"}) + "\n"
    )
    result = runner.invoke(app, ["log"])
    assert result.exit_code == 0


def test_log_negative_limit_rejected(cli):
    result = runner.invoke(app, ["log", "-n", "-5"])
    assert result.exit_code != 0          # typer min=0 rejects it


def test_log_zero_limit_shows_all(cli, tmp_config_dir):
    _write_events(tmp_config_dir, [
        {"ts": _TS, "agent": "a", "tool": f"t{i}", "decision": "allowed", "server": "s"}
        for i in range(3)
    ])
    result = runner.invoke(app, ["log", "-n", "0"])
    assert result.exit_code == 0
    for i in range(3):
        assert f"t{i}" in result.output


def test_log_invalid_decision_rejected(cli):
    result = runner.invoke(app, ["log", "--status", "denyed"])
    assert result.exit_code == 1
    assert "must be one of" in result.output


# ─── holm log --follow (tails the same file) ────────────────────────


# ─── follow: regression tests for the audit-tail review findings ────


def test_event_after_a_torn_line_is_not_swallowed(cli, tmp_config_dir):
    # A crash leaves a line with no newline; the next recorded event must survive.
    from steerholm.events import DecisionEvent, EventLog, now_iso
    path = tmp_config_dir / "events-000001.jsonl"
    path.write_bytes(b'{"ts":"2026-08-3')                # torn by a killed daemon

    EventLog(dir=tmp_config_dir).record(DecisionEvent(
        ts=now_iso(), agent="a", tool="next_real_event", decision="allowed"))

    assert [e["tool"] for e in read_events(tmp_config_dir)] == ["next_real_event"]


# ─── rotation: readers span segments ────────────────────────────────


def _seg(tmp_config_dir, n, tools):
    (tmp_config_dir / f"events-{n:06d}.jsonl").write_text("".join(
        json.dumps({"ts": _TS, "agent": "a", "tool": t, "decision": "allowed", "server": "s"}) + "\n"
        for t in tools))


def test_log_reads_across_segments_in_order(cli, tmp_config_dir):
    _seg(tmp_config_dir, 1, ["old1", "old2"])
    _seg(tmp_config_dir, 2, ["new1"])
    assert [e["tool"] for e in read_events(tmp_config_dir)] == ["old1", "old2", "new1"]



def test_log_limit_spans_a_rotation_boundary(cli, tmp_config_dir):
    _seg(tmp_config_dir, 1, ["a1", "a2"])
    _seg(tmp_config_dir, 2, ["b1", "b2"])
    result = runner.invoke(app, ["log", "-n", "3"])
    assert result.exit_code == 0
    for needle in ("a2", "b1", "b2"):
        assert needle in result.output
    assert "a1" not in result.output          # trimmed by the limit, across files


def test_readers_skip_a_segment_pruned_mid_read(cli, tmp_config_dir, monkeypatch):
    # Rotation can delete a segment while a reader is walking the list.
    _seg(tmp_config_dir, 1, ["gone"])
    _seg(tmp_config_dir, 2, ["kept"])
    real_open = open
    def flaky_open(path, *a, **kw):
        if str(path).endswith("events-000001.jsonl"):
            raise OSError("pruned")
        return real_open(path, *a, **kw)
    monkeypatch.setattr("builtins.open", flaky_open)

    assert [e["tool"] for e in read_events(tmp_config_dir)] == ["kept"]


# ─── show / set config ──────────────────────────────────────────────


def test_show_config_displays_retention(cli):
    result = runner.invoke(app, ["log", "config"])
    assert result.exit_code == 0
    assert "Max files:     5" in result.output
    assert "unlimited" in result.output          # age unset by default


def test_set_config_updates(cli):
    result = runner.invoke(app, ["log", "set", "--max-files", "3", "--max-age-days", "30"])
    assert result.exit_code == 0
    assert "at most 3 files, kept for 30 days" in result.output
    cli.reload()
    audit = cli.config.audit
    assert (audit.max_files, audit.max_age_days) == (3, 30)


def test_log_config_shows_current(cli):
    result = runner.invoke(app, ["log", "config"])
    assert result.exit_code == 0
    assert "Max files:" in result.output and "Max age:" in result.output
    assert "per file" in result.output         # size shown, but not settable
    assert "events-*.jsonl" in result.output   # the actual files, not just a dir





def test_log_set_with_no_options_errors(cli):
    result = runner.invoke(app, ["log", "set"])
    assert result.exit_code == 1
    assert "at least one setting" in result.output


def test_set_config_rejects_invalid(cli):
    result = runner.invoke(app, ["log", "set", "--max-files", "-1"])
    assert result.exit_code == 1
    assert "negative" in result.output


def test_show_config_reflects_a_change(cli):
    runner.invoke(app, ["log", "set", "--max-files", "4"])
    result = runner.invoke(app, ["log", "config"])
    assert "Max files:     4" in result.output
    assert "40 MB" in result.output              # disk ceiling = 10 MB x 4


# ─── update config / set: the machine's update check ────────────────


def test_update_config_shows_the_check_on_by_default(cli):
    result = runner.invoke(app, ["update", "config"])
    assert result.exit_code == 0 and "on (once a day)" in result.output


def test_update_set_turns_it_off_for_the_machine(cli, monkeypatch):
    monkeypatch.setattr("steerholm.updater.find_release",
                        MagicMock(side_effect=AssertionError("not an update")))
    result = runner.invoke(app, ["update", "set", "--check", "off"])
    assert result.exit_code == 0, result.output
    assert cli.config.updates.check is False                     # in the state
    assert "off" in runner.invoke(app, ["update", "config"]).output


def test_update_set_for_a_daemon_of_ones_own_leaves_the_persons_cache(cli, monkeypatch, tmp_path):
    monkeypatch.setenv("STEERHOLM_CONFIG_DIR", str(tmp_path))
    remember = MagicMock()
    monkeypatch.setattr(m, "_remember_update_check", remember)
    assert runner.invoke(app, ["update", "set", "--check", "off"]).exit_code == 0
    remember.assert_not_called()


@pytest.mark.parametrize("value", [None, "no", "false"])
def test_update_set_takes_only_on_or_off(cli, value):
    result = runner.invoke(app, ["update", "set"] + (["--check", value] if value else []))
    assert result.exit_code == 1 and "--check on or --check off" in result.output


def test_the_daemon_takes_only_a_boolean(cli):
    import asyncio
    from conftest import make_gateway
    gateway = make_gateway(cli)
    with pytest.raises(ValueError, match="true or false"):
        asyncio.run(gateway._admin_update_set("uid:0", {"check": "off"}))


class TestTheHintHonoursTheMachine:
    @pytest.fixture
    def hint(self, monkeypatch):
        monkeypatch.delenv("STEERHOLM_NO_UPDATE_CHECK", raising=False)
        console = MagicMock()
        monkeypatch.setattr(m, "err_console", console)
        return console

    def _daemon_says(self, monkeypatch, check):
        def request(op, **args):
            if isinstance(check, Exception):
                raise check
            return {"check": check}
        monkeypatch.setattr(m.admin, "request", request)

    def test_off_looks_nowhere_and_says_nothing(self, hint, monkeypatch):
        self._daemon_says(monkeypatch, False)
        monkeypatch.setattr("steerholm.updater.fetch_latest_tag",
                            MagicMock(side_effect=AssertionError("no network when off")))
        m._maybe_notify_update()
        assert not hint.print.called

    def test_a_hint_already_cached_stops_once_it_is_set_off(self, hint, monkeypatch, tmp_path):
        import json
        import time
        m._update_cache_path().write_text(json.dumps({"checked_at": time.time(), "latest": "9.9.9"}))
        m._remember_update_check(False)
        m._maybe_notify_update()
        assert not hint.print.called

    def test_a_daemon_that_cannot_say_keeps_the_last_known(self, hint, monkeypatch):
        import json
        m._update_cache_path().write_text(json.dumps({"checked_at": 0, "check": False}))
        self._daemon_says(monkeypatch, m.admin.DaemonNotRunning())
        monkeypatch.setattr("steerholm.updater.fetch_latest_tag",
                            MagicMock(side_effect=AssertionError("no network when off")))
        m._maybe_notify_update()
        assert not hint.print.called

    def test_on_checks(self, hint, monkeypatch):
        self._daemon_says(monkeypatch, True)
        monkeypatch.setattr("steerholm.updater.fetch_latest_tag", lambda timeout=2.0: "v9.9.9")
        m._maybe_notify_update()
        assert "9.9.9" in hint.print.call_args[0][0]


# ─── log --agent accepts a name or an id ────────────────────────────


_AG1, _AG2 = "agt_1111111111111111", "agt_2222222222222222"


def _recreated_name_events(tmp_config_dir):
    # The same name used by two different principals (removed and re-added).
    _write_events(tmp_config_dir, [
        {"ts": _TS, "agent": "cursor", "agent_id": _AG1, "tool": "first_life",
         "decision": "allowed", "server": "s"},
        {"ts": _TS, "agent": "cursor", "agent_id": _AG2, "tool": "second_life",
         "decision": "allowed", "server": "s"},
        {"ts": _TS, "agent": "other", "agent_id": "agt_3", "tool": "unrelated",
         "decision": "allowed", "server": "s"},
    ])


def test_log_filters_by_agent_id(cli, tmp_config_dir):
    _recreated_name_events(tmp_config_dir)
    result = runner.invoke(app, ["log", "--agent", _AG2])
    assert result.exit_code == 0
    assert "second_life" in result.output
    assert "first_life" not in result.output      # the id isolates one principal
    assert "unrelated" not in result.output


def test_log_filters_by_agent_name_still_works(cli, tmp_config_dir):
    _recreated_name_events(tmp_config_dir)
    result = runner.invoke(app, ["log", "--agent", "cursor"])
    assert result.exit_code == 0
    assert "first_life" in result.output and "second_life" in result.output
    assert "unrelated" not in result.output


def test_log_warns_when_a_name_covers_two_agents(cli, tmp_config_dir):
    _recreated_name_events(tmp_config_dir)
    result = runner.invoke(app, ["log", "--agent", "cursor"])
    assert "2 different agents have used the name" in result.output
    assert _AG1 in result.output and _AG2 in result.output


def test_log_does_not_warn_for_an_unambiguous_name(cli, tmp_config_dir):
    _recreated_name_events(tmp_config_dir)
    result = runner.invoke(app, ["log", "--agent", "other"])
    assert "different agents" not in result.output


def test_log_does_not_warn_when_an_id_is_missing(cli, tmp_config_dir):
    # A missing agent_id means the agent was already removed when the call was
    # adjudicated — not a second principal, so it must not trigger the warning.
    _write_events(tmp_config_dir, [
        {"ts": _TS, "agent": "cursor", "tool": "no_id", "decision": "allowed", "server": "s"},
        {"ts": _TS, "agent": "cursor", "agent_id": _AG1, "tool": "with_id",
         "decision": "allowed", "server": "s"},
    ])
    result = runner.invoke(app, ["log", "--agent", "cursor"])
    assert "different agents" not in result.output


# ─── log --server / --tool filters ──────────────────────────────────


def _mixed_events(tmp_config_dir):
    _write_events(tmp_config_dir, [
        {"ts": _TS, "agent": "a", "server": "git", "tool": "git_log",
         "decision": "allowed"},
        {"ts": _TS, "agent": "a", "server": "git", "tool": "git_push",
         "decision": "denied", "reason": "not allowed"},
        {"ts": _TS, "agent": "b", "server": "postgres", "tool": "postgres-execute-sql",
         "decision": "denied", "reason": "sql policy"},
    ])


def test_log_filters_by_server(cli, tmp_config_dir):
    _mixed_events(tmp_config_dir)
    result = runner.invoke(app, ["log", "--server", "git"])
    assert result.exit_code == 0
    assert "git_log" in result.output and "git_push" in result.output
    assert "postgres-execute-sql" not in result.output



def test_log_filters_combine(cli, tmp_config_dir):
    # The useful question: what was refused on this server?
    _mixed_events(tmp_config_dir)
    result = runner.invoke(app, ["log", "--server", "git", "--status", "denied"])
    assert result.exit_code == 0
    assert "git_push" in result.output
    assert "git_log" not in result.output            # allowed, filtered out
    assert "postgres-execute-sql" not in result.output   # other server


def test_log_unknown_server_reports_no_activity(cli, tmp_config_dir):
    _mixed_events(tmp_config_dir)
    result = runner.invoke(app, ["log", "--server", "nope"])
    assert result.exit_code == 0
    assert "No matching activity" in result.output





def test_log_rejects_group_options_before_a_subcommand(cli):
    # These belong to `holm log`; silently dropping them would mislead.
    result = runner.invoke(app, ["log", "-n", "5", "config"])
    assert result.exit_code == 1
    assert "--number" in result.output and "holm log config" in result.output


def test_log_rejects_multiple_group_options_before_a_subcommand(cli):
    result = runner.invoke(app, ["log", "--status", "denied", "-f", "set", "--max-files", "3"])
    assert result.exit_code == 1
    assert "--status" in result.output and "--follow" in result.output


def test_log_subcommand_without_group_options_is_fine(cli):
    assert runner.invoke(app, ["log", "config"]).exit_code == 0



# ─── server ids ─────────────────────────────────────────────────────


_SRV1, _SRV2 = "srv_1111111111111111", "srv_2222222222222222"


def _reused_server_events(tmp_config_dir):
    _write_events(tmp_config_dir, [
        {"ts": _TS, "agent": "a", "server": "git", "server_id": _SRV1,
         "tool": "first_server", "decision": "allowed"},
        {"ts": _TS, "agent": "a", "server": "git", "server_id": _SRV2,
         "tool": "second_server", "decision": "allowed"},
        {"ts": _TS, "agent": "a", "server": "db", "server_id": "srv_3",
         "tool": "unrelated", "decision": "allowed"},
    ])


def test_log_filters_by_server_id(cli, tmp_config_dir):
    _reused_server_events(tmp_config_dir)
    result = runner.invoke(app, ["log", "--server", _SRV2])
    assert result.exit_code == 0
    assert "second_server" in result.output
    assert "first_server" not in result.output and "unrelated" not in result.output


def test_log_filters_by_server_name_still_works(cli, tmp_config_dir):
    _reused_server_events(tmp_config_dir)
    result = runner.invoke(app, ["log", "--server", "git"])
    assert "first_server" in result.output and "second_server" in result.output
    assert "unrelated" not in result.output


def test_log_warns_when_a_server_name_covers_two_servers(cli, tmp_config_dir):
    _reused_server_events(tmp_config_dir)
    result = runner.invoke(app, ["log", "--server", "git"])
    assert result.exit_code == 0
    assert "2 different servers have used the name" in result.output
    assert _SRV1 in result.output and _SRV2 in result.output


def test_log_does_not_warn_for_an_unambiguous_server(cli, tmp_config_dir):
    _reused_server_events(tmp_config_dir)
    result = runner.invoke(app, ["log", "--server", "db"])
    assert result.exit_code == 0
    assert "different servers" not in result.output


def test_show_server_prints_its_id(cli):
    cli.add_server("git", command="echo")
    result = runner.invoke(app, ["show", "server", "git"])
    assert result.exit_code == 0
    assert cli.get_server("git").id in result.output


# ─── modify server ──────────────────────────────────────────────────


def test_modify_server_reports_the_change_and_the_restart(cli, monkeypatch):
    cli.add_server("git", command="old", env={"A": "1"})
    result = runner.invoke(app, ["modify", "server", "git",
                                 "--command", "new", "--env", "B=2", "--unset", "A"])
    assert result.exit_code == 0
    assert "old -> new" in result.output
    assert "-A" in result.output and "+B" in result.output
    assert cli.get_server("git").env == {"B": "2"}
    assert "Daemon is starting: git" in result.output   # the daemon restarts it


def test_modify_server_keeps_the_id(cli, monkeypatch):
    cli.add_server("git", command="old")
    sid = cli.get_server("git").id
    runner.invoke(app, ["modify", "server", "git", "--command", "new"])
    assert cli.get_server("git").id == sid


def test_modify_server_warns_before_a_transport_switch(cli, monkeypatch):
    cli.add_server("git", command="uvx x", env={"A": "1", "B": "2"})
    result = runner.invoke(app, ["modify", "server", "git", "--url", "http://x/mcp"])
    assert result.exit_code == 0
    assert "dropped its launch command and 2 env vars" in result.output
    assert cli.get_server("git").env == {}


def test_modify_server_warns_switching_back_to_a_command(cli, monkeypatch):
    cli.add_server("api", url="http://x/mcp")
    result = runner.invoke(app, ["modify", "server", "api", "--command", "uvx x"])
    assert "dropped its URL" in result.output


def test_modify_server_names_the_agents_still_granted(cli, monkeypatch):
    cli.add_server("git", command="old")
    cli.add_agent("coder")
    cli.grant_permission("coder", "git", tool="git_log")
    result = runner.invoke(app, ["modify", "server", "git", "--command", "new"])
    # Repointing a server keeps every grant, so say whose trust just moved.
    assert "1 agent still has grants on 'git': coder" in result.output


def test_modify_server_silent_about_grants_when_there_are_none(cli, monkeypatch):
    cli.add_server("git", command="old")
    result = runner.invoke(app, ["modify", "server", "git", "--command", "new"])
    assert "grants on" not in result.output


def test_modify_server_requires_a_change(cli):
    cli.add_server("git", command="old")
    result = runner.invoke(app, ["modify", "server", "git"])
    assert result.exit_code == 1
    assert "at least one change" in result.output


def test_modify_server_unknown_name_errors(cli):
    result = runner.invoke(app, ["modify", "server", "ghost", "--command", "x"])
    assert result.exit_code == 1
    assert "not found" in result.output


def test_modify_server_rejects_bad_env_name(cli):
    cli.add_server("db", command="x")
    result = runner.invoke(app, ["modify", "server", "db", "--env", "BAD NAME=1"])
    assert result.exit_code == 1
    assert "Invalid environment variable name" in result.output


def test_modify_server_bracketed_values_are_escaped(cli, monkeypatch):
    cli.add_server("git", command="old")
    result = runner.invoke(app, ["modify", "server", "git", "--command", "serve [core]"])
    assert result.exit_code == 0
    assert "serve [core]" in result.output      # rendered literally, not as markup


def test_remove_server_reports_revoked_grants(cli, monkeypatch):
    cli.add_server("git", command="x")
    cli.add_agent("coder")
    cli.grant_permission("coder", "git", tool="git_log")
    server_id = cli._server_id("git")
    result = runner.invoke(app, ["remove", "server", "git"])
    assert result.exit_code == 0
    assert "Also revoked grants on 'git' for 1 agent: coder" in result.output
    # Keyed by id, so asserting on the name would be vacuous.
    assert server_id not in cli.load_policy("coder").permissions


def test_remove_server_silent_when_no_grants(cli, monkeypatch):
    cli.add_server("git", command="x")
    result = runner.invoke(app, ["remove", "server", "git"])
    assert result.exit_code == 0
    assert "Also revoked" not in result.output


def test_serve_upgrades_data_that_is_behind_then_serves(cli, monkeypatch):
    import json
    import steerholm.config as _c
    from steerholm import migrations

    migrations.MigrationStore(_c.CONFIG_DIR).version_file.unlink()
    _c.CONFIG_FILE.write_text(json.dumps({"servers": {}, "agents": {}}))
    served = []

    async def serve(gateway, host, port):
        served.append(migrations.resolve_version(migrations.MigrationStore(_c.CONFIG_DIR)))

    monkeypatch.setattr("steerholm.gateway.SteerholmGateway.serve", serve)
    result = runner.invoke(app, ["serve"])

    assert result.exit_code == 0, result.output
    assert served == [migrations.CURRENT_VERSION]   # upgraded before it served


class TestInstallersInvokeRealCommands:
    """The installers name CLI subcommands as strings in two other languages.

    Nothing links them to the Python, so a command they call that was renamed or
    dropped would fail mid-install, after the binary was swapped and the daemon
    stopped — the worst moment to find out.
    """

    def _scripts(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[2] / "scripts"
        return root / "install.sh", root / "install.ps1"

    def _names(self):
        import typer
        cmd = typer.main.get_command(app)
        return set(cmd.commands)

    def test_every_subcommand_the_unix_installer_calls_exists(self):
        import re

        sh = self._scripts()[0].read_text()
        # [^\S\n] not \s: the latter spans the newline and grabs the first word
        # of the following line.
        called = set(re.findall(r'(?:\$HOLM_BIN|\$\{INSTALL_DIR\}/holm)"?[^\S\n]+([a-z-]+)', sh))
        missing = called - self._names()
        assert not missing, f"install.sh calls commands that do not exist: {missing}"

    def test_every_subcommand_the_windows_installer_calls_exists(self):
        import re

        ps1 = self._scripts()[1].read_text()
        called = set(re.findall(r'&[^\S\n]+\$holm[^\S\n]+([a-z-]+)', ps1))
        assert called, "install.ps1 calls no holm command this test can see"
        missing = called - self._names()
        assert not missing, f"install.ps1 calls commands that do not exist: {missing}"

@pytest.mark.skipif(sys.platform == "win32", reason="install.sh is the Unix installer")
class TestInstallerUndoesAnOldBinarysLibraryPath:
    """`holm update` from 0.1.0 / 0.1.1 runs install.sh with its PyInstaller
    LD_LIBRARY_PATH, which made the installer's curl load the bundled OpenSSL and
    fail on Ubuntu 26.04. Those binaries cannot be changed; the script can."""

    def _run_preamble(self, env):
        import os
        import shutil
        import subprocess
        from pathlib import Path

        if shutil.which("bash") is None:
            pytest.skip("needs bash")
        sh = (Path(__file__).resolve().parents[2] / "scripts" / "install.sh").read_text()
        preamble = sh[:sh.index("\nRELEASES=")]
        probe = preamble + ('\nprintf "%s|%s|%s" "${LD_LIBRARY_PATH-unset}" '
                            '"${LD_LIBRARY_PATH_ORIG-unset}" "$(env | grep -c ^_PYI_)"\n')
        base = {k: v for k, v in os.environ.items()
                if not k.startswith(("LD_LIBRARY_PATH", "_PYI_"))}
        return subprocess.run(["bash", "-c", probe], env={**base, **env},
                              capture_output=True, text=True, check=True).stdout

    def test_restores_the_users_value(self):
        out = self._run_preamble({"LD_LIBRARY_PATH": "/tmp/_MEIabc:/opt/lib",
                                  "LD_LIBRARY_PATH_ORIG": "/opt/lib"})
        assert out == "/opt/lib|unset|0"

    def test_drops_it_when_the_user_had_none(self):
        assert self._run_preamble({"LD_LIBRARY_PATH": "/tmp/_MEIabc"}) == "unset|unset|0"

    def test_leaves_a_users_own_value_alone(self):
        # Run by hand, the script must not strip a path the user set.
        assert self._run_preamble({"LD_LIBRARY_PATH": "/opt/lib"}) == "/opt/lib|unset|0"

    def test_drops_pyinstallers_bookkeeping(self):
        # With it, a new `holm` started from the installer reuses the old
        # build's unpacked libraries and crashes.
        out = self._run_preamble({"_PYI_APPLICATION_HOME_DIR": "/tmp/_MEIabc",
                                  "_PYI_ARCHIVE_FILE": "/home/u/.local/bin/holm",
                                  "_PYI_PARENT_PROCESS_LEVEL": "1",
                                  "_PYI_LINUX_PROCESS_NAME": "holm"})
        assert out.endswith("|0")


def _as_uid(stubs, uid):
    """`id -u` says `uid` to the installer: Linux runs it as root."""
    (stubs / "id").write_text(f'#!/bin/sh\n[ "$1" = -u ] && {{ echo {uid}; exit 0; }}\nexec /usr/bin/id "$@"\n')
    (stubs / "id").chmod(0o755)


@pytest.mark.skipif(sys.platform == "win32", reason="install.sh is the Unix installer")
class TestInstallerEndsAnOldUpdater:
    """`holm update` from 0.1.0 / 0.1.1 reads its modules from the very binary
    the installer replaces, so its next import after the swap died with
    zlib.error. The installer ends it once the new binary is in place."""

    def _run(self, tmp_path, *, inherited_archive=None, fail_after_swap=False):
        import os
        import shutil
        import subprocess
        import tarfile
        from pathlib import Path

        home = tmp_path / "home"
        bindir = home / ".local" / "bin"
        bindir.mkdir(parents=True)
        (bindir / "holm").write_text("the old binary")
        # The service manager and the port probe, stubbed: run for real they
        # would stop and restart a developer's own Steerholm daemon.
        stubs = tmp_path / "stubs"
        stubs.mkdir()
        for name, code in {"systemctl": 0, "launchctl": 0, "curl": 7,
                           # Linux: the installer runs itself again through sudo;
                           # what that run does is the e2e job's.
                           "sudo": 1 if fail_after_swap else 0}.items():
            (stubs / name).write_text(f"#!/bin/sh\nexit {code}\n")
            (stubs / name).chmod(0o755)
        _as_uid(stubs, 1000)
        # The new binary: the installer itself never runs it.
        new = tmp_path / "pkg" / "holm"
        new.parent.mkdir()
        new.write_text("#!/bin/sh\nexit 0\n")
        new.chmod(0o755)
        archive = tmp_path / "new.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(new, arcname="holm")
        # The updater runs the installer from its own temporary directory.
        update_dir = tmp_path / "steerholm-update-abc123"
        update_dir.mkdir()
        shutil.copy(Path(__file__).resolve().parents[2] / "scripts" / "install.sh", update_dir)

        env = {k: v for k, v in os.environ.items() if not k.startswith("_PYI_")}
        # The old updater passes the version it is installing.
        env.update(HOME=str(home), PATH=f"{stubs}:{env['PATH']}",
                   STEERHOLM_LOCAL_ARCHIVE=str(archive), STEERHOLM_VERSION="v9.9.9")
        if fail_after_swap:
            # Registering the service needs these directories; a file in the way
            # makes the install fail after the binary was swapped.
            (home / ".config").write_text("in the way")
            (home / "Library").write_text("in the way")
        else:
            env["STEERHOLM_NO_SERVICE"] = "1"
        if inherited_archive is not None:
            env["_PYI_ARCHIVE_FILE"] = str(inherited_archive(bindir))
        # Stands in for the updater: waits for the installer, then carries on.
        parent = subprocess.run(
            ["bash", "-c", f'bash "{update_dir / "install.sh"}"; echo UPDATER-CARRIED-ON'],
            env=env, capture_output=True, text=True, timeout=120)
        return parent, update_dir

    def test_ends_the_old_updater_once_the_new_binary_is_in_place(self, tmp_path):
        import signal
        parent, update_dir = self._run(tmp_path, inherited_archive=lambda b: b / "holm")
        assert parent.returncode == -signal.SIGTERM
        assert "UPDATER-CARRIED-ON" not in parent.stdout
        assert "Updated Steerholm to v9.9.9." in parent.stdout
        assert not update_dir.exists()       # it holds the installer; the updater cannot remove it

    def test_ends_it_too_when_the_install_fails_after_the_swap(self, tmp_path):
        # Its error report would be an import from the replaced file as well.
        import signal
        parent, _ = self._run(tmp_path, inherited_archive=lambda b: b / "holm", fail_after_swap=True)
        assert parent.returncode == -signal.SIGTERM
        assert "UPDATER-CARRIED-ON" not in parent.stdout
        assert "Updated Steerholm to" not in parent.stdout

    def test_leaves_alone_an_installer_not_run_by_an_old_updater(self, tmp_path):
        # Run by hand, or by 0.1.2 and later, which pass no PyInstaller variables.
        parent, update_dir = self._run(tmp_path)
        assert parent.returncode == 0
        assert "UPDATER-CARRIED-ON" in parent.stdout
        assert "Updated Steerholm to" not in parent.stdout
        assert update_dir.exists()

    def test_leaves_alone_a_parent_reading_some_other_file(self, tmp_path):
        parent, _ = self._run(tmp_path, inherited_archive=lambda b: b.parent / "elsewhere")
        assert parent.returncode == 0
        assert "UPDATER-CARRIED-ON" in parent.stdout


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux's system install")
def test_the_installer_asks_for_sudo_passing_on_what_it_reads(tmp_path):
    import os
    import subprocess
    from pathlib import Path
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    calls = tmp_path / "sudo-calls"
    (stubs / "sudo").write_text(f'#!/bin/sh\necho "$@" > "{calls}"\n')
    (stubs / "sudo").chmod(0o755)
    _as_uid(stubs, 1000)
    script = Path(__file__).resolve().parents[2] / "scripts" / "install.sh"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("_PYI_", "STEERHOLM_"))}
    env.update(HOME=str(tmp_path), PATH=f"{stubs}:{env['PATH']}",
               STEERHOLM_LOCAL_ARCHIVE="/tmp/a.tgz", STEERHOLM_VERSION="v9.9.9")
    result = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert calls.read_text().split() == ["env", "STEERHOLM_LOCAL_ARCHIVE=/tmp/a.tgz",
                                         "STEERHOLM_VERSION=v9.9.9", "bash", str(script)]


# Versions in holm's order (updater._version_key), each pair checked against
# is_newer: the install scripts order them the same way.
_ORDERED_VERSIONS = ["0.1.0", "0.1.2", "0.1.09", "v0.1.2", "0.1.2+dev", "0.1.3", "0.2.0-alpha.1",
                     "0.2.0-beta.3", "0.2.0-rc.1", "0.2.0-rc.1+dev", "0.2.0-rc.2",
                     "0.2.0-rc.10", "0.2.0", "0.2.0+dev", "0.10.0", "1.0.0"]


def _older_pairs():
    from steerholm.updater import is_newer
    return {(a, b): is_newer(b, a) for a in _ORDERED_VERSIONS for b in _ORDERED_VERSIONS}


@pytest.mark.skipif(sys.platform == "win32", reason="the Unix installer")
def test_the_unix_installer_orders_versions_as_holm_does(tmp_path):
    import re
    import subprocess
    from pathlib import Path
    source = (Path(__file__).resolve().parents[2] / "scripts" / "install.sh").read_text()
    function = re.search(r"^is_older\(\) \{\n.*?^\}\n", source, re.M | re.S).group(0)
    pairs = _older_pairs()
    lines = "".join(f'is_older {a} {b} && echo "{a} {b} 1" || echo "{a} {b} 0"\n' for a, b in pairs)
    lines += 'is_older 0.2.0 garbage && echo "garbage 1" || echo "garbage 0"\n'
    lines += 'is_older garbage 0.2.0 && echo "garbage 1" || echo "garbage 0"\n'
    result = subprocess.run(["bash", "-c", function + lines], capture_output=True, text=True, timeout=60)
    got = dict(((a, b), r == "1") for a, b, r in (l.split() for l in result.stdout.splitlines()[:-2]))
    assert got == pairs
    assert result.stdout.splitlines()[-2:] == ["garbage 0"] * 2     # unreadable: not older


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows installer")
def test_the_windows_installer_orders_versions_as_holm_does():
    import re
    import subprocess
    from pathlib import Path
    source = (Path(__file__).resolve().parents[2] / "scripts" / "install.ps1").read_text()
    functions = re.search(r"^function Get-VersionKey.*?^function Test-Administrator", source,
                          re.M | re.S).group(0).rsplit("function Test-Administrator", 1)[0]
    pairs = _older_pairs()
    lines = "".join(f"'{a} {b} ' + [int](Test-Older '{a}' '{b}')\n" for a, b in pairs)
    lines += "'garbage ' + [int](Test-Older '0.2.0' 'garbage')\n"
    lines += "'garbage ' + [int](Test-Older 'garbage' '0.2.0')\n"
    result = subprocess.run(["powershell", "-NoProfile", "-Command", functions + lines],
                            capture_output=True, text=True, timeout=120)
    out = result.stdout.splitlines()
    got = dict(((a, b), r == "1") for a, b, r in (l.split() for l in out[:-2]))
    assert got == pairs, result.stderr
    assert [l.split() for l in out[-2:]] == [["garbage", "0"]] * 2     # unreadable: not older


@pytest.mark.skipif(not sys.platform.startswith("linux") or platform.machine() != "x86_64",
                    reason="Linux's system install (x64: its archive is named for it)")
def test_the_installer_run_again_never_goes_back_to_an_older_version(tmp_path):
    # Over an installed Steerholm, whoever runs it: a newer version or the same
    # one installs, an older one is refused. A copy, pointed at a system install
    # of the test's own; the latest is looked up as
    # TestUnixInstallerFindsTheLatestRelease does, and every download fails, so
    # a run that gets past the check stops right after it.
    import os
    import subprocess
    from pathlib import Path
    system_bin = tmp_path / "steerholm" / "holm"
    system_bin.parent.mkdir()
    script = tmp_path / "install.sh"
    source = (Path(__file__).resolve().parents[2] / "scripts" / "install.sh").read_text()
    pointed = source.replace('SYSTEM_BIN="/usr/local/steerholm/holm"', f'SYSTEM_BIN="{system_bin}"')
    assert pointed != source         # else it would read the machine's own install
    script.write_text(pointed)
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    curl_log = tmp_path / "curl.log"
    (stubs / "curl").write_text(f'#!/bin/sh\necho "$*" >> "{curl_log}"\n' + TestUnixInstallerFindsTheLatestRelease._LEADS_TO.format(
        "https://github.com/steerholm/steerholm/releases/download/v0.2.0/checksums.txt"))
    (stubs / "curl").chmod(0o755)
    _as_uid(stubs, 0)                # as root, as the system install runs

    def run(installed, **extra):
        if installed is None:
            system_bin.unlink(missing_ok=True)
        else:
            body = f"echo {installed}" if installed else "exit 3"
            system_bin.write_text(f"#!/bin/sh\n{body}\n")
            system_bin.chmod(0o755)
        curl_log.unlink(missing_ok=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("_PYI_", "STEERHOLM_"))}
        env.update(HOME=str(tmp_path / "home"), PATH=f"{stubs}:{env['PATH']}", **extra)
        result = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=60)
        downloads = curl_log.read_text() if curl_log.exists() else ""
        return result.stdout + result.stderr, downloads

    archive = "v0.2.0/steerholm-linux-x64.tar.gz"
    # Newer than v0.2.0, named or the latest: refused before anything is downloaded.
    for installed, extra in (("0.3.0", {"STEERHOLM_VERSION": "v0.2.0"}),
                             ("0.2.0+dev", {"STEERHOLM_VERSION": "0.2.0"}),
                             ("0.3.0", {})):
        out, downloads = run(installed, **extra)
        assert (f"v0.2.0 is older than the installed {installed}, and Steerholm does not go "
                "back to an older version.") in out
        assert archive not in downloads
    # Older, the same, one whose version can't be read, or none installed:
    # past the check, to the download.
    for installed, extra in (("0.1.2", {"STEERHOLM_VERSION": "v0.2.0"}), ("0.2.0-rc.1", {}),
                             ("0.2.0", {"STEERHOLM_VERSION": "v0.2.0"}), ("0.2.0", {}),
                             ("", {}), (None, {})):
        out, downloads = run(installed, **extra)
        assert "older than the installed" not in out
        assert archive in downloads
    # An archive given by hand is not checked.
    out, _ = run("0.3.0", STEERHOLM_LOCAL_ARCHIVE=str(tmp_path / "missing.tar.gz"))
    assert "older than the installed" not in out and "Local archive not found" in out


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux's system install")
def test_the_installer_piped_unelevated_says_to_use_sudo(tmp_path):
    import os
    import subprocess
    from pathlib import Path
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    _as_uid(stubs, 1000)
    script = Path(__file__).resolve().parents[2] / "scripts" / "install.sh"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("_PYI_", "STEERHOLM_"))}
    env.update(HOME=str(tmp_path), PATH=f"{stubs}:{env['PATH']}")
    result = subprocess.run(["bash"], stdin=open(script), env=env, capture_output=True,
                            text=True, timeout=60)
    assert result.returncode != 0 and "| sudo bash" in result.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="install.sh is the Unix installer")
def test_the_installer_refuses_a_download_it_cannot_verify(tmp_path):
    # Every release publishes checksums.txt; failing to get it means the
    # download cannot be checked, and nothing may be stopped or installed.
    import os
    import subprocess
    from pathlib import Path

    home = tmp_path / "home"
    bindir = home / ".local" / "bin"
    bindir.mkdir(parents=True)
    (bindir / "holm").write_text("the installed binary")
    calls = tmp_path / "service-calls"
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    # curl serves the archive and fails the checksums, as a blocked or failed
    # request would.
    (stubs / "curl").write_text(
        '#!/bin/sh\n'
        'case "$*" in *checksums.txt*) exit 22 ;; esac\n'
        'while [ "$#" -gt 1 ]; do [ "$1" = "-o" ] && echo archive > "$2"; shift; done\n')
    for name in ("systemctl", "launchctl"):
        (stubs / name).write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\n')
    _as_uid(stubs, 0)                # Linux: as root, as the system install runs
    for f in stubs.iterdir():
        f.chmod(0o755)

    env = {k: v for k, v in os.environ.items() if not k.startswith("_PYI_")}
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    env.update(HOME=str(home), PATH=f"{stubs}:{env['PATH']}", STEERHOLM_VERSION="v9.9.9",
               TMPDIR=str(tmp))
    script = Path(__file__).resolve().parents[2] / "scripts" / "install.sh"
    result = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=60)

    out = result.stdout + result.stderr
    assert result.returncode != 0
    assert "cannot be verified. Nothing was installed" in out
    assert (bindir / "holm").read_text() == "the installed binary"
    assert not calls.exists()          # the daemon was never stopped
    assert not list(tmp.iterdir())     # nor the downloaded archive left behind


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows installer, run as an administrator")
class TestWindowsInstallerFailures:
    """install.ps1 is run two ways: as a file by `holm update`, whose exit code
    the updater reads, and as `irm ... | iex` inside the user's own session,
    where `exit` closed their window — and the error with it."""

    def _pwsh(self, tmp_path, command):
        import os
        import shutil
        import subprocess
        pwsh = shutil.which("pwsh")
        if pwsh is None:
            pytest.skip("needs PowerShell (pwsh)")
        env = {k: v for k, v in os.environ.items() if not k.startswith("_PYI_")}
        # Fails at the first check, before any daemon or install is touched.
        env.update(LOCALAPPDATA=str(tmp_path / "local"), APPDATA=str(tmp_path / "roaming"),
                   STEERHOLM_LOCAL_ARCHIVE=str(tmp_path / "missing.zip"))
        return subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-Command", command],
                              env=env, capture_output=True, text=True, timeout=120)

    def _script(self):
        from pathlib import Path
        return Path(__file__).resolve().parents[2] / "scripts" / "install.ps1"

    def test_run_as_a_file_it_exits_with_the_failure(self, tmp_path):
        result = self._pwsh(tmp_path, f"& '{self._script()}'; exit $LASTEXITCODE")
        assert result.returncode == 1
        assert "Local archive not found" in result.stdout

    def test_run_through_iex_it_leaves_the_session_open(self, tmp_path):
        result = self._pwsh(
            tmp_path,
            f"Get-Content -Raw '{self._script()}' | Invoke-Expression; "
            "'session still open, exit code ' + $LASTEXITCODE")
        assert "Local archive not found" in result.stdout
        assert "session still open, exit code 1" in result.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="install.sh is the Unix installer")
class TestUnixInstallerFindsTheLatestRelease:
    """The latest release is named by where
    releases.steerholm.ai/download/latest/checksums.txt leads: GitHub sends it
    to the same file under the release's tag. A stand-in curl answers for the
    network."""

    def _run(self, tmp_path, curl_script):
        import os
        import subprocess
        from pathlib import Path
        stubs = tmp_path / "stubs"
        stubs.mkdir()
        # Every call's arguments go to curl.log, so a test can see what was asked for.
        (stubs / "curl").write_text(f'#!/bin/sh\necho "$*" >> "{tmp_path}/curl.log"\n' + curl_script)
        (stubs / "curl").chmod(0o755)
        _as_uid(stubs, 0)            # Linux: as root, as the system install runs
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("_PYI_") and k != "STEERHOLM_VERSION"}
        env.update(HOME=str(tmp_path / "home"), PATH=f"{stubs}:{env['PATH']}")
        script = Path(__file__).resolve().parents[2] / "scripts" / "install.sh"
        result = subprocess.run(["bash", str(script)], env=env,
                                capture_output=True, text=True, timeout=60)
        return result.returncode, result.stdout + result.stderr

    # Asked where an address redirects to (-w), it answers as the releases
    # host and GitHub do, with the last hop given; any download fails, so the
    # run stops right after the lookup.
    _LEADS_TO = ('case "$*" in\n'
                 '  *redirect_url*/download/latest/checksums.txt*) '
                 'printf %s "https://github.com/steerholm/steerholm/releases/latest/download/checksums.txt"; exit 0 ;;\n'
                 '  *redirect_url*/releases/latest/download/checksums.txt*) printf %s "{0}"; exit 0 ;;\n'
                 '  *redirect_url*) exit 0 ;;\n'
                 'esac\n'
                 'exit 22\n')

    def test_the_tag_is_read_from_where_latest_leads(self, tmp_path):
        rc, out = self._run(tmp_path, self._LEADS_TO.format(
            "https://github.com/steerholm/steerholm/releases/download/v9.9.9/checksums.txt"))
        assert rc != 0
        assert "Downloading v9.9.9" in out
        assert "for v9.9.9" in out
        asked = (tmp_path / "curl.log").read_text()
        # Both through the releases host: the lookup, then the release's file.
        assert "https://releases.steerholm.ai/download/latest/checksums.txt" in asked
        assert "https://releases.steerholm.ai/download/v9.9.9/steerholm-" in asked
        # Once an address names the tag, it is not asked for.
        assert "https://github.com/steerholm/steerholm/releases/download/v9.9.9/checksums.txt" not in asked

    def test_an_address_without_a_tag_is_refused(self, tmp_path):
        rc, out = self._run(tmp_path, self._LEADS_TO.format("https://github.com/steerholm/steerholm/releases"))
        assert rc != 0
        assert "Could not determine the latest release." in out
        assert "Downloading" not in out

    def test_an_unreachable_site_says_so(self, tmp_path):
        rc, out = self._run(tmp_path, 'echo "curl: (6) Could not resolve host" >&2\nexit 6\n')
        assert rc != 0
        assert "Could not reach https://releases.steerholm.ai to find the latest release" in out


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows installer, run as an administrator")
@pytest.mark.parametrize("tagged_file", [200, 429])
def test_windows_installer_reads_the_tag_from_where_latest_leads(tmp_path, tagged_file):
    # A local site stands in for releases.steerholm.ai and GitHub: the latest
    # checksums.txt redirects to GitHub's latest download, then to the same
    # file under its tag, and every download is missing, so the run stops
    # after the lookup.
    import http.server
    import os
    import shutil
    import subprocess
    import threading
    from pathlib import Path

    pwsh = shutil.which("pwsh")
    if pwsh is None:
        pytest.skip("needs PowerShell (pwsh)")

    class Site(http.server.BaseHTTPRequestHandler):
        def _answer(self):
            if self.path == "/download/latest/checksums.txt":
                self.send_response(302)
                self.send_header("Location", "/steerholm/steerholm/releases/latest/download/checksums.txt")
            elif self.path == "/steerholm/steerholm/releases/latest/download/checksums.txt":
                self.send_response(302)
                self.send_header("Location", "/steerholm/steerholm/releases/download/v9.9.9/checksums.txt")
            elif self.path.endswith("/releases/download/v9.9.9/checksums.txt"):
                self.send_response(tagged_file)    # never asked for: the address names the tag
            else:
                self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_HEAD = do_GET = _answer

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        site = f"http://127.0.0.1:{server.server_address[1]}"
        script = Path(__file__).resolve().parents[2] / "scripts" / "install.ps1"
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("_PYI_") and k not in ("STEERHOLM_VERSION", "STEERHOLM_LOCAL_ARCHIVE")}
        env.update(LOCALAPPDATA=str(tmp_path / "local"), APPDATA=str(tmp_path / "roaming"))
        # The script as it is, with its site pointed at the local one.
        text = script.read_text(encoding="utf-8")
        line = '$Releases = "https://releases.steerholm.ai"'
        assert line in text                  # else the run would reach the real host
        text = text.replace(line, f'$Releases = "{site}"', 1)
        local = tmp_path / "install.ps1"
        local.write_text(text, encoding="utf-8")
        result = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-File", str(local)],
                                env=env, capture_output=True, text=True, timeout=120)
    finally:
        server.shutdown()
    assert result.returncode == 1
    assert "Downloading v9.9.9" in result.stdout
    assert "Could not download steerholm-windows-x64.zip for v9.9.9" in result.stdout


def test_add_server_with_the_daemon_stopped_changes_nothing(cli, daemon_down):
    result = runner.invoke(app, ["add", "server", "fs", "--command", "echo"])
    assert result.exit_code == 1
    assert "daemon is not running" in result.output
    assert cli.get_server("fs") is None


def test_modify_server_does_not_send_env_values(cli):
    # The CLI learns which variables changed, never what they hold.
    cli.add_server("db", command="x", env={"TOKEN": "s3cret"})
    result = runner.invoke(app, ["modify", "server", "db", "--env", "TOKEN=n3w"])
    assert result.exit_code == 0
    assert "+TOKEN" in result.output
    assert "s3cret" not in result.output and "n3w" not in result.output


def test_grant_with_the_daemon_stopped_changes_nothing(cli, daemon_down):
    cli.add_agent("coder")
    cli.add_server("git", command="x")
    result = runner.invoke(app, ["grant", "coder", "git"])
    assert result.exit_code == 1
    assert "daemon is not running" in result.output
    assert cli.agents_with_grants("git") == []


def test_grant_reports_an_unreadable_policy(cli):
    cli.add_agent("coder")
    cli.add_server("git", command="x")
    cli.grant_permission("coder", "git", tool="git_log")
    cli.policy_path_for("coder").write_text("{ broken", encoding="utf-8")
    result = runner.invoke(app, ["grant", "coder", "git", "--tool", "git_diff"])
    assert result.exit_code == 1
    assert "cannot be read" in " ".join(result.output.split())


def test_remove_server_reports_an_agent_whose_policy_it_could_not_read(cli):
    cli.add_agent("bob")
    cli.add_server("git", command="x")
    cli.grant_permission("bob", "git")
    cli.policy_path_for("bob").write_text("{ broken", encoding="utf-8")
    result = runner.invoke(app, ["remove", "server", "git"])
    out = " ".join(result.output.split())
    assert result.exit_code == 0
    assert "Could not read the policy for 'bob'" in out
    assert "no longer apply to anything" in out


def test_grant_with_an_empty_tool_pattern_does_not_grant_every_tool(cli):
    cli.add_agent("coder")
    cli.add_server("git", command="x")
    result = runner.invoke(app, ["grant", "coder", "git", "--tool", ""])
    assert result.exit_code == 0
    grants = cli.load_policy("coder").permissions[cli._server_id("git")]
    assert [g.name for g in grants] == [""]


# ─── log --follow (the CLI's side; the daemon's is in test_log_follow) ──


def _follow_with(monkeypatch, answers):
    """Stand in for the daemon's follow stream: yields `answers` in order (an
    exception in the list is raised there), and records the request."""
    sent = {}

    def stream(op, **args):
        sent.update(op=op, args=args)
        for answer in answers:
            if isinstance(answer, BaseException):
                raise answer
            yield answer

    monkeypatch.setattr(m.admin, "stream", stream)
    return sent


def _history(*tools, agent_ids=(), server_ids=()):
    return {"events": [{"ts": _TS, "agent": "a", "tool": t, "decision": "allowed"} for t in tools],
            "agent_ids": list(agent_ids), "server_ids": list(server_ids)}


def test_log_follow_prints_the_history_then_new_decisions(cli, monkeypatch):
    new = {"ts": _TS, "agent": "a", "tool": "live", "decision": "denied", "reason": "nope"}
    sent = _follow_with(monkeypatch, [_history("old"), new])
    result = runner.invoke(app, ["log", "--follow", "--status", "denied", "-n", "5"])
    out = result.output
    assert result.exit_code == 0
    assert out.index("old") < out.index("Watching") < out.index("live")
    assert "The daemon stopped" in out             # the stream ended
    assert sent == {"op": "log_follow",
                    "args": {"number": 5, "agent": None, "server": None, "status": "denied"}}


def test_log_follow_truncates_a_long_reason(cli, monkeypatch):
    new = {"ts": _TS, "agent": "a", "tool": "t", "decision": "denied", "reason": "x" * 200}
    _follow_with(monkeypatch, [_history(), new])
    result = runner.invoke(app, ["log", "--follow"])
    assert "x" * 60 + "…" in result.output and "x" * 61 not in result.output


def test_log_follow_warns_about_a_reused_name(cli, monkeypatch):
    _follow_with(monkeypatch, [_history("t", agent_ids=["agt_1", "agt_2"])])
    result = runner.invoke(app, ["log", "--follow", "--agent", "coder"])
    assert "2 different agents have used the name 'coder'" in " ".join(result.output.split())


def test_log_follow_stops_quietly_on_ctrl_c(cli, monkeypatch):
    _follow_with(monkeypatch, [_history("old"), KeyboardInterrupt()])
    result = runner.invoke(app, ["log", "--follow"])
    assert result.exit_code == 0
    assert "The daemon stopped" not in result.output


def test_log_follow_with_the_daemon_stopped(cli, monkeypatch):
    _follow_with(monkeypatch, [m.admin.DaemonNotRunning()])
    result = runner.invoke(app, ["log", "--follow"])
    assert result.exit_code == 1
    assert "daemon is not running" in result.output


def test_log_follow_shows_why_the_daemon_ended_it(cli, monkeypatch):
    _follow_with(monkeypatch, [_history(), m.admin.AdminError("Stopped following: decisions came faster than they were read.")])
    result = runner.invoke(app, ["log", "--follow"])
    assert result.exit_code == 1
    assert "faster than they were read" in " ".join(result.output.split())


def test_log_follow_when_the_daemon_hangs_up_at_once(cli, monkeypatch):
    _follow_with(monkeypatch, [])
    result = runner.invoke(app, ["log", "--follow"])
    assert result.exit_code == 1
    assert "hung up without answering" in result.output


def test_log_with_the_daemon_stopped(cli, daemon_down):
    result = runner.invoke(app, ["log"])
    assert result.exit_code == 1
    assert "daemon is not running" in result.output


def test_a_daemon_of_ones_own_not_running_says_how_to_start_it(cli, daemon_down, monkeypatch, tmp_path):
    monkeypatch.setenv("STEERHOLM_CONFIG_DIR", str(tmp_path))
    result = runner.invoke(app, ["log"])
    out = "".join(result.output.split())          # a long path wraps mid-word
    assert result.exit_code == 1
    assert "".join(f"No daemon is serving {tmp_path}".split()) in out and "holmserve" in out


def test_print_plan_names_what_starts_and_stops(capsys):
    m._print_plan({"starting": ["alpha"], "stopping": ["beta"]})
    out = " ".join(capsys.readouterr().out.split())
    assert "Daemon is stopping: beta" in out
    assert "Daemon is starting: alpha" in out
    assert "holm show server alpha" in out


# ─── owners ─────────────────────────────────────────────────────────


def test_add_records_the_caller_as_owner_and_list_shows_it(cli):
    from steerholm.admin import account_name, own_identity
    me = account_name(own_identity())
    runner.invoke(app, ["add", "server", "git", "--command", "echo"])
    runner.invoke(app, ["add", "agent", "coder"])
    cli.reload()
    assert cli.get_server("git").owner.id == own_identity()
    assert cli.get_agent("coder").owner.name == me
    # What list returns, not its table: a long DOMAIN\\name wraps in a narrow one.
    assert m.admin.request("list_servers")[0]["owner"] == me
    assert m.admin.request("list_agents")[0]["owner"] == me
    assert runner.invoke(app, ["list", "servers"]).exit_code == 0
    assert f"Owner: {me}" in runner.invoke(app, ["show", "server", "git"]).output
    assert f"Owner: {me}" in runner.invoke(app, ["show", "agent", "coder"]).output


def test_modify_and_rotate_keep_the_owner(cli):
    from steerholm.models import Owner
    owner = Owner(id="uid:4242", name="ana")
    cli.add_server("git", command="old", owner=owner)
    cli.add_agent("coder", owner=owner)
    cli.modify_server("git", command="new")
    cli.rotate_agent_key("coder")
    assert cli.get_server("git").owner == owner
    assert cli.get_agent("coder").owner == owner


def test_show_server_says_it_runs_as_the_owner_only_when_it_runs(cli):
    from steerholm.models import Owner
    cli.add_server("local", command="echo", owner=Owner(id="uid:1", name="ana"))
    cli.add_server("remote", url="http://x/mcp", owner=Owner(id="uid:1", name="ana"))
    assert "runs as this account" in runner.invoke(app, ["show", "server", "local"]).output
    assert "runs as this account" not in runner.invoke(app, ["show", "server", "remote"]).output


@pytest.mark.skipif(sys.platform == "win32", reason="the Unix spawner")
def test_the_spawner_command_serves_the_daemons_account(monkeypatch):
    import os
    import pwd
    import anyio
    from steerholm.spawner import DEFAULT_SOCKET
    from steerholm import spawner
    started, prepared = [], []
    monkeypatch.setattr(anyio, "run", lambda fn, *args: started.append(args))
    monkeypatch.setattr(spawner, "prepare_runtime", prepared.append)
    monkeypatch.setattr(m, "_log_to_file_on_macos", lambda name: None)
    me = pwd.getpwuid(os.getuid())
    # Hidden, and it touches no stored data: it runs whatever state ~/.steerholm is in.
    assert "spawner" not in runner.invoke(app, ["--help"]).output
    for account in (me.pw_name, str(me.pw_uid)):
        result = runner.invoke(app, ["spawner", "--daemon-account", account])
        assert result.exit_code == 0, result.output
    assert started == [(DEFAULT_SOCKET, me.pw_uid)] * 2
    assert prepared == [me.pw_uid] * 2                  # the runtime folder, for its socket


@pytest.mark.skipif(sys.platform == "win32", reason="the Unix spawner")
def test_the_spawner_refuses_an_unknown_daemon_account(monkeypatch):
    log_files = []
    monkeypatch.setattr(m, "_log_to_file_on_macos", log_files.append)
    result = runner.invoke(app, ["spawner", "--daemon-account", "steerholm-no-such-user"])
    assert log_files == []                              # said to whoever ran it
    assert result.exit_code == 2
    assert "No account" in result.output


class TestSetupReportsTheDaemon:
    """`holm setup` waits for the daemon as long as its service runs it, and
    says at once when the service has it ended."""

    @pytest.fixture
    def waiting(self, monkeypatch):
        from steerholm import admin
        monkeypatch.setattr(m.sys, "platform", "darwin")
        monkeypatch.setattr("time.sleep", lambda _: None)
        answers = []

        def ping(_):
            if not answers or not answers.pop(0):
                raise admin.DaemonNotRunning()
        monkeypatch.setattr(m.admin, "request", ping)
        return answers

    def test_a_daemon_slow_to_answer_is_waited_for(self, waiting, monkeypatch):
        # Past the 20s setup gave it: waiting for its port, a running service.
        waiting.extend([False] * 100 + [True])
        monkeypatch.setattr(m, "_service_state", lambda: "running")
        m._report_daemon()
        assert not waiting

    def test_a_service_that_ended_is_said_at_once(self, waiting, monkeypatch):
        asked = []
        monkeypatch.setattr(m, "_service_state", lambda: asked.append(1) or "restarting")
        with pytest.raises(m.typer.Exit):
            m._report_daemon()
        assert len(asked) == 1

    def test_a_daemon_stuck_is_given_up_on(self, waiting, monkeypatch):
        monkeypatch.setattr(m, "_service_state", lambda: "running")
        with pytest.raises(m.typer.Exit):
            m._report_daemon()
