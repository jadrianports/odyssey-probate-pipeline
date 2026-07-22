"""Dispatch CLI + consumer discovery loop tests (QUEUE-01, D-02/D-14/D-15).

Task 1 covers `dispatch`: a submit writes one `jobs` row and one
`jobs:discover` Stream entry carrying only the five metadata fields; a
duplicate submit reuses the same `job_id` via the SETNX idempotency
reservation, with no second Stream entry.

Task 2 covers `consumer.py`'s discovery loop against a network-free
`FixtureReplayTransport`. The three originally-captured
`tests/fixtures/happy_path/search_*` fixtures are all truncated 200-row
pages (every one hits the portal's display cap) -- unsuitable for a small,
deterministic discovery test on their own. `_discovery_fixtures` below
builds a minimal session -> node-select -> search fixture set, keyed exactly
as `src.replay.keys.semantic_key` derives production requests, covering a
small, non-truncated result page instead. (05-01 Task 3b added two more
`search_*` fixtures -- the midpoint narrowing of `search_bcf4f7431282`'s own
now-truncated `06/01/2026`-`06/30/2026` range -- so `load_replay_fixtures()`
itself can drive `collect_all_pages` for that range end to end; this
module's own hand-built fixtures are unaffected and still exist so this
file's tests stay independent of that range.)

Requires a running Redis and Postgres (docker compose up -d redis postgres).
"""

from __future__ import annotations

import os

import httpx
import pytest

from src.queue.consumer import (
    GROUP,
    POISON_THRESHOLD,
    STREAM,
    consume_once,
    ensure_group,
    extract_case_ids,
    reclaim_stale_discoveries,
    run_discovery,
    run_forever,
)
from src.queue.dispatch import dispatch, main as dispatch_main
from src.replay.keys import SemanticKey, semantic_key
from src.replay.transport import FixtureReplayTransport
from src.sources.odyssey.errors import UnmatchedFixtureError
from src.sources.odyssey.factory import build_source
from src.sources.odyssey.httpx_source import NODE, SEARCH
from src.throttle.interface import InProcessTokenBucket

pytestmark = [pytest.mark.requires_redis, pytest.mark.requires_postgres]

NODE_SELECT_HTML = """
<html><body><form>
<input type="hidden" name="__VIEWSTATE" value="STATE">
<input type="hidden" name="__EVENTVALIDATION" value="EVAL">
<input type="hidden" name="__VIEWSTATEGENERATOR" value="GEN1">
<input type="text" name="DateFiledOnAfter" id="DateFiledOnAfter" value="">
<input type="text" name="DateFiledOnBefore" id="DateFiledOnBefore" value="">
<select name="SortBy"><option value="fileddate" selected>Date Filed</option></select>
</form></body></html>
"""

SESSION_LANDING_HTML = "<html><body>Montgomery County District Clerk</body></html>"

_SESSION_COOKIES = [
    ("set-cookie", "ASP.NET_SessionId=disc0000000000000000000000; Path=/"),
    ("set-cookie", ".ASPXFORMSPUBLICACCESS=1; Path=/"),
]


def _fast_throttle() -> InProcessTokenBucket:
    """No meaningful delay -- replay issues zero real requests (mirrors
    tests/test_odyssey_search.py's fast_replay_throttle)."""
    return InProcessTokenBucket(1000.0, 1000)


def _search_results_html(case_ids: list[str]) -> str:
    """A small, non-truncated search-results page: one CaseID link per row,
    no truncation warning -- collect_all_pages returns exactly this one page.
    """
    rows = "".join(
        f'<a href="CaseDetail.aspx?CaseID={cid}" style="color: blue">26-{cid}</a>'
        for cid in case_ids
    )
    return f"<html><body>{rows}</body></html>"


