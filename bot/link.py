"""Print a one-time link that connects the owner's Telegram chat to Chiefly.

    uv run python -m bot.link

Open the printed link on the phone or computer where you use Telegram and press
Start. The link works once, for 10 minutes. Running this again makes a new link;
using it moves Chiefly to the new chat.
"""

import argparse

from sqlalchemy import select
from telegram import Bot

from bot.access import LINK_VALID_MINUTES, new_link_token
from core.settings import get_settings
from db.models import Owner
from db.session import get_engine, get_sessionmaker, run


async def main(owner_id: int | None) -> None:
    settings = get_settings()
    if settings.telegram_bot_token is None:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set in .env.")
    async with Bot(settings.telegram_bot_token.get_secret_value()) as bot:
        username = (await bot.get_me()).username
    async with get_sessionmaker()() as session, session.begin():
        query = select(Owner).order_by(Owner.id).limit(1)
        if owner_id is not None:
            query = select(Owner).where(Owner.id == owner_id)
        owner = await session.scalar(query)
        if owner is None:
            raise SystemExit("No owner found. Seed the database first: uv run python -m db.seed")
        token = await new_link_token(session, owner.id)
        name = owner.name
    await get_engine().dispose()
    print(f"Link for {name} (valid {LINK_VALID_MINUTES} minutes, works once):")
    print(f"https://t.me/{username}?start={token}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Link a Telegram chat to Chiefly.")
    parser.add_argument("--owner-id", type=int, help="which owner (default: the first one)")
    args = parser.parse_args()
    run(main(args.owner_id))
