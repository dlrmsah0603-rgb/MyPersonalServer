# TODO — 확정 설계 방향 및 후속 체크리스트

2026-12-20 인터뷰(/grill-me)를 통해 핵심 설계 방향이 확정되었고, `develop` 브랜치에서 2단계 구현을 진행합니다.

---

## 1. 확정된 설계 방향 (Decisions Finalized)

- [x] **1.1 라이브 감지·녹화 및 `ArchiveRyS` 역할 분담**: `ENABLE_LIVE_RECORDING=false` 기본 비활성 플래그 뒤로 1차 구현. 본인 채널(`OWNER_CHANNELS`) `/streams`를 평소 30분마다 감시하고, 예정 스트림(`is_upcoming`)이 뜨면 예정 시각부터 30초마다 집중 확인해 시작 즉시 별도 비동기 서브프로세스 녹화 매니저로 녹화(동시 녹화 최대 1~2개 `LIVE_MAX_CONCURRENT`, `--live-from-start`, 종료 시 `SIGINT` → `.mp4` remux → `IRyShow/`). (실제 구동은 보류)
- [x] **1.2 보관 파일명·폴더 및 포맷 규칙**:
  - 실시간 라이브/리플레이 → `ARCHIVE_DIR/IRyShow/`
  - 일반 영상 → `ARCHIVE_DIR/VideoRyS/`
  - 파일명: `[채널명] {YYYY-MM-DD} {제목}.mp4` (exFAT 안전 문자 치환, 중복 판별은 DB `video_id` 유지)
  - 최고화질 우선 + 무재인코딩 ffmpeg 스트림 복사 `.mp4` remux (불가 코덱이면 `.mkv` 폴백)
- [x] **1.3 다중 소스 메일 릴레이 (네이버 + 보조 Gmail → 메인 Gmail)**:
  - Homedroid/Alpine 내 경량 모듈(`home_archive/mail_relay.py`)로 통합, `MAIL_RELAY_ENABLED=false` 기본 비활성 (Discord 미설정 시 단독 실행 모드 자동 진입 지원)
  - JSON 설정(`mail_relay.json`, `.gitignore`)으로 네이버·보조 Gmail 등 N개 소스 지원
  - Gmail IMAP `APPEND`로 원본 헤더·첨부·수신 시각 보존 및 소스별 라벨(`NAVER`, `SUB_GMAIL` 등) 적재
  - 첫 실행 시 기준선 UID만 기록, 이후 `UID <max+1>:*` 증분 조회로 고속 폴링, 동일 계정 순환 전달 방지, Discord 오류 알림 연동
- [x] **1.4 Tailscale 읽기 전용 지인 공유**: 후속 단계로 보류 (현재는 아카이버·메일 릴레이 완성에 집중)
- [x] **1.5 `yt-dlp` 업데이트 관리**: 기본 `<python> -m pip install -U yt-dlp` + `YTDLP_UPDATE_CMD` 오버라이드 유지 (실기기 검증 후 최종 확정)
- [x] **1.6 운영·제어 기능 5종 포함**:
  - 초기 채널 첫 스캔 기준선 시딩(`SEED_EXISTING_ON_FIRST_SCAN=true`, `seeded` 상태 분리)
  - Discord 채널 동적 관리(`/channels`, `/channel_add`, `/channel_remove`) 및 SQLite 영속화
  - SQLite `backup()` 주기적 외장 드라이브 자동 사본 백업(`DB_BACKUP_DIR`, `DB_BACKUP_INTERVAL_HOURS`)
  - Discord `/cookie_update` 첨부 파일 원격 갱신(Netscape 검증, `chmod 600`, 경로/내용 미노출)
  - `GEMINI_API_KEY` 설정 시 300자 이상 미분류 영구 실패 에러만 민감정보 마스킹 후 경량 REST API 요약
