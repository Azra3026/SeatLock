CREATE TABLE IF NOT EXISTS users (
    id            SERIAL PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS events (
    id           SERIAL PRIMARY KEY,
    name         TEXT NOT NULL,
    capacity     INTEGER NOT NULL CHECK (capacity > 0),
    organiser_id INTEGER NOT NULL REFERENCES users(id),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS holds (
    id         SERIAL PRIMARY KEY,
    event_id   INTEGER NOT NULL REFERENCES events(id),
    user_id    INTEGER NOT NULL REFERENCES users(id),
    seats      INTEGER NOT NULL CHECK (seats > 0),
    status     TEXT NOT NULL DEFAULT 'active'
               CHECK (status IN ('active', 'confirmed', 'cancelled', 'expired')),
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS holds_event_idx ON holds (event_id, status, expires_at);

CREATE TABLE IF NOT EXISTS bookings (
    id              SERIAL PRIMARY KEY,
    hold_id         INTEGER NOT NULL UNIQUE REFERENCES holds(id),
    event_id        INTEGER NOT NULL REFERENCES events(id),
    user_id         INTEGER NOT NULL REFERENCES users(id),
    seats           INTEGER NOT NULL CHECK (seats > 0),
    status          TEXT NOT NULL DEFAULT 'confirmed'
                    CHECK (status IN ('confirmed', 'cancelled')),
    idempotency_key TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS bookings_event_idx ON bookings (event_id, status);