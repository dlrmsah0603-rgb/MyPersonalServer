# Fold3 Home Archive

Homedroid/Alpine용 저전력 아카이빙 및 Discord 원격 상태 확인 봇입니다. 공개 포트를 열지 않고 Tailscale로 기기 간 접속을 구성하세요. 이 프로그램은 영상 공개 여부를 우회하지 않습니다. 사용 권한이 있는 콘텐츠만 보관하고, 인증 쿠키는 제한된 접근 권한의 로컬 파일로 관리하세요.

## 기능

- 지정한 본인 채널은 새 영상과 라이브를 전체 수집하고, 그 외 채널은 설명·제목·태그에 대상 키워드가 있는 항목만 수집
- SQLite video ID 기록으로 완료·건너뜀 콘텐츠 중복 방지
- SN770M 작업 공간에서 다운로드하고 ffmpeg 스트림 복사 remux 후 완료 파일만 보관 드라이브에 이동
- 디스크 여유 공간 확인, 유휴 시 yt-dlp 업데이트
- Discord `/status`, `/download`, `/keywords`, `/keyword_add`, `/cookie_status`
- Discord 제어 명령은 `DISCORD_ALLOWED_USER_IDS`에 적힌 사용자만 실행 가능

## 설치

Alpine/Homedroid에서 패키지 관리자를 우선 사용합니다. 저장소의 패키지 이름은 Alpine 버전마다 다를 수 있습니다.

```sh
apk update
apk add python3 py3-pip py3-virtualenv ffmpeg yt-dlp py3-psutil
python3 -m venv .venv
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

- `YOUTUBE_CHANNELS`와 `OWNER_CHANNELS`는 쉼표로 구분합니다. 본인 채널 URL은 두 항목에 동일하게 기입합니다.
- `TARGET_KEYWORDS`는 처음 실행 때 SQLite 설정으로 복사됩니다. 이후 변경은 `/keyword_add`로 추가할 수 있습니다. 삭제는 SQLite `settings` 테이블의 `keywords` 값을 편집해 재시작하세요.
- `COOKIES_FILE`은 필요한 경우에만 설정합니다. 공개 영상 요청은 쿠키 없이 우선 시도하며, 인증 오류가 날 때만 해당 파일로 재시도합니다. 쿠키 파일을 저장소에 커밋하거나 Discord로 보내지 마세요.
- 임시·완료 파일시스템은 문서 설계대로 exFAT 외장 드라이브에 마운트하세요. 데이터 손실 위험이 있으므로 이 프로그램은 포맷·백업 드라이브 삭제를 수행하지 않습니다.
- 예약 검사와 Discord 봇은 한 프로세스에서 동작합니다. sleep 중에는 Python 런타임이 깨어 있으므로 Android의 앱 절전 예외를 설정해야 합니다.

## 현재 경계

이 초기 구현은 설정한 채널의 `/videos` 목록을 주기적으로 살핍니다. 특정 인물의 채널 전체 검색, 별도 SMB/SFTP 공유, 웹 파일 서버, Tailscale ACL 생성, 클라우드 드라이브 업로드는 포함하지 않습니다. 파일 공유는 네트워크 접근 제어와 읽기 전용 권한을 별도로 검토한 뒤 추가하세요.
