# Copyright (c) 2026 jlee-ax
"""Actual ordinary MCP document reads through a failed child and live frontend."""

from __future__ import annotations

import base64
import json
import os
import signal
import sqlite3
import struct
import subprocess
import sys
import time
import uuid
import zlib
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, cast

import anyio
import pytest
from anyio.to_thread import run_sync
from mcp import ClientSession
from mcp.client.stdio import stdio_client
from mcp.types import ImageContent
from pydantic import TypeAdapter

# diff-guard-ok: existing exact controller-child identification in the hosted fixture.
from test_automatic_lifecycle import (  # pyright: ignore[reportImplicitRelativeImport]
    HostNotificationRecorder,
    _backend_child,  # pyright: ignore[reportPrivateUsage]
    _direct_controller_params,  # pyright: ignore[reportPrivateUsage]
    _has_backend_child,  # pyright: ignore[reportPrivateUsage]
    _verified_direct_controller,  # pyright: ignore[reportPrivateUsage]
)

# diff-guard-ok: existing real integration process/runtime fixture.
from test_continuity_integration import (  # pyright: ignore[reportImplicitRelativeImport]
    child_alive,
    child_identities,
    params_for,
    stop_controller_daemon_if_idle,
    text,
    wait_idle,
)
from test_execution_receipts import record  # pyright: ignore[reportImplicitRelativeImport]

from jupyter_live_mcp.controller import NOTEBOOK_TOOLS
from jupyter_live_mcp.daemon_control import daemon_home, read_endpoint
from jupyter_live_mcp.document_profile import DOCUMENT_PROFILE
from jupyter_live_mcp.environments import inspect_environment
from jupyter_live_mcp.execution_ledger import ExecutionLedger
from jupyter_live_mcp.http_client import create_client
from jupyter_live_mcp.runtime_models import KernelInfo, SessionInfo, SessionRuntimeError
from jupyter_live_mcp.saved_sessions import stop_saved_session
from jupyter_live_mcp.tool_journal import ToolJournal

if TYPE_CHECKING:
    from anyio.abc import Process
    from mcp.types import CallToolResult
    from pydantic import JsonValue

