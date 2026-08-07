"""Redis-transport seam tests (API-05/API-08, D-07/D-19/D-23).

Covers 04-06-PLAN.md Task 1's `<behavior>` block: `publish_progress`
publishes the content-free literal `"1"` to `progress:{job_id}` and swallows
a raised redis error rather than propagating it (SC#2/D-12);
`xadd_webhook_event` targets the durable `webhooks:deliver` stream with
stringified fields (D-19); `build_webhook_payload`'s counts equal
`count_by_status()` for a finalized job -- the same function every SSE
snapshot and `GET /jobs/{id}` read (D-23/D-27), so the webhook agrees with
both by construction.

11-09-PLAN.md Task 1 adds `build_drift_alert_payload` coverage (D-09/D-10):
the flat eight-key structural drift shape, its list-field JSON wire-shape
round-tripping through the exact `str()` coercion `xadd_webhook_event`
applies, a no-container-types guard, and a real-fixture content test proving
no parsed party name or address ever reaches the payload.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
import redis

from src.queue.finalize import count_by_status, maybe_finalize
from src.realtime.publisher import (
    build_drift_alert_payload,
    build_webhook_payload,
    publish_progress,
    xadd_webhook_event,
)
from src.sources.odyssey.parser import parse_case_detail
from tests.conftest import HAPPY_PATH_DIR
from tools.parse_drift_canary import check_pinned_details, decide_verdict


class _RecordingRedis:
    """Fake redis client -- records every `publish()` call, never touches
    the network."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def publish(self, channel: str, message: str) -> None:
        self.calls.append((channel, message))


class _RaisingRedis:
    """Fake redis client whose `publish()` always raises a `redis.RedisError`."""

    def publish(self, channel: str, message: str) -> None:
        raise redis.ConnectionError("simulated connection drop")


def test_publish_progress_publishes_content_free_nudge():
    fake = _RecordingRedis()

    publish_progress(fake, 7)

    assert fake.calls == [("progress:7", "1")]


def test_publish_progress_never_raises_on_a_redis_error():
    """A dropped PUBLISH is a non-bug (SSE self-heals via re-snapshot,
    D-12) -- publish_progress never raises up to the worker/reaper loop."""
    raising = _RaisingRedis()

    publish_progress(raising, 7)  # must not raise


def test_publish_progress_carries_no_count():
    """SC#2: the pub/sub message is a pure wakeup literal -- never a
    serialized count or job state that could travel through Redis."""
    fake = _RecordingRedis()

    publish_progress(fake, 42)

    _channel, message = fake.calls[0]
    assert message == "1"
    assert "pending" not in message and "claimed" not in message and "done" not in message


@pytest.mark.requires_redis
def test_xadd_webhook_event_targets_webhooks_deliver(redis_client):
    redis_client.delete("webhooks:deliver")
    payload = {"job_id": 99, "status": "completed", "engine": "httpx", "duration": 12.5}

    xadd_webhook_event(redis_client, payload)

    try:
        entries = redis_client.xrange("webhooks:deliver")
        assert len(entries) == 1
        _msg_id, fields = entries[0]
        assert fields == {
            "job_id": "99",
            "status": "completed",
            "engine": "httpx",
            "duration": "12.5",
        }
    finally:
        redis_client.delete("webhooks:deliver")


def _seed_job(db, *, reported_count=2, degraded=False):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (source, date_from, date_to, reported_count, degraded) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            ("odyssey", "2026-01-01", "2026-01-31", reported_count, degraded),
        )
        job_id = cur.fetchone()[0]
    db.commit()
    return job_id


def _seed_work_item(db, job_id, case_id, status="done"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO work_items (job_id, case_id, status) VALUES (%s, %s, %s) RETURNING id",
            (job_id, case_id, status),
        )
    db.commit()


@pytest.mark.requires_postgres
def test_build_webhook_payload_matches_d23_shape(db, pg_pool):
    job_id = _seed_job(db, reported_count=2, degraded=False)
    _seed_work_item(db, job_id, "1001", status="done")
    _seed_work_item(db, job_id, "1002", status="done")

    assert maybe_finalize(pg_pool, job_id) is True

    payload = build_webhook_payload(pg_pool, job_id)

    assert payload["job_id"] == job_id
    assert payload["status"] == "completed"
    assert payload["counts"] == count_by_status(pg_pool, job_id)
    assert payload["reported_vs_collected"] == {"reported": 2, "collected": 2}
    assert payload["engine"] is not None
    assert payload["duration"] is not None


