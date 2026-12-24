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

### Companion project: Codex Memory Agent

[Codex Memory Agent](https://github.com/jlee-ax/codex-memory-agent) connects Python or Jupyter to your local Codex account session and keeps taxonomy definitions, item assignments, and progress in persistent SQLite memory. Jupyter Live MCP handles notebook editing and execution. For a long-running text-classification analysis, Codex Memory Agent preserves committed decisions; restart the job with the same texts, exact prompt, and storage directory to resume after a kernel restart.

This is an optional companion, not a dependency of Jupyter Live MCP. Install it separately in a compatible Python environment (Python 3.12+ with SQLite FTS5). See [Install and authenticate](https://github.com/jlee-ax/codex-memory-agent#install-and-authenticate) for requirements and notebook installation instructions.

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
        Controller["Jupyter Live MCP Controller<br/>Discover / Inspect / Start / Stop"]
    end

    CLI["Separate uv session CLI<br/>sessions / stop"]

    subgraph AnalysisEnv["User-selected Python environment"]
        Backend["Datalayer Jupyter MCP Backend"]
        Server["JupyterLab / Jupyter Server<br/>127.0.0.1"]
        Kernel["Python Kernel"]
    end

    State["Persistent private local state<br/>session.json (nonsecret), token,<br/>config / kernelspec"]
    Project["Selected project filesystem<br/>.ipynb files"]

    User <-->|"Select Python / notebook tools"| Codex
    User <-->|"Explicit sessions / stop"| CLI
    Codex <-->|"MCP / STDIO"| Controller
    Codex -->|"session_info: URL + token_file path"| Browser
    Browser -->|"Host credential file access"| State
    Controller -->|"Write state / clear token on stop"| State
    Controller <-->|"Process launch / stop<br/>Direct authenticated REST: readiness,<br/>kernels, notebooks"| Server
    Controller <-->|"MCP / STDIO"| Backend
    Backend <-->|"Token-authenticated<br/>HTTP / WebSocket"| Server
    Browser <-->|"Authenticated HTTP / WebSocket"| Server
    State -->|"Config / token / kernelspec"| Server
    CLI -->|"sessions: metadata + marker<br/>stop: validate / clear token"| State
    CLI <-->|"Authenticated HTTP:<br/>POST shutdown / GET status"| Server
    Server <-->|"Kernel start / execution / results"| Kernel
    Server <-->|"Read / write notebooks"| Project
```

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

Jupyter, its kernels, and private saved session state remain after the MCP connection closes; a new connection does not automatically reconnect to a preserved session. Use `stop_session` to explicitly stop a connected session before changing environments. Use the separate CLI for a preserved session after disconnecting. The `sessions` command lists readable saved metadata whose token marker exists; it does not prove the corresponding server is alive. `stop` validates the selected state and token before authenticated loopback shutdown and status polling, and removes the token only after shutdown is confirmed.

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
