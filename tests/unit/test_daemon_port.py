"""The daemon's port at start: a listener refuses it at once; connections
still closing on it (TIME_WAIT, from a daemon that ended) are waited out."""
import errno
import socket
from unittest.mock import MagicMock

import pytest

from steerholm import gateway


def _in_use(*_):
    raise OSError(errno.EADDRINUSE, "Address already in use")


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(gateway.time, "sleep", lambda _: None)


def test_a_listener_is_refused_at_once(monkeypatch, caplog):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        waited = MagicMock()
        monkeypatch.setattr(gateway.time, "sleep", waited)
        with pytest.raises(SystemExit):
            gateway._refuse_if_port_taken("127.0.0.1", port)
    assert not waited.called
    assert "already in use" in caplog.text


def test_closing_connections_are_waited_out(monkeypatch, no_sleep, caplog):
    caplog.set_level("INFO")
    tries = iter([_in_use, _in_use, lambda *_: None])
    monkeypatch.setattr(gateway, "_bind", lambda host, port: next(tries)(host, port))
    monkeypatch.setattr(gateway, "_listened_on", lambda host, port: False)
    monkeypatch.setattr(gateway, "_time_wait", lambda: 65)
    gateway._refuse_if_port_taken("127.0.0.1", 4767)
    assert caplog.text.count("still closing") == 1
    assert "already in use" not in caplog.text


def test_where_the_bind_goes_through_closing_connections_it_is_refused_at_once(
        monkeypatch, no_sleep, caplog):
    caplog.set_level("INFO")
    monkeypatch.setattr(gateway.sys, "platform", "linux")
    monkeypatch.setattr(gateway, "_bind", _in_use)
    monkeypatch.setattr(gateway, "_listened_on", lambda host, port: False)
    with pytest.raises(SystemExit):
        gateway._refuse_if_port_taken("127.0.0.1", 4767)
    assert "still closing" not in caplog.text and "already in use" in caplog.text


def test_held_past_the_systems_own_limit_is_refused(monkeypatch, no_sleep):
    monkeypatch.setattr(gateway, "_time_wait", lambda: -1)
    monkeypatch.setattr(gateway, "_bind", _in_use)
    monkeypatch.setattr(gateway, "_listened_on", lambda host, port: False)
    with pytest.raises(SystemExit):
        gateway._refuse_if_port_taken("127.0.0.1", 4767)


def test_another_bind_failure_is_raised(monkeypatch):
    def denied(*_):
        raise OSError(errno.EACCES, "Permission denied")
    monkeypatch.setattr(gateway, "_bind", denied)
    with pytest.raises(OSError, match="Permission denied"):
        gateway._refuse_if_port_taken("127.0.0.1", 4767)


def test_a_free_port_binds():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    gateway._refuse_if_port_taken("127.0.0.1", port)


class TestListenedOn:
    def test_a_listener(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            assert gateway._listened_on("0.0.0.0", listener.getsockname()[1])

    def test_nothing(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        assert not gateway._listened_on("127.0.0.1", port)

    def test_no_answer_counts_as_one(self, monkeypatch):
        monkeypatch.setattr(gateway.socket, "create_connection",
                            MagicMock(side_effect=socket.timeout()))
        assert gateway._listened_on("127.0.0.1", 4767)


class TestTimeWait:
    def test_macos_says_it(self, monkeypatch):
        monkeypatch.setattr(gateway.sys, "platform", "darwin")
        run = MagicMock(return_value=MagicMock(stdout="45000\n"))
        monkeypatch.setattr("subprocess.run", run)
        assert gateway._time_wait() == 95
        assert run.call_args.args[0] == ["/usr/sbin/sysctl", "-n", "net.inet.tcp.msl"]

    def test_macos_outlasts_a_connection_the_peer_keeps(self, monkeypatch):
        monkeypatch.setattr(gateway.sys, "platform", "darwin")
        monkeypatch.setattr("subprocess.run", MagicMock(return_value=MagicMock(stdout="15000\n")))
        assert gateway._time_wait() == 65

    def test_unreadable_is_the_default(self, monkeypatch):
        monkeypatch.setattr(gateway.sys, "platform", "darwin")
        monkeypatch.setattr("subprocess.run", MagicMock(return_value=MagicMock(stdout="")))
        assert gateway._time_wait() == 65

    def test_linux(self, monkeypatch):
        monkeypatch.setattr(gateway.sys, "platform", "linux")
        assert gateway._time_wait() == 0
