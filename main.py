import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.fsm.storage.memory import MemoryStorage

import config
from catalog.db import init_db
from storage.files import ensure_dirs
from bot.handlers import user, admin
from adapters.max_bot import MaxBot

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("adapters.max_bot").setLevel(logging.DEBUG)


async def run_telegram() -> None:
    token = config.require_bot_token()
    if config.PROXY_URL:
        session = AiohttpSession(proxy=config.PROXY_URL)
        bot = Bot(token=token, session=session)
        logging.info("Telegram: using configured proxy")
    else:
        bot = Bot(token=token)

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(admin.router)
    dp.include_router(user.router)

    logging.info("Telegram bot started")
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


async def run_max() -> None:
    if not config.MAX_BOT_TOKEN:
        logging.info("Max bot: token not set, skipping")
        return
    max_bot = MaxBot(token=config.MAX_BOT_TOKEN)
    await max_bot.run()


async def main() -> None:
    config.require_bot_token()
    init_db()
    ensure_dirs()
    logging.info("Ideco Artifact Bot started")
    await asyncio.gather(
        run_telegram(),
        run_max(),
    )


if __name__ == "__main__":
    asyncio.run(main())
