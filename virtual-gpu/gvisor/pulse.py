"""Relay Pulse connections as plain bytes.

pulse.py --serve SERVER PATH  listen at PATH and connect to the socket SERVER
pulse.py COMMAND...           in the gVisor checks: listen for /sandbox-pulse,
                              then become the game

A read here drops any descriptors sent along with the bytes. So the game gets
none from the sound server and cannot send it any.
"""
import asyncio
from functools import partial
import os
import signal
import socket
import sys


MAX_CLIENTS = 16
active = 0


async def copy(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()


async def relay(path, client, reply):
    # libpulse sends SCM_CREDENTIALS during authentication. The rootless
    # Sentry refuses to send them to the host. End that hop locally and
    # forward only bytes to the project's playback-only server.
    global active
    if active >= MAX_CLIENTS:
        reply.close()
        return
    active += 1
    try:
        server, request = await asyncio.open_unix_connection(path)
        try:
            tasks = [asyncio.create_task(copy(client, request)),
                     asyncio.create_task(copy(server, reply))]
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            request.close()
    except OSError as exc:
        print(f"Cannot connect to the sound server: {exc}", file=sys.stderr)
    finally:
        active -= 1
        reply.close()


async def serve(path, listener):
    async with await asyncio.start_unix_server(partial(relay, path), sock=listener) as server:
        await server.serve_forever()


if __name__ == "__main__":
    if sys.argv[1] == "--serve":
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(sys.argv[3])
            listener.listen()
            asyncio.run(serve(sys.argv[2], listener))
        sys.exit(0)
    # Listen before exec so even the first client finds a ready socket.
    # The game remains PID 1 and runsc tears down the relay on exit.
    os.mkdir("/tmp/pulse", 0o700)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind("/tmp/pulse/native")
        listener.listen()
        if os.fork() == 0:
            asyncio.run(serve("/sandbox-pulse", listener))
            sys.exit(0)
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    os.execvp(sys.argv[1], sys.argv[1:])
