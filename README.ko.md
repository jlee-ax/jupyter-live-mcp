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
        Relay["Optional thin stdio relay"]
        Daemon["Preloaded local controller daemon<br/>One independent controller per connection"]
        Controller["Jupyter Live MCP Controller<br/>Discover / Inspect / Start / Attach / Detach / Stop<br/>Standalone receipt observation"]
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

    State["Persistent private local state<br/>session.json (nonsecret), token,<br/>config / kernelspec / kernel connection file / controller lock<br/>Optional execution receipt ledger"]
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
    Controller <-->|"Verified registry / lock<br/>Opt-in durable claims / receipts"| State
    Controller <-->|"Process launch / stop<br/>Authenticated REST: readiness, kernels, notebooks<br/>Tracked snippet POST / exact UID GET"| Server
    Controller <-->|"MCP / STDIO"| Backend
    Controller -->|"Bounded local subprocess"| Probe
    State -->|"Private kernel connection metadata"| Probe
    Probe <-->|"Signed loopback ZeroMQ: kernel_info<br/>Shell / receipt-only control channel"| Kernel
    Backend <-->|"Token-authenticated<br/>HTTP / WebSocket"| Server
    Browser <-->|"Authenticated HTTP / WebSocket"| Server
    State -->|"Config / token / kernelspec"| Server
    Server -->|"Writes kernel connection file"| State
    CLI -->|"sessions: metadata + marker<br/>stop: validate / clear token"| State
    CLI <-->|"Authenticated HTTP:<br/>POST shutdown / GET status"| Server
    Server <-->|"Kernel start / execution / results"| Kernel
    Server <-->|"Read / write notebooks"| Project
