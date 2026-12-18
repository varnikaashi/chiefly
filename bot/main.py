"""The Telegram bot process: long polling, the agent loop, approval cards and the executor.

Run it (the MCP servers must be running too: `uv run python -m servers.all`):

    uv run python -m bot.main

Updates are handled one at a time, in order, so a chat's history never gets mixed up
and two taps on Approve are handled one after the other (the executor sends once).
While Chiefly thinks, the chat shows "typing...".

Approval cards: every pending approval without a card gets one, right after each
message, at start-up, and every 30 seconds (so a card that could not be sent,
e.g. while Telegram was unreachable, is sent later). On start-up, approvals left
"sending" by a crash are finished first, without ever sending twice.
"""

import asyncio
import contextlib
import logging

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from agent.config import get_config
from agent.llm import ToolCall, get_llm
from agent.loop import Agent
from agent.mcp_client import Toolbox, server_urls
from bot.cards import APPROVE, EDIT, REJECT, Card, button_data, load_card, unsent_cards
from bot.handlers import Bot, Remember, Reply, split_for_telegram
from core.settings import get_settings
from db.models import Approval
from db.session import get_engine, get_sessionmaker, run
from executor.executor import Executor
from integrations.providers import get_calendar_provider, get_mail_provider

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


BUTTONS = ((APPROVE, "✅ Approve"), (EDIT, "✏️ Edit"), (REJECT, "❌ Reject"))


def keyboard(card: Card) -> InlineKeyboardMarkup | None:
    if not card.buttons:
        return None
    row = [
        InlineKeyboardButton(label, callback_data=button_data(action, card.approval_id))
        for action, label in BUTTONS
    ]
    return InlineKeyboardMarkup([row])


class Cards:
    """Sends and redraws approval cards. One at a time, so a card is never sent twice."""

    def __init__(self, application: Application) -> None:  # type: ignore[type-arg]
        self._app = application
        self._sessions = get_sessionmaker()
        self._expiry = get_settings().approval_expiry_hours
        self._lock = asyncio.Lock()

    async def send(self, approval_id: int) -> None:
        """Send the card as a new message (also used by /pending) and remember its message."""
        async with self._lock:
            async with self._sessions() as session:
                card = await load_card(session, approval_id, self._expiry)
            if card is None or card.chat_id is None:
                return
            for part in card.before:
                await self._app.bot.send_message(card.chat_id, part)
            message = await self._app.bot.send_message(
                card.chat_id, card.text, parse_mode=ParseMode.HTML, reply_markup=keyboard(card)
            )
            async with self._sessions() as session, session.begin():
                approval = await session.get(Approval, approval_id)
                if approval is not None:
                    approval.telegram_message_id = message.message_id

    async def refresh(self, approval_id: int, status_line: str | None = None) -> None:
        """Redraw an existing card from the database (state line, buttons gone once decided)."""
        async with self._sessions() as session:
            card = await load_card(session, approval_id, self._expiry, status_line)
        if card is None or card.chat_id is None or card.message_id is None:
            return
        try:
            await self._app.bot.edit_message_text(
                card.text,
                chat_id=card.chat_id,
                message_id=card.message_id,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard(card),
            )
        except BadRequest as error:
            if "not modified" not in str(error).lower():
                logger.warning("Approval #%d: the card could not be redrawn.", approval_id)
        except TelegramError:
            logger.warning("Approval #%d: the card could not be redrawn.", approval_id)

    async def note(self, approval_id: int, text: str) -> None:
        """A plain message to the owner of this approval."""
        async with self._sessions() as session:
            card = await load_card(session, approval_id, self._expiry)
        if card is not None and card.chat_id is not None:
            try:
                await self._app.bot.send_message(card.chat_id, text)
            except TelegramError:
                logger.warning("Approval #%d: a note could not be sent to Telegram.", approval_id)

    async def send_unsent(self) -> None:
        async with self._sessions() as session:
            waiting = await unsent_cards(session)
        for approval_id in waiting:
            try:
                await self.send(approval_id)
            except TelegramError:
                logger.warning("Approval #%d: card not sent yet; will try again.", approval_id)
                return

    async def sweep_forever(self, seconds: int) -> None:
        while True:
            await asyncio.sleep(seconds)
            with contextlib.suppress(Exception):
                await self.send_unsent()


async def send_text(update: Update, text: str | None) -> None:
    if text is None or update.effective_message is None:
        return  # silence: a chat that isn't linked
    for part in split_for_telegram(text):
        await update.effective_message.reply_text(part)


