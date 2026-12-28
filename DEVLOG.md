# 개발일지 (DEVLOG)

## 2026-12-28 — X(트위터) 스페이스 2단계 아카이빙 기능 구현

### 1. 구현 요약
- `home_archive/x_space.py` (`XSpaceManager`): `live.py`는 변경하지 않고 독립 모듈로 구현 (`ENABLE_X_SPACES=false` 기본 비활성, `ENABLE_LIVE_RECORDING`과 독립).
  - **감시 루프**: `X_SPACE_URLS` 및 `X_SPACE_ACCOUNTS`(Netscape `cookies.txt`의 `auth_token`/`ct0` 기반 비공식 GraphQL `UserByScreenName`/`AudioSpaceByAuthorId` + `avatar_content` 폴백, 실패 시 경고 후 건너뜀)를 30~120초 랜덤 지터로 분산 폴링. HTTP 429·인증 오류 감지 시 10분 백오프 및 Discord 알림.
  - **1단계(실시간 녹화)**: `WORK_DIR/x_spaces/space_<ID>_live.m4a` (`--part` 임시 파일 사용으로 기존 `*.part` 필터와 호환). 네트워크 끊김 시 방송이 `live` 상태면 `partN.m4a` 세그먼트 재시도(`X_SPACE_LIVE_RETRIES=5`, 10초 대기) 후 `ffmpeg concat` 병합.
  - **2단계(리플레이 확인 및 교체)**: 방송 종료 감지 후 5분 간격×최대 5회 리플레이 확인. 리플레이가 유효하면(`ffprobe` 파싱, 오디오 스트림 존재, 길이>0, 크기>0 — 길이 비교 없이 리플레이 우선) `ARCHIVE_DIR/x_spaces/space_<ID>.m4a`로 원자적 이동 후 `_live` 삭제. 실패 시 `_live` 보존, 리플레이 미생성으로 최대 횟수 소진 시 `_live` 확정.
- `home_archive/config.py`, `.env.example`: `ENABLE_X_SPACES`, `X_SPACE_*`, `X_COOKIES_FILE`, `X_GRAPHQL_*` 설정 추가.
- `home_archive/database.py`: `x_spaces` 테이블 및 상태 전이/리플레이 스케줄링/대상 영속화 헬퍼 추가 (재시작 시 진행 중 리플레이 확인 및 `_live` 파일 복구).
- `home_archive/bot.py`, `home_archive/main.py`: `x_space_poll` 루프, `/status` 내 `X 스페이스:` 표시, `/xspace <list|add|remove|status>` 슬래시 명령, Discord 미설정 단독 실행 모드 연동.
- **테스트 & 문서**: `tests/test_x_space.py` 추가 및 `test_config.py`/`test_database.py`/`test_bot_logic.py` 보강(총 83개 테스트), `README.md` 내 수동 실테스트 절차 문서화.

---

## 2026-12-20 — 2단계 구현 및 갤럭시 Z 폴드3 실기기 메일 릴레이 검증 완료

### 1. 설계 확정 (`/grill-me`) 및 2단계 기능 구현
- 커밋 `79ef988` (`feat: 2단계 기능 구현(라이브·메일 릴레이·파일명 규칙·운영 제어)`)
  - **보관 규칙**: 실시간 라이브·리플레이 → `ARCHIVE_DIR/IRyShow/`, 일반 영상 → `ARCHIVE_DIR/VideoRyS/`, 파일명 `[채널명] {YYYY-MM-DD} {제목}.mp4` + 무재인코딩 ffmpeg 스트림 복사 MP4 remux(`.mkv` 폴백).
  - **라이브 녹화 매니저**: `ENABLE_LIVE_RECORDING=false` 기본 비활성, 본인 채널 `/streams` 감지 및 VOD 락과 분리된 비동기 서브프로세스 매니저(`home_archive/live.py`).
  - **다중 소스 메일 릴레이**: 네이버 메일 + 보조 Gmail → 메인 Gmail IMAP `APPEND` (`home_archive/mail_relay.py`, `mail_relay.example.json`), 첫 실행 기준선 UID 시딩, 동일 계정 순환 전달 차단.
  - **운영·제어 보강**: 첫 스캔 기준선 시딩(`seeded`), Discord 채널 동적 관리(`/channels`, `/channel_add`, `/channel_remove`), 원격 쿠키 갱신(`/cookie_update`, LF 정규화·`chmod 600`), SQLite `backup()` 주기 백업, 미분류 장문 에러 Gemini REST API 요약(민감 정보 마스킹).
  - **운영 래퍼**: Alpine `ash`/`sh`용 시그널 전달·지수 백오프 재시작 스크립트(`scripts/run-homedroid.sh`).

