"""FakeMail: a pretend Gmail whose state lives in Postgres (fake_messages, fake_labels,
fake_drafts, fake_sent), so drafts, labels and "sent" emails survive restarts and can be
inspected with plain SQL.

Used in development (PROVIDER_MODE=fake), in tests, and later by AgentCI.
Every query is filtered by owner_id: one owner can never see another's mail.
"""

import secrets
from collections.abc import Collection
from datetime import datetime

from sqlalchemy import Exists, Select, and_, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core import clock
from db.models import FakeDraft, FakeLabel, FakeMessage, FakeSent, Owner
from integrations.errors import NotFoundError
from integrations.mail import EmailMessage, MailDraft


def _labels_of(owner_id: int, message_ids: list[str]) -> Select[str, str]:
    return select(FakeLabel.message_id, FakeLabel.label).where(
        FakeLabel.owner_id == owner_id, FakeLabel.message_id.in_(message_ids)
    )


def _has_label(owner_id: int, labels: Collection[str]) -> Exists:
    """SQL condition: the message carries any of `labels`."""
    return exists().where(
        FakeLabel.owner_id == owner_id,
        FakeLabel.message_id == FakeMessage.message_id,
        FakeLabel.label.in_(list(labels)),
    )


def _received(row: FakeMessage, labels: list[str]) -> EmailMessage:
    return EmailMessage(
        message_id=row.message_id,
        thread_id=row.thread_id,
        from_name=row.from_name,
        from_address=row.from_address,
        to=tuple(row.to_addresses),
        cc=tuple(row.cc_addresses),
        subject=row.subject,
        body=row.body,
        when=row.received_at,
        attachments=tuple(row.attachments),
        labels=tuple(sorted(labels)),
    )


def _sent(row: FakeSent, owner: Owner) -> EmailMessage:
    return EmailMessage(
        message_id=row.message_id,
        thread_id=row.thread_id,
        from_name=owner.name,
        from_address=owner.email,
        to=tuple(row.to_addresses),
        cc=tuple(row.cc_addresses),
        subject=row.subject,
        body=row.body,
        when=row.sent_at,
        from_owner=True,
    )


def _draft(row: FakeDraft) -> MailDraft:
    return MailDraft(
        draft_id=row.draft_id,
        thread_id=row.thread_id,
        to=tuple(row.to_addresses),
        cc=tuple(row.cc_addresses),
        subject=row.subject,
        body=row.body,
        created_at=row.created_at,
    )