@pytest.mark.requires_postgres
def test_build_webhook_payload_degraded_status(db, pg_pool):
    job_id = _seed_job(db, reported_count=3, degraded=True)
    _seed_work_item(db, job_id, "2001", status="done")
    _seed_work_item(db, job_id, "2002", status="failed")

    assert maybe_finalize(pg_pool, job_id) is True

    payload = build_webhook_payload(pg_pool, job_id)

    assert payload["status"] == "degraded"
    assert payload["counts"] == count_by_status(pg_pool, job_id)


# ---------------------------------------------------------------------------
# build_drift_alert_payload (11-09-PLAN.md Task 1, D-09/D-10)
# ---------------------------------------------------------------------------


class _FakeDetailSource:
    """Fake source for `check_pinned_details`: returns the same fixed HTML
    body for every CaseID -- enough to drive a real `decide_verdict` result
    with no network."""

    def __init__(self, html: str) -> None:
        self._html = html

    def fetch_detail(self, case_id: str) -> str:
        return self._html


def _drift_verdict_from_case(html: str, case_id: str, case) -> dict:
    details = check_pinned_details(
        _FakeDetailSource(html), [case_id], parse_fn=lambda _html, _case_info: case
    )
    search_result = {"settled": True, "failed_fields": []}
    return decide_verdict(search_result, details)[1]


def test_build_drift_alert_payload_returns_exactly_the_eight_keys():
    verdict = {
        "run_at": "2026-08-01T00:00:00Z",
        "exit_code": 2,
        "search_form": {"failed_fields": []},
        "pinned_details": {
            "pinned": 5,
            "checked": 5,
            "anchor_absent": [],
            "absent_by_field": {"address": ["1", "2"]},
        },
    }

    payload = build_drift_alert_payload(verdict)

    assert sorted(payload) == [
        "absent_fields",
        "affected_case_ids",
        "affected_count",
        "event",
        "exit_code",
        "failed_checks",
        "pinned_count",
        "run_at",
    ]
    assert payload["event"] == "drift"
    assert json.loads(payload["affected_case_ids"]) == ["1", "2"]
    assert json.loads(payload["absent_fields"]) == ["address"]
    assert payload["affected_count"] == 2
    assert payload["pinned_count"] == 5


def test_build_drift_alert_payload_affected_case_ids_include_anchor_absent():
    verdict = {
        "run_at": "x",
        "exit_code": 2,
        "search_form": {"failed_fields": []},
        "pinned_details": {"pinned": 1, "checked": 1, "anchor_absent": ["9"], "absent_by_field": {}},
    }

    payload = build_drift_alert_payload(verdict)

    assert payload["event"] == "drift"
    assert json.loads(payload["affected_case_ids"]) == ["9"]
    assert payload["affected_count"] == 1


def test_build_drift_alert_payload_no_value_is_a_container_type():
    verdict = {
        "run_at": "x",
        "exit_code": 2,
        "search_form": {"failed_fields": ["SortBy"]},
        "pinned_details": {"pinned": 1, "checked": 1, "anchor_absent": ["9"], "absent_by_field": {}},
    }

    payload = build_drift_alert_payload(verdict)

    assert not any(isinstance(v, (list, tuple, dict, set)) for v in payload.values())


def test_build_drift_alert_payload_affected_count_never_exceeds_pinned_count():
    verdict = {
        "run_at": "x",
        "exit_code": 2,
        "search_form": {"failed_fields": []},
        "pinned_details": {
            "pinned": 5,
            "checked": 2,
            "anchor_absent": ["a1"],
            "absent_by_field": {"address": ["a1", "a2"]},
        },
    }

    payload = build_drift_alert_payload(verdict)

    assert payload["affected_count"] <= payload["pinned_count"]


