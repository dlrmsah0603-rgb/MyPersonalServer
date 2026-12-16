from __future__ import annotations

import asyncio
import logging
import shutil
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .archiver import Archiver
from .config import Config
from .database import ArchiveDB

log = logging.getLogger(__name__)


class ArchiveBot(commands.Bot):
    def __init__(self, config: Config, db: ArchiveDB, archiver: Archiver) -> None:
        super().__init__(command_prefix="!", intents=discord.Intents.none())
        self.config, self.db, self.archiver = config, db, archiver

    async def setup_hook(self) -> None:
        self.maintenance.change_interval(minutes=self.config.poll_interval_minutes)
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
            now = time.time()
            last = float(self.db.get_setting("last_update_epoch", "0") or 0)
            interval = self.config.update_interval_hours * 3600
            if now - last >= interval and not self.db.active():
                result = await self.archiver.update_ytdlp()
                self.db.set_setting("last_update_epoch", str(now))
                self.db.set_setting("last_update_result", result)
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

    @bot.tree.command(name="status", description="서버와 아카이빙 상태를 확인합니다")
    async def status(interaction: discord.Interaction) -> None:
        if not await authorized(interaction): return
        work = shutil.disk_usage(config.work_dir)
        archive = shutil.disk_usage(config.archive_dir)
        recent = db.recent(4)
        lines = [
            f"임시 드라이브 여유: {work.free / 1024**3:.1f} GB / {work.total / 1024**3:.1f} GB",
            f"보관 드라이브 여유: {archive.free / 1024**3:.1f} GB / {archive.total / 1024**3:.1f} GB",
            f"진행 중: {db.active()}건 · 쿠키: {archiver.cookie_status()}",
            f"yt-dlp 업데이트: {db.get_setting('last_update_result', '기록 없음')}",
        ]
        lines.extend(f"최근: [{row['status']}] {row['title']}" for row in recent)
        if archiver.last_error: lines.append(f"최근 오류: {archiver.last_error}")
        await respond(interaction, "\n".join(lines))

    @bot.tree.command(name="download", description="영상 URL을 수동 다운로드 대기열에 추가합니다")
    @app_commands.describe(url="공개 또는 계정 인증이 필요한 YouTube 영상 URL")
    async def download(interaction: discord.Interaction, url: str) -> None:
        if not await authorized(interaction): return
        if "youtube.com/" not in url and "youtu.be/" not in url:
            await respond(interaction, "YouTube 영상 URL만 지원합니다."); return
        await interaction.response.defer(ephemeral=True)
        try:
            import re
            match = re.search(r"(?:v=|youtu\.be/|shorts/|live/)([A-Za-z0-9_-]{11})", url)
            if not match: raise ValueError("영상 ID를 확인할 수 없습니다")
            video_id = match.group(1)
            if db.seen(video_id):
                await interaction.followup.send("이미 처리된 영상입니다.", ephemeral=True); return
            db.record(video_id, video_id, "manual", "queued")
            await interaction.followup.send(f"대기열에 추가했습니다: `{video_id}`", ephemeral=True)
        except Exception as exc:
            await interaction.followup.send(f"요청 실패: {exc}", ephemeral=True)

    @bot.tree.command(name="keywords", description="타 채널 아카이빙 키워드를 봅니다")
    async def keywords(interaction: discord.Interaction) -> None:
        if not await authorized(interaction): return
        stored = db.get_setting("keywords", ",".join(config.keywords))
        await respond(interaction, f"대상 키워드: {stored or '(없음 — 타 채널 영상은 모두 건너뜀)'}")

    @bot.tree.command(name="keyword_add", description="타 채널 필터 키워드를 추가합니다")
    async def keyword_add(interaction: discord.Interaction, keyword: str) -> None:
        if not await authorized(interaction): return
        values = [x for x in db.get_setting("keywords", ",".join(config.keywords)).split(",") if x]
        if keyword.casefold() not in {x.casefold() for x in values}: values.append(keyword.strip())
        db.set_setting("keywords", ",".join(values))
        # Config is immutable; update the active matcher for immediate effect.
        object.__setattr__(config, "keywords", tuple(values))
        await respond(interaction, f"추가했습니다. 현재 키워드: {', '.join(values)}")

    @bot.tree.command(name="cookie_status", description="인증 쿠키 파일 설정 상태를 확인합니다")
    async def cookie_status(interaction: discord.Interaction) -> None:
        if not await authorized(interaction): return
        await respond(interaction, f"쿠키 상태: {archiver.cookie_status()}\n파일 경로는 채팅에 표시하지 않습니다.")

    return bot
