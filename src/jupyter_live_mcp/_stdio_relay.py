# Copyright (c) 2026 jlee-ax
"""Forward one CLI connection without loading the controller in its relay process."""

import os
import socket
import subprocess
import sys
import threading
from contextlib import suppress
from pathlib import Path


def serve_private() -> int:
    """Give a single fixed-tools host its own controller for the life of its pipe."""
    # A new Codex host may have a different PATH. Keep the selected environment
    # local to this connection, without joining a daemon or opening a listener.
    package_parent = str(Path(__file__).resolve().parent.parent)
    script = (
        f"import sys; sys.path.insert(0, {package_parent!r}); "
        "from jupyter_live_mcp.server import serve; "
        "from functools import partial; import anyio; "
        "anyio.run(partial(serve, fixed_tools=True))"
    )
    # Isolation ignores PYTHONDONTWRITEBYTECODE. Preserve the host's effective
    # no-write setting without inheriting other Python environment options.
    flags = "-IB" if sys.dont_write_bytecode else "-I"
    client, worker = socket.socketpair()
    with (
        client,
        worker,
        subprocess.Popen(  # noqa: S603 - same installed controller package.
            [sys.executable, flags, "-c", script],
            stdin=worker.fileno(),
            stdout=worker.fileno(),
            start_new_session=True,
        ) as process,
    ):
        worker.close()
        relay(client)
        return process.wait()


def relay(conn: socket.socket) -> None:
    """Pass through bytes with backpressure and preserve EOF in each direction."""
    with conn:

        def pump_input() -> None:
            try:
                while chunk := os.read(0, 65536):
                    conn.sendall(chunk)
            except OSError:
                pass
            finally:
                with suppress(OSError):
                    conn.shutdown(socket.SHUT_WR)

        threading.Thread(target=pump_input, daemon=True).start()
        try:
            while chunk := conn.recv(65536):
                view = memoryview(chunk)
                while view:
                    view = view[os.write(1, view) :]
        except OSError:
            pass