async def deliver(update: Update, cards: Cards, reply: Reply | None) -> None:
    """Send everything a Reply asks for, in a sensible order."""
    if reply is None:
        return
    await send_text(update, reply.text)
    for approval_id in reply.refresh:
        await cards.refresh(approval_id)
    for approval_id in reply.cards:
        await cards.send(approval_id)
    if reply.prompt is not None and update.effective_message is not None:
        await update.effective_message.reply_text(
            reply.prompt, reply_markup=ForceReply(input_field_placeholder="Type your answer")
        )


def build_application(bot: Bot, token: str) -> tuple[Application, Cards]:  # type: ignore[type-arg]
    application = Application.builder().token(token).concurrent_updates(False).build()
    cards = Cards(application)

    async def retrying(approval_id: int) -> None:
        await cards.refresh(approval_id, "⏳ <b>Retrying...</b>")

    bot.on_retry = retrying

    async def on_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat is None:
            return
        token_arg = context.args[0] if context.args else None
        await send_text(update, await bot.start(update.effective_chat.id, token_arg))

    async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        if update.effective_chat is None or message is None:
            return
        chat_id, text = update.effective_chat.id, message.text or ""
        typing = asyncio.create_task(keep_typing(update, context))
        try:
            question = message.reply_to_message
            if (
                question is not None
                and question.from_user is not None
                and question.from_user.id == context.bot.id
            ):
                reply = await bot.reply_to(chat_id, question.text or "", text)
            else:
                answer = await bot.text(chat_id, text)
                reply = None if answer is None else Reply(answer)
        finally:
            typing.cancel()
        await deliver(update, cards, reply)
        await cards.send_unsent()  # anything the agent just proposed

    async def on_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat is None or update.effective_message is None:
            return
        word = (update.effective_message.text or "/").split()[0][1:].split("@")[0].lower()
        await deliver(update, cards, await bot.command(update.effective_chat.id, word))

    async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if query is None or query.message is None:
            return
        reply = await bot.tap(query.message.chat.id, query.data or "")
        with contextlib.suppress(TelegramError):
            # Strangers get nothing at all; the owner sees a short note on the tap.
            await query.answer(reply.toast if reply is not None else None)
        await deliver(update, cards, reply)

    async def on_other(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat is None:
            return
        await send_text(update, await bot.other(update.effective_chat.id))

    async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        # Never log the update itself (it holds message text); only the error type.
        logger.error("Error while handling an update: %s", type(context.error).__name__)
        if isinstance(update, Update) and update.effective_message is not None:
            with contextlib.suppress(Exception):
                await update.effective_message.reply_text(
                    "Something went wrong on my side. Please try again in a minute."
                )

    application.add_handler(CommandHandler("start", on_start))
    application.add_handler(CallbackQueryHandler(on_button))
    application.add_handler(MessageHandler(filters.COMMAND, on_command))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    application.add_handler(MessageHandler(filters.ALL, on_other))
    application.add_error_handler(on_error)
    return application, cards


def make_remember(max_chars: int) -> Remember:
    """Save a rejection reason through the People server's `remember` tool (with its checks)."""

    async def remember(owner_id: int, text: str) -> tuple[bool, str]:
        people = {"people": server_urls()["people"]}
        async with Toolbox(people, max_chars) as toolbox:
            call = ToolCall("reject-reason", "remember", {"kind": "preference", "text": text})
            result = await toolbox.call(call, owner_id)
        return not result.is_error, result.text

    return remember


async def recover_on_start(executor: Executor, cards: Cards) -> None:
    """Finish approvals a crash left half-sent, and tell the owner under the card."""
    for outcome in await executor.recover():
        await cards.refresh(outcome.approval_id)
        await cards.note(outcome.approval_id, f"Approval #{outcome.approval_id}: {outcome.message}")


async def main() -> None:
    quiet_logs()
    settings = get_settings()
    if settings.telegram_bot_token is None:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set in .env.")
    config = get_config()
    sessions = get_sessionmaker()
    agent = Agent(sessions, get_llm(config), server_urls(), config)
    executor = Executor(sessions, get_mail_provider(sessions), get_calendar_provider(sessions))
    bot = Bot(
        sessions,
        agent.handle,
        executor,
        make_remember(config.limits.tool_result_max_chars),
    )
    application, cards = build_application(bot, settings.telegram_bot_token.get_secret_value())
    async with application:
        await recover_on_start(executor, cards)
        await cards.send_unsent()
        await application.start()
        assert application.updater is not None  # noqa: S101  # always set when built with a token
        await application.updater.start_polling()
        sweeper = asyncio.create_task(cards.sweep_forever(settings.card_sweep_seconds))
        me = await application.bot.get_me()
        logger.info(
            "Chiefly is listening as @%s (model %s). Ctrl+C stops it.",
            me.username,
            config.main_model,
        )
        try:
            await asyncio.Event().wait()  # until Ctrl+C
        finally:
            sweeper.cancel()
            await application.updater.stop()
            await application.stop()
            await get_engine().dispose()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        run(main())
