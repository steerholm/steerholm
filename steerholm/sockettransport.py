"""MCP over a socket whose other end is a stdio server's stdin and stdout.

The spawner starts a server as its owner with its stdin and stdout on one end
of a socket and hands the daemon the other. The server speaks stdio as ever;
this is the daemon's end of it: MCP's stdio framing — one JSON-RPC message per
line, UTF-8 — on an async socket, given to the SDK's `ClientSession` as the
same two streams the SDK's `stdio_client` gives it. A custom transport in the
sense of the MCP specification: the messages and their lifecycle are stdio's;
only who started the process differs.

Closing it closes the socket: the server reads end-of-input, which is how MCP
asks a stdio server to exit.
"""
from contextlib import asynccontextmanager

import anyio
import mcp.types as types
from anyio.abc import ByteStream
from mcp.shared.message import SessionMessage


@asynccontextmanager
async def socket_transport(stream: ByteStream):
    read_writer, read_stream = anyio.create_memory_object_stream(0)
    write_stream, write_reader = anyio.create_memory_object_stream(0)

    async def reader():
        async with read_writer:
            buffer = b""
            async for chunk in stream:
                *lines, buffer = (buffer + chunk).split(b"\n")
                for line in lines:
                    if not line.strip():
                        continue
                    try:
                        message = types.JSONRPCMessage.model_validate_json(line)
                    except Exception as exc:        # as stdio_client: the session sees it
                        await read_writer.send(exc)
                        continue
                    await read_writer.send(SessionMessage(message))

    async def writer():
        async with write_reader:
            try:
                async for message in write_reader:
                    json = message.message.model_dump_json(by_alias=True, exclude_none=True)
                    await stream.send((json + "\n").encode())
            except anyio.BrokenResourceError:
                pass        # the server is gone; the reader ends the session

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(reader)
            tg.start_soon(writer)
            try:
                yield read_stream, write_stream
            finally:
                tg.cancel_scope.cancel()
    finally:
        await stream.aclose()
