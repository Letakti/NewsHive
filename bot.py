import asyncio
import os
import tempfile
from aiogram import Bot, Dispatcher
from aiogram import types
from handlers import router
from config import TOKEN
from logger import logger  # Логирование
from parser import send_auto_news
from startup_lock import StartupLock
from storage.db import init_db
from debug_panel import start_debug_web_panel

async def auto_update_news():
    while True:
        logger.info("Автообновление новостей...")
        # Здесь код обновления данных
        await asyncio.sleep(3600)  # Каждый час

BOT_USERNAME = "newshiverubot"
LOCK_PATH = os.getenv("POLLING_LOCK_PATH") or os.path.join(
    tempfile.gettempdir(), "newshive_polling.lock"
)


async def main():
    lock = StartupLock(path=LOCK_PATH)
    if not lock.acquire():
        logger.error("❌ Polling lock already acquired. Another bot process is running; exiting.")
        return

    bot = None
    debug_panel_runner = None
    try:
        await init_db()

        bot = Bot(token=TOKEN)
        dp = Dispatcher()

        dp.include_router(router)  # Подключаем обработчики
        # Регистрация команд
        commands = [
            types.BotCommand(command="start", description="Запустить бота"),
            types.BotCommand(command="help", description="Помощь"),
            types.BotCommand(command="top", description="Основные новости"),
            types.BotCommand(command="sources", description="Управление источниками"),
            types.BotCommand(command="news", description="Случайные новости"),
            types.BotCommand(command="saved", description="Сохранённые новости"),
            types.BotCommand(command="morning", description="Утренняя сводка"),
            types.BotCommand(command="follow", description="Следить за словом"),
            types.BotCommand(command="unfollow", description="Убрать подписку на слово"),
            types.BotCommand(command="mute", description="Скрыть слово из рассылки"),
            types.BotCommand(command="unmute", description="Вернуть слово"),
            types.BotCommand(command="follows", description="Подписки и стоп-слова"),
        ]
        me = await bot.get_me()
        if (me.username or "").lower() != BOT_USERNAME:
            logger.error(f"❌ Invalid bot token: expected @{BOT_USERNAME}, got @{me.username}. Exiting.")
            return

        await bot.set_my_commands(commands)
        logger.info("🔹 Disabling webhook before polling to avoid mixed mode.")
        await bot.delete_webhook(drop_pending_updates=True)

        debug_panel_runner = await start_debug_web_panel(
            lock_path=LOCK_PATH, bot_username=BOT_USERNAME, bot=bot
        )

        asyncio.create_task(send_auto_news(bot))

        logger.info("🔹 Бот запущен.")
        await dp.start_polling(bot)
    except Exception as e:
        logger.error(f"❌ Ошибка в работе бота: {e}", exc_info=True)
    finally:
        if debug_panel_runner is not None:
            await debug_panel_runner.cleanup()
        if bot is not None:
            await bot.session.close()
        lock.release()
        logger.info("✅ Бот успешно завершил работу.")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.warning("❌ Бот принудительно завершен.")
