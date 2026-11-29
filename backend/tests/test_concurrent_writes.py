"""Requests that write the same thing at the same moment: a double tap, an outbox retry.

These tests commit for real, one database session per request as in production, so the
requests overlap inside PostgreSQL. Their accounts are deleted afterwards.
"""

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.database import get_db
from app.main import app
from tests.helpers import auth_headers, create_tracker
from tests.sessions.conftest import entry, sets, strength

pytestmark = pytest.mark.anyio

EMAIL_PREFIX = "race-"


@pytest.fixture
async def live(engine: AsyncEngine) -> AsyncIterator[AsyncClient]:
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def own_session() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = own_session
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM user_account WHERE email LIKE :prefix"),
                {"prefix": f"{EMAIL_PREFIX}%"},
            )


async def headers_for(client: AsyncClient) -> dict[str, str]:
    return await auth_headers(client, email=f"{EMAIL_PREFIX}{uuid4().hex[:8]}@example.com")


async def at_once(*requests) -> list[Any]:
    return await asyncio.gather(*requests)


async def test_the_same_new_session_twice_at_once_is_created_then_replaced(live: AsyncClient):
    headers = await headers_for(live)
    gym = await create_tracker(live, headers, "strength")

    for _ in range(3):
        session_id = uuid4()
        body = strength(gym["id"], [entry("squat", sets(("100", 5)))])
        answers = await at_once(
            live.put(f"/api/v1/sessions/{session_id}", json=body, headers=headers),
            live.put(f"/api/v1/sessions/{session_id}", json=body, headers=headers),
        )
        assert sorted(answer.status_code for answer in answers) == [200, 201]

    history = await live.get("/api/v1/sessions", headers=headers)
    assert len(history.json()["items"]) == 3


async def test_the_same_new_book_twice_at_once_is_created_then_updated(live: AsyncClient):
    headers = await headers_for(live)
    body = {"title": "Dune", "total_pages": 412}

    for _ in range(3):
        book_id = uuid4()
        answers = await at_once(
            live.put(f"/api/v1/books/{book_id}", json=body, headers=headers),
            live.put(f"/api/v1/books/{book_id}", json=body, headers=headers),
        )
        assert sorted(answer.status_code for answer in answers) == [200, 201]


async def test_the_same_new_exercise_twice_at_once_is_created_then_updated(live: AsyncClient):
    headers = await headers_for(live)
    body = {"name": "Sled push", "muscle_group": "legs", "equipment": "machine"}

    for _ in range(3):
        exercise_id = uuid4()
        answers = await at_once(
            live.put(f"/api/v1/exercises/{exercise_id}", json=body, headers=headers),
            live.put(f"/api/v1/exercises/{exercise_id}", json=body, headers=headers),
        )
        assert sorted(answer.status_code for answer in answers) == [200, 201]


async def test_the_same_goal_twice_at_once_is_created_once(live: AsyncClient):
    headers = await headers_for(live)
    gym = await create_tracker(live, headers, "strength")
    body = {
        "tracker_id": gym["id"],
        "kind": "frequency",
        "period": "week",
        "metric": "sessions",
        "target": 3,
    }

    answers = await at_once(
        live.post("/api/v1/goals", json=body, headers=headers),
        live.post("/api/v1/goals", json=body, headers=headers),
    )

    assert sorted(answer.status_code for answer in answers) == [201, 409]
    assert {answer.json().get("code") for answer in answers} >= {"goal_exists"}


async def test_weekly_goals_created_at_once_pin_exactly_one(live: AsyncClient):
    headers = await headers_for(live)
    run = await create_tracker(live, headers, "cardio")
    weekly = [
        {"kind": "frequency", "metric": "sessions", "target": 3},
        {"kind": "amount", "metric": "distance", "target": 20_000},
        {"kind": "amount", "metric": "duration", "target": 7200},
    ]

    answers = await at_once(
        *(
            live.post(
                "/api/v1/goals",
                json={"tracker_id": run["id"], "period": "week", **goal},
                headers=headers,
            )
            for goal in weekly
        )
    )

    assert [answer.status_code for answer in answers] == [201, 201, 201]
    goals = (await live.get("/api/v1/goals", headers=headers)).json()["items"]
    assert sum(goal["is_pinned"] for goal in goals) == 1


async def test_pinning_two_goals_at_once_leaves_one_pinned(live: AsyncClient):
    headers = await headers_for(live)
    run = await create_tracker(live, headers, "cardio")
    ids = []
    for goal in (
        {"kind": "frequency", "metric": "sessions", "target": 3},
        {"kind": "amount", "metric": "distance", "target": 20_000},
        {"kind": "amount", "metric": "duration", "target": 7200},
    ):
        created = await live.post(
            "/api/v1/goals",
            json={"tracker_id": run["id"], "period": "week", **goal},
            headers=headers,
        )
        ids.append(created.json()["id"])

    answers = await at_once(
        *(
            live.patch(f"/api/v1/goals/{goal_id}", json={"is_pinned": True}, headers=headers)
            for goal_id in ids[1:]
        )
    )

    assert [answer.status_code for answer in answers] == [200, 200]
    goals = (await live.get("/api/v1/goals", headers=headers)).json()["items"]
    assert sum(goal["is_pinned"] for goal in goals) == 1