def _discovery_fixtures(
    date_from: str, date_to: str, case_ids: list[str]
) -> dict[SemanticKey, httpx.Response]:
    fixtures: dict[SemanticKey, httpx.Response] = {}

    session_request = httpx.Request("GET", SEARCH)
    fixtures[semantic_key(session_request)] = httpx.Response(
        200, request=session_request, text=SESSION_LANDING_HTML, headers=_SESSION_COOKIES
    )

    node_request = httpx.Request("POST", SEARCH, data=NODE)
    fixtures[semantic_key(node_request)] = httpx.Response(
        200, request=node_request, text=NODE_SELECT_HTML
    )

    search_fields = {
        "SearchBy": "6",
        "SearchType": "CASE",
        "SearchMode": "FILED",
        "DateFiledOnAfter": date_from,
        "DateFiledOnBefore": date_to,
        **NODE,
    }
    search_request = httpx.Request("POST", SEARCH, data=search_fields)
    fixtures[semantic_key(search_request)] = httpx.Response(
        200, request=search_request, text=_search_results_html(case_ids)
    )
    return fixtures


def _source_builder_for(case_ids: list[str], date_from: str, date_to: str):
    """A `source_builder` closure standing in for `build_source(throttle=...,
    transport=...)` (the production default), wired to a small replay set
    covering exactly `[date_from, date_to]`.
    """
    fixtures = _discovery_fixtures(date_from, date_to, case_ids)

    def builder(*, throttle=None, transport=None):
        del throttle, transport  # this test controls both explicitly
        return build_source(
            throttle=_fast_throttle(), transport=FixtureReplayTransport(fixtures)
        )

    return builder


@pytest.fixture(autouse=True)
def _clean_redis(redis_client):
    """Stream + idempotency keys this module's tests touch, before and after."""
    redis_client.delete(STREAM)
    idem_keys = redis_client.keys("idem:*")
    if idem_keys:
        redis_client.delete(*idem_keys)
    yield
    redis_client.delete(STREAM)
    idem_keys = redis_client.keys("idem:*")
    if idem_keys:
        redis_client.delete(*idem_keys)


# -- Task 1: dispatch -- jobs row + XADD + SETNX submission dedup -----------


def test_dispatch_creates_jobs_row_and_stream_entry(db, redis_client, pg_pool):
    job_id = dispatch(redis_client, pg_pool, "odyssey", "01/01/2026", "01/02/2026", overlap_days=0)

    with db.cursor() as cur:
        cur.execute(
            "SELECT source, date_from, date_to, overlap_days, status FROM jobs WHERE id = %s",
            (job_id,),
        )
        row = cur.fetchone()
    assert row == ("odyssey", "01/01/2026", "01/02/2026", 0, "queued")

    assert redis_client.xlen(STREAM) == 1
    entries = redis_client.xrange(STREAM)
    _message_id, fields = entries[0]
    assert fields == {
        "job_id": str(job_id),
        "source": "odyssey",
        "date_from": "01/01/2026",
        "date_to": "01/02/2026",
        "overlap_days": "0",
    }


def test_dispatch_duplicate_submission_returns_same_job_id_no_second_xadd(
    db, redis_client, pg_pool
):
    job_id_1 = dispatch(redis_client, pg_pool, "odyssey", "02/01/2026", "02/02/2026")
    job_id_2 = dispatch(redis_client, pg_pool, "odyssey", "02/01/2026", "02/02/2026")

    assert job_id_1 == job_id_2
    assert redis_client.xlen(STREAM) == 1

    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM jobs WHERE date_from = %s", ("02/01/2026",))
        assert cur.fetchone()[0] == 1


def test_dispatch_different_params_do_not_dedup(db, redis_client, pg_pool):
    job_id_1 = dispatch(redis_client, pg_pool, "odyssey", "01/10/2026", "01/11/2026")
    job_id_2 = dispatch(redis_client, pg_pool, "odyssey", "01/12/2026", "01/13/2026")

    assert job_id_1 != job_id_2
    assert redis_client.xlen(STREAM) == 2


def test_dispatch_cli_prints_job_id(db, redis_client, pg_pool, monkeypatch, capsys):
    # Fallbacks mirror tests/conftest.py's `_TEST_DATABASE_URL_DEFAULT` /
    # `_TEST_REDIS_URL_DEFAULT` (D-12) -- `dispatch_main` opens its own
    # pool/client from these env vars, independent of the `db`/`redis_client`
    # fixtures, so a bare run must still land in the suite's own database and
    # keyspace, never the demo stack's.
    monkeypatch.setenv(
        "DATABASE_URL",
        os.environ.get(
            "TEST_DATABASE_URL", "postgresql://odyssey:odyssey@localhost:5433/odyssey_test"
        ),
    )
    monkeypatch.setenv("REDIS_URL", os.environ.get("REDIS_URL", "redis://localhost:6380/15"))

    job_id = dispatch_main(
        ["--source", "odyssey", "--date-from", "03/01/2026", "--date-to", "03/02/2026"]
    )

    captured = capsys.readouterr()
    assert f"job_id={job_id}" in captured.out


