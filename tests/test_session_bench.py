"""Session-topology benchmark tests (03-09-PLAN.md), closing ROADMAP Success
Criterion #4 (QUEUE-05).

Two groups, matching the plan's two tasks:

- **Transport tests** (Task 1, no DB -- selectable via `-k transport`):
  `SerializingReplayTransport` mints a distinct session id per client,
  serializes same-session requests behind one per-session lock,
  parallelizes distinct-session requests, and preserves the
  no-network-fallthrough guarantee (a missing session cookie or a fixture
  miss both raise, never a synthesized response).
- **Harness tests** (Task 2, `requires_postgres`): `run_session_benchmark`
  drives the real `src/queue/worker.py::run_pool` and meets the 2.0x floor
  with equal completed work in both arms; the integrity guards (delay
  floor, item-count-vs-workers floor, runs floor, zero-median refusal)
  reject bad input before any ratio is computed; `write_session_artifact`
  publishes every raw per-pass duration.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime

import httpx
import pytest

from src.bench.caseids import load_benchmark_caseids
from src.bench.session_bench import (
    DEFAULT_DELAY_S,
    DEFAULT_LIVE_ITEMS,
    LIVE_PASS_CRITERION,
    LIVE_TARGET,
    LIVE_WARMUP_DATE_RANGE,
    MIN_DELAY_S,
    MIN_SPEEDUP,
    MODELED_TARGET,
    MODELED_WARMUP_DATE_RANGE,
    SerializingReplayTransport,
    SessionArmResult,
    SessionBenchResult,
    _assert_artifact_filename_matches_target,
    _assert_equal_completed_work,
    _check_live_abort,
    _compute_speedup,
    build_session_bench_parser,
    live_request_budget,
    load_benchmark_case_ids,
    main,
    render_session_table,
    run_session_benchmark,
    write_session_artifact,
)
from src.replay.happy_path import load_replay_fixtures
from src.sources.odyssey.errors import OdysseyError, UnmatchedFixtureError
from src.sources.odyssey.httpx_source import BASE, SEARCH
from src.throttle.interface import InProcessTokenBucket

# One of the 11 committed happy-path CaseIDs (detail_007673af80c1.html's own
# CaseID, per tests/test_replay_mode.py::PRIMARY_CASE_ID).
_A_CASE_ID = "2877182"


def _detail_url(case_id: str) -> str:
    return f"{BASE}/County/CaseDetail.aspx?CaseID={case_id}"


# -----------------------------------------------------------------------------
# Task 1: SerializingReplayTransport (network-free, no DB)
# -----------------------------------------------------------------------------


def test_transport_mints_distinct_session_id_per_client():
    """Two clients sharing one transport instance each receive a DIFFERENT
    ASP.NET_SessionId from their own session-establishment GET."""
    transport = SerializingReplayTransport(load_replay_fixtures(), delay_s=DEFAULT_DELAY_S)
    client_a = httpx.Client(transport=transport)
    client_b = httpx.Client(transport=transport)
    try:
        client_a.get(SEARCH)
        client_b.get(SEARCH)
        sid_a = client_a.cookies.get("ASP.NET_SessionId")
        sid_b = client_b.cookies.get("ASP.NET_SessionId")
        assert sid_a is not None
        assert sid_b is not None
        assert sid_a != sid_b
    finally:
        client_a.close()
        client_b.close()


def test_transport_same_session_requests_serialize_under_concurrency():
    """Two detail requests carrying the SAME session id, issued
    concurrently, take at least 2 * delay_s in total -- they serialize
    behind one per-session lock."""
    delay_s = 0.05
    transport = SerializingReplayTransport(load_replay_fixtures(), delay_s=delay_s)
    client = httpx.Client(transport=transport)
    try:
        client.get(SEARCH)  # mints the one session both threads will share

        def _fetch() -> None:
            client.get(_detail_url(_A_CASE_ID))

        started = time.perf_counter()
        threads = [threading.Thread(target=_fetch) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        elapsed = time.perf_counter() - started
        assert elapsed >= 2 * delay_s
    finally:
        client.close()


def test_transport_distinct_session_requests_parallelize_under_concurrency():
    """Two detail requests carrying DISTINCT session ids, issued
    concurrently, complete in well under 2 * delay_s -- they proceed in
    parallel behind separate per-session locks."""
    delay_s = 0.05
    transport = SerializingReplayTransport(load_replay_fixtures(), delay_s=delay_s)
    client_a = httpx.Client(transport=transport)
    client_b = httpx.Client(transport=transport)
    try:
        client_a.get(SEARCH)
        client_b.get(SEARCH)

        def _fetch(client: httpx.Client) -> None:
            client.get(_detail_url(_A_CASE_ID))

        started = time.perf_counter()
        threads = [
            threading.Thread(target=_fetch, args=(client_a,)),
            threading.Thread(target=_fetch, args=(client_b,)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        elapsed = time.perf_counter() - started
        assert elapsed < 2 * delay_s
    finally:
        client_a.close()
        client_b.close()


def test_transport_missing_session_cookie_raises_odyssey_error():
    """A non-establishment request with no ASP.NET_SessionId cookie raises a
    typed OdysseyError naming the request, rather than being served
    instantly and undelayed."""
    transport = SerializingReplayTransport(load_replay_fixtures(), delay_s=DEFAULT_DELAY_S)
    request = httpx.Request("GET", _detail_url(_A_CASE_ID))
    with pytest.raises(OdysseyError) as excinfo:
        transport.handle_request(request)
    assert not isinstance(excinfo.value, UnmatchedFixtureError)
    assert "GET" in str(excinfo.value)
    assert "CaseDetail.aspx" in str(excinfo.value)


def test_transport_fixture_miss_raises_unmatched_fixture_error():
    """A detail request whose semantic key is absent from the fixture
    mapping still raises UnmatchedFixtureError -- the no-network-fallthrough
    guarantee is preserved even for this benchmark-only transport."""
    transport = SerializingReplayTransport(load_replay_fixtures(), delay_s=DEFAULT_DELAY_S)
    request = httpx.Request(
        "GET",
        _detail_url("999999999"),
        headers={"Cookie": "ASP.NET_SessionId=bench-session-000000000001"},
    )
    with pytest.raises(UnmatchedFixtureError):
        transport.handle_request(request)


def test_transport_leaves_replay_module_unmodified():
    """Sanity guard for this plan's own must_have: SerializingReplayTransport
    lives entirely in src/bench/session_bench.py, not bolted onto the
    production replay modules."""
    import src.replay.happy_path as happy_path_module
    import src.replay.transport as transport_module

    assert not hasattr(transport_module, "SerializingReplayTransport")
    assert not hasattr(happy_path_module, "SerializingReplayTransport")


# -----------------------------------------------------------------------------
# Task 2: the A/B harness, its integrity controls, and the CLI plumbing
# -----------------------------------------------------------------------------


def test_run_session_benchmark_rejects_delay_below_floor():
    """delay_s below MIN_DELAY_S raises OdysseyError naming the value,
    before touching the pool."""
    with pytest.raises(OdysseyError, match="0.001"):
        run_session_benchmark(None, delay_s=0.001, case_ids=["1"] * 8, workers=8)


def test_run_session_benchmark_rejects_too_few_items_for_workers():
    """An item count below the worker count raises OdysseyError naming both
    numbers, before touching the pool."""
    with pytest.raises(OdysseyError) as excinfo:
        run_session_benchmark(None, workers=8, case_ids=["1", "2", "3"], delay_s=DEFAULT_DELAY_S)
    message = str(excinfo.value)
    assert "3" in message
    assert "8" in message


def test_run_session_benchmark_rejects_runs_below_two():
    """runs < 2 raises OdysseyError, matching src/bench/runner.py's own
    guard (1 discarded warmup + at least 1 measured), before touching the
    pool."""
    with pytest.raises(OdysseyError, match="runs"):
        run_session_benchmark(None, runs=1, case_ids=["1"] * 8, workers=8, delay_s=DEFAULT_DELAY_S)


def test_compute_speedup_rejects_zero_independent_median():
    """A zero (or negative) independent-arm median raises rather than
    producing a divide-by-zero or an infinite ratio."""
    independent = SessionArmResult(
        arm="independent",
        workers=1,
        item_count=1,
        warmup_duration_s=0.0,
        run_durations_s=(0.0, 0.0),
        median_s=0.0,
        min_s=0.0,
        max_s=0.0,
        items_completed=(1, 1),
    )
    shared = SessionArmResult(
        arm="shared",
        workers=1,
        item_count=1,
        warmup_duration_s=0.0,
        run_durations_s=(0.1, 0.1),
        median_s=0.1,
        min_s=0.1,
        max_s=0.1,
        items_completed=(1, 1),
    )
    with pytest.raises(OdysseyError):
        _compute_speedup(independent, shared)


def test_assert_equal_completed_work_rejects_unequal_item_counts():
    """A ratio over unequal work is refused, not reported."""
    independent = SessionArmResult(
        arm="independent",
        workers=2,
        item_count=8,
        warmup_duration_s=0.0,
        run_durations_s=(0.1, 0.1),
        median_s=0.1,
        min_s=0.1,
        max_s=0.1,
        items_completed=(8, 8),
    )
    shared = SessionArmResult(
        arm="shared",
        workers=2,
        item_count=7,
        warmup_duration_s=0.0,
        run_durations_s=(0.4, 0.4),
        median_s=0.4,
        min_s=0.4,
        max_s=0.4,
        items_completed=(7, 7),
    )
    with pytest.raises(OdysseyError):
        _assert_equal_completed_work(independent, shared)


def test_write_session_artifact_contains_raw_passes_delay_and_target(tmp_path):
    """The written JSON contains every raw per-pass duration for both arms,
    the declared delay_s, and target == 'modeled-replay'."""
    independent = SessionArmResult(
        arm="independent",
        workers=2,
        item_count=2,
        warmup_duration_s=0.01,
        run_durations_s=(0.02, 0.021),
        median_s=0.0205,
        min_s=0.02,
        max_s=0.021,
        items_completed=(2, 2),
    )
    shared = SessionArmResult(
        arm="shared",
        workers=2,
        item_count=2,
        warmup_duration_s=0.02,
        run_durations_s=(0.05, 0.052),
        median_s=0.051,
        min_s=0.05,
        max_s=0.052,
        items_completed=(2, 2),
    )
    result = SessionBenchResult(
        run_date="20260101T000000Z",
        target=MODELED_TARGET,
        workers=2,
        item_count=2,
        delay_s=0.025,
        runs=2,
        case_ids=("1", "2"),
        arms=(independent, shared),
        speedup=shared.median_s / independent.median_s,
        passed=True,
        pass_criterion=f"speedup >= {MIN_SPEEDUP}x",
    )

    path = write_session_artifact(result, tmp_path)

    assert path.exists()
    assert path.name.endswith("-session-topology.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["target"] == MODELED_TARGET
    assert data["delay_s"] == 0.025
    arms_by_name = {a["arm"]: a for a in data["arms"]}
    assert arms_by_name["independent"]["run_durations_s"] == [0.02, 0.021]
    assert arms_by_name["shared"]["run_durations_s"] == [0.05, 0.052]
    assert arms_by_name["independent"]["items_completed"] == [2, 2]


def test_render_session_table_names_modeled_target_and_delay():
    """The rendered table's header states the modeled-target caveat and the
    declared delay in plain words -- the number must never travel detached
    from the conditions that produced it."""
    independent = SessionArmResult(
        arm="independent",
        workers=2,
        item_count=2,
        warmup_duration_s=0.01,
        run_durations_s=(0.02,),
        median_s=0.02,
        min_s=0.02,
        max_s=0.02,
        items_completed=(2,),
    )
    shared = SessionArmResult(
        arm="shared",
        workers=2,
        item_count=2,
        warmup_duration_s=0.02,
        run_durations_s=(0.08,),
        median_s=0.08,
        min_s=0.08,
        max_s=0.08,
        items_completed=(2,),
    )
    result = SessionBenchResult(
        run_date="20260101T000000Z",
        target=MODELED_TARGET,
        workers=2,
        item_count=2,
        delay_s=0.05,
        runs=1,
        case_ids=("1", "2"),
        arms=(independent, shared),
        speedup=4.0,
        passed=True,
        pass_criterion=f"speedup >= {MIN_SPEEDUP}x",
    )
    table = render_session_table(result)
    assert MODELED_TARGET in table
    assert "NOT a live-portal measurement" in table
    assert "0.050" in table  # delay_s


# -----------------------------------------------------------------------------
# Plan 03-10 Task 1: the live branch's guards, all network-free
# -----------------------------------------------------------------------------


def test_run_session_benchmark_live_requires_redis_token_bucket_throttle():
    """A live run's throttle MUST be a RedisTokenBucket -- the modeled
    path's non-blocking InProcessTokenBucket must never leak onto the live
    path. Checked before `pool`, CaseIDs, or anything else is touched, so
    `pool=None` and a bogus `case_ids` are both safe to pass here."""
    with pytest.raises(OdysseyError, match="RedisTokenBucket"):
        run_session_benchmark(
            None,
            live=True,
            throttle=InProcessTokenBucket(1000.0, 1000),
            case_ids=["1"] * 8,
            workers=8,
            runs=2,
        )


def test_run_session_benchmark_live_requires_a_throttle_at_all():
    """A live run with no throttle argument at all (the default `None`)
    raises the same structural guard, naming RedisTokenBucket."""
    with pytest.raises(OdysseyError, match="RedisTokenBucket"):
        run_session_benchmark(None, live=True, case_ids=["1"] * 8, workers=8, runs=2)


def test_live_request_budget_formula():
    """items * 2 arms * (1 warmup + runs measured passes); 48 at the
    defaults (8 items, 2 measured passes)."""
    assert live_request_budget(8, 2) == 48
    assert live_request_budget(5, 3) == 40
    assert live_request_budget(1, 0) == 2


def test_live_session_bench_result_has_no_pass_threshold():
    """A SessionBenchResult built for the live target carries `passed is
    None`, `delay_s is None`, and a `pass_criterion` naming that no
    threshold applies -- the 2.0x floor is modeled-only."""
    independent = SessionArmResult(
        arm="independent",
        workers=8,
        item_count=8,
        warmup_duration_s=1.0,
        run_durations_s=(2.0, 2.1),
        median_s=2.05,
        min_s=2.0,
        max_s=2.1,
        items_completed=(8, 8),
    )
    shared = SessionArmResult(
        arm="shared",
        workers=8,
        item_count=8,
        warmup_duration_s=3.0,
        run_durations_s=(6.0, 6.2),
        median_s=6.1,
        min_s=6.0,
        max_s=6.2,
        items_completed=(8, 8),
    )
    result = SessionBenchResult(
        run_date="20260101T000000Z",
        target=LIVE_TARGET,
        workers=8,
        item_count=8,
        delay_s=None,
        runs=2,
        case_ids=("1",) * 8,
        arms=(independent, shared),
        speedup=shared.median_s / independent.median_s,
        passed=None,
        pass_criterion=LIVE_PASS_CRITERION,
        request_budget=48,
    )
    assert result.passed is None
    assert result.delay_s is None
    assert "no threshold" in result.pass_criterion
    assert result.request_budget == 48


def test_live_abort_predicate_trips_on_failed_item():
    """Any failed item in a pass's counts aborts -- raises rather than
    letting the run continue into the next pass or arm."""
    counts = {"pending": 0, "claimed": 0, "done": 7, "failed": 1}
    with pytest.raises(OdysseyError):
        _check_live_abort(
            counts, started_at=time.perf_counter(), deadline_s=120.0, arm="independent", pass_idx=0
        )


def test_live_abort_predicate_trips_on_deadline_breach():
    """A cumulative wall-clock elapsed past deadline_s aborts even with
    zero failed items -- the deadline is checked independently of item
    status."""
    counts = {"pending": 0, "claimed": 0, "done": 8, "failed": 0}
    # started_at far enough in the past that "now - started_at" exceeds a
    # tiny deadline, without sleeping the test.
    stale_started_at = time.monotonic() - 999.0
    with pytest.raises(OdysseyError):
        _check_live_abort(
            counts, started_at=stale_started_at, deadline_s=1.0, arm="shared", pass_idx=1
        )


def test_live_abort_predicate_does_not_trip_when_clean():
    """Zero failed items and well within the deadline: no raise."""
    counts = {"pending": 0, "claimed": 0, "done": 8, "failed": 0}
    _check_live_abort(
        counts, started_at=time.monotonic(), deadline_s=120.0, arm="independent", pass_idx=0
    )


# -----------------------------------------------------------------------------
# 10-08 regression: `_seed_pass`'s live warm-up range must not require
# 200-row-cap chunking AND must actually contain the pinned CaseIDs it warms
# up for -- the exact defect (`MODELED_WARMUP_DATE_RANGE` reused verbatim on
# the live path) that made `--live` abort 100% of the time, root-caused with
# zero live requests in 10-08-SUMMARY.md / 10-FRICTION-LOG.md. Both tests
# below are network-free and DB-free: pure date arithmetic plus a frozen
# filing-date table captured (once, from Postgres) during that diagnosis.
# -----------------------------------------------------------------------------

# Filing dates for every one of the 10 "core" pinned CaseIDs in
# `tests/fixtures/benchmark_caseids.json`, captured from this phase's own
# harvested `cases` table (10-08, a single zero-live-request Postgres query
# -- see 10-FRICTION-LOG.md). Excludes `2836386`, the 11th pinned entry,
# added later over a DIFFERENT, non-June range specifically because no June
# case had a confidential address; it is not part of the June harvest's
# `cases` table and `--live-items`'s default of 8 never reaches it (it sorts
# last in `load_benchmark_caseids()`'s file order). A filing date carries no
# name, address, or case content -- not PII (D-21/D-22).
_PINNED_CASE_ID_FILING_DATES = {
    "2876734": "06/01/2026",
    "2876791": "06/01/2026",
    "2876825": "06/01/2026",
    "2876993": "06/01/2026",
    "2877478": "06/01/2026",
    "2877171": "06/02/2026",
    "2877182": "06/02/2026",
    "2877445": "06/02/2026",
    "2877458": "06/02/2026",
    "2877533": "06/02/2026",
}


def test_live_warmup_date_range_stays_inside_the_cross_validated_no_chunk_half():
    """`LIVE_WARMUP_DATE_RANGE` must stay entirely inside `06/01/2026`-
    `06/15/2026`, the half-month D-17's live cross-validation already
    measured at 108 rows, NOT truncated -- well under the 200-row cap (see
    10-FRICTION-LOG.md). A range nested inside an already-proven no-chunk
    half cannot itself trigger `collect_all_pages`'s midpoint-split
    chunking, so it is unconditionally the session's one and only (and
    therefore last-rendered, authorizing) search."""
    no_chunk_half_start = datetime.strptime("06/01/2026", "%m/%d/%Y")
    no_chunk_half_end = datetime.strptime("06/15/2026", "%m/%d/%Y")
    live_from = datetime.strptime(LIVE_WARMUP_DATE_RANGE[0], "%m/%d/%Y")
    live_to = datetime.strptime(LIVE_WARMUP_DATE_RANGE[1], "%m/%d/%Y")

    assert no_chunk_half_start <= live_from <= live_to <= no_chunk_half_end


def test_live_warmup_date_range_contains_every_default_live_item_pinned_case_id():
    """The exact defect 10-08 fixed: the live warm-up range must actually
    contain the filing date of every pinned CaseID `--live-items`'s default
    (`DEFAULT_LIVE_ITEMS`) draws on, or the live run aborts 100% on D-12's
    session-authorization mechanism (only a session's last-rendered search
    result authorizes `CaseDetail.aspx`) regardless of item count."""
    live_from = datetime.strptime(LIVE_WARMUP_DATE_RANGE[0], "%m/%d/%Y")
    live_to = datetime.strptime(LIVE_WARMUP_DATE_RANGE[1], "%m/%d/%Y")

    default_pinned_ids = load_benchmark_caseids()[:DEFAULT_LIVE_ITEMS]
    for case_id in default_pinned_ids:
        filing_date = datetime.strptime(_PINNED_CASE_ID_FILING_DATES[case_id], "%m/%d/%Y")
        assert live_from <= filing_date <= live_to, (
            f"pinned CaseID {case_id} filed {filing_date} falls outside "
            f"LIVE_WARMUP_DATE_RANGE={LIVE_WARMUP_DATE_RANGE} -- the live run "
            "would abort 100% on D-12's session-authorization mechanism"
        )


def test_modeled_warmup_date_range_unchanged_from_shipped_shape():
    """`MODELED_WARMUP_DATE_RANGE` must stay byte-for-byte the full-month
    range the committed `tests/fixtures/happy_path/search_*.json` replay
    fixtures are keyed to -- narrowing it (as `LIVE_WARMUP_DATE_RANGE` does
    for the live arm only) would raise `UnmatchedFixtureError` on every
    modeled-path run."""
    assert MODELED_WARMUP_DATE_RANGE == ("06/01/2026", "06/30/2026")


@pytest.mark.requires_postgres
def test_run_session_benchmark_modeled_path_unchanged_by_live_addition(db, pg_pool):
    """Adding the live branch to run_session_benchmark leaves the modeled
    default path (live=False, the implicit default) byte-for-byte
    unchanged: target is MODELED_TARGET, passed is a real bool, and
    delay_s is a float, never None."""
    case_ids = load_benchmark_case_ids()[:2]
    result = run_session_benchmark(pg_pool, workers=2, runs=2, delay_s=MIN_DELAY_S, case_ids=case_ids)

    assert result.target == MODELED_TARGET
    assert isinstance(result.passed, bool)
    assert isinstance(result.delay_s, float)
    assert result.request_budget is None


# -----------------------------------------------------------------------------
# Plan 03-10 Task 2: the two opt-in gates, artifact separation, CLI plumbing
# -----------------------------------------------------------------------------


def test_parser_default_live_is_false():
    """`build_session_bench_parser().parse_args([]).live` is False -- adding
    --live did not change main([])'s default branch."""
    assert build_session_bench_parser().parse_args([]).live is False


