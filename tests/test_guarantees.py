"""Black-box tests of guarantees G1-G5 against a running server.

    python -m pytest -v -k "not g2"     # normal run (HOLD_TTL_SECONDS=120)
    python -m pytest -v -k g2           # expiry test (needs HOLD_TTL_SECONDS=2)

Load can be raised for a deployed server:
    $env:BASE_URL="https://your-app.onrender.com"; $env:RACERS="60"; $env:CAPACITY="10"
"""
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

BASE = os.environ.get("BASE_URL", "http://localhost:8001")
RACERS = int(os.environ.get("RACERS", "12"))      # simultaneous hold requests in the G1 test
CAPACITY = int(os.environ.get("CAPACITY", "5"))   # seats in the G1 event
RACES = int(os.environ.get("RACES", "4"))         # repeated last-seat races


def client(token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.Client(base_url=BASE, headers=headers, timeout=180)


def new_user():
    with client() as c:
        r = c.post("/auth/signup", json={"email": f"{uuid.uuid4().hex}@test.dev", "password": "secret123"})
        assert r.status_code == 201, r.text
        return r.json()["token"]


def new_event(token, capacity):
    with client(token) as c:
        r = c.post("/events", json={"name": "t-" + uuid.uuid4().hex[:6], "capacity": capacity})
        assert r.status_code == 201, r.text
        return r.json()["id"]


def get_event(token, event_id):
    with client(token) as c:
        return c.get(f"/events/{event_id}").json()


def hold(token, event_id, seats=1):
    with client(token) as c:
        return c.post(f"/events/{event_id}/holds", json={"seats": seats})


@pytest.fixture(scope="module")
def tokens():
    """Eight users, created once and shared by all tests."""
    with ThreadPoolExecutor(4) as ex:
        return list(ex.map(lambda _: new_user(), range(8)))


def test_g1_no_oversell_under_concurrency(tokens):
    organiser = tokens[0]
    event_id = new_event(organiser, CAPACITY)
    with ThreadPoolExecutor(RACERS) as ex:
        codes = list(ex.map(lambda i: hold(tokens[i % len(tokens)], event_id, 1).status_code, range(RACERS)))
    assert codes.count(201) == CAPACITY, codes
    assert all(c == 409 for c in codes if c != 201), codes
    ev = get_event(organiser, event_id)
    assert ev["active_holds"] + ev["confirmed_bookings"] <= ev["capacity"]
    assert ev["available"] == 0


def test_g1_last_seat_race_repeated(tokens):
    organiser, a, b = tokens[0], tokens[1], tokens[2]
    for _ in range(RACES):
        event_id = new_event(organiser, 1)
        with ThreadPoolExecutor(2) as ex:
            futures = [ex.submit(hold, a, event_id), ex.submit(hold, b, event_id)]
            codes = sorted(f.result().status_code for f in futures)
        assert codes == [201, 409], codes


def test_g2_holds_release_themselves(tokens):
    organiser, user = tokens[0], tokens[1]
    event_id = new_event(organiser, 2)
    r = hold(user, event_id, 2)
    assert r.status_code == 201
    ttl = r.json()["ttl_seconds"]
    if ttl > 15:
        pytest.skip("start the server with HOLD_TTL_SECONDS=10 to run this test")
    assert get_event(organiser, event_id)["available"] == 0   # still held
    time.sleep(ttl + 3)                                        # let the TTL pass
    assert get_event(organiser, event_id)["available"] == 2   # seats came back by themselves
    assert hold(organiser, event_id, 2).status_code == 201    # and can be booked again


def test_g3_confirm_is_idempotent_even_concurrently(tokens):
    organiser, user = tokens[0], tokens[1]
    event_id = new_event(organiser, 5)
    hold_id = hold(user, event_id, 2).json()["id"]
    key = uuid.uuid4().hex

    def confirm(_):
        with client(user) as c:
            return c.post(f"/holds/{hold_id}/confirm", headers={"Idempotency-Key": key})

    with ThreadPoolExecutor(8) as ex:
        responses = list(ex.map(confirm, range(8)))
    assert all(r.status_code == 200 for r in responses), [r.text for r in responses]
    assert len({r.json()["id"] for r in responses}) == 1
    ev = get_event(organiser, event_id)
    assert ev["confirmed_bookings"] == 2 and ev["available"] == 3
    with client(user) as c:
        mine = c.get("/me/bookings").json()["bookings"]
    assert len([b for b in mine if b["hold_id"] == hold_id]) == 1


def test_g4_owners_only(tokens):
    organiser, owner, other = tokens[0], tokens[1], tokens[2]
    event_id = new_event(organiser, 5)
    hold_id = hold(owner, event_id, 1).json()["id"]
    with client(other) as c:
        assert c.post(f"/holds/{hold_id}/confirm", headers={"Idempotency-Key": "x"}).status_code == 403
        assert c.delete(f"/holds/{hold_id}").status_code == 403
    with client(owner) as c:
        r = c.post(f"/holds/{hold_id}/confirm", headers={"Idempotency-Key": "k1"})
        assert r.status_code == 200
        booking_id = r.json()["id"]
    with client(other) as c:
        assert c.delete(f"/bookings/{booking_id}").status_code == 403
    with client() as c:
        assert c.get("/events").status_code == 401


def test_g5_books_reconcile_after_mixed_activity(tokens):
    organiser = tokens[0]
    event_id = new_event(organiser, 12)
    with ThreadPoolExecutor(8) as ex:
        responses = list(ex.map(lambda t: hold(t, event_id, 2), tokens))
    ok = [(t, r.json()["id"]) for t, r in zip(tokens, responses) if r.status_code == 201]
    assert len(ok) == 6  # 12 seats, 2 per hold; the other 2 requests must be refused
    assert sorted(r.status_code for r in responses).count(409) == 2

    booking_ids = []
    for i, (token, hold_id) in enumerate(ok):
        with client(token) as c:
            if i < 3:  # confirm three holds
                r = c.post(f"/holds/{hold_id}/confirm", headers={"Idempotency-Key": uuid.uuid4().hex})
                assert r.status_code == 200, r.text
                booking_ids.append(r.json()["id"])
            elif i == 3:  # cancel one hold
                assert c.delete(f"/holds/{hold_id}").status_code == 200
    with client(ok[0][0]) as c:  # cancel one confirmed booking
        assert c.delete(f"/bookings/{booking_ids[0]}").status_code == 200

    ev = get_event(organiser, event_id)
    # 2 bookings left (4 seats) + 2 holds still active (4 seats)
    assert ev["confirmed_bookings"] == 4
    assert ev["active_holds"] == 4
    assert ev["available"] == ev["capacity"] - ev["active_holds"] - ev["confirmed_bookings"] == 4

def test_basic_endpoints_and_validation(tokens):
    email = f"{uuid.uuid4().hex}@test.dev"
    with client() as c:
        assert c.get("/me").status_code == 401
        assert c.get("/events").status_code == 401
        assert c.post("/auth/signup", json={"email": "bad", "password": "secret123"}).status_code == 422
        assert c.post("/auth/signup", json={"email": email, "password": "secret123"}).status_code == 201
        assert c.post("/auth/signup", json={"email": email, "password": "secret123"}).status_code == 409
        assert c.post("/auth/login", json={"email": email, "password": "wrongpass"}).status_code == 401
        r = c.post("/auth/login", json={"email": email, "password": "secret123"})
        assert r.status_code == 200 and "token" in r.json()
    with client(tokens[0]) as c:
        assert c.get("/me").status_code == 200
        assert c.get("/events").status_code == 200
        assert c.post("/events", json={"name": "x", "capacity": 0}).status_code == 422
        assert c.get("/events/999999").status_code == 404
        assert c.post("/events/999999/holds", json={"seats": 1}).status_code == 404
    event_id = new_event(tokens[0], 3)
    assert hold(tokens[1], event_id, 0).status_code == 422
    assert hold(tokens[1], event_id, 50).status_code == 422


def test_cancel_flows_return_seats(tokens):
    organiser, user = tokens[0], tokens[1]
    event_id = new_event(organiser, 2)

    # cancel a hold: seats come back, repeating is safe, a cancelled hold can't be confirmed
    hold_id = hold(user, event_id, 2).json()["id"]
    assert get_event(organiser, event_id)["available"] == 0
    with client(user) as c:
        assert c.delete(f"/holds/{hold_id}").json()["status"] == "cancelled"
        assert c.delete(f"/holds/{hold_id}").status_code == 200
        assert c.post(f"/holds/{hold_id}/confirm", headers={"Idempotency-Key": "c1"}).status_code == 409
    assert get_event(organiser, event_id)["available"] == 2

    # confirm a hold, see it in "my bookings", then cancel the booking: seats come back
    hold_id = hold(user, event_id, 2).json()["id"]
    with client(user) as c:
        assert c.post(f"/holds/{hold_id}/confirm").status_code == 422  # key header is required
        r = c.post(f"/holds/{hold_id}/confirm", headers={"Idempotency-Key": "c2"})
        assert r.status_code == 200
        booking_id = r.json()["id"]
        mine = c.get("/me/bookings").json()
        assert any(b["id"] == booking_id for b in mine["bookings"])
    assert get_event(organiser, event_id)["available"] == 0
    with client(user) as c:
        assert c.delete(f"/bookings/{booking_id}").json()["status"] == "cancelled"
    assert get_event(organiser, event_id)["available"] == 2