# -- Task 2: consumer -- consumer group + XREADGROUP + idempotent seeding ---


def test_ensure_group_is_idempotent(redis_client):
    ensure_group(redis_client)
    ensure_group(redis_client)  # must not raise BUSYGROUP


def test_extract_case_ids_dedups_within_page_preserves_order():
    html = (
        '<a href="CaseDetail.aspx?CaseID=100">a</a>'
        '<a href="CaseDetail.aspx?CaseID=200">b</a>'
        '<a href="CaseDetail.aspx?CaseID=100">a again</a>'
    )
    assert extract_case_ids(html) == ["100", "200"]


def test_consume_once_seeds_work_items_and_acks(db, redis_client, pg_pool):
    ensure_group(redis_client)
    job_id = dispatch(redis_client, pg_pool, "odyssey", "04/01/2026", "04/02/2026")

    case_ids = ["9001", "9002", "9003"]
    builder = _source_builder_for(case_ids, "04/01/2026", "04/02/2026")

    result = consume_once(redis_client, pg_pool, source_builder=builder)

    assert result is not None
    assert result.reported_count == 3
    assert result.collected_count == 3

    with db.cursor() as cur:
        cur.execute(
            "SELECT case_id FROM work_items WHERE job_id = %s ORDER BY case_id", (job_id,)
        )
        seeded = [row[0] for row in cur.fetchall()]
    assert seeded == sorted(case_ids)

    pending = redis_client.xpending(STREAM, GROUP)
    assert pending["pending"] == 0


def test_run_discovery_reseed_is_idempotent(db, redis_client, pg_pool):
    ensure_group(redis_client)
    job_id = dispatch(redis_client, pg_pool, "odyssey", "05/01/2026", "05/02/2026")
    fields = {
        "job_id": str(job_id),
        "source": "odyssey",
        "date_from": "05/01/2026",
        "date_to": "05/02/2026",
        "overlap_days": "0",
    }
    case_ids = ["9101", "9102"]
    builder = _source_builder_for(case_ids, "05/01/2026", "05/02/2026")

    first = run_discovery(redis_client, pg_pool, fields, source_builder=builder)
    second = run_discovery(redis_client, pg_pool, fields, source_builder=builder)

    assert first.reported_count == 2
    assert first.collected_count == 2
    assert second.reported_count == 2  # still rendered on the page
    assert second.collected_count == 0  # ON CONFLICT DO NOTHING -- no dup rows

    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM work_items WHERE job_id = %s", (job_id,))
        assert cur.fetchone()[0] == 2


def test_consume_once_empty_discovery_seeds_zero_and_still_acks(db, redis_client, pg_pool):
    ensure_group(redis_client)
    dispatch(redis_client, pg_pool, "odyssey", "06/01/2026", "06/02/2026")
    builder = _source_builder_for([], "06/01/2026", "06/02/2026")

    result = consume_once(redis_client, pg_pool, source_builder=builder)

    assert result is not None
    assert result.reported_count == 0
    assert result.collected_count == 0

    pending = redis_client.xpending(STREAM, GROUP)
    assert pending["pending"] == 0


def test_consume_once_returns_none_when_no_message_available(redis_client, pg_pool):
    ensure_group(redis_client)
    result = consume_once(redis_client, pg_pool, block_ms=100)
    assert result is None


class _RaisingSource:
    """Stand-in `OdysseySource` whose `collect_all_pages` always raises --
    simulates the real 05-01 Task 3 checkpoint finding (a still-truncated
    real search fixture whose narrowed sub-range was never captured, so
    `collect_all_pages` raises `UnmatchedFixtureError` from deep inside
    `HttpxOdysseySource`) without needing a real truncated fixture set.
    """

    def collect_all_pages(self, date_from: str, date_to: str) -> list[str]:
        raise UnmatchedFixtureError(
            "POST",
            "https://odyssey.mctx.org/County/Search.aspx",
            ("POST", "https://odyssey.mctx.org/County/Search.aspx", ()),
        )


