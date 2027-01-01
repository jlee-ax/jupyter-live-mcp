# 검증 기록

[English](VERIFICATION.md) | [한국어](VERIFICATION.ko.md)

## 1차 베타 검증 범위와 한계

1차 베타는 선택한 Python 환경에서 Datalayer를 사용합니다. 아래 두 비교에 사용한 개발판은 서로 다릅니다. 모델이 답변을 작성하는 시간은 포함하지 않았습니다. 배포 여부는 해당 배포 파일로 검증한 결과를 기준으로 판단하세요.

| 과제 | 관측 결과 | 한계 |
| --- | --- | --- |
| 도구 응답 유실, 개발판 `d1fc49f` | 세 제품 모두 다음 질문에 6회 전부 정답을 냈습니다. 원 출력 회수, 이전 편집 버전 거절, 정정 1회 실행까지 모두 충족한 횟수는 Live 6/6, MCP Jupyter Notebook 0.12.0과 Datalayer 2.3.1 Yjs 모드 각각 0/6이었습니다. | 시험 클라이언트에서 완료된 응답 하나를 받지 못하게 했습니다. 커널이나 컴퓨터가 종료된 경우는 확인하지 않았습니다. Datalayer Loro 모드는 비교에서 제외했습니다. |
| 자료 적재 뒤 네 질문, `49852d8`과 개발판 `ed4035c` 비교 | 고객 5천 명과 5만 명, 총 12쌍의 세션에서 기준 시간 ÷ 개발판 시간의 중앙값은 질문 1.092배, 전체 1.203배였습니다. 전체 시간의 95백분위는 15.52초에서 17.30초로 늘었습니다. | 질문 속도 목표 1.10배에 못 미쳤습니다. 같은 과제에서 MCP Jupyter Notebook이 중앙값 118ms 빨랐습니다. 종료 시 저장을 잘못 판단하는 문제도 있어 이 개발판은 제외했습니다. |

실행 기록, 화면에 표시된 출력, 파일 저장은 각각 확인해야 합니다. 마지막 변경을 확인하기 전에 창이 닫혔다면 [세션 종료 안내](README.ko.md)를 참고하세요. 아래의 과거 비교는 과제와 제품 버전이 다릅니다.

## 로컬 성능 비교 · 2026-12-28

Apple M1 한 대와 Python 3.12.13에서 설치한 서버 세 제품의 실행 순서를 여섯 가지로 바꿔 가며 시험했습니다. 새 Jupyter 세션마다 셀 5개인 같은 노트북에서 작업을 10회 반복했습니다. 한 작업은 셀 읽기, 수정과 실행, 출력 재조회, 같은 커널에서 별도 코드로 실행 횟수 확인까지입니다. 수정·실행을 결합한 제품은 네 번, 나머지는 다섯 번 호출했습니다. 제품별 60회 모두 예상한 값이 반환됐고, 매 세션에서 독립적인 실시간 연결로 최종 문서 상태도 확인했습니다.

