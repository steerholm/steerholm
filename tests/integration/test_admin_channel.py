"""The admin channel over a real Unix socket (Linux, macOS) or named pipe
(Windows): the transport, the peer identity the OS reports, and the answers."""
import asyncio
import os

import pytest

from steerholm import admin


async def _serve(handlers, call):
    """Run an AdminServer, make one blocking client call from a thread (as the
    CLI does), and return what it returned."""
    server = admin.AdminServer(handlers)
    await server.start()
    try:
        return await asyncio.to_thread(call)
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_a_request_gets_its_result_and_the_callers_identity():
    async def whoami(caller, args):
        return {"caller": caller, "args": args}

    result = await _serve({"whoami": whoami}, lambda: admin.request("whoami", x=1))

    assert result == {"caller": admin.own_identity(), "args": {"x": 1}}


@pytest.mark.asyncio
async def test_a_refusal_reaches_the_caller():
    async def refuse(caller, args):
        raise ValueError("Server 'git' not found.")

    with pytest.raises(admin.AdminError, match="Server 'git' not found."):
        await _serve({"refuse": refuse}, lambda: admin.request("refuse"))


@pytest.mark.asyncio
async def test_an_unknown_request_is_refused():
    with pytest.raises(admin.AdminError, match="Unknown request 'nope'"):
        await _serve({}, lambda: admin.request("nope"))


@pytest.mark.asyncio
async def test_a_handler_failure_is_reported_not_raised():
    async def broken(caller, args):
        raise RuntimeError("disk on fire")

    with pytest.raises(admin.AdminError, match="could not complete the request: disk on fire"):
        await _serve({"broken": broken}, lambda: admin.request("broken"))


@pytest.mark.asyncio
async def test_another_account_is_refused(monkeypatch):
    async def whoami(caller, args):
        return caller

    # Not in the group, nor an administrator (CI's Windows account is one).
    monkeypatch.setattr(admin, "_local_groups", lambda sid: set(), raising=False)
    server = admin.AdminServer({"whoami": whoami})
    await server.start()
    # Someone else's daemon. Set after start: on Windows the pipe is created
    # owned by the daemon's account, which must be the creator's own.
    server._own = "uid:-1" if os.name != "nt" else "S-1-5-21-0-0-0-1"
    try:
        with pytest.raises(admin.AdminError, match="members of the .* group"):
            await asyncio.to_thread(lambda: admin.request("whoami"))
    finally:
        await server.close()


@pytest.mark.skipif(os.name == "nt", reason="uid and group database")
def test_who_may_use_the_daemon(monkeypatch):
    from types import SimpleNamespace
    me = os.getuid()
    own = f"uid:{me}"
    assert admin.may_administer(own, own)                        # its own account
    assert admin.may_administer("uid:0", own)                    # root
    assert not admin.may_administer("uid:999999", own)           # no such account
    monkeypatch.setattr("grp.getgrnam", lambda name: (_ for _ in ()).throw(KeyError(name)))
    assert not admin.may_administer(own, "uid:1")               # no group yet
    monkeypatch.setattr("grp.getgrnam", lambda name: SimpleNamespace(gr_gid=4242))
    monkeypatch.setattr(admin.os, "getgrouplist", lambda name, gid: [gid, 4242])
    assert admin.may_administer(own, "uid:1")                    # a member
    monkeypatch.setattr(admin.os, "getgrouplist", lambda name, gid: [gid])
    assert not admin.may_administer(own, "uid:1")               # not a member


