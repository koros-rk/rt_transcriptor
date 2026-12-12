"""rt-bot: long polling, one instance. Settings (environment):

  TG_BOT_TOKEN    from @BotFather
  RT_SERVER_URL   rt-server, e.g. http://rt-server.railway.internal:8080
  RT_BOT_KEY      the same value as in rt-server
  RT_PUBLIC_URL   the server's public address (shown in the extension instructions)
  RT_EXTENSION_DIR  folder with the packed extension; BOT_TZ (Europe/Kyiv)
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import time
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.types import BotCommand, LinkPreviewOptions

from . import events, handlers
from .api import Api
from .texts import Words

COMMANDS = [("start", "Меню"), ("records", "Мої записи"), ("extension", "Розширення для браузера"),
            ("account", "Логін і пароль"), ("help", "Довідка")]


def dispatcher(app: handlers.App) -> Dispatcher:
    dp = Dispatcher(app=app)
    dp.include_router(handlers.router)
    return dp


async def serve(token: str) -> None:
    app = handlers.App(api=Api(os.environ["RT_SERVER_URL"], os.environ["RT_BOT_KEY"]), words=Words(os.environ.get("BOT_TZ", "Europe/Kyiv")),
                       server=os.environ.get("RT_PUBLIC_URL", ""), extension=Path(os.environ.get("RT_EXTENSION_DIR", "/opt/rt/extension")))
    bot = Bot(token, default=DefaultBotProperties(parse_mode="HTML", link_preview=LinkPreviewOptions(is_disabled=True)))
    dp = dispatcher(app)
    await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in COMMANDS])
    await bot.delete_webhook()
    task = asyncio.create_task(events.run(bot, app))
    try:
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        task.cancel()
        await app.api.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its lines carry recording ids
    if missing := [k for k in ("TG_BOT_TOKEN", "RT_SERVER_URL", "RT_BOT_KEY") if not os.environ.get(k)]:
        print(f"rt-bot: waiting, not set: {', '.join(missing)}", flush=True)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # as PID 1 it would be ignored
        while True:  # a new variable starts a new deployment; exiting would only loop
            time.sleep(3600)
    asyncio.run(serve(os.environ["TG_BOT_TOKEN"].strip()))


if __name__ == "__main__":
    main()
