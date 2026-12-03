import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import FileResponse
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, Field

from .db import init_db, pool
from .security import current_user, hash_password, make_token, verify_password

HOLD_TTL_SECONDS = int(os.environ.get("HOLD_TTL_SECONDS", "120"))
MAX_SEATS_PER_HOLD = int(os.environ.get("MAX_SEATS_PER_HOLD", "10"))
STATIC_DIR = Path(__file__).parent.parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield
    pool.close()


app = FastAPI(title="SeatLock", lifespan=lifespan)


# ---------------------------------------------------------------- auth

class Credentials(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(min_length=6, max_length=128)


@app.get("/health")
def health():
    with pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"ok": True}


@app.post("/auth/signup", status_code=201)
def signup(body: Credentials):
    email = body.email.strip().lower()
    password_hash = hash_password(body.password)  # hash before taking a pooled connection
    try:
        with pool.connection() as conn:
            user = conn.execute(
                "INSERT INTO users (email, password_hash) VALUES (%s, %s) RETURNING id, email",
                (email, password_hash),
            ).fetchone()
    except UniqueViolation:
        raise HTTPException(409, "Email already registered")
    return {"token": make_token(user["id"]), "user": user}


@app.post("/auth/login")
def login(body: Credentials):
    email = body.email.strip().lower()
    with pool.connection() as conn:
        user = conn.execute(
            "SELECT id, email, password_hash FROM users WHERE email = %s", (email,)
        ).fetchone()
    if not user or not verify_password(body.password, user["password_hash"]):
        raise HTTPException(401, "Invalid email or password")
    return {"token": make_token(user["id"]), "user": {"id": user["id"], "email": user["email"]}}


@app.get("/me")
def me(user=Depends(current_user)):
    return user


# ---------------------------------------------------------------- events

class EventIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    capacity: int = Field(gt=0, le=1_000_000)


# G5: availability is always derived from the tables, never from a stored counter.
EVENT_SQL = """
SELECT e.id, e.name, e.capacity, e.organiser_id,
  COALESCE((SELECT SUM(h.seats) FROM holds h
            WHERE h.event_id = e.id AND h.status = 'active' AND h.expires_at > now()), 0)::int AS active_holds,
  COALESCE((SELECT SUM(b.seats) FROM bookings b
            WHERE b.event_id = e.id AND b.status = 'confirmed'), 0)::int AS confirmed_bookings
FROM events e
"""


def with_available(row: dict) -> dict:
    row["available"] = row["capacity"] - row["active_holds"] - row["confirmed_bookings"]
    return row


@app.post("/events", status_code=201)
def create_event(body: EventIn, user=Depends(current_user)):
    with pool.connection() as conn:
        created = conn.execute(
            "INSERT INTO events (name, capacity, organiser_id) VALUES (%s, %s, %s) RETURNING id",
            (body.name.strip(), body.capacity, user["id"]),
        ).fetchone()
        row = conn.execute(EVENT_SQL + " WHERE e.id = %s", (created["id"],)).fetchone()
    return with_available(row)


@app.get("/events")
def list_events(user=Depends(current_user)):
    with pool.connection() as conn:
        rows = conn.execute(EVENT_SQL + " ORDER BY e.id DESC").fetchall()
    return [with_available(r) for r in rows]