def test_consume_once_survives_per_message_exception_and_marks_job_degraded(
    db, redis_client, pg_pool
):
    """05-01 Task 3a: a per-message exception escaping `run_discovery`
    (anything `PaginationLoopError`'s own internal handling doesn't already
    cover) must not propagate out of `consume_once` -- that would crash
    `main()`'s forever loop and restart-storm the whole consumer container.
    The job is marked degraded directly (never merely logged) and the
    message is XACK'd, not left pending (see `consume_once`'s docstring for
    why XACK, not leave-pending, is the right call here).
    """
    ensure_group(redis_client)
    job_id = dispatch(redis_client, pg_pool, "odyssey", "08/01/2026", "08/02/2026")

    def builder(*, throttle=None, transport=None):
        del throttle, transport
        return _RaisingSource()

    result = consume_once(redis_client, pg_pool, source_builder=builder)

    assert result is not None
    assert result.reported_count == 0
    assert result.collected_count == 0

    with db.cursor() as cur:
        cur.execute("SELECT status, degraded FROM jobs WHERE id = %s", (job_id,))
        row = cur.fetchone()
    assert row == ("degraded", True)

    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM work_items WHERE job_id = %s", (job_id,))
        assert cur.fetchone()[0] == 0

    # XACK'd, not left pending -- a deterministic per-message failure would
    # otherwise be reclaimed by XAUTOCLAIM and re-fail forever.
    pending = redis_client.xpending(STREAM, GROUP)
    assert pending["pending"] == 0


# -- 05-REVIEW.md CR-01: KeyError/ValueError from a malformed message must --
# -- also never crash consume_once's caller -- only OdysseyError was caught.


def test_consume_once_survives_malformed_message_missing_job_id_and_still_acks(
    redis_client, pg_pool
):
    """A Stream entry missing the `job_id` field entirely raises `KeyError`
    from deep inside `run_discovery` (`fields["job_id"]`) -- before CR-01,
    only `OdysseyError` was caught here, so this escaped `consume_once` and
    crashed `main()`'s forever loop. `job_id` is unsalvageable (never
    present), so there is no `jobs` row to mark degraded -- the message is
    still XACK'd rather than left to redeliver forever.
    """
    ensure_group(redis_client)
    redis_client.xadd(
        STREAM,
        {
            "source": "odyssey",
            "date_from": "09/01/2026",
            "date_to": "09/02/2026",
            "overlap_days": "0",
        },
    )

    result = consume_once(redis_client, pg_pool)

    assert result is not None
    assert result.reported_count == 0
    assert result.collected_count == 0

    pending = redis_client.xpending(STREAM, GROUP)
    assert pending["pending"] == 0


def test_consume_once_survives_malformed_message_non_numeric_job_id_and_still_acks(
    redis_client, pg_pool
):
    """A Stream entry with a non-numeric `job_id` raises `ValueError` from
    `int(fields["job_id"])` inside `run_discovery` -- also not an
    `OdysseyError` subclass. `job_id` is present but unsalvageable as an
    int, so mark-degraded is skipped (there's no valid job row to update),
    but the message is still XACK'd, not left pending forever.
    """
    ensure_group(redis_client)
    redis_client.xadd(
        STREAM,
        {
            "job_id": "not-a-number",
            "source": "odyssey",
            "date_from": "09/03/2026",
            "date_to": "09/04/2026",
            "overlap_days": "0",
        },
    )

    result = consume_once(redis_client, pg_pool)

    assert result is not None
    assert result.reported_count == 0
    assert result.collected_count == 0

    pending = redis_client.xpending(STREAM, GROUP)
    assert pending["pending"] == 0