def test_parser_accepts_live_flag():
    assert build_session_bench_parser().parse_args(["--live"]).live is True


def test_parser_live_items_and_deadline_defaults():
    args = build_session_bench_parser().parse_args([])
    assert args.live_items == DEFAULT_LIVE_ITEMS
    assert args.live_deadline > 0


def _make_result(target: str, *, request_budget: int | None = None) -> SessionBenchResult:
    independent = SessionArmResult(
        arm="independent",
        workers=2,
        item_count=2,
        warmup_duration_s=0.01,
        run_durations_s=(0.02,),
        median_s=0.02,
        min_s=0.02,
        max_s=0.02,
        items_completed=(2,),
    )
    shared = SessionArmResult(
        arm="shared",
        workers=2,
        item_count=2,
        warmup_duration_s=0.02,
        run_durations_s=(0.08,),
        median_s=0.08,
        min_s=0.08,
        max_s=0.08,
        items_completed=(2,),
    )
    if target == LIVE_TARGET:
        return SessionBenchResult(
            run_date="20260101T000000Z",
            target=LIVE_TARGET,
            workers=2,
            item_count=2,
            delay_s=None,
            runs=1,
            case_ids=("1", "2"),
            arms=(independent, shared),
            speedup=4.0,
            passed=None,
            pass_criterion=LIVE_PASS_CRITERION,
            request_budget=request_budget,
        )
    return SessionBenchResult(
        run_date="20260101T000000Z",
        target=MODELED_TARGET,
        workers=2,
        item_count=2,
        delay_s=0.05,
        runs=1,
        case_ids=("1", "2"),
        arms=(independent, shared),
        speedup=4.0,
        passed=True,
        pass_criterion=f"speedup >= {MIN_SPEEDUP}x",
    )


