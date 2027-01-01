"""Drive an installed direct MCP server with the public CLI and the MCP client."""
import argparse
import asyncio
import hashlib
import importlib.metadata as md
import json
import os
import platform
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

if not __debug__:
    raise RuntimeError("Assertions required")


def report(name, **items):
    print(json.dumps({"checkpoint": name, **items}, sort_keys=True), flush=True)


def require(value, reason):
    if not value:
        raise AssertionError(reason)


def command(*args, fail=False):
    proc = subprocess.run(args, encoding="utf-8", capture_output=True, timeout=75, check=False)
    require((proc.returncode != 0) == fail, f"CLI failure at {args[1]}")
    return proc.stderr if fail else proc.stdout


def check_install(root, label):
    import jupyter_live_mcp

    installed = Path(jupyter_live_mcp.__file__).parent
    require(installed.resolve().is_relative_to(Path(sys.prefix).resolve()), "module outside prefix")
    sources = root / "src/jupyter_live_mcp"
    def inventory(base):
        return {p.relative_to(base).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(base.rglob("*.py"))}
    found = inventory(installed)
    require(found == inventory(sources) and bool(found), "module inventory differs")
    entry = Path(sys.executable).parent / ("jupyter-live-mcp.exe" if os.name == "nt" else "jupyter-live-mcp")
    require("serve" in command(entry, "--help"), "missing serve command")
    require(json.loads(command(entry, "sessions")) == [], "claimed trial workspace already has sessions")
    inspected = json.loads(command(entry, "inspect", sys.executable))
    require(Path(inspected["prefix"]).samefile(sys.prefix), "wrong CLI interpreter")
    if os.name == "nt":
        require("POSIX" in command(entry, "serve", "--persistent", fail=True), "Windows persistent guard")
    report(label, os=platform.system(), machine=platform.machine(), python=platform.python_version(),
           distribution=md.version("jupyter-live-mcp"), mcp=md.version("mcp"), installed=found)
    return entry


