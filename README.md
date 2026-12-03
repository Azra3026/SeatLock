# SeatLock

Booking backend for limited-capacity events. Users can create events, hold seats for a limited time, and confirm holds into bookings, with no overselling under concurrent load.

- **Live:** https://seatlock-t136.onrender.com (free tier: the first request after idle can take ~50 seconds)
- **API docs:** https://seatlock-t136.onrender.com/docs

## Stack
FastAPI, PostgreSQL (Neon), psycopg 3 with a connection pool, JWT auth, plain HTML/JS front end. Hosted on Render.

## How each guarantee is enforced

| Guarantee | How |
|---|---|
| **G1 No oversell** | Every hold and confirm first locks the event's row (`SELECT ... FOR UPDATE`). Requests for the same event queue up, then each checks availability and inserts. The check and the insert can never interleave. |
| **G2 Holds expire by themselves** | Each hold stores `expires_at`. Availability only counts holds where `expires_at > clock_timestamp()`, so an expired hold stops counting immediately. No background job is needed. |
| **G3 Idempotent confirm** | Confirm requires an `Idempotency-Key` header. The hold row is locked, `bookings.hold_id` is UNIQUE, and `(user_id, idempotency_key)` is UNIQUE. A retry with the same key returns the original booking (`replayed: true`) instead of creating a second one. |
| **G4 Owners only** | Every hold and booking action compares the row's owner to the logged-in user on the server and returns 403 on mismatch. |
| **G5 Books reconcile** | There is no stored counter. `available = capacity - active unexpired holds - confirmed bookings`, always computed from the tables. Confirm moves seats from holds to bookings in one transaction. |

## API summary
- `POST /auth/signup`, `POST /auth/login`, `GET /me`
- `POST /events`, `GET /events`, `GET /events/{id}`
- `POST /events/{id}/holds` (body: `{"seats": n}`)
- `POST /holds/{id}/confirm` (header: `Idempotency-Key`)
- `DELETE /holds/{id}`, `DELETE /bookings/{id}`
- `GET /me/bookings`

## Run locally
1. Create a Neon (Postgres) database.
2. Create `.env` with `DATABASE_URL`, `SECRET_KEY` and `HOLD_TTL_SECONDS=120`.
3. Run:
```
python -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
python -m uvicorn app.main:app --port 8001
```
4. Open http://localhost:8001

## Tests
Black-box tests that call the running server over HTTP with concurrent requests.
```
python -m pytest -v -k "not g2"      # server TTL 120
python -m pytest -v -k g2            # restart server with HOLD_TTL_SECONDS=10
```
To test the live site, set `BASE_URL` first.

## Trade-offs
- A row lock per event serialises bookings for one event. This is simple and provably correct, and events do not block each other.
- Expiry is checked at read time, not by a cleanup job, so nothing can be missed. Expired rows stay in the table, marked as expired when displayed.
- The front end polls every 3 seconds instead of using websockets.