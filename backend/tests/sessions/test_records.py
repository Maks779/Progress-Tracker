import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from app.sessions.history import History, TimedSet, records_per_session
from app.sessions.records import LoggedSet, best, bests, new_records

EARLIER = uuid4()
CURRENT = uuid4()


def logged(weight: str | None, reps: int, session=EARLIER, day: int = 1) -> LoggedSet:
    return LoggedSet(Decimal(weight) if weight else None, reps, session, date(2026, 10, day))


def test_spec_example_sets_three_new_records():
    earlier = [logged("60", 8)]
    current = [logged("62.5", 8, CURRENT, 25), logged("60", 10, CURRENT, 25)]

    records = {record.record_type: record for record in new_records(earlier, current)}

    assert set(records) == {"max_weight", "max_reps", "estimated_1rm"}
    assert records["max_weight"].value == Decimal("62.5")
    assert (records["max_reps"].value, records["max_reps"].set.weight_kg) == (10, Decimal("60"))
    assert records["estimated_1rm"].value == Decimal("80")


def test_first_session_is_the_baseline():
    assert new_records([], [logged("100", 5, CURRENT)]) == []


def test_ties_are_not_records():
    earlier = [logged("60", 8)]

    assert new_records(earlier, [logged("60", 8, CURRENT, 2)]) == []


def test_heavier_set_with_equal_reps_beats_max_reps():
    earlier = [logged("60", 10)]

    records = new_records(earlier, [logged("65", 10, CURRENT, 2)])

    assert {record.record_type for record in records} == {"max_weight", "max_reps", "estimated_1rm"}


def test_more_reps_beats_a_heavier_set_for_max_reps():
    best_reps = best("max_reps", [logged("100", 5), logged("60", 12, day=2)])

    assert best_reps is not None
    assert (best_reps.value, best_reps.set.weight_kg) == (12, Decimal("60"))


def test_sets_above_ten_reps_do_not_count_for_1rm():
    result = bests([logged("60", 12)])

    assert "estimated_1rm" not in result
    assert result["max_weight"].value == Decimal("60")


def test_bodyweight_sets_only_have_max_reps():
    result = bests([logged(None, 12), logged(None, 15, day=2)])

    assert set(result) == {"max_reps"}
    assert result["max_reps"].value == 15


def test_ties_keep_the_earliest_set():
    result = best("max_weight", [logged("100", 5, day=1), logged("100", 3, CURRENT, day=9)])

    assert result is not None
    assert result.set.session_id == EARLIER


def random_history(rng: random.Random) -> History:
    """Several exercises over many sessions, with ties, bodyweight sets and one-rep sets."""
    history: History = {}
    sessions = sorted(
        (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=rng.randint(0, 60)), uuid4())
        for _ in range(rng.randint(1, 25))
    )
    for _ in range(rng.randint(1, 4)):
        sets = []
        for started_at, session_id in sessions:
            if rng.random() < 0.3:
                continue
            for _ in range(rng.randint(1, 4)):
                weight = rng.choice([None, "20", "40", "40", "60", "62.5", "80"])
                set_ = logged(weight, rng.choice([1, 3, 5, 5, 8, 10, 12]), session_id)
                sets.append(TimedSet((started_at, session_id), set_))
        if sets:
            history[uuid4()] = sets
    return history


def records_the_slow_way(history: History, session_id, started_at) -> int:
    """The rule as written: each exercise's sets of the session against every earlier set."""
    order = (started_at, session_id)
    found = 0
    for sets in history.values():
        current = [timed.logged for timed in sets if timed.logged.session_id == session_id]
        earlier = [timed.logged for timed in sets if timed.order < order]
        if current:
            found += len(new_records(earlier, current))
    return found


def test_records_of_every_session_at_once_match_one_session_at_a_time():
    rng = random.Random(36)
    for _ in range(300):
        history = random_history(rng)
        sessions = {timed.order for sets in history.values() for timed in sets}
        expected = {
            session_id: records_the_slow_way(history, session_id, started_at)
            for started_at, session_id in sessions
        }

        counted = records_per_session(history)

        assert {session_id: counted.get(session_id, 0) for session_id in expected} == expected
