# TODO — 방향 결정 항목 및 후속 로드맵

1단계 안정화 패치(P0/P1 버그 수정, 재시도·복구, 입력 검증, 알림, 테스트/CI) 반영 후, 구현 방향을 먼저 확정해야 하는 항목과 실기기 검증·확장 계획을 정리합니다.

---

## 1. 방향 결정 필요 항목 (Decisions Needed)

### 1.1 라이브 감지·녹화 및 `ArchiveRyS` 역할 분담
- **질문**: 갤럭시 Z 폴드3 홈서버가 실시간 라이브 감지·녹화까지 전담할지, PC `ArchiveRyS`와 역할을 나눌지 결정 필요.
- **선택지**:
  - **A안 (역할 분담)**: PC `ArchiveRyS`가 실시간 라이브 녹화 담당 / Fold3는 저전력 VOD 아카이빙·수동 다운로드·상태 점검·원격 접근 전담.
    - 장점: 구조 단순, 장시간 녹화 중 발열·배터리·USB 끊김 리스크 최소화.
    - 단점: PC를 꺼 둔 시간대의 라이브는 놓침.
  - **B안 (Fold3 라이브 전담/보조)**: 채널의 `/streams` 탭을 저빈도로 확인하고 별도 비동기 서브프로세스 녹화 매니저로 녹화.
    - 장점: PC 미가동 시에도 저전력으로 상시 감지·녹화 가능.
    - 주의: 기존 단일 `asyncio.Lock` 큐에 넣으면 VOD 스캔·다운로드·업데이트가 전부 막히므로 분리 필수.
- **B안 채택 시 추가 결정**:
  - `/streams` 폴링 주기 (예: 5~15분)
  - 동시 녹화 수 상한 (권장: 1~2개, RAM·I/O·발열 제한)
  - `--live-from-start` 사용 여부 (초반 누락 방지 vs 대역폭·실패율)
  - 장시간 녹화 종료/재시작 시 정상 `SIGINT`로 MKV 트레일러 기록 및 복구 정책

### 1.2 보관 파일명·폴더 규칙
- **질문**: 현재 `{video_id[:2]}/{video_id}.mkv` 구조를 유지할지, 사람이 탐색하기 쉬운 파일명 규칙으로 전환할지 결정 필요.
- **선택지**:
  - **A안 (현행 유지)**: `ARCHIVE_DIR/{id[:2]}/{id}.mkv`
    - 장점: 파일명 충돌·인코딩·exFAT 특수문자 이슈 없음, 중복 확인 단순.
    - 단점: SMB/SFTP/Direct Play로 직접 찾아보기 어려움.
  - **B안 (가독성 규칙 전환)**: `ARCHIVE_DIR/{채널명}/[YYYYMMDD] {제목} [{id}].mkv`
    - 장점: 탐색·재생 편의성 높음.
    - 주의: `windowsfilenames=True` 및 exFAT 금지 문자 치환, 제목 변경 시 중복 판별은 SQLite `video_id` 기준으로 유지, 기존 보관 파일 마이그레이션 여부 결정 필요.

### 1.3 네이버 메일 → Gmail 자동 전달 방향
- **질문**: 실행 환경 및 전달 방식을 확정 필요.
- **실행 환경 선택지**:
  - **A안 (권장 — Homedroid/Alpine 통합)**: 이미 상시 구동 중인 Homedroid 내부 경량 서비스/모듈로 실행, 오류 알림을 Discord 알림 채널로 통합.
    - 장점: 절전 예외·부팅 자동화·메모리 관리 단일화.
  - **B안 (별도 Termux 분리)**: 남는 폰에서 Termux + `termux-wake-lock` + `Termux:Boot`로 독립 운영.
    - 장점: 홈서버 장애와 메일 전달 장애 분리.
    - 단점: 관리 포인트 이중화.
- **전달 방식 선택지**:
  - **A안 (권장 — Gmail IMAP `APPEND`)**: 앱 비밀번호로 Gmail `NAVER` 라벨/메일함에 직접 적재 (원본 헤더·첨부·수신 시각 보존, 스팸 분류 위험 낮음).
  - **B안 (Gmail API `messages.import`)**: OAuth 설정 필요하나 가장 정식/안정적.
  - **C안 (Gmail SMTP 재발송)**: 구현 단순하나 원 발신자/답장 주소가 깨지거나 스팸 분류될 수 있음.
- **추가 결정**: `[NAVER]` 제목 태그 여부, 발신자/키워드 필터링 조건, Discord 오류 알림 연동 여부.