class FakeMail:
    """The MailProvider interface, backed by the fake_* tables."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def _with_labels(
        self, session: AsyncSession, owner_id: int, rows: list[FakeMessage]
    ) -> list[EmailMessage]:
        labels: dict[str, list[str]] = {row.message_id: [] for row in rows}
        if rows:
            for message_id, label in await session.execute(_labels_of(owner_id, list(labels))):
                labels[message_id].append(label)
        return [_received(row, labels[row.message_id]) for row in rows]

    async def _owner(self, session: AsyncSession, owner_id: int) -> Owner:
        owner = await session.get(Owner, owner_id)
        if owner is None:
            raise NotFoundError(f"Owner {owner_id} does not exist.")
        return owner

    async def search(
        self,
        owner_id: int,
        *,
        since: datetime,
        query: str | None = None,
        label: str | None = None,
        exclude_labels: Collection[str] = (),
        limit: int = 20,
    ) -> list[EmailMessage]:
        statement = select(FakeMessage).where(
            FakeMessage.owner_id == owner_id, FakeMessage.received_at >= since
        )
        # Every word must appear somewhere in the sender, subject or body (case ignored).
        for word in (query or "").split():
            pattern = f"%{word}%"
            statement = statement.where(
                or_(
                    FakeMessage.from_name.ilike(pattern),
                    FakeMessage.from_address.ilike(pattern),
                    FakeMessage.subject.ilike(pattern),
                    FakeMessage.body.ilike(pattern),
                )
            )
        if label is not None:
            statement = statement.where(_has_label(owner_id, [label]))
        if exclude_labels:
            statement = statement.where(~_has_label(owner_id, exclude_labels))
        statement = statement.order_by(FakeMessage.received_at.desc(), FakeMessage.id.desc()).limit(
            limit
        )
        async with self._sessions() as session:
            rows = list((await session.scalars(statement)).all())
            return await self._with_labels(session, owner_id, rows)

    async def get_message(self, owner_id: int, message_id: str) -> EmailMessage:
        async with self._sessions() as session:
            row = await session.scalar(
                select(FakeMessage).where(
                    FakeMessage.owner_id == owner_id, FakeMessage.message_id == message_id
                )
            )
            if row is None:
                raise NotFoundError(f"No email {message_id} was found.")
            return (await self._with_labels(session, owner_id, [row]))[0]

    async def get_thread(self, owner_id: int, thread_id: str) -> list[EmailMessage]:
        async with self._sessions() as session:
            received = list(
                (
                    await session.scalars(
                        select(FakeMessage).where(
                            FakeMessage.owner_id == owner_id, FakeMessage.thread_id == thread_id
                        )
                    )
                ).all()
            )
            sent = (
                await session.scalars(
                    select(FakeSent).where(
                        FakeSent.owner_id == owner_id, FakeSent.thread_id == thread_id
                    )
                )
            ).all()
            if not received and not sent:
                raise NotFoundError(f"No email thread {thread_id} was found.")
            messages = await self._with_labels(session, owner_id, received)
            if sent:
                owner = await self._owner(session, owner_id)
                messages += [_sent(row, owner) for row in sent]
        return sorted(messages, key=lambda message: (message.when, message.message_id))

    async def add_label(self, owner_id: int, message_id: str, label: str) -> bool:
        async with self._sessions() as session, session.begin():
            known = await session.scalar(
                select(func.count()).where(
                    and_(FakeMessage.owner_id == owner_id, FakeMessage.message_id == message_id)
                )
            )
            if not known:
                raise NotFoundError(f"No email {message_id} was found.")
            # ON CONFLICT DO NOTHING: labelling twice (or two calls at once) is harmless.
            result = await session.execute(
                insert(FakeLabel)
                .values(owner_id=owner_id, message_id=message_id, label=label)
                .on_conflict_do_nothing(constraint="uq_fake_labels_message_label")
                .returning(FakeLabel.id)
            )
            return result.first() is not None

    async def create_draft(
        self,
        owner_id: int,
        *,
        thread_id: str | None,
        to: Collection[str],
        cc: Collection[str] = (),
        subject: str,
        body: str,
    ) -> MailDraft:
        row = FakeDraft(
            owner_id=owner_id,
            draft_id=f"draft-{secrets.token_hex(8)}",
            thread_id=thread_id,
            to_addresses=[address.lower() for address in to],
            cc_addresses=[address.lower() for address in cc],
            subject=subject,
            body=body,
            created_at=clock.now(),
        )
        async with self._sessions() as session, session.begin():
            session.add(row)
        return _draft(row)

    async def get_draft(self, owner_id: int, draft_id: str) -> MailDraft:
        async with self._sessions() as session:
            row = await session.scalar(
                select(FakeDraft).where(
                    FakeDraft.owner_id == owner_id, FakeDraft.draft_id == draft_id
                )
            )
        if row is None:
            raise NotFoundError(f"No draft {draft_id} was found.")
        return _draft(row)

    async def list_sent(self, owner_id: int, *, limit: int = 50) -> list[EmailMessage]:
        async with self._sessions() as session:
            owner = await self._owner(session, owner_id)
            rows = (
                await session.scalars(
                    select(FakeSent)
                    .where(FakeSent.owner_id == owner_id)
                    .order_by(FakeSent.sent_at.desc(), FakeSent.id.desc())
                    .limit(limit)
                )
            ).all()
        return [_sent(row, owner) for row in rows]

    async def send(
        self,
        owner_id: int,
        *,
        message_id: str,
        thread_id: str | None,
        to: Collection[str],
        cc: Collection[str],
        subject: str,
        body: str,
    ) -> str:
        """ "Send" = put it in the fake Sent folder. The same message ID twice is stored once."""
        statement = (
            insert(FakeSent)
            .values(
                owner_id=owner_id,
                message_id=message_id,
                thread_id=thread_id or f"thread-{secrets.token_hex(8)}",
                to_addresses=[address.lower() for address in to],
                cc_addresses=[address.lower() for address in cc],
                subject=subject,
                body=body,
                sent_at=clock.now(),
            )
            .on_conflict_do_nothing(constraint="uq_fake_sent_owner_message")
        )
        async with self._sessions() as session, session.begin():
            await session.execute(statement)
        return message_id

    async def find_sent(self, owner_id: int, message_id: str) -> str | None:
        async with self._sessions() as session:
            return await session.scalar(
                select(FakeSent.message_id).where(
                    FakeSent.owner_id == owner_id, FakeSent.message_id == message_id
                )
            )