def test_write_session_artifact_routes_live_result_to_live_filename(tmp_path):
    """A live-target result lands on `-session-topology-live.json`, never
    the modeled filename."""
    result = _make_result(LIVE_TARGET, request_budget=12)
    path = write_session_artifact(result, tmp_path)
    assert path.name.endswith("-session-topology-live.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["target"] == LIVE_TARGET
    assert data["request_budget"] == 12


def test_write_session_artifact_routes_modeled_result_to_modeled_filename(tmp_path):
    """A modeled-target result still lands on the plain
    `-session-topology.json` filename -- unchanged by the live addition."""
    result = _make_result(MODELED_TARGET)
    path = write_session_artifact(result, tmp_path)
    assert path.name.endswith("-session-topology.json")
    assert not path.name.endswith("-live.json")


def test_writing_live_result_to_modeled_filename_raises():
    """The cross-write guard: a live-target result must never be written
    under the modeled filename shape -- raises rather than overwriting."""
    live_result = _make_result(LIVE_TARGET)
    with pytest.raises(OdysseyError):
        _assert_artifact_filename_matches_target(
            live_result, "20260101T000000Z-session-topology.json"
        )


def test_writing_modeled_result_to_live_filename_raises():
    """The symmetric guard: a modeled-target result must never be written
    under the live filename shape."""
    modeled_result = _make_result(MODELED_TARGET)
    with pytest.raises(OdysseyError):
        _assert_artifact_filename_matches_target(
            modeled_result, "20260101T000000Z-session-topology-live.json"
        )


def test_render_session_table_live_contains_target_budget_and_no_threshold_statement():
    """A live result's rendered table names the live-portal target, the
    request-budget figure, and the no-threshold statement -- and remains
    clearly marked as supplementary to the modeled artifact."""
    result = _make_result(LIVE_TARGET, request_budget=48)
    table = render_session_table(result)
    assert LIVE_TARGET in table
    assert "48" in table
    assert "no threshold" in table or "no pass/fail" in table
    assert "SUPPLEMENTARY" in table


def test_render_session_table_modeled_still_names_modeled_caveat():
    """Adding the live branch to render_session_table changed nothing about
    the modeled header."""
    result = _make_result(MODELED_TARGET)
    table = render_session_table(result)
    assert MODELED_TARGET in table
    assert "NOT a live-portal measurement" in table


@pytest.mark.requires_postgres
def test_main_with_no_live_flag_still_runs_modeled_path(monkeypatch, tmp_path, db, pg_pool):
    """main([]) with no --live flag -- adding --live changed nothing about
    the default: the modeled path still runs and writes a
    `-session-topology.json` (never `-live.json`) artifact with
    target == modeled-replay. `--out-dir` points at tmp_path so this test
    never touches the committed benchmarks/ directory; `--workers`/`--runs`/
    `--delay-ms` are shrunk only for test speed, not to change which branch
    runs."""
    # Fallback mirrors tests/conftest.py's `_TEST_DATABASE_URL_DEFAULT`
    # (D-12) -- `main()` opens its own pool from this env var, independent
    # of the `pg_pool` fixture, so a bare run must still land in the
    # suite's own database, never the demo stack's.
    monkeypatch.setenv(
        "DATABASE_URL",
        os.environ.get(
            "TEST_DATABASE_URL", "postgresql://odyssey:odyssey@localhost:5433/odyssey_test"
        ),
    )
    main(["--out-dir", str(tmp_path), "--workers", "2", "--runs", "2", "--delay-ms", "10"])

    written = list(tmp_path.glob("*.json"))
    assert len(written) == 1
    assert written[0].name.endswith("-session-topology.json")
    assert not written[0].name.endswith("-live.json")
    data = json.loads(written[0].read_text(encoding="utf-8"))
    assert data["target"] == MODELED_TARGET


@pytest.mark.requires_postgres
@pytest.mark.timing_sensitive
def test_run_session_benchmark_meets_speedup_floor_with_equal_work(db, pg_pool):
    """The standing SC#4 assertion: run_session_benchmark over the real
    run_pool meets the 2.0x floor, and both arms completed the identical,
    full seeded CaseID count with zero failed items on every measured pass.

    `delay_s=0.15` here (not the CLI's `DEFAULT_DELAY_S=0.05`) is this
    TEST's own choice, not the published SC#4 measurement -- Task 3's
    official artifact runs the unmodified CLI defaults
    (workers=8/runs=3/delay_s=0.05) exactly once and reports whatever comes
    out, per this plan's own prohibition against tuning delay_s to flatter
    a result. This test exists to prove the *mechanism* (independent
    sessions measurably beat one shared session inside run_pool) holds with
    a comfortable, repeatable margin -- confirmed empirically stable across
    repeated local runs (2.6x-2.8x) -- while staying well under the
    modeled worker-count ceiling (8x).
    """
    case_ids = load_benchmark_case_ids()
    result = run_session_benchmark(pg_pool, workers=8, runs=2, delay_s=0.15, case_ids=case_ids)

    assert result.target == MODELED_TARGET
    assert result.speedup >= MIN_SPEEDUP
    assert result.passed is True

    independent = next(a for a in result.arms if a.arm == "independent")
    shared = next(a for a in result.arms if a.arm == "shared")
    assert independent.item_count == shared.item_count == len(case_ids)
    assert all(count == len(case_ids) for count in independent.items_completed)
    assert all(count == len(case_ids) for count in shared.items_completed)
