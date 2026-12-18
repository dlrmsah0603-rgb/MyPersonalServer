from __future__ import annotations

import logging
import os

from .archiver import Archiver, StorageUnavailableError, ensure_storage_ready
from .bot import create_bot
from .config import Config
from .database import ArchiveDB

log = logging.getLogger(__name__)


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = Config.from_env()
    if not config.channels:
        raise SystemExit("YOUTUBE_CHANNELS를 .env에 설정해야 합니다.")
    if not config.allowed_user_ids:
        raise SystemExit("DISCORD_ALLOWED_USER_IDS에 본인 Discord 숫자 ID를 설정해야 합니다.")
    if not config.token:
        raise SystemExit("DISCORD_TOKEN을 .env에 설정해야 합니다.")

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

    db = ArchiveDB(config.database_path)
    if db.has_setting("keywords"):
        saved_keywords = db.get_setting("keywords")
        object.__setattr__(config, "keywords", tuple(value for value in saved_keywords.split(",") if value))
    elif config.keywords:
        db.set_setting("keywords", ",".join(config.keywords))

    archiver = Archiver(config, db)
    bot = create_bot(config, db, archiver)
    bot.run(config.token, log_handler=None)


if __name__ == "__main__":
    main()
