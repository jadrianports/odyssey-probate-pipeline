"""Worker pool tests (QUEUE-05): one-session-per-worker proof + network-free
end-to-end completion.

Covers 03-07-PLAN.md Task 3 `<behavior>`: each worker thread calls the
injected `source_builder` exactly once regardless of how many items it
processes (Test 1, unit-level spy); an end-to-end `run_pool` run over
`FixtureReplayTransport`-backed fixtures drives every seeded item to `done`,
leaves zero `claimed` rows, and finalizes the job exactly once (Test 2,
integration).

Manual-Only (not a CI assertion, RESEARCH.md § Manual-Only): the actual
8-session-vs-shared *timing* demonstration (2.8x) is `.planning/spikes/
spike_sessions.py`, run live against the real portal -- this file only
proves the STRUCTURAL property (`source_builder` called once per thread),
which is what QUEUE-05 requires of this codebase; it does not re-measure
the live speedup.
"""

from __future__ import annotations

import ast
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import src.queue.worker as worker_module
from src.queue.finalize import count_by_status
from src.queue.worker import _select_next_pending_job, _wait_for_job_terminal, run_pool
from src.replay.transport import FixtureReplayTransport
from src.sources.odyssey.errors import BlockedError, OdysseyError, ParserDriftError, SessionUnauthorizedError
from src.sources.odyssey.factory import build_source
from tests.test_replay_mode import PRIMARY_CASE_ID, build_full_flow_fixtures, fast_replay_throttle

pytestmark = pytest.mark.requires_postgres

# CaseIDs for tests/fixtures/happy_path/detail_*.json (see that directory's
# sidecars) -- a small subset of the 11 captured fixtures is enough to prove
# the e2e pool run without paying for all of them.
_E2E_CASE_IDS = [PRIMARY_CASE_ID, "2876993", "2877445"]

_POLL_INTERVAL = 0.05
_WAIT_TIMEOUT_S = 15.0


def _seed_job(db):
    # 10-07 retry fix (second pass): MM/DD/YYYY, matching the real API
    # contract (src/api/jobs.py's JobCreate) and the committed
    # tests/fixtures/happy_path/ search fixtures for exactly this range --
    # run_pool now looks up the job's own date range and warms each
    # worker's session up with it (HttpxOdysseySource.set_warmup_range),
    # so this must resolve to a real fixture, not an arbitrary ISO date.
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (source, date_from, date_to) VALUES (%s, %s, %s) RETURNING id",
            ("odyssey", "06/01/2026", "06/30/2026"),
        )
        job_id = cur.fetchone()[0]
    db.commit()
    return job_id


def _seed_job_with_submitted_at(db, submitted_at):
    """Same as `_seed_job`, but with an explicit `submitted_at` -- lets the
    daemon job-selection test (D-09/D-10, oldest-first) control ordering
    deterministically rather than relying on wall-clock insert order."""
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (source, date_from, date_to, submitted_at) "
            "VALUES (%s, %s, %s, %s) RETURNING id",
            ("odyssey", "06/01/2026", "06/30/2026", submitted_at),
        )
        job_id = cur.fetchone()[0]
    db.commit()
    return job_id


def _seed_work_item(db, job_id, case_id):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO work_items (job_id, case_id) VALUES (%s, %s) RETURNING id",
            (job_id, case_id),
        )
        item_id = cur.fetchone()[0]
    db.commit()
    return item_id


