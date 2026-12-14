from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from blast.harness.scheduling import Lease, Slots, Throttle, fair_order, parse_reset, reset_delay


def test_slots_allow_parallel_steps_but_exclude_planner_on_same_task():
    slots = Slots()
    a = slots.try_acquire(("p", "t", "a"), "explorer", "/repo", 3, 3)
    b = slots.try_acquire(("p", "t", "b"), "explorer", "/repo", 3, 3)
    assert a is not None and b is not None
    assert slots.try_acquire(("p", "t", None), "planner", "/repo", 3, 3) is None

    slots.release(a)
    assert slots.try_acquire(("p", "t", None), "planner", "/repo", 3, 3) is None
    slots.release(b)
    planner = slots.try_acquire(("p", "t", None), "planner", "/repo", 3, 3)
    assert planner is not None
    assert slots.try_acquire(("p", "t", "c"), "explorer", "/repo", 3, 3) is None
    assert isinstance(planner, Lease)


def test_slots_enforce_role_and_cwd_limits():
    slots = Slots()
    first = slots.try_acquire(("p", "one", None), "explorer", "/repo-a", 2, 1)
    assert first is not None
    assert slots.try_acquire(("p", "two", None), "explorer", "/repo-a", 2, 1) is None
    second = slots.try_acquire(("p", "two", None), "explorer", "/repo-b", 2, 1)
    assert second is not None
    assert slots.try_acquire(("p", "three", None), "explorer", "/repo-c", 2, 1) is None


def test_throttle_uses_bounded_exponential_backoff_and_resets_on_success():
    throttle = Throttle(initial=2, maximum=4)
    assert throttle.is_open(now=10)
    assert throttle.observe(billing_error=True, outcome="error", now=10) == 2
    assert not throttle.is_open(now=11)
    assert throttle.observe(billing_error=True, outcome="error", now=12) == 4
    assert throttle.observe(billing_error=True, outcome="error", now=16) == 4
    assert throttle.snapshot() == (4, 20)
    assert throttle.observe(billing_error=False, outcome="ok", now=17) is None
    assert throttle.snapshot() == (2, 0)


def test_fair_order_round_robins_projects_and_rotates_cursor():
    items = [("a", "a1"), ("a", "a2"), ("b", "b1"), ("c", "c1"), ("b", "b2")]
    assert fair_order(items, lambda item: item[0]) == [
        ("a", "a1"), ("b", "b1"), ("c", "c1"), ("a", "a2"), ("b", "b2")]
    assert fair_order(items, lambda item: item[0], cursor="a") == [
        ("b", "b1"), ("c", "c1"), ("a", "a1"), ("b", "b2"), ("a", "a2")]


def test_project_total_is_shared_by_roles_and_released_independently():
    slots = Slots()
    first = slots.try_acquire(("a", "t1", "one"), "planner", "/repo", 1, 1, project_limit=1)
    assert first
    assert not slots.try_acquire(("a", "t2", "two"), "explorer", "/repo", 2, 2, project_limit=1)
    assert slots.try_acquire(("b", "t1", "one"), "planner", "/repo", 1, 1, project_limit=1)
    slots.release(first)
    assert slots.try_acquire(("a", "t2", "two"), "explorer", "/repo", 2, 2, project_limit=1)


def test_writers_still_share_worktree_exclusion_across_projects():
    slots = Slots()
    assert slots.try_acquire(("a", "t1", "one"), "implementer", "/repo", 2, 1, shared_cwd=True)
    assert not slots.try_acquire(("b", "t2", "two"), "implementer", "/repo", 2, 1, shared_cwd=True)


def _at(month, day, hour, minute=0, zone="Europe/Berlin", year=2026):
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo(zone))


