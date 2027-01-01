# Copyright (c) 2026 jlee-ax
"""Command-line entry points for installation checks and the MCP transport."""

import json
import os
from functools import partial
from pathlib import Path
from typing import Annotated

import typer

from jupyter_live_mcp import __version__

app = typer.Typer(add_completion=False)


@app.command()
def version() -> None:
    """Print the version of the controller on this path."""
    typer.echo(__version__)


@app.command()
def serve(
    *,
    fixed_tools: Annotated[
        bool, typer.Option(help="Keep a stable tool catalog for hosts that cache the first list.")
    ] = False,
    require_version: Annotated[
        str | None, typer.Option(help="Require the controller version selected by the plugin.")
    ] = None,
    persistent: Annotated[
        bool, typer.Option(help="Use an opt-in preloaded local controller daemon.")
    ] = False,
) -> None:
    """Start the selection controller without launching Jupyter."""
    if require_version is not None and require_version != __version__:
        message = f"Controller version mismatch. Found {__version__}. Install the matching CLI."
        raise typer.BadParameter(message, param_hint="--require-version")
    if persistent and fixed_tools:
        message = "Fixed tools require a direct connection."
        raise typer.BadParameter(message)
    if persistent:
        from jupyter_live_mcp.daemon_control import DaemonError, serve_persistent  # noqa: PLC0415
        from jupyter_live_mcp.runtime_models import SessionRuntimeError  # noqa: PLC0415

        try:
            serve_persistent()
        except (DaemonError, SessionRuntimeError, OSError) as exc:
            typer.echo(
                str(exc)
                if isinstance(exc, DaemonError | SessionRuntimeError)
                else "Persistent controller connection failed.",
                err=True,
            )
            raise typer.Exit(code=1) from None
    elif fixed_tools and os.name == "posix":
        from jupyter_live_mcp._stdio_relay import serve_private  # noqa: PLC0415

        if status := serve_private():
            raise typer.Exit(code=status)
    else:
        import anyio  # noqa: PLC0415

        from jupyter_live_mcp.server import serve as serve_mcp  # noqa: PLC0415

        anyio.run(partial(serve_mcp, fixed_tools=fixed_tools))


@app.command()
def daemon_status() -> None:
    """Report the optional controller daemon without any session credentials."""
    _daemon_control(stop=False)


@app.command()
def stop_daemon() -> None:
    """Stop an idle controller daemon; never stop Jupyter or an active controller."""
    _daemon_control(stop=True)


def _daemon_control(*, stop: bool) -> None:
    from jupyter_live_mcp.daemon_control import DaemonError  # noqa: PLC0415
    from jupyter_live_mcp.daemon_control import daemon_status as status  # noqa: PLC0415
    from jupyter_live_mcp.runtime_models import SessionRuntimeError  # noqa: PLC0415

    try:
        typer.echo(json.dumps(status(stop=stop)))
    except (DaemonError, SessionRuntimeError, OSError) as exc:
        typer.echo(
            str(exc)
            if isinstance(exc, DaemonError | SessionRuntimeError)
            else "Persistent controller status could not be verified.",
            err=True,
        )
        raise typer.Exit(code=1) from None


@app.command()
def environments(
    project: Annotated[str, typer.Option(help="Project to inspect for .venv.")] = ".",
) -> None:
    """List discoverable environments as JSON."""
    from jupyter_live_mcp.environments import discover_environments  # noqa: PLC0415

    values = discover_environments(Path(project))
    typer.echo("[" + ",".join(item.model_dump_json() for item in values) + "]")


@app.command()
def inspect(python: Annotated[Path, typer.Argument(help="Selected Python executable.")]) -> None:
    """Report required packages and interpreter identity as JSON."""
    from jupyter_live_mcp.environments import inspect_environment  # noqa: PLC0415

    typer.echo(inspect_environment(python).model_dump_json())


@app.command()
def sessions() -> None:
    """List preserved sessions without disclosing their authentication tokens."""
    from jupyter_live_mcp.saved_sessions import saved_sessions  # noqa: PLC0415

    typer.echo("[" + ",".join(item.model_dump_json() for item in saved_sessions()) + "]")


@app.command()
def stop(
    state_dir: Annotated[Path, typer.Option(help="Exact state_dir from sessions output.")],
) -> None:
    """Explicitly shut down one preserved Jupyter session."""
    import anyio  # noqa: PLC0415

    from jupyter_live_mcp.runtime_models import SessionRuntimeError  # noqa: PLC0415
    from jupyter_live_mcp.saved_sessions import stop_saved_session  # noqa: PLC0415

    try:
        anyio.run(stop_saved_session, state_dir)
    except SessionRuntimeError as exc:
        typer.echo(exc.reason, err=True)
        raise typer.Exit(code=1) from None
    typer.echo("Session stopped.")
