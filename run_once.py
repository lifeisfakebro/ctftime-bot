"""
GitHub Actions runner.
Polls Telegram for ~RUN_SECONDS, handles messages/buttons, sends reminders, then exits.
The next scheduled run continues from the saved offset. State (sqlite DB + offset)
lives in ./state and is persisted between runs by actions/cache.
"""
import asyncio
import logging
import os
import time
from pathlib import Path
from types import SimpleNamespace

from telegram import Update
from telegram.ext import Application

import bot

RUN_SECONDS = int(os.getenv("RUN_SECONDS", "540"))
STATE_DIR = Path(os.getenv("STATE_DIR", "state"))
OFFSET_FILE = STATE_DIR / "offset.txt"
log = logging.getLogger("ctfbot.run_once")


def read_offset() -> int | None:
    try:
        return int(OFFSET_FILE.read_text().strip())
    except Exception:
        return None


async def run() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    bot.init_db()
    app = Application.builder().token(bot.TOKEN).job_queue(None).build()
    bot.register(app)
    await app.initialize()
    await app.bot.delete_webhook()
    await bot.post_init(app)

    ctx = SimpleNamespace(bot=app.bot)
    offset = read_offset()
    end = time.time() + RUN_SECONDS
    last_tick = 0.0
    try:
        while time.time() < end:
            if time.time() - last_tick >= 60:
                await bot.reminder_tick(ctx)
                last_tick = time.time()
            wait = int(min(25, max(1, end - time.time())))
            try:
                updates = await app.bot.get_updates(
                    offset=offset, timeout=wait, read_timeout=10,
                    allowed_updates=["message", "callback_query"],
                )
            except Exception:
                log.exception("getUpdates failed")
                await asyncio.sleep(3)
                continue
            for u in updates:
                offset = u.update_id + 1
                try:
                    await app.process_update(u)
                except Exception:
                    log.exception("update failed")
                OFFSET_FILE.write_text(str(offset))
    finally:
        await app.shutdown()


if __name__ == "__main__":
    asyncio.run(run())
