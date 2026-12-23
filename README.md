# FileTransfer

서로 다른 네트워크를 사용하는 사무실 간 제작 파일의 조회·비교·전송을 간소화하는 Windows 데스크톱 도구입니다. 기존 FTPS 인프라를 활용하며, 사용자가 필요한 파일을 확인하고 승인한 시점에 수신하는 방식입니다.

## 개발 배경

제작 데이터를 확인하거나 공유할 때 상대 사무실 PC에 원격 접속하여 FTP 업로드·다운로드를 반복해야 했습니다. 기존 자동 동기화 시도에서는 양쪽 파일 상태와 수정 시각이 달라 최신 파일을 판단하기 어려웠습니다. 기존 데이터를 보존하면서 필요한 파일만 안전하게 가져오는 것을 목표로 개발했습니다.

| 기존 업무 | FileTransfer |
|---|---|
| 원격 접속, 원본 탐색, FTP 업로드·다운로드, 대상 드라이브 반영 | 상대 앱 실행 확인, 파일 비교, 전송 선택 및 승인, 결과 확인 |

## 시스템 구조

```mermaid
flowchart LR
    A[사무실 A 공유 드라이브] <--> AA[FileTransfer A]
    AA <-->|FTPS| N[기존 NAS 중계 폴더]
    N <-->|FTPS| BB[FileTransfer B]
    BB <--> B[사무실 B 공유 드라이브]
```

두 사무실에서 동일 프로그램을 실행하고, 수신하는 쪽에서 전송을 시작합니다. 제작 데이터 저장소와 중계 NAS는 별개이며 별도 앱 서버를 구축하지 않습니다. 자동 동기화 및 업무 파일 삭제는 범위에 포함하지 않습니다.

## 주요 기능

기존 구현 문서 기준이며 최신 배포본의 세부 동작은 추가 검증 대상입니다.

| 기능 | 설명 |
|---|---|
| 파일 조회 및 비교 | 상대 경로의 파일 유무, 수정 시각, 크기 비교. 메타데이터만으로 내용 동일성을 단정하지 않음 |
| 선택 전송 | 파일 및 폴더 선택, 전송 계획 확인, 하위 구조 유지 |
| 제작 데이터 | 프로젝트·에피소드·컷 기반 시퀀스, 영상, 어셋, 애니데이터 조회·전송 |
| 보내기 | 받는 PC가 허용한 경우 일반 파일·영상·애니데이터를 상대에게 보냄(실환경 미검증) |
| 덮어쓰기 | 신규만, 원본 수정일 최신, 전체 덮어쓰기 정책 및 추가 확인. 최초 덮어쓰기의 실제 구현은 확인 필요 |
| 데이터 보호 | 전송 전 재조회, 충돌 보류, 임시 파일 및 무결성 검증(내용이 같으면 쓰지 않고 건너뜀), 수신 측 전용 파일 보존 |
| 전송 제어 | 진행률, 일시정지·중단·재시도, 결과 및 오류 이력 |
| 연결 설정 | 연결 정보 저장 및 Windows 계정 기반 자격 증명 보호 |

## 화면

| 화면 | 이미지 |
|---|---|
| 파일 비교: 사무실 목록 둘을 나란히 비교하고 승인 후 전송 | ![메인 화면](docs/images/main-lists.png) |
| 전송 결과와 로그: 결과·로그는 평소 한 줄로 접혀 있다가 펼칩니다 | ![결과와 로그](docs/images/main-results.png) |
| 시퀀스 동기화: 컷 단위로 프레임 차이를 비교 | ![시퀀스 동기화](docs/images/sequence.png) |
| 영상 동기화: 편집 영상을 비교 | ![영상 동기화](docs/images/video.png) |

화면 구성은 왼쪽 메뉴(일반 전송·시퀀스·영상·어셋·애니데이터)와 위쪽 전송 방향 단추, 두 사무실 목록입니다. 모든 화면 캡처는 더미 파일로 만든 것이며 [이미지 목록](docs/images/README.md)에서 전체를 볼 수 있습니다. 화면 속 사무실 이름은 앱의 표기이며 공개 전에 익명화 여부를 확인합니다.

