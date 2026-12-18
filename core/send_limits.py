"""Rule R7: at most 20 emails a day (India time) and 5 an hour. Settings hold the numbers.

Used twice: `propose_send_email` refuses early, and the executor checks again just
before sending (the check that really counts). An email counts from the moment it
is being sent ("sending") until the window it was sent in has passed.
"""

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core import clock
from core.settings import Settings
from db.models import Approval, Draft


async def emails_sent_since(session: AsyncSession, owner_id: int, moment: datetime) -> int:
    count = await session.scalar(
        select(func.count())
        .select_from(Approval)
        .join(Draft, Draft.id == Approval.draft_id)
        .where(
            Approval.owner_id == owner_id,
            Draft.kind == "email",
            (Approval.status == "sending")
            | ((Approval.status == "sent") & (Approval.sent_at >= moment)),
        )
    )
    return count or 0


async def send_limit_reached(
    session: AsyncSession, owner_id: int, settings: Settings
) -> tuple[str, int] | None:
    """("day", 20) or ("hour", 5) when that limit is used up; None when another email may go."""
    midnight = datetime.combine(clock.today(), datetime.min.time(), tzinfo=clock.IST)
    if await emails_sent_since(session, owner_id, midnight) >= settings.emails_per_day_max:
        return "day", settings.emails_per_day_max
    hour_ago = clock.now() - timedelta(hours=1)
    if await emails_sent_since(session, owner_id, hour_ago) >= settings.emails_per_hour_max:
        return "hour", settings.emails_per_hour_max
    return None
