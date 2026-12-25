# 검증 기록

[English](VERIFICATION.md) | [한국어](VERIFICATION.ko.md)

## 현재 검증된 개발 기준 — 2026-12-25

[PR #31까지 병합된 main](https://github.com/jlee-ax/jupyter-live-mcp/commit/f0123524d6b2fbb0e7182154e53addc1cd8e403a), Linux x86_64 호스팅 러너, Python 3.12, 고정 의존성. 다음 결과는 해당 개발 소스의 검증 기록이며 새 버전의 공개 릴리스를 뜻하지 않습니다.

| 검사 | 실제 호스팅 결과 |
| --- | --- |
| 품질 | [Run 51724086271](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51724086271): 단위 테스트 188건 통과(skip 0), lint·format·엄격 타입 검사·wheel 빌드 통과 |
| 네이티브 검증기 | [Run 51724086200](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51724086200): 777건 통과, skip 0 |
| 실제 통합 | [Run 51724086271, integration](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51724086271/job/159897451318): 18건 모두 통과, skip 0, 954.77초 |
| 보호된 통합 검증기 | 자체 테스트 34건 통과; 독립 아카이브의 기준 18건·선택 18건·실제 JUnit 실행 18건 식별자 정확히 일치, skip·failure·error·중복 0 |
| 공식 결과 파일 | integration-results ID 17825705149 (SHA-256 `105e1525466f26de3f670050e61fab2aeeb56a7247bd4c084b5b84a5e03b3d79`), 증거 파일 3개 검증 |

보호된 실제 push 검사에서 직전 커밋 `2bc59cbd69cf0d5903e5c787949d421d218cc27c`와 결과 main/tree `f0123524d6b2fbb0e7182154e53addc1cd8e403a` / `e076b9f8cec9fb0478f9f44221a36a3285f53003`을 확인했습니다. PR #31은 누적 테스트 식별자 검증과 일반 보호 Maintainer 병합의 독립 리뷰 확인을 강화한 변경이며 노트북 런타임 기능을 추가한 것은 아닙니다. 앞선 [#30 제품 소스 push](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51713701530)에서도 단위 테스트 188건과 실제 통합 18건이 skip 없이 통과(1010.01초)했고 [검증기](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51713701556) 731건이 통과했습니다.

검증된 범위: 분리된 Python 선택 및 실제 노트북 실행, 인증된 프로세스 제어와 동일한 살아 있는 커널 세대에 명시적 연결, 추가 브라우저 프런트엔드 없이 네이티브 세대 확인, 선택형 컨트롤러 데몬 재접속, 컨트롤러 종료 뒤 저장된 실행 영수증 관측, 관리형 런타임의 실행 중 저장 UID 관측, 동일한 소유권이 살아 있는 내부 백엔드 장애에서 새 백엔드·재실행·수동 복구 호출 없이 기존 UID를 자동 관측, 기존 오프라인 브라우저 출력 유지, 선택형 비공개 문서 출처·소유권 경계. 현재 병합 후 비공개 프로필 테스트도 정확한 소유권, 거부 사례 11건, 기존 room 읽기, 만료된 소유권 거부, 관측 중 새 커널 0개를 확인했습니다. 마지막 항목은 비공개 출처 검증 기반에 대한 검증이며 공개 노트북 선택이나 문서 복구 자동화를 의미하지 않습니다.

현재 한계: 자동 복구는 기존 소유자가 살아 있는 상태의 확인된 제출 영수증에 한정됩니다. 일반적인 정확히 한 번 실행, 외부 컨트롤러·호스트 자동 복구, 종료된 커널의 메모리 복원, 임의 문서 재연결 또는 파일시스템 샌드박스를 보장하지 않습니다. 현재 개발 소스의 Windows 실행과 Codex 플러그인의 실제 환경 선택 UI는 미검증입니다. 아래 macOS·Codex CLI 기록은 이전 소스의 검증입니다. 비교 실험을 일반적 성능 우위로 해석하지 않습니다.

### 현재 통합 테스트 재현

[CI 워크플로](.github/workflows/ci.yml)와 [의존성 설정](ci/README.md)의 고정 조건으로 Linux x86_64, Python 3.12, uv 0.13.15를 사용합니다. 해당 소스 루트에서 실행합니다.

```sh
uv sync --locked --group dev --python 3.12
constraints="$(mktemp)"
uv export --locked --format requirements-txt --no-hashes --no-header --no-emit-project --group dev > "$constraints"
uv pip install --strict --require-hashes --constraint "$constraints" -r ci/integration-requirements.txt
uv pip check
rm "$constraints"
JUPYTER_LIVE_TEST_PYTHON="$PWD/.venv/bin/python" \
  JUPYTER_LIVE_TEST_REQUIREMENTS="$PWD/ci/integration-requirements.txt" \
  uv run --locked --no-sync pytest -m integration --junitxml=test-results/integration.xml
```

호스팅 CI는 고정 의존성을 설치한 뒤 `PIP_NO_INDEX=1`을 설정하여 테스트용 선택 환경이 고정 조건을 벗어나 패키지를 가져오지 못하게 합니다. 로컬에서 같은 방식으로 실행하려면 해시가 고정된 패키지를 사용할 수 있어야 합니다. 패키지가 없다고 lock을 바꾸지 않습니다. 로컬 통합 성공 자체는 새 호스팅 승인 결과가 아닙니다. 정확한 워크플로 실행과 누적 증거 파일(기준·선택 JSON과 integration XML)을 확인하세요. 커널·브라우저·환경 문제로 실패한 테스트를 생략하지 않습니다.

## 0.1.0 과거 기준 기록 (2026년 10월)

아래 기록과 재현 명령 및 당시 검증 범위는 역사적 기준이며, 현재 검증 결과는 위 표를 따릅니다.

- 코드·패키지 검증일: 2026-10-10
- 실행 환경: macOS, Python 3.12

### 검사 결과

| 항목 | 결과 |
| --- | --- |
| 전체 테스트 | 18 passed in 53.51s, 실패·건너뜀 없음 |
| Ruff 코드·포맷 검사 | 통과 |
| basedpyright | 오류·경고 0개 |
| wheel·소스 배포 파일 빌드 | 통과 |
| 별도 uv 도구 환경에 wheel 설치 | CLI 환경 검사에서 `ready=true` 확인 |
| 설치된 wheel의 MCP 초기 연결 | 관리 도구 7개, `selection_required` 상태, Jupyter 미기동 확인 |
| 새 분석 환경의 서버·세션 제어 테스트 | 6개 통과 |

### 세션과 노트북 실행

`teaching-env`와 `research-env`에서 각각 노트북을 생성하고 MCP로 코드 셀을 삽입·실행·조회했습니다. 출력에서 선택한 환경의 `sys.prefix`와 계산 결과 `42`를 확인했습니다.

커널의 실행 환경은 `sys.executable`과 `sys.prefix`를 선택한 환경과 대조해 검증합니다. 검증 실패 시 MCP 백엔드와 Jupyter 세션을 종료하고 오류를 반환합니다.

다음 동작을 확인했습니다.

- 가상환경 Python의 심볼릭 링크 유지와 필수 패키지 버전 검사
- 기존 환경 경로 덮어쓰기 거부
- 인증되지 않은 Jupyter 접근 거부
- 활성 세션의 Python 교체 거부
- 백엔드 시작 실패 시 세션 정리
- MCP 연결 종료 후 Jupyter 유지와 명시적 종료

### 의존성 호환

`code-sandboxes 1.10.0`은 Datalayer `jupyter-mcp-server 1.1.4`가 사용하는 `jupyter` 백엔드 이름을 인식하지 못했습니다. 환경 검사와 설치 조건을 `code-sandboxes==0.17.0`으로 고정한 뒤 실행을 확인했습니다.

### GitHub 소스 설치

[커밋 7d4f4c0](https://github.com/jlee-ax/jupyter-live-mcp/commit/7d4f4c06f98d0358177510799626a2f00b065773)의 소스를 별도 uv 도구 환경에 설치했습니다. 설치된 CLI로 분석 환경을 검사해 `ready=true`를 확인했습니다.

### Codex CLI 검증 — 2026-10-15

[커밋 99fb018](https://github.com/jlee-ax/jupyter-live-mcp/commit/99fb018628523ca9b21531c7498c96ad31915222)의 소스 설치와 수동 MCP 등록 후, Codex CLI에서 환경 후보를 조회하고 프로젝트의 `.venv`를 선택했습니다. 선택한 환경의 Jupyter 서버·커널 실행과 JupyterLab 접속을 확인했습니다.

[화면 기록](docs/assets/codex-install-and-start.gif)은 JupyterLab 터미널에서 촬영했으며, 브라우저 인증에는 검증용 로컬 도구를 사용했습니다.

### 통합 테스트 재현

macOS에서 저장소 루트를 기준으로 실행합니다. 개발 환경에 Jupyter 의존성을 설치하고, `JUPYTER_LIVE_TEST_PYTHON`을 지정해 세션 수명주기 검증을 포함합니다.

```sh
uv sync --group dev --python 3.12
uv pip install --python .venv/bin/python \
  'jupyterlab>=4,<5' \
  'jupyter-collaboration>=4,<5' \
  'ipykernel>=6,<8' \
  'jupyter-mcp-server==1.1.4' \
  'code-sandboxes==0.17.0'
JUPYTER_LIVE_TEST_PYTHON="$PWD/.venv/bin/python" \
  uv run --no-sync pytest -m integration
```

### 검증 범위

| 대상 | 상태 |
| --- | --- |
| macOS·Python 3.12의 CLI, MCP, Jupyter 실행 | 검증 완료 |
| 수동 MCP 등록 후 Codex CLI의 환경 선택·Jupyter 실행 | 2026-10-15 검증 완료 |
| Windows·Linux 실행 | 미검증 |
| Codex 플러그인 설치 후 환경 선택 질문이 표시되는 UI 과정 | 미검증 |
| GitHub Actions 실행 | 호스팅 CI 설정: `.github/workflows/ci.yml`. Linux 검증 여부는 실제 실행 결과로 확인. |
