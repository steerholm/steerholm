"""The log of the windowless daemon (holmd.exe): rotated, and stray output in it."""
import logging
import sys

import pytest

from steerholm import daemonlog


@pytest.fixture
def logs(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "stderr", sys.stderr)
    root = logging.getLogger()
    before = root.handlers[:]
    folder = tmp_path / "logs"
    yield folder
    for handler in root.handlers:
        handler.close()
    root.handlers[:] = before


def test_stray_output_lands_in_the_log(logs):
    daemonlog.to_file(str(logs))
    logging.getLogger("steerholm").info("served")
    print("a stray print")
    sys.stderr.write("Traceback (most recent call last):\n  boom\n")
    text = (logs / "daemon.log").read_text()
    assert "served" in text and "a stray print" in text and "boom" in text


def test_the_log_is_rotated(logs, monkeypatch):
    monkeypatch.setattr(daemonlog, "LOG_BYTES", 200)
    daemonlog.to_file(str(logs))
    for i in range(40):
        logging.getLogger("steerholm").info("line %d, enough of them to rotate", i)
    names = sorted(p.name for p in logs.iterdir())
    assert names == ["daemon.log", "daemon.log.1", "daemon.log.2", "daemon.log.3"]
    assert "line 39" in (logs / "daemon.log").read_text()


def test_uvicorn_can_set_up_its_logging_on_the_replaced_streams(logs):
    # The windowless daemon runs uvicorn after its output is replaced; uvicorn
    # asks the stream whether it is a terminal, to decide on colours.
    import uvicorn
    daemonlog.to_file(str(logs))
    uvicorn.Config(lambda scope, receive, send: None)       # configures logging on creation
    logging.getLogger("uvicorn.error").info("listening")


def test_the_replaced_streams_answer_like_streams(logs):
    import io
    daemonlog.to_file(str(logs))
    assert sys.stdout.isatty() is False and sys.stdout.writable()
    with pytest.raises(io.UnsupportedOperation):
        sys.stdout.fileno()
