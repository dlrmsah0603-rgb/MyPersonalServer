from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .archiver import (
    Archiver,
    collect_system_metrics,
    extract_youtube_video_id,
    format_cookie_status,
    format_media_info,
    normalize,
    parse_cancel_target,
    probe_video_media_info,
    validate_youtube_channel_url,
)
from .config import Config
from .database import ArchiveDB
from .x_space import (
    SPACE_STATUS_LABELS,
    parse_x_space_target,
    validate_x_account,
    validate_x_space_url,
)

if TYPE_CHECKING:
    from .live import LiveManager
    from .mail_relay import MailRelay
    from .x_space import XSpaceManager

log = logging.getLogger(__name__)

_UPDATE_RETRY_DELAY_SECONDS = 6 * 3600
_MAX_COOKIE_BYTES = 512 * 1024


def merge_keyword_add(existing: list[str], raw_keyword: str) -> tuple[list[str], bool]:
    cleaned = raw_keyword.strip()
    if not cleaned:
        raise ValueError("빈 키워드는 추가할 수 없습니다.")
    if "," in cleaned:
        raise ValueError("키워드에는 쉼표(,)를 포함할 수 없습니다.")
    target_norm = normalize(cleaned)
    if not target_norm:
        raise ValueError("검색 가능한 문자나 숫자를 포함한 키워드를 입력하세요.")
    existing_norms = {normalize(item) for item in existing if normalize(item)}
    if target_norm in existing_norms:
        return list(existing), False
    return [*existing, cleaned], True


def merge_keyword_remove(existing: list[str], raw_keyword: str) -> tuple[list[str], bool]:
    cleaned = raw_keyword.strip()
    target_norm = normalize(cleaned)
    if not target_norm:
        return list(existing), False
    updated = [item for item in existing if normalize(item) != target_norm]
    return updated, len(updated) != len(existing)


def validate_cookie_content(raw_bytes: bytes, *, max_bytes: int = _MAX_COOKIE_BYTES) -> str:
    if not raw_bytes:
        raise ValueError("쿠키 파일이 비어 있습니다.")
    if len(raw_bytes) > max_bytes:
        raise ValueError(f"쿠키 파일 크기가 너무 큽니다 (최대 {max_bytes // 1024} KB).")
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("UTF-8 텍스트 형식의 Netscape cookies.txt 파일만 허용됩니다.") from exc

    lines = [line for line in text.splitlines() if line.strip()]
    has_header = any(
        line.startswith("# Netscape HTTP Cookie File") or line.startswith("# HTTP Cookie File")
        for line in lines[:5]
    )
    has_cookie_row = any(
        (not line.startswith("#") or line.startswith("#HttpOnly_")) and len(line.split("\t")) == 7
        for line in lines
    )
    if not has_header and not has_cookie_row:
        raise ValueError("Netscape cookies.txt 형식이 아닙니다.")
    return text


