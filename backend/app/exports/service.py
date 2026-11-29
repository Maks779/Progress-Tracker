import csv
import io
import re
import unicodedata
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import quote
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import clock
from app.books import service as books
from app.books.models import Book
from app.books.schemas import BookOut
from app.exercises.catalog import CATALOG
from app.exercises.models import Exercise
from app.exercises.schemas import ExerciseOut
from app.exercises.service import to_out as exercise_out
from app.goals import service as goals
from app.goals.schemas import GoalOut
from app.sessions import service as sessions
from app.sessions.history import records_per_session, strength_history
from app.sessions.models import ReadingEntry, Session, StrengthEntry, StrengthSet
from app.sessions.reading import pages_by_session
from app.sessions.schemas import SessionOut
from app.trackers.models import Tracker
from app.trackers.schemas import TrackerOut
from app.trackers.service import get_tracker
from app.users.models import UserAccount
from app.users.schemas import Me


class Export(BaseModel):
    exported_at: datetime
    user: Me
    trackers: list[TrackerOut]
    exercises: list[ExerciseOut]
    books: list[BookOut]
    sessions: list[SessionOut]
    goals: list[GoalOut]


BATCH_SESSIONS = 500
BATCH_SETS = 5000
SESSIONS_KEY = '\n  "sessions": []'


async def _plan(db: AsyncSession, user_id: UUID, tracker_id: UUID | None) -> list[list[UUID]]:
    """Active sessions oldest first, cut into batches of at most 500 sessions or 5,000 sets."""
    query = (
        select(Session.id, func.count(StrengthSet.id))
        .outerjoin(StrengthEntry, StrengthEntry.session_id == Session.id)
        .outerjoin(StrengthSet, StrengthSet.strength_entry_id == StrengthEntry.id)
        .where(Session.user_id == user_id, Session.deleted_at.is_(None))
        .group_by(Session.id, Session.started_at)
        .order_by(Session.started_at, Session.id)
    )
    if tracker_id is not None:
        query = query.where(Session.tracker_id == tracker_id)
    batches: list[list[UUID]] = [[]]
    sets_in_batch = 0
    for session_id, set_count in await db.execute(query):
        full = len(batches[-1]) >= BATCH_SESSIONS or sets_in_batch + set_count > BATCH_SETS
        if batches[-1] and full:
            batches.append([])
            sets_in_batch = 0
        batches[-1].append(session_id)
        sets_in_batch += set_count
    return [batch for batch in batches if batch]


async def _active_sessions(
    db: AsyncSession, user_id: UUID, tracker_id: UUID | None = None
) -> AsyncIterator[list[Session]]:
    """The sessions of `_plan`, loaded one batch at a time and let go once it is written.

    A big account (years of workouts, 100,000 sets) never sits in memory as a whole, so an
    export cannot take the memory the other requests need.
    """
    for ids in await _plan(db, user_id, tracker_id):
        batch = list(
            (
                await db.scalars(
                    select(Session)
                    .where(Session.id.in_(ids))
                    .order_by(Session.started_at, Session.id)
                )
            ).all()
        )
        yield batch
        for session in batch:
            db.expunge(session)


def _indented(item: BaseModel) -> str:
    """One element of the `sessions` list, formatted as inside the pretty-printed export."""
    return "\n".join(f"    {line}" for line in item.model_dump_json(indent=2).splitlines())


