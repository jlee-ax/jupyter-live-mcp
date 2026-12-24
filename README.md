# Jupyter Live MCP

[English](README.md) | [한국어](README.ko.md)

An MCP server that runs JupyterLab and notebook kernels in a user-selected Python environment and provides Codex with tools to read, edit, and execute notebooks.

Use the Codex app for notebook operations and its in-app browser to view JupyterLab.

![CLI installation, Python environment selection, and JupyterLab startup](docs/assets/codex-install-and-start.gif)

## Installation

Requires Python 3.11 or later, `uv`, the Codex app, and the `codex` CLI for MCP registration.

```sh
uv tool install git+https://github.com/jlee-ax/jupyter-live-mcp@main
codex mcp add jupyterLive -- jupyter-live-mcp serve
```

## Architecture

The controller runs in a dedicated tool environment managed by `uv` so that the Python environment can be selected before Jupyter starts. The Jupyter server, MCP backend, and notebook kernel run with the selected Python interpreter. The controller creates private session state on the local filesystem and accesses Jupyter through authenticated loopback REST as well as the MCP backend. `session_info` returns a clean URL and the local token-file path, not the token contents; the host credential-aware browser workflow opens JupyterLab when available. The MCP server itself does not open a browser.

```mermaid
flowchart TB
    User["User"]
    subgraph CodexApp["Codex app"]
        Codex["Chat / MCP client"]
        Browser["JupyterLab in-app browser<br/>Host credential workflow"]
    end

    subgraph ToolEnv["uv-managed tool environment"]
        Relay["Optional thin stdio relay"]
        Daemon["Preloaded local controller daemon<br/>One independent controller per connection"]
        Controller["Jupyter Live MCP Controller<br/>Discover / Inspect / Start / Attach / Detach / Stop"]
    end

    CLI["Separate uv session CLI<br/>sessions / stop"]
    Admin["Optional daemon CLI<br/>daemon-status / stop-daemon"]
    DaemonState["Private daemon state<br/>endpoint / capability / ownership locks"]

    subgraph AnalysisEnv["User-selected Python environment"]
        Backend["Datalayer Jupyter MCP Backend"]
        Probe["Read-only native generation probe<br/>Selected interpreter"]
        Server["JupyterLab / Jupyter Server<br/>127.0.0.1"]
        Kernel["Python Kernel"]
    end

    State["Persistent private local state<br/>session.json (nonsecret), token,<br/>config / kernelspec / kernel connection file / controller lock"]
    Project["Selected project filesystem<br/>.ipynb files"]

    User <-->|"Select Python / notebook tools"| Codex
    User <-->|"Explicit sessions / stop"| CLI
    Codex <-->|"Default: MCP / stdio"| Controller
    Codex <-->|"Optional: MCP / stdio"| Relay
    Relay <-->|"Authenticated loopback TCP<br/>Per-client working directory"| Daemon
    Daemon -->|"Fresh connection lifecycle"| Controller
    Relay <-->|"Private descriptor / capability"| DaemonState
    Daemon <-->|"Publish endpoint / ownership"| DaemonState
    User <-->|"Inspect / idle-only stop"| Admin
    Admin <-->|"Authenticated admin request"| Daemon
    Codex -->|"session_info: URL + token_file path"| Browser
    Browser -->|"Host credential file access"| State
    Controller <-->|"Verified registry / controller lock"| State
    Controller <-->|"Process launch / stop<br/>Authenticated REST: readiness, kernels, notebooks"| Server
    Controller <-->|"MCP / STDIO"| Backend
    Controller -->|"Bounded local subprocess"| Probe
    State -->|"Private kernel connection metadata"| Probe
    Probe <-->|"Signed loopback ZeroMQ: kernel_info"| Kernel
    Backend <-->|"Token-authenticated<br/>HTTP / WebSocket"| Server
    Browser <-->|"Authenticated HTTP / WebSocket"| Server
    State -->|"Config / token / kernelspec"| Server
    Server -->|"Writes kernel connection file"| State
    CLI -->|"sessions: metadata + marker<br/>stop: validate / clear token"| State
    CLI <-->|"Authenticated HTTP:<br/>POST shutdown / GET status"| Server
    Server <-->|"Kernel start / execution / results"| Kernel
    Server <-->|"Read / write notebooks"| Project
```

## Optional persistent controller

The opt-in controller daemon preloads the tool environment across MCP connections and requires POSIX-private state. It is verified through Linux tests. Direct `serve` remains the default. To choose persistent mode for a new MCP registration, use:

