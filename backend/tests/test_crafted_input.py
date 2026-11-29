"""Crafted input that used to reach the database and end in a 500 now answers 422."""

import base64
import json
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import pytest

from tests.helpers import Api, create_tracker
from tests.sessions.conftest import entry, sets, strength

pytestmark = pytest.mark.anyio

TOO_BIG = 2**31


def cursor_of(value: Any) -> str:
    raw = value.encode() if isinstance(value, str) else json.dumps(value).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def field_codes(response) -> list[tuple[str, str]]:
    return [(error["field"], error["code"]) for error in response.json().get("errors", [])]


async def put_session(api: Api, body: dict) -> Any:
    return await api.client.put(f"/api/v1/sessions/{uuid4()}", json=body, headers=api.headers)


async def test_a_tracker_position_beyond_the_limit_is_refused(api: Api, gym: dict):
    too_far = await api.client.patch(
        f"/api/v1/trackers/{gym['id']}", json={"position": TOO_BIG}, headers=api.headers
    )
    highest = await api.client.patch(
        f"/api/v1/trackers/{gym['id']}", json={"position": 999}, headers=api.headers
    )

    assert too_far.status_code == 422
    assert highest.status_code == 200
    await create_tracker(api.client, api.headers, "cardio")


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"set_position": TOO_BIG}, "strength.exercises[0].sets[0].position"),
        ({"position": TOO_BIG}, "strength.exercises[0].position"),
        ({"superset_group": TOO_BIG}, "strength.exercises[0].superset_group"),
    ],
)
async def test_strength_numbers_beyond_the_limit_are_refused(
    api: Api, gym: dict, change: dict, field: str
):
    set_list = sets(("100", 5))
    set_list[0]["position"] = change.pop("set_position", 0)
    entries = [entry("squat", set_list, **change)]
    if "superset_group" in change:
        entries.append(entry("bench_press", sets(("80", 5)), position=1, **change))
    body = strength(gym["id"], entries)

    response = await put_session(api, body)

    assert response.status_code == 422
    assert field in [name for name, _ in field_codes(response)]


async def test_the_largest_goal_target_fits_and_a_larger_one_is_refused(api: Api, gym: dict):
    body = {"tracker_id": gym["id"], "kind": "cumulative", "metric": "sessions"}
    body["end_date"] = "2026-12-31"

    too_big = await api.client.post(
        "/api/v1/goals", json={**body, "target": 100_000_000}, headers=api.headers
    )
    largest = await api.client.post(
        "/api/v1/goals", json={**body, "target": 99_999_999}, headers=api.headers
    )
    patched = await api.client.patch(
        f"/api/v1/goals/{largest.json()['id']}", json={"target": 100_000_000}, headers=api.headers
    )

    assert too_big.status_code == 422
    assert largest.status_code == 201
    assert largest.json()["target"] == 99_999_999
    assert patched.status_code == 422


async def test_a_cumulative_goal_ending_before_today_needs_an_earlier_start(api: Api, gym: dict):
    body = {"tracker_id": gym["id"], "kind": "cumulative", "metric": "sessions", "target": 5}

    past = await api.client.post(
        "/api/v1/goals", json={**body, "end_date": "2020-01-01"}, headers=api.headers
    )
    with_start = await api.client.post(
        "/api/v1/goals",
        json={**body, "start_date": "2019-01-01", "end_date": "2020-01-01"},
        headers=api.headers,
    )

    assert past.status_code == 422
    assert field_codes(past) == [("end_date", "before_start")]
    assert with_start.status_code == 201


@pytest.mark.parametrize("month", ["0000-01", "9999-12", "1899-12", "3000-01"])
async def test_calendar_months_outside_the_supported_years_are_refused(api: Api, month: str):
    await api.get(f"/stats/calendar?month={month}", status=422)


@pytest.mark.parametrize("month", ["1900-01", "1999-12", "2999-12"])
async def test_calendar_months_inside_the_supported_years_are_empty(api: Api, month: str):
    calendar = await api.get(f"/stats/calendar?month={month}")

    assert calendar["days"] == []


@pytest.mark.parametrize(
    "cursor",
    [
        cursor_of({"t": "2026-10-29T18:00:00+00:00", "id": 1}),
        cursor_of({"t": "2026-10-29T18:00:00", "id": str(uuid4())}),
        cursor_of({"t": 5, "id": str(uuid4())}),
        cursor_of({"t": "2026-10-29T18:00:00+00:00"}),
        cursor_of([1, 2]),
        cursor_of("[" * 5000),
        cursor_of("[" * 140),
        cursor_of("not json"),
        "***",
        "A" * 201,
    ],
)
async def test_a_crafted_session_cursor_is_refused(api: Api, cursor: str):
    response = await api.client.get(f"/api/v1/sessions?cursor={cursor}", headers=api.headers)

    assert response.status_code == 422
    assert field_codes(response)[0][0].endswith("cursor")


@pytest.mark.parametrize(
    "cursor",
    [
        cursor_of({"o": "x"}),
        cursor_of('{"o": Infinity}'),
        cursor_of({"o": [1]}),
        cursor_of({"o": -5}),
        cursor_of({"o": 2.5}),
        cursor_of({}),
        cursor_of("[" * 5000),
    ],
)
async def test_a_crafted_records_cursor_is_refused(api: Api, cursor: str):
    response = await api.client.get(f"/api/v1/records?cursor={cursor}", headers=api.headers)

    assert response.status_code == 422
    assert field_codes(response)[0][0].endswith("cursor")


async def test_cursors_from_the_server_still_page(api: Api, gym: dict):
    for days_ago in range(3):
        await api.put(strength(gym["id"], [entry("squat", sets(("100", 5)))], days_ago))

    first = await api.get("/sessions?limit=2")
    second = await api.get(f"/sessions?limit=2&cursor={first['next_cursor']}")

    assert len(first["items"]) == 2
    assert len(second["items"]) == 1
    assert second["next_cursor"] is None


@pytest.mark.parametrize(
    ("started_at", "local_date"),
    [
        ("0001-01-01T00:30:00+14:00", "0001-01-01"),
        ("0001-01-01T12:00:00+00:00", "0001-01-01"),
        ("1999-12-31T22:59:59+00:00", "1999-12-31"),
    ],
)
async def test_sessions_before_2000_are_refused(
    api: Api, gym: dict, started_at: str, local_date: str
):
    body = strength(gym["id"], [entry("squat", sets(("100", 5)))])
    body.update(started_at=started_at, local_date=local_date)

    response = await put_session(api, body)

    assert response.status_code == 422
    assert field_codes(response) == [("local_date", "too_early")]


async def test_a_start_time_far_from_the_local_date_does_not_match(api: Api, gym: dict):
    body = strength(gym["id"], [entry("squat", sets(("100", 5)))])
    body.update(started_at="0001-01-01T00:30:00+14:00", local_date="2026-10-29")

    response = await put_session(api, body)

    assert response.status_code == 422
    assert field_codes(response) == [("local_date", "mismatch")]


async def test_a_session_on_the_first_day_of_2000_is_saved(api: Api, gym: dict):
    body = strength(gym["id"], [entry("squat", sets(("100", 5)))])
    start = datetime(1999, 12, 31, 23, tzinfo=UTC)
    body.update(started_at=start.isoformat(), local_date="2000-01-01")

    response = await put_session(api, body)

    assert response.status_code == 201, response.text
