from __future__ import annotations

import asyncio
import logging
import os

from .archiver import Archiver, StorageUnavailableError, ensure_storage_ready
from .bot import create_bot
from .config import Config
from .database import ArchiveDB
from .live import LiveManager
from .mail_relay import MailRelay, load_mail_relay_config
from .x_space import XSpaceManager

log = logging.getLogger(__name__)


async def _run_mail_relay_only(mail_relay: MailRelay, interval_minutes: int) -> None:
    interval_seconds = max(60, interval_minutes * 60)
    log.info("Running in mail-relay-only mode (interval=%dm, %s)", interval_minutes, mail_relay.status_summary())
    while True:
        results = await mail_relay.sync_async()
        if results:
            log.info("Mail relay cycle completed: %s", results)
        await asyncio.sleep(interval_seconds)


async def _run_x_spaces_only(x_space_manager: XSpaceManager) -> None:
    log.info("Running X Spaces monitor loop (%s)", x_space_manager.status_summary())
    try:
        while True:
            await x_space_manager.tick()
            await asyncio.sleep(10)
    finally:
        await x_space_manager.stop_all()


async def _run_headless(
    mail_relay: MailRelay | None,
    x_space_manager: XSpaceManager | None,
    interval_minutes: int,
) -> None:
    coros = []
    if mail_relay is not None:
        coros.append(_run_mail_relay_only(mail_relay, interval_minutes))
    if x_space_manager is not None:
        coros.append(_run_x_spaces_only(x_space_manager))
    await asyncio.gather(*coros)


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = Config.from_env()
    discord_configured = bool(config.token and config.allowed_user_ids)
    if not discord_configured and not config.mail_relay_enabled and not config.enable_x_spaces:
        if not config.allowed_user_ids:
            raise SystemExit("DISCORD_ALLOWED_USER_IDS에 본인 Discord 숫자 ID를 설정해야 합니다.")
        raise SystemExit("DISCORD_TOKEN을 .env에 설정해야 합니다.")

    db = ArchiveDB(config.database_path)

    if db.has_saved_x_space_targets():
        saved_urls, saved_accounts = db.load_x_space_targets()
        object.__setattr__(config, "x_space_urls", saved_urls)
        object.__setattr__(config, "x_space_accounts", saved_accounts)
    elif config.x_space_urls or config.x_space_accounts:
        db.save_x_space_targets(config.x_space_urls, config.x_space_accounts)

    mail_relay: MailRelay | None = None
    if config.mail_relay_enabled:
        if config.mail_relay_config_path is None:
            log.warning("MAIL_RELAY_ENABLED=true 이지만 MAIL_RELAY_CONFIG 경로가 비어 있습니다.")
        else:
            try:
                relay_config = load_mail_relay_config(config.mail_relay_config_path)
                mail_relay = MailRelay(relay_config, db)
                log.info("Mail relay enabled with %d source(s)", len(relay_config.sources))
            except Exception as exc:
                log.warning("Failed to load mail relay config (%s); continuing without mail relay", exc)

    archiver = Archiver(config, db)
    x_space_manager = XSpaceManager(config, db, archiver)

    if not discord_configured:
        active_x_spaces = x_space_manager if config.enable_x_spaces else None
        if mail_relay is None and active_x_spaces is None:
            raise SystemExit(
                "Discord 설정이 없고 메일 릴레이/X 스페이스도 활성화되지 않았습니다. 설정을 확인하세요."
            )
        if active_x_spaces is None and mail_relay is not None:
            log.warning(
                "Discord 설정(DISCORD_TOKEN/DISCORD_ALLOWED_USER_IDS)이 비어 있어 메일 릴레이 단독 모드로 실행합니다."
            )
            try:
                asyncio.run(_run_mail_relay_only(mail_relay, config.mail_poll_interval_minutes))
            except KeyboardInterrupt:
                log.info("Mail-relay-only mode stopped.")
            return
        log.warning("Discord 설정이 비어 있어 단독 백그라운드 모드로 실행합니다.")
        try:
            asyncio.run(_run_headless(mail_relay, active_x_spaces, config.mail_poll_interval_minutes))
        except KeyboardInterrupt:
            log.info("Headless mode stopped.")
        return

    for label, path, sentinel in (
        ("WORK_DIR", config.work_dir, config.work_mount_sentinel),
        ("ARCHIVE_DIR", config.archive_dir, config.archive_mount_sentinel),
    ):
        try:
            ensure_storage_ready(
                path,
                require_mount=config.require_mount_check,
                sentinel_name=sentinel,
            )
        except StorageUnavailableError as exc:
            log.warning("%s not ready at startup: %s", label, exc)

    if db.has_saved_channels():
        saved_channels, saved_owners = db.load_channels()
        object.__setattr__(config, "channels", saved_channels)
        object.__setattr__(config, "owner_channels", saved_owners)
    elif config.channels:
        db.save_channels(config.channels, config.owner_channels)

    if not config.channels:
        log.warning("YOUTUBE_CHANNELS가 비어 있습니다. Discord /channel_add 명령으로 채널을 추가하세요.")

    if db.has_setting("keywords"):
        saved_keywords = db.get_setting("keywords")
        object.__setattr__(config, "keywords", tuple(value for value in saved_keywords.split(",") if value))
    elif config.keywords:
        db.set_setting("keywords", ",".join(config.keywords))

    live_manager = LiveManager(config, db, archiver)

    bot = create_bot(
        config,
        db,
        archiver,
        live_manager=live_manager,
        mail_relay=mail_relay,
        x_space_manager=x_space_manager,
    )
    bot.run(config.token, log_handler=None)


if __name__ == "__main__":
    main()