def test_build_drift_alert_payload_list_fields_round_trip_through_xadd_coercion():
    """Applies the exact `{k: str(v)}` coercion `xadd_webhook_event` performs,
    then `json.loads`es each list-shaped field back -- proving the wire
    shape survives the real stringify step, not just this test's own
    assumption about it."""
    verdict = {
        "run_at": "2026-08-01T00:00:00Z",
        "exit_code": 2,
        "search_form": {"failed_fields": ["SortBy", "__VIEWSTATE"]},
        "pinned_details": {
            "pinned": 3,
            "checked": 3,
            "anchor_absent": ["c1"],
            "absent_by_field": {"address": ["c2"], "role": ["c1", "c3"]},
        },
    }
    original = build_drift_alert_payload(verdict)

    wire = {k: str(v) for k, v in original.items()}

    assert json.loads(wire["affected_case_ids"]) == json.loads(original["affected_case_ids"])
    assert json.loads(wire["absent_fields"]) == json.loads(original["absent_fields"])
    assert json.loads(wire["failed_checks"]) == json.loads(original["failed_checks"])
    assert json.loads(wire["failed_checks"]) == ["SortBy", "__VIEWSTATE"]


def test_build_drift_alert_payload_is_a_pure_function_of_the_verdict():
    """No connection, no environment read, no query -- calling it twice with
    an equal verdict dict produces an equal payload."""
    verdict = {
        "run_at": "x",
        "exit_code": 2,
        "search_form": {"failed_fields": []},
        "pinned_details": {"pinned": 1, "checked": 1, "anchor_absent": ["9"], "absent_by_field": {}},
    }

    assert build_drift_alert_payload(verdict) == build_drift_alert_payload(dict(verdict))


# ---------------------------------------------------------------------------
# _safe_case_id / the CaseID shape guard at the drift-payload seam
# (13-02-PLAN.md Task 1, D-04 -- 11-VERIFICATION.md finding (c))
# ---------------------------------------------------------------------------


def test_drift_payload_replaces_a_malformed_case_id_with_the_sentinel():
    """A value with a space (or any character outside the accepted set)
    never crosses the wire -- the decoded `affected_case_ids` carries the
    sentinel at that position, and the raw value appears nowhere in the
    serialized payload."""
    verdict = {
        "run_at": "x",
        "exit_code": 2,
        "search_form": {"failed_fields": []},
        "pinned_details": {
            "pinned": 1,
            "checked": 1,
            "anchor_absent": ["SMITH, JOHN <b>"],
            "absent_by_field": {},
        },
    }

    payload = build_drift_alert_payload(verdict)

    decoded = json.loads(payload["affected_case_ids"])
    assert decoded == ["malformed-case-id"]
    rendered = json.dumps(payload)
    assert "SMITH, JOHN <b>" not in rendered


def test_safe_case_id_rejects_a_trailing_newline_suffixed_value():
    """WR-01 regression: Python's `$` anchor (without `re.MULTILINE`) matches
    immediately before a trailing newline, not only at the true end of
    string -- so a naive `^...$` pattern would let `"1234\n"` pass through
    unsanitized. `_CASE_ID_PATTERN` must use `\\Z` instead, which anchors
    only at the true end of string."""
    from src.realtime.publisher import _MALFORMED_CASE_ID, _safe_case_id

    assert _safe_case_id("1234\n") == _MALFORMED_CASE_ID


def test_drift_payload_preserves_affected_count_when_ids_are_replaced():
    """Two distinct malformed ids yield two sentinel entries -- the count
    stays truthful about how many cases were implicated even though their
    identifiers are suppressed."""
    verdict = {
        "run_at": "x",
        "exit_code": 2,
        "search_form": {"failed_fields": []},
        "pinned_details": {
            "pinned": 2,
            "checked": 2,
            "anchor_absent": ["a b", "c d"],
            "absent_by_field": {},
        },
    }

    payload = build_drift_alert_payload(verdict)

    decoded = json.loads(payload["affected_case_ids"])
    assert decoded == ["malformed-case-id", "malformed-case-id"]
    assert payload["affected_count"] == 2

    well_formed_verdict = {
        "run_at": "x",
        "exit_code": 2,
        "search_form": {"failed_fields": []},
        "pinned_details": {
            "pinned": 2,
            "checked": 2,
            "anchor_absent": ["1001", "1002"],
            "absent_by_field": {},
        },
    }
    well_formed_payload = build_drift_alert_payload(well_formed_verdict)
    assert well_formed_payload["affected_count"] == payload["affected_count"]


