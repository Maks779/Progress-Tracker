"""Limits that keep one account from taking the shared instance: writes, exports, account size."""

from uuid import uuid4

import pytest

from app import limits
from app.rate_limit import Places
from tests.helpers import Api, auth_headers, create_tracker
from tests.sessions.conftest import entry, sets, strength

pytestmark = pytest.mark.anyio


async def put_book(api: Api, book_id: str | None = None):
    return await api.client.put(
        f"/api/v1/books/{book_id or uuid4()}",
        json={"title": "Dune", "total_pages": 412},
        headers=api.headers,
    )


async def test_changes_are_counted_per_account_and_reads_are_not(api: Api, monkeypatch):
    monkeypatch.setattr(limits.writes_by_user, "limit", 3)
    for _ in range(5):
        await api.get("/trackers")

    answers = [(await put_book(api)).status_code for _ in range(4)]
    other = Api(api.client, await auth_headers(api.client, email="sam@example.com"))

    assert answers == [201, 201, 201, 429]
    assert (await put_book(api)).headers["retry-after"]
    assert (await put_book(other)).status_code == 201
    await api.get("/books")


async def test_sign_in_requests_are_not_counted_as_changes(api: Api, monkeypatch):
    monkeypatch.setattr(limits.writes_by_user, "limit", 1)
    await put_book(api)

    refused = await put_book(api)
    login = await api.client.post(
        "/api/v1/auth/login",
        json={"email": "alex@example.com", "password": "correct-horse-battery"},
        headers={"X-Client": "native"},
    )

    assert refused.status_code == 429
    assert login.status_code == 200


async def test_an_account_holds_a_limited_number_of_trackers(api: Api, gym: dict, monkeypatch):
    monkeypatch.setattr(limits, "TRACKERS", 2)
    await create_tracker(api.client, api.headers, "cardio")
    deleted = await api.client.delete(f"/api/v1/trackers/{gym['id']}", headers=api.headers)

    response = await api.client.post(
        "/api/v1/trackers",
        json={"type": "reading", "name": "Books", "color": "reading", "icon": "book-open"},
        headers=api.headers,
    )

    assert deleted.status_code == 204
    assert response.status_code == 409
    assert response.json()["code"] == "limit_reached"
    assert response.json()["detail"] == "This account has reached its limit of 2 trackers."


async def test_an_account_holds_a_limited_number_of_goals(api: Api, gym: dict, monkeypatch):
    monkeypatch.setattr(limits, "GOALS", 1)
    goal = {"tracker_id": gym["id"], "kind": "cumulative", "metric": "sessions", "target": 5}
    first = await api.client.post(
        "/api/v1/goals", json={**goal, "end_date": "2026-12-31"}, headers=api.headers
    )

    second = await api.client.post(
        "/api/v1/goals", json={**goal, "end_date": "2027-06-30"}, headers=api.headers
    )

    assert first.status_code == 201
    assert second.status_code == 409


async def test_an_account_holds_a_limited_number_of_custom_exercises(api: Api, monkeypatch):
    monkeypatch.setattr(limits, "EXERCISES", 1)
    body = {"name": "Sled push", "muscle_group": "legs", "equipment": "machine"}
    exercise_id = uuid4()
    first = await api.client.put(f"/api/v1/exercises/{exercise_id}", json=body, headers=api.headers)
    edited = await api.client.put(
        f"/api/v1/exercises/{exercise_id}", json={**body, "name": "Sled pull"}, headers=api.headers
    )

    second = await api.client.put(f"/api/v1/exercises/{uuid4()}", json=body, headers=api.headers)

    assert (first.status_code, edited.status_code) == (201, 200)
    assert second.status_code == 409


async def test_an_account_holds_a_limited_number_of_books(api: Api, monkeypatch):
    monkeypatch.setattr(limits, "BOOKS", 1)
    book_id = str(uuid4())
    await put_book(api, book_id)

    assert (await put_book(api, book_id)).status_code == 200
    assert (await put_book(api)).status_code == 409


