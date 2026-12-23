# FileTransfer 개발 및 배포 가이드

- 문서 상태: 정비 초안
- 작성일: 2026-12-09
- 기준: [기획서](PROJECT_PLAN.md), [요구사항](REQUIREMENTS.md) DEV-01~05, [아키텍처](ARCHITECTURE.md), [보안](SECURITY.md), [UI 명세](ui/UI_SPEC.md), [테스트 가이드](TEST_GUIDE.md)

기존 개발 환경 및 빌드 절차를 유지한다. 본 정비는 코드 수정이나 재시험을 포함하지 않는다. 실제 배포본과 문서의 불일치는 확인 후 수정한다.

## 개발 환경

Windows와 Python 3.14를 기준으로 검증했습니다. 앱 실행과 일반 테스트는 Python 표준 라이브러리만 사용합니다. 프로젝트 루트의 CMD에서 다음을 실행합니다.

```cmd
python -m venv .venv
.venv\Scripts\activate.bat
python -m filetransfer
python -m unittest -v
```

`FileTransfer.bat`은 `python -m filetransfer`와 같습니다. 인자 없이 실행하면 연결 설정 창으로 시작하고, `--local "C:\FT_Test\OfficeA" "C:\FT_Test\OfficeB"`(폴더를 생략하면 기본 테스트 폴더)는 한 PC의 폴더 두 개로 같은 메인 화면을 엽니다. EXE도 같은 진입점이며 `FileTransfer.exe --check`로 내장 런타임을 검사합니다. [테스트 가이드](TEST_GUIDE.md)

## 코드 구조

| 위치 | 역할 |
| --- | --- |
| `FileTransfer.bat`, `filetransfer/__main__.py` | 단일 진입점. BAT와 EXE가 모두 사용합니다. |
| `filetransfer/ui/` | 메인 비교 화면(`local.py`), 연결 설정(`login.py`), 테마·결과·키보드 |
| `filetransfer/remote_site.py` | 메인 화면이 상대 사무실을 FTPS로 읽고 받게 하는 연결부 |
| `filetransfer/transfer.py` | 파일 비교, 복사 규칙과 임시 파일 반영 |
| `filetransfer/relay.py` | FTPS 연결, 앱 간 요청·응답, 사무실별 역할 |
| `filetransfer/remote_copy.py` | 원격 전송 계획, 검증, 충돌 판별과 SQLite 기록 |
| `filetransfer/paths.py` | 실행 형태에 따른 앱 데이터 위치 |
| `tests/` | 자동 테스트 |
| `tools/` | Windows EXE와 배포 ZIP 빌드 |
| `docs/ui/` | 기존 UI 명세와 디자인 참고 자료 |

Git 작업 폴더의 테스트 데이터와 기록은 `local_test/`에 저장합니다. ZIP의 EXE로 실행하면 `%LOCALAPPDATA%\FileTransfer`를 사용합니다. 로컬 테스트 로그는 `transfer.log`, FTPS 기준과 전송 결과는 `remote-baseline.sqlite3`에 기록합니다. 실제 작업 파일은 사용자가 지정한 작업 드라이브에 둡니다.

## Windows 배포 ZIP

Windows 64비트 개발 PC에서 별도의 빌드 환경을 사용합니다.

```cmd
python -m venv .venv-build
.venv-build\Scripts\python.exe -m pip install -r tools\requirements-build.txt
.venv-build\Scripts\python.exe tools\build_windows.py
```

빌드 스크립트는 PyInstaller로 `FileTransfer.exe`(로고·아이콘 포함)를 만들고 내장 런타임을 검사한 뒤 `dist\FileTransfer.zip`을 생성합니다. ZIP에는 EXE, EXE의 `.sha256`, 저장소 루트의 [설치안내.txt](../설치안내.txt)가 들어갑니다. ZIP 자체의 해시는 `dist\FileTransfer.zip.sha256`에 별도로 저장합니다. 사무실별 설정이나 명령 사용법을 바꿀 때는 [설치 및 사용 가이드](USER_GUIDE.md)와 TXT를 함께 검토한 다음 ZIP을 다시 빌드합니다.

