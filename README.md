# Fold3 Home Archive

[![CI](https://github.com/dlrmsah0603-rgb/MyPersonalServer/actions/workflows/ci.yml/badge.svg)](https://github.com/dlrmsah0603-rgb/MyPersonalServer/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/Platform-Homedroid%20%2F%20Alpine%20Linux-0D597F?logo=alpinelinux&logoColor=white)
![Tests](https://img.shields.io/badge/Tests-86%20passing-brightgreen)

**안드로이드 공기계(갤럭시 Z 폴드3 기준) + Homedroid(Alpine Linux)**에서 24시간 저전력으로 구동하는 개인 홈서버입니다.  
YouTube VOD·라이브 아카이빙, X(트위터) 스페이스 2단계 아카이빙, 다중 소스 메일 릴레이(네이버·보조 Gmail → 메인 Gmail), Discord 원격 상태 점검·제어를 하나의 경량 Python 서비스로 제공합니다.

> [!IMPORTANT]
> **보안 및 운영 원칙**
> - 인터넷 공개 포트를 열지 않고 **Tailscale**로만 외부 접속을 구성하세요.
> - 이 프로그램은 영상 공개 여부를 우회하지 않습니다. 사용 권한이 있는 콘텐츠만 보관하세요.
> - `.env`, `cookies.txt`, `mail_relay.json`, SQLite DB는 `.gitignore`에 포함되어 있으며 로컬 제한 권한(`chmod 600`)으로만 관리하세요.

---

## 아키텍처 한눈에 보기

```mermaid
flowchart LR
    YT["YouTube<br/>/videos · /streams"] --> ARCH["Archiver & LiveManager<br/>yt-dlp + ffmpeg remux"]
    XS["X (Twitter) Spaces<br/>URL · 계정 GraphQL"] --> XSM["XSpaceManager<br/>1단계 녹화 → 2단계 리플레이 교체"]
    ARCH --> WORK["SN770M (exFAT)<br/>WORK_DIR 임시 캐시"]
    XSM --> WORK
    WORK -->|"EXDEV 안전 원자적 이동"| HDD["4TB HDD (exFAT)<br/>IRyShow/ · VideoRyS/ · x_spaces/"]

    MAIL["Naver / Sub Gmail<br/>IMAP (BODY.PEEK)"] --> RELAY["MailRelay<br/>증분 UID 폴링"]
    RELAY -->|"IMAP APPEND"| GMAIL["Main Gmail<br/>NAVER · SUB_GMAIL"]

    DB[("SQLite DB<br/>폰 내부 Linux 저장소")] <--> ARCH
    DB <--> XSM
    DB <--> RELAY
    DB -.->|"주기적 backup()"| WORK

    DC["Discord Bot<br/>슬래시 명령 · 능동 알림"] <--> ARCH
    DC <--> XSM
    DC <--> RELAY
```

---

## 주요 기능

| 영역 | 핵심 내용 |
| --- | --- |
| **VOD 아카이빙** | 본인 채널(`OWNER_CHANNELS`) 전체 수집, 타 채널은 제목·설명·태그 키워드 정규화 매칭 수집. 첫 스캔 기준선 시딩(`seeded`)으로 과거 영상 일괄 다운로드 폭주 방지 |
| **적응형 라이브 감시** | `ENABLE_LIVE_RECORDING=false` 기본 비활성. 활성화 시 평소 **30분**마다 `/streams`를 감시하고, 예정 스트림(`is_upcoming`)이 뜨면 **예정 시각부터 30초마다** 해당 영상만 집중 확인 후 시작 즉시 별도 서브프로세스로 녹화(`--live-from-start`, 연기·취소 자동 대응) |
| **X 스페이스 2단계 아카이빙** | `ENABLE_X_SPACES=false` 기본 비활성(`ENABLE_LIVE_RECORDING` 독립). 스페이스 URL(`X_SPACE_URLS`) + 계정(`X_SPACE_ACCOUNTS`, 쿠키 기반 비공식 GraphQL/`avatar_content` 폴백)을 **30~120초 랜덤 지터**로 분산 감시. 1단계 실시간 녹화(`space_<ID>_live.m4a`, 끊김 시 세그먼트 재시도·`ffmpeg concat`) 후 2단계에서 **5분×최대 5회** 리플레이 확인·무결성 검증(`ffprobe`) 통과 시 `space_<ID>.m4a`로 교체, 실패·미생성 시 `_live` 보존/확정 |
| **저발열 무재인코딩 Remux** | 최고화질 우선 다운로드 후 `ffmpeg -c copy` 스트림 복사로 `.mp4` remux (불가 코덱이면 `.mkv` 폴백). 실시간 트랜스코딩 없음 |
| **저장소 안전성 & 복구** | 드라이브 간 이동(`EXDEV`) 원자적 복사(`tmp` → `fsync` → 크기 검증 → `replace`), 마운트/센티넬 가드(`.mount_ok`), 작업·보관 여유 공간 임계치 분리(`30GB` / `400GB`), 지수 백오프 재시도, 고아 임시 파일 정리, SQLite 주기적 `backup()` |
| **다중 소스 메일 릴레이** | 네이버 메일·보조 Gmail 등 N개 계정을 메인 Gmail 지정 라벨(`NAVER`, `SUB_GMAIL` 등)로 IMAP `APPEND` 적재. 첫 실행 기준선 UID 시딩, 이후 `UID <max+1>:*` 증분 검색, 동일 계정 순환 전달 차단. **Discord 미설정 시 단독 실행 모드 자동 진입** |
| **쿠키 & 에러 요약** | 공개 영상은 쿠키 없이 시도하고 인증 오류 시에만 `COOKIES_FILE` 조건부 재시도. X 스페이스는 `X_COOKIES_FILE`(미지정 시 `COOKIES_FILE`) 사용. `GEMINI_API_KEY` 설정 시 300자 이상 미분류 영구 실패만 민감정보 마스킹 후 경량 REST API 요약 |
| **Discord 원격 제어** | `DISCORD_ALLOWED_USER_IDS` 허용 사용자 전용 슬래시 명령 15종 + 저장소·쿠키·영구 실패·스페이스·업데이트 능동 알림 + `psutil` 기반 RAM/CPU/배터리 표시 |

---

## 보관 폴더 및 파일명 규칙

중복 판별은 SQLite `video_id`/`space_id` 기준으로 유지하고, 실제 보관 파일은 Direct Play·탐색 편의성을 위해 아래 구조로 저장합니다. (exFAT 금지 문자 자동 치환, 동명 파일 충돌 시 `(2)` 접미사 부여)

```text
ARCHIVE_DIR/
├── IRyShow/                                   # 기본 폴더명 — 실시간 라이브 · 라이브 리플레이 (is_live / was_live)
│   └── [채널명] 2026-12-20 방송 제목.mp4
├── VideoRyS/                                  # 기본 폴더명 — 일반 업로드 영상
│   └── [채널명] 2026-12-20 영상 제목.mp4
└── x_spaces/                                  # X(트위터) 스페이스 2단계 확정 파일
    └── space_<ID>.m4a
```

---

## 빠른 시작 (Homedroid / Alpine Linux)

### 1. 패키지 설치 및 가상환경 구성

C 확장 패키지(`psutil`) 소스 빌드를 피하기 위해 `apk` 패키지를 우선 설치하고 `--system-site-packages`로 venv를 생성합니다.

```sh
apk update
apk add git python3 py3-pip py3-virtualenv py3-setuptools ffmpeg yt-dlp py3-psutil

git clone https://github.com/dlrmsah0603-rgb/MyPersonalServer.git
cd MyPersonalServer

python3 -m venv --system-site-packages .venv
. .venv/bin/activate
pip install -e .
```

### 2. 환경 설정 (`.env` 및 메일 릴레이)

```sh
cp .env.example .env
vi .env
```

- **외장 드라이브 마운트 가드** (언마운트 시 폰 내부 저장소 폭주 방지):
  ```sh
  touch /mnt/sn770m/.mount_ok
  touch /mnt/archive/.mount_ok
  ```
- **다중 소스 메일 릴레이** 사용 시 (`MAIL_RELAY_ENABLED=true`):
  ```sh
  cp mail_relay.example.json mail_relay.json
  chmod 600 mail_relay.json
  vi mail_relay.json
  ```
  > 네이버·Gmail 모두 **2단계 인증 + 앱 비밀번호**와 IMAP 사용 설정이 필요합니다.  
  > `DISCORD_TOKEN` / `DISCORD_ALLOWED_USER_IDS`를 비워 둔 채 `MAIL_RELAY_ENABLED=true` 또는 `ENABLE_X_SPACES=true`만 켜면 **단독 실행 모드**로 바로 동작합니다.

### 3. 상시 실행 (자동 재시작 래퍼)

```sh
chmod +x scripts/run-homedroid.sh

# 포그라운드 실행 (초기 테스트)
./scripts/run-homedroid.sh

# 백그라운드 상시 실행
nohup ./scripts/run-homedroid.sh > ~/home-archive.log 2>&1 &
tail -f ~/home-archive.log
```

> [!TIP]
> **권장 안드로이드 기기 설정 (갤럭시 Z 폴드3 기준)**: 배터리 보호(**최대 80% 충전 제한**), 고속 충전 끄기, 통풍이 잘 되는 곳에 거치(폴더블 기기는 펼치거나 세워 방열 확보), 안드로이드 배터리 최적화에서 **Homedroid 앱 제외(제한 없음)**.

### 4. X 스페이스 수동 실테스트 절차

자동 테스트는 `yt-dlp`/`ffmpeg`/`ffprobe`/X API를 모킹해 실행하므로, 실제 X 스페이스 동작은 아래 순서로 실기기에서 검증하세요.

1. **X 쿠키 준비 (Netscape 형식)**:
   - 브라우저 확장 등으로 `x.com` 로그인 쿠키(`auth_token`, `ct0` 포함)를 `cookies.txt`로 내보내 홈서버에 저장하고 권한을 제한합니다.
   ```sh
   chmod 600 ~/.local/share/home-archive/x_cookies.txt
   ```
2. **`.env` 설정**:
   ```sh
   ENABLE_X_SPACES=true
   X_COOKIES_FILE=~/.local/share/home-archive/x_cookies.txt
   X_SPACE_URLS=https://x.com/i/spaces/<TEST_SPACE_ID>
   # 계정 감시 테스트 시 (비공식 GraphQL — 실패 시 경고 후 스킵)
   X_SPACE_ACCOUNTS=<target_handle>
   X_SPACE_POLL_MIN_SECONDS=30
   X_SPACE_POLL_MAX_SECONDS=120
   X_SPACE_LIVE_RETRIES=5
   X_SPACE_REPLAY_CHECK_MINUTES=5
   X_SPACE_REPLAY_CHECK_MAX=5
   ```
3. **실행 및 로그 확인**:
   ```sh
   ./scripts/run-homedroid.sh 2>&1 | tee ~/x-space-test.log
   ```
   로그에서 아래 한글 상태 전환을 확인합니다.
   - `[XSpace][대기 중]` — 폴링 대기, 계정 조회 스킵 또는 백오프 진입
   - `[XSpace][라이브 녹화 중]` — `WORK_DIR/x_spaces/space_<ID>_live.part*.m4a` 녹화 및 재시도
   - `[XSpace][리플레이 확인 중]` — 방송 종료 후 5분×최대 5회 리플레이 재확인
   - `[XSpace][교체 완료]` / `[XSpace][교체 완료(라이브 확정)]` — 최종 교체·확정 완료
   - `[XSpace][실패]` — 녹화본·리플레이 모두 없을 때 실패 처리
4. **결과 검증**:
   - `ls -lh "$ARCHIVE_DIR/x_spaces/space_<TEST_SPACE_ID>.m4a"`
   - `ffprobe -v error -show_entries format=duration:stream=codec_name,codec_type -of json "$ARCHIVE_DIR/x_spaces/space_<TEST_SPACE_ID>.m4a"`
   - 리플레이 교체 성공 시 `WORK_DIR/x_spaces/space_<TEST_SPACE_ID>_live.m4a`가 삭제되었는지 확인합니다.
   - Discord 사용 시 `/status` 및 `/xspace status`로 상태/개수가 일치하는지 확인합니다.

---

## Discord 슬래시 명령어

모든 명령은 `DISCORD_ALLOWED_USER_IDS`에 등록된 사용자만 실행할 수 있으며, 응답은 본인에게만 보이는 `ephemeral` 메시지로 전송됩니다.

| 명령어 | 설명 |
| --- | --- |
| `/status` | 임시·보관 디스크 여유, 작업 상태별 건수, 라이브·메일 릴레이·X 스페이스 상태, DB 백업, RAM/CPU/배터리, 쿠키·`yt-dlp` 상태 조회 |
| `/xspace <action> [target]` | X 스페이스 감시 대상 관리·상태 조회·1회 다운로드·취소 (`list`, `add`, `remove`, `status`, `download`, `cancel`) |
| `/download <url> [force]` | YouTube URL 수동 대기열 추가 및 즉시 처리 예약 (`force: true` 시 완료 영상 재다운로드) |
| `/queue` | 현재 다운로드·라이브 녹화 중이거나 대기·예정 중인 영상 목록 조회 |
| `/cancel <target>` | YouTube URL, 11자리 영상 ID 또는 `all`로 다운로드·대기·라이브 녹화·예정 감시 취소 |
| `/channels` | 모니터링 중인 채널 목록 조회 (`[본인]` / `[타채널]` 구분) |
| `/channel_add <url> [is_owner] [seed_existing]` | 채널 동적 추가 및 SQLite 영속화 (기본 `seed_existing: true`) |
| `/channel_remove <url>` | 채널 삭제 |
| `/keywords` | 타 채널 필터 키워드 조회 |
| `/keyword_add <keyword>` | 필터 키워드 추가 (정규화 중복 제거, 쉼표·빈 값 차단) |
| `/keyword_remove <keyword>` | 필터 키워드 삭제 |
| `/retry_failed` | `failed` / `permanent_failed` 항목 일괄 대기열 복귀 |
| `/rescan_skipped` | 최근 `skipped` 영상을 현재 키워드로 재평가 |
| `/cookie_status` | 쿠키 파일 수정 시각·경과일 확인 (파일 경로 미노출) |
| `/cookie_update <file>` | Netscape `cookies.txt` 첨부 업로드로 원격 갱신 (LF 정규화, `chmod 600` 원자적 교체) |

---

## 주요 환경변수

<details>
<summary>전체 환경변수 목록 펼치기 (.env.example 기준)</summary>

| 변수 | 기본값 | 설명 |
| --- | --- | --- |
| `DISCORD_TOKEN` / `DISCORD_ALLOWED_USER_IDS` | — | Discord 봇 토큰 및 허용 사용자 숫자 ID(쉼표 구분) |
| `DISCORD_GUILD_ID` / `DISCORD_ALERT_CHANNEL_ID` | — | 슬래시 명령 즉시 동기화 서버 ID / 능동 알림 채널 ID |
| `YOUTUBE_CHANNELS` / `OWNER_CHANNELS` / `TARGET_KEYWORDS` | — | 초기 채널·본인 채널·타 채널 키워드 (쉼표 구분) |
| `WORK_DIR` / `ARCHIVE_DIR` | `./data/work`, `./data/archive` | 임시 작업(SN770M) 및 최종 보관(4TB HDD) 경로 |
| `DATABASE_PATH` | `~/.local/share/home-archive/archive.sqlite3` | SQLite 경로 (**exFAT이 아닌 폰 내부 Linux 경로 권장**) |
| `DB_BACKUP_DIR` / `DB_BACKUP_INTERVAL_HOURS` | 없음 / `24` | SQLite 주기적 `backup()` 사본 저장 경로 및 주기 |
| `REQUIRE_MOUNT_CHECK` / `*_MOUNT_SENTINEL` | `false` / 없음 | 외장 스토리지 마운트 및 센티넬 파일(`.mount_ok`) 검증 |
| `WORK_MIN_FREE_GB` / `ARCHIVE_MIN_FREE_GB` | `30` / `400` | 작업·보관 디스크 최소 여유 공간 (4TB SMR 85~90% 상한 대응) |
| `POLL_INTERVAL_MINUTES` / `SCAN_PLAYLIST_LIMIT` | `30` / `25` | VOD 스캔 주기 및 채널당 최근 조회 상한 |
| `SEED_EXISTING_ON_FIRST_SCAN` | `true` | 신규 채널 첫 스캔 시 기존 영상을 `seeded`로 기록 |
| `MAX_RETRY_COUNT` / `RETRY_BASE_MINUTES` | `3` / `30` | 지수 백오프 자동 재시도 횟수 및 기본 간격 |
| `ORPHAN_MAX_AGE_HOURS` | `72` | 미사용 고아 `.part`/`.ytdl`/`.tmp` 자동 정리 기준 시간 |
| `ENABLE_LIVE_RECORDING` / `LIVE_MAX_CONCURRENT` | `false` / `2` | 라이브 감시·녹화 활성화 여부 및 동시 녹화 상한 |
| `LIVE_POLL_INTERVAL_MINUTES` / `LIVE_UPCOMING_POLL_SECONDS` | `30` / `30` | 평소 `/streams` 스캔 주기(분) / 예정 시각 이후 집중 감시 주기(초) |
| `LIVE_UPCOMING_LEAD_SECONDS` / `LIVE_UPCOMING_MAX_WAIT_MINUTES` | `0` / `120` | 예정 시각 앞당김(초) / 대기방 최대 추적 시간(분) |
| `ENABLE_X_SPACES` / `X_SPACE_MAX_CONCURRENT` | `false` / `2` | X 스페이스 2단계 아카이빙 활성화 여부 및 동시 녹화 상한 |
| `X_SPACE_URLS` / `X_SPACE_ACCOUNTS` | 없음 | 감시할 스페이스 URL 및 X 계정 핸들(쉼표 구분, `@` 생략 가능) |
| `X_COOKIES_FILE` | 없음(`COOKIES_FILE` 폴백) | X 스페이스 전용 Netscape `cookies.txt` 경로 (`chmod 600` 권장) |
| `X_SPACE_POLL_MIN_SECONDS` / `X_SPACE_POLL_MAX_SECONDS` | `30` / `120` | 대상별 랜덤 지터 폴링 간격 범위(초) |
| `X_SPACE_LIVE_RETRIES` / `X_SPACE_LIVE_RETRY_DELAY_SECONDS` | `5` / `10` | 1단계 라이브 끊김 시 세그먼트 재시도 횟수 및 대기(초) |
| `X_SPACE_REPLAY_CHECK_MINUTES` / `X_SPACE_REPLAY_CHECK_MAX` | `5` / `5` | 2단계 리플레이 재확인 간격(분) 및 최대 횟수 |
| `X_SPACE_BACKOFF_SECONDS` | `600` | HTTP 429·인증 오류 감지 시 백오프 대기 시간(초) |
| `X_GRAPHQL_USER_QUERY_ID` / `X_GRAPHQL_SPACE_QUERY_ID` | 기본 내장 ID | X 계정 감시용 비공식 GraphQL query ID 오버라이드 |
| `COOKIES_FILE` | 없음 | 조건부 인증용 Netscape `cookies.txt` 경로 |
| `YTDLP_UPDATE_INTERVAL_HOURS` / `YTDLP_UPDATE_CMD` | `168` / pip 기본 | 유휴 시 `yt-dlp` 업데이트 주기 및 커스텀 명령 |
| `GEMINI_API_KEY` / `GEMINI_SUMMARY_MODEL` | 없음 / `gemini-2.5-flash-lite` | 미분류 장문 영구 실패 에러 제한적 요약용 API 설정 |
| `MAIL_RELAY_ENABLED` / `MAIL_RELAY_CONFIG` / `MAIL_POLL_INTERVAL_MINUTES` | `false` / `./mail_relay.json` / `5` | 다중 소스 IMAP → Gmail 릴레이 설정 |

</details>

---

## 프로젝트 구조

```text
.
├── home_archive/
│   ├── main.py          # 진입점 (전체 모드 / 메일 릴레이·X 스페이스 단독 모드)
│   ├── config.py        # 환경변수 파싱 및 기본값
│   ├── database.py      # SQLite 상태 관리, 마이그레이션, backup(), x_spaces, 메일 UID 저장
│   ├── archiver.py      # VOD 스캔·다운로드·MP4 remux·EXDEV 이동·yt-dlp 업데이트
│   ├── live.py          # 적응형 라이브 감시(30분/30초) 및 별도 서브프로세스 녹화 매니저
│   ├── x_space.py       # X 스페이스 2단계 아카이빙 매니저 (지터 폴링·세그먼트 재시도·리플레이 교체)
│   ├── mail_relay.py    # 다중 소스 IMAP → Gmail APPEND 릴레이
│   ├── naming.py        # IRyShow/VideoRyS 분류, exFAT 안전 파일명, 충돌 회피
│   ├── summarizer.py    # 민감정보 마스킹 및 제한적 Gemini REST API 에러 요약
│   └── bot.py           # Discord 슬래시 명령, 능동 알림, 백그라운드 스케줄러
├── scripts/
│   └── run-homedroid.sh # Alpine ash/sh용 시그널 전달·지수 백오프 자동 재시작 래퍼
├── tests/               # 표준 unittest 기반 83개 테스트 (pytest 호환)
├── .github/workflows/   # GitHub Actions CI (Python 3.11/3.12, ruff, pytest)
├── .env.example
├── mail_relay.example.json
├── TODO.md              # 확정 설계 및 실기기 검증 체크리스트
└── DEVLOG.md            # 개발일지 및 실기기 트러블슈팅 기록
```

---

## 테스트 및 CI

외부 테스트 라이브러리 없이 표준 `unittest`만으로 바로 실행할 수 있습니다.

```sh
python -W default -m unittest discover -s tests -v
```

개발 도구를 설치한 환경(`pip install -e ".[dev]"`)에서는 CI와 동일하게 실행합니다.

```sh
ruff check .
pytest -v
```

---

## 관련 문서

- [TODO.md](TODO.md) — 확정된 설계 방향, 폴드3 실기기 검증 체크리스트, 후속 백로그(Tailscale 읽기 전용 지인 공유, 10TB 증분 백업)
- [DEVLOG.md](DEVLOG.md) — 1·2단계 구현 이력 및 실기기 트러블슈팅 기록
