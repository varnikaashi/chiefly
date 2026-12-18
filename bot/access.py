"""Who may talk to Chiefly on Telegram: only the owner's linked chat.

Linking: `uv run python -m bot.link` makes a one-time link t.me/<bot>?start=<token>,
valid 10 minutes. Opening it sends "/start <token>" from the owner's Telegram;
the bot checks the token and stores that chat's ID on the owner.

After that the bot answers ONLY that chat. Every other chat gets no reply at all
(not even "go away", which would confirm the bot exists and works), and each
attempt is written to the audit log: which chat, and what kind of update, but
never the text itself.
"""

import hashlib
import secrets
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core import clock
from db.models import AuditLog, Owner, TelegramLinkToken

LINK_VALID_MINUTES = 10


def hash_token(token: str) -> str:
    """Only this hash is stored: a database leak can't be used to link a stranger's chat."""
    return hashlib.sha256(token.encode()).hexdigest()


async def new_link_token(session: AsyncSession, owner_id: int) -> str:
    """A fresh one-time token (URL-safe; Telegram allows up to 64 characters)."""
    token = secrets.token_urlsafe(24)
    now = clock.now()
    session.add(
        TelegramLinkToken(
            owner_id=owner_id,
            token_hash=hash_token(token),
            created_at=now,
            expires_at=now + timedelta(minutes=LINK_VALID_MINUTES),
        )
    )
    session.add(
        AuditLog(
            owner_id=owner_id,
            actor="owner",
            action="telegram_link_created",
            target=f"owner:{owner_id}",
            details={"valid_minutes": LINK_VALID_MINUTES},
            created_at=now,
        )
    )
    return token


async def link_chat(session: AsyncSession, token: str, chat_id: int) -> Owner | None:
    """Use a link token: the owner whose token it is, now linked to this chat; else None."""
    now = clock.now()
    row = await session.scalar(
        select(TelegramLinkToken)
        .where(TelegramLinkToken.token_hash == hash_token(token))
        .with_for_update()  # two /start with the same token: only one succeeds
    )
    if row is None or row.used_at is not None or row.expires_at <= now:
        return None
    owner = await session.get(Owner, row.owner_id)
    if owner is None:
        return None
    row.used_at = now
    previous = owner.telegram_chat_id
    owner.telegram_chat_id = chat_id  # a new link replaces the old chat
    session.add(
        AuditLog(
            owner_id=owner.id,
            actor="owner",
            action="telegram_linked",
            target=f"chat:{chat_id}",
            details={"replaced_chat": previous},
            created_at=now,
        )
    )
    return owner


async def owner_for_chat(session: AsyncSession, chat_id: int) -> Owner | None:
    return await session.scalar(select(Owner).where(Owner.telegram_chat_id == chat_id))


def ignored(chat_id: int, kind: str) -> AuditLog:
    """The audit entry for an update from a chat that isn't linked (no reply is sent)."""
    return AuditLog(
        owner_id=None,
        actor="system",
        action="telegram_ignored",
        target=f"chat:{chat_id}",
        details={"kind": kind},
        created_at=clock.now(),
    )