def _wait_until(predicate, timeout=_WAIT_TIMEOUT_S, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class _NoOpBucket:
    """A `RateLimiter` that never blocks -- these tests issue zero real
    requests, so there is nothing to be polite to (mirrors
    `tests/test_replay_mode.py::fast_replay_throttle`, but for the
    queue-level bucket rather than the Source's own internal one)."""

    def acquire(self, host_key: str) -> None:
        return None


class _StubEnricher:
    """Always reports no match -- never opens a socket, and Test 1/Test 2
    both care about the queue/worker-pool mechanics, not MCAD's own
    behavior (that is Plan 05's test surface)."""

    def lookup(self, full_name: str, case_number: str | None = None) -> dict | None:
        return None


class _FakeBlockedSource:
    """Every `fetch_detail` call raises `BlockedError` immediately -- Test 1
    only needs threads to start up and process *something*, not a real
    parse; a typed, retryable failure keeps the claim/requeue cycle short
    and avoids depending on real HTML fixtures for a purely structural
    proof."""

    def fetch_detail(self, case_id: str) -> str:
        raise BlockedError("stub source -- structural test only", case_id=case_id)


class _FakeSessionUnauthorizedSource:
    """Every `fetch_detail` call raises `SessionUnauthorizedError` immediately
    -- a structural proof (D-01/D-02) needing no real HTML fixture, mirroring
    `_FakeBlockedSource`'s shape exactly."""

    def fetch_detail(self, case_id: str) -> str:
        raise SessionUnauthorizedError("stub source -- structural test only", case_id=case_id)


class _FakeParserDriftSource:
    """Every `fetch_detail` call raises `ParserDriftError` immediately -- used
    to prove the D-03 catch-all's distinctive log line is NOT emitted for an
    error type that already has its own specific clause (Pitfall-4 ordering
    guard, expressed behaviourally)."""

    def fetch_detail(self, case_id: str) -> str:
        raise ParserDriftError("stub source -- structural test only", case_id=case_id)


class _UnmappedProbeError(OdysseyError):
    """A module-local `OdysseyError` subclass `_process_item` has never heard
    of, standing in for "any future unmapped `OdysseyError` sibling" (D-03).
    Constructed with `case_id=None` to also probe the empty-case_id edge."""

    error_code = "unmapped-probe"


class _FakeUnmappedOdysseySource:
    """Every `fetch_detail` call raises `_UnmappedProbeError` immediately,
    with `case_id=None` -- exercises the D-03 catch-all's null-case_id path
    (the base class explicitly permits `case_id=None`)."""

    def fetch_detail(self, case_id: str) -> str:
        raise _UnmappedProbeError("stub source -- structural test only", case_id=None)


class _SpySourceBuilder:
    """Counts calls per calling *thread* (not per item) -- QUEUE-05's whole
    claim is that this count equals the worker concurrency, never the item
    count."""

    def __init__(self):
        self._lock = threading.Lock()
        self.calls_by_thread: dict[int, int] = {}

    def __call__(self):
        tid = threading.get_ident()
        with self._lock:
            self.calls_by_thread[tid] = self.calls_by_thread.get(tid, 0) + 1
        return _FakeBlockedSource()


def test_source_builder_called_exactly_once_per_worker_thread(db, pg_pool):
    """QUEUE-05: with concurrency=4 and more items than threads, each thread
    builds its OWN session exactly once -- never once per item."""
    job_id = _seed_job(db)
    for i in range(8):
        _seed_work_item(db, job_id, f"9{i:03d}")

    spy = _SpySourceBuilder()
    stop_event = threading.Event()
    handle = run_pool(
        pg_pool,
        _NoOpBucket(),
        _StubEnricher(),
        job_id,
        concurrency=4,
        source_builder=spy,
        poll_interval=_POLL_INTERVAL,
        stop_event=stop_event,
    )
    try:
        # Long enough for all 8 items to be claimed, fail (BlockedError ->
        # retryable requeue with backoff), and for every thread to fall
        # back to idle polling at least once.
        time.sleep(1.0)
    finally:
        handle.shutdown(wait=True)

    assert len(spy.calls_by_thread) == 4
    assert all(count == 1 for count in spy.calls_by_thread.values())


def test_run_pool_completes_and_finalizes_a_job_network_free(monkeypatch, db, pg_pool):
    """Integration: seed real CaseIDs with captured detail fixtures, run the
    pool against `FixtureReplayTransport`, and assert every item reaches
    `done`, the job finalizes exactly once, and zero sockets are opened."""

    def _raise(*args, **kwargs):
        raise AssertionError("replay run must not open a socket")

    import socket

    monkeypatch.setattr(socket, "socket", _raise)
    monkeypatch.setattr(socket, "create_connection", _raise)

    job_id = _seed_job(db)
    for case_id in _E2E_CASE_IDS:
        _seed_work_item(db, job_id, case_id)

    fixtures = build_full_flow_fixtures()
    bucket = fast_replay_throttle()

    def source_builder():
        transport = FixtureReplayTransport(fixtures)
        return build_source(throttle=bucket, transport=transport)

    stop_event = threading.Event()
    handle = run_pool(
        pg_pool,
        bucket,
        _StubEnricher(),
        job_id,
        concurrency=2,
        source_builder=source_builder,
        poll_interval=_POLL_INTERVAL,
        stop_event=stop_event,
    )
    try:
        completed = _wait_until(
            lambda: count_by_status(pg_pool, job_id)["pending"] == 0
            and count_by_status(pg_pool, job_id)["claimed"] == 0
        )
    finally:
        handle.shutdown(wait=True)

    assert completed, f"items never reached terminal: {count_by_status(pg_pool, job_id)}"

    counts = count_by_status(pg_pool, job_id)
    assert counts["done"] == len(_E2E_CASE_IDS)
    assert counts["failed"] == 0
    assert counts["claimed"] == 0
    assert counts["pending"] == 0

    with db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM job_runs WHERE job_id = %s", (job_id,))
        (job_run_count,) = cur.fetchone()
        cur.execute("SELECT status FROM jobs WHERE id = %s", (job_id,))
        (job_status,) = cur.fetchone()
        cur.execute(
            "SELECT case_id, COUNT(*) FROM work_items WHERE job_id = %s GROUP BY case_id",
            (job_id,),
        )
        per_case_counts = dict(cur.fetchall())

    assert job_run_count == 1
    assert job_status == "completed"
    # Every seeded CaseID has exactly one work_items row -- no double-seed,
    # no double-claim visible at the row level (UNIQUE(job_id, case_id)).
    assert all(count == 1 for count in per_case_counts.values())


def test_run_pool_records_the_passed_engine_value_on_finalize(monkeypatch, db, pg_pool):
    """06-05-PLAN.md gap closure (D-39/D-40): before this fix, `worker_loop`'s
    `maybe_finalize` call passed no `engine` at all, so `job_runs.engine`
    always silently recorded `finalize.py`'s own default regardless of what
    `run_pool`'s caller passed. `run_pool(..., engine="httpx-replay")` here
    must reach the finalized row unchanged -- proving `main()`'s
    replay-vs-live engine distinction actually lands in the data, not just
    in the local variable that chooses `build_source`'s own engine."""

    def _raise(*args, **kwargs):
        raise AssertionError("replay run must not open a socket")

    import socket

    monkeypatch.setattr(socket, "socket", _raise)
    monkeypatch.setattr(socket, "create_connection", _raise)

    job_id = _seed_job(db)
    for case_id in _E2E_CASE_IDS:
        _seed_work_item(db, job_id, case_id)

    fixtures = build_full_flow_fixtures()
    bucket = fast_replay_throttle()

    def source_builder():
        transport = FixtureReplayTransport(fixtures)
        return build_source(throttle=bucket, transport=transport)

    stop_event = threading.Event()
    handle = run_pool(
        pg_pool,
        bucket,
        _StubEnricher(),
        job_id,
        concurrency=2,
        source_builder=source_builder,
        poll_interval=_POLL_INTERVAL,
        stop_event=stop_event,
        engine="httpx-replay",
    )
    try:
        completed = _wait_until(
            lambda: count_by_status(pg_pool, job_id)["pending"] == 0
            and count_by_status(pg_pool, job_id)["claimed"] == 0
        )
    finally:
        handle.shutdown(wait=True)

    assert completed, f"items never reached terminal: {count_by_status(pg_pool, job_id)}"

    with db.cursor() as cur:
        cur.execute("SELECT engine FROM job_runs WHERE job_id = %s", (job_id,))
        (recorded_engine,) = cur.fetchone()
    assert recorded_engine == "httpx-replay"


def test_daemon_selects_oldest_job_with_pending_work_and_skips_all_terminal(db, pg_pool):
    """05-01-PLAN.md Task 1: the long-lived daemon's job-selection query
    (D-09/D-10) -- oldest job with a pending, available work_items row wins,
    a later-submitted job with its own pending work is never chosen first,
    and a job whose items are all terminal (done/failed) is skipped
    entirely. Does not touch `claim_next`'s per-job signature -- this only
    proves the SELECTION query `_select_next_pending_job` wraps."""
    now = datetime.now(timezone.utc)

    # Submitted earliest, but every item is already terminal -- must never
    # be selected, oldest or not.
    all_terminal_job = _seed_job_with_submitted_at(db, now - timedelta(minutes=30))
    terminal_item_id = _seed_work_item(db, all_terminal_job, "9900")
    with db.cursor() as cur:
        cur.execute("UPDATE work_items SET status = 'done' WHERE id = %s", (terminal_item_id,))
    db.commit()

    # Submitted before `newer_job`, has pending work -- must be selected
    # first.
    older_job = _seed_job_with_submitted_at(db, now - timedelta(minutes=10))
    _seed_work_item(db, older_job, "9901")

    # Submitted after `older_job`, also has pending work -- must NOT be
    # selected ahead of the older job.
    newer_job = _seed_job_with_submitted_at(db, now - timedelta(minutes=1))
    _seed_work_item(db, newer_job, "9902")

    assert _select_next_pending_job(pg_pool) == older_job

    # Once older_job's only item goes terminal, the daemon must move on to
    # the next-oldest job that still has pending work (newer_job) -- not
    # back to all_terminal_job, and not None.
    with db.cursor() as cur:
        cur.execute("UPDATE work_items SET status = 'done' WHERE job_id = %s", (older_job,))
    db.commit()

    assert _select_next_pending_job(pg_pool) == newer_job

    # Once every job's items are terminal, nothing is eligible.
    with db.cursor() as cur:
        cur.execute("UPDATE work_items SET status = 'done' WHERE job_id = %s", (newer_job,))
    db.commit()

    assert _select_next_pending_job(pg_pool) is None


# -- 05-REVIEW.md WR-03: a worker thread raising anything outside the full --
# -- OdysseyError taxonomy (mapped by _process_item's except chain, D-01/
# -- D-02/D-03) must not die silently with no operator visibility.


def test_run_pool_logs_when_a_worker_thread_raises_an_unexpected_exception(db, pg_pool, caplog):
    """`_process_item` now maps the FULL `OdysseyError` taxonomy -- the
    terminal tuple `(ParserDriftError, IncompleteCaseError,
    SessionUnauthorizedError)`, the retryable `BlockedError` clause, and a
    final `except OdysseyError` catch-all for any future unmapped sibling
    (D-01/D-02/D-03; see `tests/test_worker_pool.py`'s own
    `test_unmapped_odyssey_error_hits_the_loud_catch_all_and_keeps_the_worker_alive`
    for that path). The surviving escape route this test still guards is a
    NON-`OdysseyError` failure -- simulated here via a `source_builder` that
    raises a plain `RuntimeError`, the same call site every real worker
    thread uses exactly once (QUEUE-05) -- which propagates out of
    `_run_worker_thread` and is captured by its `ThreadPoolExecutor` Future.
    Before WR-03's fix, nothing ever inspected that Future, so the pool
    silently lost a worker with zero operator-visible signal. The fix (an
    `add_done_callback` on each submitted Future, not a bare `except
    Exception` in `_run_worker_thread`'s own body -- see
    `_log_worker_thread_result`'s docstring for why) must log an ERROR
    record carrying worker_id/job_id/error_code.
    """
    job_id = _seed_job(db)

    def _raising_builder():
        raise RuntimeError("simulated unexpected worker failure")

    stop_event = threading.Event()
    with caplog.at_level(logging.ERROR, logger="src.queue.worker"):
        handle = run_pool(
            pg_pool,
            _NoOpBucket(),
            _StubEnricher(),
            job_id,
            concurrency=1,
            source_builder=_raising_builder,
            poll_interval=_POLL_INTERVAL,
            stop_event=stop_event,
        )
        try:
            assert _wait_until(
                lambda: any(
                    "worker thread died unexpectedly" in r.getMessage() for r in caplog.records
                )
            )
        finally:
            handle.shutdown(wait=True)

    record = next(
        r for r in caplog.records if "worker thread died unexpectedly" in r.getMessage()
    )
    assert record.worker_id.startswith("worker-")
    assert record.job_id == job_id
    assert record.error_code == "RuntimeError"


# -- Phase 13 D-01/D-02/D-03: SessionUnauthorizedError (a direct OdysseyError --
# -- sibling, not a ParserDriftError/IncompleteCaseError/BlockedError) must --
# -- fail terminally with its own error_code and never kill the worker thread. --


def _fetch_work_item_row(db, item_id):
    with db.cursor() as cur:
        cur.execute(
            "SELECT status, retry_count, last_error FROM work_items WHERE id = %s",
            (item_id,),
        )
        return cur.fetchone()


def test_session_unauthorized_error_fails_the_item_terminally(db, pg_pool, caplog):
    """D-01/D-02: a `SessionUnauthorizedError` drives the item straight to a
    terminal (non-retryable) state -- `last_error` carries the distinct
    `session-unauthorized` error code (never lumped with `parser-drift`),
    `retry_count` never grows past its zero starting value (D-02's
    zero-extra-requests property -- `fail_item_terminal` skips the retry
    budget check entirely), and the worker thread survives (no "worker
    thread died unexpectedly" record)."""
    job_id = _seed_job(db)
    item_id = _seed_work_item(db, job_id, "9600")

    stop_event = threading.Event()
    with caplog.at_level(logging.ERROR, logger="src.queue.worker"):
        handle = run_pool(
            pg_pool,
            _NoOpBucket(),
            _StubEnricher(),
            job_id,
            concurrency=1,
            source_builder=lambda: _FakeSessionUnauthorizedSource(),
            poll_interval=_POLL_INTERVAL,
            stop_event=stop_event,
        )
        try:
            assert _wait_until(
                lambda: _fetch_work_item_row(db, item_id)[0] == "failed"
            ), f"item never went terminal: {_fetch_work_item_row(db, item_id)}"
            # Give any (incorrect) worker-death log a moment to land before
            # asserting its absence.
            time.sleep(_POLL_INTERVAL * 3)
        finally:
            handle.shutdown(wait=True)

    status, retry_count, last_error = _fetch_work_item_row(db, item_id)
    assert status == "failed"
    assert retry_count == 0
    assert "session-unauthorized" in last_error
    assert "parser-drift" not in last_error
    assert not any("worker thread died unexpectedly" in r.getMessage() for r in caplog.records)


def test_unmapped_odyssey_error_hits_the_loud_catch_all_and_keeps_the_worker_alive(
    db, pg_pool, caplog
):
    """D-03: a locally-defined `OdysseyError` subclass with its own
    `error_code` and `case_id=None` (the base class explicitly permits it)
    reaches the catch-all -- exactly one `logger.error` record naming an
    unmapped `OdysseyError`, carrying that subclass's own `error_code` and a
    null `case_id`; the item goes terminal; the worker thread survives."""
    job_id = _seed_job(db)
    item_id = _seed_work_item(db, job_id, "9601")

    stop_event = threading.Event()
    with caplog.at_level(logging.ERROR, logger="src.queue.worker"):
        handle = run_pool(
            pg_pool,
            _NoOpBucket(),
            _StubEnricher(),
            job_id,
            concurrency=1,
            source_builder=lambda: _FakeUnmappedOdysseySource(),
            poll_interval=_POLL_INTERVAL,
            stop_event=stop_event,
        )
        try:
            assert _wait_until(
                lambda: _fetch_work_item_row(db, item_id)[0] == "failed"
            ), f"item never went terminal: {_fetch_work_item_row(db, item_id)}"
            time.sleep(_POLL_INTERVAL * 3)
        finally:
            handle.shutdown(wait=True)

    catch_all_records = [
        r for r in caplog.records if "unmapped OdysseyError" in r.getMessage()
    ]
    assert len(catch_all_records) == 1
    record = catch_all_records[0]
    assert record.error_code == "unmapped-probe"
    assert record.case_id is None
    assert not any("worker thread died unexpectedly" in r.getMessage() for r in caplog.records)

    status, retry_count, last_error = _fetch_work_item_row(db, item_id)
    assert status == "failed"
    assert retry_count == 0
    assert "unmapped-probe" in last_error


def test_specific_clause_errors_do_not_emit_the_catch_all_log_line(db, pg_pool, caplog):
    """Pitfall-4 ordering guard, expressed behaviourally: a `ParserDriftError`
    fails terminally through its OWN specific clause -- the catch-all's
    distinctive message must NOT appear in captured records."""
    job_id = _seed_job(db)
    item_id = _seed_work_item(db, job_id, "9602")

    stop_event = threading.Event()
    with caplog.at_level(logging.ERROR, logger="src.queue.worker"):
        handle = run_pool(
            pg_pool,
            _NoOpBucket(),
            _StubEnricher(),
            job_id,
            concurrency=1,
            source_builder=lambda: _FakeParserDriftSource(),
            poll_interval=_POLL_INTERVAL,
            stop_event=stop_event,
        )
        try:
            assert _wait_until(
                lambda: _fetch_work_item_row(db, item_id)[0] == "failed"
            ), f"item never went terminal: {_fetch_work_item_row(db, item_id)}"
            time.sleep(_POLL_INTERVAL * 3)
        finally:
            handle.shutdown(wait=True)

    assert not any("unmapped OdysseyError" in r.getMessage() for r in caplog.records)
    status, _retry_count, last_error = _fetch_work_item_row(db, item_id)
    assert status == "failed"
    assert "parser-drift" in last_error


def test_catch_all_is_the_last_except_clause_in_process_item():
    """Structural (AST) assertion: among `_process_item`'s handlers, the one
    catching the `OdysseyError` taxonomy root must be the FINAL element of
    the handler list -- Python matches `except` clauses top-to-bottom, so a
    catch-all placed earlier would silently shadow every specific clause
    after it (D-03)."""
    source = Path(worker_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=worker_module.__file__)
    process_item_fns = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_process_item"
    ]
    assert len(process_item_fns) == 1
    try_nodes = [node for node in ast.walk(process_item_fns[0]) if isinstance(node, ast.Try)]
    assert len(try_nodes) == 1
    handlers = try_nodes[0].handlers
    assert handlers, "_process_item's try block has no except handlers at all"

    def _handler_type_name(handler: ast.ExceptHandler) -> str:
        if handler.type is None:
            return "<bare except>"
        return ast.unparse(handler.type)

    final_handler_name = _handler_type_name(handlers[-1])
    assert final_handler_name == "OdysseyError", (
        f"expected the last except clause in _process_item to catch "
        f"'OdysseyError' (the taxonomy root, D-03's catch-all) -- found "
        f"'{final_handler_name}' instead. A future misordering would "
        f"silently shadow every specific clause above it."
    )