@pytest.mark.skipif(os.name == "nt", reason="the Unix socket")
def test_the_socket_opens_to_the_group_once_it_exists(monkeypatch, tmp_path):
    import stat
    from types import SimpleNamespace
    path = tmp_path / "s"
    path.write_text("")
    monkeypatch.setattr("grp.getgrnam", lambda name: (_ for _ in ()).throw(KeyError(name)))
    admin._open_to_group(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600            # before the system install
    monkeypatch.setattr("grp.getgrnam", lambda name: SimpleNamespace(gr_gid=os.getgid()))
    admin._open_to_group(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o660
    assert path.stat().st_gid == os.getgid()


def test_nothing_listening_is_daemon_not_running():
    with pytest.raises(admin.DaemonNotRunning):
        admin.request("list_servers")


@pytest.mark.skipif(os.name == "nt", reason="a socket file is a Unix thing")
def test_a_leftover_socket_file_is_daemon_not_running():
    import socket
    path = admin.socket_path()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    sock.close()                      # the file stays; nothing listens on it
    with pytest.raises(admin.DaemonNotRunning):
        admin.request("list_servers")


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes; Windows uses the pipe's ACL")
@pytest.mark.asyncio
async def test_the_socket_is_owner_only_and_removed_on_close():
    server = admin.AdminServer({})
    await server.start()
    path = admin.socket_path()
    assert path.stat().st_mode & 0o777 == 0o600
    await server.close()
    assert not path.exists()


@pytest.mark.skipif(os.name == "nt", reason="a socket file is a Unix thing")
@pytest.mark.asyncio
async def test_a_previous_daemons_socket_file_is_replaced():
    admin.socket_path().write_text("left behind")
    server = admin.AdminServer({})
    await server.start()
    try:
        with pytest.raises(admin.AdminError, match="Unknown request"):
            await asyncio.to_thread(lambda: admin.request("x"))
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_a_malformed_request_is_refused():
    server = admin.AdminServer({})
    for line in (b"not json\n", b"[]\n", b'{"args": {}}\n'):
        with pytest.raises(admin.AdminError, match="Malformed request"):
            admin.parse_answer(await server.answer(admin.own_identity(), line))


def test_an_unreadable_answer_is_an_error():
    with pytest.raises(admin.AdminError, match="could not be read"):
        admin.parse_answer(b"")


@pytest.mark.skipif(os.name == "nt", reason="a raw Unix socket client")
@pytest.mark.asyncio
async def test_a_client_that_hangs_up_does_not_break_the_server():
    import socket

    async def ping(caller, args):
        return "pong"

    server = admin.AdminServer({"ping": ping})
    await server.start()
    try:
        def hang_up():
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.connect(str(admin.socket_path()))
        await asyncio.to_thread(hang_up)
        assert await asyncio.to_thread(lambda: admin.request("ping")) == "pong"
    finally:
        await server.close()


@pytest.mark.skipif(os.name == "nt", reason="Unix peer credentials")
@pytest.mark.asyncio
async def test_a_connection_whose_peer_cannot_be_identified_is_dropped(monkeypatch):
    monkeypatch.setattr(admin, "_peer_uid", lambda sock: (_ for _ in ()).throw(OSError("no creds")))
    server = admin.AdminServer({})
    await server.start()
    try:
        # Dropped without an answer: either nothing comes back, or the reset does.
        with pytest.raises(admin.AdminError, match="could not be read|connection to the daemon failed"):
            await asyncio.to_thread(lambda: admin.request("x"))
    finally:
        await server.close()


def test_a_daemon_that_does_not_answer_in_time(monkeypatch):
    import contextlib

    @contextlib.contextmanager
    def slow():
        raise TimeoutError()
        yield
    monkeypatch.setattr(admin, "_open_channel", slow)
    with pytest.raises(admin.AdminError, match="did not answer within 30s"):
        admin.request("x")



@pytest.mark.asyncio
async def test_a_second_daemon_does_not_take_the_channel_over():
    async def ping(caller, args):
        return "pong"

    first = admin.AdminServer({"ping": ping})
    await first.start()
    try:
        second = admin.AdminServer({})
        with pytest.raises(admin.ChannelInUse, match="already running"):
            await second.start()
        # The first daemon still serves the CLI.
        assert await asyncio.to_thread(lambda: admin.request("ping")) == "pong"
    finally:
        await first.close()


@pytest.mark.skipif(os.name == "nt", reason="a raw Unix socket client")
@pytest.mark.asyncio
async def test_a_connection_that_never_asks_is_closed(monkeypatch):
    import socket

    monkeypatch.setattr(admin, "IDLE_TIMEOUT", 0.2)
    server = admin.AdminServer({})
    await server.start()
    try:
        def idle():
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(5)
                sock.connect(str(admin.socket_path()))
                return sock.recv(1)          # b"" once the daemon hangs up
        assert await asyncio.to_thread(idle) == b""
    finally:
        await server.close()


@pytest.mark.skipif(os.name != "nt", reason="named pipes")
def test_a_busy_pipe_is_waited_for(monkeypatch):
    busy = OSError(22, "Invalid argument")      # how open() reports ERROR_PIPE_BUSY
    opened = object()
    attempts = iter([busy, busy, opened])
    waits = []

    def fake_open(*a, **k):
        result = next(attempts)
        if isinstance(result, OSError):
            raise result
        return result

    monkeypatch.setattr("builtins.open", fake_open)
    monkeypatch.setattr(admin, "_wait_for_pipe", lambda: waits.append(1) or True)
    assert admin._open_pipe() is opened
    assert len(waits) == 2


@pytest.mark.skipif(os.name != "nt", reason="named pipes")
def test_a_pipe_that_stays_busy_gives_up(monkeypatch):
    def fake_open(*a, **k):
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr("builtins.open", fake_open)
    monkeypatch.setattr(admin, "_wait_for_pipe", lambda: False)
    with pytest.raises(OSError):
        admin._open_pipe()


@pytest.mark.asyncio
async def test_a_request_with_the_wrong_shape_is_malformed():
    server = admin.AdminServer({"x": None})
    for line in (b'{"op": "x", "args": "not an object"}\n', b'{"op": 1}\n', b'"just a string"\n'):
        with pytest.raises(admin.AdminError, match="Malformed request"):
            admin.parse_answer(await server.answer(admin.own_identity(), line))


@pytest.mark.asyncio
async def test_a_streaming_request_gets_every_result_and_skips_keep_alives():
    async def count(caller, args):
        for i in range(args["n"]):
            yield i
            yield None                       # keep-alive

    server = admin.AdminServer({"count": count})
    await server.start()
    try:
        assert await asyncio.to_thread(lambda: list(admin.stream("count", n=3))) == [0, 1, 2]
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_a_stream_ends_when_the_cli_hangs_up():
    stopped = asyncio.Event()

    async def forever(caller, args):
        try:
            while True:
                yield "tick"
                await asyncio.sleep(0.01)
        finally:
            stopped.set()

    server = admin.AdminServer({"forever": forever})
    await server.start()
    try:
        def take_two():
            results = admin.stream("forever")
            taken = [next(results), next(results)]
            results.close()                  # what Ctrl-C does
            return taken
        assert await asyncio.to_thread(take_two) == ["tick", "tick"]
        await asyncio.wait_for(stopped.wait(), 5)
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_a_stream_can_be_refused():
    async def refuse(caller, args):
        raise ValueError("--status must be one of allowed, denied, error.")
        yield

    server = admin.AdminServer({"refuse": refuse})
    await server.start()
    try:
        with pytest.raises(admin.AdminError, match="--status must be"):
            await asyncio.to_thread(lambda: list(admin.stream("refuse")))
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_a_stream_that_fails_says_so():
    async def broken(caller, args):
        yield "first"
        raise RuntimeError("disk on fire")

    server = admin.AdminServer({"broken": broken})
    answers = [a async for a in server.answers(admin.own_identity(), admin.encode_request("broken", {}))]
    assert admin.parse_answer(answers[0]) == "first"
    with pytest.raises(admin.AdminError, match="could not complete the request: disk on fire"):
        admin.parse_answer(answers[1])


@pytest.mark.skipif(os.name != "nt", reason="the Windows pipe")
@pytest.mark.asyncio
async def test_a_pipe_client_that_never_asks_is_dropped(monkeypatch):
    import time
    import pywintypes
    import win32file
    from steerholm import winpipe
    monkeypatch.setattr(admin, "IDLE_TIMEOUT", 0.5)
    server = admin.AdminServer({})
    await server.start()
    try:
        client = winpipe.open_pipe(admin.PIPE_NAME)
        started = time.monotonic()

        def read():
            try:
                win32file.ReadFile(client, 1)
            except pywintypes.error:
                return time.monotonic() - started
        dropped_after = await asyncio.to_thread(read)
        client.Close()
        assert dropped_after is not None and dropped_after < 10
    finally:
        await server.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows group lookups")
def test_away_from_the_domain_the_sign_in_groups_decide(monkeypatch):
    def offline(sid):
        raise RuntimeError("The domain controller cannot be reached.")
    monkeypatch.setattr(admin, "_local_groups", offline)
    monkeypatch.setattr(admin, "_group_sid", lambda: "S-1-5-21-1-2-3-4242")
    someone, daemon = "S-1-5-21-1-2-3-1001", admin._DAEMON_SID
    assert admin.may_administer(someone, daemon, {"S-1-5-21-1-2-3-4242"})       # a member
    assert admin.may_administer(someone, daemon, {"S-1-5-32-544"})             # an administrator
    assert not admin.may_administer(someone, daemon, {"S-1-5-32-545"})         # just a user
    assert not admin.may_administer(someone, daemon, None)


@pytest.mark.skipif(os.name != "nt", reason="one pipe for the machine")
@pytest.mark.asyncio
async def test_a_daemon_of_ones_own_is_not_the_system_installs_on_the_pipe(monkeypatch):
    # STEERHOLM_CONFIG_DIR set (as the suite has it), and the system install's
    # daemon on the pipe: refused, rather than changing the system install.
    async def ping(caller, args):
        return {}

    monkeypatch.setattr("steerholm.winpipe.owner", lambda handle: admin._DAEMON_SID)
    with pytest.raises(admin.SystemHoldsPipe):
        await _serve({"ping": ping}, lambda: admin.request("ping"))


@pytest.mark.skipif(os.name != "nt", reason="one pipe for the machine")
@pytest.mark.asyncio
async def test_without_a_config_dir_the_system_installs_daemon_is_used(monkeypatch):
    async def ping(caller, args):
        return {}

    monkeypatch.setattr("steerholm.winpipe.owner", lambda handle: admin._DAEMON_SID)
    monkeypatch.delenv("STEERHOLM_CONFIG_DIR")
    assert await _serve({"ping": ping}, lambda: admin.request("ping")) == {}
