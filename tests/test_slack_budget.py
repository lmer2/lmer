"""The host-wide conversations.replies budget per bot token (#687)."""
import multiprocessing
import os

import pytest

from slack_chat import budget


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def budget_for(tmp_path, clock, token="xoxb-secret-token", **environ):
    return budget.Budget(token, environ={k: str(v) for k, v in environ.items()},
                         clock=clock, sleep=clock.sleep, root=tmp_path)


def test_ten_pollers_and_one_shot_callers_stay_under_the_budget_in_every_minute(tmp_path):
    """G1: ten connectors polling flat out, a read and a held check: no 60 s window over budget."""
    clock = Clock()
    pollers = [budget_for(tmp_path, clock) for _ in range(10)]
    reader = budget_for(tmp_path, clock)
    drawn, refused = [], 0
    end = clock.now + 600
    turn = 0
    while clock.now < end:
        turn += 1
        pollers[turn % len(pollers)].acquire(budget.BACKGROUND)
        drawn.append(clock.now)
        if turn % 7 == 0:
            try:
                reader.acquire(budget.FOREGROUND)
            except budget.Exhausted:
                refused += 1
            else:
                drawn.append(clock.now)
    drawn.sort()
    start = 0
    for index, at in enumerate(drawn):
        while drawn[start] <= at - budget.WINDOW_SECONDS:
            start += 1
        assert index - start + 1 <= budget.DEFAULT_BUDGET
    assert len(drawn) >= 9 * (budget.DEFAULT_BUDGET - budget.DEFAULT_RESERVE), "the budget is spent, not starved"
    assert refused == 0, "the reserve keeps a foreground caller from being refused"


def test_background_draws_stop_at_the_reserve(tmp_path):
    clock = Clock()
    poller = budget_for(tmp_path, clock, LMER_SLACK_REPLIES_BUDGET=12, LMER_SLACK_REPLIES_RESERVE=4)
    taken = 0
    while poller.try_take(budget.BACKGROUND) == 0:
        taken += 1
    assert taken == 8
    assert poller.try_take(budget.FOREGROUND) == 0, "the reserve is left to foreground callers"


def test_a_foreground_caller_waits_briefly_and_then_reports_a_rate_limit(tmp_path):
    clock = Clock()
    reader = budget_for(tmp_path, clock, LMER_SLACK_REPLIES_BUDGET=1, LMER_SLACK_REPLIES_RESERVE=0)
    reader.acquire()
    with pytest.raises(budget.Exhausted) as caught:
        reader.acquire()
    assert caught.value.retry_after == pytest.approx(60.0)
    assert clock.slept == [], "a wait longer than FOREGROUND_WAIT_SECONDS is not begun"

    fast = budget_for(tmp_path / "fast", clock, LMER_SLACK_REPLIES_BUDGET=2, LMER_SLACK_REPLIES_RESERVE=0)
    fast.acquire()
    clock.now += 57
    fast.acquire()
    fast.acquire()
    assert clock.slept == [pytest.approx(3.0)], "a call due within the wait is waited for"


def test_a_background_wait_ends_when_cancelled(tmp_path):
    clock = Clock()
    poller = budget_for(tmp_path, clock, LMER_SLACK_REPLIES_BUDGET=2, LMER_SLACK_REPLIES_RESERVE=1)
    poller.acquire(budget.BACKGROUND)
    stopping = iter([False, False, True])
    with pytest.raises(budget.Exhausted) as caught:
        poller.acquire(budget.BACKGROUND, cancelled=lambda: next(stopping))
    assert caught.value.cancelled
    assert clock.slept == [1.0, 1.0], "the wait is sliced so a stop is seen within a second"


def test_a_call_is_due_once_the_oldest_ages_out_of_the_window(tmp_path):
    clock = Clock()
    reader = budget_for(tmp_path, clock, LMER_SLACK_REPLIES_BUDGET=3, LMER_SLACK_REPLIES_RESERVE=0)
    for step in (0, 10, 10):
        clock.now += step
        assert reader.try_take() == 0
    assert reader.try_take() == pytest.approx(40.0)
    clock.now += 40
    assert reader.try_take() == 0
    clock.now -= 3600
    assert reader.try_take() == 0, "calls stamped after a clock stepped back are forgotten"


def test_recent_counts_each_class_over_the_last_minute(tmp_path):
    clock = Clock()
    reader = budget_for(tmp_path, clock)
    reader.acquire(budget.FOREGROUND)
    reader.acquire(budget.BACKGROUND)
    reader.acquire(budget.BACKGROUND)
    assert reader.recent() == {"foreground": 1, "background": 2}
    clock.now += budget.WINDOW_SECONDS + 1
    assert reader.recent() == {"foreground": 0, "background": 0}