## 기술 스택

| 구분 | 기술 |
|---|---|
| 언어/UI | Python 3.14, Tkinter/ttk |
| 통신 | 명시적 FTPS, ftplib.FTP_TLS, ssl |
| 보호 | 인증서 검증, HMAC-SHA-256, SHA-256, DPAPI |
| 저장 | SQLite, 로컬 로그 |
| 배포 | PyInstaller, Windows 64비트 EXE |
| 테스트 | unittest, 더미 폴더, 모의 FTPS |

## 실행 방법

- 사용자: 승인된 동일 버전의 배포 ZIP을 각 PC에 풀고 `FileTransfer.exe` 실행. Python 설치 불필요. 내부 연결 정보는 별도 전달받습니다.
- 개발: `FileTransfer.bat` 실행. 로컬 시험은 `FileTransfer.bat --local "C:\\Test\\OfficeA" "C:\\Test\\OfficeB"`처럼 실제 생성한 더미 폴더를 지정합니다.
- 자동 테스트: `python -m unittest discover -s tests`
- 빌드: `python tools/build_windows.py` (개발 가이드의 준비 절차 참조).

## 업무 적용 및 검증 상태

제한적 실제 업무 사용에서 상대 PC를 원격으로 조작하며 파일을 확인·다운로드하는 절차를 줄일 수 있음을 사용자 경험으로 확인했습니다. 정량적인 시간 절감률, 순수 전송 성능, NAS 부하 및 다중 사용자 안정성은 아직 측정하지 않았습니다. 기존 문서에는 로컬·모의 FTPS 검증 기록이 있으나 이번 문서 정비에서 재실행하지 않았습니다.

향후 개선 범위는 폴더 전체 조회와 선택적 갱신, 전송 대기열, 추가 성능 최적화입니다. 설치 확대 전 다중 사용자 및 공용 NAS 부하를 검증합니다. Windows 자동 실행은 부하 검증 이후 재검토합니다.

## 문서

| 문서 | 내용 |
|---|---|
| [PROJECT_PLAN](docs/PROJECT_PLAN.md) | 목적, 범위, 운영 원칙 |
| [REQUIREMENTS](docs/REQUIREMENTS.md) | 요구사항, 우선순위, 수용 기준, 미확정 사항 |
| [ARCHITECTURE](docs/ARCHITECTURE.md) | 시스템 및 전송 구조 |
| [SECURITY](docs/SECURITY.md) | 보호 정책과 잔여 위험 |
| [UI_SPEC](docs/ui/UI_SPEC.md) | 화면 및 동작 명세 |
| [TEST_GUIDE](docs/TEST_GUIDE.md) | 시험 절차와 검증 계획 |
| [DEVELOPMENT](docs/DEVELOPMENT.md) | 개발·빌드·배포 기준 |
| [USER_GUIDE](docs/USER_GUIDE.md) | 설치 및 사용 방법 |
| [CHANGELOG](docs/CHANGELOG.md) | 변경 이력 및 기록 규칙 |
| [AGENTS](AGENTS.md) | AI 개발 협업 규칙 |

## 공개 및 사용 범위

이 저장소는 비공개 원본입니다. 공개용은 익명화한 문서와 소스만 담은 별도 저장소(FileTransfer_Public)로 관리하며, 원본의 파일과 이력을 그대로 옮기지 않습니다. 프로그램은 사내 업무 지원을 목적으로 개발되었으며 실행 파일 및 배포 패키지는 외부에 제공하지 않습니다. 문서의 내부 접속 정보는 익명화합니다.

## 라이선스

외부 라이브러리에는 각 구성 요소의 라이선스가 적용됩니다. 관련 정보는 [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt)를 참고해 주세요. 자체 소스코드에 대한 별도의 오픈소스 라이선스는 지정하지 않았습니다.

## 기술 스택

| 구분 | 기술 |
|---|---|
| 언어/UI | Python 3.14, Tkinter/ttk |
| 통신 | 명시적 FTPS, ftplib.FTP_TLS, ssl |
| 보호 | 인증서 검증, HMAC-SHA-256, SHA-256, DPAPI |
| 저장 | SQLite, 로컬 로그 |
| 배포 | PyInstaller, Windows 64비트 EXE |
| 테스트 | unittest, 더미 폴더, 모의 FTPS |

