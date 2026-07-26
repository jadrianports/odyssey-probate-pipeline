"""Network-free unit tests for tools/live_ttl_probe.py (D-18, LIVE-02).

No marker, no network, no wall-clock wait -- `time_fn` and `sleep_fn` are
injected in every test that exercises `probe_session_ttl`, and a fake clock
(`_FakeClock`) advances only when its own `sleep_fn` is called, so the whole
25-minute schedule runs as plain function calls, never a real sleep.
"""

from __future__ import annotations

from src.sources.odyssey.errors import AuthExpiredError, BlockedError
from tools.live_ttl_probe import classify_ttl_kind, probe_session_ttl


class _FakeClock:
    """A mutable fake clock: `sleep_fn` advances `now` by the requested
    duration and records the call; `time_fn` reads the current `now`.
    Mirrors real elapsed-time semantics closely enough to drive
    `probe_session_ttl`'s scheduling loop deterministically, with zero real
    waiting.
    """

    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleep_calls: list[float] = []

    def time_fn(self) -> float:
        return self.now

    def sleep_fn(self, seconds: float) -> None:
        self.sleep_calls.append(seconds)
        self.now += seconds


class _FakeSource:
    """Configurable `session_age_s`, a `new_session` that records its call
    count, and a `_do_request` whose behaviour is driven by a per-call
    script: `None` (return normally), or an exception instance to raise.
    """

    def __init__(self, session_age_s: int = 0) -> None:
        self.session_age_s = session_age_s
        self.new_session_calls = 0
        self.calls: list[tuple[str, str]] = []
        self.script: list[BaseException | None] = []

    def new_session(self) -> None:
        self.new_session_calls += 1

    def _do_request(self, method: str, url: str):
        self.calls.append((method, url))
        if self.script:
            behavior = self.script.pop(0)
            if behavior is not None:
                raise behavior
        return None


# -- classify_ttl_kind: all four bounce combinations, no time, no network ---


def test_classify_both_bounced_is_absolute():
    result = classify_ttl_kind(idle_bounced=True, active_bounced=True)
    assert result["kind"] == "absolute"
    assert result["settled"] is True


def test_classify_only_idle_bounced_is_sliding():
    result = classify_ttl_kind(idle_bounced=True, active_bounced=False)
    assert result["kind"] == "sliding"
    assert result["settled"] is True


def test_classify_neither_bounced_is_inconclusive():
    result = classify_ttl_kind(idle_bounced=False, active_bounced=False)
    assert result["kind"] == "inconclusive"
    assert result["settled"] is False
    assert "too short" in result["reason"]


def test_classify_only_active_bounced_is_anomalous():
    result = classify_ttl_kind(idle_bounced=False, active_bounced=True)
    assert result["kind"] not in ("absolute", "sliding")
    assert result["kind"] == "anomalous"
    assert result["settled"] is False


# -- probe_session_ttl: instant, network-free coverage ----------------------


def test_probe_completes_without_real_sleep():
    clock = _FakeClock()
    idle_source = _FakeSource()
    active_source = _FakeSource()

    result = probe_session_ttl(
        idle_source,
        active_source,
        minutes=25.0,
        ping_interval_s=300.0,
        time_fn=clock.time_fn,
        sleep_fn=clock.sleep_fn,
    )

    assert result["settled"] is False  # neither fake source ever bounces
    assert clock.sleep_calls, "expected sleep_fn to be called at least once"


def test_probe_pings_active_session_on_interval():
    clock = _FakeClock()
    idle_source = _FakeSource()
    active_source = _FakeSource()

    result = probe_session_ttl(
        idle_source,
        active_source,
        minutes=25.0,
        ping_interval_s=300.0,
        time_fn=clock.time_fn,
        sleep_fn=clock.sleep_fn,
    )

    # 25 minutes = 1500s, pinged every 300s: pings land at t=300/600/900/1200.
    # t=1500 lands exactly on the deadline, which the loop treats as "wait
    # over" rather than "one more ping" -- four pings, not five.
    assert result["active_pings_sent"] == 4
    assert result["active_pings_bounced"] == 0


def test_probe_records_a_bounced_ping_without_failing():
    clock = _FakeClock()
    idle_source = _FakeSource()
    active_source = _FakeSource()
    active_source.script = [None, None, AuthExpiredError("bounced"), None]

    result = probe_session_ttl(
        idle_source,
        active_source,
        minutes=25.0,
        ping_interval_s=300.0,
        time_fn=clock.time_fn,
        sleep_fn=clock.sleep_fn,
    )

    assert result["active_pings_sent"] == 4
    assert result["active_pings_bounced"] == 1
    assert "kind" in result  # the probe still completed and classified


def test_probe_records_integer_session_ages():
    clock = _FakeClock()
    idle_source = _FakeSource(session_age_s=1500)
    active_source = _FakeSource(session_age_s=0)

    result = probe_session_ttl(
        idle_source,
        active_source,
        minutes=25.0,
        ping_interval_s=300.0,
        time_fn=clock.time_fn,
        sleep_fn=clock.sleep_fn,
    )

    assert isinstance(result["idle_session_age_s"], int)
    assert isinstance(result["active_session_age_s"], int)
    assert result["idle_session_age_s"] == 1500
    assert result["active_session_age_s"] == 0


def test_probe_stops_early_on_blocked_error():
    clock = _FakeClock()
    idle_source = _FakeSource()
    active_source = _FakeSource()
    active_source.script = [None, BlockedError("captcha")]

    result = probe_session_ttl(
        idle_source,
        active_source,
        minutes=25.0,
        ping_interval_s=300.0,
        time_fn=clock.time_fn,
        sleep_fn=clock.sleep_fn,
    )

    assert result["settled"] is False
    assert "block" in result["reason"].lower()
    # Exactly the two scripted pings were issued -- nothing after the block.
    assert len(active_source.calls) == 2
    assert idle_source.calls == []  # the final idle probe never ran


def test_probe_takes_sources_as_parameters():
    clock = _FakeClock()
    idle_source = _FakeSource()
    active_source = _FakeSource()

    probe_session_ttl(
        idle_source,
        active_source,
        minutes=25.0,
        ping_interval_s=300.0,
        time_fn=clock.time_fn,
        sleep_fn=clock.sleep_fn,
    )

    # Every request the probe issued is accounted for by the fakes' own
    # recorded call logs -- proving the probe never touched Redis or httpx
    # itself, only the objects it was handed.
    assert idle_source.new_session_calls == 1
    assert active_source.new_session_calls == 1
    assert len(active_source.calls) == 4 + 1  # 4 pings + 1 final probe
    assert len(idle_source.calls) == 1  # 1 final probe