# All optional packages and Chrome are in the actual hosted selected analysis
# environment; the product/controller dev environment gains no new dependency.
_FRONTEND: Final = r'''# Copyright (c) 2026 jlee-ax
# Executed only in the locked selected integration interpreter.
import asyncio, contextlib, importlib.metadata, json, os, pathlib, shutil, subprocess, sys
from urllib.parse import urlencode
import requests, websockets
from jupyter_nbmodel_client import NbModelClient


async def wait_for(predicate, timeout=40):
    async with asyncio.timeout(timeout):
        while True:
            value = await predicate()
            if value:
                return value
            await asyncio.sleep(0.05)


class CDP:
    def __init__(self, ws, notebook_uri=None):
        self.ws, self.serial = ws, 0
        self.typed = False
        self.duplicate_open = False
        self.open_notice = (
            "Received redundant open text document command for " + notebook_uri
            if notebook_uri else None
        )

    async def call(self, method, params=None):
        self.serial += 1
        current = self.serial
        await self.ws.send(json.dumps({"id": current, "method": method, "params": params or {}}))
        async with asyncio.timeout(10):
            while True:
                value = json.loads(await self.ws.recv())
                if value.get("id") == current:
                    assert "error" not in value, method
                    return value["result"]

    async def evaluate(self, expression):
        result = await self.call(
            "Runtime.evaluate", {"expression": expression, "returnByValue": True}
        )
        assert "exceptionDetails" not in result
        return result["result"].get("value")

    async def edit(self, source, *, offline=False):
        selector = ".jp-NotebookPanel .jp-CodeCell .cm-content"
        target = "document.querySelector(" + json.dumps(selector) + ")"
        # A dialog with an asynchronously rendered body can already be on
        # screen while focus is still in CodeMirror. Recheck both conditions
        # immediately before selecting text and again before replacing it.
        focused = ("document.visibilityState === 'visible' && document.hasFocus()"
                   " && !document.querySelector('.jp-Dialog, dialog[open], #jupyterlab-splash')"
                   " && document.activeElement === " + target)
        status = {}
        cancelled = False

        async def focus_editor():
            nonlocal cancelled
            # A different tab can take focus after the initial activation.
            # Check visibility without Chrome's headless focus emulation first.
            if status:
                await self.call("Emulation.setFocusEmulationEnabled", {"enabled": False})
            await self.call("Page.bringToFront")
            status["visible"] = await self.evaluate("document.visibilityState === 'visible'")
            if not status["visible"]:
                return False
            # Two isolated profiles represent collaborators on separate desktops.
            # Only provide window focus if the headless OS left this tab inactive.
            if not await self.evaluate("document.hasFocus()"):
                await self.call("Emulation.setFocusEmulationEnabled", {"enabled": True})
            # Both real editors send didOpen to the same auto-detected language
            # server in CI. Match only this file's redundant-open notification.
            # Never accept a choice or resolve a file conflict.
            prompt = await self.evaluate("""(() => {
                const dialog = document.activeElement?.closest('.jp-Dialog');
                if (!dialog || !dialog.querySelector('.jp-mod-reject')) return null;
                if (document.querySelectorAll('.jp-Dialog, dialog[open]').length !== 1) return null;
                const title = dialog.querySelector('.jp-Dialog-header')?.textContent.trim();
                if (['Select Kernel', 'Build Recommended'].includes(title)) return title;
                const notice = """ + json.dumps(self.open_notice) + """;
                const body = dialog.querySelector('.jp-Dialog-body')?.textContent.trim();
                const buttons = dialog.querySelectorAll('.jp-Dialog-footer .jp-Dialog-button');
                if (""" + json.dumps(offline) + """ && !navigator.onLine &&
                    title === 'Server Connection Error' &&
                    body === 'A connection to the Jupyter server could not be established.\\n' +
                        'JupyterLab will continue trying to reconnect.\\n' +
                        'Check your network connection or Jupyter server configuration.' &&
                    buttons.length === 1 && buttons[0].matches('.jp-mod-reject') &&
                    buttons[0].textContent.trim() === 'Close' &&
                    !dialog.querySelector('.jp-mod-warn, input:checked, select, textarea') &&
                    !dialog.querySelector('input:not([type=checkbox])'))
                    return 'offline connection notice';
                if (notice && title === 'Message from basedpyright' && body === notice
                    && !dialog.querySelector('.jp-mod-warn, input, select, textarea')
                    && buttons.length === 2 && buttons[0].matches('.jp-mod-reject')
                    && buttons[0].textContent.trim() === 'Cancel'
                    && buttons[1].textContent.trim() === 'Ok') return 'basedpyright duplicate open';
                return null;
            })()""")
            # The deliberate offline interval can raise a connection notice
            # even after the first edit. Never opt out of future warnings.
            can_close = not self.typed or prompt == 'offline connection notice'
            if prompt and not cancelled and can_close:
                cancelled = True
                self.duplicate_open |= prompt == "basedpyright duplicate open"
                print("Cancelling JupyterLab prompt with Escape:", prompt, file=sys.stderr)
                for action in ("rawKeyDown", "keyUp"):
                    await self.call("Input.dispatchKeyEvent", {
                        "type": action, "key": "Escape", "code": "Escape",
                        "windowsVirtualKeyCode": 27,
                    })
                return False
            status.update(await self.evaluate("""(() => {
                const editor = """ + target + """;
                const editable = !!editor?.isContentEditable;
                const rendered = !!editor?.getClientRects().length;
                const noDialog = !document.querySelector('.jp-Dialog, dialog[open]');
                const restored = !document.getElementById('jupyterlab-splash');
                if (noDialog && restored && editable && rendered) editor.focus();
                return {noDialog, restored, editable, rendered, page: document.hasFocus(),
                        active: !!editor && document.activeElement === editor};
            })()"""))
            return all(status.values())

        try:
            await wait_for(focus_editor, 5)
            await self.type_in_editor(focused, source)
        except TimeoutError as error:
            # Report only fixed categories, never page contents or credentials.
            status.update(await self.evaluate("""(() => {
                const active = document.activeElement;
                return {inCell: !!active?.closest('.jp-Cell'),
                        inDialog: !!active?.closest('.jp-Dialog'),
                        inPanel: !!active?.closest('.jp-NotebookPanel'),
                        body: active === document.body};
            })()"""))
            raise AssertionError(f"Editor input timed out: {status}") from error
        finally:
            await self.call("Emulation.setFocusEmulationEnabled", {"enabled": False})
        await wait_for(
            lambda: self.evaluate(target + ".innerText === " + json.dumps(source))
        )

    async def type_in_editor(self, focused, source):
        assert await self.evaluate(focused)
        # The actual browser keyboard edits the foreground CodeMirror cell;
        # no synthetic mutation of Jupyter's server or model internals.
        key = {"key": "a", "code": "KeyA", "modifiers": 2, "windowsVirtualKeyCode": 65}
        await self.call("Input.dispatchKeyEvent", {"type": "rawKeyDown", **key})
        await self.call("Input.dispatchKeyEvent", {"type": "keyUp", **key})
        assert await self.evaluate(focused)
        self.typed = True
        await self.call("Input.insertText", {"text": source})


async def collaborate(root, cdp, peer):
    # Two independent headless Chrome profiles. Actual CodeMirror keyboard
    # changes on one must reach the other browser, not just a local model.
    async def marker(name):
        return (root / name).exists()

    async def churn():
        tick = 0
        while not await marker("stop_churn"):
            peer.set_cell_source(4, f"# unsaved {tick}")
            tick += 1
            await asyncio.sleep(.12)

    task = None
    offline = False
    try:
        for i in range(30):
            name = f"command-{i}"
            async def ready():
                return await marker(name) or await marker("done")
            await wait_for(ready, 150)
            if await marker("done"):
                return
            op, value = json.loads((root / name).read_text())
            if op == "hold":
                task = asyncio.create_task(churn())
            elif op == "release":
                (root / "stop_churn").touch()
                await task
            elif op in ("offline", "online"):
                await cdp.call("Network.enable")
                await cdp.call("Network.emulateNetworkConditions", {
                    "offline": op == "offline", "latency": 0,
                    "downloadThroughput": -1, "uploadThroughput": -1,
                })
                await wait_for(lambda: cdp.evaluate(
                    "navigator.onLine" if op == "online" else "!navigator.onLine"
                ), 10)
                if op == "offline":
                    assert await cdp.evaluate("window.closeTestRoom()") == 1
                await wait_for(lambda: cdp.evaluate(
                    "window.testRoomCount() === " + ("0" if op == "offline" else "1")
                ), 15)
                offline = op == "offline"
            elif op == "edit":
                await cdp.edit(value, offline=offline)
                if offline:
                    assert await cdp.evaluate("!navigator.onLine && window.testRoomCount() === 0")
                if cdp.duplicate_open:
                    (root / "duplicate-open").touch()
            elif op == "position":
                async def positioned():
                    return await cdp.evaluate(
                        "document.querySelector('.jp-NotebookPanel .jp-CodeCell .cm-content')"
                        ".innerText.includes(" + json.dumps(value)+")")
                await wait_for(positioned, 18)
            elif op == "headless":
                async def visible_initial():
                    return await cdp.evaluate("""(() => {
                        const cell = document.querySelector('.jp-NotebookPanel .jp-CodeCell');
                        return cell?.querySelector('.cm-content')?.innerText
                                .includes("print('c1-real-output')") &&
                            cell?.querySelector('.jp-OutputArea')?.innerText
                                .includes('c1-real-output');
                    })()""")
                await wait_for(visible_initial, 18)
                assert peer._doc.ycells[0].get("id") == "same-cloned-id"
            elif op in ("outputs", "cleared"):
                async def rendered():
                    return await cdp.evaluate("""(() => {
                        const cell = document.querySelectorAll(
                            '.jp-NotebookPanel .jp-CodeCell')[""" + str(int(value)) + """];
                        if (!cell || !cell.innerText.includes('fresh-result')) return false;
                        const area = cell.querySelector('.jp-OutputArea');
                        const img = area?.querySelector('img');
                        const fresh = area?.innerText.includes('fresh-result');
                        return """ + ("fresh && img?.naturalWidth === 1 && img?.naturalHeight === 1"
                                  if op == "outputs" else "!fresh && !img") + """;
                    })()""")
                await wait_for(rendered, 18)
            elif op == "move":
                doc = peer._doc
                with doc.ycells.doc.transaction():
                    cell = doc.create_ycell(doc.ycells[0].to_py())
                    del doc.ycells[0]
                    doc.ycells.insert(1,cell)
            else:
                assert op == "see"
                async def visible():
                    return await cdp.evaluate(
                        "Array.from(document.querySelectorAll('.jp-NotebookPanel .cm-content'))"
                        ".some(e=>e.innerText.includes(" + json.dumps(value)+"))")
                await wait_for(visible, 18)
            (root / f"ack-{i}").touch()
    finally:
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def main(c):
    root = pathlib.Path(c["markers"])
    browser = shutil.which("google-chrome") or shutil.which("chromium")
    assert browser, "Hosted Chrome executable missing"
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
    }
    env["NO_PROXY"] = "127.0.0.1,localhost"
    web = requests.Session()
    web.trust_env = False
    auth = {"Authorization": "token " + c["token"]}
    # Separate profile, local fixture only; Chrome's sandbox is not disabled.
    process = subprocess.Popen(
        [
            browser,
            "--headless=new",
            "--window-size=1620,980",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--disable-background-networking",
            "--no-first-run",
            "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={root / 'chrome'}",
            "about:blank",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )
    try:

        async def port_ready():
            assert process.poll() is None, "Chrome exited before opening the fixture"
            path = root / "chrome" / "DevToolsActivePort"
            return int(path.read_text().splitlines()[0]) if path.exists() else None

        port = await wait_for(port_ready, 20)
        pages = web.get(f"http://127.0.0.1:{port}/json/list", timeout=5).json()
        page = next(p for p in pages if p["type"] == "page")
        async with websockets.connect(
            page["webSocketDebuggerUrl"], proxy=None, max_size=4 * 1024 * 1024
        ) as ws:
            cdp = CDP(ws, c.get("notebook_uri"))
            version = await cdp.call("Browser.getVersion")
            if c.get("disconnect_room"):
                # Browser offline emulation alone leaves established sockets
                # alive. Close only this disposable page's local RTC channel.
                await cdp.call("Page.enable")
                await cdp.call("Page.addScriptToEvaluateOnNewDocument", {"source": """
                    (() => {
                        const rooms = new Set();
                        const active = () => Array.from(rooms).filter(s => s.readyState === 1);
                        window.WebSocket = class extends WebSocket {
                            constructor(url, ...params) {
                                super(url, ...params);
                                const endpoint = new URL(url, location.href);
                                const path = decodeURIComponent(endpoint.pathname);
                                const prefix = '/api/collaboration/room/json:notebook:';
                                if (endpoint.host !== location.host ||
                                    !path.startsWith(prefix)) return;
                                rooms.add(this);
                                this.addEventListener('close', () => rooms.delete(this));
                                if (!navigator.onLine) this.close();
                            }
                        };
                        window.testRoomCount = () => active().length;
                        window.closeTestRoom = () => {
                            const open = active();
                            for (const socket of open) socket.close();
                            return open.length;
                        };
                    })()
                """})
            # Each collaborator owns its layout but opens the same RTC file.
            lab = "/lab/workspaces/" + root.name if c.get("collaborate") else "/lab"
            url = c["url"] + lab + "/tree/analysis.ipynb?" + urlencode({"token": c["token"]})
            await cdp.call("Page.navigate", {"url": url})
            await wait_for(
                lambda: cdp.evaluate("""(() => {
              const selector='.jp-NotebookPanel .jp-CodeCell .cm-content';
              const cells=document.querySelectorAll(selector);
              const idle = '.jp-NotebookPanel .jp-Notebook-ExecutionIndicator[data-status="idle"]';
              return !document.getElementById('jupyterlab-splash') && !!document.querySelector(idle)
                  && cells.length>=2 && cells[0].innerText.includes('c1-real-output'); })()"""),
                45,
            )
            # An actual second RTC client shares the graphical document; a
            # separate clone with the same cell ID establishes distinct scope.
            if c.get("disconnect_room"):
                assert await cdp.evaluate("typeof window.testRoomCount") == "function"
                room_count = await cdp.evaluate("window.testRoomCount()")
                assert room_count == 1, ("unexpected live notebook connection count", room_count)
            async with contextlib.AsyncExitStack() as stack:
                peers = []
                ids = []
                for name in ("analysis.ipynb", "clone.ipynb"):
                    # A second direct Contents GET intentionally revokes the original
                    # proof. Only the first client seeds this already-open clone.
                    second = c.get("collaborate") and root.name == "chrome-1"
                    if name == "clone.ipynb" and not second:
                        response = web.get(
                            c["url"] + "/api/contents/" + name, headers=auth, timeout=5
                        )
                        response.raise_for_status()
                    response = web.put(
                        c["url"] + "/api/collaboration/session/" + name,
                        json={"format": "json", "type": "notebook"},
                        headers=auth,
                        timeout=5,
                    )
                    response.raise_for_status()
                    info = response.json()
                    ids.append(info["fileId"])
                    uri = (
                        c["url"].replace("http://", "ws://")
                        + "/api/collaboration/room/json:notebook:"
                        + info["fileId"]
                        + "?"
                        + urlencode({"sessionId": info["sessionId"]})
                    )
                    peer = await stack.enter_async_context(
                        NbModelClient(uri, additional_headers=auth, close_timeout=2)
                    )
                    assert peer.synced
                    peers.append(peer)
                assert len(set(ids)) == 2
                assert "c1-real-output" in str(peers[0].get_cell_source(0))
                assert "c1-clone-only" in str(peers[1].get_cell_source(0))
                (root / "ready").write_text(
                    json.dumps(
                        {
                            "chrome": version["product"],
                            "jupyterlab": importlib.metadata.version("jupyterlab"),
                            "rtc": importlib.metadata.version("jupyter-server-ydoc"),
                            "distinct_file_ids": True,
                        }
                    )
                )

                async def marker(name):
                    return (root / name).exists()

                if c.get("collaborate"):
                    await collaborate(root, cdp, peers[0])
                    return
                await wait_for(lambda: marker("edit"), 180)

                async def churn():
                    tick = 0
                    while not (root / "finish_edits").exists():
                        peers[0].set_cell_source(1, f"# concurrent frontend edit {tick}")
                        tick += 1
                        await asyncio.sleep(0.10)

                keep_dirty = asyncio.create_task(churn())
                try:
                    await cdp.edit('print("c1-live-unsaved")')

                    async def seen():
                        return "c1-live-unsaved" in str(peers[0].get_cell_source(0))

                    await wait_for(seen, 10)
                    (root / "edited").write_text("real graphical edit synced")
                    await wait_for(lambda: marker("finish_edits"), 60)
                finally:
                    keep_dirty.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await keep_dirty
                (root / "edits_finished").write_text("done")
                async def next_stage():
                    return await marker("post_busy") or await marker("done")
                await wait_for(next_stage, 90)
                if await marker("post_busy"):
                    await cdp.edit('print("c1-post-busy-rtc")')
                    async def late_seen():
                        return "c1-post-busy-rtc" in str(peers[0].get_cell_source(0))
                    await wait_for(late_seen,20)
                    (root / "post_busy_synced").write_text("late real browser edit synced")
                await wait_for(lambda: marker("done"), 90)
    finally:
        web.close()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


asyncio.run(main(json.loads(sys.stdin.readline())))
'''


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_frontend_worker_source_compiles() -> None:
    _ = compile(_FRONTEND, "<hosted-document-frontend>", "exec")


