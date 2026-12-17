# fixture-cadence rebased onto the live release 64f58901 (2026-12-17)

Branch `fixture-cadence-r2` = `main` 64f58901 (the forecast retry fix, live since 2026-12-17 04:07Z) + the three
commits of `fixture-cadence` (3dc5710f, 7e3bac4f, 776ae9c7), cherry-picked with `-x`. The published
`fixture-cadence` branch is left as it was.

- Conflicts: two, both in the constants block of `sync_scheduler.py`, where 3dc5710f added
  `FORECASTS_SLOT_SPACING_SECONDS` beside the retry fix's `FORECASTS_PROVIDER_RETRY_MAX`. The first was resolved by
  keeping both; the second by dropping the spacing constant, because 7e3bac4f removed it. No logic conflicted:
  `git diff 776ae9c7 HEAD -- backend/app backend/tests` is exactly the retry fix (4 files, +299 / -10).
- What the candidate adds:
  - a re-issued league listing joins its stored row only after a withdrawal was observed (`MatchRegistry.observe_listing`);
  - every ingestion path names the fresh answer before storing it;
  - the forecasts task runs on a UTC grid anchored at 12:12 (`SYNC_FORECASTS_SLOT_ANCHOR_UTC`, default `"12:12"`);
  - a re-check waits one hour after a competition's fetch (`RECHECK_MIN_GAP`).

  It needs no migration and no `.env` change.
- How the two interact: grid slots apply to ordinary passes. The recovery retries (5/10/20 min) and the
  provider-failure retries (5/10 min) keep their own timing, as the candidate's design note already said for retries.

## Evidence (isolated)
The throwaway services were PostgreSQL 17 on 127.0.0.1:5440 (`forecast_race_test`, `timezone = 'UTC'`, the five
schemas created first) and Redis on 127.0.0.1:6390. Both are the targets `isolation_targets.json` approves.
Every target was given literally in a clean environment, with no provider key, the scheduler and email off, and
the real-Redis lease tests included.

| Run | Result |
|---|---|
| `full-backend-suite-utc.log` | **2100 passed, 0 failed, 7 skipped** (the PostgreSQL race tests, which need a second database) |
| `affected-suites-repeated-5.log` (cadence, superseded listings, listing observation, provider retry, recovery, scheduler) | 199 passed in each of 5 runs |