## 실행 방법

- 사용자: 승인된 동일 버전의 배포 ZIP을 각 PC에 풀고 `FileTransfer.exe` 실행. Python 설치 불필요. 내부 연결 정보는 별도 전달받습니다.
- 개발: `FileTransfer.bat` 실행. 로컬 시험은 `FileTransfer.bat --local "C:\\Test\\OfficeA" "C:\\Test\\OfficeB"`처럼 실제 생성한 더미 폴더를 지정합니다.
- 자동 테스트: `python -m unittest discover -s tests`
- 빌드: `python tools/build_windows.py` (개발 가이드의 준비 절차 참조).

## 업무 적용 및 검증 상태

제한적 실제 업무 사용에서 상대 PC를 원격으로 조작하며 파일을 확인·다운로드하는 절차를 줄일 수 있음을 사용자 경험으로 확인했습니다. 정량적인 시간 절감률, 순수 전송 성능, NAS 부하 및 다중 사용자 안정성은 아직 측정하지 않았습니다. 기존 문서에는 로컬·모의 FTPS 검증 기록이 있으나 이번 문서 정비에서 재실행하지 않았습니다.

향후 개선 범위는 폴더 전체 조회와 선택적 갱신, 전송 대기열, 추가 성능 최적화입니다. 설치 확대 전 다중 사용자 및 공용 NAS 부하를 검증합니다. Windows 자동 실행은 부하 검증 이후 재검토합니다.

## 문서

| 문서 | 내용 |
|---|---|
| [PROJECT_PLAN](docs/PROJECT_PLAN.md) | 목적, 범위, 운영 원칙 |
| [REQUIREMENTS](docs/REQUIREMENTS.md) | 요구사항, 우선순위, 수용 기준, 미확정 사항 |
| [ARCHITECTURE](docs/ARCHITECTURE.md) | 시스템 및 전송 구조 |
| [SECURITY](docs/SECURITY.md) | 보호 정책과 잔여 위험 |
| [UI_SPEC](docs/ui/UI_SPEC.md) | 화면 및 동작 명세 |
| [TEST_GUIDE](docs/TEST_GUIDE.md) | 시험 절차와 검증 계획 |
| [DEVELOPMENT](docs/DEVELOPMENT.md) | 개발·빌드·배포 기준 |
| [USER_GUIDE](docs/USER_GUIDE.md) | 설치 및 사용 방법 |
| [CHANGELOG](docs/CHANGELOG.md) | 변경 이력 및 기록 규칙 |
| [AGENTS](AGENTS.md) | AI 개발 협업 규칙 |

## 저장소 구분과 라이선스

