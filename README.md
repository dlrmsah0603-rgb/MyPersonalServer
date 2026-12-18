# Fold3 Home Archive

Homedroid/Alpine용 저전력 아카이빙 및 Discord 원격 상태 확인 봇입니다. 공개 포트를 열지 않고 Tailscale로 기기 간 접속을 구성하세요. 이 프로그램은 영상 공개 여부를 우회하지 않습니다. 사용 권한이 있는 콘텐츠만 보관하고, 인증 쿠키는 제한된 접근 권한의 로컬 파일로 관리하세요.

## 기능

- 지정한 본인 채널은 새 영상 전체를 수집하고, 그 외 채널은 설명·제목·태그에 대상 키워드가 있는 항목만 수집
- 최근 영상 상한(`SCAN_PLAYLIST_LIMIT`)으로 초기 스캔 폭주 방지, 메타데이터 조회 실패 시 영구 `skipped` 처리 대신 다음 주기 재시도
- SQLite `video_id` 기록으로 중복 방지 + 지수 백오프 자동 재시도(`MAX_RETRY_COUNT`, `RETRY_BASE_MINUTES`) 및 `permanent_failed` 분리
- SN770M 작업 공간에서 다운로드·ffmpeg 스트림 복사 remux 후 크로스-디바이스(`EXDEV`) 안전 원자적 이동(`tmp` → `fsync` → 크기 검증 → `replace`)으로 보관 드라이브에 저장
- 작업·보관 디스크 여유 공간 분리 감시(`WORK_MIN_FREE_GB`, `ARCHIVE_MIN_FREE_GB`), 마운트/센티넬 가드(`REQUIRE_MOUNT_CHECK`, `*_MOUNT_SENTINEL`), 고아 임시 파일 정리(`ORPHAN_MAX_AGE_HOURS`)
- 공개 영상은 쿠키 없이 우선 시도하고, 인증/연령/멤버십 오류일 때만 `COOKIES_FILE`로 조건부 재시도 및 만료 의심 능동 알림
- 유휴 시 `yt-dlp` 업데이트(서브프로세스 실행 기준이라 재시작 없이 다음 작업에 반영)
- `psutil` 설치 시 `/status`에 RAM/CPU/배터리 상태 표시
- Discord 명령: `/status`, `/download` (`force` 옵션), `/keywords`, `/keyword_add`, `/keyword_remove`, `/retry_failed`, `/rescan_skipped`, `/cookie_status`
- Discord 제어 명령은 `DISCORD_ALLOWED_USER_IDS`에 적힌 사용자만 실행 가능

## 설치

Alpine/Homedroid에서 패키지 관리자를 우선 사용합니다. 저장소의 패키지 이름은 Alpine 버전마다 다를 수 있습니다.

```sh
apk update
apk add python3 py3-pip py3-virtualenv py3-setuptools ffmpeg yt-dlp py3-psutil
python3 -m venv --system-site-packages .venv
. .venv/bin/activate
pip install -e .
cp .env.example .env
```

`.env`에 Discord bot token, 본인 숫자 Discord ID, YouTube 채널 URL, 키워드와 실제 마운트 경로를 채운 뒤 실행합니다.

```sh
set -a; . ./.env; set +a
home-archive
```

Android에서 Homedroid 배터리 최적화를 제외하고, 충전 제한을 설정하며, 서버폰을 펼쳐 통풍되는 곳에 놓으세요. 외부 접속은 Tailscale로 제한합니다. Discord 봇을 공개 서버에 초대하지 말고 개인 서버 또는 비공개 채널에서 사용하세요.

## 설정 주의

- `DATABASE_PATH`: exFAT에서는 SQLite WAL/공유 메모리 락이 불안정하므로 기본값처럼 **폰 내부 Linux 경로**(`~/.local/share/home-archive/archive.sqlite3`)에 두세요. 불가피하게 WAL이 실패하면 자동으로 `DELETE` 저널 모드로 폴백합니다.
- 외장 드라이브 마운트 가드: `/mnt/sn770m/.mount_ok`, `/mnt/archive/.mount_ok` 같은 센티넬 파일을 만들고 `WORK_MOUNT_SENTINEL=.mount_ok`, `ARCHIVE_MOUNT_SENTINEL=.mount_ok`, `REQUIRE_MOUNT_CHECK=true`를 설정하면 언마운트 시 폰 내부 저장소에 잘못 쓰는 사고를 막을 수 있습니다.
- `WORK_MIN_FREE_GB` / `ARCHIVE_MIN_FREE_GB`: 4TB SMR HDD는 85~90% 도달 시 보관 전환을 위해 여유 공간 임계치를 별도로 지정하는 것을 권장합니다(예: `ARCHIVE_MIN_FREE_GB=400`).
- `DISCORD_GUILD_ID`: 개인 서버 ID를 지정하면 슬래시 명령이 전역 전파를 기다리지 않고 즉시 동기화됩니다.
- `DISCORD_ALERT_CHANNEL_ID`: 저장소 미마운트, 여유 공간 부족, 쿠키 인증 오류(만료 의심), 영구 실패, `yt-dlp` 업데이트 결과를 능동 알림으로 보낼 비공개 채널 ID입니다.
- `YOUTUBE_CHANNELS`와 `OWNER_CHANNELS`는 쉼표로 구분합니다. 본인 채널 URL은 두 항목에 동일하게 기입합니다.
- `TARGET_KEYWORDS`는 처음 실행 때 SQLite 설정으로 복사됩니다. 이후에는 `/keyword_add`, `/keyword_remove`로 관리할 수 있고, 키워드 추가 뒤 과거 건너뜀 항목은 `/rescan_skipped`로 재평가합니다.
- `COOKIES_FILE`은 필요한 경우에만 설정하며 권한을 제한(`chmod 600`)하세요. 쿠키 파일을 저장소에 커밋하거나 Discord로 보내지 마세요.
- `YTDLP_UPDATE_CMD`: 기본값은 `<현재 python> -m pip install -U yt-dlp`입니다. Alpine `apk` 패키지로만 관리하려면 이 값을 환경에 맞게 오버라이드하세요.

## 테스트

```sh
python -m unittest discover -s tests -v
```

`pytest`와 `ruff`를 설치한 환경(`pip install -e ".[dev]"`)에서는 `ruff check .`와 `pytest -v`도 사용할 수 있습니다.

## 현재 경계 및 방향 결정 항목

이 구현은 설정한 채널의 `/videos` 목록을 주기적으로 감시합니다. 라이브 감지·녹화(`ArchiveRyS` 역할 분담), 보관 파일명 규칙, 네이버 메일 → Gmail 전달 통합, Tailscale 읽기 전용 공유 방식 등 아직 방향을 결정해야 하는 항목은 [TODO.md](TODO.md)에 정리되어 있습니다.
