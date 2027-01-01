<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/jupyter-live-mcp-dark.png">
    <img src="docs/assets/jupyter-live-mcp-light.png" width="272" alt="Jupyter Live MCP">
  </picture>
</p>

[English](README.md) | [한국어](README.ko.md)

사용자가 선택한 Python 환경에서 JupyterLab과 커널을 실행하고, Codex에 노트북 읽기·편집·실행 도구를 제공하는 MCP 서버입니다.

Codex 앱에서 노트북 작업을 요청하고, 내장 브라우저의 JupyterLab에서 편집·실행 결과를 확인합니다.

1차 베타는 선택한 분석 환경에서 [Datalayer Jupyter MCP Server](https://github.com/datalayer/jupyter-mcp-server)를 사용합니다. [환불 예제](examples/refund.ko.ipynb)로 정정과 다음 질문을 연습할 수 있습니다. 성능 비교와 확인 범위는 [검증 기록](VERIFICATION.ko.md)에 정리했습니다.

![CLI 설치·Python 환경 선택·JupyterLab 실행](docs/assets/codex-install-and-start.gif)

이 영상은 2026년 10월의 과거 CLI 작업 경로이며 현재 Codex 앱/플러그인 UI 검증 결과가 아닙니다.

## 설치

Python 3.11 이상, `uv`, Codex 앱과 `codex` CLI가 필요합니다. 서버를 실행할 도구 환경과 분석에 쓸 Python은 따로 선택합니다.

이 베타의 Python 버전은 `0.2.0b1`, Codex 플러그인 버전은 `0.2.0-beta.1`입니다. 두 파일은 같은 빌드에서 가져오세요. [GitHub 사전 릴리스](https://github.com/jlee-ax/jupyter-live-mcp/releases)의 파일로 설치할 때는 빈 폴더에 wheel, 플러그인 ZIP, `refund.ko.ipynb`, `release.json`, `SHA256SUMS`를 함께 내려받습니다. 파일의 SHA-256을 대조한 뒤 그 폴더에서 실행하세요.

```sh
uv tool install --compile-bytecode ./jupyter_live_mcp-0.2.0b1-py3-none-any.whl
jupyter-live-mcp version
codex mcp list
```

바이트코드를 미리 컴파일하면 설치 시간과 디스크 사용량이 늘지만 이후 연결이 빨라질 수 있습니다. 한 번만 시험할 때는 `--compile-bytecode`를 생략해도 됩니다.

소스에서 설치할 때는 같은 커밋의 저장소 루트에서 첫 명령 대신 `uv tool install --compile-bytecode .`을 실행합니다. 기존 개발판을 교체한다면 [업데이트 및 복원](#update) 절차를 먼저 확인하세요.

**등록 방식은 하나만 선택하세요.** [플러그인](.mcp.json)은 [노트북 작업 절차](skills/jupyter/SKILL.md)를 포함하고 Codex의 PATH에서 설치된 `jupyter-live-mcp`를 찾습니다. 필요한 버전과 다르면 Jupyter를 시작하기 전에 중지합니다. 목록에 이미 `jupyterLive`가 있다면 먼저 기존 등록 방식을 확인하세요.

**플러그인으로 연결하기**　배포 파일을 받았다면 `jupyter-live-mcp-0.2.0-beta.1-codex.zip`을 새 폴더에 풉니다. 소스에서 설치한 경우에만 아래 명령으로 같은 커밋의 플러그인을 내보내세요. 기존 파일과 겹치지 않는 경로를 사용합니다.

```sh
git archive --format=zip --prefix=jupyter-live-mcp/ --output=../jupyter-live-mcp-0.2.0-beta.1-codex.zip HEAD .agents/plugins/marketplace.json .codex-plugin/plugin.json .mcp.json LICENSE skills/jupyter/SKILL.md
```

새 폴더에 압축을 푼 다음 아래 예시 경로를 `jupyter-live-mcp` 폴더의 절대 경로로 바꿔 실행하세요. 설치 후에도 이 폴더를 유지하세요.

```sh
codex plugin marketplace add "/path/to/jupyter-live-mcp"
codex plugin add jupyter-live-mcp@jlee-jupyter-live
```

**직접 연결하기**　MCP 서버만 연결하려면 플러그인 설치를 건너뛰고 다음 명령을 실행하세요.

```sh
codex mcp add jupyterLive -- jupyter-live-mcp serve --fixed-tools --require-version 0.2.0b1
```

Codex를 다시 열고 `codex mcp list`에 `jupyterLive`가 한 번 표시되는지 확인하세요. 실행 파일을 찾지 못하면 `uv tool dir --bin`이 출력하는 경로가 Codex의 PATH에 있는지 확인하세요.

### 첫 정정과 다음 질문

[환불 정정 예제](examples/refund.ko.ipynb)의 사본을 JupyterLab에서 열어 보세요. 분석 환경에 pandas가 필요합니다. 사용할 프로젝트와 Python을 선택한 다음 Codex에 이렇게 요청해 보세요.

> 이 노트북에서 정정 전 순위까지 실행해 줘. 앱몰에 잡힌 9,000원 환불을 웹몰로 옮기고 어느 채널이 1위인지 알려 줘. 원장은 그대로 둬.

정정 전에는 웹몰 51,000원, 정정 뒤에는 앱몰 56,000원이 1위입니다. “두 온라인 채널을 합친 금액도 바뀌었어?”라고 물으면 두 경우 모두 98,000원입니다. 미분류 14,000원이 전부 웹몰 거래라면 두 채널은 공동 1위입니다.

### 설치 확인

Codex가 사용할 환경에서 `jupyter-live-mcp inspect "/path/to/python"`을 실행하세요. 경로에는 **분석용** Python을 지정합니다. 예를 들어 macOS·Linux에서는 `.venv/bin/python`, Windows에서는 `.venv\Scripts\python.exe`입니다. `ready`와 `missing_packages`를 [Python 환경 요건](#python-환경)과 대조하세요.

- **Windows**에서는 직접 연결과 일반 노트북 도구를 사용합니다. 기존 세션은 명시적으로 다시 선택합니다.
- **macOS·Linux**에서 데몬과 공유 대기열, 노트북 작업 ID와 실행 기록은 비공개 POSIX 저장소를 사용합니다. 편집 버전 검사와 `auto_reconnect=true`에는 지원되는 64비트 관리형 환경이 필요합니다.
- **도구가 표시돼도 실행 전에 현재 상태를 확인합니다.** 플러그인과 `--fixed-tools`는 처음 받은 목록을 유지하는 호스트를 지원합니다. 세션이나 노트북을 선택한 뒤 `session_info`의 `active_notebook_tools`를 확인하세요. `cell_revisions`가 거짓이면 동시 편집을 피하세요. 일반 `serve`에서는 선택 후 도구 목록을 갱신하고 `read_cell`에 `for_edit`가 있는지 확인하세요.

신뢰할 수 있는 코드만 실행하세요. 커널은 사용자와 같은 파일 권한을 가집니다. 세션 폴더, 토큰 파일과 저장된 출력은 프로젝트 공유 대상과 로그에서 제외하세요.

편집 성공 응답이 와도 파일에는 아직 저장되지 않았을 수 있습니다. 변경 후 세션 종료를 요청하면 Codex가 저장된 셀과 출력을 먼저 확인해야 합니다. 저장 여부를 확인할 수 없으면 세션을 열어 두고 확인되지 않은 내용을 알려야 합니다.

<a id="update"></a>

### 업데이트와 이전 버전 복원

1. 노트북을 저장하고 실행 중인 작업과 결과를 확인합니다. 결과가 불확실하면 같은 코드를 다시 보내지 마세요. 작업 기록을 선택했다면 Codex가 원래 기록을 조회합니다. 기록에 응답이 없으면 실행 여부와 출력이 확인되지 않았다고 알려야 합니다.
2. 이전 커밋이나 wheel, 플러그인, 의존성 버전과 분석 환경을 보관합니다. 커널을 종료하면 메모리가 사라집니다. 필요한 결과를 보관하고 세션을 종료해도 될 때만 해당 세션과 연결을 닫습니다. 데몬을 사용했다면 유휴 상태에서 `jupyter-live-mcp stop-daemon`을 실행합니다.
3. 선택한 커밋의 루트에서 `uv tool install --reinstall --compile-bytecode .`을 실행하거나 보관한 wheel을 지정합니다. 같은 버전의 플러그인이나 기존 직접 등록 방식 한 가지만 유지합니다. 이전 버전으로 돌아갈 때는 이전 설치 파일과 해당 버전의 등록 옵션을 함께 복원합니다. 소스만 고정하면 하위 의존성 버전이 달라질 수 있습니다.
4. 호스트를 다시 시작하고 서버 등록과 분석 환경을 확인한 뒤 사본으로 시험합니다. 실행 기록을 다시 읽으려면 원래 호스트와 같은 사용자·상태 디렉터리를 사용하세요. 저장된 기록은 그때의 응답입니다. 새 커널의 메모리나 현재 원장 값은 따로 확인합니다.

## 아키텍처

컨트롤러는 `uv`가 관리하는 독립적인 도구 환경에서 동작하고 JupyterLab, 노트북 백엔드와 커널은 사용자가 명시적으로 선택한 Python을 사용합니다. 세션 선택 및 인증된 루프백 접근은 노트북 작업과 구분됩니다. 직접 연결과 인증된 각 릴레이 연결은 독립적인 MCP Server 인스턴스, 검증 캐시와 컨트롤러를 사용합니다. 연결마다 내부 백엔드 장애를 감지하고 기존 연결을 정리합니다. 사용자가 자동 재연결을 선택한 경우 같은 커널을 검증한 뒤 새 백엔드에 연결할 수 있습니다. 동적 목록을 사용하는 연결은 이용 가능한 도구가 바뀌면 해당 호스트에만 알립니다. 고정 목록을 사용하는 연결은 요청마다 현재 허용되는 작업인지 확인합니다. 실행 영수증은 일반 노트북 실행과 분리된 선택형 기능입니다. 관리 문서 프로필과 비공개 선택 검증 경로는 정확한 백엔드 종료 이후 기존 읽기 도구를 제한적으로 유지할 수 있는 후보를 확보합니다. 문서 선택을 복원할 때는 열린 파일과 실시간 편집 내용의 출처를 다시 확인합니다. `session_info`는 토큰 내용이 아닌 깨끗한 URL과 토큰 파일 경로를 반환합니다. 지원되는 경우 호스트가 브라우저를 열며 MCP 서버가 직접 여는 것은 아닙니다.

검증된 문서를 읽는 도중 응답을 잃으면 컨트롤러가 실시간 문서와 커널을 다시 확인하고 같은 호출에서 한 번 더 읽을 수 있습니다. 자동 재연결을 켜거나 작업 ID를 지정하면 관리형 백엔드는 같은 MCP 연결로 완료 응답의 사본을 컨트롤러에 미리 보낼 수 있습니다. 이 사본으로 답을 복구할 때 작업을 다시 실행하지 않습니다. 두 응답이 모두 사라진 편집과 실행은 미확정으로 남습니다.

```mermaid
flowchart TB
    User["User"]
    subgraph Host["Codex hosts"]
        Codex["Desktop plugin / CLI<br/>Independent MCP connections"]
        Browser["JupyterLab browsers<br/>Independent RTC clients"]
    end
    subgraph ToolEnv["uv-managed tool environment"]
        Relay["Optional authenticated relay / daemon<br/>Private endpoint / capability<br/>Preloaded imports"]
        Controller["MCP Server / Controller per connection<br/>Per-connection schemas / bounded notifier<br/>Environment, session, notebook routing"]
        Pool["Opt-in shared session<br/>One lease per verified kernel<br/>FIFO per session"]
        Supervisor["Backend loss supervisor<br/>Fence, drain, verify optional reconnect"]
        Receipts["Opt-in receipt state machine<br/>Known UID / UNKNOWN"]
        Documents["Bound document candidates<br/>Typed alias / owner / backend epoch"]
        CLI["Local session / daemon CLI<br/>Explicit status and stop"]
    end
    subgraph PrivateState["Private local state"]
        State["Saved registry, token, config<br/>Kernel connection file / lease"]
        Ledger["Bounded SQLite receipt ledger<br/>UUID, generation, UID, result"]
        Operations["Opt-in notebook operations<br/>UUID / result / UNKNOWN"]
        Queue["Private code queue<br/>Order / UUID / request fingerprint<br/>State / bounded result"]
        Owner["Document owner lock<br/>Additional lock per shared host"]
    end
    subgraph AnalysisEnv["Selected Python environment"]
        Backend["Datalayer MCP backend per host<br/>Verified selection / snapshot execution<br/>Managed cells signal completion"]
        Server["JupyterLab / Jupyter Server<br/>Authenticated loopback"]
        Probe["Signed native verification<br/>POSIX worker per lease<br/>Separate receipt control probe"]
        Profile["Optional managed source profile<br/>Physical source / file ID / YDoc room<br/>Existing verified room only"]
        Kernel["Python kernel"]
    end
    Project["Project .ipynb files"]

    User -->|"Select tasks / Python"| Codex
    User -->|"Explicit session / daemon admin"| CLI
    Codex <-->|"Direct MCP / fixed or dynamic catalog"| Controller
    Codex <-->|"Optional MCP / stdio"| Relay
    Relay <-->|"Per-connection MCP / notifications"| Controller
    Codex -->|"Clean URL / token-file path"| Browser
    Controller <-->|"Shared start or attach"| Pool
    Pool <-->|"Verified session lease"| State
    Pool <-->|"Admit / cancel / claim / settle"| Queue
    Controller -->|"Read queued results"| Queue

    Controller -.->|"Managed startup only<br/>Preload SDK before MCP initialize"| Backend
    Controller <-->|"MCP / stdio<br/>Tools or checked source"| Backend
    Backend -.->|"Optional completed reply copy<br/>Same request, no replay"| Controller
    Controller <-->|"Start / stop / verified REST"| Server
    Browser <-->|"Independent HTTP / WS"| Server
    Backend <-->|"Authenticated HTTP / WS"| Server
    Backend -->|"Transport loss"| Supervisor
    Supervisor -->|"Retire / notify / opt-in reconnect"| Controller
    Supervisor -->|"Known UID observation only"| Receipts
    Supervisor -->|"Exact drained and closed epoch"| Documents
    Controller <-->|"Select / verify / one fresh read"| Documents
    Documents <-->|"Confirm or restore verified aliases"| Backend
    Documents <-->|"Read recovery only"| Profile
    Documents <-->|"Check revision / edit<br/>Publish outputs on match"| Profile
    Controller -.->|"Opt-in direct cell operation<br/>Revision, snapshot, publication, readback"| Documents
    Documents -.->|"Recheck before optional follow-up"| Probe
    Documents -->|"Same native generation"| Probe
    Documents -->|"Fence uncertain bound candidates"| Owner
    Controller <-->|"Claim / record / recover"| Operations
    Controller <-->|"Explicit tracked submit / read"| Receipts
    Receipts <-->|"Durable evidence"| Ledger
    Receipts <-->|"Explicit POST / known UID GET"| Server
    Controller -->|"Native verification / receipt control"| Probe
    State -->|"Kernel connection metadata"| Probe
    Probe <-->|"Fresh signed ZeroMQ exchange"| Kernel

    Controller <-->|"Exclusive selection / lease"| State
    Server <-->|"Config / token / connection"| State
    Controller -->|"Managed profile setup / fencing"| Owner
    Owner -->|"Private owner verification"| Profile
    Server -->|"Source read / room events"| Profile
    Profile -->|"Held source descriptor"| Project
    Server <-->|"Ordinary notebook I/O"| Project
    Server <-->|"Kernel execution / results"| Kernel
    CLI -->|"Saved metadata / stop marker"| State
    CLI -->|"Explicit shutdown"| Server
    CLI -->|"Authenticated daemon admin"| Relay
```

### 시작과 반복 호출

- **새 세션을 시작할 때** 관리 문서 프로필을 지원하면 Jupyter 서버가 시작되는 동안 격리된 자식이 MCP SDK를 불러옵니다. 커널을 확인한 뒤에만 초기화 요청을 보냅니다. 인터프리터, 프로젝트 또는 연결 설정이 달라지면 준비한 자식을 폐기합니다.
- **실행 중인 커널을 확인할 때** POSIX에서는 세션 소유권을 유지하는 동안 확인용 Python 프로세스 하나와 그 안의 ZeroMQ 입출력 스레드를 재사용합니다. 프로세스 메모리가 추가로 필요합니다. 매번 인증된 서버 상태와 연결 파일을 새로 읽고 새 소켓과 요청으로 서명된 응답을 확인합니다. 세션을 분리하거나 닫으면 확인용 프로세스도 종료합니다. 다른 플랫폼과 별도 실행 영수증 확인은 단발성 경로를 사용합니다.
- **셀을 실행할 때** [관리형 백엔드](src/jupyter_live_mcp/_cell_completion.py)는 작업이 끝나면 바로 깨어납니다. 스트리밍의 중간·최종 출력은 같은 요청에서 가져옵니다. 커널 클라이언트가 대화형 실행 잠금을 얻은 뒤 전송 직전에 셀의 실행 기한과 백엔드에 전달된 취소를 확인합니다. 노트북이 실행을 준비하면서 이전 출력을 이미 지웠을 수 있습니다.
- **시간 초과와 취소** 셀 실행, 삽입 후 실행, 코드 실행의 `timeout`에는 0 이상의 초를 지정하세요. 0은 설정된 기본값을 사용합니다. 외부 호출을 취소하거나 응답 대기 시간이 지나도 백엔드에 전달되지 않아 나중에 셀이 실행될 수 있습니다. 백엔드는 작업을 끝까지 추적합니다. 응답이 늦다는 이유로 다시 실행하지 마세요.
- **도구를 호출할 때** 작은 스키마는 연결 안에서 준비하고 실제 입력과 출력은 각 메시지에서 검사합니다. 활성 문서 읽기는 크기와 관계없이 선택된 백엔드를 사용합니다. 관리형 백엔드는 문서를 변환할 때 각 셀의 필드를 함께 읽습니다. 중복된 셀 ID를 고칠 때는 변경 알림이 각각 유지됩니다.

서버 시작, 사용자 코드 계산, 큰 출력과 세션 복구에 걸리는 시간은 반복 호출과 따로 측정하세요. 세션 및 결과 저장 형식은 그대로 유지됩니다.

### 선택형 관리 문서의 출처·소유권 경계

호환되는 관리형 POSIX 런타임은 [document_profile.py](src/jupyter_live_mcp/document_profile.py)에 명시된 고정 버전을 확인한 뒤 비공개 문서 프로필을 활성화할 수 있습니다. 구성된 ContentsManager는 실제로 열린 노트북 파일 디스크립터와 기존 file-ID mapping 및 YDoc room 사이의 관계를 기록합니다. 비공개 경계는 컨트롤러의 인증값과 프로세스 잠금, 실제 배타적 세션 잠금을 함께 검증합니다. 출처 관계가 불확실하거나 mapping을 확인할 수 없으면 해당 증거를 무효화합니다. mapping 장애를 관측한 관리 서버에서는 그 수명 동안 선택형 출처 검증을 중단하되 일반 콘텐츠 접근은 기존 동작을 유지합니다. 최초 SQLite mapping BUSY 장애는 기존 대기 시간(고정 환경의 실험에서 약 5초)이 발생할 수 있지만 장애 이후 일반 접근에서 mapping 조회를 반복하지 않습니다. 성능 우위를 입증한 것은 아닙니다. 호환되지 않는 환경에서는 문서 출처를 검증했다고 표시하지 않고 기존 런타임을 사용합니다. 저장된 `document_profile` 값은 과거 기동 설정이지 현재 소유권을 입증하는 정보가 아닙니다.

일반적인 명시적 노트북 선택이 성공하면 기존 `read_notebook` 및 `read_cell`을 이후에 제한적으로 유지할 수 있는 후보를 확보합니다. 비공개 선택 검증 경로는 실제 별칭, 경로, 현재 선택 및 캐시된 커널 식별을 확인합니다. 상위 도구의 성공 응답 문자열만으로는 입증하지 않습니다. 관리자의 현재 선택이나 커널 참조를 변경할 수 있는 일반 작업은 전달 전에 영향받는 후보를 보류하고, 정상 연결에서 실제 선택을 다시 검증할 때만 기존 증거를 복원합니다. 원래 커널이 살아 있다는 사실만으로 현재 별칭의 동일성을 입증하지 않으며 명시적 재시작, 연결 해제, 종료 시 이전 문서 권한을 무효화합니다.

기본 설정에서 내부 전송 장애가 확인되면 기존 백엔드 호출과 자식 프로세스가 완전히 종료될 때까지 노트북 호출을 차단합니다. 이후 검증된 후보가 남아 있을 때만 동일한 외부 연결의 기존 두 읽기 도구를 조건부로 제공합니다. 요청 전후에 정확한 소유권, 원본 물리적 파일, 기존 실시간 room 및 변경되지 않은 유휴 커널 세대를 확인합니다. 새 room, 대체 디스크 문서, 새로운 프런트엔드·백엔드·커널 생성, 실행 재전송 및 입력 응답은 수행하지 않습니다. 커널이 실행 중인 사실이 확인되면 비공개 읽기를 시도하지 않고 거부하며, 유휴 상태에서 기존 후보를 다시 검증할 수 있습니다. 불확실한 문서 증거는 철회하며 영향받지 않은 후보는 기존 권한이 확인되는 경우만 유지합니다. 별도의 공개 복구 도구는 없습니다. 최초 동기식 SQLite mapping BUSY는 읽기 클라이언트가 제한 시간에 종료되더라도 서버의 RTC 및 영수증 처리를 잠시 지연시킬 수 있습니다. 전체 서버 지연 시간을 보장하지 않습니다.

### JupyterLab과 함께 셀 편집하기

관리형 세션에서 같은 노트북을 여러 브라우저와 Codex로 편집할 때는 브라우저에서 문서를 연 뒤 `use_notebook`으로 선택하세요. 고정 목록에서는 `session_info`의 `cell_revisions`가 참이어야 합니다. 동적 목록에서는 `read_cell`의 `for_edit`를 확인하세요. 서버가 실시간 문서와 커널을 확인할 수 있어야 합니다. 먼저 아래 방법으로 읽고, 응답의 `revision`을 다음 요청의 `expected_revision`에 넣으세요.

| 작업 | 먼저 읽을 대상 |
| --- | --- |
| 소스 일부 수정·덮어쓰기, 출력 지우기, `execute_cell` | `read_cell(cell_index=0, for_edit=true)`처럼 대상 셀을 읽습니다. `include_outputs=false`로 출력을 생략해도 버전 검사에는 포함됩니다. |
| 셀 삽입·삭제·이동, `insert_execute_code_cell` | `read_notebook(notebook_name="analysis", for_edit=true, response_format="detailed")`로 전체 배치를 읽습니다. 페이지 옵션은 생략하세요. 출력은 반환하지 않습니다. |

여러 셀을 차례로 편집할 때는 전체 본문을 한 번 읽어 확인하세요. 16셀 이하이고 여유가 있으면 위의 상세 조회에 `cell_revisions`도 들어 있습니다. 예를 들어 3번째 셀을 고칠 때는 `cell_revisions[2]`를 `expected_revision`으로 보냅니다. 전체 배치의 `revision`은 구조 변경에만 씁니다. 셀별 값이 없으면 해당 셀을 따로 읽으세요. 같은 셀을 다시 고칠 때는 직전 성공 응답의 `readback.revision`을 사용할 수 있습니다. 충돌하면 다시 읽고 변경을 대조하세요.

서버는 변경 시점에 문서, 셀 ID, 위치와 내용을 대조합니다. 다른 셀의 내용만 바뀌면 대상 셀을 계속 편집할 수 있습니다. 구조 변경에는 전체 배치가 일치해야 합니다. 셀 이동이나 수정 후 되돌리기도 이전 버전을 무효화할 수 있습니다. 버전은 일회용이며 서버 메모리에 최대 64개까지 남습니다. `EDIT_CONFLICT`가 발생하면 현재 내용을 다시 읽고 사용자의 수정과 비교하세요. 이름 변경, 복제본 전환, 커널 재시작 뒤에는 문서를 다시 선택하고 새 버전을 받으세요.

버전을 확인하는 `execute_cell` 호출에서 실행 전 셀 내용을 받아오지 못해 `EXECUTION_UNSENT`가 반환되면 이 호출은 커널에 코드를 보내지 않았습니다. 문서 요청을 거절했거나 응답이 불완전하거나 요청한 셀과 다를 때도 해당합니다. 앞서 한 수정이 남아 있거나 기존 버전이 이미 사용됐을 수 있습니다. `for_edit=true`로 셀을 다시 읽고 실행할 내용을 확인하세요. 작업 ID를 사용하고 응답이 보존됐다면 기록에서도 이 오류를 확인할 수 있습니다.

검증한 소스를 한 번 실행하고 결과를 붙이기 직전에 셀을 다시 확인합니다. `OUTPUT_APPLIED`는 출력이 반영됐다는 뜻입니다. `OUTPUT_CONFLICT`는 대상이 바뀌었거나 결과를 안전하게 표현할 수 없어 반영을 거절한 경우입니다. `OUTPUT_UNVERIFIED`는 열린 노트북에 출력이 반영됐는지 확인하지 못했다는 뜻입니다. 파일에 저장됐는지는 별도로 확인해야 합니다.

**편집기와 파일이 다를 때는 노트북을 열어 두세요.** Codex가 먼저 원래 응답이나 실행 기록을 조회하고, 열린 셀의 내용과 출력을 저장 파일과 비교합니다. 원본과 Jupyter 복구 사본(예를 들어 `book.ipynb`의 `.~book.ipynb`), 미저장 편집을 각각 보존합니다. 차이를 파악하기 전에 어느 쪽도 덮어쓰지 않습니다.

- 편집기에 먼저 변경이 보이고 파일은 나중에 저장될 수 있습니다. 결합 요청에서 `edit=APPLIED`와 `EXECUTION_UNSENT`가 함께 오면 셀은 바뀌었지만 커널에 실행 요청을 보내지 않은 상태입니다. 다음 작업 전에 셀을 다시 확인합니다.
- `executed=true`라면 출력 전달에 실패해도 원래 응답에 담긴 실행 결과를 사용합니다. 같은 코드를 다시 실행하지 않습니다. 확인할 수 없는 결과는 미확정으로 남깁니다. 연결이 복구돼도 실행 여부와 파일 저장은 따로 확인합니다.

이 연결에서 버전을 사용하거나 쓰기 전에 공유 중인 문서를 감지하면 이후 셀 변경과 실행에는 버전이 필요합니다. 최초 공유 감지 요청이 일반 `execute_cell`이면 그 시점의 셀을 읽어 실행합니다. 공동 작업에는 첫 요청부터 명시적으로 버전을 사용하세요. 브라우저에서 아직 서버에 전송하지 않은 입력, 외부의 커널 조작, 버전 없는 일반 호출은 보호 범위 밖입니다. 버전 기반 실행은 스트리밍을 지원하지 않습니다.

Jupyter의 자동 저장 대기 설정을 유지합니다. JupyterLab에서 노트북을 열면 MCP가 편집하기 전에도 커널 정보와 파일의 저장 형식이 바뀔 수 있습니다. 세션을 종료하기 전에 편집과 출력이 파일에 저장됐는지 확인하세요.

이 버전의 문서 어댑터로 시작한 직접 연결 세션을 종료할 때는 이전에 선택한 문서도 확인합니다. 예를 들어 다른 노트북으로 전환한 뒤 원래 창에서 수정했다면, 저장을 확인할 수 없는 동안 `stop_session`은 세션을 열어 둡니다. Codex가 원래 작업의 기록과 열린 셀의 내용·출력을 먼저 대조합니다. 변경을 강제로 저장하거나 셀을 다시 실행하지 않습니다. 연결을 분리했다면 종료할 세션에 먼저 다시 연결해야 합니다.

저장을 확인하기 전에 편집기 창을 닫았다면 재연결 뒤에도 종료가 보류될 수 있습니다. Codex가 남은 편집 내용과 파일, 복구 사본을 대조할 동안 세션을 유지하세요. Jupyter가 이미 버린 편집은 파일을 다시 여는 것만으로 복원할 수 없습니다. 종료 시 저장 상태를 확인해도 다시 연 노트북의 편집 권한은 복원되지 않습니다.

오랫동안 자리를 비웠다면 편집기에서 노트북을 다시 여세요. 이전 공동 편집 문서가 정리됐다면 `unuse_notebook`으로 이전 이름을 해제하고, 현재 경로와 확인한 커널 ID로 `use_notebook`을 호출한 뒤 `for_edit=true`로 셀을 다시 읽으세요. Jupyter에서 이름을 바꿨다면 함께 편집하는 문서와 저장본이 일치하는지 확인한 뒤 새 경로를 사용하세요. 편집기에 표시된 이름을 정확히 입력하세요. 이전 이름에 남은 사본으로는 미저장 편집을 복구할 수 없습니다. Mac에서 같은 파일 이름의 대소문자나 한글 조합 방식이 다르게 보일 때도 마찬가지입니다. 복귀 검증이 끝나면 서버는 초기화 중 비어 있는 편집기 경로를 복원할 수 있습니다. 다른 경로가 이미 있으면 그대로 둡니다. 이전 편집 버전은 계속 무효입니다. 검증된 관리 환경에서 같은 파일이 그대로 있고, 서버가 공동 편집 기록과 파일의 불일치를 감지해 디스크 문서를 다시 적용한 경우에 새 권한을 확인할 수 있습니다. 정리 직전의 문서와 새로 읽은 파일에서 모든 셀과 출력, 저장되는 메타데이터가 일치해야 합니다. Jupyter는 파일을 읽을 때 코드 셀의 신뢰 상태를 다시 판정합니다. 다시 열린 문서는 이 상태까지 새로 읽은 내용과 일치해야 합니다. 재개 검증이 한 번 실패하면 이전 확인 결과를 재사용할 수 없습니다. 자동 저장에 실패했다면 마지막 결과와 실제 파일을 비교한 뒤 계속하세요. 서버는 최근 32개 문서의 종료 시점 정보를 보관합니다. 기록이 밀려나거나 동일한 문서인지 불확실하면 편집 권한을 부여하지 않습니다. 검증에 실패한 뒤에도 Jupyter에서 문서가 열려 있을 수 있습니다. 서버는 열려 있는 이런 문서 최대 32개의 파일·폴더 이동을 추적해 이전 경로의 사본을 원본으로 오인하지 않도록 합니다. 이 한도를 넘거나 기억한 경로·공동 편집 방·파일 식별자가 총 12,288개에 도달하면 작업을 저장하고 확인한 뒤 관리 서버를 새로 시작해야 새 문서를 편집할 수 있습니다. 다시 돌아왔을 때 Jupyter가 변경 없는 파일의 재적용을 생략하면 직전에 검증한 파일, 종료 직전의 문서, 같은 파일을 새로 읽은 내용과 초기화 전후의 공동 편집 문서가 모두 일치해야 합니다. 공동 편집 기록만 있거나 출처가 불확실하거나 문서가 검사 한도를 넘는 경우에는 이 경로를 사용할 수 없습니다. 편집 권한을 되찾으려고 이전 코드를 다시 실행하지 마세요.

### 한 셀을 수정하고 실행 결과 확인하기

지원되는 macOS·Linux 세션에서 Codex 플러그인과 `serve --fixed-tools`는 셀 수정부터 실행과 결과 확인까지 한 번에 요청할 수 있습니다. `use_notebook`을 호출한 뒤 `session_info`의 `active_notebook_tools`에 `replace_execute_read_cell`이 있는지 확인하세요. 작업 중에는 연결된 편집기에서 노트북을 열어 두세요. 기존 세션이나 공유 연결에서는 필요한 편집 버전을 확인할 수 없어 이 기능이 표시되지 않을 수 있습니다.

이 기능을 끄려면 `JLM_EXPERIMENT_CELL_FUSION=0`을 설정하세요. 동적 도구 목록을 사용한다면 직접 연결하는 서버에 `JLM_EXPERIMENT_CELL_FUSION=1`을 설정하고 문서를 선택한 뒤 목록을 갱신해야 합니다. 응답을 기록하려면 별도로 `operation_id`를 전달해야 합니다.

1. `read_cell(cell_index=0, for_edit=true)`로 현재 셀을 읽고 본문과 `revision`을 확인합니다.
2. `replace_execute_read_cell`에 같은 `cell_index`, 전체 코드 `cell_source`, 방금 받은 `expected_revision`을 보냅니다. 응답 유실에 대비하려면 호출 전에 새 `operation_id`를 기록하고 함께 보내세요.
3. `followup_code`는 선택 사항입니다. 코드가 성공하고 같은 셀에 출력을 게시해 다시 읽은 뒤 편집 버전을 확인해야 후속 명령을 별도로 실행합니다. 이 명령도 커널 상태를 바꿀 수 있습니다. `timeout`은 두 실행에 각각 적용됩니다. 각 실행의 커널 제한을 더 길게 지정해도 내부 MCP 응답 대기는 120초입니다. 대기 종료 뒤에도 계산이 계속될 수 있습니다.

부분 성공이 가능합니다. 예를 들어 본문은 바뀌었지만 다른 사람이 다시 편집하면 실행이나 결과 게시가 중단될 수 있습니다. `status`, `edit`, `executed`, `publication`, `readback`, `followup`을 함께 확인하세요. `UNSENT` 계열은 해당 단계 전송 전 중단만 의미하며 이전 단계의 효과가 남을 수 있습니다. 응답이 없거나 `UNKNOWN` 계열이면 재실행하지 말고 `read_execution_receipt(kind="notebook", state_dir=…, operation_id=…)`와 실제 문서·커널 상태를 확인하세요. 다시 편집하려면 새 버전을 읽습니다.

출력 참조를 처리할 수 있는 클라이언트는 `compact_outputs=true`를 지정할 수 있습니다. 서버가 결과 게시와 출력 일치를 확인하면 같은 출력을 한 번만 보냅니다. 복구한 응답에서도 `readback.cells[0].outputs_from_execution=true`이면 `execution.outputs`를 사용하세요. 기본값은 크기 제한 안에서 기존 응답 형식을 유지합니다.

큰 결과에서 `readback.cells[0].outputs_from_execution=true`이면 같은 출력을 `execution.outputs`에서 확인하세요. `exceeds_receipt_limit=true`이면 영수증으로 전체 응답을 복구할 수 없으므로 최초 응답을 따로 보관하세요. 이 작업에는 원자적 롤백이나 커널 수락 보장이 없습니다.

### 같은 커널에서 이전 계산을 확인하고 재사용하기

새 관리 세션을 시작하기 전에 서버에서 `JLM_EXPERIMENT_ANALYSIS=1`을 설정하면 커널의 Python 경로에 세션 전용 모듈이 추가됩니다. 노트북에서 직접 가져와 사용하세요. 이 예시에는 선택한 커널에 pandas가 필요합니다.

```python
import pandas as pd
import jupyter_live_analysis as analysis

orders = pd.DataFrame({"customer": [1, 2, 1], "days_ago": [7, 35, 14], "cents": [120, 200, 80]})
days = 30
recent = orders.loc[orders.days_ago <= days]
sales = recent.groupby("customer").cents.sum()
saved = analysis.Checkpoint(sales, orders=orders, days=days, definition=1)
```

다음 질문에서 구매 금액 기준만 바꾼다면 원본과 집계 결과가 그대로인지 먼저 확인합니다.

```python
try:
    verified = saved.read(orders=orders, days=days, definition=1)
except analysis.StaleResultError:
    print("현재 주문과 기준으로 다시 집계하세요.")
except TypeError:
    print("이 값은 검증할 수 없습니다.")
else:
    print(verified[verified >= 200])
```

두 번째 셀을 실행하기 전에 `orders.loc[0, "cents"] = 150` 또는 `days = 10`을 실행하면 다시 계산하라는 안내가 나옵니다. 계산에 필요한 입력을 모두 전달하고 계산식이 달라지면 `definition`도 바꾸세요. 체크포인트는 결과를 참조로 보관하고 선언된 입력과 결과 전체를 확인합니다. 영수증으로 복원한 과거 응답은 데이터가 바뀐 뒤에도 그대로 남습니다.

계산부터 확인과 사용이 끝날 때까지 다른 작업이 데이터를 바꾸지 않아야 합니다. 외부 상태나 동시 쓰기는 추론할 수 없으며 커널을 재시작하면 체크포인트도 사라집니다. 도우미 모듈을 다시 불러오거나 교체하면 예외 클래스나 저장 형식이 바뀔 수 있습니다. 가져오기 구문을 다시 실행하고 원본에서 계산해 새 체크포인트를 만드세요. 단순한 계산은 다시 계산하는 편이 더 빠를 수 있습니다. Python 기본값, 숫자형 NumPy 배열, 단순 인덱스를 가진 pandas 표 등을 지원합니다. 사용자 정의 객체, 범주형과 여러 확장 자료형, 시간대나 추가 속성이 있는 표 등은 검증이 거부될 수 있습니다. 검증 과정에서 계산을 자동 실행하지 않습니다. pandas의 열을 Series로 꺼내 직접 수정하면 표의 같은 위치에 있는 데이터와 달라질 수 있습니다. 이름으로 선택한 열과 위치로 선택한 열이 다르면 일관된 표를 다시 만들어 계산하세요.

결측값 두 개가 같은 객체인지에 따라 집합의 원소 수가 달라질 수 있습니다. 예를 들어 Python 기본 JSON 디코더는 호출이 달라도 같은 NaN 객체를 반환할 수 있습니다. 저장한 목록을 다시 불러오면 이 관계가 달라질 수 있습니다. 별도의 결측값을 기준으로 키를 비교한다면 그 값도 입력에 포함하세요.

목록에서 같은 배열을 두 번 참조할 때와 배열의 사본을 넣을 때 개수가 다르게 나올 수 있습니다. 입력과 결과에 같은 NumPy 배열, Series, DataFrame이 반복해서 등장하는 관계도 확인합니다. 서로 다른 뷰가 같은 저장 공간을 쓰는지는 알 수 없습니다. 메모리 공유나 객체의 동일성에 의존하는 계산은 다시 실행하세요.

문자열 열은 일반 문자열과 `None`으로 된 객체 열 또는 Python 저장 방식을 쓰는 pandas 문자열 열을 사용하세요. 결측값과 빈 문자열을 구별합니다. 역순으로 읽은 열을 연속 배열로 복사하는 등 배열 배치가 달라진 경우에도 재계산이 필요할 수 있습니다. pandas는 같은 열도 내부에서 나누어 저장한 방식에 따라 합산 순서가 달라질 수 있습니다. 이 배치가 바뀌면 재계산이 필요할 수 있습니다. pandas가 보관한 열도 대조하며, 내부 저장 구조를 확인할 수 없으면 재사용을 거절합니다. 배열로 꺼낸 인덱스 값은 선언된 범위와 일치해야 합니다. 결측 마스크를 수정하려면 `mask = orders.index.isna().copy()`로 복사하세요. 원래 마스크를 직접 수정하면 인덱스 값이 그대로여도 다음에 선택되는 행이 달라질 수 있습니다. 날짜와 기간 열의 주기도 비교합니다. 라벨을 바꿀 때는 새 인덱스를 지정하세요. 인덱스가 공유하는 배열에 직접 쓰면 라벨로 조회할 때 엉뚱한 행이 나올 수 있습니다. 인덱스가 크면 저장된 조회 정보와 라벨을 대조하는 데 시간과 메모리가 더 듭니다. 둘이 다르면 원래 라벨에서 인덱스를 다시 만들고 재계산하세요. 바이너리 데이터를 읽기 시작하는 위치가 바뀌면 같은 값도 NumPy가 더하는 순서가 달라질 수 있습니다. 배열의 메모리 정렬이 달라지면 다시 계산하세요.

## 선택형 상시 컨트롤러

선택형 컨트롤러 데몬은 MCP 연결 사이에 도구 환경을 미리 로드해 유지하며 POSIX 비공개 상태 디렉터리가 필요합니다. 기본값은 직접 실행인 `serve`입니다. 상시 모드는 도구 목록 변경을 처리하는 호스트에서 사용하세요. `--persistent`와 `--fixed-tools`는 함께 사용할 수 없습니다. 새 MCP 등록에 상시 모드를 사용하려면 다음과 같이 설정합니다.

```sh
codex mcp add jupyterLive -- jupyter-live-mcp serve --persistent
jupyter-live-mcp daemon-status
jupyter-live-mcp stop-daemon
```

릴레이와 데몬은 비공개 인증값 자체를 전송하지 않고 루프백에서 상호 인증한 뒤 프로젝트 및 MCP 데이터를 교환합니다. 동일한 도구 인터프리터·소스 버전·상속된 도구 환경(셸 내부 상태 변수 제외)에서만 데몬을 재사용합니다. 각 연결은 릴레이의 작업 디렉터리를 사용하며 데몬 프로세스 전체의 작업 디렉터리는 변경하지 않습니다. 도구 환경이나 코드 버전이 달라지면 직접 `serve`를 실행하거나 연결이 없는 데몬을 명시적으로 종료한 뒤 재연결해야 합니다. `stop-daemon`은 연결된 클라이언트가 있으면 종료를 거부하며, 데몬 자체는 15분간 연결이 없으면 자동 종료됩니다. 어느 경우에도 Jupyter 서버나 커널은 종료되지 않습니다. 재연결 시에는 기존과 같이 검증된 세션을 명시적으로 선택해야 합니다. Windows에서는 직접 실행하는 `serve`를 사용하세요.

### 여러 호스트에서 같은 커널 사용하기

공유한 호스트는 **변수, 파일, 실행 결과**를 함께 사용합니다. 같은 작업을 맡겨도 되는 클라이언트끼리만 연결하세요. 각 호스트는 노트북 별칭과 문서 연결, 도구 목록, 알림을 따로 관리합니다. 세션의 배타적 잠금은 데몬 하나가 보유합니다. 기본값은 단독 연결입니다.

1. 두 클라이언트를 같은 도구 환경에서 `serve --persistent`로 등록합니다. 사용자가 프로젝트와 Python을 고르면 첫 클라이언트에서 `start_session(project=…, python_path=…, shared=true)`를 호출합니다. 반환된 `state_dir`를 보관하세요.
2. 다른 클라이언트에서 `attach_session(state_dir=…, project=…, python_path=…, shared=true)`를 호출합니다. 프로젝트, 인터프리터, 환경과 실제 커널 세대가 일치해야 합니다. `session_info`의 구조화된 응답에서 `shared`와 접속 수 `attached_hosts`를 확인하고 도구 목록을 갱신하세요.
3. **각 호스트에서** `use_notebook`으로 문서를 선택하고 첫 편집부터 위의 셀 버전 확인 절차를 따릅니다. 공유 세션에서는 읽을 때도 커널 세대를 확인합니다. 확인에 실패하면 다시 선택해야 할 수 있습니다. 한 호스트가 종료돼도 다른 호스트의 문서 연결은 유지됩니다.
4. 작업에서 나갈 때는 `detach_session`을 사용합니다. 세션 종료와 커널 재시작은 마지막 한 호스트만 할 수 있습니다. 연결이 갑자기 끊기면 데몬이 마지막 잠금을 최대 15분간 보유할 수 있습니다. 마지막 호스트가 명시적으로 연결을 해제하면 바로 반환합니다. 돌아올 때는 다시 `shared=true`로 연결합니다. 데몬이 재시작해도 같은 커널이 살아 있으면 검증 후 연결할 수 있습니다. 사라진 커널 메모리는 복구할 수 없습니다.

### 커널 코드 실행을 예약하고 결과 회수하기

같은 세션의 작업은 한 번에 하나씩 처리합니다. 다른 세션은 병렬로 실행할 수 있습니다. 대기 순서는 `queue_execution`에서만 저장합니다. 셀을 변경하거나 노트북에 출력을 반영하려면 기존 노트북 도구를 사용하세요.

| 할 일 | 호출과 결과 |
| --- | --- |
| 접수 | 새 UUID를 만들고 선택한 공유 세션에서 `queue_execution(operation_id=…, code=…)`를 호출합니다. ID, 원래 입력과 `state_dir`를 보관하세요. 첫 응답의 `WAITING`은 접수가 기록됐다는 뜻입니다. |
| 진행 확인 | `list_execution_receipts(state_dir=…, kind="queued")`로 접수 순서를 봅니다. 개별 결과는 `read_execution_receipt(state_dir=…, operation_id=…, kind="queued")`로 읽습니다. 연결이 종료된 뒤에도 비공개 로컬 기록을 조회할 수 있습니다. |
| 취소 | `cancel_queued_execution(operation_id=…)`을 호출하고 반환 상태를 확인하세요. `WAITING`과 `PAUSED`만 `CANCELLED`로 바뀝니다. 실행 중인 커널은 중단하지 않습니다. |
| 중단 후 재개 | 먼저 기존 기록을 확인합니다. 새 소유자가 공유 세션을 검증하고 연결하면 이전의 미결 `RUNNING`은 `UNKNOWN`, 전송하지 않은 작업은 `PAUSED`가 됩니다. 가장 앞선 일시 정지 작업부터 **기존 ID와 같은 코드**로 다시 접수하거나 취소하세요. |

`RUNNING`부터는 실행이 이미 이뤄졌을 수 있습니다. `RETURNED`와 `ERROR`는 도구 응답 상태입니다. Python 오류는 응답 본문에서도 확인하세요. `UNKNOWN`이면 실제 효과가 있었을 수 있습니다. 전송 이후 동일 요청을 다시 접수하면 기존 기록을 반환합니다. 도구나 세션, ID를 바꾸면 별개 요청으로 처리돼 작업이 중복될 수 있습니다.

대기열은 별도의 비공개 SQLite 파일에 요청 지문, 순서와 제한된 결과를 기록합니다. 대기 중인 소스 원문은 저장하지 않으므로 미전송 작업을 재개하려면 원래 입력을 보관하세요. 세션당 최대 256건을 접수합니다. 인코딩한 요청과 보관 가능한 응답은 각각 최대 256 KiB입니다. 출력에는 민감한 내용이 포함될 수 있습니다. 응답이 한도를 넘거나 세션 인증값을 포함하면 `output_omitted`를 확인하세요.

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

재연결 후 `use_notebook`으로 기존 노트북을 선택합니다. 노트북 변경·실행 전에는 커널 세대를 확인합니다. 다른 JupyterLab 클라이언트도 계속 작업할 수 있으므로 함께 편집할 때는 위의 셀 버전 검사를 사용하세요. 패키지 지문은 완전한 재현성 스냅샷을 의미하지 않습니다. 커널 세대는 선택한 인터프리터와 관리 대상 비공개 커널 연결 파일을 이용한 서명된 루프백 ZeroMQ 요청으로 검증합니다. 별도의 Jupyter Server WebSocket 프런트엔드를 열거나 기존 브라우저의 오프라인 메시지 버퍼를 소비하지 않습니다. 비공개 연결 식별 정보를 검증할 수 없다면 새 프런트엔드로 대체하지 않고 실패합니다. 백엔드는 외부 런타임·문서 ID 또는 프록시 경로를 상속하지 않고 선택한 로컬 Jupyter 경로에 한정됩니다. 이 검증은 다른 클라이언트가 검증과 실행 사이에 커널을 재시작하는 상황까지 막는 잠금은 아닙니다.

`detach_session`은 Jupyter를 종료하지 않고 컨트롤러 연결을 해제합니다. 환경을 변경하기 전에는 선택한 세션을 `stop_session`으로 명시적으로 종료합니다. 별도 CLI의 `sessions`는 토큰 파일이 존재하는 읽을 수 있는 저장 메타데이터를 나열하며, 실제 서버의 실행 여부를 보장하지 않습니다. 연결 해제된 세션에 대한 `stop`은 인증된 루프백 종료 요청 및 상태 확인을 수행하고 종료 확인 후에만 토큰을 제거합니다.

**연결을 해제한 세션을 종료하려면** `list_preserved_sessions`로 대상을 찾고 `attach_session`으로 프로젝트와 인터프리터를 확인해 다시 연결합니다. 편집과 출력이 파일에 저장됐는지 확인한 뒤 `stop_session`을 사용합니다. 다시 연결하거나 저장을 확인할 수 없으면 세션을 열어 둡니다. 아래 별도 종료 명령은 서버가 종료됐는지만 확인하므로 노트북의 저장 여부를 확인할 수 없습니다.

```sh
jupyter-live-mcp sessions
jupyter-live-mcp stop --state-dir /path/to/session
```

`--state-dir`에는 조회 결과의 `state_dir` 값을 지정합니다.

## 백엔드 자동 재연결과 작업별 결과 저장

이미 확인한 실시간 문서에서 `read_cell` 또는 `read_notebook` 호출 중 백엔드가 종료되면, 응답을 받지 못한 경우에만 같은 호출에서 최대 한 번 다시 읽습니다. 기존 연결이 완전히 종료된 뒤에도 원래 문서 선택, 파일, 실시간 편집 공간, 세션 소유권과 커널 세대를 확인할 수 있어야 합니다. 새로 읽은 값은 복구 시점의 내용입니다. 기존에 받은 응답과 도구 오류는 그대로 전달하며, 취소 시 중단합니다. 복구 횟수는 `session_info`의 `in_flight_reads_recovered`에 표시합니다. 이 읽기에는 자동 재연결 설정이 필요하지 않습니다.

`start_session` 또는 `attach_session`에서 `auto_reconnect=true`를 지정하면 선택한 연결에서 자동 재연결을 사용합니다. 기본값은 `false`입니다. 자동 재연결에는 검증된 관리형 문서 어댑터가 필요합니다. 이 어댑터의 자식 프로세스는 연결 오류 시 상위 라이브러리의 재시도를 한 번의 시도로 제한합니다. 다른 백엔드는 내부적으로 재시도할 수 있습니다. 내부 프로세스가 종료되면 컨트롤러는 기존 호출을 정리하고, 세션 소유권과 Python 환경, 유휴 커널 세대를 검증합니다. 복원할 노트북이 있으면 파일 식별자와 열린 실시간 문서, 현재 별칭, 커널을 모두 확인한 뒤 새 연결을 공개합니다. 검증에 실패하면 변경이나 실행 요청을 재전송하지 않습니다. `session_info`의 `notebook_rebind`와 `transport_reconnections`에서 상태와 성공 횟수를 확인하세요. `selection_required` 상태에서는 `use_notebook`으로 노트북을 다시 선택합니다. 외부 컨트롤러가 종료된 경우에는 저장 세션을 명시적으로 선택해야 합니다. 다섯 번 모두 커널이 바쁘면 `session_info`가 `notebook_rebind=idle_wait_exhausted`를 표시하고 자동 대기를 끝냅니다. 커널 세대 확인에 실패하거나 재시작하면 복원한 노트북을 다시 명시적으로 선택해야 합니다.

빈 이름, 양쪽 공백을 뺀 값이 `null`인 이름, 앞 공백을 제거하면 `[` 또는 `{`로 시작하는 이름은 자동 복구에서 제외합니다. 일반 연결에서 쓸 수 있는 이름도 포함됩니다. 이 경우 도구에 따라 이름을 다르게 해석할 수 있습니다.

자동 재연결을 켜거나 `operation_id`를 지정하면 검증된 관리형 백엔드가 SDK 최종 응답 직전에 같은 연결로 해당 요청의 완료 결과를 한 번 더 보냅니다. 최종 응답이 끊기면 컨트롤러는 요청별 식별자와 결과 형식을 검증한 뒤 대기 중인 호출자에게 답을 돌려줍니다. 복구 횟수는 `session_info`의 `in_flight_replies_recovered`에서 확인합니다. 정상 응답과 서버 오류가 우선합니다. 256 KiB를 넘거나 세션 토큰을 포함한 결과는 복사하지 않습니다. ID를 생략하면 호출이 끝날 때까지만 메모리에 둡니다.

두 응답 모두 받지 못하면 중단된 편집·선택·실행·재시작의 결과는 `UNKNOWN`입니다. 생성이 중단됐다면 파일과 선택 상태를 먼저 확인하세요. 연결이 복구돼도 기존 작업의 반영 여부는 따로 확인해야 합니다. 재시작 완료가 확인되면 교체된 연결에서 새 커널 세대와 인터프리터를 검증할 수 있습니다. 이때 노트북을 다시 선택하고 이전 세대의 ID는 영수증 조회로 확인하세요. 재시작 후 확인에 실패하면 원래 응답은 보존하고 `restart_unverified`를 표시합니다. 이때 새 노트북 작업을 보내려면 먼저 세션을 다시 검증해야 합니다.

POSIX에서는 노트북 도구 17개에서 각각 고유한 UUID를 `operation_id`로 지정하면 호출 전 상태를 저장합니다. 같은 세션과 커널 세대에서 같은 ID와 인수로 다시 호출하면 보관한 응답을 돌려줍니다. 동일한 ID에 다른 요청을 넣으면 거부합니다. 한 세션에서는 실행을 순서대로 처리하며, 실행 중에도 아래 두 도구로 결과를 조회할 수 있습니다.

기록을 선택한 경우 Codex가 변경을 보내기 전에 세션과 요청 ID를 보관하고, 응답이 끊기면 원래 기록을 조회하도록 안내합니다. 사용자가 ID를 찾을 필요는 없습니다. 도구 이름이나 최신 기록만으로는 원래 요청을 특정할 수 없습니다. 이때는 노트북을 그대로 두고 확인할 수 없는 부분을 알려야 합니다.

macOS와 Linux에서 플러그인과 `serve --fixed-tools`는 연결마다 전용 프로세스를 사용합니다. 기록을 선택한 실행이 이미 커널로 전달되는 중에 호스트 연결이 끊기면 기존 응답을 최대 120초 더 기다립니다. 새 실행이나 후속 질문은 보내지 않습니다. 명시적 요청 취소, 커널이나 제어기 자체의 종료, 저장 한도 초과 시에는 응답이 없을 수 있습니다. `RUNNING`이면 같은 기록만 다시 확인하세요. `UNKNOWN`은 실행 여부가 확인되지 않은 상태입니다.

- `read_execution_receipt(state_dir, operation_id, kind="notebook")`으로 단일 작업을 조회합니다.
- `list_execution_receipts(state_dir, kind="notebook")`으로 출력이 제외된 목록을 봅니다. `kind`를 생략하면 기존 코드 조각 영수증을 조회합니다.

`RUNNING`은 요청을 보내기 전에 기록한 상태입니다. `RETURNED`와 `ERROR`는 MCP 응답을 받았다는 뜻입니다. 오류 응답에도 파일 변경 같은 효과가 있을 수 있습니다. 응답을 확인할 수 없거나 취소된 경우에는 `UNKNOWN`으로 기록합니다. 컨트롤러가 갑자기 종료되어 남은 `RUNNING`은 다음 검증된 연결에서 `UNKNOWN`으로 바뀝니다. 미확정 작업은 자동으로 다시 실행하지 않습니다. 선택형 저장소 복구가 실패해도 일반 연결은 유지됩니다. `session_info`의 `notebook_journal=unavailable`은 저장소 복구 전까지 ID를 지정한 새 호출을 차단한다는 뜻입니다. 응답 저장을 확인할 수 없으면 원래 응답이나 취소를 유지하고 `write_unverified`로 표시합니다. 다음 ID 호출 전에 미완료 기록을 확인합니다.

비공개 POSIX 세션마다 최대 256건을 저장합니다. 요청과 보관 응답의 크기 제한은 각각 256 KiB입니다. 큰 응답과 세션 토큰이 포함된 응답은 보관하지 않으며 `output_omitted`에 표시합니다. 노트북 출력이나 셀 내용에 민감한 데이터가 있다면 결과 보관 여부를 먼저 결정하세요.

## 선택형 실행 영수증(Execution Receipt)

제한된 비공개 실행 기록을 명시적으로 남기려면 일반 `execute_code` 대신 `submit_tracked_code`를 사용합니다. 이 선택형 코드 실행 경로는 검증된 유휴 커널과 실제 검증한 로컬 `jupyter-server-nbmodel==0.2.10` 큐를 사용합니다. 해당 의존성을 자동으로 설치하거나 업그레이드하지 않으며, 기존 노트북 셀 실행 및 공동 편집 문서 갱신 흐름은 변경되지 않습니다. 실행 영수증 보관은 현재 POSIX 비공개 파일 권한을 요구하며 Linux에서 검증합니다. Windows에서는 기존 노트북 실행 경로를 제공합니다.

1. 고유하고 고정된 UUID를 생성해 `submit_tracked_code(operation_id, code)`를 호출합니다. `session_info`에서 반환된 `state_dir`와 UUID를 보관합니다. 요청을 보내기 전에 실행 의도를 기록합니다. `SUBMITTED`는 큐 UID가 로컬에 지속적으로 기록되었다는 뜻이지 실행 완료를 의미하지 않습니다.
2. MCP 연결이 끊겨도 `read_execution_receipt(state_dir, operation_id)`를 통해 서버 연결, 인증 토큰 또는 재실행 없이 마지막 로컬 기록을 읽을 수 있습니다. `list_execution_receipts(state_dir)`는 요약을 확인하는 도구입니다. 노트북 백엔드에 재접속하지 않고 저장된 큐 UID를 확인하려면 `reconcile_saved_execution(state_dir, project, python_path, operation_id)`를 명시적으로 호출합니다. 임시 배타적 세션 잠금 아래 저장된 환경 선택과 네이티브 커널 세대를 검증하며, 커널을 직접 연결 상태로 변경하지 않습니다. 실행 중 관측은 Jupyter Server 2.21.3, ipykernel 7.4.0, Jupyter Client 8.10.0 및 고정된 큐로 구성된 관리형 프로필에서 시작된 런타임에만 제공하며, 네이티브 kernel-info 메시지가 실행 상태 추적을 변경하지 않도록 명시적으로 설정합니다. 기존 및 호환되지 않는 저장 런타임은 유휴 상태에서 독립 관측을 사용할 수 있으며 실행 중 제어 채널 검증은 수행하지 않습니다. 검증된 유휴 세션에 이미 연결되어 있다면 기존 `reconcile_execution(operation_id)`도 사용할 수 있습니다. 연결이 정상인 상태에서 같은 UUID와 같은 소스를 다시 제출하면 저장된 상태만 반환하며, 같은 UUID에 다른 소스를 제출하면 거부합니다. 백엔드 장애로 새 제출이 차단된 상태에서는 기존 영수증 조회를 사용합니다. 독립 관측은 기존 소유권이 해제되어 아직 세션을 선택하지 않은 컨트롤러에서 수행합니다.
3. `OBSERVED`는 요청 해시, 정확한 UID, 커널 세대, 환경 메타데이터에 연결된 종료 증거이며, 커널 오류나 상위 큐 오류일 수도 있습니다. `UNKNOWN`은 응답 유실 또는 결과가 소비되었으나 저장하지 못한 경우처럼 실행 효과나 결과를 확인할 수 없음을 의미합니다. 부작용이 없었다고 간주하거나 자동으로 재실행하지 않습니다. 실행 중인 커널을 중단하거나 입력 응답을 보내지 않으며, 종료된 커널의 메모리를 복원하거나 외부 커널 재시작을 차단하지 않습니다. 로컬 기록 조회는 실시간 상태 확인이 아닙니다. 독립 관측 기능은 대기 중인 실행에 대해 `SUBMITTED`, 고정된 큐가 해당 UID의 입력 대기를 보고하면 `NEEDS_INPUT`을 반환할 수 있습니다. 입력 프롬프트를 보관하거나 반환하지 않으며 입력 응답을 보내지도 않습니다. 실제 진행 상태나 결과 관측 전후에 세대를 검증하고, 세대가 변경되면 실행 효과를 확정하지 않습니다. 큐의 종료 결과를 소비할 수 있으므로 읽기 전용 도구가 아닙니다. 확정된 영수증은 추가 조회 없이 로컬에서 반환하며, 기존 실행 중 노트북 재연결은 계속 거부합니다.

외부 컨트롤러와 선택 세션의 배타적 잠금이 유지되는 동안 내부 노트북 백엔드의 표준 입출력 연결이 종료되면, 컨트롤러는 새 백엔드 호출을 차단하고 기존 백엔드를 종료한 뒤 이미 기록된 제출 실행 UID를 동일한 검증된 영수증 관측 경로로 자동 확인합니다. 이 영수증 확인 과정에서는 새 백엔드 생성, 노트북 재연결, 입력 응답, 커널 재시작 또는 실행 재전송을 하지 않습니다. 제출 상태로 확인된 UID만 간격을 늘리며 확인하고, 종료 영수증을 영속화한 뒤 확인을 멈춥니다. 이미 종료된 관측 호출의 중단된 소비 조회 기록은 동일한 세션 잠금 아래 정확한 claim nonce를 검증해 UNKNOWN으로 확정하며 추가 GET은 수행하지 않습니다. 입력 대기나 소비 여부가 불확실한 조회는 반복하지 않습니다. 조회 전 세대나 저장소 검증에 연속 세 번 실패하면 자동 확인을 중단하고, 재연결 후에도 `receipt_recovery=observation_unverified`를 표시합니다. 별도의 복구 도구 없이 기존 영수증 조회로 보관된 결과를 읽을 수 있습니다. 연결이 손실된 상태에서는 `session_info`의 구조화된 응답에 연결, 영수증 복구 및 조건부 문서 읽기 후보 상태를 표시하며 새 실행을 거부합니다. 이 범위는 컨트롤러가 살아 있는 상태의 내부 백엔드 연결 장애에 한정하며, 외부 컨트롤러나 호스트 자체의 장애, 일반 노트북 작업의 재실행, 자동 문서 재연결까지 보장하지 않습니다. 원래 소유자가 사라진 경우 기존의 명시적 검증 연결 또는 독립 영수증 관측이 필요합니다.

명시적 세션 종료 이후에도 관리되는 로컬 세션 디렉터리에 기록이 남습니다. 제출한 소스와 인증 토큰은 저장하지 않지만 실행 출력 자체에 민감정보가 들어 있을 수 있습니다. 선택형 ledger는 비어 있지 않은 최대 256 KiB의 UTF-8 코드만 제출할 수 있으며 세션당 최대 256건, 기록당 최대 256 KiB의 JSON 출력을 보관합니다. 보관 한도를 넘는 출력은 크기와 해시를 기록하고 명시적으로 생략하며, 전송 한도를 넘는 응답은 종료 증거로 확정하지 않습니다. 상위 큐의 원본 오류 진단 문자열은 보관하지 않습니다. 비공개 저장소를 확인할 때 개별 관리 데이터베이스 또는 저널 파일이 96 MiB를 넘으면 거부하며, 이는 전체 디스크 사용량의 상한을 보장하는 것이 아닙니다. 데이터베이스 쓰기 도중 프로세스가 종료되어 SQLite의 롤백 저널(hot journal)이 남아 있으면 읽기 전용 조회가 실패할 수 있습니다. `recover_receipt_storage(state_dir)`는 세션 종료 이후에도 배타적 세션 잠금을 확보한 상태에서 기존 데이터베이스를 로컬 복구합니다. 서버, 인증 토큰 또는 코드 실행을 사용하지 않으며 다른 컨트롤러가 세션을 소유 중이면 거부합니다. 기록의 묵시적 삭제나 자동 재실행은 없습니다. 환경 버전 지문과 관측된 출력은 완전한 재현성 또는 정확히 한 번 실행을 보장하지 않습니다. 이 기록은 프로세스 단절 복구를 위한 것이며 전원 장애 또는 동일 사용자 권한의 악성 프로세스에 대한 보장을 제공하지 않습니다.

실행 기록을 처음 만들 때는 배타적 이름 변경이나 하드 링크를 지원하는 비공개 로컬 파일시스템을 사용하세요. 빈 스키마를 먼저 완성한 뒤 지정된 위치에 기록 파일을 만듭니다. 그 도중 멈췄다면 다음 소유자는 구조가 검증되고 요청이 하나도 없는 경우에만 설치용 임시 링크를 정리합니다. 기록이 손상됐거나 출처가 불명확하면 새 요청을 받지 않습니다. 파일을 보존하고 기존 작업의 결과를 먼저 확인하세요.

## 환경·세션·영수증 관리 도구

**고정 목록**에서 도구 이름은 가능한 작업을 나타냅니다. 사용 가능한 작업은 `session_info`로 확인하세요. 예를 들어 세션을 시작하기 전에는 셀 실행을 거절합니다. 이 모드에서는 목록 변경 알림을 보내지 않습니다.

**동적 목록**에서는 환경 선택 전, 연결 해제 후 또는 백엔드 장애 시에도 관리·영수증 도구가 남습니다. 일반 노트북 도구는 선택한 환경과 정상 백엔드가 검증될 때 제공합니다. 확인된 전송 장애가 감지되면 기존 호출을 정리하는 중에도 노트북 도구를 즉시 제외합니다. 정확한 장애 연결 종료 이후 기존 검증 후보가 남을 때만 기존 두 읽기 도구를 조건부로 유지하며, 마지막 후보가 철회되면 이 두 도구도 제외합니다. 기존 목록 캐시로 호출하더라도 사용할 수 없는 노트북 작업은 거부합니다. 명시적인 세션 작업 또는 자동 백엔드 정리로 실제 도구 목록의 변경이 확인되면 해당 초기화된 MCP 연결에만 표준 `notifications/tools/list_changed` 알림을 예약합니다. 평가된 도구 목록의 지문을 두 방식 모두 계산할 수 없으면 다음에 목록을 검증했을 때 정확히 무엇이 바뀌었는지 단정하지 않고 보수적인 갱신 알림을 한 번 예약합니다. 다른 연결에 전파하지 않습니다. 명시적인 세션 작업 또는 실제 제공 목록을 변경한 장애 이후 읽기 작업은 소유권 잠금을 해제한 뒤 관련 목록 갱신 처리가 끝나야 정상 응답이나 오류를 반환합니다. 자동 장애 감지는 독립적으로 알림을 예약하며, 같은 연결 안에서 도구 목록의 평가부터 반환까지 순차화해, 알림 대기가 뒤늦게 끝난 오래된 목록이 최신 SDK 검증 캐시를 덮어쓰지 않도록 합니다. 도구 목록을 평가할 때도 해당 평가에서 새로 예약된 목록 갱신 알림만 반환 전에 처리하며 SDK 검증 캐시의 신규 조회에도 적용됩니다. 동시에 진행 중인 앞선 목록 평가가 없다면 변경되지 않은 목록과 일반적인 캐시 조회에는 알림을 위한 추가 대기가 없습니다. 각 알림 전송은 제한된 시간 동안 수행하고 재시도하지 않습니다. 취소된 요청이나 그 이후의 독립적인 장애까지 그 응답 순서로 보장하지는 않습니다. 알림 전송 과정에서는 노트북 작업을 다시 실행하거나 새 백엔드를 시작하지 않습니다. 호스트 연결 종료, 전송 시간 초과 또는 클라이언트가 알림을 처리하지 않는 경우 전달이나 UI 갱신을 보장하지 않습니다. 필요하면 목록을 명시적으로 갱신합니다. 새 연결에서는 기존 세션을 명시적으로 검증해 연결해야 하며, 연결 실패를 새 세션 생성으로 바꾸지 않습니다. 대기열 접수와 취소는 공유 세션에서만 제공합니다.

| 도구 | 입력 | 기능 |
| --- | --- | --- |
| `discover_environments` | `project` | Python 환경 탐색 |
| `inspect_environment` | `python_path` | 환경·의존성 검사 |
| `create_environment` | `base_python`, `target_path` | 가상환경 생성 |
| `install_dependencies` | `python_path` | 의존성 설치 |
| `start_session` | `project`, `python_path`, `shared`, `auto_reconnect` (선택) | 세션 시작 |
| `session_info` | 없음 | 실행 환경·커널·접속 정보 조회 |
| `list_preserved_sessions` | 없음 | 저장 세션 메타데이터 조회(실행 여부 미확인) |
| `attach_session` | `state_dir`, `project`, `python_path`, `shared`, `auto_reconnect` (선택) | 검증된 기존 커널 세대에 재연결 |
| `detach_session` | 없음 | Jupyter를 유지하며 컨트롤러 연결 해제 |
| `stop_session` | 없음 | 현재 세션 명시적 종료 |
| `recover_receipt_storage` | `state_dir` | 쓰기 중단 후 분리된 저장소에서 배타적으로 수행하는 로컬 복구 |
| `queue_execution` | `operation_id`, `code` | 공유 세션에서 코드 실행을 예약하거나 동일 요청의 기존 기록 확인 |
| `cancel_queued_execution` | `operation_id` | 공유 세션에서 미전송 작업만 취소 |
| `submit_tracked_code` | `operation_id`, `code` | 검증된 유휴 커널에서 선택형 영수증과 함께 코드 한 번 제출 |
| `read_execution_receipt` | `state_dir`, `operation_id`, `kind` (선택) | 마지막 영속 기록을 순수 로컬 조회 |
| `list_execution_receipts` | `state_dir`, `kind` (선택) | 순수 로컬 요약 목록 조회 |
| `reconcile_execution` | `operation_id` | 선택된 검증 유휴 세션에서 알려진 큐 실행 관측 |
| `reconcile_saved_execution` | `state_dir`, `project`, `python_path`, `operation_id` | 임시 배타적 소유권으로 노트북 백엔드 접속 없이 저장 UID 관측 |

위 표에서 대기열 전용 두 도구를 제외한 관리·영수증 도구 16개는 항상 표시됩니다. 각 작업에는 해당 상태와 사용자 승인이 필요합니다. 공유 세션에 연결하면 `cancel_queued_execution`이 추가되고, `execute_code`를 사용할 수 있을 때 `queue_execution`이 표시됩니다. 백엔드가 제공하는 노트북 도구는 다음 17개까지입니다. `list_files`, `list_kernels`, `list_notebooks`, `use_notebook`, `unuse_notebook`, `read_notebook`, `insert_cell`, `overwrite_cell_source`, `edit_cell_source`, `execute_cell`, `insert_execute_code_cell`, `read_cell`, `delete_cell`, `clear_cell_output`, `move_cell`, `execute_code`, `restart_notebook`. 읽기 전용 5개는 `list_files`, `list_kernels`, `list_notebooks`, `read_notebook`, `read_cell`이며, 변경·실행에는 별도의 커널 세대 확인이 적용됩니다. 재시작은 사용자 요청 시에만 수행합니다.

## 개발 및 검증

로컬 소스 설치는 저장소 루트에서 `uv tool install --compile-bytecode .`을 실행합니다.

```sh
uv sync --locked --group dev
uv run --locked --no-sync ruff check .
uv run --locked --no-sync ruff format --check .
uv run --locked --no-sync basedpyright
uv run --locked --no-sync pytest -m 'not integration'
uv run --locked --no-sync pytest ci/test_integration_inventory.py
uv build --wheel --no-sources
```

[CI 워크플로](.github/workflows/ci.yml)의 필수 검사는 세 가지입니다. `quality`는 소스 시험과 wheel 빌드를, `integration`은 실제 Jupyter 누적 통합 시험을 실행합니다. `test-validator`는 같은 wheel을 Python 3.11에 설치해 명령, 패키지 내용, 버전 정보와 단위 시험 결과를 확인합니다. 재현 방법과 범위는 [CI 안내](ci/README.md)와 [검증 기록](VERIFICATION.ko.md)을 참고하세요.

## 기여자

[jlee-ax](https://github.com/jlee-ax)가 프로젝트를 관리합니다. [Codex](https://github.com/codex)는 코드, 시험과 문서에 기여합니다. 독립 검토와 소유자 승인 절차는 [기여 지침](AGENTS.md)에 있습니다.

## 라이선스

이 프로젝트는 [MIT 라이선스](LICENSE)를 사용합니다. [Datalayer Jupyter MCP Server](https://github.com/datalayer/jupyter-mcp-server)는 BSD 3-Clause 라이선스를 사용합니다.
