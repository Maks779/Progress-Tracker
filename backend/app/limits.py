"""Limits that keep one account from taking the one API instance the others share.

Changes and exports are counted per account, at most two exports run at once, and an
account holds a bounded number of rows. Deleted rows count too, since they stay in the
database. The numbers are far above what a person logs (years of daily training fit
in them), so in practice only a script reaches them.
"""

from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import CurrentUser
from app.errors import AppError
from app.rate_limit import Places, RateLimiter
from app.sessions.models import Session, StrengthEntry, StrengthSet

WINDOW_SECONDS = 15 * 60
WRITES = 300
EXPORTS = 10
EXPORTS_AT_ONCE = 2
TRACKERS = 100
GOALS = 500
EXERCISES = 500
BOOKS = 2_000
SESSIONS = 20_000
SETS = 100_000

writes_by_user = RateLimiter(limit=WRITES, window_seconds=WINDOW_SECONDS)
exports_by_user = RateLimiter(limit=EXPORTS, window_seconds=WINDOW_SECONDS)
exports_running = Places(EXPORTS_AT_ONCE, retry_after_seconds=10)

READS = frozenset({"GET", "HEAD", "OPTIONS"})


async def count_write(request: Request, user: CurrentUser) -> None:
    """Every change (anything but a read) counts against the account's writes per 15 minutes."""
    if request.method not in READS:
        writes_by_user.hit(str(user.id))


async def export_turn(user: CurrentUser) -> AsyncIterator[None]:
    """A place for one export of this account, held until the file has been sent.

    FastAPI ends this dependency after the response, also when the download breaks off,
    so the place always comes back.
    """
    exports_by_user.hit(str(user.id))
    exports_running.take()
    try:
        yield
    finally:
        exports_running.give_back()


ExportTurn = Annotated[None, Depends(export_turn)]


def limit_reached(limit: int, what: str) -> AppError:
    return AppError(
        409, code="limit_reached", detail=f"This account has reached its limit of {limit:,} {what}."
    )


async def ensure_room(db: AsyncSession, model: type, user_id: UUID, limit: int, what: str) -> None:
    """Refuse a new row once the account holds `limit` of them, deleted ones included."""
    count = await db.scalar(select(func.count()).select_from(model).where(model.user_id == user_id))
    if count >= limit:
        raise limit_reached(limit, what)


async def ensure_room_for_sets(
    db: AsyncSession, user_id: UUID, session_id: UUID, new_sets: int
) -> None:
    """Refuse a workout that would take the account past its strength sets.

    The session's own earlier sets do not count, since saving it replaces them.
    """
    others = await db.scalar(
        select(func.count())
        .select_from(StrengthSet)
        .join(StrengthEntry, StrengthEntry.id == StrengthSet.strength_entry_id)
        .join(Session, Session.id == StrengthEntry.session_id)
        .where(Session.user_id == user_id, Session.id != session_id)
    )
    if others + new_sets > SETS:
        raise limit_reached(SETS, "strength sets")