def test_consume_once_malformed_message_salvages_job_id_and_marks_degraded(
    db, redis_client, pg_pool
):
    """When `job_id` itself IS salvageable (numeric, and a real `jobs` row)
    but another required field (`date_from`) is missing -- KeyError from
    deeper in `run_discovery` -- CR-01's fix salvages `job_id` from the raw
    fields and marks that job degraded directly, same treatment as any other
    per-message discovery failure.
    """
    ensure_group(redis_client)
    job_id = dispatch(redis_client, pg_pool, "odyssey", "09/05/2026", "09/06/2026")
    # Drain the well-formed dispatch message so only the malformed one below
    # is what consume_once actually reads.
    redis_client.xtrim(STREAM, maxlen=0)
    redis_client.xadd(STREAM, {"job_id": str(job_id), "source": "odyssey"})

    result = consume_once(redis_client, pg_pool)

    assert result is not None
    assert result.reported_count == 0
    assert result.collected_count == 0

    with db.cursor() as cur:
        cur.execute("SELECT status, degraded FROM jobs WHERE id = %s", (job_id,))
        row = cur.fetchone()
    assert row == ("degraded", True)

    pending = redis_client.xpending(STREAM, GROUP)
    assert pending["pending"] == 0


# -- Plan 06 Task 1: XAUTOCLAIM reclaim + poison-pill circuit breaker -------


def test_reclaim_stale_discoveries_reprocesses_dead_discoverer_message(db, redis_client, pg_pool):
    """A message delivered to a consumer that then dies before XACKing is
    reclaimed by a separate XAUTOCLAIM sweep and idempotently reprocessed --
    QUEUE-11's crash-recovery half.
    """
    ensure_group(redis_client)
    job_id = dispatch(redis_client, pg_pool, "odyssey", "07/01/2026", "07/02/2026")

    # Simulate a dead discoverer: XREADGROUP delivers the message to some
    # consumer, which then crashes before calling run_discovery or XACK.
    resp = redis_client.xreadgroup(
        groupname=GROUP, consumername="dead-consumer", streams={STREAM: ">"}, count=1, block=1000
    )
    [(_stream_name, messages)] = resp
    assert len(messages) == 1

    case_ids = ["9201", "9202"]
    builder = _source_builder_for(case_ids, "07/01/2026", "07/02/2026")

    # min_idle_ms=0 reclaims immediately, without needing a real sleep.
    results = reclaim_stale_discoveries(redis_client, pg_pool, min_idle_ms=0, source_builder=builder)

    assert len(results) == 1
    assert results[0].reported_count == 2
    assert results[0].collected_count == 2

    with db.cursor() as cur:
        cur.execute(
            "SELECT case_id FROM work_items WHERE job_id = %s ORDER BY case_id", (job_id,)
        )
        seeded = [row[0] for row in cur.fetchall()]
    assert seeded == sorted(case_ids)

    pending = redis_client.xpending(STREAM, GROUP)
    assert pending["pending"] == 0


def test_reclaim_stale_discoveries_is_idempotent_no_duplicate_work_items(db, redis_client, pg_pool):
    """Reclaiming and reprocessing never double-seeds -- the same guarantee
    run_discovery's own reseed idempotency already provides (D-15), proven
    here through the reclaim path specifically.
    """
    ensure_group(redis_client)
    job_id = dispatch(redis_client, pg_pool, "odyssey", "07/05/2026", "07/06/2026")
    case_ids = ["9301", "9302", "9303"]
    builder = _source_builder_for(case_ids, "07/05/2026", "07/06/2026")

    # First delivery: processed normally and acked.
    consume_once(redis_client, pg_pool, source_builder=builder)

    # A sweep with nothing pending reclaims nothing.
    results = reclaim_stale_discoveries(redis_client, pg_pool, min_idle_ms=0, source_builder=builder)
    assert results == []

    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM work_items WHERE job_id = %s", (job_id,))
        assert cur.fetchone()[0] == 3


