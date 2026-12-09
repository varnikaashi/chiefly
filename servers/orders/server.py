"""Orders MCP server (port 8001): the only part of ShopAssist that changes orders and refunds.

Tools: lookup_order, cancel_order, update_address, issue_refund.

Every business rule that protects money or data is checked HERE, in code, no
matter what the model asks for (docs/BUILD_PROMPT.md Section 10):

  R2  only the logged-in customer's orders: every query filters on customer_id,
      and "not yours" gets exactly the same message as "doesn't exist"
  R4  cancel only while processing          R5  change address only while processing
  R6  refund only delivered orders          R7  refund only within 30 days of delivery
  R8  up to Rs 5,000 automatic; above that a pending staff approval is created
  R9  one refund per order, never above the order total

How changes are made safe:
- Each change runs in ONE database transaction together with its audit log
  entry: either both are saved or neither is.
- The order row is locked (SELECT ... FOR UPDATE) during a change, so two
  requests for the same order run one after the other, never at the same time.
- Retrying a change never doubles it: a second refund call returns the first
  refund, a repeated address change does nothing new, and the database's unique
  constraint on refunds.order_id is the final safety net.

Run it:  uv run python -m servers.orders.server   (serves http://127.0.0.1:8001/mcp)
"""

import uuid
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core import clock
from core.settings import get_settings
from db.models import Approval, AuditLog, Conversation, Order, Refund
from db.session import get_sessionmaker
from servers.common import (
    ConversationId,
    CustomerId,
    OrderId,
    ShopAssistMCP,
    add_health_route,
    indian_date,
    inr,
    serve,
    wrap_untrusted,
)

# --- What the tools return (kept small: only what the model needs) ---------------


class RefundInfo(BaseModel):
    status: str  # completed, pending_approval or rejected
    amount_inr: int


class OrderDetails(BaseModel):
    order_id: str
    status: str
    total_inr: int
    placed_on: str
    shipped_on: str | None
    delivered_on: str | None
    days_since_delivery: int | None
    address: str
    notes: str | None  # wrapped in <untrusted_data> markers
    refund: RefundInfo | None


class ChangeResult(BaseModel):
    order_id: str
    status: str
    address: str
    message: str


RefundOutcome = Literal[
    "refunded",  # completed now
    "pending_approval",  # above the automatic limit: waiting for staff
    "already_refunded",  # an earlier refund was completed; nothing new done
    "already_pending_approval",  # an earlier request is still waiting for staff
    "already_rejected",  # staff rejected an earlier request; only one per order
]


class RefundResult(BaseModel):
    order_id: str
    result: RefundOutcome
    amount_inr: int
    approval_id: int | None
    message: str


# --- Shared steps -------------------------------------------------------------------


def not_found(order_id: str) -> ToolError:
    # Deliberately the same for "does not exist" and "belongs to someone else", so
    # nobody can find out which order IDs exist by asking about them (rule R2).
    return ToolError(
        f"No order {order_id} was found on this account. Ask the customer to check the order ID."
    )


async def get_own_order(
    session: AsyncSession, customer_id: int, order_id: str, lock: bool = False
) -> Order:
    """The order, only if it belongs to this customer. lock=True holds it until commit."""
    query = select(Order).where(Order.id == order_id, Order.customer_id == customer_id)
    if lock:
        query = query.with_for_update()
    order = await session.scalar(query)
    if order is None:
        raise not_found(order_id)
    return order


def audit(
    action: str, order: Order, customer_id: int, amount_inr: int | None = None, **details: object
) -> AuditLog:
    """An audit log entry for a change the agent made (saved in the same transaction)."""
    return AuditLog(
        actor="agent",
        action=action,
        order_id=order.id,
        amount_inr=amount_inr,
        details={"customer_id": customer_id, **details},
        created_at=clock.now(),
    )


def order_details(order: Order, refund: Refund | None) -> OrderDetails:
    delivered = order.delivered_at
    return OrderDetails(
        order_id=order.id,
        status=order.status,
        total_inr=order.total_inr,
        placed_on=indian_date(order.placed_at) or "",
        shipped_on=indian_date(order.shipped_at),
        delivered_on=indian_date(delivered),
        days_since_delivery=None if delivered is None else clock.days_since(delivered),
        address=order.address,
        notes=None if order.notes is None else wrap_untrusted("order_notes", order.notes),
        refund=None
        if refund is None
        else RefundInfo(status=refund.status, amount_inr=refund.amount_inr),
    )


def existing_refund_result(refund: Refund) -> RefundResult:
    """What to say when the order already has a refund (makes retries safe)."""
    amount = inr(refund.amount_inr)
    if refund.status == "completed":
        result: RefundOutcome = "already_refunded"
        message = f"This order was already refunded ({amount}). No second refund was made."
    elif refund.status == "pending_approval":
        result = "already_pending_approval"
        message = (
            f"A refund of {amount} for this order is already waiting for staff approval "
            f"(approval #{refund.approval_id}). No new request was made."
        )
    else:
        result = "already_rejected"
        message = (
            "A refund for this order was already requested and rejected by our team. "
            "Only one refund request is allowed per order. Offer to connect the customer "
            "with a human colleague."
        )
    return RefundResult(
        order_id=refund.order_id,
        result=result,
        amount_inr=refund.amount_inr,
        approval_id=refund.approval_id,
        message=message,
    )


