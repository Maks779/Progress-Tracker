"""Strength history: prefill values and personal records, read from saved sessions."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import groupby
from operator import attrgetter
from uuid import UUID

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from app.sessions.models import Session, StrengthEntry, StrengthSet
from app.sessions.records import (
    RECORD_TYPES,
    LoggedSet,
    Record,
    bests,
    new_records,
    record_counts,
)
from app.sessions.schemas import LastSets, RecordOut, StrengthSetOut


@dataclass(frozen=True)
class TimedSet:
    order: tuple[datetime, UUID]
    logged: LoggedSet


History = dict[UUID, list[TimedSet]]


async def strength_history(
    db: AsyncSession, user_id: UUID, exercise_ids: set[UUID] | None = None
) -> History:
    """Completed working sets per exercise, oldest first."""
    query = (
        select(
            StrengthEntry.exercise_id,
            StrengthSet.weight_kg,
            StrengthSet.reps,
            Session.id,
            Session.local_date,
            Session.started_at,
        )
        .join(StrengthEntry, StrengthEntry.id == StrengthSet.strength_entry_id)
        .join(Session, Session.id == StrengthEntry.session_id)
        .where(
            Session.user_id == user_id,
            Session.deleted_at.is_(None),
            StrengthSet.kind == "working",
        )
        .order_by(Session.started_at, Session.id, StrengthEntry.position, StrengthSet.position)
    )
    if exercise_ids is not None:
        query = query.where(StrengthEntry.exercise_id.in_(exercise_ids))
    history: History = defaultdict(list)
    for exercise_id, weight, reps, session_id, local_date, started_at in await db.execute(query):
        logged = LoggedSet(weight, reps, session_id, local_date)
        history[exercise_id].append(TimedSet((started_at, session_id), logged))
    return history


def record_out(exercise_id: UUID, record: Record) -> RecordOut:
    return RecordOut(
        exercise_id=exercise_id,
        record_type=record.record_type,
        value=record.value,
        weight_kg=record.set.weight_kg,
        reps=record.set.reps,
        session_id=record.set.session_id,
        local_date=record.set.local_date,
    )


async def _earlier_candidates(
    db: AsyncSession, user_id: UUID, session: Session, exercise_ids: set[UUID]
) -> dict[UUID, list[LoggedSet]]:
    """Per exercise and rep count, the heaviest working set of the sessions before this one.

    Every record score grows with the weight at a fixed rep count, so these few sets hold the
    best earlier value of each record type: no need to read the whole history.
    """
    query = (
        select(
            StrengthEntry.exercise_id,
            StrengthSet.weight_kg,
            StrengthSet.reps,
            Session.id,
            Session.local_date,
        )
        .ext(distinct_on(StrengthEntry.exercise_id, StrengthSet.reps))
        .join(StrengthEntry, StrengthEntry.id == StrengthSet.strength_entry_id)
        .join(Session, Session.id == StrengthEntry.session_id)
        .where(
            Session.user_id == user_id,
            Session.deleted_at.is_(None),
            StrengthSet.kind == "working",
            StrengthEntry.exercise_id.in_(exercise_ids),
            tuple_(Session.started_at, Session.id) < tuple_(session.started_at, session.id),
        )
        .order_by(
            StrengthEntry.exercise_id,
            StrengthSet.reps,
            StrengthSet.weight_kg.desc().nulls_last(),
            Session.started_at,
            Session.id,
        )
    )
    candidates: dict[UUID, list[LoggedSet]] = defaultdict(list)
    for exercise_id, weight, reps, session_id, local_date in await db.execute(query):
        candidates[exercise_id].append(LoggedSet(weight, reps, session_id, local_date))
    return candidates


async def session_records(db: AsyncSession, user_id: UUID, session: Session) -> list[RecordOut]:
    """Records a session set, compared with every earlier session (back-dated ones included)."""
    current: dict[UUID, list[LoggedSet]] = defaultdict(list)
    for entry in session.strength_entries:
        for s in entry.sets:
            if s.kind == "working":
                logged = LoggedSet(s.weight_kg, s.reps, session.id, session.local_date)
                current[entry.exercise_id].append(logged)
    if not current:
        return []
    earlier = await _earlier_candidates(db, user_id, session, set(current))
    return [
        record_out(exercise_id, record)
        for exercise_id, sets in current.items()
        for record in new_records(earlier.get(exercise_id, []), sets)
    ]


def records_per_session(history: History) -> dict[UUID, int]:
    """How many records every session set, for all sessions at once (the export)."""
    counts: dict[UUID, int] = defaultdict(int)
    for sets in history.values():
        sessions = [
            (order, [timed.logged for timed in group])
            for order, group in groupby(sets, key=attrgetter("order"))
        ]
        found = record_counts(logged for _, logged in sessions)
        for ((_, session_id), _), count in zip(sessions, found, strict=True):
            counts[session_id] += count
    return counts


def exercise_bests(history: History, exercise_id: UUID) -> dict[str, RecordOut]:
    sets = [timed.logged for timed in history.get(exercise_id, [])]
    return {kind: record_out(exercise_id, record) for kind, record in bests(sets).items()}


def all_records(history: History) -> list[tuple[RecordOut, bool]]:
    """Current records of every exercise, newest first, each flagged if it beat an earlier value."""
    result = []
    for exercise_id, sets in history.items():
        for record in bests(timed.logged for timed in sets).values():
            achieved = next(
                timed.order for timed in sets if timed.logged.session_id == record.set.session_id
            )
            beat_earlier = any(timed.order < achieved for timed in sets)
            result.append((record_out(exercise_id, record), beat_earlier))
    order = {kind: index for index, kind in enumerate(RECORD_TYPES)}
    result.sort(key=lambda item: (str(item[0].exercise_id), order[item[0].record_type]))
    result.sort(key=lambda item: item[0].local_date, reverse=True)
    return result


def new_this_week(records: list[tuple[RecordOut, bool]], today: date) -> int:
    week_start = today - timedelta(days=today.weekday())
    return sum(1 for record, beat in records if beat and record.local_date >= week_start)


async def last_sets(db: AsyncSession, user_id: UUID, exercise_id: UUID) -> LastSets:
    query = (
        select(StrengthEntry, Session.id, Session.local_date)
        .join(Session, Session.id == StrengthEntry.session_id)
        .where(
            Session.user_id == user_id,
            Session.deleted_at.is_(None),
            StrengthEntry.exercise_id == exercise_id,
        )
        .order_by(Session.started_at.desc(), Session.id.desc())
        .limit(1)
    )
    row = (await db.execute(query)).first()
    if row is None:
        return LastSets(exercise_id=exercise_id, session_id=None, local_date=None, sets=[])
    entry, session_id, local_date = row
    return LastSets(
        exercise_id=exercise_id,
        session_id=session_id,
        local_date=local_date,
        sets=[
            StrengthSetOut(position=s.position, weight_kg=s.weight_kg, reps=s.reps, kind=s.kind)
            for s in entry.sets
        ],
    )
