"""A daemon whose stored data it cannot use stays up and says why.

Exiting would leave the reason in a service log and the service manager
restarting it into the same refusal; instead every `holm` command gets it.
"""
import asyncio
import json
import socket

import pytest
from typer.testing import CliRunner

import steerholm.config as _c
import steerholm.main as m
from steerholm import admin, migrations
from steerholm.gateway import run_daemon
from steerholm.main import app

runner = CliRunner()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _refusing_daemon(port: int):
    task = asyncio.create_task(run_daemon("127.0.0.1", port))
    for _ in range(200):
        try:
            await asyncio.to_thread(admin.request, "ping")
        except admin.AdminError:
            return task                     # up, and refusing
        except admin.DaemonNotRunning:
            await asyncio.sleep(0.05)
    task.cancel()
    raise AssertionError("the daemon never answered")


async def _stop(task) -> None:
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


@pytest.mark.asyncio
async def test_data_from_a_newer_version_is_refused_to_every_command(config_manager):
    migrations.MigrationStore(_c.CONFIG_DIR).version = migrations.CURRENT_VERSION + 1
    port = _free_port()
    task = await _refusing_daemon(port)
    try:
        with pytest.raises(admin.AdminError, match="Could not upgrade the stored data"):
            await asyncio.to_thread(admin.request, "list_servers")
        # Nothing is served to agents meanwhile.
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", port)) != 0
        result = await asyncio.to_thread(runner.invoke, app, ["status"])
        assert result.exit_code == 1
        assert "cannot serve" in result.output and "Could not upgrade" in " ".join(result.output.split())
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_a_config_json_it_cannot_load_is_named(config_manager):
    _c.CONFIG_FILE.write_text(json.dumps({"servers": {}, "agents": {}, "serverz": {}}))
    task = await _refusing_daemon(_free_port())
    try:
        with pytest.raises(admin.AdminError, match="serverz"):
            await asyncio.to_thread(admin.request, "add_agent", name="a")
        assert "serverz" in _c.CONFIG_FILE.read_text()          # left as it was
    finally:
        await _stop(task)


def test_status_says_running_when_the_daemon_answers(monkeypatch):
    monkeypatch.setattr(m.admin, "request", lambda op, **args: "ok")
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 0 and "Daemon is running" in result.output


def test_status_says_when_the_caller_is_not_allowed_rather_than_blame_the_daemon(monkeypatch):
    def refused(op, **args):
        raise admin.AdminError(admin.NOT_ALLOWED)
    monkeypatch.setattr(m.admin, "request", refused)
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 4                    # LSB: unknown, not "failed"
    assert "cannot serve" not in result.output and "steerholm group" in result.output