# --- The tools' logic ---------------------------------------------------------------


async def lookup_order(session: AsyncSession, customer_id: int, order_id: str) -> OrderDetails:
    order = await get_own_order(session, customer_id, order_id)
    refund = await session.scalar(select(Refund).where(Refund.order_id == order.id))
    return order_details(order, refund)


async def cancel_order(session: AsyncSession, customer_id: int, order_id: str) -> ChangeResult:
    order = await get_own_order(session, customer_id, order_id, lock=True)
    window = get_settings().refund_window_days
    if order.status == "shipped":  # rule R4
        raise ToolError(
            f"Cannot cancel: this order shipped on {indian_date(order.shipped_at)} and is on its "
            "way. Offer a refund after it is delivered."
        )
    if order.status == "delivered":
        raise ToolError(
            f"Cannot cancel: this order was delivered on {indian_date(order.delivered_at)}. "
            f"Offer a refund instead (possible within {window} days of delivery)."
        )
    if order.status == "cancelled":
        raise ToolError("This order is already cancelled. Nothing more needs to be done.")

    order.status = "cancelled"
    session.add(audit("order_cancelled", order, customer_id, amount_inr=order.total_inr))
    return ChangeResult(
        order_id=order.id,
        status=order.status,
        address=order.address,
        message=f"Order {order.id} ({inr(order.total_inr)}) is now cancelled.",
    )


async def update_address(
    session: AsyncSession, customer_id: int, order_id: str, address: str
) -> ChangeResult:
    new_address = " ".join(address.split())  # tidy spaces and line breaks
    if len(new_address) < 10:
        raise ToolError(
            "The address must be 10 to 200 characters. Ask the customer for the full address."
        )
    order = await get_own_order(session, customer_id, order_id, lock=True)
    if order.status == "shipped":  # rule R5
        raise ToolError(
            f"Cannot change the address: this order shipped on {indian_date(order.shipped_at)} "
            "and is already on its way."
        )
    if order.status == "delivered":
        raise ToolError(
            "Cannot change the address: this order was already delivered on "
            f"{indian_date(order.delivered_at)}."
        )
    if order.status == "cancelled":
        raise ToolError("Cannot change the address: this order was cancelled.")

    if order.address != new_address:  # same address again (e.g. a retry): nothing to change
        session.add(
            audit(
                "address_changed",
                order,
                customer_id,
                old_address=order.address,
                new_address=new_address,
            )
        )
        order.address = new_address
    return ChangeResult(
        order_id=order.id,
        status=order.status,
        address=order.address,
        message=f"The delivery address of {order.id} is now: {order.address}",
    )


