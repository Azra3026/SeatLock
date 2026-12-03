# PROMPTS.md: where the AI was wrong and what I did

## 1. Expiry used the wrong clock
- **Problem:** The AI used `now()` for hold expiry. In Postgres, `now()` is the time the transaction started, not the current time, so expiry checks could be slightly off.
- **Fix:** Switched the hold expiry and the confirm check to `clock_timestamp()`. Verified with the G2 test (hold released after TTL).

## 2. Database connections died after idle or sleep
- **Problem:** Signup returned 500 and tests hung. Neon suspends idle databases and my laptop sleeping broke the pooled connections. The AI's first pool settings did not handle dead connections.
- **Fix:** Added a connection health check, max idle and max lifetime, TCP keepalives and a connect timeout in `db.py`. Also kept the laptop awake during tests.

## 3. Tests were too slow and timing was wrong
- **Problem:** About 0.45 s per query to Neon made the first tests take very long, and a 2-second hold expired before my check ran.
- **Fix:** Made the tests lighter and used a 10 s TTL with a sleep of TTL + 3 s for the expiry test.

## 4. Test reused the same idempotency key
- **Problem:** The reconcile test failed randomly with 409 because the same key was reused for different holds.
- **Fix:** Use a fresh uuid per confirm in the test. The server was correct to reject the reuse.

## 5. Create Event button did nothing
- **Problem:** The page's function `createEvent` clashed with the browser's built-in `document.createEvent`, which caused a TypeError.
- **Fix:** Found the error in the browser console and renamed it to `addEvent`.

## 6. Confirm could race with hold expiry
- **Problem:** Confirm checked that a hold was still valid but did not lock the event row. A hold could expire, another user could take its seats, and the late confirm could still commit, breaking "no oversell".
- **Fix:** Confirm now locks the event row first, then the hold (the same order everywhere, so no deadlock). Re-ran all guarantee tests locally and on the live site.