def test_reclaim_stale_discoveries_poison_pill_marks_job_degraded(db, redis_client, pg_pool):
    """A message reclaimed beyond POISON_THRESHOLD without ever being XACK'd
    marks its jobs row degraded and is fenced (acked) rather than reclaimed
    forever.
    """
    ensure_group(redis_client)
    job_id = dispatch(redis_client, pg_pool, "odyssey", "07/07/2026", "07/08/2026")

    resp = redis_client.xreadgroup(
        groupname=GROUP, consumername="dead-consumer", streams={STREAM: ">"}, count=1, block=1000
    )
    [(_stream_name, messages)] = resp
    message_id, _fields = messages[0]

    # Simulate the message having already been reclaimed past the poison
    # threshold without ever being XACK'd -- RETRYCOUNT sets XPENDING's
    # delivery counter directly, standing in for repeated prior XAUTOCLAIMs.
    redis_client.xclaim(
        STREAM,
        GROUP,
        "dead-consumer",
        min_idle_time=0,
        message_ids=[message_id],
        retrycount=POISON_THRESHOLD + 1,
        justid=True,
    )

    results = reclaim_stale_discoveries(redis_client, pg_pool, min_idle_ms=0)

    assert results == [None]

    with db.cursor() as cur:
        cur.execute("SELECT status, degraded FROM jobs WHERE id = %s", (job_id,))
        row = cur.fetchone()
    assert row == ("degraded", True)

    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM work_items WHERE job_id = %s", (job_id,))
        assert cur.fetchone()[0] == 0

    pending = redis_client.xpending(STREAM, GROUP)
    assert pending["pending"] == 0


def test_reclaim_stale_discoveries_returns_empty_list_when_nothing_pending(redis_client, pg_pool):
    ensure_group(redis_client)
    results = reclaim_stale_discoveries(redis_client, pg_pool, min_idle_ms=0)
    assert results == []


# -- CR-01 (06-REVIEW.md): reclaim_stale_discoveries must survive the exact --
# -- same per-message failure classes consume_once was hardened against --
# -- (05-REVIEW.md CR-01/CR-02) -- this path had no equivalent coverage. ----


def test_reclaim_stale_discoveries_survives_malformed_message_missing_job_id_and_still_acks(
    redis_client, pg_pool
):
    """A reclaimed Stream entry missing the `job_id` field entirely must not
    crash `reclaim_stale_discoveries` -- before CR-01's fix,
    `job_id = int(fields["job_id"])` ran unconditionally and raised `KeyError`
    uncaught, and neither `run_forever` nor `main()` wrap this call in
    try/except, so the crash would propagate all the way out of the
    consumer process."""
    ensure_group(redis_client)
    redis_client.xadd(
        STREAM,
        {
            "source": "odyssey",
            "date_from": "10/01/2026",
            "date_to": "10/02/2026",
            "overlap_days": "0",
        },
    )
    resp = redis_client.xreadgroup(
        groupname=GROUP, consumername="dead-consumer", streams={STREAM: ">"}, count=1, block=1000
    )
    [(_stream_name, messages)] = resp
    assert len(messages) == 1

    results = reclaim_stale_discoveries(redis_client, pg_pool, min_idle_ms=0)

    assert results == [None]
    pending = redis_client.xpending(STREAM, GROUP)
    assert pending["pending"] == 0


def test_reclaim_stale_discoveries_survives_malformed_message_non_numeric_job_id_and_still_acks(
    redis_client, pg_pool
):
    """A reclaimed Stream entry with a non-numeric `job_id` must not crash
    `reclaim_stale_discoveries` -- `job_id` is present but unsalvageable as
    an int, so mark-degraded is skipped (there's no valid job row to
    update), but the message is still XACK'd, not left pending forever."""
    ensure_group(redis_client)
    redis_client.xadd(
        STREAM,
        {
            "job_id": "not-a-number",
            "source": "odyssey",
            "date_from": "10/03/2026",
            "date_to": "10/04/2026",
            "overlap_days": "0",
        },
    )
    resp = redis_client.xreadgroup(
        groupname=GROUP, consumername="dead-consumer", streams={STREAM: ">"}, count=1, block=1000
    )
    [(_stream_name, messages)] = resp
    assert len(messages) == 1

    results = reclaim_stale_discoveries(redis_client, pg_pool, min_idle_ms=0)

    assert results == [None]
    pending = redis_client.xpending(STREAM, GROUP)
    assert pending["pending"] == 0