async def test_deleted_sessions_still_count_and_a_replaced_one_does_not_twice(
    api: Api, gym: dict, monkeypatch
):
    monkeypatch.setattr(limits, "SESSIONS", 2)
    first = await api.put(strength(gym["id"], [entry("squat", sets(("100", 5)))], 2))
    await api.client.delete(f"/api/v1/sessions/{first['session']['id']}", headers=api.headers)
    second = await api.put(strength(gym["id"], [entry("squat", sets(("100", 5)))], 1))

    replaced = await api.client.put(
        f"/api/v1/sessions/{second['session']['id']}",
        json=strength(gym["id"], [entry("squat", sets(("105", 5)))], 1),
        headers=api.headers,
    )
    third = await api.client.put(
        f"/api/v1/sessions/{uuid4()}",
        json=strength(gym["id"], [entry("squat", sets(("100", 5)))], 0),
        headers=api.headers,
    )
    restored = await api.client.post(
        f"/api/v1/sessions/{first['session']['id']}/restore", headers=api.headers
    )

    assert replaced.status_code == 200
    assert third.status_code == 409
    assert third.json()["detail"] == "This account has reached its limit of 2 sessions."
    assert restored.status_code == 200


async def test_an_account_holds_a_limited_number_of_strength_sets(api: Api, gym: dict, monkeypatch):
    monkeypatch.setattr(limits, "SETS", 5)
    four = sets(("100", 5), ("100", 5), ("100", 5), ("100", 5))
    saved = await api.put(strength(gym["id"], [entry("squat", four)], 1))
    session_id = saved["session"]["id"]
    five = sets(("100", 5), ("100", 5), ("100", 5), ("100", 5), ("100", 5))

    grown = await api.client.put(
        f"/api/v1/sessions/{session_id}",
        json=strength(gym["id"], [entry("squat", five)], 1),
        headers=api.headers,
    )
    another = await api.client.put(
        f"/api/v1/sessions/{uuid4()}",
        json=strength(gym["id"], [entry("bench_press", sets(("60", 8)))], 0),
        headers=api.headers,
    )

    assert grown.status_code == 200
    assert another.status_code == 409
    assert another.json()["detail"] == "This account has reached its limit of 5 strength sets."


async def test_exports_are_counted_per_account(api: Api, gym: dict, monkeypatch):
    monkeypatch.setattr(limits.exports_by_user, "limit", 2)
    paths = ["/api/v1/me/export.json", f"/api/v1/trackers/{gym['id']}/export.csv"] * 2

    answers = [(await api.client.get(path, headers=api.headers)).status_code for path in paths]

    assert answers == [200, 200, 429, 429]
    assert limits.exports_running.taken == 0


async def test_an_export_waits_for_a_free_place_on_the_server(api: Api, gym: dict):
    limits.exports_running.taken = limits.EXPORTS_AT_ONCE

    busy = await api.client.get("/api/v1/me/export.json", headers=api.headers)
    limits.exports_running.give_back()
    free = await api.client.get("/api/v1/me/export.json", headers=api.headers)

    assert busy.status_code == 429
    assert busy.headers["retry-after"] == "10"
    assert free.status_code == 200
    assert limits.exports_running.taken == limits.EXPORTS_AT_ONCE - 1


async def test_a_refused_export_gives_its_place_back(api: Api):
    response = await api.client.get(f"/api/v1/trackers/{uuid4()}/export.csv", headers=api.headers)

    assert response.status_code == 404
    assert limits.exports_running.taken == 0


def test_places_answer_429_when_all_are_taken_and_never_go_below_zero():
    places = Places(2, retry_after_seconds=7)
    places.take()
    places.take()

    with pytest.raises(Exception) as refused:
        places.take()
    places.give_back()
    places.give_back()
    places.give_back()
    places.take()

    assert refused.value.status == 429
    assert refused.value.headers == {"Retry-After": "7"}
    assert places.taken == 1


async def test_settings_count_but_a_password_change_and_deletion_always_go_through(
    api: Api, monkeypatch
):
    monkeypatch.setattr(limits.writes_by_user, "limit", 1)
    first = await api.client.patch("/api/v1/me", json={"theme": "dark"}, headers=api.headers)
    second = await api.client.patch("/api/v1/me", json={"theme": "light"}, headers=api.headers)

    changed = await api.client.post(
        "/api/v1/me/password",
        json={"current_password": "correct-horse-battery", "new_password": "Quiet-Harbor-Maple-7"},
        headers=api.headers,
    )
    deleted = await api.client.post(
        "/api/v1/me/delete", json={"password": "Quiet-Harbor-Maple-7"}, headers=api.headers
    )

    assert (first.status_code, second.status_code) == (200, 429)
    assert changed.status_code == 204
    assert deleted.status_code == 204