async def exercise(kernel, work, entry, source, fixed):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    project = work / "test project"
    project.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV")}
    params = StdioServerParameters(command=sys.executable, args=["-I", "-B", "-m", "jupyter_live_mcp", "serve"],
                                  env=env, cwd=str(project))
    if fixed:
        config = json.loads((source / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["jupyterLive"]
        require(config == {"command":"jupyter-live-mcp","args":["serve","--fixed-tools","--require-version","0.2.0b1"]}, "plugin metadata")
        require(command(entry, "version").strip()=="0.2.0b1", "installed version")
        require("version mismatch" in command(entry,"serve","--require-version","0.0.0",fail=True), "version guard")
        params = StdioServerParameters(command=str(entry), args=config["args"], env=env, cwd=str(project))
    state = None
    active = False

    async def call(session, name, *, error=False, **arguments):
        reply = await session.call_tool(name, arguments)
        require(bool(reply.isError) == error, f"unexpected MCP status on {name}")
        value = "".join(item.text for item in reply.content if item.type == "text")
        require("token=" not in value.casefold(), "unexpected credential in text")
        return value

    try:
        async with (
            stdio_client(params) as (reader, writer),
            ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=125)) as session,
        ):
            await session.initialize()
            initial = {t.name for t in (await session.list_tools()).tools}
            require({"inspect_environment", "start_session", "attach_session", "list_preserved_sessions"} <= initial,
                    "missing management tools")
            if fixed:
                require("execute_code" in initial and "replace_execute_read_cell" not in initial, "fixed catalog")
                empty = json.loads(await call(session,"session_info"))
                require(empty=={"status":"selection_required","active_notebook_tools":[],"cell_revisions":False},"premature capabilities")
                require("No operation was sent" in await call(session,"execute_code",error=True,code="print(42)"),"missing fixed guard")
            else:
                require("execute_code" not in initial, "execution exposed before selection")
                require("start_session" in await call(session, "execute_code", error=True, code="print(42)"), "missing selection guard")
            await call(session, "inspect_environment", error=True, python_path=str(work / "missing-python"))
            info = json.loads(await call(session, "inspect_environment", python_path=str(kernel)))
            require(info["ready"] and Path(info["python"]).samefile(kernel), "target not ready")
            report("selection", count=len(initial), ready=True)
            started = json.loads(await call(session, "start_session", project=str(project), python_path=str(kernel)))
            state = Path(started["state_dir"])
            active = True
            try:
                require(state.resolve().is_relative_to(work.resolve()), "state escaped trial directory")
                require(Path(started["project"]).samefile(project), "wrong project")
                require(Path(started["prefix"]).samefile(info["prefix"]), "wrong selected prefix")
                require(started["kernel_generation"] and started["kernel_id"], "no generation proof")
                if os.name == "nt":
                    require(not started.get("document_profile"), "Windows must not use a POSIX document profile")
                tools = {t.name: t for t in (await session.list_tools()).tools}
                require({"use_notebook", "insert_cell", "read_cell", "execute_cell", "execute_code"} <= tools.keys(), "tool catalog")
                if os.name == "nt":
                    require("operation_id" not in tools["execute_code"].inputSchema["properties"], "POSIX-only operation ID")
                if fixed:
                    live = json.loads(await call(session, "session_info"))
                    require(set(tools)==initial and "execute_code" in live["active_notebook_tools"] and
                            "use_notebook" in live["active_notebook_tools"] and not live["cell_revisions"], "fixed capabilities")
                    require("for_edit" not in tools["read_cell"].inputSchema["properties"], "Windows revision guard")
                report("active", count=len(tools), managed=bool(started.get("document_profile")), fixed=fixed)
                nb = dict(notebook_name="check", notebook_path="rc4.ipynb")
                await call(session, "use_notebook", mode="create", **nb)
                source = ("# 국제화\nimport os, sys\nrc4_counter = globals().get('rc4_counter', 0) + 1\n"
                          f"print('LIVE_RC4', os.path.samefile(sys.prefix, {info['prefix']!r}), 6*7, rc4_counter)")
                await call(session, "insert_cell", cell_source=source, cell_type="code", cell_index=0)
                require("국제화" in await call(session, "read_cell", cell_index=0), "cell text mismatch")
                await call(session, "execute_cell", cell_index=0)
                require("LIVE_RC4 True 42 1" in await call(session, "read_cell", cell_index=0), "cell result mismatch")
                report("cell", result=42, effects=1, selected_prefix=True)
                require("BEFORE_RC4 1" in await call(session, "execute_code", code="print('BEFORE_RC4', rc4_counter)"), "code mismatch")
                analysis = env.get("JLM_EXPERIMENT_ANALYSIS") == "1"
                if analysis:
                    start = 'from jupyter_live_analysis import Checkpoint, StaleResultError\nrows = [5, 3]\nprior = Checkpoint([sum(rows)], rows=rows, version=1)\nprint("INITIAL_SUM", prior.read(rows=rows, version=1)[0])'
                    require("INITIAL_SUM 8" in await call(session, "execute_code", code=start), "missing analysis")
                await call(session, "detach_session")
                active = False
                saved = json.loads(await call(session, "list_preserved_sessions"))
                require(len(saved) == 1 and saved[0] == started, "saved session mismatch")
                resumed = json.loads(await call(session, "attach_session", project=str(project),
                                                python_path=str(kernel), state_dir=str(state)))
                active = True
                require(resumed == started, "session changed across attach")
                await call(session, "use_notebook", mode="connect", **nb)
                require("LIVE_RC4 True 42 1" in await call(session, "read_cell", cell_index=0), "lost output")
                require("AFTER_RC4 1" in await call(session, "execute_code", code="print('AFTER_RC4', rc4_counter)"), "lost kernel state")
                if analysis:
                    follow = 'assert prior.read(rows=rows, version=1) == [8]\nrows[0] = 9\ntry:\n    prior.read(rows=rows, version=1)\nexcept StaleResultError:\n    updated = [sum(rows)]\n    recorded = Checkpoint(updated, rows=rows, version=1)\nelse:\n    raise AssertionError("old rows")\nassert recorded.read(rows=rows, version=1) == [12]\nupdated[0] = -1\ntry:\n    recorded.read(rows=rows, version=1)\nexcept StaleResultError:\n    print("RECHECK_OK", sum(rows), rc4_counter)\nelse:\n    raise AssertionError("altered result")'
                    require("RECHECK_OK 12 1" in await call(session, "execute_code", code=follow), "stale analysis")
                    require("LIVE_RC4 True 42 1" in await call(session, "read_cell", cell_index=0), "changed cell")
                report("reattached", selected=True, previous_output=True, effects=1, analysis=analysis)
            finally:
                if active:
                    require(json.loads(await call(session, "stop_session"))["status"] == "stopped", "stop failed")
                    active = False
                if fixed:
                    require({t.name for t in (await session.list_tools()).tools}==initial,"unstable list")
                    require(json.loads(await call(session,"session_info"))["active_notebook_tools"]==[],"stale capability")
        require(not Path(started["token_file"]).exists(), "uncleared session")
        require(json.loads(command(entry, "sessions")) == [], "retained session")
        report("stopped", remaining_sessions=0)
    except BaseException:
        if state is not None and (state / "token").exists():
            command(entry, "stop", "--state-dir", str(state))
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("label")
    parser.add_argument("--kernel", type=Path)
    args = parser.parse_args()
    require(sys.flags.isolated == 1, "isolated import required")
    require(sys.prefix != sys.base_prefix, "use an isolated virtual environment")
    entry = check_install(args.source.resolve(), args.label)
    if args.kernel is not None:
        asyncio.run(exercise(args.kernel.absolute(), Path.cwd(), entry, args.source.resolve(), args.label=="fixed"))


if __name__ == "__main__":
    main()