def test_reclaim_stale_discoveries_survives_run_discovery_odyssey_error_and_marks_degraded(
    db, redis_client, pg_pool
):
    """A reclaimed message with `job_id` present but another required field
    missing (or any non-`PaginationLoopError` `OdysseyError`, e.g.
    `UnmatchedFixtureError`) must not crash `reclaim_stale_discoveries` --
    before CR-01's fix, the `run_discovery` call inside the reclaim loop had
    no try/except at all. The job is marked degraded directly (never merely
    logged) and the message is XACK'd, not left pending."""
    ensure_group(redis_client)
    job_id = dispatch(redis_client, pg_pool, "odyssey", "10/05/2026", "10/06/2026")

    resp = redis_client.xreadgroup(
        groupname=GROUP, consumername="dead-consumer", streams={STREAM: ">"}, count=1, block=1000
    )
    [(_stream_name, messages)] = resp
    assert len(messages) == 1

    def builder(*, throttle=None, transport=None):
        del throttle, transport
        return _RaisingSource()

    results = reclaim_stale_discoveries(redis_client, pg_pool, min_idle_ms=0, source_builder=builder)

    assert len(results) == 1
    assert results[0].reported_count == 0
    assert results[0].collected_count == 0

    with db.cursor() as cur:
        cur.execute("SELECT status, degraded FROM jobs WHERE id = %s", (job_id,))
        row = cur.fetchone()
    assert row == ("degraded", True)

    with db.cursor() as cur:
        cur.execute("SELECT count(*) FROM work_items WHERE job_id = %s", (job_id,))
        assert cur.fetchone()[0] == 0

    pending = redis_client.xpending(STREAM, GROUP)
    assert pending["pending"] == 0


# -- 05-REVIEW.md CR-02: reclaim_stale_discoveries must actually be invoked --
# -- by the running consumer, not just implemented + tested in isolation. ---


def test_run_forever_calls_reclaim_every_polls_per_reclaim_iterations_with_same_seam(
    monkeypatch,
):
    """`main()`'s prior inlined `while True: consume_once(...)` loop never
    called `reclaim_stale_discoveries` -- a dead discoverer's stranded PEL
    entry was never reclaimed. `run_forever` is the extracted, testable
    replacement: it calls `consume_once` every iteration and
    `reclaim_stale_discoveries` every `polls_per_reclaim`th iteration, using
    the EXACT SAME `source_builder`/`throttle`/`transport` seam for both
    calls (CR-02's caution -- reclaim must never fall back to defaults that
    would hit the live network). `consume_once`/`reclaim_stale_discoveries`
    are monkeypatched here so this test needs no real Redis/Postgres and
    never spins a real forever-loop (`max_iterations` is a test-only seam).
    """
    consume_calls: list[tuple[object, object, object]] = []
    reclaim_calls: list[tuple[object, object, object]] = []

    def _fake_consume_once(
        redis_client, pool, *, source_builder, throttle, transport, block_ms, engine
    ):
        consume_calls.append((source_builder, throttle, transport))
        return None

    def _fake_reclaim(redis_client, pool, *, source_builder, throttle, transport, engine):
        reclaim_calls.append((source_builder, throttle, transport))
        return []

    monkeypatch.setattr("src.queue.consumer.consume_once", _fake_consume_once)
    monkeypatch.setattr("src.queue.consumer.reclaim_stale_discoveries", _fake_reclaim)

    sentinel_builder = object()
    sentinel_throttle = object()
    sentinel_transport = object()

    poll_count = run_forever(
        object(),
        object(),
        source_builder=sentinel_builder,
        throttle=sentinel_throttle,
        transport=sentinel_transport,
        polls_per_reclaim=2,
        max_iterations=5,
    )

    assert poll_count == 5
    assert len(consume_calls) == 5
    # Fires at iteration 2 and 4 (5 // 2 == 2), never at 1/3/5.
    assert len(reclaim_calls) == 2
    assert all(
        call == (sentinel_builder, sentinel_throttle, sentinel_transport) for call in consume_calls
    )
    assert all(
        call == (sentinel_builder, sentinel_throttle, sentinel_transport) for call in reclaim_calls
    )


def test_run_forever_default_cadence_matches_polls_per_reclaim_constant():
    """The default `polls_per_reclaim` argument mirrors the module-level
    `POLLS_PER_RECLAIM` constant `main()` relies on -- not an independent
    hardcoded default that could silently drift from it."""
    import inspect

    from src.queue.consumer import POLLS_PER_RECLAIM

    signature = inspect.signature(run_forever)
    assert signature.parameters["polls_per_reclaim"].default == POLLS_PER_RECLAIM
