# Two backend tests failing on 45c8b0cf: the PostgreSQL session time zone

Date: 2026-12-17 UTC (runs 03:48 to 03:53Z). Fix: ff1c78b6 on branch `claude/quirky-hodgkin-749565`,
neither merged nor deployed.

## What failed

On the live release 45c8b0cf (and, identically, on `forecast-retry` 4b3fa1e6), against a throwaway
Homebrew PostgreSQL 17 cluster on 127.0.0.1:5440 and a throwaway Redis on 127.0.0.1:6390:

1. `tests/services/test_scheduler_recovery.py::test_a_pass_missed_inside_the_live_window_recovers_with_nobody_forcing_anything`:
   `settled(db, prediction)` is None after the live task stores the 2-1 and the settle task runs.
   The settle task logs `0 match(es) considered`.
2. `tests/api/test_data_providers_match_data.py::test_status_and_the_lean_endpoint_carry_the_same_blocked_block_without_spending_anything`:
   `block["since"]` is `2027-01-15T22:46:51-05:00`, where `2027-01-16T03:46:51+00:00` was expected.
   It is the same instant, written at a different offset.

## Root cause: the cluster's `TimeZone`, not the PostgreSQL version

`initdb` writes the host's zone into `postgresql.conf`, so the Homebrew cluster runs at
`timezone = 'America/New_York'`. The Docker image the suite normally uses (`postgres:15-alpine`,
backend/README.md) and the live server run in UTC: the read-only inventory of
`soccer_predictions_postgres` on 2026-10-21 (docs/evidence/expert-fixes-2026-10-20/final-qa-inventory.log)
renders `now()` as `+00` and records "the server TimeZone is UTC".

The same PostgreSQL 17 cluster, with only the session zone changed through libpq's `PGTZ`:

| session zone | 45c8b0cf full suite | ff1c78b6 full suite |
|---|---|---|
| America/New_York (cluster default) | 2 failed, 2001 passed, 15 skipped, exit 1 | 2007 passed, 15 skipped, exit 0 |
| UTC | 2003 passed, 15 skipped, exit 0 | 2007 passed, 15 skipped, exit 0 |
| Asia/Tokyo | 1 failed (test 2), 2002 passed, 15 skipped, exit 1 | 2007 passed, 15 skipped, exit 0 |

The extra 4 tests in the ff1c78b6 runs are the new regression tests: 2 tests × 2 zones.

### Test 1: settlement's window compared a naive column with an aware bound

`SyncScheduler._run_settle` passes `services.match.now`, which is an aware datetime, as `end` to
`SettlementService.settle_range`, and `eligible_matches` filtered `Match.match_date < end` with it.
`match_date` is `timestamp without time zone`. PostgreSQL compares it with a `timestamptz` parameter
by reading the column in the session zone. At New York's offset, the 18:45 kickoff reads as 22:45 UTC,
which is later than the clock's 20:35 UTC. So the match fell outside the window, and settlement
never saw it:

    select timestamp '2026-09-24 18:45' < timestamptz '2026-09-24 20:35+00'  -- false under America/New_York

The other callers (`window_bounds`, used by the admin endpoint and the measurement read) already
pass naive UTC, as the docstring says, and `MatchRegistry` normalizes with `_naive_utc`. The
scheduler was the only caller that passed aware bounds. In a zone ahead of UTC the error runs the
other way, toward the window's lower bound, which this test does not exercise. That is why it
passes under Asia/Tokyo.

### Test 2: the stamp came back at the session's offset

`last_provider_writes` casts the JSONB stamp to `timestamptz`, which psycopg2 returns at the
session offset. The code normalized naive values to UTC but passed aware values through unchanged.
So the status block's `since` (and the lean endpoint's) was rendered in the server's zone.

## Is either a bug in live behaviour?

No, not on the live server as it is configured: its session zone is UTC, and under UTC both code
paths give the right answer. The full suite passes on 45c8b0cf under UTC, 2003 passed and 0 failed.
Both are latent defects that depend on the environment. If the server's (or a connection's)
`TimeZone` ever stopped being UTC, test 1's path would shift the settle window by that offset. A
zone behind UTC delays a match that kicked off within the offset until a later pass. A zone ahead
of UTC drops matches near the lookback floor out of the window early. Test 2's path would serve
`since` at a non-UTC offset, which is the right instant in a different form.

## Fix (ff1c78b6)

- `settlement.eligible_matches` converts aware bounds to naive UTC.
- `match_data_service.last_provider_writes` converts aware values to UTC.

Both are no-ops on a UTC session. The new tests pin the session zone with
`set_config('TimeZone', …, true)` inside the test transaction, so they catch a regression on any
cluster, including a UTC one. They fail on the unfixed code in both zones
(`new-regression-tests-on-unfixed-code.log`, run with the two app files put back to 45c8b0cf):
4 failed. ff1c78b6 merges cleanly onto 4b3fa1e6, which touches none of the four files.

## How the runs were made

`runpytest.sh.txt` is the exact wrapper: `env -i`, every target written out as a literal,
`-o addopts=` (no coverage). It ran from the worktree's `backend/` with `venv311` linked to the main
checkout's venv and no `backend/.env`. The target guard approved every run (its line is at the end
of each log). Nothing ran against the live PostgreSQL (:5432), the live Redis (:6379), or the
backend on :8000.
