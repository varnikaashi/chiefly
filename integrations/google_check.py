"""Check the Google connection by hand: can Chiefly read Gmail, Calendar and Tasks?

    uv run python -m integrations.google_check

Uses the connection made on the dashboard (whatever PROVIDER_MODE says) and prints
only counts, the newest email's subject, and whether the stored token is encrypted.
It changes nothing in the Google account.
"""

from datetime import timedelta

from sqlalchemy import select

from core import clock
from db.models import Connection, Owner
from db.session import get_engine, get_sessionmaker, run
from integrations.crypto import decrypt
from integrations.errors import ProviderError
from integrations.google_calendar import GoogleCalendar
from integrations.google_client import GoogleClient
from integrations.google_mail import GoogleMail
from integrations.google_tasks import GoogleTasks


async def main() -> None:
    sessions = get_sessionmaker()
    async with sessions() as session:
        owner = await session.scalar(select(Owner).order_by(Owner.id).limit(1))
        if owner is None:
            raise SystemExit("No owner found. Seed the database first: uv run python -m db.seed")
        connection = await session.scalar(
            select(Connection).where(
                Connection.owner_id == owner.id, Connection.provider == "google"
            )
        )
    if connection is None:
        raise SystemExit("Google is not connected. Connect it on the dashboard first.")
    print(f"Connected account: {connection.account_email or '(unknown)'}")
    until = ""
    if connection.expires_at is not None:
        until = f"; stops working on {connection.expires_at.astimezone(clock.IST):%d %b %Y}"
    print(f"Status: {connection.status}{until}")
    stored = connection.encrypted_refresh_token
    readable = decrypt(stored)  # raises if TOKEN_ENCRYPTION_KEY doesn't match
    encrypted = stored != readable and not stored.startswith("1//")
    print(f"Token stored encrypted in the database: {'yes' if encrypted else 'NO'}")

    client = GoogleClient(sessions)
    now = clock.now()
    try:
        emails = await GoogleMail(client).search(owner.id, since=now - timedelta(days=30), limit=20)
        print(f"Gmail: {len(emails)} email(s) received in the last 30 days (up to 20 shown).")
        if emails:
            newest = emails[0]
            print(f"  Newest: {newest.subject!r} from {newest.from_address}")
        events = await GoogleCalendar(client).list_events(owner.id, now, now + timedelta(days=7))
        print(f"Calendar: {len(events)} event(s) in the next 7 days.")
        tasks = await GoogleTasks(client).list_tasks(owner.id)
        print(f"Tasks: {len(tasks)} open task(s) in 'My Tasks'.")
    except ProviderError as error:
        print(f"Problem: {error}")
    finally:
        await get_engine().dispose()


if __name__ == "__main__":
    run(main())