def test_reset_delay_parses_hints():
    now = _at(12, 14, 10, 51)
    cases = [
        ("You've hit your 5-hour limit \u00b7 resets 11am (Europe/Berlin)", now, 9 * 60),
        ("resets 12:30pm (UTC)", now, (2 * 60 + 39) * 60),  # 10:51 Berlin is 09:51 UTC
        ("resets 14:00 (UTC)", now, (4 * 60 + 9) * 60),
        ("resets Dec 15, 11am (Europe/Berlin)", now, 24 * 3600 + 9 * 60),
        ("resets December 15 at 11am (Europe/Berlin)", now, 24 * 3600 + 9 * 60),
        ("resets Jan 2, 11am (Europe/Berlin)", _at(12, 31, 11), 2 * 86400),
        ("resets Feb 29, 11am (UTC)", _at(2, 28, 11, zone="UTC", year=2028), 86400),
        ("resets Dec 30, 11am (UTC)", now, 16 * 86400 + 3600 + 9 * 60),
        # a dated reset that just passed keeps its own time, so only the rest of the buffer is left
        ("resets Dec 15, 11am (Europe/Berlin)", _at(12, 15, 11) + timedelta(seconds=30), -30),
        ("resets Dec 31, 11:58pm (Europe/Berlin)", _at(1, 1, 0, 3, year=2027), -300),
        ("resets 12am (Europe/Berlin)", _at(12, 14, 23), 3600),
        ("retry after 120 seconds", now, 120),
        ("Retry-After: 90", now, 90),
        ("try again in 5 minutes", now, 300),
        ("try again in 2h", now, 7200),
        ("try again in 1h 30m", now, 5400),
        ("retry in 45 sec.", now, 45),
        # clock skew: a reset that just passed is imminent, not tomorrow
        ("resets 11am (Europe/Berlin)", _at(12, 14, 11, 5), 0),
        ("resets 11:58pm (Europe/Berlin)", _at(12, 14, 0, 5), 0),
        # long past rolls to the next day
        ("resets 11am (Europe/Berlin)", _at(12, 14, 12), 23 * 3600),
        # elapsed time, not wall-clock difference, across a DST change
        ("resets 4am (Europe/Berlin)", _at(3, 29, 1), 2 * 3600),
    ]
    for text, when, expected in cases:
        assert reset_delay(text, when) == expected, (text, when)


def test_parse_reset_keeps_the_named_time_when_it_just_passed():
    for when, expected in ((_at(12, 14, 11, 5), _at(12, 14, 11)),
                           (_at(12, 15, 0, 5), _at(12, 14, 23, 58))):
        text = "resets %s (Europe/Berlin)" % expected.strftime("%H:%M")
        assert parse_reset(text, when) == (0, expected), when


def test_reset_delay_rejects_unusable_hints():
    now = _at(12, 14, 10, 51)
    for text in [
        None, "", "out of credits", "resets soon",
        "resets 99:99pm (Unknown/Timezone)", "resets 11am (Mars/Base)", "resets 11am (Europe)",
        "resets 11am (../etc)", "resets 11am", "resets 11 (UTC)", "resets 13pm (UTC)",
        "resets 25:00 (UTC)", "resets Dec 1, 11am (UTC)", "resets Feb 30, 11am (UTC)",
        "resets Dec 14, 10:30am (Europe/Berlin)", "resets Feb 1, 11am (UTC)",
        "retry after 30 days", "retry after 999999999",
    ]:
        assert reset_delay(text, now) is None, text


def test_throttle_reset_hint_ignores_backoff_bounds():
    for hint in (5 * 3600, 9):
        throttle = Throttle(initial=300, maximum=900)
        delay = throttle.observe(billing_error=True, outcome="error", now=10, reset_after=hint)
        assert delay == hint + 60, hint
        assert throttle.snapshot() == (300, 10 + delay), hint


def test_throttle_reset_hint_in_the_past_leaves_the_rest_of_the_buffer():
    for hint, expected in ((-30, 30), (-300, 0)):
        throttle = Throttle(initial=300, maximum=900)
        delay = throttle.observe(billing_error=True, outcome="error", now=10, reset_after=hint)
        assert delay == expected, hint
        assert throttle.snapshot() == (300, 10 + expected), hint


def test_throttle_never_shortens_a_later_pause_and_ok_clears_it():
    throttle = Throttle(initial=300, maximum=900)
    throttle.observe(billing_error=True, outcome="error", now=0, reset_after=3600)
    assert throttle.observe(billing_error=True, outcome="error", now=10) == 3650
    assert throttle.observe(billing_error=True, outcome="error", now=20, reset_after=1) == 3640
    assert throttle.snapshot()[1] == 3660
    throttle.observe(billing_error=False, outcome="ok", now=30)
    assert throttle.snapshot() == (300, 0)