def test_drift_payload_passes_a_fixture_stem_case_id_through_unchanged(caplog):
    """The offline `--detail-fixture` path's pseudo-CaseID is a fixture
    filename stem (non-numeric) -- it must still pass through unchanged,
    with no sentinel and no warning."""
    verdict = {
        "run_at": "x",
        "exit_code": 2,
        "search_form": {"failed_fields": []},
        "pinned_details": {
            "pinned": 1,
            "checked": 1,
            "anchor_absent": ["parser_drift_detail"],
            "absent_by_field": {},
        },
    }

    with caplog.at_level("WARNING"):
        payload = build_drift_alert_payload(verdict)

    decoded = json.loads(payload["affected_case_ids"])
    assert decoded == ["parser_drift_detail"]
    assert caplog.records == []


def test_drift_payload_warning_never_contains_the_rejected_value(caplog):
    """Exactly one `logger.warning` fires per payload build that performed
    at least one replacement, carrying only the replacement count -- the
    rejected value must never appear in the record's message or any of its
    `extra` fields (whole reason it was rejected: it may carry PII)."""
    rejected_value = "SMITH, JOHN <b>onclick=alert(1)</b>"
    verdict = {
        "run_at": "x",
        "exit_code": 2,
        "search_form": {"failed_fields": []},
        "pinned_details": {
            "pinned": 1,
            "checked": 1,
            "anchor_absent": [rejected_value],
            "absent_by_field": {},
        },
    }

    with caplog.at_level("WARNING"):
        build_drift_alert_payload(verdict)

    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    record = warnings[0]
    assert rejected_value not in record.getMessage()
    for value in record.__dict__.values():
        assert rejected_value not in str(value)
    assert record.__dict__.get("replaced_count") == 1


def test_drift_payload_key_set_and_wire_shape_are_unchanged_by_the_guard():
    """For an all-well-formed verdict, the guard changes nothing: the eight
    keys in their original order, and the three `json.dumps`-encoded field
    types are identical to the pre-guard behaviour."""
    verdict = {
        "run_at": "2026-08-01T00:00:00Z",
        "exit_code": 2,
        "search_form": {"failed_fields": ["SortBy"]},
        "pinned_details": {
            "pinned": 3,
            "checked": 3,
            "anchor_absent": ["1001"],
            "absent_by_field": {"address": ["1002"]},
        },
    }

    payload = build_drift_alert_payload(verdict)

    assert list(payload.keys()) == [
        "event",
        "run_at",
        "exit_code",
        "failed_checks",
        "absent_fields",
        "affected_count",
        "pinned_count",
        "affected_case_ids",
    ]
    assert json.loads(payload["failed_checks"]) == ["SortBy"]
    assert json.loads(payload["absent_fields"]) == ["address"]
    assert json.loads(payload["affected_case_ids"]) == ["1001", "1002"]
    assert payload["affected_count"] == 2


def test_build_drift_alert_payload_never_leaks_a_real_party_name_or_address():
    """Content test (D-10) built from a REAL parsed happy-path fixture --
    negative evidence, not inspection: extracts a real party name and
    address, strips every party's address to force drift on this exact
    fixture (D-01's whole-set-absent-field severity rule, `checked == 1`),
    then asserts neither the real name nor the real address string appears
    in any payload value."""
    html = (HAPPY_PATH_DIR / "detail_007673af80c1.html").read_text(encoding="utf-8")
    case = parse_case_detail(html, {"case_id": "1000001", "case_number": "24-12345-P1"})
    name_party = next(p for p in case.parties if p.name)
    address_party = next(p for p in case.parties if p.address)

    stripped_case = replace(
        case, parties=[replace(p, address=None) for p in case.parties]
    )

    verdict = _drift_verdict_from_case(html, "1000001", stripped_case)
    assert verdict["verdict"] == "drift"
    assert verdict["pinned_details"]["absent_by_field"]["address"] == ["1000001"]

    payload = build_drift_alert_payload(verdict)

    for value in payload.values():
        rendered = str(value)
        assert name_party.name not in rendered
        assert address_party.address not in rendered