이 저장소는 **비공개 원본**입니다. 공개용은 익명화한 문서와 소스만 담은 별도 저장소(`FileTransfer_Public`)로 분리해 관리하며, 이 저장소의 내용을 공개 저장소로 일괄 복사하지 않습니다. 공개 저장소에는 공개 점검을 통과하고 사용자가 확인한 파일만 옮깁니다. 공개 저장소의 README는 포트폴리오 목적을 밝히는 아래 공통 문구를 사용합니다([docs/SECURITY.md](docs/SECURITY.md#9-공개-저장소-관리) 참고).

- 프로젝트 자체에는 별도의 오픈소스 라이선스를 지정하지 않았습니다. GitHub 이용약관 및 적용 법률에 따른 권리 외에 소스 코드의 이용·수정·재배포에 대한 별도의 권한을 부여하지 않습니다.
- 외부 라이브러리 및 기타 제3자 구성 요소는 각 구성 요소의 라이선스를 따릅니다. 관련 정보는 [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt)를 참고해 주세요.
- 실행 파일 및 실제 업무 데이터는 공개하지 않습니다. 실행 파일(EXE/ZIP)은 **동일 법인 내부 업무용**이며 외부 배포는 사용자 승인 없이 하지 않습니다.
- 소스 공개 권한 및 업무상저작물의 권리 귀속은 내부 검토 사항으로 유지하며, 저작권 귀속이나 공개 승인이 확인되지 않은 내용을 임의로 확정하지 않습니다.
- 공유 키, 서버 주소·포트, 계정, 인증서 개인 키는 저장소와 배포 ZIP에 넣지 않습니다. 키 관리 기준은 [docs/SECURITY.md](docs/SECURITY.md#6-키와-배포-관리)를 따릅니다.
- 문서의 회사명, 지역명, 내부 접속 정보는 익명화합니다. 화면 캡처도 익명화 확인 후 추가합니다. 커밋·푸시 전 점검과 훅 활성화는 [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md#라이선스-고지와-공개-전-점검)에 있습니다.

## 기술 스택

| 구분 | 기술 |
|---|---|
| 언어/UI | Python 3.14, Tkinter/ttk |
| 통신 | 명시적 FTPS, ftplib.FTP_TLS, ssl |
| 보호 | 인증서 검증, HMAC-SHA-256, SHA-256, DPAPI |
| 저장 | SQLite, 로컬 로그 |
| 배포 | PyInstaller, Windows 64비트 EXE |
| 테스트 | unittest, 더미 폴더, 모의 FTPS |

## 실행 방법

- 사용자: 승인된 동일 버전의 배포 ZIP을 각 PC에 풀고 `FileTransfer.exe` 실행. Python 설치 불필요. 내부 연결 정보는 별도 전달받습니다.
- 개발: `FileTransfer.bat` 실행. 로컬 시험은 `FileTransfer.bat --local "C:\\Test\\OfficeA" "C:\\Test\\OfficeB"`처럼 실제 생성한 더미 폴더를 지정합니다.
- 자동 테스트: `python -m unittest discover -s tests`
- 빌드: `python tools/build_windows.py` (개발 가이드의 준비 절차 참조).

## 업무 적용 및 검증 상태

제한적 실제 업무 사용에서 상대 PC를 원격으로 조작하며 파일을 확인·다운로드하는 절차를 줄일 수 있음을 사용자 경험으로 확인했습니다. 정량적인 시간 절감률, 순수 전송 성능, NAS 부하 및 다중 사용자 안정성은 아직 측정하지 않았습니다. 기존 문서에는 로컬·모의 FTPS 검증 기록이 있으나 이번 문서 정비에서 재실행하지 않았습니다.

향후 개선 범위는 폴더 전체 조회와 선택적 갱신, 전송 대기열, 추가 성능 최적화입니다. 설치 확대 전 다중 사용자 및 공용 NAS 부하를 검증합니다. Windows 자동 실행은 부하 검증 이후 재검토합니다.

## 문서

| 문서 | 내용 |
|---|---|
| [PROJECT_PLAN](docs/PROJECT_PLAN.md) | 목적, 범위, 운영 원칙 |
| [REQUIREMENTS](docs/REQUIREMENTS.md) | 요구사항, 우선순위, 수용 기준, 미확정 사항 |
| [ARCHITECTURE](docs/ARCHITECTURE.md) | 시스템 및 전송 구조 |
| [SECURITY](docs/SECURITY.md) | 보호 정책과 잔여 위험 |
| [UI_SPEC](docs/ui/UI_SPEC.md) | 화면 및 동작 명세 |
| [TEST_GUIDE](docs/TEST_GUIDE.md) | 시험 절차와 검증 계획 |
| [DEVELOPMENT](docs/DEVELOPMENT.md) | 개발·빌드·배포 기준 |
| [USER_GUIDE](docs/USER_GUIDE.md) | 설치 및 사용 방법 |
| [CHANGELOG](docs/CHANGELOG.md) | 변경 이력 및 기록 규칙 |
| [AGENTS](AGENTS.md) | AI 개발 협업 규칙 |

## 공개 범위

문서의 회사명, 지역명, 내부 접속 정보는 익명화합니다. 저장소 전체 및 Git 이력의 민감 정보 점검은 공개 전에 별도로 수행해야 합니다. 화면 캡처도 익명화 확인 후 추가합니다.