def test_each_token_has_its_own_budget_and_none_is_written_down(tmp_path):
    clock = Clock()
    one = budget_for(tmp_path, clock, token="xoxb-one", LMER_SLACK_REPLIES_BUDGET=1, LMER_SLACK_REPLIES_RESERVE=0)
    two = budget_for(tmp_path, clock, token="xoxb-two", LMER_SLACK_REPLIES_BUDGET=1, LMER_SLACK_REPLIES_RESERVE=0)
    assert one.try_take() == 0 and two.try_take() == 0
    assert one.path != two.path
    for path in tmp_path.iterdir():
        assert "xoxb" not in path.name and b"xoxb" not in path.read_bytes()


def test_an_unreadable_record_starts_empty(tmp_path):
    clock = Clock()
    reader = budget_for(tmp_path, clock, LMER_SLACK_REPLIES_BUDGET=2, LMER_SLACK_REPLIES_RESERVE=0)
    reader.path.parent.mkdir(parents=True, exist_ok=True)
    reader.path.write_text("{not json")
    assert reader.try_take() == 0 and reader.try_take() == 0 and reader.try_take() > 0


def test_an_unreadable_record_is_logged_once_per_process(tmp_path, monkeypatch, caplog):
    """A missing record is a fresh host, not a failure; a corrupt one is said once."""
    monkeypatch.setattr(budget, "_unreadable", False, raising=False)
    caplog.set_level("WARNING")
    reader = budget_for(tmp_path, Clock())
    assert reader.try_take() == 0
    assert "slack_budget_unreadable" not in caplog.text
    for _ in range(2):
        reader.path.write_text("{not json")
        assert reader.try_take() == 0
    assert caplog.text.count("slack_budget_unreadable error=JSONDecodeError") == 1


@pytest.mark.parametrize("text", [
    "[" * 100_000 + "]" * 100_000,
    '{"calls": {"foreground": [1' + "0" * 400 + "]}}",
    '{"calls": {"foreground": [NaN, Infinity, -Infinity]}}',
    '{"calls": {"foreground": {"a": 1}, "background": "x"}}',
], ids=["deep-nesting", "huge-integer", "non-finite", "wrong-shapes"])
def test_a_record_of_any_shape_reads_as_empty_and_is_replaced(tmp_path, text):
    """Deep nesting raises RecursionError and a huge integer OverflowError: neither may wedge callers."""
    clock = Clock()
    reader = budget_for(tmp_path, clock, LMER_SLACK_REPLIES_BUDGET=2, LMER_SLACK_REPLIES_RESERVE=0)
    reader.path.parent.mkdir(parents=True, exist_ok=True)
    reader.path.write_text(text)
    assert reader.try_take() == 0
    assert reader.recent() == {"foreground": 1, "background": 0}


@pytest.mark.parametrize("environ, expected", [
    ({}, (40, 10)),
    ({"LMER_SLACK_REPLIES_BUDGET": "20", "LMER_SLACK_REPLIES_RESERVE": "5"}, (20, 5)),
    ({"LMER_SLACK_REPLIES_BUDGET": "0"}, (1, 0)),
    ({"LMER_SLACK_REPLIES_BUDGET": "5", "LMER_SLACK_REPLIES_RESERVE": "9"}, (5, 4)),
    ({"LMER_SLACK_REPLIES_BUDGET": "inf", "LMER_SLACK_REPLIES_RESERVE": "x"}, (40, 10)),
    ({"LMER_SLACK_REPLIES_BUDGET": "99999"}, (budget.MAX_BUDGET, 10)),
])
def test_the_limits_come_from_the_environment(environ, expected):
    assert budget.limits(environ) == expected


def _draw(root, count, queue):
    taken = budget.Budget("xoxb-shared", environ={"LMER_SLACK_REPLIES_BUDGET": "10",
                                                  "LMER_SLACK_REPLIES_RESERVE": "0"}, root=root)
    queue.put(sum(1 for _ in range(count) if taken.try_take() == 0))


def test_processes_on_one_host_share_one_budget(tmp_path):
    """The point of a file: a host lmer and the daemon's connectors spend one allowance."""
    context = multiprocessing.get_context("fork" if hasattr(os, "fork") else "spawn")
    queue = context.Queue()
    workers = [context.Process(target=_draw, args=(tmp_path, 10, queue)) for _ in range(3)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(30)
    assert sum(queue.get(timeout=5) for _ in workers) == 10, "one window of ten: an eleventh is a double grant"