- [x] **1.7 브랜치·배포 전략**: `develop` 브랜치에서 코드 구현·테스트 + `scripts/run-homedroid.sh` 작성 완료 후 실기기 검증 뒤 `master` 머지
- [x] **1.8 X(트위터) 스페이스 2단계 아카이빙**: `ENABLE_X_SPACES=false` 기본 비활성(`ENABLE_LIVE_RECORDING` 독립), `home_archive/x_space.py`(`XSpaceManager`) 분리(`live.py` 미수정). `X_SPACE_URLS` + `X_SPACE_ACCOUNTS`(비공식 GraphQL/`avatar_content` 폴백)를 30~120초 지터 분산 폴링하고 429/인증 오류 시 10분 백오프. 1단계 실시간 녹화(`space_<ID>_live.m4a`, 세그먼트 재시도+`ffmpeg concat`) → 2단계 리플레이 확인(5분×5회, `ffprobe` 무결성 통과 시 리플레이 우선 교체 후 `_live` 삭제, 미생성/실패 시 `_live` 보존·확정) → `ARCHIVE_DIR/x_spaces/space_<ID>.m4a`. SQLite `x_spaces` 테이블, Discord `/status` 연동 및 `/xspace` 명령 추가.

---

## 2. 2단계 — Fold3 Homedroid 실기기 검증 체크리스트

- [x] Alpine 패키지 설치: `apk add git python3 py3-pip py3-virtualenv py3-setuptools ffmpeg yt-dlp py3-psutil` (Alpine v3.25 / Python 3.14.11)
- [x] venv 생성(`python3 -m venv --system-site-packages .venv`), `pip install -e .` 및 실기기 단위 테스트 통과 확인 (최신 83건 통과 — PC 검증 완료, 폴드3 `git pull` 후 재실행 가능)
- [x] `DATABASE_PATH`가 폰 내부 Linux 경로(`~/.local/share/home-archive/archive.sqlite3`)로 생성되는지 확인
- [x] `mail_relay.json` 작성 후 네이버 메일(5,000건)·보조 Gmail(5,734건) 첫 실행 기준선 시딩 및 신규 메일 실제 전달 검증 완료 (증분 UID 검색 적용, 타임아웃 해소)
- [ ] `scripts/run-homedroid.sh` 백그라운드 상시 구동(`nohup`) 및 강제 종료 시 자동 재시작/시그널 전달 확인
- [ ] 삼성 배터리 보호(최대 80% 충전 제한), 고속 충전 끄기, Homedroid 절전 예외 최종 확인
- [ ] Discord 봇 설정(`DISCORD_TOKEN`, `DISCORD_ALLOWED_USER_IDS`, `DISCORD_GUILD_ID`, `DISCORD_ALERT_CHANNEL_ID`) 후 슬래시 명령 및 능동 알림 수신 검증
- [ ] 유전원 USB 3.0 허브 연결 후 SN770M(`WORK_DIR`), 4TB HDD(`ARCHIVE_DIR`) exFAT 마운트 및 `.mount_ok` 센티넬 가드 검증
- [ ] 실제 공개 영상 1건 + 라이브 리플레이 1건 + 인증 필요 영상 1건 종단 테스트 (`IRyShow`/`VideoRyS`, `[채널명] {YYYY-MM-DD} {제목}.mp4`, `.mp4` remux/`.mkv` 폴백, EXDEV 원자적 이동)
- [ ] `DB_BACKUP_DIR` 주기적 SQLite 백업 사본 정상 생성 및 복원 가능성 확인
- [ ] `ENABLE_LIVE_RECORDING=true` 전환 시 비공개 테스트 라이브 1건으로 적응형 감지(평소 30분 / 예정 시각 30초)/시작/종료(`SIGINT`)/`.mp4` remux/`IRyShow/` 이동 검증
- [ ] `ENABLE_X_SPACES=true` 전환 후 실제 X 스페이스 1건(URL 감시·1단계 라이브 녹화·2단계 리플레이 확인 및 교체/`_live` 정리·`/xspace` 제어) 수동 종단 테스트
- [ ] `develop` CI(Python 3.11/3.12, `ruff`, `pytest`) 통과 확인 후 `master` 머지

---

## 3. 3단계 — 후속 보류 항목 (Backlog)

- [ ] Tailscale 기반 읽기 전용 지인 공유 구성 및 ACL JSON 템플릿 (`ARCHIVE_DIR` 전용 노출, `WORK_DIR`/DB/쿠키/SSH 차단)
- [ ] 첫 번째 4TB HDD Google AI Pro(5TB) 비공개 백업 절차 수립(원본 포맷 금지)
- [ ] 10TB 외장 HDD 주기적 증분 백업 스크립트 작성(`robocopy`/`rsync`)
- [ ] 실기기 검증 후 `YTDLP_UPDATE_CMD` 최종 방식 확정 (`pip` vs `apk`)