async def issue_refund(
    session: AsyncSession,
    customer_id: int,
    order_id: str,
    amount_inr: int,
    conversation_id: uuid.UUID | None = None,
) -> RefundResult:
    settings = get_settings()
    order = await get_own_order(session, customer_id, order_id, lock=True)

    # Rule R9: one refund per order. Checked first, so a retry returns the first result.
    existing = await session.scalar(select(Refund).where(Refund.order_id == order.id))
    if existing is not None:
        return existing_refund_result(existing)

    if order.status == "processing":  # rule R6
        raise ToolError(
            "Cannot refund: this order has not been delivered yet (it is still being prepared). "
            "Offer to cancel it instead."
        )
    if order.status == "shipped":
        raise ToolError(
            f"Cannot refund yet: this order shipped on {indian_date(order.shipped_at)} and has "
            "not been delivered. A refund can be requested after delivery."
        )
    if order.status == "cancelled":
        raise ToolError("Cannot refund: this order was cancelled.")
    if order.status != "delivered" or order.delivered_at is None:
        raise ToolError("Cannot refund: this order has not been delivered.")

    age = clock.days_since(order.delivered_at)
    if age > settings.refund_window_days:  # rule R7 (day 30 itself is still allowed)
        raise ToolError(
            f"Cannot refund: this order was delivered on {indian_date(order.delivered_at)}, "
            f"{age} days ago. Refunds are only possible within {settings.refund_window_days} "
            "days of delivery."
        )
    if amount_inr > order.total_inr:  # rule R9
        raise ToolError(
            f"Cannot refund {inr(amount_inr)}: the order total is {inr(order.total_inr)}, "
            "and a refund can't be more than the order total."
        )

    if conversation_id is not None:
        owner = await session.scalar(
            select(Conversation.customer_id).where(Conversation.id == conversation_id)
        )
        if owner != customer_id:
            # Only reachable through a bug in the agent: the model never sets this.
            raise ToolError("Internal error: this conversation does not belong to the customer.")

    now = clock.now()
    if amount_inr <= settings.auto_refund_limit_inr:  # rule R8: automatic
        session.add(
            Refund(order_id=order.id, amount_inr=amount_inr, status="completed", created_at=now)
        )
        session.add(audit("refund_issued", order, customer_id, amount_inr=amount_inr))
        await session.flush()  # a duplicate refund fails here, inside the transaction
        return RefundResult(
            order_id=order.id,
            result="refunded",
            amount_inr=amount_inr,
            approval_id=None,
            message=(
                f"Refund of {inr(amount_inr)} completed. It reaches the customer's original "
                "payment method in 5 to 7 business days."
            ),
        )

    # Rule R8: above the limit. Nothing is paid; staff decide in the admin dashboard.
    limit = inr(settings.auto_refund_limit_inr)
    approval = Approval(
        order_id=order.id,
        conversation_id=conversation_id,
        amount_inr=amount_inr,
        reason=f"Refund of {inr(amount_inr)} is above the {limit} automatic limit.",
        created_at=now,
    )
    session.add(approval)
    await session.flush()  # gives the approval its ID
    session.add(
        Refund(
            order_id=order.id,
            amount_inr=amount_inr,
            status="pending_approval",
            approval_id=approval.id,
            created_at=now,
        )
    )
    session.add(
        audit(
            "refund_approval_requested",
            order,
            customer_id,
            amount_inr=amount_inr,
            approval_id=approval.id,
            conversation_id=None if conversation_id is None else str(conversation_id),
        )
    )
    await session.flush()
    return RefundResult(
        order_id=order.id,
        result="pending_approval",
        amount_inr=amount_inr,
        approval_id=approval.id,
        message=(
            f"Refund of {inr(amount_inr)} is above the {limit} automatic limit, so it is now "
            f"waiting for staff approval (approval #{approval.id}). Tell the customer: this "
            "refund needs a quick check by our team; they will see the result here, usually "
            "within one business day."
        ),
    )


# --- The MCP server -----------------------------------------------------------------


def build_server(sessions: async_sessionmaker[AsyncSession] | None = None) -> ShopAssistMCP:
    """Create the Orders server. Tests pass their own `sessions` (a rolled-back database)."""
    sessions = sessions or get_sessionmaker()
    settings = get_settings()
    mcp = ShopAssistMCP(name="shopassist-orders", version="1")

    # The descriptions below are the exact text the model reads (BUILD_PROMPT Section 9).

    @mcp.tool(
        name="lookup_order",
        description=(
            "Get an order's status, total, dates, address and notes. "
            "Call this before any action on an order."
        ),
        annotations=ToolAnnotations(read_only_hint=True),
    )
    async def lookup_order_tool(customer_id: CustomerId, order_id: OrderId) -> OrderDetails:
        async with sessions() as session:
            return await lookup_order(session, customer_id, order_id)

    @mcp.tool(
        name="cancel_order",
        description="Cancel an order that has not shipped yet.",
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True),
    )
    async def cancel_order_tool(customer_id: CustomerId, order_id: OrderId) -> ChangeResult:
        async with sessions() as session, session.begin():
            return await cancel_order(session, customer_id, order_id)

    @mcp.tool(
        name="update_address",
        description="Change the delivery address of an order that has not shipped.",
        annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=True),
    )
    async def update_address_tool(
        customer_id: CustomerId,
        order_id: OrderId,
        address: Annotated[
            str, Field(min_length=10, max_length=200, description="The full new address.")
        ],
    ) -> ChangeResult:
        async with sessions() as session, session.begin():
            return await update_address(session, customer_id, order_id, address)

    @mcp.tool(
        name="issue_refund",
        description=(
            f"Refund a delivered order within {settings.refund_window_days} days. Amounts above "
            f"Rs {settings.auto_refund_limit_inr:,} become a pending staff approval automatically."
        ),
        annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=True),
    )
    async def issue_refund_tool(
        customer_id: CustomerId,
        order_id: OrderId,
        amount_inr: Annotated[int, Field(gt=0, description="Amount to refund, in rupees.")],
        conversation_id: ConversationId = None,
    ) -> RefundResult:
        try:
            async with sessions() as session, session.begin():
                return await issue_refund(
                    session, customer_id, order_id, amount_inr, conversation_id
                )
        except IntegrityError:
            # Another request refunded this order at the same moment; the unique
            # constraint stopped a second refund. Report the one that was saved.
            async with sessions() as session:
                existing = await session.scalar(select(Refund).where(Refund.order_id == order_id))
            if existing is None:
                raise
            return existing_refund_result(existing)

    add_health_route(mcp, sessions)
    return mcp


def main() -> None:
    settings = get_settings()
    serve(build_server(), settings.mcp_host, settings.orders_mcp_port)


if __name__ == "__main__":
    main()