async def export_json(db: AsyncSession, user: UserAccount) -> AsyncIterator[bytes]:
    """Everything the user owns, deleted rows excluded, as pretty-printed `Export` JSON.

    The small parts are built at once; the sessions are written into their place a batch at
    a time while the file is being sent, so the result is the same as dumping one `Export`
    with every session in it, but the account never sits in memory as a whole.
    """
    trackers = list(
        (
            await db.scalars(
                select(Tracker)
                .where(Tracker.user_id == user.id, Tracker.deleted_at.is_(None))
                .order_by(Tracker.position)
            )
        ).all()
    )
    tracker_by_id = {tracker.id: tracker for tracker in trackers}
    used_ids = (
        select(StrengthEntry.exercise_id)
        .join(Session, Session.id == StrengthEntry.session_id)
        .where(Session.user_id == user.id, Session.deleted_at.is_(None))
    )
    exercises = (
        await db.scalars(
            select(Exercise).where(
                or_(
                    and_(Exercise.user_id == user.id, Exercise.deleted_at.is_(None)),
                    Exercise.id.in_(used_ids),
                )
            )
        )
    ).all()
    owned_books = list(
        (
            await db.scalars(select(Book).where(Book.user_id == user.id, Book.deleted_at.is_(None)))
        ).all()
    )
    goal_rows = list((await db.scalars(goals.active_goals(user.id))).all())
    shell = Export(
        exported_at=clock.utcnow(),
        user=Me.model_validate(user),
        trackers=[TrackerOut.model_validate(tracker) for tracker in trackers],
        exercises=[exercise_out(exercise, None) for exercise in exercises],
        books=await books.describe(db, user, owned_books),
        sessions=[],
        goals=await goals.describe(db, user, goal_rows),
    ).model_dump_json(indent=2)
    head, tail = shell.split(SESSIONS_KEY)
    pages = await pages_by_session(db, user.id)
    records = records_per_session(await strength_history(db, user.id))

    async def body() -> AsyncIterator[bytes]:
        yield f'{head}\n  "sessions": ['.encode()
        written = 0
        async for batch in _active_sessions(db, user.id):
            items = [
                _indented(
                    sessions.session_out(
                        session,
                        tracker_by_id[session.tracker_id],
                        pages.get(session.id),
                        records.get(session.id, 0),
                    )
                )
                for session in batch
                if session.tracker_id in tracker_by_id
            ]
            if items:
                separator = ",\n" if written else "\n"
                yield f"{separator}{',\n'.join(items)}".encode()
                written += len(items)
        closing = "\n  ]" if written else "]"
        yield f"{closing}{tail}".encode()

    return body()


def _number(value: Decimal | int | None) -> str:
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    return str(value)


FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r", "\n")
HIDDEN_CELL_START = re.compile(r"([,;\t\r\n][\"' ]*)([=+\-@])")


def _text(value: str | None) -> str:
    """User text as a spreadsheet cell, safe from CSV injection (OWASP).

    Text that starts like a formula gets a leading `'`, so Excel, LibreOffice and Google
    Sheets show it instead of running it. So does a formula character right after a separator,
    quote or line break: a spreadsheet that splits on another separator (Excel uses `;` with
    Polish or Ukrainian settings) would start a new cell there.
    """
    text = HIDDEN_CELL_START.sub(r"\1'\2", value or "")
    return f"'{text}" if text.startswith(FORMULA_STARTS) else text


UNSAFE_IN_FILE_NAMES = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]+')


def filename(tracker: Tracker) -> str:
    """ASCII file name for old clients: accents dropped ("Książki" -> ember-ksiazki.csv)."""
    plain = unicodedata.normalize("NFKD", tracker.name.replace("ł", "l").replace("Ł", "L"))
    ascii_name = plain.encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-") or "tracker"
    return f"ember-{slug}.csv"


def content_disposition(tracker: Tracker) -> str:
    """Download header with the ASCII name and the real one in UTF-8 (RFC 6266), so browsers
    save "ember-Книги.csv" instead of losing every non-Latin letter.
    """
    name = UNSAFE_IN_FILE_NAMES.sub("-", tracker.name).strip(" .-") or "tracker"
    real = quote(f"ember-{name}.csv", safe="")
    return f"attachment; filename=\"{filename(tracker)}\"; filename*=UTF-8''{real}"