```sh
codex mcp add jupyterLive -- jupyter-live-mcp serve --persistent
jupyter-live-mcp daemon-status
jupyter-live-mcp stop-daemon
```

The relay and daemon mutually authenticate over loopback before exchanging project or MCP data, without sending the private capability itself. Reuse requires the same tool interpreter, source version and inherited tool environment (shell bookkeeping is excluded). The relay passes its own working directory to each independent connection; the daemon does not change process-wide working directory. A changed tool environment or code version requires direct `serve` or an explicit idle daemon stop before reconnecting. `stop-daemon` refuses while clients are connected; the daemon exits automatically after 15 minutes idle. Neither path stops Jupyter or its kernels. Explicit verified session attachment remains required after reconnect. The daemon preloads the controller only: the backend remains connection-scoped, and in-flight execution is not durably retained by this mode. Windows continues to use direct `serve`.

## Python environments

Select a project virtual environment or Conda environment in Codex, or provide a Python executable path. To create a virtual environment, specify a base Python interpreter and a destination path.

The analysis environment requires Python 3.11 or later and the following packages.

| Package | Version |
| --- | --- |
| `jupyterlab` | `>=4,<5` |
| `jupyter-collaboration` | `>=4,<5` |
| `ipykernel` | `>=6,<8` |
| `jupyter-mcp-server` | `==1.1.4` |
| `code-sandboxes` | `==0.17.0` |

Dependencies are checked in the selected environment. Environment creation and package installation require a user request.

## Session management

Jupyter, its kernels, and private saved session state remain after the MCP connection closes. Reconnection is explicit: call `list_preserved_sessions`, then `attach_session` with the selected state directory, project and Python interpreter. Attachment verifies the saved project, interpreter and package-version fingerprint, authenticated kernel ID and native kernel-process generation. It does not start a replacement on failure, interrupt a busy kernel, or restore a dead or restarted kernel's memory. Older records without a verified generation cannot be attached.

Use `use_notebook` to select an existing notebook after attachment. Generation is checked before notebook mutations and execution; independent JupyterLab clients are not fenced, so their concurrent actions can still change the state. The package fingerprint is not a complete reproducibility snapshot. Generation verification uses the selected interpreter and the managed private kernel connection file for a signed loopback ZeroMQ request. It does not open another Jupyter Server WebSocket frontend or consume the existing browser's offline message buffer. If the private connection identity cannot be verified, the operation fails rather than falling back to a new frontend. The backend child is kept on the selected local Jupyter route instead of inheriting external runtime or document IDs or proxy routes. These checks are not a lock against an external client restarting the kernel between verification and execution.

Use `detach_session` to release the controller without stopping Jupyter. Use `stop_session` to explicitly stop the selected runtime before changing environments. The standalone CLI lists readable saved metadata whose token marker exists (not proven health) and stops a selected detached session with authenticated loopback shutdown and status polling; its token is removed only after shutdown is confirmed.

```sh
jupyter-live-mcp sessions
jupyter-live-mcp stop --state-dir /path/to/session
```

Use the `state_dir` value returned by `sessions` for `--state-dir`.

## Environment and session tools

| Tool | Input | Purpose |
| --- | --- | --- |
| `discover_environments` | `project` | Discover Python environments |
| `inspect_environment` | `python_path` | Check the interpreter and dependencies |
| `create_environment` | `base_python`, `target_path` | Create a virtual environment |
| `install_dependencies` | `python_path` | Install required dependencies |
| `start_session` | `project`, `python_path` | Start a session |
| `session_info` | None | Get environment, kernel, and connection details |
| `list_preserved_sessions` | None | List saved session metadata (not a liveness check) |
| `attach_session` | `state_dir`, `project`, `python_path` | Reattach a verified live kernel generation |
| `detach_session` | None | Release the controller without stopping Jupyter |
| `stop_session` | None | Stop the current session |

## Development and verification

To install from local source, run `uv tool install .` at the repository root.

```sh
uv sync --group dev
uv run ruff check .
uv run ruff format --check .
uv run basedpyright
uv run pytest -m 'not integration'
uv build --wheel
```

See [Verification](VERIFICATION.md) for integration test setup, execution, and validation scope. The [GitHub Actions workflow](.github/workflows/ci.yml) runs the quality and integration checks on a hosted runner.

## License

This project uses the [MIT License](LICENSE). [Datalayer Jupyter MCP Server](https://github.com/datalayer/jupyter-mcp-server) uses the BSD 3-Clause License.