def _tiny_png() -> str:
    """One original RGB pixel with valid PNG chunk framing and checksums."""

    def chunk(kind: bytes, payload: bytes) -> bytes:
        framed = kind + payload
        return struct.pack(">I", len(payload)) + framed + struct.pack(">I", zlib.crc32(framed))

    raw = b"\x89PNG\r\n\x1a\n"
    raw += chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    raw += chunk(b"IDAT", zlib.compress(b"\x00\x12\x34\x56"))
    raw += chunk(b"IEND", b"")
    return base64.b64encode(raw).decode("ascii")


def test_fixture_png_is_decodable_and_has_exact_chunk_crc() -> None:
    raw = base64.b64decode(_tiny_png(), validate=True)
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    position = 8
    chunks: dict[bytes, bytes] = {}
    while position < len(raw):
        length = int.from_bytes(raw[position : position + 4], "big")
        kind = raw[position + 4 : position + 8]
        payload = raw[position + 8 : position + 8 + length]
        expected = int.from_bytes(raw[position + 8 + length : position + 12 + length], "big")
        assert zlib.crc32(kind + payload) == expected
        chunks[kind] = payload
        position += 12 + length
    assert position == len(raw)
    assert list(chunks) == [b"IHDR", b"IDAT", b"IEND"]
    assert chunks[b"IHDR"] == struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    assert zlib.decompress(chunks[b"IDAT"]) == b"\x00\x12\x34\x56"