async def export_csv(db: AsyncSession, user: UserAccount, tracker_id: UUID) -> AsyncIterator[bytes]:
    """One tracker as CSV: a row per set for strength, a row per session otherwise.

    Every cell is quoted, as OWASP advises for CSV exports. The tracker is checked at once;
    rows are written a batch of sessions at a time while the file is sent, like the JSON.
    """
    tracker = await get_tracker(db, user.id, tracker_id)
    base = ["session_id", "local_date", "started_at_utc", "duration_s"]

    def common(session: Session) -> list[str]:
        started = session.started_at.astimezone(UTC).isoformat()
        return [
            str(session.id),
            session.local_date.isoformat(),
            started,
            _number(session.duration_s),
        ]

    names: dict[UUID, str] = {}
    titles: dict[UUID, str] = {}
    pages: dict[UUID, int] = {}
    if tracker.type == "strength":
        names = await _exercise_names(db, tracker.id)
        header = [
            *base,
            "session_name",
            "exercise",
            "superset_group",
            "set",
            "kind",
            "weight_kg",
            "reps",
            "note",
        ]
    elif tracker.type == "cardio":
        header = [*base, "distance_m", "note"]
    elif tracker.type == "reading":
        titles = await _book_titles(db, tracker.id)
        pages = await pages_by_session(db, user.id, set(titles))
        header = [*base, "book", "end_page", "pages_read", "note"]
    else:
        header = [*base, "count", "unit", "note"]

    def rows_of(session: Session) -> list[list[object]]:
        if tracker.type == "strength":
            return [
                [
                    *common(session),
                    _text(session.name),
                    _text(names.get(entry.exercise_id)),
                    _number(entry.superset_group),
                    s.position + 1,
                    s.kind,
                    _number(s.weight_kg),
                    s.reps,
                    _text(session.note),
                ]
                for entry in session.strength_entries
                for s in entry.sets
            ]
        if tracker.type == "cardio":
            distance = session.cardio_entry.distance_m if session.cardio_entry else None
            return [[*common(session), _number(distance), _text(session.note)]]
        if tracker.type == "reading":
            entry = session.reading_entry
            return [
                [
                    *common(session),
                    _text(titles.get(entry.book_id)) if entry else "",
                    _number(entry.end_page if entry else None),
                    _number(pages.get(session.id)),
                    _text(session.note),
                ]
            ]
        count = session.general_entry.count if session.general_entry else None
        unit = _text(tracker.counter_unit)
        return [[*common(session), _number(count), unit, _text(session.note)]]

    def written(rows: list[list[object]], prefix: str = "") -> bytes:
        output = io.StringIO()
        output.write(prefix)
        csv.writer(output, lineterminator="\n", quoting=csv.QUOTE_ALL).writerows(rows)
        return output.getvalue().encode()

    async def body() -> AsyncIterator[bytes]:
        yield written([header], prefix="\ufeff")
        async for batch in _active_sessions(db, user.id, tracker.id):
            yield written([row for session in batch for row in rows_of(session)])

    return body()


async def _exercise_names(db: AsyncSession, tracker_id: UUID) -> dict[UUID, str]:
    used = (
        select(StrengthEntry.exercise_id)
        .join(Session, Session.id == StrengthEntry.session_id)
        .where(Session.tracker_id == tracker_id, Session.deleted_at.is_(None))
    )
    exercises = await db.scalars(select(Exercise).where(Exercise.id.in_(used)))
    return {e.id: e.name or CATALOG.get(e.key or "", e.key or "") for e in exercises}


async def _book_titles(db: AsyncSession, tracker_id: UUID) -> dict[UUID, str]:
    read = (
        select(ReadingEntry.book_id)
        .join(Session, Session.id == ReadingEntry.session_id)
        .where(Session.tracker_id == tracker_id, Session.deleted_at.is_(None))
    )
    found = await db.scalars(select(Book).where(Book.id.in_(read)))
    return {book.id: book.title for book in found}
