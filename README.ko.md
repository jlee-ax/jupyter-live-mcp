# Jupyter Live MCP

[English](README.md) | [한국어](README.ko.md)

사용자가 선택한 Python 환경에서 JupyterLab과 커널을 실행하고, Codex에 노트북 읽기·편집·실행 도구를 제공하는 MCP 서버입니다.

Codex 앱에서 노트북 작업을 요청하고, 내장 브라우저의 JupyterLab에서 편집·실행 결과를 확인합니다.

![CLI 설치·Python 환경 선택·JupyterLab 실행](docs/assets/codex-install-and-start.gif)

## 설치

Python 3.11 이상, `uv`, Codex 앱과 MCP 등록용 `codex` CLI가 필요합니다.

```sh
uv tool install git+https://github.com/jlee-ax/jupyter-live-mcp@main
codex mcp add jupyterLive -- jupyter-live-mcp serve
```

### 함께 사용할 수 있는 프로젝트: Codex Memory Agent

[Codex Memory Agent](https://github.com/jlee-ax/codex-memory-agent)는 Python 또는 Jupyter에서 로컬 Codex 계정 세션에 연결하고, 분류 체계의 정의·항목별 분류 결과·진행 상태를 영속 SQLite 메모리에 저장합니다. Jupyter Live MCP는 노트북 편집과 실행을 담당합니다. 장시간 텍스트 분류 분석에서 확정된 판단은 SQLite에 남으며, 커널을 재시작한 뒤 동일한 원문·프롬프트·저장 위치로 작업을 다시 시작하면 이어서 진행할 수 있습니다.

Jupyter Live MCP의 필수 의존성이 아닌 선택 패키지입니다. 호환되는 Python 환경(Python 3.12 이상, SQLite FTS5 지원)에 별도로 설치합니다. 요구 사항과 노트북 설치 방법은 [시작하기](https://github.com/jlee-ax/codex-memory-agent/blob/main/README.ko.md#%EC%8B%9C%EC%9E%91%ED%95%98%EA%B8%B0)를 참고하세요.

## 아키텍처

Jupyter 실행 전에 Python 환경을 선택할 수 있도록 컨트롤러를 `uv`가 관리하는 도구 전용 환경에서 실행합니다. Jupyter 서버·MCP 백엔드·노트북 커널은 선택한 Python으로 실행합니다. 컨트롤러는 로컬 파일시스템에 비공개 세션 상태를 생성하며 MCP 백엔드뿐 아니라 인증된 루프백 REST를 통해 Jupyter에 접근합니다. `session_info`는 인증 토큰 자체가 아닌 URL과 로컬 토큰 파일 경로를 반환합니다. 지원되는 경우 호스트의 자격 증명 인식 브라우저 워크플로가 JupyterLab을 엽니다. MCP 서버 자체가 브라우저를 여는 것은 아닙니다.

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

## Python 환경

Codex에서 프로젝트의 가상환경이나 Conda 환경을 선택하거나, Python 실행 파일 경로를 지정합니다. 새 가상환경은 기반 Python과 생성 경로를 지정해 만듭니다.

분석 환경에는 Python 3.11 이상과 다음 패키지가 필요합니다.

| 패키지 | 버전 |
| --- | --- |
| `jupyterlab` | `>=4,<5` |
| `jupyter-collaboration` | `>=4,<5` |
| `ipykernel` | `>=6,<8` |
| `jupyter-mcp-server` | `==1.1.4` |
| `code-sandboxes` | `==0.17.0` |

선택한 환경의 의존성을 검사하고, 환경 생성과 필요한 패키지 설치는 사용자 요청에 따라 수행합니다.

## 세션 관리

MCP 연결을 종료해도 Jupyter 서버·커널·비공개 저장 세션 상태는 유지됩니다. 새 MCP 연결이 기존 세션에 자동으로 재연결되지는 않습니다. 환경을 변경하기 전에는 연결된 세션을 `stop_session`으로 명시적으로 종료합니다. 연결이 끊어진 뒤 보존된 세션은 별도의 CLI로 관리합니다. `sessions` 명령은 토큰 파일이 존재하는 읽을 수 있는 저장 메타데이터를 나열하며, 해당 서버가 실제로 살아 있음을 보장하지 않습니다. `stop`은 선택한 상태와 토큰을 검증한 뒤 인증된 루프백 종료 요청 및 상태 확인을 수행하고, 종료를 확인한 후에만 토큰을 제거합니다.

```sh
jupyter-live-mcp sessions
jupyter-live-mcp stop --state-dir /path/to/session
```

`--state-dir`에는 조회 결과의 `state_dir` 값을 지정합니다.

## 환경·세션 관리 도구

| 도구 | 입력 | 기능 |
| --- | --- | --- |
| `discover_environments` | `project` | Python 환경 탐색 |
| `inspect_environment` | `python_path` | 환경·의존성 검사 |
| `create_environment` | `base_python`, `target_path` | 가상환경 생성 |
| `install_dependencies` | `python_path` | 의존성 설치 |
| `start_session` | `project`, `python_path` | 세션 시작 |
| `session_info` | 없음 | 실행 환경·커널·접속 정보 조회 |
| `stop_session` | 없음 | 현재 세션 종료 |

## 개발 및 검증

로컬 소스 설치는 저장소 루트에서 `uv tool install .`을 실행합니다.

```sh
uv sync --group dev
uv run ruff check .
uv run ruff format --check .
uv run basedpyright
uv run pytest -m 'not integration'
uv build --wheel
```

통합 테스트 준비·실행 방법과 검증 범위는 [검증 기록](VERIFICATION.ko.md)을 참고하세요. [GitHub Actions 워크플로](.github/workflows/ci.yml)는 호스팅 러너에서 품질 및 통합 검사를 실행합니다.

## 라이선스

이 프로젝트는 [MIT 라이선스](LICENSE)를 사용합니다. [Datalayer Jupyter MCP Server](https://github.com/datalayer/jupyter-mcp-server)는 BSD 3-Clause 라이선스를 사용합니다.
