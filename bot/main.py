import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.types import BotCommand

from .config import load_config
from .handler import ArchiveBot
from .r2 import R2
from .store import Store


async def run():
    cfg = load_config()
    logging.basicConfig(
        level=cfg.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("r2-archive-bot")

    session = (
        AiohttpSession(api=TelegramAPIServer.from_base(cfg.bot_api_base))
        if cfg.bot_api_base
        else AiohttpSession()
    )
    bot = Bot(cfg.bot_token, session=session)
    r2 = R2(cfg.r2_account_id, cfg.r2_access_key, cfg.r2_secret_key, cfg.r2_bucket, cfg.r2_prefix)
    store = Store(cfg.db_path)
    app = ArchiveBot(bot, cfg, r2, store)

    dp = Dispatcher()
    dp.include_router(app.router)

    me = await bot.get_me()
    log.info("机器人 @%s 已启动，监听中…", me.username)

    # 设置命令菜单（私聊里点「/」或左侧菜单能看到）
    await bot.set_my_commands([
        BotCommand(command="start", description="开始 / 查看用法"),
        BotCommand(command="help", description="查看用法说明"),
        BotCommand(command="id", description="查看我的 Telegram ID"),
    ])

    if not cfg.bot_api_base:
        log.info("当前用官方 Bot API：单个文件下载上限 20MB；如需大文件请配置 BOT_API_BASE")

    await bot.delete_webhook(drop_pending_updates=True)
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()
        store.close()


def main():
    try:
        asyncio.run(run())
    except (KeyboardInterrupt, SystemExit):
        pass


if __name__ == "__main__":
    main()
