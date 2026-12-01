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