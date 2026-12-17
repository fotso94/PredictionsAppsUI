"""
A forecasts pass stopped by a provider that did not answer is retried within minutes, not hours.

WHAT HAPPENED, 2 December 2026 (live release 45c8b0cf). The day's forecast pass ran at 13:41Z. It
fetched the first competitions of its plan, then GameForecast timed out on La Liga's turn. Any provider
error ends the pass, and the scheduler backed the task off its own interval: six hours. The next pass
came at 19:48Z. Ten fixtures (eight Premier League, two La Liga) were on screen without that day's
forecast at six hours and at one hour before kick-off, while the allowance stood unused
(the forecast-coverage measurement of 2026-12-17).

WHAT HOLDS NOW. A pass that a provider stopped by not answering - no connection, a timeout, a 5xx -
reports `retryable`, and the scheduler retries it on the recovery schedule (5 minutes, then 10), at
most FORECASTS_PROVIDER_RETRY_MAX times in one episode, buying only the turns still owed, never before
the pause the failure set; then the ordinary backoff applies. A rejected request (4xx), refused
credentials and a spent quota keep the wait they always had. The failure is recorded as one: the
streak grows and `last_error` says why; only the wait is short. The episode lives in Redis, so a
restart neither resets it nor repeats finished work.

The decisive tests import nothing this change added, so this file runs against the previous
implementation, where they fail for the six-hour wait. The network is closed: the provider is a stub.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from app.services import forecast_service as fs
from app.services.forecast_service import SYNC_LOCK_KEY
from app.services.providers.base import ProviderAuthError, ProviderQuotaError, ProviderUnavailableError
from app.services.sync_lease import SyncLease
from app.services.sync_scheduler import TASK_FORECASTS, SyncScheduler
from tests.services.test_forecast_refresh_policy import PROVIDER, Harness
from tests.services.test_sync_scheduler import Clock, LockingFakeRedis

#: The day's pass ran at 13:41Z, after the 12:00Z publication hour.
START = datetime(2026, 12, 2, 13, 41, tzinfo=timezone.utc)
#: Plan order is by first kick-off; La Liga's turn is the one that timed out.
KEYS = ["serie_a", "bundesliga", "la_liga", "ligue_1", "premier_league"]
KICKOFFS = {"serie_a": START.replace(hour=15, minute=0), "bundesliga": START.replace(hour=15, minute=30),
            "la_liga": START.replace(hour=18, minute=0), "ligue_1": START.replace(hour=18, minute=45),
            "premier_league": START.replace(hour=19, minute=30)}
OWED = ["la_liga", "ligue_1", "premier_league"]
SIX_HOURS = timedelta(hours=6)
LOCK = SYNC_LOCK_KEY.format(provider=PROVIDER)


@pytest.fixture
def clock():
    return Clock(START)


@pytest.fixture
def redis(clock):
    return LockingFakeRedis(clock=clock)


def scheduler_over(h: Harness, clock: Clock) -> SyncScheduler:
    """The shipped scheduler, built afresh for every pass - as a restart would build it."""
    return SyncScheduler(session_factory=lambda: MagicMock(), cache=h.cache, now=clock,
                         match_service_factory=lambda db: MagicMock(),
                         forecast_service_factory=lambda _db: h.new_service(), tasks=[TASK_FORECASTS],
                         close_sessions=False, budget_client=h.redis)


def run(h: Harness, clock: Clock) -> dict:
    return scheduler_over(h, clock).run_once(only=[TASK_FORECASTS])["tasks"][TASK_FORECASTS]


def state(h: Harness, clock: Clock) -> dict:
    return scheduler_over(h, clock).state(TASK_FORECASTS)


def next_due(h: Harness, clock: Clock) -> datetime:
    return datetime.fromisoformat(state(h, clock)["next_due_at"])


def failing(h: Harness, key: str, exc_factory, times: int = 10 ** 6) -> dict:
    """`key`'s request is charged (the allowance is consumed before the call leaves, as in the real
    provider), then fails with `exc_factory()`, `times` times. Returns a counter of failures."""
    answer = h.provider.get_forecasts
    count = {"failed": 0}

    def maybe_failing(k, date_from, date_to):
        if k == key and count["failed"] < times:
            h.budget.consume(1, reason="fetch")
            count["failed"] += 1
            raise exc_factory()
        return answer(k, date_from, date_to)

    h.provider.get_forecasts = maybe_failing
    return count


def timeout():
    return ProviderUnavailableError("GameForecastAPI: network error: The read operation timed out", provider=PROVIDER)


def fetched(h: Harness) -> list:
    return [key for key, _ in h.provider.calls]


# ================================================================== 1. the incident, and the fix
def test_a_provider_timeout_mid_pass_is_retried_within_minutes_and_buys_only_what_was_owed(clock, redis):
    """Before: the pass was backed off six hours (13:41Z -> 19:48Z). Now the retry comes five minutes
    later, from a scheduler built afresh (a restart), and buys exactly the three competitions owed."""
    h = Harness(clock, redis, keys=KEYS, kickoffs=KICKOFFS)
    failing(h, "la_liga", timeout, times=1)

    first = run(h, clock)
    assert first["ran"] is True
    report = first["result"]
    assert report["outcome"] == "failed" and report["unfinished"] == OWED
    assert fetched(h) == ["serie_a", "bundesliga"] and h.budget.used_today() == 3, "two answered, one charged and lost"
    due = next_due(h, clock)
    assert due - clock.now <= timedelta(minutes=5), (
        f"the retry waits {due - clock.now}; the previous implementation waited the task's six-hour interval")

    clock.now = due
    second = run(h, clock)
    assert second["result"]["outcome"] == "completed"
    assert fetched(h) == ["serie_a", "bundesliga"] + OWED, "nothing bought twice"
    assert h.budget.used_today() == 6
    after = state(h, clock)
    assert after["consecutive_failures"] == 0 and "recovery" not in after
    assert after["last_recovery"]["ended"] == "completed" and after["last_recovery"]["attempts"] == 1
    # Every owed competition had the day's forecast hours before its first kick-off.
    assert all(clock.now < KICKOFFS[key] - timedelta(hours=1) for key in OWED)


def test_the_failed_pass_says_why_and_the_task_records_the_failure_with_a_short_wait(clock, redis):
    h = Harness(clock, redis, keys=KEYS, kickoffs=KICKOFFS)
    failing(h, "la_liga", timeout, times=1)
    report = run(h, clock)["result"]
    assert report["provider_failure"] == "unavailable" and report["retryable"] is True
    s = state(h, clock)
    assert s["consecutive_failures"] == 1 and "timed out" in s["last_error"], "the failure is recorded as one"
    assert s["backoff_seconds"] is None, "not the exponential backoff"
    assert s["recovery"]["provider_attempts"] == 1 and s["recovery"]["provider_failure"] == "unavailable"
    assert s["recovery"]["unfinished"] == OWED and s["recovery"]["retry_at"] == s["next_due_at"]


# ================================================================== 2. bounded
def test_an_outage_that_lasts_is_retried_twice_then_backed_off_as_ever(clock, redis):
    h = Harness(clock, redis, keys=KEYS, kickoffs=KICKOFFS)
    failing(h, "la_liga", timeout)                       # down for the rest of the day
    waits = []
    for _ in range(3):
        before = clock.now
        result = run(h, clock)["result"]
        assert result["outcome"] == "failed"
        due = next_due(h, clock)
        waits.append(due - before)
        clock.now = due
    assert waits[0] <= timedelta(minutes=5) and waits[1] <= timedelta(minutes=10)
    assert waits[2] >= timedelta(hours=1), f"after two retries the ordinary backoff applies, not {waits[2]}"
    s = state(h, clock)
    assert "recovery" not in s and s["last_recovery"]["provider_attempts"] == 2 and s["last_recovery"].get("exhausted_at")
    assert fetched(h) == ["serie_a", "bundesliga"], "the retries never re-bought what the first pass had"
    assert h.budget.used_today() == 2 + 3, "one charged request per failing attempt, nothing more"


def test_a_5xx_answer_is_retried_like_a_timeout(clock, redis):
    h = Harness(clock, redis, keys=KEYS, kickoffs=KICKOFFS)
    failing(h, "la_liga", lambda: ProviderUnavailableError("GameForecastAPI: upstream error (HTTP 503)",
                                                           provider=PROVIDER, status_code=503), times=1)
    run(h, clock)
    assert next_due(h, clock) - clock.now <= timedelta(minutes=5)


def test_the_retry_never_comes_before_the_pause_the_failure_set(clock, redis, monkeypatch):
    monkeypatch.setattr(fs, "UNAVAILABLE_COOLDOWN_SECONDS", 15 * 60)
    h = Harness(clock, redis, keys=KEYS, kickoffs=KICKOFFS)
    failing(h, "la_liga", timeout, times=1)
    run(h, clock)
    assert next_due(h, clock) - clock.now == timedelta(minutes=15)


# ================================================================== 3. what a retry cannot fix keeps its wait
@pytest.mark.parametrize("exc_factory, kind", [
    (lambda: ProviderUnavailableError("GameForecastAPI: request rejected (HTTP 400): bad league",
                                      provider=PROVIDER, status_code=400), "rejected"),
    (lambda: ProviderAuthError("GameForecastAPI: authentication rejected (HTTP 401)", provider=PROVIDER,
                               status_code=401), "auth"),
    (lambda: ProviderQuotaError("GameForecastAPI: rate limit or quota exceeded (HTTP 429)", provider=PROVIDER,
                                status_code=429), "quota"),
])
def test_a_rejected_request_refused_credentials_or_a_spent_quota_keep_the_ordinary_wait(clock, redis, exc_factory, kind):
    h = Harness(clock, redis, keys=KEYS, kickoffs=KICKOFFS)
    failing(h, "la_liga", exc_factory, times=1)
    report = run(h, clock)["result"]
    assert report["outcome"] == "failed" and report["provider_failure"] == kind and report["retryable"] is False
    s = state(h, clock)
    assert "recovery" not in s and s["consecutive_failures"] == 1
    assert next_due(h, clock) - clock.now >= timedelta(minutes=30), "the ordinary wait, as before"


# ================================================================== 4. one episode, whatever it meets
def test_a_retry_that_finds_the_lease_held_stays_in_the_same_episode_and_then_completes(clock, redis):
    h = Harness(clock, redis, keys=KEYS, kickoffs=KICKOFFS)
    failing(h, "la_liga", timeout, times=1)
    run(h, clock)
    clock.now = next_due(h, clock)
    other = SyncLease(redis, LOCK, 300)
    assert other.acquire()
    held = run(h, clock)["result"]
    assert held["outcome"] == "deferred" and held.get("lease_held") is True
    assert state(h, clock)["recovery"]["attempts"] == 2
    assert other.release()
    clock.now = next_due(h, clock)
    done = run(h, clock)["result"]
    assert done["outcome"] == "completed" and fetched(h) == ["serie_a", "bundesliga"] + OWED
    assert "recovery" not in state(h, clock)


def test_a_completed_day_needs_no_retry(clock, redis):
    h = Harness(clock, redis, keys=KEYS, kickoffs=KICKOFFS)
    report = run(h, clock)["result"]
    assert report["outcome"] == "completed" and report.get("retryable") in (None, False)
    s = state(h, clock)
    assert "recovery" not in s and next_due(h, clock) - clock.now >= timedelta(hours=1)
