# Fold3 Home Archive

Homedroid/Alpine용 저전력 아카이빙, 다중 소스 메일 릴레이(네이버/보조 Gmail → 메인 Gmail) 및 Discord 원격 상태 확인 봇입니다. 공개 포트를 열지 않고 Tailscale로 기기 간 접속을 구성하세요. 이 프로그램은 영상 공개 여부를 우회하지 않습니다. 사용 권한이 있는 콘텐츠만 보관하고, 인증 쿠키와 메일 앱 비밀번호는 제한된 접근 권한의 로컬 파일로 관리하세요.

## 기능

- **아카이빙 & 폴더/파일명 규칙**:
  - 실시간 라이브 및 리플레이(`is_live` / `was_live`) → `ARCHIVE_DIR/IRyShow/`
  - 일반 영상 → `ARCHIVE_DIR/VideoRyS/`
  - 파일명: `[채널명] {YYYY-MM-DD} {제목}.mp4` (exFAT 안전 문자 치환, 중복 판별은 SQLite `video_id` 기준)
  - 최고화질 우선 다운로드 후 **무재인코딩 ffmpeg 스트림 복사 `.mp4` remux** (MP4 remux 불가 코덱이면 `.mkv` 폴백)
- **초기 시딩 & 재시도**:
  - 채널 첫 스캔 시 기존 영상은 `seeded` 상태로 기록(`SEED_EXISTING_ON_FIRST_SCAN=true`)해 과거 영상 일괄 다운로드 폭주 방지
  - 메타데이터 조회 실패 시 영구 `skipped` 처리하지 않고 보류
  - 지수 백오프 자동 재시도(`MAX_RETRY_COUNT`, `RETRY_BASE_MINUTES`) 및 `permanent_failed` 분리
- **저장소 안전성 & 백업**:
  - 드라이브 간 이동(`EXDEV`) 안전 원자적 복사(`tmp` → `fsync` → 크기 검증 → `replace`)
  - 작업·보관 여유 공간 분리 감시(`WORK_MIN_FREE_GB`, `ARCHIVE_MIN_FREE_GB`), 마운트/센티넬 가드(`REQUIRE_MOUNT_CHECK`, `*_MOUNT_SENTINEL`), 고아 임시 파일 정리(`ORPHAN_MAX_AGE_HOURS`)
  - 주기적 SQLite `backup()` 사본 저장(`DB_BACKUP_DIR`, `DB_BACKUP_INTERVAL_HOURS`)
- **쿠키 & 에러 요약**:
  - 공개 영상은 쿠키 없이 우선 시도하고, 인증/연령/멤버십 오류일 때만 `COOKIES_FILE`로 조건부 재시도 및 만료 의심 능동 알림
  - `GEMINI_API_KEY` 설정 시 300자 이상 미분류 영구 실패 에러만 민감정보 마스킹 후 경량 API로 요약
- **라이브 감지·녹화 (기본 비활성)**:
  - `ENABLE_LIVE_RECORDING=true` 시 평소에는 본인 채널(`OWNER_CHANNELS`) `/streams`를 30분마다(`LIVE_POLL_INTERVAL_MINUTES=30`) 확인하고, 스트림 예정(`is_upcoming`)이 감지되면 예정 시각부터 30초마다(`LIVE_UPCOMING_POLL_SECONDS=30`) 해당 영상을 집중 확인해 시작 즉시 별도 비동기 서브프로세스 매니저로 녹화(`--live-from-start`, 최대 `LIVE_MAX_CONCURRENT`, 종료 시 `SIGINT` → `.mp4` remux → `IRyShow/`)
  - 예정 시각 앞당김(`LIVE_UPCOMING_LEAD_SECONDS=0`), 최대 대기(`LIVE_UPCOMING_MAX_WAIT_MINUTES=120`), 일정 연기 시 자동 재예약 및 취소/종료 시 집중 감시 자동 해제
- **다중 소스 메일 릴레이 (기본 비활성)**:
  - `MAIL_RELAY_ENABLED=true` 및 `MAIL_RELAY_CONFIG` JSON 설정으로 네이버 메일·보조 Gmail 등 여러 계정을 메인 Gmail의 지정 라벨(`NAVER`, `SUB_GMAIL` 등)로 IMAP `APPEND` 적재
  - 첫 실행 시 기준선 UID만 기록해 과거 메일 폭주 방지, 이후 `UID <max+1>:*` 증분 검색 및 `(BODY.PEEK[])` 사용으로 타임아웃·읽음 변경 방지, 동일 계정 순환 전달 차단
  - `DISCORD_TOKEN`/`DISCORD_ALLOWED_USER_IDS`가 비어 있어도 `MAIL_RELAY_ENABLED=true`면 **메일 릴레이 단독 실행 모드**로 자동 기동
- **Discord 제어 명령 (`DISCORD_ALLOWED_USER_IDS` 전용)**:
  - `/status`, `/download` (`force`), `/channels`, `/channel_add`, `/channel_remove`, `/keywords`, `/keyword_add`, `/keyword_remove`, `/retry_failed`, `/rescan_skipped`, `/cookie_status`, `/cookie_update`

## 설치 및 실행

Alpine/Homedroid에서 패키지 관리자를 우선 사용합니다. 저장소의 패키지 이름은 Alpine 버전마다 다를 수 있습니다.

```sh
apk update
apk add python3 py3-pip py3-virtualenv py3-setuptools ffmpeg yt-dlp py3-psutil
python3 -m venv --system-site-packages .venv
. .venv/bin/activate
pip install -e .
cp .env.example .env
```

상시 구동 시에는 자동 재시작/시그널 전달을 지원하는 래퍼 스크립트를 사용합니다.

```sh
chmod +x scripts/run-homedroid.sh
./scripts/run-homedroid.sh
```

메일 릴레이를 켜는 경우 `mail_relay.example.json`을 `mail_relay.json`으로 복사해 앱 비밀번호를 채우세요(`.gitignore`에 포함됨).

```sh
cp mail_relay.example.json mail_relay.json
chmod 600 mail_relay.json
```

Android에서 Homedroid 배터리 최적화를 제외하고, 충전 제한을 설정하며, 서버폰을 펼쳐 통풍되는 곳에 놓으세요. 외부 접속은 Tailscale로 제한합니다.

## 테스트

```sh
python -W default -m unittest discover -s tests -v
```

`pytest`와 `ruff`를 설치한 환경(`pip install -e ".[dev]"`)에서는 `ruff check .`와 `pytest -v`도 사용할 수 있습니다.

## 문서 및 후속 작업

확정된 설계 방향, 실기기 검증 체크리스트, 보류 항목(Tailscale 읽기 전용 지인 공유, 10TB 증분 백업 스크립트)은 [TODO.md](TODO.md)에, 진행 이력과 실기기 트러블슈팅 기록은 [DEVLOG.md](DEVLOG.md)에 정리되어 있습니다.