### 1.4 지인 공유 방식 (Tailscale + 읽기 전용)
- **질문**: 공개 서버 개방 없이 Tailscale 공유 + ACL 기반으로 `ARCHIVE_DIR`만 읽기 전용 노출할 때 사용할 프로토콜 선택.
- **선택지**:
  - **A안 (Caddy `file_server`)**: 경량 웹 브라우저 재생/다운로드 편리, TLS/인증 단순.
  - **B안 (SFTP chroot read-only)**: 설정 단순·보안성 우수, 클라이언트 앱(플레이어/파일 관리자) 필요.
  - **C안 (Samba read-only)**: PC/모바일 탐색기 직결 및 Direct Play 편리, 설정·포트 주의.
- **공통 필수 원칙**: Tailscale 인터페이스 IP(`100.x.y.z`)에만 바인딩, `WORK_DIR`(.part)·SQLite DB·쿠키·SSH 차단, Tailscale ACL JSON으로 대상 포트만 허용.

### 1.5 `yt-dlp` 업데이트 관리 방식 확정
- **질문**: 실기기에서 `.venv` 내 `pip` 관리(기본) vs Alpine `apk` 패키지 관리 중 무엇을 표준으로 둘지 확정 필요.
- **비고**: 현재 코드 기본값은 `[sys.executable, "-m", "pip", "install", "-U", "yt-dlp"]`이며, `YTDLP_UPDATE_CMD` 환경변수로 오버라이드 가능.
- **확인 포인트**: Homedroid `--system-site-packages` venv에서 `pip install -U yt-dlp`가 깔끔하게 동작하는지, 아니면 `apk upgrade yt-dlp` + 별도 바이너리 관리가 나은지 실기기 테스트 후 확정.

### 1.6 예외 에러 로그 클라우드 경량 LLM 요약 도입 여부
- **질문**: 현재 규칙 기반(쿠키 인증 오류/저장소 오류/영구 실패 분류) 알림으로 충분한지, 장문 미분류 에러 시에만 클라우드 경량 API 요약을 제한적으로 붙일지 결정 필요.
- **원칙**: 로컬 경량 LLM은 상시 RAM·발열 부담으로 미사용. 도입하더라도 예외 에러 시에만 호출하고 민감 정보(토큰/쿠키/개인 경로) 마스킹 필수.

---

## 2. 2단계 — Fold3 Homedroid 실기기 검증 체크리스트

- [ ] Alpine 패키지 설치: `apk add python3 py3-pip py3-virtualenv py3-setuptools ffmpeg yt-dlp py3-psutil`
- [ ] venv 생성(`python3 -m venv --system-site-packages .venv`) 및 `pip install -e .` 동작 확인
- [ ] `DATABASE_PATH`가 폰 내부 Linux 경로(`~/.local/share/home-archive/archive.sqlite3`)로 생성되는지 확인
- [ ] 유전원 USB 3.0 허브 연결 후 SN770M(`WORK_DIR`), 4TB HDD(`ARCHIVE_DIR`) exFAT 마운트 확인
- [ ] 각 드라이브에 센티넬 파일(`.mount_ok`) 생성 후 `REQUIRE_MOUNT_CHECK=true` / `*_MOUNT_SENTINEL=.mount_ok` 동작 확인 (언마운트 상태에서 안전 중단 및 알림 발생 검증)
- [ ] 삼성 배터리 보호(최대 80% 충전 제한), 고속 충전 끄기, Homedroid 절전 예외, 프로세스 자동 재시작(supervisor/루프 스크립트) 구성
- [ ] 실제 공개 영상 1건 + 인증 필요 영상 1건 종단 테스트 (다운로드 → MKV remux → SN770M→4TB 크로스-디바이스 원자적 이동)
- [ ] `DISCORD_GUILD_ID`, `DISCORD_ALERT_CHANNEL_ID` 설정 후 슬래시 명령(`/status`, `/download`, `/keywords`, `/keyword_add`, `/keyword_remove`, `/retry_failed`, `/rescan_skipped`, `/cookie_status`) 및 능동 알림 수신 검증
- [ ] 첫 번째 4TB HDD Google AI Pro(5TB) 비공개 백업 절차 수립(원본 포맷 금지) 및 10TB 외장 HDD 주기적 증분 백업 스크립트 작성

---

## 3. 3단계 — 백로그 / 확장 기능

- [ ] (1.1 B안 결정 시) `/streams` 저빈도 감지 + 비동기 서브프로세스 라이브 녹화 매니저
- [ ] (1.3 결정 시) 네이버 메일 → Gmail 자동 전달 모듈 및 UID 중복 방지 DB
- [ ] (1.4 결정 시) Tailscale ACL JSON 템플릿 및 읽기 전용 파일 공유 설정 예시
- [ ] (필요 시) Discord 채널 목록 조회/추가/삭제 명령 및 DB 주기적 외장 드라이브 `.backup` 사본 저장
- [ ] (1.6 결정 시) 미분류 장문 에러 로그 제한적 클라우드 요약(민감 정보 마스킹 포함)
