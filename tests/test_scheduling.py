from blast.harness.scheduling import Lease, Slots, Throttle, fair_order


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
