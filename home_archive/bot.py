from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .archiver import (
    Archiver,
    collect_system_metrics,
    extract_youtube_video_id,
    normalize,
)
from .config import Config
from .database import ArchiveDB

log = logging.getLogger(__name__)

_UPDATE_RETRY_DELAY_SECONDS = 6 * 3600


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


def format_disk_usage(label: str, path: Path) -> str:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return f"{label}: 마운트 안 됨 / 접근 불가"
    return f"{label}: {usage.free / 1024**3:.1f} GB / {usage.total / 1024**3:.1f} GB"


class ArchiveBot(commands.Bot):
    def __init__(self, config: Config, db: ArchiveDB, archiver: Archiver) -> None:
        super().__init__(command_prefix="!", intents=discord.Intents.none())
        self.config = config
        self.db = db
        self.archiver = archiver
        self.archiver.on_alert = self.send_alert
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

    async def close(self) -> None:
        self.maintenance.cancel()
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


def create_bot(config: Config, db: ArchiveDB, archiver: Archiver) -> ArchiveBot:
    bot = ArchiveBot(config, db, archiver)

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

    @bot.tree.command(name="status", description="서버와 아카이빙 상태를 확인합니다")
    async def status(interaction: discord.Interaction) -> None:
        if not await authorized(interaction):
            return
        counts = db.counts_by_status()
        metrics = collect_system_metrics()
        recent = db.recent(4)
        lines = [
            format_disk_usage("임시 드라이브 여유", config.work_dir),
            format_disk_usage("보관 드라이브 여유", config.archive_dir),
            (
                f"상태: 진행 {counts.get('downloading', 0)} · 대기 {counts.get('queued', 0)} · "
                f"완료 {counts.get('completed', 0)} · 실패 {counts.get('failed', 0)} · "
                f"영구실패 {counts.get('permanent_failed', 0)} · 건너뜀 {counts.get('skipped', 0)}"
            ),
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
        lines.extend(f"최근: [{row['status']}] {row['title']}" for row in recent)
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
            bot.schedule_task(archiver.process_queue(limit=1))
            await interaction.followup.send(f"대기열에 추가했습니다: `{video_id}` (즉시 처리 예약)", ephemeral=True)
        except Exception as exc:
            await interaction.followup.send(f"요청 실패: {exc}", ephemeral=True)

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

    return bot
