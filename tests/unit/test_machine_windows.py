"""The Windows services' logic that needs no service: their state as `holm
status` tells it, the daemon's environment file, a server's stderr lines."""
import os

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows services")


@pytest.fixture
def machine():
    from steerholm import machine_windows
    return machine_windows


def _status(state, code=0):
    import win32service
    return {"CurrentState": getattr(win32service, f"SERVICE_{state}"), "Win32ExitCode": code}


@pytest.mark.parametrize("status, said", [
    (None, "stopped"),
    (("RUNNING",), "running"),
    (("START_PENDING",), "running"),
    (("STOPPED", 0), "stopped"),
    (("STOPPED", 1077), "stopped"),           # not started since boot
    (("STOPPED", 1066), "failed"),            # it ended with an error
])
def test_state(machine, monkeypatch, status, said):
    monkeypatch.setattr(machine, "_status", lambda name: status and _status(*status))
    assert machine.state() == said


def test_start_enables_the_services_first(machine, monkeypatch):
    # A stop that did not end leaves them disabled: started so, they would not.
    import win32service
    calls = []
    monkeypatch.setattr(machine, "_set_start", lambda start: calls.append(start))
    monkeypatch.setattr(win32service, "OpenSCManager", lambda *a: calls.append("scm"))
    monkeypatch.setattr(win32service, "OpenService", lambda *a: None)
    monkeypatch.setattr(win32service, "StartService", lambda *a: calls.append("start"))
    monkeypatch.setattr(win32service, "CloseServiceHandle", lambda h: None)
    machine.start()
    assert calls == [win32service.SERVICE_AUTO_START, "scm", "start"]


class TestEnvironment:
    @pytest.fixture
    def read(self, monkeypatch):
        from steerholm.winservice import read_environment
        for key in ("HTTPS_PROXY", "NO_PROXY", "EMPTY"):
            monkeypatch.delenv(key, raising=False)
        return read_environment

    def test_key_value_lines(self, read, tmp_path):
        f = tmp_path / "environment"
        f.write_text("# a comment\n\n HTTPS_PROXY = http://proxy:3128 \nNO_PROXY=a,b=c\nEMPTY=\n",
                     encoding="utf-8")
        read(f)
        assert os.environ["HTTPS_PROXY"] == "http://proxy:3128"
        assert os.environ["NO_PROXY"] == "a,b=c"
        assert os.environ["EMPTY"] == ""

    def test_a_bom_from_notepad_is_not_in_the_first_key(self, read, tmp_path):
        f = tmp_path / "environment"
        f.write_text("HTTPS_PROXY=http://proxy:3128\n", encoding="utf-8-sig")
        read(f)
        assert os.environ["HTTPS_PROXY"] == "http://proxy:3128"

    def test_other_lines_are_said_and_skipped(self, read, tmp_path, caplog):
        f = tmp_path / "environment"
        f.write_text("not a setting\n=value\nNO_PROXY=x\n", encoding="utf-8")
        read(f)
        assert os.environ["NO_PROXY"] == "x"
        assert "line 1: not KEY=VALUE" in caplog.text
        assert "line 2: not KEY=VALUE" in caplog.text

    def test_no_file_is_no_environment(self, read, tmp_path):
        read(tmp_path / "environment")


class TestStderrLines:
    @pytest.fixture
    def lines(self):
        from steerholm.spawner_win import _lines, _STDERR_LINE
        return _lines, _STDERR_LINE

    def test_whole_lines_and_the_rest(self, lines):
        split, _ = lines
        assert split(b"one\ntwo\npart") == ([b"one", b"two"], b"part")

    def test_a_long_line_is_cut(self, lines):
        split, limit = lines
        out, rest = split(b"x" * (2 * limit + 5) + b"\nnext")
        assert out == [b"x" * limit, b"x" * limit, b"xxxxx"]
        assert rest == b"next"

    def test_a_line_of_the_limit_keeps_its_newline(self, lines):
        split, limit = lines
        assert split(b"x" * limit + b"\n") == ([b"x" * limit], b"")

    def test_a_part_under_the_limit_waits(self, lines):
        split, limit = lines
        assert split(b"x" * (limit - 1)) == ([], b"x" * (limit - 1))