# -- 06-REVIEW.md WR-04: a fully-dead worker pool must not hang the daemon -- --


def test_wait_for_job_terminal_marks_job_degraded_when_every_worker_dies(db, pg_pool):
    """WR-04 (06-REVIEW.md): if every worker thread dies at startup (a systemic
    failure -- simulated by a `source_builder` that raises for every thread),
    the job's `work_items` never get claimed, so `all_terminal` would never
    return True. Before the fix, `_wait_for_job_terminal` -- and therefore the
    whole single-job-at-a-time poll daemon -- blocked forever on that one job,
    and no other queued job was ever picked up again. The fix detects an
    all-`Future`s-done pool and marks the job `degraded`, returning control to
    the daemon. This asserts BOTH halves: the wait RETURNS (does not hang) and
    the job is left `degraded` with its item never claimed.
    """
    job_id = _seed_job(db)
    # A pending item that will never be claimed because every worker dies
    # before it can call `claim_next`.
    _seed_work_item(db, job_id, "9500")

    def _raising_builder():
        raise RuntimeError("systemic startup failure -- every worker dies")

    stop_event = threading.Event()
    handle = run_pool(
        pg_pool,
        _NoOpBucket(),
        _StubEnricher(),
        job_id,
        concurrency=2,
        source_builder=_raising_builder,
        poll_interval=_POLL_INTERVAL,
        stop_event=stop_event,
    )
    try:
        # Every worker thread raises immediately -- wait until the pool is
        # fully dead (all Futures completed) before exercising the wait.
        assert _wait_until(
            lambda: all(f.done() for f in handle.futures)
        ), "worker futures never completed"

        # Run the (potentially-blocking) wait on a side thread so a regression
        # to the old hang-forever behavior surfaces as a bounded timeout
        # instead of wedging the whole test suite.
        done = threading.Event()

        def _run_wait():
            _wait_for_job_terminal(
                pg_pool, job_id, poll_interval=_POLL_INTERVAL, futures=handle.futures
            )
            done.set()

        waiter = threading.Thread(target=_run_wait, daemon=True)
        waiter.start()
        assert done.wait(
            timeout=_WAIT_TIMEOUT_S
        ), "_wait_for_job_terminal hung -- WR-04 all-workers-dead guard did not fire"
    finally:
        handle.shutdown(wait=True)

    with db.cursor() as cur:
        cur.execute("SELECT status, degraded FROM jobs WHERE id = %s", (job_id,))
        status, degraded = cur.fetchone()
        cur.execute("SELECT status FROM work_items WHERE job_id = %s", (job_id,))
        (item_status,) = cur.fetchone()

    assert status == "degraded"
    assert degraded is True
    # The item was never claimed -- it stays `pending`, proving the job was
    # marked degraded because the pool died, not because work completed.
    assert item_status == "pending"