### 2. 실기기(갤럭시 Z 폴드3 · Homedroid Alpine) 설치 및 테스트
- **환경**: Homedroid 내장 Alpine Linux v3.25 (`aarch64`), Python 3.14.11, `ffmpeg` 9.1, `deno` 2.9.8, `yt-dlp` 2026.12.12, `psutil` 7.2.2, `discord.py` 2.7.1.
- `python3 -m venv --system-site-packages .venv` + `pip install -e .`로 C 확장 소스 빌드 없이 설치 성공.
- 실기기에서 `python -W default -m unittest discover -s tests -v` **51개 테스트 전체 통과 (3.523s)**.

### 3. 실기기 트러블슈팅 및 개선 커밋
- **이슈 1 — Discord 미설정 상태에서 메일 릴레이 단독 실행 불가**
  - 커밋 `461facc` (`feat: Discord 미설정 시 메일 릴레이 단독 실행 모드 지원`): `MAIL_RELAY_ENABLED=true`이면서 `DISCORD_TOKEN`/`DISCORD_ALLOWED_USER_IDS`가 비어 있으면 자동으로 메일 릴레이 단독 폴링 모드로 기동하도록 `home_archive/main.py` 개선.
- **이슈 2 — 네이버 IMAP 60초 세션 타임아웃 (`imaplib.IMAP4.abort: Imap timeout.`)**
  - 원인: 첫 실행 시딩(`naver` 5,000건, `sub_gmail` 5,734건) 이후 매 사이클마다 `UID SEARCH ALL` + 5,000건 개별 DB 조회에 **62초**가 걸려 네이버 IMAP의 60초 세션 타임아웃에 걸린 뒤 직후 `FETCH`에서 연결이 끊김.
  - 커밋 `1ca9003`: `(RFC822)` → `(BODY.PEEK[])` 전환, 소스별 `try/except` 오류 격리, 미처리 건수/샘플 UID 로그 추가.
  - 커밋 `61f53bb`: `database.py`에 `get_max_mail_uid()` 추가, 시딩 이후에는 `UID SEARCH UID <max_uid+1>:*` 증분 조회로 전환.
  - **개선 결과**: 검색 시간 **62초 → 0.66초**(약 94배 단축), 타임아웃 완전 해소.

### 4. 실기기 최종 검증 결과
- `naver` (5,000건 시딩) 및 `sub_gmail` (5,734건 시딩) 기준선 등록 확인 (과거 메일 폭주 0건).
- 신규 메일 수신 → 메인 Gmail 지정 라벨(`NAVER`, `SUB_GMAIL`) 실제 전달 및 확인 완료.

### 5. 적응형 라이브 감시 개선
- 커밋 `c2c25a8` (`feat: 적응형 라이브 감시 추가(평소 30분 / 예정 시각부터 30초 집중 확인)`)
  - `home_archive/live.py`: `UpcomingStream`, `tick()`, `poll_upcoming_streams()` 추가. 평소에는 본인 채널 `/streams`를 30분 주기(`LIVE_POLL_INTERVAL_MINUTES=30`)로 스캔하고, `is_upcoming` 감지 시 `release_timestamp`를 등록한 뒤 예정 시각부터 해당 `video_id`만 30초 주기(`LIVE_UPCOMING_POLL_SECONDS=30`)로 집중 확인.
  - 일정 연기 시 새 예정 시각으로 자동 갱신, 취소·종료 또는 `LIVE_UPCOMING_MAX_WAIT_MINUTES`(기본 120분) 초과 시 집중 감시 자동 정리.
  - `home_archive/config.py`, `home_archive/bot.py`, `.env.example`, `README.md`: `LIVE_UPCOMING_LEAD_SECONDS`, `LIVE_UPCOMING_MAX_WAIT_MINUTES` 추가 및 `live_poll` 루프를 `tick()` 기반으로 전환.
  - 테스트 검증: `python -W default -m unittest discover -s tests -v` **53개 전체 통과 (`OK`, 경고 0건)** (`test_live.py`에 30분→30초 전환 및 연기/만료 테스트 2건 추가).

---

## 2026-12-19 — 1단계 안정화 패치 및 테스트/CI 도입
- 커밋 `4721b5f` (`fix: 아카이브 안정성 보강, 재시도·알림 추가 및 테스트/CI 도입`)
  - SQLite 기본 경로를 내부 Linux 경로로 이동(WAL→DELETE 폴백, 연결 누수 제거, 무손실 스키마 마이그레이션).
  - 크로스-디바이스(`EXDEV`) 안전 원자적 파일 이동, `update_ytdlp()` `asyncio.Lock` 누락 수정 및 서브프로세스 CLI 전환.
  - 지수 백오프 재시도(`failed`→`permanent_failed`), 마운트/센티넬 가드, 작업·보관 여유 공간 임계치 분리, URL 호스트 파싱 검증, 능동 알림, 표준 `unittest` 스위트 및 GitHub Actions CI(`ruff` + `pytest`) 도입.
