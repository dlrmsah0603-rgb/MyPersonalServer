from __future__ import annotations

import logging
import os

from .archiver import Archiver
from .bot import create_bot
from .config import Config
from .database import ArchiveDB


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config = Config.from_env()
    if not config.channels:
        raise SystemExit("YOUTUBE_CHANNELS를 .env에 설정해야 합니다.")
    if not config.allowed_user_ids:
        raise SystemExit("DISCORD_ALLOWED_USER_IDS에 본인 Discord 숫자 ID를 설정해야 합니다.")
    if not config.token:
        raise SystemExit("DISCORD_TOKEN을 .env에 설정해야 합니다.")
    config.work_dir.mkdir(parents=True, exist_ok=True)
    config.archive_dir.mkdir(parents=True, exist_ok=True)
    db = ArchiveDB(config.database_path)
    saved_keywords = db.get_setting("keywords")
    if saved_keywords:
        object.__setattr__(config, "keywords", tuple(value for value in saved_keywords.split(",") if value))
    elif config.keywords:
        db.set_setting("keywords", ",".join(config.keywords))
    archiver = Archiver(config, db)
    bot = create_bot(config, db, archiver)
    bot.run(config.token, log_handler=None)


if __name__ == "__main__":
    main()