# -- 13-REVIEW.md WR-02: main() must not leak resources opened before the -- --
# -- try/finally block that used to guard them --


def test_main_closes_every_opened_resource_when_replay_fixture_load_fails(monkeypatch):
    """WR-02 (13-REVIEW.md): before the fix, the only `try/finally` in
    `main()` wrapped job execution -- everything opened during resource
    construction (`pool`, `redis_client`, `mcad_client`) ran *before* that
    `try:`, so a failure raised during construction (here, a corrupted or
    missing replay fixture set surfacing from `load_replay_fixtures()`)
    propagated straight past every `.close()` call. This simulates exactly
    that: the fixture loader raises after `pool`, `redis_client`, and
    `mcad_client` are all already open, and asserts all three still get
    closed."""
    closed = {"pool": False, "redis": False, "mcad": False}

    class _FakePool:
        def close(self):
            closed["pool"] = True

    class _FakeRedisClient:
        def register_script(self, _script):
            return lambda *a, **k: 0.0

        def close(self):
            closed["redis"] = True

    class _FakeHttpxClient:
        def close(self):
            closed["mcad"] = True

    monkeypatch.setattr(worker_module, "run_migrations", lambda dsn=None: None)
    monkeypatch.setattr(worker_module, "build_pool", lambda dsn=None: _FakePool())
    monkeypatch.setattr(
        worker_module.redis_module.Redis,
        "from_url",
        staticmethod(lambda *a, **k: _FakeRedisClient()),
    )
    monkeypatch.setattr(worker_module.httpx, "Client", lambda *a, **k: _FakeHttpxClient())

    def _raise_missing_fixtures():
        raise FileNotFoundError("replay fixtures missing")

    monkeypatch.setattr(worker_module, "load_replay_fixtures", _raise_missing_fixtures)

    with pytest.raises(FileNotFoundError):
        worker_module.main(["--replay", "--job-id", "1"])

    assert closed == {"pool": True, "redis": True, "mcad": True}