```powershell
Get-FileHash -Algorithm SHA256 .\FileTransfer.zip
Get-FileHash -Algorithm SHA256 .\FileTransfer.exe
```

EXE 해시는 압축을 푼 폴더에서 계산합니다. 계산한 값은 승인된 사내 채널에서 받은 기대 해시와 비교합니다. 해시는 서명된 설치 파일을 대신하지 않습니다.

배포 전 자동 테스트를 실행하고, ZIP을 새 폴더에 풀어 `FileTransfer.exe --check`를 확인합니다. `build/`, `dist/`, 가상환경, 테스트 데이터와 로그는 Git에서 제외합니다. [설치 및 사용 가이드](USER_GUIDE.md)


## 개발 및 변경 관리 원칙

- 단일 애플리케이션, 단일 메인 UI(`filetransfer/ui/local.py`)를 유지한다. 테스트 편의를 위한 별도 업무용 UI나 별도 전송 로직을 만들지 않는다.
- BAT와 EXE는 동일 진입점과 업무 정책을 사용한다. 로컬 테스트와 FTPS 연결의 차이는 데이터 접근 방식으로 제한한다(DEV-01).
- 기존 코드와 테스트를 재사용하고 불필요한 프레임워크 및 중복 구현을 피한다.
- 기능, 업무 정책, UI, 구조 및 보안 보호 변경은 영향 범위와 대안을 설명하고 사용자 승인을 받은 뒤 진행한다(DEV-02). 단순 오탈자 수정은 정책 변경과 구분한다.
- 조회 주기, 자동 실행, 중계 파일 정리 등 공용 NAS에 영향을 주는 변경은 별도 검토한다. 자동 실행은 현재 범위에서 제외한다.
- FTPS 인증서 검증, HMAC, 재전송 방지, DPAPI, 경로 제한, 임시 파일 반영, SHA-256, 충돌 보호 및 로그를 임의로 완화하지 않는다. 신규 실행 경로에도 동일 보호가 적용되는지 확인한다.
- 업무 파일의 자동 삭제 및 승인 없는 전송을 구현하지 않는다. 실제 NAS 및 업무 데이터 테스트는 별도 승인 후 수행한다.

## 변경 작업 절차 (DEV-02)

| 단계 | 수행 내용 | 기록 |
|---|---|---|
| 1. 요청 확인 | 요구사항 ID, 문제 재현 조건, 기대 동작 확인 | 변경 요청 |
| 2. 영향 분석 | 기존 코드, UI, 보안, 성능, 운영 및 테스트 영향 검토 | 영향 범위 및 대안 |
| 3. 승인 | 정책·범위 변경은 사용자 승인 후 진행 | 승인 내용 |
| 4. 구현 | 기존 모듈 재사용, 관련 회귀 테스트 추가 | 변경 파일 및 커밋 |
| 5. 검증 | 자동 테스트 및 필요한 로컬/모의 FTPS 시험 | 실제 결과 및 미수행 항목 |
| 6. 문서 갱신 | 변경된 요구사항·설계·사용법·시험 절차 반영 | CHANGELOG.md 및 관련 문서 |
| 7. 배포 판단 | 배포본 검증, 잔여 위험 및 승인 확인 | 배포 버전 및 해시 |

AI 개발 도구는 문서와 구현이 다르면 임의로 어느 한쪽을 기준으로 변경하지 않는다. 차이, 영향, 해결 제안을 보고한다. 테스트 통과 여부는 실제 실행 결과로만 기록하며 미실행을 통과로 표시하지 않는다.

## 테스트 및 배포 승인 (DEV-03, DEV-04)

자동 테스트 명령은 기존 AGENTS.md 기준으로 다음과 같다.

