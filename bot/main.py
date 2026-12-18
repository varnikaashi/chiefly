"""The Telegram bot process: long polling, the agent loop, and (from Milestone 5) the executor.

Run it (the MCP servers must be running too: `uv run python -m servers.all`):

    uv run python -m bot.main

Updates are handled one at a time, in order, so a chat's history never gets mixed up.
While Chiefly thinks, the chat shows "typing...".
"""

import asyncio
import contextlib
import logging

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from agent.config import get_config
from agent.llm import get_llm
from agent.loop import Agent
from agent.mcp_client import server_urls
from bot.handlers import Bot, split_for_telegram
from core.settings import get_settings
from db.session import get_engine, get_sessionmaker, run

logger = logging.getLogger("chiefly.bot")


def quiet_logs() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # The HTTP library logs every request URL, and Telegram URLs contain the bot
    # token. Keep those lines out of the logs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING)


async def keep_typing(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Telegram shows "typing..." for about 5 seconds, so repeat it until cancelled."""
    if update.effective_chat is None:
        return
    while True:
        with contextlib.suppress(Exception):
            await context.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
        await asyncio.sleep(4)


async def send(update: Update, reply: str | None) -> None:
    if reply is None or update.effective_message is None:
        return  # silence: a chat that isn't linked
    for part in split_for_telegram(reply):
        await update.effective_message.reply_text(part)


def build_application(bot: Bot, token: str) -> Application:  # type: ignore[type-arg]
    application = Application.builder().token(token).concurrent_updates(False).build()

    async def on_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat is None:
            return
        token_arg = context.args[0] if context.args else None
        await send(update, await bot.start(update.effective_chat.id, token_arg))

    async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat is None or update.effective_message is None:
            return
        typing = asyncio.create_task(keep_typing(update, context))
        try:
            reply = await bot.text(update.effective_chat.id, update.effective_message.text or "")
        finally:
            typing.cancel()
        await send(update, reply)

    async def on_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat is None or update.effective_message is None:
            return
        word = (update.effective_message.text or "/").split()[0][1:].split("@")[0].lower()
        await send(update, await bot.command(update.effective_chat.id, word))

    async def on_other(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat is None:
            return
        await send(update, await bot.other(update.effective_chat.id))

    async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        # Never log the update itself (it holds message text); only the error type.
        logger.error("Error while handling an update: %s", type(context.error).__name__)
        if isinstance(update, Update) and update.effective_message is not None:
            with contextlib.suppress(Exception):
                await update.effective_message.reply_text(
                    "Something went wrong on my side. Please try again in a minute."
                )

    application.add_handler(CommandHandler("start", on_start))
    application.add_handler(MessageHandler(filters.COMMAND, on_command))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    application.add_handler(MessageHandler(filters.ALL, on_other))
    application.add_error_handler(on_error)
    return application


async def main() -> None:
    quiet_logs()
    settings = get_settings()
    if settings.telegram_bot_token is None:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set in .env.")
    config = get_config()
    sessions = get_sessionmaker()
    agent = Agent(sessions, get_llm(config), server_urls(), config)
    bot = Bot(sessions, agent.handle)
    application = build_application(bot, settings.telegram_bot_token.get_secret_value())
    async with application:
        await application.start()
        assert application.updater is not None  # noqa: S101  # always set when built with a token
        await application.updater.start_polling()
        me = await application.bot.get_me()
        logger.info(
            "Chiefly is listening as @%s (model %s). Ctrl+C stops it.",
            me.username,
            config.main_model,
        )
        try:
            await asyncio.Event().wait()  # until Ctrl+C
        finally:
            await application.updater.stop()
            await application.stop()
            await get_engine().dispose()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        run(main())
