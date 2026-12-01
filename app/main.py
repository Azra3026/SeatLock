from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, Field

from .db import init_db, pool
from .security import current_user, hash_password, make_token, verify_password


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield
    pool.close()


app = FastAPI(title="SeatLock", lifespan=lifespan)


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
    try:
        with pool.connection() as conn:
            user = conn.execute(
                "INSERT INTO users (email, password_hash) VALUES (%s, %s) RETURNING id, email",
                (email, hash_password(body.password)),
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

class EventIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    capacity: int = Field(gt=0, le=1_000_000)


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
        rows = conn.execute(EVENT_SQL + " ORDER BY e.id").fetchall()
    return [with_available(r) for r in rows]


@app.get("/events/{event_id}")
def get_event(event_id: int, user=Depends(current_user)):
    with pool.connection() as conn:
        row = conn.execute(EVENT_SQL + " WHERE e.id = %s", (event_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Event not found")
    return with_available(row)