def write_cookie_file_safely(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp")
    try:
        tmp.write_text(content.replace("\r\n", "\n"), encoding="utf-8", newline="\n")
        if os.name == "posix":
            os.chmod(tmp, 0o600)
        tmp.replace(target)
        if os.name == "posix":
            os.chmod(target, 0o600)
    except BaseException:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        raise


def format_disk_usage(label: str, path: Path) -> str:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return f"{label}: 마운트 안 됨 / 접근 불가"
    return f"{label}: {usage.free / 1024**3:.1f} GB / {usage.total / 1024**3:.1f} GB"


class ArchiveBot(commands.Bot):
    def __init__(
        self,
        config: Config,
        db: ArchiveDB,
        archiver: Archiver,
        live_manager: LiveManager | None = None,
        mail_relay: MailRelay | None = None,
        x_space_manager: XSpaceManager | None = None,
    ) -> None:
        super().__init__(command_prefix="!", intents=discord.Intents.none())
        self.config = config
        self.db = db
        self.archiver = archiver
        self.live_manager = live_manager
        self.mail_relay = mail_relay
        self.x_space_manager = x_space_manager
        self.archiver.on_alert = self.send_alert
        if self.live_manager is not None:
            self.live_manager.on_alert = self.send_alert
        if self.mail_relay is not None:
            self.mail_relay.on_alert = self.send_alert
        if self.x_space_manager is not None:
            self.x_space_manager.on_alert = self.send_alert
        self._bg_tasks: set[asyncio.Task[object]] = set()

    def schedule_task(self, coro: object) -> asyncio.Task[object]:
        task = asyncio.create_task(coro)  # type: ignore[arg-type]
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def send_alert(self, message: str) -> None:
        channel_id = self.config.alert_channel_id
        if not channel_id:
            return
        try:
            channel = self.get_channel(channel_id)
            if channel is None:
                channel = await self.fetch_channel(channel_id)
            await channel.send(f"[HomeArchive] {message}")
        except Exception:
            log.exception("Failed to deliver Discord alert to channel %s", channel_id)

    async def setup_hook(self) -> None:
        self.maintenance.change_interval(minutes=self.config.poll_interval_minutes)
        if self.config.guild_id:
            guild = discord.Object(id=self.config.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        self.maintenance.start()
        if self.live_manager is not None and self.config.enable_live_recording:
            self.live_poll.change_interval(seconds=self.config.live_upcoming_poll_seconds)
            self.live_poll.start()
        if self.mail_relay is not None and self.config.mail_relay_enabled:
            self.mail_poll.change_interval(minutes=self.config.mail_poll_interval_minutes)
            self.mail_poll.start()
        if self.x_space_manager is not None and self.config.enable_x_spaces:
            self.x_space_poll.start()

    async def close(self) -> None:
        self.maintenance.cancel()
        self.live_poll.cancel()
        self.mail_poll.cancel()
        self.x_space_poll.cancel()
        if self.live_manager is not None:
            await self.live_manager.stop_all()
        if self.x_space_manager is not None:
            await self.x_space_manager.stop_all()
        await super().close()

    async def on_ready(self) -> None:
        log.info("Discord bot ready as %s", self.user)

    @tasks.loop(minutes=30)
    async def maintenance(self) -> None:
        try:
            await self.archiver.scan()
            await self.archiver.process_queue()
            await asyncio.to_thread(self.archiver.cleanup_orphans)
            now = time.time()

            if self.config.db_backup_dir is not None:
                last_backup = float(self.db.get_setting("last_db_backup_epoch", "0") or 0)
                backup_interval = self.config.db_backup_interval_hours * 3600
                if now - last_backup >= backup_interval:
                    try:
                        backup_path = await asyncio.to_thread(self.archiver.backup_database)
                        if backup_path is not None:
                            self.db.set_setting("last_db_backup_epoch", str(now))
                            self.db.set_setting(
                                "last_db_backup_result",
                                f"성공 ({time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(now))})",
                            )
                    except Exception as exc:
                        log.exception("SQLite backup failed")
                        self.db.set_setting("last_db_backup_result", f"실패 ({type(exc).__name__})")
                        await self.send_alert(f"DB 백업 실패: {str(exc)[:180]}")

            last = float(self.db.get_setting("last_update_epoch", "0") or 0)
            next_retry = float(self.db.get_setting("next_update_retry_epoch", "0") or 0)
            interval = self.config.update_interval_hours * 3600
            if now - last >= interval and now >= next_retry and not self.db.active():
                result = await self.archiver.update_ytdlp()
                self.db.set_setting("last_update_result", result.message)
                if result.status in ("updated", "unchanged"):
                    self.db.set_setting("last_update_epoch", str(now))
                    self.db.set_setting("next_update_retry_epoch", "0")
                elif result.status == "failed":
                    retry_delay = min(_UPDATE_RETRY_DELAY_SECONDS, interval)
                    self.db.set_setting("next_update_retry_epoch", str(now + retry_delay))
        except Exception:
            log.exception("Maintenance cycle failed")

    @maintenance.before_loop
    async def before_maintenance(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(seconds=30)
    async def live_poll(self) -> None:
        if self.live_manager is None:
            return
        try:
            await self.live_manager.tick()
        except Exception:
            log.exception("Live polling cycle failed")

    @live_poll.before_loop
    async def before_live_poll(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(minutes=5)
    async def mail_poll(self) -> None:
        if self.mail_relay is None:
            return
        try:
            await self.mail_relay.sync_async()
        except Exception:
            log.exception("Mail relay cycle failed")

    @mail_poll.before_loop
    async def before_mail_poll(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(seconds=10)
    async def x_space_poll(self) -> None:
        if self.x_space_manager is None:
            return
        try:
            await self.x_space_manager.tick()
        except Exception:
            log.exception("X Space polling cycle failed")

    @x_space_poll.before_loop
    async def before_x_space_poll(self) -> None:
        await self.wait_until_ready()


def create_bot(
    config: Config,
    db: ArchiveDB,
    archiver: Archiver,
    live_manager: LiveManager | None = None,
    mail_relay: MailRelay | None = None,
    x_space_manager: XSpaceManager | None = None,
) -> ArchiveBot:
    bot = ArchiveBot(
        config,
        db,
        archiver,
        live_manager=live_manager,
        mail_relay=mail_relay,
        x_space_manager=x_space_manager,
    )

    async def respond(interaction: discord.Interaction, content: str) -> None:
        if interaction.response.is_done():
            await interaction.followup.send(content, ephemeral=True)
        else:
            await interaction.response.send_message(content, ephemeral=True)

    async def authorized(interaction: discord.Interaction) -> bool:
        if interaction.user.id not in config.allowed_user_ids:
            await respond(interaction, "이 봇을 제어할 권한이 없습니다.")
            return False
        return True

    def _load_keywords() -> list[str]:
        stored = db.get_setting("keywords") if db.has_setting("keywords") else ",".join(config.keywords)
        return [item for item in stored.split(",") if item]

    def _save_keywords(values: list[str]) -> None:
        db.set_setting("keywords", ",".join(values))
        # Config is immutable; update the active matcher for immediate effect.
        object.__setattr__(config, "keywords", tuple(values))

    def _save_channels(channels: tuple[str, ...], owner_channels: frozenset[str]) -> None:
        db.save_channels(channels, owner_channels)
        object.__setattr__(config, "channels", channels)
        object.__setattr__(config, "owner_channels", owner_channels)

    def _save_x_space_targets(urls: tuple[str, ...], accounts: tuple[str, ...]) -> None:
        db.save_x_space_targets(urls, accounts)
        object.__setattr__(config, "x_space_urls", urls)
        object.__setattr__(config, "x_space_accounts", accounts)

    @bot.tree.command(name="status", description="서버와 아카이빙 상태를 확인합니다")
    async def status(interaction: discord.Interaction) -> None:
        if not await authorized(interaction):
            return
        counts = db.counts_by_status()
        metrics = collect_system_metrics()
        recent = db.recent(4)
        need_probe = any(
            row["status"] == "completed"
            and row.get("resolution") is None
            and row.get("fps") is None
            and row.get("file_path")
            for row in recent
        )
        if need_probe:
            await interaction.response.defer(ephemeral=True)
        live_text = live_manager.status_summary() if live_manager is not None else "비활성"
        mail_text = mail_relay.status_summary() if mail_relay is not None else "비활성"
        x_space_text = x_space_manager.status_summary() if x_space_manager is not None else "비활성"
        backup_text = db.get_setting("last_db_backup_result", "미설정" if config.db_backup_dir is None else "기록 없음")
        lines = [
            format_disk_usage("임시 드라이브 여유", config.work_dir),
            format_disk_usage("보관 드라이브 여유", config.archive_dir),
            (
                f"상태: 진행 {counts.get('downloading', 0)} · 대기 {counts.get('queued', 0)} · "
                f"완료 {counts.get('completed', 0)} · 실패 {counts.get('failed', 0)} · "
                f"영구실패 {counts.get('permanent_failed', 0)} · 건너뜀 {counts.get('skipped', 0)} · "
                f"시딩 {counts.get('seeded', 0)} · 취소 {counts.get('cancelled', 0)}"
            ),
            f"라이브 녹화: {live_text} · 메일 릴레이: {mail_text}",
            f"X 스페이스: {x_space_text}",
            f"DB 백업: {backup_text}",
        ]
        if metrics:
            metric_parts = []
            if "ram" in metrics:
                metric_parts.append(f"RAM {metrics['ram']}")
            if "cpu" in metrics:
                metric_parts.append(f"CPU {metrics['cpu']}")
            if "battery" in metrics:
                metric_parts.append(f"배터리 {metrics['battery']}")
            if metric_parts:
                lines.append("시스템: " + " · ".join(metric_parts))
        lines.extend([
            f"쿠키: {archiver.cookie_status()}",
            f"yt-dlp 업데이트: {db.get_setting('last_update_result', '기록 없음')}",
        ])
        for row in recent:
            line = f"최근: [{row['status']}] {row['title']}"
            if row["status"] == "downloading":
                prog = archiver.get_progress(str(row["video_id"]))
                if prog:
                    line += f" — {prog}"
            elif row["status"] == "completed":
                res = row.get("resolution")
                fps = row.get("fps")
                if res is None and fps is None and row.get("file_path"):
                    target_path = Path(str(row["file_path"]))
                    if target_path.is_file():
                        res, fps = await asyncio.to_thread(probe_video_media_info, target_path, timeout=5)
                        if res is not None or fps is not None:
                            db.set_video_media_info(str(row["video_id"]), res, fps)
                media_text = format_media_info(res, fps)
                if media_text:
                    line += f" — {media_text}"
            lines.append(line)
        if archiver.last_error:
            lines.append(f"최근 오류: {archiver.last_error}")
        await respond(interaction, "\n".join(lines))

    @bot.tree.command(name="download", description="영상 URL을 수동 다운로드 대기열에 추가합니다")
    @app_commands.describe(
        url="공개 또는 계정 인증이 필요한 YouTube 영상 URL",
        force="이미 완료된 영상도 다시 대기열에 추가할지 여부",
    )
    async def download(interaction: discord.Interaction, url: str, force: bool = False) -> None:
        if not await authorized(interaction):
            return
        try:
            video_id = extract_youtube_video_id(url)
        except ValueError as exc:
            await respond(interaction, str(exc))
            return
        await interaction.response.defer(ephemeral=True)
        try:
            existing = db.get_video(video_id)
            if existing is not None:
                current_status = str(existing["status"])
                if current_status in ("downloading", "queued"):
                    await interaction.followup.send(
                        f"이미 대기 중이거나 다운로드 중입니다: `{video_id}` ({current_status})",
                        ephemeral=True,
                    )
                    return
                if current_status == "completed" and not force:
                    await interaction.followup.send(
                        f"이미 완료된 영상입니다: `{video_id}` (재다운로드는 `force: true`로 요청)",
                        ephemeral=True,
                    )
                    return
            title = str(existing["title"]) if existing is not None else video_id
            db.mark_queued(video_id, title, "manual", reset_retries=True)
            bot.schedule_task(archiver.process_queue())
            await interaction.followup.send(f"대기열에 추가했습니다: `{video_id}` (즉시 처리 예약)", ephemeral=True)
        except Exception as exc:
            await interaction.followup.send(f"요청 실패: {exc}", ephemeral=True)

    @bot.tree.command(name="queue", description="현재 다운로드 중이거나 대기 중인 영상 목록을 봅니다")
    async def queue(interaction: discord.Interaction) -> None:
        if not await authorized(interaction):
            return
        lines: list[str] = []
        if live_manager is not None:
            for rec in live_manager.active_recordings.values():
                elapsed = rec.progress or live_manager._format_elapsed(rec.started_at)
                lines.append(f"[live_recording] {rec.title} (`{rec.video_id}`) — {elapsed}")
            for stream in sorted(live_manager.upcoming_streams.values(), key=lambda s: s.scheduled_at):
                lines.append(f"[upcoming] {stream.title} (`{stream.video_id}`)")
        for row in db.list_queue(limit=15):
            line = f"[{row['status']}] {row['title']} (`{row['video_id']}`)"
            if row["status"] == "downloading":
                prog = archiver.get_progress(str(row["video_id"]))
                if prog:
                    line += f" — {prog}"
            lines.append(line)
        if not lines:
            await respond(interaction, "현재 진행 중이거나 대기 중인 영상이 없습니다.")
            return
        await respond(interaction, "\n".join(lines))

    @bot.tree.command(name="cancel", description="다운로드 중이거나 대기 중인 영상을 취소합니다")
    @app_commands.describe(target="취소할 영상의 YouTube URL, 11자리 영상 ID, 또는 전체 취소 시 all")
    async def cancel(interaction: discord.Interaction, target: str) -> None:
        if not await authorized(interaction):
            return
        try:
            parsed = parse_cancel_target(target)
        except ValueError as exc:
            await respond(interaction, str(exc))
            return

        if parsed == "all":
            vod_active, vod_queued = archiver.cancel_all()
            if live_manager is not None:
                live_active, live_upcoming = await live_manager.cancel_all()
            else:
                live_active, live_upcoming = 0, 0
            if (vod_active + vod_queued + live_active + live_upcoming) == 0:
                await respond(interaction, "취소할 진행 중·대기 중인 항목이 없습니다.")
                return
            await respond(
                interaction,
                f"전체 취소 요청 완료 — 다운로드 중단 {vod_active}건 · 대기 취소 {vod_queued}건 · "
                f"라이브 중단 {live_active}건 · 예정 취소 {live_upcoming}건",
            )
            return

        video_id = parsed
        live_result = await live_manager.cancel(video_id) if live_manager is not None else None
        vod_result = archiver.cancel(video_id) if live_result is None else None
        result = live_result or vod_result
        if result == "downloading":
            await respond(interaction, f"진행 중인 다운로드 중단을 요청했습니다: `{video_id}`")
        elif result == "queued":
            await respond(interaction, f"대기열에서 취소했습니다: `{video_id}`")
        elif result == "live_recording":
            await respond(interaction, f"진행 중인 라이브 녹화 중단을 요청했습니다: `{video_id}`")
        elif result == "upcoming":
            await respond(interaction, f"예정 라이브 감시를 취소했습니다: `{video_id}`")
        else:
            existing = db.get_video(video_id)
            if existing is not None and str(existing["status"]) == "completed":
                await respond(interaction, "이미 완료된 영상은 취소할 수 없습니다.")
            elif existing is not None and str(existing["status"]) == "cancelled":
                await respond(interaction, "이미 취소된 영상입니다.")
            else:
                await respond(interaction, "진행 중이거나 대기 중인 영상에서 해당 항목을 찾지 못했습니다.")

    @bot.tree.command(name="channels", description="모니터링 중인 YouTube 채널 목록을 봅니다")
    async def channels(interaction: discord.Interaction) -> None:
        if not await authorized(interaction):
            return
        if not config.channels:
            await respond(interaction, "등록된 채널이 없습니다.")
            return
        owner_set = {item.rstrip("/") for item in config.owner_channels}
        lines = [
            f"{'[본인]' if url.rstrip('/') in owner_set else '[타채널]'} {url}"
            for url in config.channels
        ]
        await respond(interaction, "\n".join(lines))

    @bot.tree.command(name="channel_add", description="모니터링할 YouTube 채널을 추가합니다")
    @app_commands.describe(
        url="YouTube 채널 URL (/@핸들, /channel/ID 등)",
        is_owner="본인 채널 여부 (true면 키워드 필터 없이 수집·라이브 대상)",
        seed_existing="첫 스캔 시 기존 영상을 건너뛸지 여부 (기본 true)",
    )
    async def channel_add(
        interaction: discord.Interaction,
        url: str,
        is_owner: bool = False,
        seed_existing: bool = True,
    ) -> None:
        if not await authorized(interaction):
            return
        try:
            canonical = validate_youtube_channel_url(url)
        except ValueError as exc:
            await respond(interaction, str(exc))
            return
        existing = [item.rstrip("/") for item in config.channels]
        owners = {item.rstrip("/") for item in config.owner_channels}
        if canonical not in existing:
            existing.append(canonical)
        if is_owner:
            owners.add(canonical)
        else:
            owners.discard(canonical)
        _save_channels(tuple(existing), frozenset(owners))
        if not seed_existing:
            db.mark_channel_seeded(canonical)
        await respond(
            interaction,
            f"채널을 저장했습니다: {canonical} ({'본인' if is_owner else '타채널'}, "
            f"초기 시딩 {'ON' if seed_existing else 'OFF'})",
        )

    @bot.tree.command(name="channel_remove", description="모니터링 중인 YouTube 채널을 삭제합니다")
    async def channel_remove(interaction: discord.Interaction, url: str) -> None:
        if not await authorized(interaction):
            return
        try:
            canonical = validate_youtube_channel_url(url)
        except ValueError:
            canonical = url.strip().rstrip("/")
        existing = [item.rstrip("/") for item in config.channels]
        if canonical not in existing:
            await respond(interaction, "일치하는 채널을 찾지 못했습니다.")
            return
        updated = tuple(item for item in existing if item != canonical)
        owners = frozenset(item.rstrip("/") for item in config.owner_channels if item.rstrip("/") != canonical)
        _save_channels(updated, owners)
        await respond(interaction, f"채널을 삭제했습니다: {canonical}")

    @bot.tree.command(name="keywords", description="타 채널 아카이빙 키워드를 봅니다")
    async def keywords(interaction: discord.Interaction) -> None:
        if not await authorized(interaction):
            return
        values = _load_keywords()
        await respond(interaction, f"대상 키워드: {', '.join(values) if values else '(없음 — 타 채널 영상은 모두 건너뜀)'}")

    @bot.tree.command(name="keyword_add", description="타 채널 필터 키워드를 추가합니다")
    async def keyword_add(interaction: discord.Interaction, keyword: str) -> None:
        if not await authorized(interaction):
            return
        try:
            values, added = merge_keyword_add(_load_keywords(), keyword)
        except ValueError as exc:
            await respond(interaction, str(exc))
            return
        if not added:
            await respond(interaction, f"이미 등록된 키워드입니다. 현재 키워드: {', '.join(values)}")
            return
        _save_keywords(values)
        await respond(interaction, f"추가했습니다. 현재 키워드: {', '.join(values)}")

    @bot.tree.command(name="keyword_remove", description="타 채널 필터 키워드를 삭제합니다")
    async def keyword_remove(interaction: discord.Interaction, keyword: str) -> None:
        if not await authorized(interaction):
            return
        values, removed = merge_keyword_remove(_load_keywords(), keyword)
        if not removed:
            await respond(interaction, "일치하는 키워드를 찾지 못했습니다.")
            return
        _save_keywords(values)
        await respond(
            interaction,
            f"삭제했습니다. 현재 키워드: {', '.join(values) if values else '(없음)'}",
        )

    @bot.tree.command(name="retry_failed", description="실패 및 영구 실패 항목을 대기열로 복귀시킵니다")
    async def retry_failed(interaction: discord.Interaction) -> None:
        if not await authorized(interaction):
            return
        count = db.requeue_failed()
        if count > 0:
            bot.schedule_task(archiver.process_queue())
        await respond(interaction, f"실패 항목 {count}건을 대기열로 복귀시켰습니다.")

    @bot.tree.command(name="rescan_skipped", description="최근 건너뛴 영상을 현재 키워드로 다시 평가합니다")
    async def rescan_skipped(interaction: discord.Interaction) -> None:
        if not await authorized(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        checked, requeued = await archiver.rescan_skipped()
        if requeued > 0:
            bot.schedule_task(archiver.process_queue())
        await interaction.followup.send(
            f"건너뜀 항목 {checked}건 재검사 완료 · {requeued}건 대기열 추가",
            ephemeral=True,
        )

    @bot.tree.command(name="cookie_status", description="인증 쿠키 파일 설정 상태를 확인합니다")
    async def cookie_status(interaction: discord.Interaction) -> None:
        if not await authorized(interaction):
            return
        await respond(interaction, f"쿠키 상태: {archiver.cookie_status()}\n파일 경로는 채팅에 표시하지 않습니다.")

    @bot.tree.command(name="cookie_update", description="Netscape cookies.txt 첨부 파일로 인증 쿠키를 갱신합니다")
    @app_commands.describe(file="Netscape 형식 cookies.txt 파일 (권한 600으로 저장, 경로/내용 미노출)")
    async def cookie_update(interaction: discord.Interaction, file: discord.Attachment) -> None:
        if not await authorized(interaction):
            return
        if config.cookies_file is None:
            await respond(interaction, "COOKIES_FILE 경로가 설정되어 있지 않습니다.")
            return
        await interaction.response.defer(ephemeral=True)
        try:
            raw = await file.read()
            content = validate_cookie_content(raw)
            write_cookie_file_safely(config.cookies_file, content)
            await interaction.followup.send(
                f"쿠키 파일을 안전하게 갱신했습니다.\n상태: {archiver.cookie_status()}",
                ephemeral=True,
            )
        except ValueError as exc:
            await interaction.followup.send(f"갱신 거부: {exc}", ephemeral=True)
        except Exception as exc:
            log.exception("Failed to update cookie file")
            await interaction.followup.send(f"쿠키 갱신 실패: {type(exc).__name__}", ephemeral=True)

    @bot.tree.command(name="xspace", description="X(트위터) 스페이스 감시 대상을 관리하고 상태를 조회합니다")
    @app_commands.describe(
        action="동작 선택 (list: 목록, add: 대상 추가, remove: 대상 제거, status: 상세 상태, download: 1회 다운로드, cancel: 작업 취소)",
        target="스페이스 URL(https://x.com/i/spaces/...), ID, 계정(@아이디), 또는 취소 시 all",
    )
    async def xspace(
        interaction: discord.Interaction,
        action: Literal["list", "add", "remove", "status", "download", "cancel"],
        target: str | None = None,
    ) -> None:
        if not await authorized(interaction):
            return
        cookie_path = config.x_cookies_file or config.cookies_file
        if action == "list":
            enabled_text = "활성" if config.enable_x_spaces else "비활성"
            lines = [
                f"X 스페이스: {enabled_text}",
                f"X 쿠키: {format_cookie_status(cookie_path)}",
            ]
            if config.x_space_urls:
                lines.append("스페이스 URL:")
                lines.extend(f"- {url}" for url in config.x_space_urls)
            else:
                lines.append("스페이스 URL: (없음)")
            if config.x_space_accounts:
                lines.append("계정:")
                lines.extend(f"- @{acc}" for acc in config.x_space_accounts)
            else:
                lines.append("계정: (없음)")
            await respond(interaction, "\n".join(lines))
            return

        if action == "status":
            if x_space_manager is not None:
                await respond(interaction, x_space_manager.detailed_status())
                return
            counts = db.x_space_counts_by_status()
            summary = " · ".join(
                f"{label} {counts.get(key, 0)}" for key, label in SPACE_STATUS_LABELS.items()
            )
            await respond(
                interaction,
                "\n".join([
                    f"X 스페이스: {'활성' if config.enable_x_spaces else '비활성'}",
                    (
                        f"감시 대상: URL {len(config.x_space_urls)}건 · "
                        f"계정 {len(config.x_space_accounts)}건"
                    ),
                    f"X 쿠키: {format_cookie_status(cookie_path)}",
                    f"상태별: {summary}",
                ]),
            )
            return

        if action == "download":
            if not target or not target.strip():
                await respond(interaction, "다운로드할 스페이스 URL(https://x.com/i/spaces/...)을 입력하세요.")
                return
            if x_space_manager is None:
                await respond(interaction, "X 스페이스 매니저가 초기화되지 않았습니다.")
                return
            try:
                validate_x_space_url(target)
            except ValueError as exc:
                await respond(interaction, str(exc))
                return
            await interaction.response.defer(ephemeral=True)
            _, message = await x_space_manager.request_download(target)
            await interaction.followup.send(message, ephemeral=True)
            return

        if action == "cancel":
            if not target or not target.strip():
                await respond(interaction, "취소할 스페이스 URL, 스페이스 ID, 또는 'all'을 입력하세요.")
                return
            if x_space_manager is None:
                await respond(interaction, "X 스페이스 매니저가 초기화되지 않았습니다.")
                return
            try:
                _, message = await x_space_manager.cancel(target)
            except ValueError as exc:
                await respond(interaction, str(exc))
                return
            await respond(interaction, message)
            return

        if not target or not target.strip():
            await respond(interaction, "대상 스페이스 URL 또는 계정 아이디(@아이디)를 입력하세요.")
            return

        urls = list(config.x_space_urls)
        accounts = [acc.lstrip("@").lower() for acc in config.x_space_accounts]

        if action == "add":
            try:
                kind, normalized = parse_x_space_target(target)
            except ValueError as exc:
                await respond(interaction, str(exc))
                return
            if kind == "url":
                existing_canon = []
                for existing_url in urls:
                    try:
                        _, canon = validate_x_space_url(existing_url)
                        existing_canon.append(canon)
                    except ValueError:
                        existing_canon.append(existing_url.strip())
                if normalized in existing_canon:
                    await respond(interaction, f"이미 등록된 스페이스 URL입니다: {normalized}")
                    return
                urls.append(normalized)
                _save_x_space_targets(tuple(urls), tuple(accounts))
                space_id, canonical_url = validate_x_space_url(normalized)
                db.upsert_x_space_waiting(space_id, canonical_url)
                await respond(interaction, f"X 스페이스 URL을 추가했습니다: {canonical_url}")
                return

            if normalized in accounts:
                await respond(interaction, f"이미 등록된 X 계정입니다: @{normalized}")
                return
            accounts.append(normalized)
            _save_x_space_targets(tuple(urls), tuple(accounts))
            await respond(interaction, f"X 계정을 추가했습니다: @{normalized}")
            return

        # action == "remove"
        raw = target.strip()
        removed_label: str | None = None
        try:
            _, canon_url = validate_x_space_url(raw)
            target_space_id, _ = validate_x_space_url(canon_url)
        except ValueError:
            canon_url = ""
            target_space_id = raw

        new_urls: list[str] = []
        for item in urls:
            try:
                item_id, item_canon = validate_x_space_url(item)
            except ValueError:
                item_id, item_canon = "", item.strip()
            if (canon_url and item_canon == canon_url) or (
                target_space_id and item_id == target_space_id
            ) or item.strip() == raw:
                removed_label = item_canon
                continue
            new_urls.append(item)

        if removed_label is not None:
            _save_x_space_targets(tuple(new_urls), tuple(accounts))
            await respond(interaction, f"X 스페이스 URL을 제거했습니다: {removed_label}")
            return

        try:
            target_handle = validate_x_account(raw)
        except ValueError:
            target_handle = raw.lstrip("@").lower()
        new_accounts = [acc for acc in accounts if acc != target_handle]
        if len(new_accounts) != len(accounts):
            _save_x_space_targets(tuple(urls), tuple(new_accounts))
            await respond(interaction, f"X 계정을 제거했습니다: @{target_handle}")
            return
        await respond(interaction, "일치하는 X 스페이스 URL 또는 계정을 찾지 못했습니다.")

    return bot
