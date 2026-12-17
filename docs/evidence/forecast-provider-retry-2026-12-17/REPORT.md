# Forecast pass retried within minutes after a provider timeout (2026-12-17)

## What happened (2 December 2026, live release 45c8b0cf)

The day's forecast pass ran at 13:41Z, fetched the first competitions of its plan, and then
GameForecast timed out on La Liga's turn. Any provider error ends the pass, and the scheduler backed
the forecasts task off its own interval, six hours. The next pass ran at 19:48Z. Ten fixtures (eight
Premier League, two La Liga) were shown without that day's forecast at six hours and at one hour
before kick-off, although the day's allowance was not used up. This was the largest gap the
forecast-coverage measurement of 2 to 16 December found: 115 of 126 confirmed fixtures had a forecast
on screen one hour before kick-off. Neither the allowance nor matching cost any confirmed fixture.

The release already retried a pass interrupted by coordination (a lost or held lease) after 5, 10
and 20 minutes. It deliberately left provider failures on the ordinary backoff.

## What changes

- `ForecastService` names the provider failure that stopped a pass (`provider_failure`):
  - `unavailable`: no answer, a timeout, a 5xx, or a payload that did not parse;
  - `rejected`: a 4xx;
  - `auth`;
  - `quota`.

  A pass is `retryable` when the failure is `unavailable` and turns are still owed. The pass also
  reports the pause it set (`paused_until`).
- `SyncScheduler._record` retries a `retryable` failed pass on the recovery schedule: 5 minutes, then
  10, at most `FORECASTS_PROVIDER_RETRY_MAX = 2` times in one episode. It then applies the ordinary
  backoff.
  - The retry buys only the turns still owed, and never comes before the provider's pause ends.
  - The failure is recorded as one: `consecutive_failures` grows and `last_error` says why. Only the
    wait is short.
  - Why two retries and not three: a retry that meets the same outage spends a request on it,
    because the allowance is charged before the call leaves. Two is what the observed daily use, 5
    to 6 of 8, leaves spare.
  - A rejected request, refused credentials and a spent quota keep the wait they always had.
  - The episode lives in Redis, so a restart keeps it.
- One existing assertion changes meaning: in `test_forecast_recovery.py`, the failure that ends an
  episode is now a rejected request (HTTP 400). A provider that does not answer is retried instead.

## Evidence (isolated)

All runs used throwaway services on the targets `backend/app/core/isolation_targets.json` approves:
PostgreSQL 17 on 127.0.0.1:5440 (`forecast_race_test`) and Redis 8.12 on 127.0.0.1:6390. Every
target was given literally in a clean environment. No provider key was set. The scheduler and email
were off, and the network was closed to providers (the provider is a stub).

| Run | Result |
|---|---|
| `before-new-tests.log` (release 45c8b0cf + the new test file) | **9 failed, 1 passed** |
| `after-new-tests.log` (this branch) | **10 passed** |
| `after-related-suites.log` (service tests matching forecast, scheduler or sync) | 311 passed, 1 failed (pre-existing), 13 skipped |
| `after-backend-full-suite.log` (this branch, real-Redis lease tests included) | **2019 passed, 2 failed (pre-existing), 7 skipped** |
| `before-backend-full-suite-with-new-tests.log` (release + new tests) | 2002 passed, 11 failed (the same 2 + the 9 new), 15 skipped |
| `after-repeated-10.log` (new + recovery + scheduler-recovery files, 10 runs) | 59 passed, 1 failed (pre-existing) in every run |

How the new tests fail on the release:
- The 2 December replay waits **6:00:00** (13:41Z to 19:41Z), against at most 5 minutes now. The
  bounded-outage, 5xx, pause and lease tests fail on the same wait.
- Four tests fail only because the new report field `provider_failure` is missing on the release.

The 2 pre-existing failures fail identically on the release:
- `test_scheduler_recovery::test_a_pass_missed_inside_the_live_window_recovers_with_nobody_forcing_anything`
  (settlement returns no result);
- `test_data_providers_match_data::test_status_and_the_lean_endpoint_carry_the_same_blocked_block_without_spending_anything`.

They are not touched here.

Skipped: 7 PostgreSQL race tests. The guard requires a race database separate from the test
database, and the only other approved test database is on the live cluster's port, which was not
used.

## Correction: the 2 "pre-existing" failures were the throwaway database's time zone

The throwaway PostgreSQL above took the Mac's time zone (America/New_York), because `initdb` copies
the host's zone. The live server, like the `postgres:15-alpine` image, runs in UTC. Under a New York
session both tests fail on the release and on this branch; under UTC both pass. A separate diagnosis
traced them to two timezone-sensitive spots, and fixed them on branch `claude/quirky-hodgkin-749565`
(not part of this change). They have no effect while the database runs in UTC.

Re-run on a throwaway PostgreSQL 17 with `timezone = 'UTC'` (same targets, real-Redis lease tests
included):

| Run | Result |
|---|---|
| `after-backend-full-suite-utc.log` | **2021 passed, 0 failed, 7 skipped** (the 7 PostgreSQL race tests) |
| `after-backend-full-suite-utc-fresh-db-attempt-1.log` | 2011 passed, 10 errors: `test_health` on a brand-new database whose schemas did not exist yet; the re-run above is on the same database once they did |

## Rollout

Not deployed. Deploying needs the owner's approval, a guarded restart of the live backend, and the
release identity the guard expects updated to this branch's head.