| 서버 | 반복 중앙값 / 95백분위 | 시작부터 작업 10회 완료까지 중앙값 |
| --- | ---: | ---: |
| Jupyter Live MCP 직접 연결 (로컬 빌드 `efbe21b`, 작업당 MCP 호출 5회) | 138 / 233ms | 6.21초 |
| [Datalayer 2.3.1](https://pypi.org/project/jupyter-mcp-server/2.3.1/) Yjs 모드 | 2,093 / 2,126ms | 28.39초 |
| [MCP Jupyter Notebook 0.12.0](https://pypi.org/project/mcp-jupyter-notebook/0.12.0/) 공동 편집 필수 모드 | 21 / 35ms | 5.08초 |

직접 연결한 MCP 클라이언트부터 로컬 JupyterLab 4.7과 커널까지 측정했습니다. 외부 Jupyter 인스턴스가 필요한 제품은 해당 서버 준비 후 시작했고 준비 시간을 포함했습니다. 관리형 서버는 병렬 시작을 허용했습니다. 종료와 모델 추론, 마지막 독립 검사는 제외했습니다. 제품별 복구 범위와 작업에 따라 실제 속도 차이는 달라집니다.

## PR #50 병합 후 보호된 기준 · 2026-12-27

[커밋 `b555f47`](https://github.com/jlee-ax/jupyter-live-mcp/commit/b555f47b27f4f3cc575002d161f16c10b6045aee)은 공유 세션, 순서에 따른 코드 실행과 노트북 복구를 포함합니다. [Linux 품질·통합 검사](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/52088183648)에서 비통합 354건, 목록 검사 34건과 실제 통합 27건이 통과했습니다. [별도 검증기](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/52088183701)도 794건 통과했습니다. 로컬 macOS에서는 시험 실행 방식을 플랫폼에 맞춰 조정해 같은 식별자의 통합 시험 27건을 확인했습니다.

위 결과는 해당 커밋에 한정됩니다. 이후 변경은 대상 커밋과 [워크플로 실행](https://github.com/jlee-ax/jupyter-live-mcp/actions/workflows/ci.yml), 첨부된 시험 자료를 대조하세요. 패키지 버전만으로 빌드를 구분할 수 없습니다. 운영체제별 요건은 [설치 확인](README.ko.md#설치-확인)을 참고하세요.

## PR #31 병합 당시 기록 · 2026-12-25

[PR #31까지 병합된 main](https://github.com/jlee-ax/jupyter-live-mcp/commit/f0123524d6b2fbb0e7182154e53addc1cd8e403a), Linux x86_64 호스팅 러너, Python 3.12, 고정 의존성. 다음 결과는 해당 개발 소스의 검증 기록이며 새 버전의 공개 릴리스를 뜻하지 않습니다.

| 검사 | 실제 호스팅 결과 |
| --- | --- |
| 품질 | [Run 51724086271](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51724086271): 단위 테스트 188건 통과(skip 0), lint·format·엄격 타입 검사·wheel 빌드 통과 |
| 네이티브 검증기 | [Run 51724086200](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51724086200): 777건 통과, skip 0 |
| 실제 통합 | [Run 51724086271, integration](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51724086271/job/159897451318): 18건 모두 통과, skip 0, 954.77초 |
| 보호된 통합 검증기 | 자체 테스트 34건 통과; 독립 아카이브의 기준 18건·선택 18건·실제 JUnit 실행 18건 식별자 정확히 일치, skip·failure·error·중복 0 |
| 공식 결과 파일 | integration-results ID 17825705149 (SHA-256 `105e1525466f26de3f670050e61fab2aeeb56a7247bd4c084b5b84a5e03b3d79`), 증거 파일 3개 검증 |

보호된 실제 push 검사에서 직전 커밋 `2bc59cbd69cf0d5903e5c787949d421d218cc27c`와 결과 main/tree `f0123524d6b2fbb0e7182154e53addc1cd8e403a` / `e076b9f8cec9fb0478f9f44221a36a3285f53003`을 확인했습니다. PR #31은 누적 테스트 식별자 검증과 일반 보호 Maintainer 병합의 독립 리뷰 확인을 강화한 변경이며 노트북 런타임 기능을 추가한 것은 아닙니다. 앞선 [#30 제품 소스 push](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51713701530)에서도 단위 테스트 188건과 실제 통합 18건이 skip 없이 통과(1010.01초)했고 [검증기](https://github.com/jlee-ax/jupyter-live-mcp/actions/runs/51713701556) 731건이 통과했습니다.

검증된 범위: 분리된 Python 선택 및 실제 노트북 실행, 인증된 프로세스 제어와 동일한 살아 있는 커널 세대에 명시적 연결, 추가 브라우저 프런트엔드 없이 네이티브 세대 확인, 선택형 컨트롤러 데몬 재접속, 컨트롤러 종료 뒤 저장된 실행 영수증 관측, 관리형 런타임의 실행 중 저장 UID 관측, 동일한 소유권이 살아 있는 내부 백엔드 장애에서 새 백엔드·재실행·수동 복구 호출 없이 기존 UID를 자동 관측, 기존 오프라인 브라우저 출력 유지, 선택형 비공개 문서 출처·소유권 경계. #31 병합 후 비공개 프로필 테스트에서도 정확한 소유권, 거부 사례 11건, 기존 room 읽기, 만료된 소유권 거부, 관측 중 새 커널 0개를 확인했습니다. 마지막 항목은 비공개 출처 검증 기반에 대한 검증이며 공개 노트북 선택이나 문서 복구 자동화를 의미하지 않습니다.

당시에는 기존 소유자가 유지된 제출 영수증에 한해 자동 복구를 검증했습니다. 이 빌드의 Windows 실행과 Codex 플러그인의 환경 선택 UI는 검증 범위 밖이었습니다. 모든 작업의 정확히 한 번 실행, 종료된 커널의 메모리 복원, 파일시스템 격리나 전반적 성능 우위를 보장하지 않습니다.

## 로컬 Linux 통합 시험 재현

[CI 워크플로](.github/workflows/ci.yml)와 [의존성 설정](ci/README.md)의 고정 조건으로 Linux x86_64, Python 3.12, uv 0.13.15를 사용합니다. 해당 소스 루트에서 실행합니다. 실제 브라우저 검사를 위해 `google-chrome` 또는 `chromium`을 `PATH`에서 실행할 수 있어야 합니다. 다른 세션과 분리된 시험용 환경을 사용하세요.

```sh
uv sync --locked --group dev --python 3.12
constraints="$(mktemp)"
uv export --locked --format requirements-txt --no-hashes --no-header --no-emit-project --group dev > "$constraints"
uv pip install --strict --require-hashes --constraint "$constraints" -r ci/integration-requirements.txt
uv pip check
rm "$constraints"
PIP_NO_INDEX=1 JUPYTER_LIVE_TEST_PYTHON="$PWD/.venv/bin/python" \
  JUPYTER_LIVE_TEST_REQUIREMENTS="$PWD/ci/integration-requirements.txt" \
  uv run --locked --no-sync pytest -m integration --junitxml=test-results/integration.xml
```

호스팅 CI는 고정 의존성을 설치한 뒤 `PIP_NO_INDEX=1`을 설정하여 테스트용 선택 환경이 고정 조건을 벗어나 패키지를 가져오지 못하게 합니다. 로컬에서 같은 방식으로 실행하려면 해시가 고정된 패키지를 사용할 수 있어야 합니다. 패키지가 없다고 lock을 바꾸지 않습니다. 로컬 통합 성공 자체는 새 호스팅 승인 결과가 아닙니다. 정확한 워크플로 실행과 누적 증거 파일(기준·선택 JSON과 integration XML)을 확인하세요. 커널·브라우저·환경 문제로 실패한 테스트를 생략하지 않습니다.

## 0.1.0 과거 기준 기록 (2026년 10월)

아래 기록과 재현 명령은 2026년 10월 당시 소스에만 적용됩니다.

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