```cmd
python -m unittest discover -s tests
```

- [ ] 변경 기능과 기존 기능의 회귀 테스트 결과 기록
- [ ] 더미 폴더를 사용한 로컬 및 필요한 모의 FTPS 시험
- [ ] 동일 조건의 BAT/EXE 화면과 기능 비교(화면 변경 시 캡처 비교)
- [ ] 새 폴더에 배포 ZIP 압축 해제 및 EXE `--check` 실행
- [ ] ZIP 및 EXE 해시와 배포 버전 기록
- [ ] 설치안내.txt 및 사용자 가이드와 배포본 일치 확인
- [ ] Must 요구사항의 미충족·미검증 위험 검토 및 승인
- [ ] 신규 사용자 확대 전 다중 사용자·공용 NAS 부하·충돌 보호 시험 완료

현재 제한적 업무 사용과 신규 사용자 확대는 구분한다. 실제 성능·부하 시험은 아직 수행하지 않았으며, 합격 기준은 시험 계획과 운영 조건에 따라 확정한다. 이전 승인 배포본을 보관하고 문제 발생 시 신규 배포를 중지한다. 이전 버전 복귀 전 설정 및 SQLite 기록의 호환성을 확인한다. 자동 복귀 기능이 구현되었다는 의미는 아니다.

## 공개 저장소 관리 (DEV-05)

- 실제 회사명, 지역명, 서버 주소, 포트, 계정, 공유 키, 인증 정보, 내부 경로 및 업무 데이터를 공개하지 않는다.
- 예시 경로와 더미 데이터만 문서와 테스트에 사용한다. 실제 운영 설정은 별도 관리한다.
- 소스 기본값, 설정 파일, 스크린샷, 프로토타입, 테스트 데이터, 로그 및 Git 전체 이력을 공개 전 점검한다. `.gitignore`만으로 기존 커밋의 민감 정보가 제거되지는 않는다.
- 민감 정보가 발견되면 공개를 중단하고 필요 시 자격 증명 교체 및 이력 정리를 검토한다.

## 확인 필요 사항

| 항목 | 상태 |
|---|---|
| 기존 Python 3.14 및 빌드 절차 | 기존 문서 기준, 재실행 미수행 |
| BAT/EXE 일치 및 자동 테스트 | 이번 정비에서 재검증하지 않음 |
| 대량 처리 한도 및 덮어쓰기 정책 | 요구사항의 미확정 사항 참조 |
| 다중 사용자 및 서버 부하 | 실환경 시험 필요 |
| USER_GUIDE.md 설치 문서 통합 | 후속 문서 정비 시 참조 경로 최종 확인 |
| Git 공개 안전성 | 저장소 전체 점검 필요 |

변경 절차와 배포 체크리스트는 운영 기준 초안이며, 현재 구현 또는 시험 완료를 의미하지 않는다.

## 라이선스 고지와 공개 전 점검
배포 범위는 동일 법인 내부 업무용이다. 파이썬 표준 라이브러리만 쓰며 배포 EXE는 PyInstaller로 Python 런타임 등을 묶는다. 출처와 확인 상태는 [THIRD_PARTY_NOTICES.txt](../THIRD_PARTY_NOTICES.txt).

- 빌드는 ZIP에 `THIRD_PARTY_NOTICES.txt`와 `licenses/`(`INVENTORY.txt`에 미확인 항목 표기)를 넣는다. 미확인 항목이 있어도 빌드를 막지 않는다. 키 파일은 ZIP에 넣지 않으며 빌드가 읽거나 옮기지 않는다.
- `tools/check_public_files.py`가 내부 정보·비밀·미검토 바이너리를 점검한다. 비공개 원본은 이력에 검토하지 않은 이미지와 과거 테스트 임시 파일이 있어 훅을 활성화하지 않았다. 공개 저장소로 옮기는 파일만 점검한다.