@app.get("/events/{event_id}")
def get_event(event_id: int, user=Depends(current_user)):
    with pool.connection() as conn:
        row = conn.execute(EVENT_SQL + " WHERE e.id = %s", (event_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Event not found")
    return with_available(row)


# ---------------------------------------------------------------- holds

class HoldIn(BaseModel):
    seats: int = Field(ge=1, le=MAX_SEATS_PER_HOLD)


USAGE_SQL = """
SELECT
  COALESCE((SELECT SUM(seats) FROM holds
            WHERE event_id = %(e)s AND status = 'active' AND expires_at > clock_timestamp()), 0)::int AS active_holds,
  COALESCE((SELECT SUM(seats) FROM bookings
            WHERE event_id = %(e)s AND status = 'confirmed'), 0)::int AS confirmed_bookings
"""


@app.post("/events/{event_id}/holds", status_code=201)
def create_hold(event_id: int, body: HoldIn, user=Depends(current_user)):
    with pool.connection() as conn:  # one transaction: commits at the end, rolls back on error
        # G1: lock this event's row. Concurrent holds/confirms for the same event queue up here.
        ev = conn.execute(
            "SELECT id, capacity FROM events WHERE id = %s FOR UPDATE", (event_id,)
        ).fetchone()
        if not ev:
            raise HTTPException(404, "Event not found")

        # Read usage AFTER getting the lock, so we see everything committed before us.
        used = conn.execute(USAGE_SQL, {"e": event_id}).fetchone()
        available = ev["capacity"] - used["active_holds"] - used["confirmed_bookings"]
        if body.seats > available:
            raise HTTPException(409, f"Only {max(available, 0)} seats available")

        hold = conn.execute(
            """INSERT INTO holds (event_id, user_id, seats, expires_at)
               VALUES (%s, %s, %s, clock_timestamp() + make_interval(secs => %s))
               RETURNING id, event_id, user_id, seats, status, expires_at""",
            (event_id, user["id"], body.seats, HOLD_TTL_SECONDS),
        ).fetchone()
    hold["ttl_seconds"] = HOLD_TTL_SECONDS
    return hold


@app.post("/holds/{hold_id}/confirm")
def confirm_hold(
    hold_id: int,
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128),
    user=Depends(current_user),
):
    with pool.connection() as conn:
        head = conn.execute("SELECT event_id, user_id FROM holds WHERE id = %s", (hold_id,)).fetchone()
        if not head:
            raise HTTPException(404, "Hold not found")
        if head["user_id"] != user["id"]:  # G4: owners only
            raise HTTPException(403, "This hold belongs to another user")

        # Lock order is always event -> hold (create_hold only takes the event lock),
        # so deadlocks are impossible. Holding the event lock means no other hold can
        # grab these seats between our expiry check and our commit.
        conn.execute("SELECT id FROM events WHERE id = %s FOR UPDATE", (head["event_id"],))
        hold = conn.execute(
            """SELECT id, event_id, user_id, seats, status, (expires_at <= clock_timestamp()) AS is_expired
               FROM holds WHERE id = %s FOR UPDATE""",
            (hold_id,),
        ).fetchone()

        # G3: if this hold already has a booking, a retry with the same key gets it back.
        existing = conn.execute("SELECT * FROM bookings WHERE hold_id = %s", (hold_id,)).fetchone()
        if existing:
            if existing["idempotency_key"] == idempotency_key:
                return {**existing, "replayed": True}
            raise HTTPException(409, "Hold already confirmed with a different idempotency key")

        # The same key must not be reused for a different hold.
        if conn.execute(
            "SELECT 1 FROM bookings WHERE user_id = %s AND idempotency_key = %s",
            (user["id"], idempotency_key),
        ).fetchone():
            raise HTTPException(409, "Idempotency key already used for a different hold")

        if hold["status"] != "active":
            raise HTTPException(409, f"Hold is {hold['status']}")
        if hold["is_expired"]:
            raise HTTPException(410, "Hold has expired")

        # Turn the hold into a booking in ONE transaction: seats move from
        # "active holds" to "confirmed bookings" atomically, so none are lost or doubled (G5).
        booking = conn.execute(
            """INSERT INTO bookings (hold_id, event_id, user_id, seats, idempotency_key)
               VALUES (%s, %s, %s, %s, %s) RETURNING *""",
            (hold_id, hold["event_id"], user["id"], hold["seats"], idempotency_key),
        ).fetchone()
        conn.execute("UPDATE holds SET status = 'confirmed' WHERE id = %s", (hold_id,))
    return {**booking, "replayed": False}


HOLD_COLS = """id, event_id, user_id, seats, expires_at, created_at,
  CASE WHEN status = 'active' AND expires_at <= now() THEN 'expired' ELSE status END AS status"""


@app.delete("/holds/{hold_id}")
def cancel_hold(hold_id: int, user=Depends(current_user)):
    with pool.connection() as conn:
        hold = conn.execute(
            "SELECT id, user_id, status FROM holds WHERE id = %s FOR UPDATE", (hold_id,)
        ).fetchone()
        if not hold:
            raise HTTPException(404, "Hold not found")
        if hold["user_id"] != user["id"]:  # G4: owners only
            raise HTTPException(403, "This hold belongs to another user")
        if hold["status"] == "confirmed":
            raise HTTPException(409, "Hold already confirmed; cancel the booking instead")
        if hold["status"] == "active":
            conn.execute("UPDATE holds SET status = 'cancelled' WHERE id = %s", (hold_id,))
        row = conn.execute(f"SELECT {HOLD_COLS} FROM holds WHERE id = %s", (hold_id,)).fetchone()
    return row


@app.delete("/bookings/{booking_id}")
def cancel_booking(booking_id: int, user=Depends(current_user)):
    with pool.connection() as conn:
        booking = conn.execute(
            "SELECT * FROM bookings WHERE id = %s FOR UPDATE", (booking_id,)
        ).fetchone()
        if not booking:
            raise HTTPException(404, "Booking not found")
        if booking["user_id"] != user["id"]:  # G4: owners only
            raise HTTPException(403, "This booking belongs to another user")
        if booking["status"] == "confirmed":
            booking = conn.execute(
                "UPDATE bookings SET status = 'cancelled' WHERE id = %s RETURNING *", (booking_id,)
            ).fetchone()
    return booking


@app.get("/me/bookings")
def my_bookings(user=Depends(current_user)):
    with pool.connection() as conn:
        holds = conn.execute(
            """SELECT h.id, h.event_id, e.name AS event_name, h.seats, h.expires_at, h.created_at,
                      CASE WHEN h.status = 'active' AND h.expires_at <= now()
                           THEN 'expired' ELSE h.status END AS status
               FROM holds h JOIN events e ON e.id = h.event_id
               WHERE h.user_id = %s ORDER BY h.id DESC""",
            (user["id"],),
        ).fetchall()
        bookings = conn.execute(
            """SELECT b.id, b.hold_id, b.event_id, e.name AS event_name, b.seats, b.status, b.created_at
               FROM bookings b JOIN events e ON e.id = b.event_id
               WHERE b.user_id = %s ORDER BY b.id DESC""",
            (user["id"],),
        ).fetchall()
    return {"holds": holds, "bookings": bookings}


# ---------------------------------------------------------------- web page

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)