```

## 선택형 상시 컨트롤러

선택형 컨트롤러 데몬은 MCP 연결 사이에 도구 환경을 미리 로드해 유지하며 POSIX 비공개 상태 디렉터리가 필요합니다. Linux 환경에서 검증합니다. 기본값은 기존의 직접 실행인 `serve`입니다. 새 MCP 등록에 상시 모드를 사용하려면 다음과 같이 설정합니다.

```sh
codex mcp add jupyterLive -- jupyter-live-mcp serve --persistent
jupyter-live-mcp daemon-status
jupyter-live-mcp stop-daemon
```

릴레이와 데몬은 비공개 인증값 자체를 전송하지 않고 루프백에서 상호 인증한 뒤 프로젝트 및 MCP 데이터를 교환합니다. 동일한 도구 인터프리터·소스 버전·상속된 도구 환경(셸 내부 상태 변수 제외)에서만 데몬을 재사용합니다. 각 연결은 릴레이의 작업 디렉터리를 사용하며 데몬 프로세스 전체의 작업 디렉터리는 변경하지 않습니다. 도구 환경이나 코드 버전이 달라지면 직접 `serve`를 실행하거나 연결이 없는 데몬을 명시적으로 종료한 뒤 재연결해야 합니다. `stop-daemon`은 연결된 클라이언트가 있으면 종료를 거부하며, 데몬 자체는 15분간 연결이 없으면 자동 종료됩니다. 어느 경우에도 Jupyter 서버나 커널은 종료되지 않습니다. 재연결 시에는 기존과 같이 검증된 세션을 명시적으로 선택해야 합니다. 이 모드는 컨트롤러만 미리 로드하며, MCP 백엔드의 연결별 수명은 그대로이고 실행 중인 요청을 영속적으로 보존하지 않습니다. Windows에서는 기존 직접 `serve`를 사용합니다.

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

MCP 연결이 종료되어도 Jupyter 서버·커널·비공개 저장 세션 상태는 유지됩니다. 재연결은 명시적으로 수행합니다. `list_preserved_sessions`로 저장된 세션을 조회한 뒤 선택한 상태 경로·프로젝트·Python 실행 파일을 지정해 `attach_session`을 호출합니다. 이때 저장된 프로젝트, 인터프리터와 패키지 버전 지문, 인증된 커널 ID 및 실제 커널 프로세스의 세대 식별자를 검증합니다. 검증 실패 시 새 커널을 시작하거나 실행 중인 커널을 중단하지 않으며, 종료되거나 재시작된 커널의 메모리를 복원하지 않습니다. 세대 식별자가 검증되지 않은 이전 저장 세션은 재연결할 수 없습니다.

재연결 후 `use_notebook`으로 기존 노트북을 선택합니다. 노트북 변경·실행 전에는 커널 세대를 확인하지만, 별도의 JupyterLab 클라이언트까지 잠그는 것은 아니므로 동시 작업으로 상태가 바뀔 수 있습니다. 패키지 지문은 완전한 재현성 스냅샷을 의미하지 않습니다. 커널 세대는 선택한 인터프리터와 관리 대상 비공개 커널 연결 파일을 이용한 서명된 루프백 ZeroMQ 요청으로 검증합니다. 별도의 Jupyter Server WebSocket 프런트엔드를 열거나 기존 브라우저의 오프라인 메시지 버퍼를 소비하지 않습니다. 비공개 연결 식별 정보를 검증할 수 없다면 새 프런트엔드로 대체하지 않고 실패합니다. 백엔드는 외부 런타임·문서 ID 또는 프록시 경로를 상속하지 않고 선택한 로컬 Jupyter 경로에 한정됩니다. 이 검증은 다른 클라이언트가 검증과 실행 사이에 커널을 재시작하는 상황까지 막는 잠금은 아닙니다.

`detach_session`은 Jupyter를 종료하지 않고 컨트롤러 연결을 해제합니다. 환경을 변경하기 전에는 선택한 세션을 `stop_session`으로 명시적으로 종료합니다. 별도 CLI의 `sessions`는 토큰 파일이 존재하는 읽을 수 있는 저장 메타데이터를 나열하며, 실제 서버의 실행 여부를 보장하지 않습니다. 연결 해제된 세션에 대한 `stop`은 인증된 루프백 종료 요청 및 상태 확인을 수행하고 종료 확인 후에만 토큰을 제거합니다.

```sh
jupyter-live-mcp sessions
jupyter-live-mcp stop --state-dir /path/to/session
```

`--state-dir`에는 조회 결과의 `state_dir` 값을 지정합니다.

## 선택형 실행 영수증(Execution Receipt)

제한된 비공개 실행 기록을 명시적으로 남기려면 일반 `execute_code` 대신 `submit_tracked_code`를 사용합니다. 이 선택형 코드 실행 경로는 검증된 유휴 커널과 실제 검증한 로컬 `jupyter-server-nbmodel==0.2.10` 큐를 사용합니다. 해당 의존성을 자동으로 설치하거나 업그레이드하지 않으며, 기존 노트북 셀 실행 및 공동 편집 문서 갱신 흐름은 변경되지 않습니다. 실행 영수증 보관은 현재 POSIX 비공개 파일 권한을 요구하며 Linux에서 검증합니다. Windows에서는 기존 노트북 실행 경로를 제공합니다.

1. 고유하고 고정된 UUID를 생성해 `submit_tracked_code(operation_id, code)`를 호출합니다. `session_info`에서 반환된 `state_dir`와 UUID를 보관합니다. 요청을 보내기 전에 실행 의도를 기록합니다. `SUBMITTED`는 큐 UID가 로컬에 지속적으로 기록되었다는 뜻이지 실행 완료를 의미하지 않습니다.
2. MCP 연결이 끊겨도 `read_execution_receipt(state_dir, operation_id)`를 통해 서버 연결, 인증 토큰 또는 재실행 없이 마지막 로컬 기록을 읽을 수 있습니다. `list_execution_receipts(state_dir)`는 요약을 확인하는 도구입니다. 노트북 백엔드에 재접속하지 않고 저장된 큐 UID를 확인하려면 `reconcile_saved_execution(state_dir, project, python_path, operation_id)`를 명시적으로 호출합니다. 임시 배타적 세션 잠금 아래 저장된 환경 선택과 네이티브 커널 세대를 검증하며, 커널을 직접 연결 상태로 변경하지 않습니다. 실행 중 관측은 Jupyter Server 2.21.3, ipykernel 7.4.0, Jupyter Client 8.10.0 및 고정된 큐로 구성된 관리형 프로필에서 시작된 런타임에만 제공하며, 네이티브 kernel-info 메시지가 실행 상태 추적을 변경하지 않도록 명시적으로 설정합니다. 기존 및 호환되지 않는 저장 런타임은 유휴 상태에서 독립 관측을 사용할 수 있으며 실행 중 제어 채널 검증은 수행하지 않습니다. 검증된 유휴 세션에 이미 연결되어 있다면 기존 `reconcile_execution(operation_id)`도 사용할 수 있습니다. 같은 UUID와 같은 소스를 다시 전달해도 저장된 상태만 반환하며, 같은 UUID에 다른 소스를 제출하면 거부합니다.
3. `OBSERVED`는 요청 해시, 정확한 UID, 커널 세대, 환경 메타데이터에 연결된 종료 증거이며, 커널 오류나 상위 큐 오류일 수도 있습니다. `UNKNOWN`은 응답 유실 또는 결과가 소비되었으나 저장하지 못한 경우처럼 실행 효과나 결과를 확인할 수 없음을 의미합니다. 부작용이 없었다고 간주하거나 자동으로 재실행하지 않습니다. 실행 중인 커널을 중단하거나 입력 응답을 보내지 않으며, 종료된 커널의 메모리를 복원하거나 외부 커널 재시작을 차단하지 않습니다. 로컬 기록 조회는 실시간 상태 확인이 아닙니다. 독립 관측 기능은 대기 중인 실행에 대해 `SUBMITTED`, 고정된 큐가 해당 UID의 입력 대기를 보고하면 `NEEDS_INPUT`을 반환할 수 있습니다. 입력 프롬프트를 보관하거나 반환하지 않으며 입력 응답을 보내지도 않습니다. 실제 진행 상태나 결과 관측 전후에 세대를 검증하고, 세대가 변경되면 실행 효과를 확정하지 않습니다. 큐의 종료 결과를 소비할 수 있으므로 읽기 전용 도구가 아닙니다. 확정된 영수증은 추가 조회 없이 로컬에서 반환하며, 기존 실행 중 노트북 재연결은 계속 거부합니다.

외부 컨트롤러와 선택 세션의 배타적 잠금이 유지되는 동안 내부 노트북 백엔드의 표준 입출력 연결이 종료되면, 컨트롤러는 새 백엔드 호출을 차단하고 기존 백엔드를 종료한 뒤 이미 기록된 제출 실행 UID를 동일한 검증된 영수증 관측 경로로 자동 확인합니다. 새 백엔드 생성, 노트북 재연결, 입력 응답, 커널 재시작 또는 실행 재전송은 하지 않습니다. 제출 상태로 확인된 UID만 간격을 늘리며 확인하고, 종료 영수증을 영속화한 뒤 확인을 멈춥니다. 이미 종료된 관측 호출의 중단된 소비 조회 기록은 동일한 세션 잠금 아래 정확한 claim nonce를 검증해 UNKNOWN으로 확정하며 추가 GET은 수행하지 않습니다. 입력 대기, 불확실한 관측, 미검증 커널 세대 또는 저장소는 자동으로 재시도하지 않습니다. 별도의 복구 도구 없이 기존 영수증 조회로 보관된 결과를 읽을 수 있습니다. 연결이 손실된 상태에서는 `session_info`의 구조화된 응답에 연결 및 영수증 복구 상태를 표시하며 새 실행을 거부합니다. 이 범위는 컨트롤러가 살아 있는 상태의 내부 백엔드 연결 장애에 한정하며, 외부 컨트롤러나 호스트 자체의 장애, 일반 노트북 작업의 재실행, 자동 문서 재연결까지 보장하지 않습니다. 원래 소유자가 사라진 경우 기존의 명시적 검증 연결 또는 독립 영수증 관측이 필요합니다.

명시적 세션 종료 이후에도 관리되는 로컬 세션 디렉터리에 기록이 남습니다. 제출한 소스와 인증 토큰은 저장하지 않지만 실행 출력 자체에 민감정보가 들어 있을 수 있습니다. 선택형 ledger는 세션당 최대 256건, 기록당 최대 256 KiB의 JSON 출력을 보관합니다. 보관 한도를 넘는 출력은 크기와 해시를 기록하고 명시적으로 생략하며, 전송 한도를 넘는 응답은 종료 증거로 확정하지 않습니다. 상위 큐의 원본 오류 진단 문자열은 보관하지 않습니다. 데이터베이스 쓰기 도중 프로세스가 종료되어 SQLite의 롤백 저널(hot journal)이 남아 있으면 읽기 전용 조회가 실패할 수 있습니다. `recover_receipt_storage(state_dir)`는 세션 종료 이후에도 배타적 세션 잠금을 확보한 상태에서 기존 데이터베이스를 로컬 복구합니다. 서버, 인증 토큰 또는 코드 실행을 사용하지 않으며 다른 컨트롤러가 세션을 소유 중이면 거부합니다. 기록의 묵시적 삭제나 자동 재실행은 없습니다. 환경 버전 지문과 관측된 출력은 완전한 재현성 또는 정확히 한 번 실행을 보장하지 않습니다. 이 기록은 프로세스 단절 복구를 위한 것이며 전원 장애 또는 동일 사용자 권한의 악성 프로세스에 대한 보장을 제공하지 않습니다.

## 환경·세션 관리 도구

| 도구 | 입력 | 기능 |
| --- | --- | --- |
| `discover_environments` | `project` | Python 환경 탐색 |
| `inspect_environment` | `python_path` | 환경·의존성 검사 |
| `create_environment` | `base_python`, `target_path` | 가상환경 생성 |
| `install_dependencies` | `python_path` | 의존성 설치 |
| `start_session` | `project`, `python_path` | 세션 시작 |
| `session_info` | 없음 | 실행 환경·커널·접속 정보 조회 |
| `list_preserved_sessions` | 없음 | 저장 세션 메타데이터 조회(실행 여부 미확인) |
| `attach_session` | `state_dir`, `project`, `python_path` | 검증된 기존 커널 세대에 재연결 |
| `detach_session` | 없음 | Jupyter를 유지하며 컨트롤러 연결 해제 |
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