def _make_notebook(path: Path, source: str) -> None:
    def cell(code: str, name: str) -> dict[str, JsonValue]:
        return {
            "cell_type": "code",
            "id": name,
            "metadata": {},
            "source": code,
            "execution_count": None,
            "outputs": [],
        }

    notebook: dict[str, JsonValue] = {
        "cells": [
            cell(source, "same-cloned-id"),
            cell("# idle auxiliary", "extra-id"),
            {
                "cell_type": "markdown",
                "id": "markdown-id",
                "metadata": {},
                "source": "# Fixture markdown\nsecond line",
            },
            {"cell_type": "raw", "id": "raw-id", "metadata": {}, "source": "raw fixture"},
            cell("", "blank-id"),
        ],
        "metadata": {
            "kernelspec": {
                "display_name": "jupyter-live",
                "language": "python",
                "name": "jupyter-live",
            }
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    _ = path.write_text(json.dumps(notebook), encoding="utf-8")


async def _await_marker(process: Process, path: Path, deadline: float = 80) -> None:
    with anyio.fail_after(deadline):
        while not await anyio.Path(path).exists():
            assert process.returncode is None, (
                "Hosted real browser/RTC worker exited before marker."
            )
            await anyio.sleep(0.05)


async def _open_frontend(
    info: SessionInfo,
    token: str,
    markers: Path,
    *,
    collaborate: bool = False,
    disconnect_room: bool = False,
) -> Process:
    # diff-guard-ok: fixed test worker, exact selected interpreter, secret only via stdin.
    process = await anyio.open_process(
        [info.python, "-I", "-c", _FRONTEND],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=None,
        start_new_session=True,
    )
    assert process.stdin is not None
    await process.stdin.send(
        json.dumps(
            {
                "url": info.url,
                "token": token,
                "markers": str(markers),
                "collaborate": collaborate,
                "disconnect_room": disconnect_room,
                "notebook_uri": (Path(info.project) / "analysis.ipynb").as_uri()
                if collaborate
                else None,
            }
        ).encode()
        + b"\n"
    )
    await process.stdin.aclose()
    return process


def _source(path: Path) -> str:
    document = cast("dict[str, object]", json.loads(path.read_text(encoding="utf-8")))
    cells = cast("list[dict[str, object]]", document["cells"])
    return str(cells[0]["source"])


def _saved_edit_visible(path: Path) -> bool:
    # The server may have truncated the file for its in-place autosave.
    # Only the bounded post-edit poll can wait for a nonempty snapshot.
    try:
        source = _source(path)
    except json.JSONDecodeError as error:
        if error.doc:
            raise
        return False
    return "c1-live-unsaved" in source


def test_save_poll_requires_the_complete_edit(tmp_path: Path) -> None:
    path = tmp_path / "autosave.ipynb"
    _ = path.write_text('{"cells":[{"source":"old"}]}', encoding="utf-8")
    assert not _saved_edit_visible(path)
    with path.open("w", encoding="utf-8") as writer:
        assert not _saved_edit_visible(path)
        with pytest.raises(json.JSONDecodeError):
            _ = _source(path)
        _ = writer.write('{"cells":[{"source":"c1-live-unsaved"}]}')
    assert _saved_edit_visible(path)
    _ = path.write_text("invalid", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        _ = _saved_edit_visible(path)


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.parametrize("persistent", [False, True, "auto", "flight-direct", "flight-relay"])
# diff-guard-ok: complete actual frontend and normal MCP lifecycle causal proof.
async def test_real_ordinary_reads_survive_backend_loss_with_live_document_identity(  # noqa: PLR0915, C901, PLR0912
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    persistent: bool | Literal["auto", "flight-direct", "flight-relay"],
) -> None:
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    assert sys.platform == "linux"
    env = await run_sync(inspect_environment, Path(python))
    assert env.ready
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    project, markers = tmp_path / "project", tmp_path / "markers"
    for directory in (project, markers, tmp_path / "home"):
        await anyio.Path(directory).mkdir()
    original, clone = project / "analysis.ipynb", project / "clone.ipynb"
    cell_effect = project / "c1-effect"
    image_data = _tiny_png()
    source = "\n".join(
        (
            # Brief notebook reads expose the first source line only.
            'print("c1-real-output", 6 * 7)',
            f'with open({str(cell_effect)!r}, "a") as stream: stream.write("once\\n")',
            "from IPython.display import Image, display",
            "import base64",
            f"display(Image(data=base64.b64decode({image_data!r})))",
        )
    )
    await run_sync(_make_notebook, original, source)
    await run_sync(_make_notebook, clone, 'print("c1-clone-only")')
    controller_marker = project / "controller-pid"
    wait_marker, release = project / "tracked-waiting", project / "tracked-release"
    effect = project / "tracked-effect"
    notices = HostNotificationRecorder()
    flight = persistent in ("flight-direct", "flight-relay")
    relay = persistent is True or persistent in ("auto", "flight-relay")
    params = (
        params_for(project, persistent=True)
        if relay
        else _direct_controller_params(project, controller_marker)
    )
    info: SessionInfo | None = None
    frontend: Process | None = None
    try:
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(
                reader,
                writer,
                read_timeout_seconds=timedelta(seconds=120),
                message_handler=notices.handle,
            ) as session,
        ):
            _ = await session.initialize()
            base_names = {tool.name for tool in (await session.list_tools()).tools}
            assert len(base_names) == 16
            started = await session.call_tool(
                "start_session",
                {
                    "project": str(project),
                    "python_path": env.python,
                    "auto_reconnect": persistent == "auto" or flight,
                },
            )
            assert not started.isError, text(started)
            info = SessionInfo.model_validate_json(text(started))
            assert info.document_profile == DOCUMENT_PROFILE
            assert info.kernel_generation
            token = await anyio.Path(info.token_file).read_text(encoding="utf-8")
            await notices.wait_count(1)
            if relay:
                parent, _ = read_endpoint(daemon_home())
                parent_pid = parent.pid
            else:
                parent_pid = await run_sync(_verified_direct_controller, controller_marker, project)
            child = await run_sync(_backend_child, parent_pid)
            direct_before = await run_sync(child_identities, parent_pid)
            assert child in direct_before
            async with create_client(info.url, token) as http:
                # Normal explicit UI session selection of the already existing
                # exact kernel, before the recovery scenario starts.
                ui = await http.post(
                    "/api/sessions",
                    json={
                        "path": original.name,
                        "name": original.name,
                        "type": "notebook",
                        "kernel": {"id": info.kernel_id},
                    },
                )
                _ = ui.raise_for_status()
                frontend = await _open_frontend(info, token, markers)
                await _await_marker(frontend, markers / "ready")
                browser = await anyio.Path(markers / "ready").read_text(encoding="utf-8")
                assert "Chrome/" in browser
                assert '"distinct_file_ids": true' in browser
                # The pinned execute_cell tool targets the active alias only.
                for alias, path in [("clone", clone.name), ("analysis", original.name)]:
                    # The frontend may request history as the panel opens.
                    # Observe idle before selection without repeating any tool.
                    await wait_idle(info, token)
                    opened = await session.call_tool(
                        "use_notebook", {"notebook_name": alias, "notebook_path": path}
                    )
                    assert not opened.isError, (alias, text(opened))
                    assert f"Successfully activate notebook '{alias}'" in text(opened)
                if persistent == "auto":
                    await _check_auto_reconnect(session, child, parent_pid, info)
                    assert not await anyio.Path(cell_effect).exists()
                execution: dict[str, JsonValue] = {"cell_index": 0}
                if persistent == "auto":
                    execution["operation_id"] = str(uuid.uuid4())
                executed = await session.call_tool("execute_cell", execution)
                assert not executed.isError, text(executed)
                assert "c1-real-output 42" in text(executed)
                assert await anyio.Path(cell_effect).read_text(encoding="utf-8") == "once\n"
                await wait_idle(info, token)
                if flight:
                    await _check_inflight_reads(session, parent_pid, info, frontend, markers)
                    assert await anyio.Path(cell_effect).read_text(encoding="utf-8") == "once\n"
                    return
                if persistent == "auto":
                    assert await session.call_tool("execute_cell", execution) == executed
                    assert await anyio.Path(cell_effect).read_text(encoding="utf-8") == "once\n"
                    saved = await session.call_tool(
                        "read_execution_receipt",
                        {
                            "kind": "notebook",
                            "state_dir": info.state_dir,
                            "operation_id": execution["operation_id"],
                        },
                    )
                    assert not saved.isError
                    assert '"state":"RETURNED"' in text(saved)
                    reread = await session.call_tool(
                        "read_cell", {"cell_index": 0, "include_outputs": True}
                    )
                    _check_outputs(reread)
                    after = await http.get("/api/kernels")
                    _ = after.raise_for_status()
                    assert [
                        k.id for k in TypeAdapter(list[KernelInfo]).validate_json(after.content)
                    ] == [info.kernel_id]
                    return
                before = await session.call_tool(
                    "read_cell", {"notebook_name": "analysis", "cell_index": 0}
                )
                assert not before.isError
                _check_outputs(before)
                assert before.structuredContent is None
                brief = await session.call_tool("read_notebook", {"notebook_name": "analysis"})
                assert not brief.isError
                assert "c1-real-output" in text(brief)
                parity_requests: list[tuple[str, dict[str, JsonValue]]] = [
                    (
                        "read_notebook",
                        {
                            "notebook_name": "analysis",
                            "response_format": "detailed",
                            "start_index": 0,
                            "limit": 0,
                        },
                    ),
                    ("read_notebook", {"notebook_name": "analysis", "start_index": 1, "limit": 2}),
                    ("read_notebook", {"notebook_name": "analysis", "start_index": 99, "limit": 0}),
                    (
                        "read_cell",
                        {"notebook_name": "analysis", "cell_index": 0, "include_outputs": False},
                    ),
                    (
                        "read_cell",
                        {"notebook_name": "analysis", "cell_index": 0, "include_outputs": True},
                    ),
                    (
                        "read_cell",
                        {"notebook_name": "analysis", "cell_index": 2, "include_outputs": False},
                    ),
                    (
                        "read_cell",
                        {"notebook_name": "analysis", "cell_index": 3, "include_outputs": False},
                    ),
                    (
                        "read_cell",
                        {"notebook_name": "analysis", "cell_index": 4, "include_outputs": False},
                    ),
                    ("read_cell", {"notebook_name": "analysis", "cell_index": 99}),
                ]
                parity_results: list[CallToolResult] = []
                for tool, args in parity_requests:
                    healthy = await session.call_tool(tool, args)
                    assert not healthy.isError
                    parity_results.append(healthy)
                # Explicit same-alias use is allowed on the healthy route;
                # verify the actual implicit pointer rather than infer from text.
                _ = await session.call_tool(
                    "use_notebook", {"notebook_name": "clone", "notebook_path": clone.name}
                )
                implicit_before = await session.call_tool("read_cell", {"cell_index": 0})
                assert not implicit_before.isError
                assert "c1-clone-only" in text(implicit_before)
                operation = str(uuid.uuid4())
                code = "\n".join(
                    (
                        "from pathlib import Path",
                        "import os, time",
                        f"with open({str(effect)!r}, 'a', encoding='utf-8') as f:",
                        "    f.write('tracked-effect\\n'); f.flush(); os.fsync(f.fileno())",
                        f"Path({str(wait_marker)!r}).touch()",
                        f"while not Path({str(release)!r}).exists(): time.sleep(0.05)",
                        "print('c1-original-tracked-output', flush=True)",
                    )
                )
                submitted = record(
                    await session.call_tool(
                        "submit_tracked_code", {"operation_id": operation, "code": code}
                    )
                )
                assert submitted.state == "SUBMITTED"
                assert submitted.uid is not None
                with anyio.fail_after(20):
                    while not await anyio.Path(wait_marker).exists():  # noqa: ASYNC110
                        await anyio.sleep(0.05)
                original_kernels = await http.get("/api/kernels")
                _ = original_kernels.raise_for_status()
                assert [
                    x.id
                    for x in TypeAdapter(list[KernelInfo]).validate_json(original_kernels.content)
                ] == [info.kernel_id]
                original_sessions = await http.get("/api/sessions")
                _ = original_sessions.raise_for_status()
                # Recheck the same backend and observers, including PID reuse, before injection.
                assert await run_sync(child_identities, parent_pid) == direct_before
                # Match the exact real child, kill it, never call repair/attach/use.
                os.kill(child, signal.SIGKILL)
                with anyio.fail_after(15):
                    while True:
                        status = await session.call_tool("session_info", {})
                        assert not status.isError
                        if (status.structuredContent or {}).get(
                            "document_read_continuity"
                        ) == "bound_pending_verification":
                            break
                        await anyio.sleep(0.05)
                assert not child_alive(child)
                dead_kernel = await http.get(f"/api/kernels/{info.kernel_id}")
                _ = dead_kernel.raise_for_status()
                connection_baseline = cast("dict[str, object]", dead_kernel.json())["connections"]
                assert isinstance(connection_baseline, int)
                names = {tool.name for tool in (await session.list_tools()).tools}
                assert names == base_names | {"read_cell", "read_notebook"}
                assert notices.count >= 2
                # While the original known UID is busy, ordinary document
                # reads refuse without consuming/replaying that execution.
                busy = await session.call_tool(
                    "read_cell", {"notebook_name": "clone", "cell_index": 0}
                )
                assert busy.isError
                assert "busy" in text(busy).lower()
                _ = await anyio.Path(release).write_text("go", encoding="utf-8")
                await wait_idle(info, token)
                with anyio.fail_after(20):
                    while True:
                        recovered = await run_sync(
                            ExecutionLedger(Path(info.state_dir)).read, operation
                        )
                        if recovered.state == "OBSERVED":
                            break
                        assert recovered.state in {"SUBMITTED", "RECONCILING"}
                        await anyio.sleep(0.05)
                receipt = record(
                    await session.call_tool(
                        "read_execution_receipt",
                        {"state_dir": info.state_dir, "operation_id": operation},
                    )
                )
                assert receipt == recovered
                assert receipt.uid == submitted.uid
                assert receipt.receipt is not None
                assert receipt.receipt.status == "ok"
                assert "c1-original-tracked-output" in json.dumps(receipt.receipt.outputs)
                assert await anyio.Path(effect).read_text(encoding="utf-8") == "tracked-effect\n"
                implicit_after = await session.call_tool("read_cell", {"cell_index": 0})
                assert not implicit_after.isError
                assert implicit_after.content == implicit_before.content
                for (tool, args), healthy in zip(parity_requests, parity_results, strict=True):
                    degraded = await session.call_tool(tool, args)
                    assert not degraded.isError
                    assert degraded.content == healthy.content
                    assert degraded.structuredContent == healthy.structuredContent
                unknown = await session.call_tool(
                    "read_cell", {"notebook_name": "not-selected", "cell_index": 0}
                )
                assert unknown.isError
                assert {
                    "execute_cell",
                    "use_notebook",
                    "_jupyter_live_document_selection_v1",
                }.isdisjoint(names)
                same = await session.call_tool("read_notebook", {"notebook_name": "analysis"})
                assert not same.isError
                assert same.content == brief.content
                assert same.structuredContent == brief.structuredContent
                _ = await anyio.Path(markers / "edit").write_text("go", encoding="utf-8")
                await _await_marker(frontend, markers / "edited", 20)
                assert "c1-live-unsaved" not in await run_sync(_source, original)
                started_read = time.perf_counter()
                live = await session.call_tool(
                    "read_cell", {"notebook_name": "analysis", "cell_index": 0}
                )
                observed = text(live)
                assert not live.isError
                assert "c1-live-unsaved" in observed
                _check_outputs(live)
                assert live.structuredContent is None
                # Repeated dirty frontend updates keep the actual disk source old.
                assert "c1-live-unsaved" not in await run_sync(_source, original)
                latency = (time.perf_counter() - started_read) * 1000
                other = await session.call_tool("read_cell", {"cell_index": 0})
                assert not other.isError
                assert "c1-clone-only" in text(other)
                assert "c1-live-unsaved" not in text(other)
                _ = await anyio.Path(markers / "finish_edits").write_text("go", encoding="utf-8")
                await _await_marker(frontend, markers / "edits_finished", 10)
                with anyio.fail_after(15):
                    while not await run_sync(_saved_edit_visible, original):  # noqa: ASYNC110
                        await anyio.sleep(0.1)
                # Existing room survives ordinary save and a real same-inode rename.
                identity = await run_sync(original.stat)
                renamed = project / "renamed.ipynb"
                change = await http.patch(
                    f"/api/contents/{original.name}", json={"path": renamed.name}
                )
                _ = change.raise_for_status()
                assert (await run_sync(renamed.stat)).st_ino == identity.st_ino
                await anyio.sleep(2.0)
                renamed_read = await session.call_tool(
                    "read_cell", {"notebook_name": "analysis", "cell_index": 0}
                )
                assert not renamed_read.isError
                assert "c1-live-unsaved" in text(renamed_read)
                # A later independent full disk GET revokes this proof BEFORE
                # any external read/apply, even when the bytes are unchanged.
                full = await http.get(f"/api/contents/{renamed.name}", params={"content": 1})
                _ = full.raise_for_status()
                denied = await session.call_tool(
                    "read_cell", {"notebook_name": "analysis", "cell_index": 0}
                )
                assert denied.isError
                still_other = await session.call_tool(
                    "read_cell", {"notebook_name": "clone", "cell_index": 0}
                )
                assert not still_other.isError
                assert "c1-clone-only" in text(still_other)
                if persistent:
                    database = Path(info.state_dir) / "data" / "file_id_manager.db"
                    assert database.is_file()
                    with closing(sqlite3.connect(database, timeout=0.5)) as locker:
                        _ = locker.execute("BEGIN EXCLUSIVE")
                        busy_started = time.perf_counter()
                        blocked = await session.call_tool(
                            "read_cell", {"notebook_name": "clone", "cell_index": 0}
                        )
                        assert blocked.isError
                        elapsed = time.perf_counter() - busy_started
                        # Receipt read is local and uses the original persisted UID.
                        while_locked = record(
                            await session.call_tool(
                                "read_execution_receipt",
                                {"state_dir": info.state_dir, "operation_id": operation},
                            )
                        )
                        assert while_locked == receipt
                        await anyio.sleep(max(0.0, 5.5 - elapsed))
                        locker.rollback()
                    _ = await anyio.Path(markers / "post_busy").write_text("go", encoding="utf-8")
                    await _await_marker(frontend, markers / "post_busy_synced", 25)
                    recovered_stock = await http.get(
                        f"/api/contents/{clone.name}", params={"content": 1}
                    )
                    _ = recovered_stock.raise_for_status()
                    with capsys.disabled():
                        print(  # noqa: T201
                            "C1B_REAL_HELD_FILEID_LOCK",
                            f"ordinary_read_elapsed_ms={elapsed * 1000:.2f}",
                            "same_saved_uid=1 late_rtc_progress=1 stock_read=1",
                        )
                else:
                    revoked_clone = await http.get(
                        f"/api/contents/{clone.name}", params={"content": 1}
                    )
                    _ = revoked_clone.raise_for_status()
                last = await session.call_tool(
                    "read_cell", {"notebook_name": "clone", "cell_index": 0}
                )
                assert last.isError
                assert {tool.name for tool in (await session.list_tools()).tools} == base_names
                after = await http.get("/api/kernels")
                _ = after.raise_for_status()
                assert [
                    x.id for x in TypeAdapter(list[KernelInfo]).validate_json(after.content)
                ] == [info.kernel_id]
                sessions = await http.get("/api/sessions")
                _ = sessions.raise_for_status()
                original_ids = {
                    x["id"] for x in cast("list[dict[str, str]]", original_sessions.json())
                }
                after_ids = {x["id"] for x in cast("list[dict[str, str]]", sessions.json())}
                assert after_ids == original_ids
                assert not await run_sync(_has_backend_child, parent_pid)
                survivors = {pid: born for pid, born in direct_before.items() if pid != child}
                assert await run_sync(child_identities, parent_pid) == survivors
                final_kernel = await http.get(f"/api/kernels/{info.kernel_id}")
                _ = final_kernel.raise_for_status()
                connections = cast("dict[str, object]", final_kernel.json())["connections"]
                assert isinstance(connections, int)
                assert connections <= connection_baseline
                assert await anyio.Path(cell_effect).read_text(encoding="utf-8") == "once\n"
                if persistent:
                    assert (await run_sync(lambda: read_endpoint(daemon_home())))[
                        0
                    ].pid == parent_pid
                else:
                    assert child_alive(parent_pid)
                _ = await anyio.Path(markers / "done").write_text("done", encoding="utf-8")
                with anyio.fail_after(20):
                    assert await frontend.wait() == 0
                with capsys.disabled():
                    # diff-guard-ok: only test fixture versions and aggregate no-repair metrics.
                    print(  # noqa: T201
                        " ".join(
                            (
                                "JUPYTER_ORDINARY_DOCUMENT_RECOVERY",
                                browser,
                                "new_kernels=0",
                                "new_backends=0",
                                "manual_repair_calls=0",
                                "notebook_effects=1",
                                "tracked_effects=1 same_uid=1",
                                f"mode={'relay' if persistent else 'direct'}",
                                f"unsaved_read_ms={latency:.3f}",
                            )
                        )
                    )
    finally:
        if not await anyio.Path(release).exists():
            _ = await anyio.Path(release).write_text("cleanup", encoding="utf-8")
        if frontend is not None and frontend.returncode is None:
            _ = await anyio.Path(markers / "done").write_text("cleanup", encoding="utf-8")
            _ = await anyio.Path(markers / "finish_edits").write_text("cleanup", encoding="utf-8")
            _ = await anyio.Path(markers / "edit").write_text("cleanup", encoding="utf-8")
            with anyio.move_on_after(5):
                _ = await frontend.wait()
            if frontend.returncode is None:
                os.killpg(frontend.pid, signal.SIGTERM)
                with anyio.move_on_after(10):
                    _ = await frontend.wait()
                if frontend.returncode is None:
                    os.killpg(frontend.pid, signal.SIGKILL)
                    _ = await frontend.wait()
        if frontend is not None:
            await frontend.aclose()
        if relay:
            await stop_controller_daemon_if_idle()
        if info is not None:
            await stop_saved_session(Path(info.state_dir))


_PINNED_MANAGER_WITNESS: Final = """
from importlib.metadata import version
from jupyter_mcp_server.notebook_manager import NotebookManager
import base64
import json
assert version("jupyter-mcp-server")=="1.1.4"
class FixtureKernel:
    def __init__(self, identity, alive):
        self.id=identity
        self.alive=alive
    def is_alive(self): return self.alive
m=NotebookManager()
a=FixtureKernel("original",False)
b=FixtureKernel("replacement-fixture",True)
c=FixtureKernel("unaffected",True)
m._notebooks={
    "analysis":{"kernel":a,"notebook_info":{"path":"analysis.ipynb"}},
    "clone":{"kernel":c,"notebook_info":{"path":"clone.ipynb"}},
}
m._current_notebook="analysis"
calls=[]
def replacement():
    calls.append("inert_factory")
    return b
assert m.ensure_kernel_alive("analysis",replacement) is b
assert m.get_kernel("analysis") is b and m.get_kernel("clone") is c
assert m.get_notebook_path("analysis")=="analysis.ipynb" and m.get_current_notebook()=="analysis"
assert calls==["inert_factory"]
print(json.dumps({"pinned_manager":version("jupyter-mcp-server"),"alias_replaced":True,"document_path_unchanged":True,
 "other_alias_unchanged":True,
 "inert_factory_calls":len(calls),"real_kernel_calls":0}))
"""


@pytest.mark.integration
# diff-guard-ok: pinned manager method, inert factory, no real kernel or network action.
def test_actual_pinned_manager_mutation_survivor_witness() -> None:
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    completed = subprocess.run(  # noqa: S603
        [python, "-I", "-B", "-c", _PINNED_MANAGER_WITNESS],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    result = cast("object", json.loads(completed.stdout))
    assert result == {
        "pinned_manager": "1.1.4",
        "alias_replaced": True,
        "document_path_unchanged": True,
        "other_alias_unchanged": True,
        "inert_factory_calls": 1,
        "real_kernel_calls": 0,
    }


def _check_outputs(response: CallToolResult) -> None:
    assert not response.isError
    assert "c1-real-output 42" in text(response)
    assert [
        (item.mimeType, item.data) for item in response.content if isinstance(item, ImageContent)
    ] == [("image/png", _tiny_png())]


async def _check_auto_reconnect(
    session: ClientSession, child: int, parent_pid: int, info: SessionInfo
) -> None:
    names = {tool.name for tool in (await session.list_tools()).tools}
    assert names >= NOTEBOOK_TOOLS
    assert await run_sync(_backend_child, parent_pid) == child
    os.kill(child, signal.SIGKILL)
    with anyio.fail_after(55):
        while True:
            status = await session.call_tool("session_info", {})
            detail = status.structuredContent or {}
            assert detail.get("notebook_rebind") not in {"unverified", "selection_required"}, detail
            if detail.get("transport_reconnections") == 1:
                assert SessionInfo.model_validate_json(text(status)) == info
                assert detail.get("notebook_rebind") == "restored"
                break
            await anyio.sleep(0.1)
    assert await run_sync(_backend_child, parent_pid) != child
    assert {tool.name for tool in (await session.list_tools()).tools} == names
    original = await session.call_tool("read_cell", {"cell_index": 0})
    assert "c1-real-output" in text(original)
    clone = await session.call_tool("read_cell", {"cell_index": 0, "notebook_name": "clone"})
    assert "c1-clone-only" in text(clone)
    for alias in ("clone", "analysis"):
        selected = await session.call_tool(
            "use_notebook", {"notebook_name": alias, "notebook_path": f"{alias}.ipynb"}
        )
        assert not selected.isError, text(selected)
        active = await session.call_tool("read_cell", {"cell_index": 0})
        assert not active.isError
        assert ("c1-clone-only" if alias == "clone" else "c1-real-output") in text(active)


async def _interrupt_read(
    session: ClientSession, parent: int, info: SessionInfo, name: str, args: dict[str, JsonValue]
) -> CallToolResult:
    """Hold only this controller's selected child until the original call is outstanding."""
    journal = ToolJournal(Path(info.state_dir))
    operation = str(uuid.uuid4())
    request = {**args, "operation_id": operation}
    child = await run_sync(_backend_child, parent)
    answers: list[CallToolResult] = []

    async def first_request() -> None:
        answers.append(await session.call_tool(name, request))

    os.kill(child, signal.SIGSTOP)
    killed = False
    try:
        with anyio.fail_after(25):
            async with anyio.create_task_group() as tasks:
                _ = tasks.start_soon(first_request)
                while True:
                    try:
                        row = await run_sync(journal.read, operation)
                    except SessionRuntimeError:
                        assert not answers
                        await anyio.sleep(0.05)
                        continue
                    assert row.tool == name
                    assert row.state == "RUNNING"
                    break
                await anyio.sleep(0.25)
                assert not answers
                assert await run_sync(_backend_child, parent) == child
                os.kill(child, signal.SIGKILL)
                killed = True
    finally:
        if not killed and child_alive(child):
            os.kill(child, signal.SIGCONT)
    (answer,) = answers
    if answer.isError:
        _ = await session.call_tool("session_info", {})
    assert not answer.isError, text(answer)
    stored = await run_sync(journal.read, operation)
    assert stored.state == "RETURNED"
    assert stored.response == answer
    return answer


async def _check_inflight_reads(
    session: ClientSession,
    parent: int,
    info: SessionInfo,
    frontend: Process,
    markers: Path,
) -> None:
    """Read an unsaved edit across two real SDK EOFs on the original client connection."""
    path = Path(info.project) / "analysis.ipynb"
    _ = await anyio.Path(markers / "edit").write_text("go", encoding="utf-8")
    await _await_marker(frontend, markers / "edited", 20)
    cases: list[tuple[str, dict[str, JsonValue]]] = [
        ("read_cell", {"cell_index": 0, "include_outputs": True, "for_edit": False}),
        ("read_notebook", {"notebook_name": "analysis", "start_index": 0, "limit": 1}),
    ]
    for count, (name, args) in enumerate(cases, 1):
        assert "c1-live-unsaved" not in await run_sync(_source, path)
        answer = await _interrupt_read(session, parent, info, name, args)
        assert "c1-live-unsaved" in text(answer)
        assert "c1-live-unsaved" not in await run_sync(_source, path)
        if name == "read_cell":
            _check_outputs(answer)
        else:
            assert answer.structuredContent == {"result": text(answer)}
        with anyio.fail_after(45):
            while True:
                status = await session.call_tool("session_info", {})
                detail = status.structuredContent or {}
                assert detail.get("in_flight_reads_recovered") == count
                assert SessionInfo.model_validate_json(text(status)) == info
                if detail.get("transport_reconnections") == count:
                    assert detail.get("notebook_rebind") == "restored"
                    break
                await anyio.sleep(0.1)
        later = await session.call_tool("read_cell", {"cell_index": 0, "notebook_name": "clone"})
        assert "c1-clone-only" in text(later)
        assert "c1-live-unsaved" not in text(later)
    _ = await anyio.Path(markers / "finish_edits").write_text("go", encoding="utf-8")
    await _await_marker(frontend, markers / "edits_finished", 10)
    _ = await anyio.Path(markers / "done").write_text("go", encoding="utf-8")
    with anyio.fail_after(20):
        assert await frontend.wait() == 0


class _Browser:
    """One graphical RTC frontend with a private browser profile and independent commands."""

    def __init__(self, root: Path, process: Process) -> None:
        self.root: Path = root
        self.process: Process = process
        self.count: int = 0

    async def send(self, command: str, value: str = "") -> None:
        i = self.count
        self.count += 1
        pending = anyio.Path(self.root / "pending")
        _ = await pending.write_text(json.dumps([command, value]))
        _ = await pending.rename(self.root / f"command-{i}")
        await _await_marker(self.process, self.root / f"ack-{i}", 30)

    async def close(self) -> None:
        await anyio.Path(self.root / "done").touch()
        with anyio.move_on_after(10):
            _ = await self.process.wait()
        if self.process.returncode is None:
            os.killpg(self.process.pid, signal.SIGTERM)
            with anyio.move_on_after(5):
                _ = await self.process.wait()
        if self.process.returncode is None:
            os.killpg(self.process.pid, signal.SIGKILL)
            _ = await self.process.wait()
        await self.process.aclose()


async def _snapshot(session: ClientSession, index: int | None = 0) -> dict[str, JsonValue]:
    response = (
        await session.call_tool("read_notebook", {"notebook_name": "analysis", "for_edit": True})
        if index is None
        else await session.call_tool("read_cell", {"cell_index": index, "for_edit": True})
    )
    assert not response.isError, text(response)
    assert response.structuredContent
    assert response.structuredContent["revision"]
    return cast("dict[str,JsonValue]", response.structuredContent)


async def _check_conflicts(session: ClientSession, browsers: list[_Browser], path: Path) -> None:
    first, second = browsers
    await first.send("hold")
    before = await _snapshot(session)
    other = await _snapshot(session, 1)
    await first.send("edit", "print('browser-one')")
    await second.send("see", "browser-one")
    assert "browser-one" not in await anyio.Path(path).read_text()
    stale = await session.call_tool(
        "overwrite_cell_source",
        {"cell_index": 0, "cell_source": "lost", "expected_revision": before["revision"]},
    )
    assert stale.isError, text(stale)
    assert "EDIT_CONFLICT" in text(stale), text(stale)
    denied = await session.call_tool(
        "overwrite_cell_source", {"cell_index": 0, "cell_source": "lost"}
    )
    assert denied.isError, text(denied)
    assert "EDIT_CONFLICT" in text(denied)
    op = {
        "cell_index": 1,
        "old_string": "auxiliary",
        "new_string": "codex-edit",
        "expected_revision": other["revision"],
        "operation_id": str(uuid.uuid4()),
    }
    changed = await session.call_tool("edit_cell_source", op)
    assert not changed.isError, text(changed)
    assert await session.call_tool("edit_cell_source", op) == changed
    await first.send("see", "codex-edit")
    await second.send("see", "codex-edit")
    assert "browser-one" in json.dumps(await _snapshot(session))
    await second.send("edit", "print('browser-two')")
    await first.send("see", "browser-two")
    await first.send("release")
    assert "browser-two" in json.dumps(await _snapshot(session))


async def _check_publication(
    session: ClientSession, browsers: list[_Browser], project: Path
) -> None:
    marker, release = project / "executing", project / "release"
    code = "\n".join(
        [
            "import pathlib, time",
            f"with open({str(marker)!r}, 'a') as log: log.write('run')",
            "for _ in range(500):",
            f"    if pathlib.Path({str(release)!r}).exists(): break",
            "    time.sleep(.05)",
            "print('must-not-attach')",
        ]
    )
    change = await session.call_tool(
        "overwrite_cell_source",
        {
            "cell_index": 0,
            "cell_source": code,
            "expected_revision": (await _snapshot(session))["revision"],
        },
    )
    assert not change.isError, text(change)
    await browsers[1].send("see", "must-not-attach")
    run = {
        "cell_index": 0,
        "expected_revision": (await _snapshot(session))["revision"],
        "operation_id": str(uuid.uuid4()),
    }
    replies: list[CallToolResult] = []

    async def execute() -> None:
        replies.append(await session.call_tool("execute_cell", run))

    async with anyio.create_task_group() as group:
        _ = group.start_soon(execute)
        try:
            with anyio.fail_after(35):
                while not await anyio.Path(marker).exists():
                    assert not replies, text(replies[0]) if replies else ""
                    await anyio.sleep(0.05)
            await browsers[1].send("move")
            await browsers[0].send("position", "codex-edit")
            await browsers[1].send("see", "must-not-attach")
        finally:
            await anyio.Path(release).touch()
    (answer,) = replies
    assert answer.isError, text(answer)
    assert "OUTPUT_CONFLICT" in text(answer), text(answer)
    assert "must-not-attach" in text(answer)
    assert await session.call_tool("execute_cell", run) == answer
    assert await anyio.Path(marker).read_text() == "run"
    layout = await _snapshot(session, None)
    cells = cast("list[dict[str,JsonValue]]", layout["cells"])
    assert [c["id"] for c in cells[:2]] == ["extra-id", "same-cloned-id"]
    for index in (0, 1):
        actual = await _snapshot(session, index)
        assert not cast("list[dict[str,JsonValue]]", actual["cells"])[0]["outputs"]


async def _apply_revision(
    session: ClientSession,
    tool: str,
    index: int | None,
    **args: JsonValue,
) -> CallToolResult:
    snapshot = await _snapshot(session, index)
    if index is not None:
        args["cell_index"] = index
    args["expected_revision"] = snapshot["revision"]
    answer = await session.call_tool(tool, args)
    assert not answer.isError, text(answer)
    return answer


async def _check_structure(session: ClientSession, browsers: list[_Browser]) -> None:
    # A successful, image-producing run must also round-trip its output by ID.
    source = "\n".join(
        [
            "from IPython.display import Image, JSON, display",
            "import base64",
            "if 'second_run' in globals(): display(JSON({'value': 2**64-1}))",
            "second_run = True",
            "print('fresh-result')",
            f"display(Image(data=base64.b64decode({_tiny_png()!r})))",
        ]
    )
    old = await _snapshot(session, None)
    wrong_scope = await session.call_tool(
        "insert_execute_code_cell",
        {
            "cell_index": 0,
            "cell_source": "print('wrong scope')",
            "expected_revision": (await _snapshot(session))["revision"],
        },
    )
    assert wrong_scope.isError
    assert "EDIT_CONFLICT" in text(wrong_scope)
    assert (await _snapshot(session, None))["cells"] == old["cells"]
    _ = await _apply_revision(
        session, "insert_cell", None, cell_index=0, cell_source=source, cell_type="code"
    )
    stale = await session.call_tool(
        "delete_cell", {"cell_indices": [0], "expected_revision": old["revision"]}
    )
    assert stale.isError
    assert "EDIT_CONFLICT" in text(stale)
    run = await _apply_revision(session, "execute_cell", 0)
    assert "OUTPUT_APPLIED" in text(run)
    assert _tiny_png() not in text(run)
    assert any(isinstance(i, ImageContent) and i.data == _tiny_png() for i in run.content)
    first = await _snapshot(session)
    outputs = cast("list[dict[str,JsonValue]]", first["cells"])[0]["outputs"]
    assert isinstance(outputs, list)
    assert any(isinstance(o, dict) and o.get("text") == "fresh-result\n" for o in outputs)
    assert any(
        isinstance(o, dict)
        and isinstance(data := o.get("data"), dict)
        and data.get("image/png") == _tiny_png()
        for o in outputs
    )
    hidden = await session.call_tool(
        "read_cell", {"for_edit": True, "cell_index": 0, "include_outputs": False}
    )
    assert not hidden.isError
    assert '"outputs"' not in text(hidden)
    assert '"outputs"' not in json.dumps(await _snapshot(session, None))
    for browser in browsers:
        await browser.send("outputs", "0")
    # A value beyond Yjs's exact integer range must not partially replace
    # existing output. The original kernel result is still available to Codex.
    rejected = await session.call_tool(
        "execute_cell", {"cell_index": 0, "expected_revision": first["revision"]}
    )
    assert rejected.isError
    assert "OUTPUT_CONFLICT" in text(rejected)
    assert str(2**64 - 1) in json.dumps(rejected.structuredContent)
    assert (await _snapshot(session))["cells"] == first["cells"]
    _ = await _apply_revision(session, "move_cell", None, source_index=0, target_index=1)
    moved = await _snapshot(session, 1)
    assert moved["cells"] == first["cells"]
    await browsers[0].send("position", "codex-edit")
    for browser in browsers:
        await browser.send("outputs", "1")
    _ = await _apply_revision(session, "clear_cell_output", 1)
    for browser in browsers:
        await browser.send("cleared", "1")
    cleared = await _snapshot(session, 1)
    assert not cast("list[dict[str,JsonValue]]", cleared["cells"])[0]["outputs"]
    deleted = await _apply_revision(session, "delete_cell", None, cell_indices=[1])
    assert (deleted.structuredContent or {})["sources"] == [source]
    combined = await _apply_revision(
        session, "insert_execute_code_cell", None, cell_index=-1, cell_source="print(671*2)"
    )
    assert "OUTPUT_APPLIED" in text(combined)
    assert "1342" in text(combined)
    deleted = await _apply_revision(
        session, "delete_cell", None, cell_indices=[5], include_source=False
    )
    assert "671" not in text(deleted)


async def _check_old_target(session: ClientSession, revision: JsonValue) -> None:
    blocked = await session.call_tool(
        "overwrite_cell_source",
        {"cell_index": 0, "cell_source": "wrong-target", "expected_revision": revision},
    )
    assert blocked.isError
    assert "wrong-target" not in text(blocked)


async def _check_clone(session: ClientSession) -> None:
    original = await _snapshot(session)
    stamp = original["revision"]
    selected = await session.call_tool(
        "use_notebook", {"notebook_name": "clone", "notebook_path": "clone.ipynb"}
    )
    assert not selected.isError, text(selected)
    await _check_old_target(session, stamp)
    clone = await _snapshot(session)
    assert "c1-clone-only" in json.dumps(clone)
    for snapshot in (original, clone):
        assert cast("list[dict[str,JsonValue]]", snapshot["cells"])[0]["id"] == "same-cloned-id"
    selected = await session.call_tool(
        "use_notebook", {"notebook_name": "analysis", "notebook_path": "analysis.ipynb"}
    )
    assert not selected.isError, text(selected)


async def _check_restart(session: ClientSession) -> None:
    before = (await _snapshot(session))["revision"]
    restarted = await session.call_tool("restart_notebook", {"notebook_name": "analysis"})
    assert not restarted.isError, text(restarted)
    await _check_old_target(session, before)
    selected = await session.call_tool(
        "use_notebook", {"notebook_name": "analysis", "notebook_path": "analysis.ipynb"}
    )
    assert not selected.isError, text(selected)
    await _check_old_target(session, before)
    assert "codex-edit" in json.dumps(await _snapshot(session))


@pytest.mark.integration
@pytest.mark.anyio
async def test_two_live_browsers_reject_stale_cells_and_misdirected_outputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await _two_editors(tmp_path, monkeypatch, capsys, native_first=False)


@pytest.mark.integration
@pytest.mark.anyio
async def test_native_headless_room_preserves_offline_and_online_browser_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("JLM_EXPERIMENT_NATIVE_DOCUMENTS", "1")
    await _two_editors(tmp_path, monkeypatch, capsys, native_first=True)


async def _offline_return(session: ClientSession, browsers: list[_Browser]) -> None:
    first, second = browsers
    previous = (await _snapshot(session))["revision"]
    await first.send("offline")
    try:
        await first.send("edit", "print('browser-offline')")
        await anyio.sleep(0.4)
        assert "browser-offline" not in json.dumps(await _snapshot(session))
        edit = await session.call_tool(
            "overwrite_cell_source",
            {
                "cell_index": 4,
                "cell_source": "# other online edit",
                "expected_revision": (await _snapshot(session, 4))["revision"],
            },
        )
        assert not edit.isError, text(edit)
        await second.send("see", "other online edit")
    finally:
        await first.send("online")
    await second.send("see", "browser-offline")
    await first.send("see", "other online edit")
    await _check_old_target(session, previous)
    assert "browser-offline" in json.dumps(await _snapshot(session))
    assert "other online edit" in json.dumps(await _snapshot(session, 4))


async def _run_before_editors(session: ClientSession, original: Path) -> None:
    headless = await session.call_tool(
        "use_notebook", {"notebook_name": "analysis", "notebook_path": original.name}
    )
    assert not headless.isError, text(headless)
    args = {"cell_index": 0, "operation_id": str(uuid.uuid4())}
    answer = await session.call_tool("execute_cell", args)
    assert not answer.isError, text(answer)
    assert text(answer) == "c1-real-output\n"
    assert await session.call_tool("execute_cell", args) == answer
    raw = await anyio.Path(original).read_bytes()
    notebook = cast("dict[str, list[dict[str, JsonValue]]]", json.loads(raw))
    cell = notebook["cells"][0]
    assert cell["id"] == "same-cloned-id"
    assert "".join(cast("list[str]", cell["source"])) == "print('c1-real-output')"
    assert type(cell["execution_count"]) is int
    (stream,) = cast("list[dict[str, JsonValue]]", cell["outputs"])
    assert "".join(cast("list[str]", stream["text"])) == text(answer)


async def _editor_checks(
    session: ClientSession,
    browsers: list[_Browser],
    original: Path,
    *,
    native_first: bool,
) -> None:
    opened = await session.call_tool(
        "use_notebook", {"notebook_name": "analysis", "notebook_path": original.name}
    )
    assert not opened.isError, text(opened)
    if native_first:
        for browser in browsers:
            await browser.send("headless")
        _ = await _apply_revision(session, "clear_cell_output", 0)
    await _check_clone(session)
    await _check_conflicts(session, browsers, original)
    if native_first:
        await _offline_return(session, browsers)


async def _two_editors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    native_first: bool,
) -> None:
    python = os.environ.get("JUPYTER_LIVE_TEST_PYTHON")
    if python is None:
        pytest.skip("Select the locked Jupyter analysis environment.")
    project = tmp_path / "project"
    for directory in (project, tmp_path / "home"):
        await anyio.Path(directory).mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    original = project / "analysis.ipynb"
    await run_sync(_make_notebook, original, "print('c1-real-output')")
    await run_sync(_make_notebook, project / "clone.ipynb", "print('c1-clone-only')")
    browsers: list[_Browser] = []
    info: SessionInfo | None = None
    try:
        async with (
            stdio_client(params_for(project)) as (reader, writer),
            ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=120)) as session,
        ):
            _ = await session.initialize()
            started = await session.call_tool(
                "start_session",
                {"project": str(project), "python_path": python, "auto_reconnect": True},
            )
            assert not started.isError, text(started)
            info = SessionInfo.model_validate_json(text(started))
            token = await anyio.Path(info.token_file).read_text(encoding="utf-8")
            async with create_client(info.url, token) as http:
                if native_first:
                    await _run_before_editors(session, original)
                ui = await http.post(
                    "/api/sessions",
                    json={
                        "path": original.name,
                        "name": original.name,
                        "type": "notebook",
                        "kernel": {"id": info.kernel_id},
                    },
                )
                _ = ui.raise_for_status()
                for n in range(2):
                    root = tmp_path / f"chrome-{n}"
                    await anyio.Path(root).mkdir()
                    worker = await _open_frontend(
                        info, token, root, collaborate=True, disconnect_room=native_first and n == 0
                    )
                    browsers.append(_Browser(root, worker))
                    await _await_marker(worker, root / "ready")
                await wait_idle(info, token)
                await _editor_checks(session, browsers, original, native_first=native_first)
                notices = [await anyio.Path(b.root / "duplicate-open").exists() for b in browsers]
                with capsys.disabled():
                    print(  # noqa: T201
                        "JUPYTER_TWO_EDITORS",
                        f"basedpyright_duplicate_open={sum(notices)}",
                        f"keyboard_edits={3 if native_first else 2}",
                    )
                await _check_publication(session, browsers, project)
                await _check_structure(session, browsers)
                await _check_restart(session)
                previous = (await _snapshot(session))["revision"]
                change = await http.patch(
                    "/api/contents/analysis.ipynb", json={"path": "renamed.ipynb"}
                )
                _ = change.raise_for_status()
                await _check_old_target(session, previous)
                await browsers[0].send("see", "codex-edit")
    finally:
        for browser in browsers:
            await browser.close()
        if info is not None:
            await stop_saved_session(Path(info.state_dir))
