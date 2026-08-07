"""SQL-layer provenance guard (DATA-04, DATA-05, quick task 260807-vfx).

`ValidatedCase`'s type layer and `_run_case_upsert`'s completeness-guard SQL
belt (`tests/test_upsert_completeness_guard.py`) both protect a stored row's
CONTENT from being blanked by a bad parse. Neither protects a stored row's
PROVENANCE: nothing stops a replay job's `ON CONFLICT DO UPDATE` from
overwriting a genuinely-populated LIVE row with a genuinely-populated REPLAY
row, because the anonymized replay fixtures carry real `case_number`/
`case_id` values (`src/data/ingest.py`'s module docstring) and collide on the
exact ON CONFLICT keys the live harvest uses. This already happened: on
2026-08-02 08:44 a replay job overwrote two of the 212 real rows
(`26-50281-P`, `26-50289-P`), corrupting `case_type` in the process.

This module proves a second, independent SQL-layer guard closes that gap --
mirroring `test_upsert_completeness_guard.py`'s own argument for why a
second, independent belt is needed even though the type layer already
exists: the type layer is only as strong as every call site that remembers
to use it, and `provenance_write_allowed`/`case_provenance_write_allowed`
make the refusal a property of the SQL itself, not of Python discipline.
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import re
import threading
import time
from pathlib import Path

import pytest

import src.queue.worker as worker_module
from src.data.upsert import (
    LIVE_ENGINE_LABELS,
    LIVE_PROVENANCE,
    REPLAY_PROVENANCE,
    provenance_for_engine,
    upsert_case,
    upsert_parties,
)
from src.queue.worker import _apply_mcad_enrichment, _process_item
from src.sources.odyssey.factory import ACCEPTED_ENGINES
from src.sources.odyssey.parser import parse_case_detail
from src.validation.completeness import ValidatedCase
from tests.conftest import load_fixture

pytestmark = pytest.mark.requires_postgres

SRC_ROOT = Path(__file__).resolve().parent.parent / "src"

CASE_INFO = {
    "case_id": "CID-3001",
    "case_number": "26-30001-P",
    "case_status": "Open",
}


def _load_three_party_case() -> ValidatedCase:
    html = load_fixture("synthetic", "case_detail_three_party.html")
    return parse_case_detail(html, CASE_INFO)


def _fetch_case_row(db, case_number):
    return db.execute(
        "SELECT case_id, filing_date, case_type, case_status, provenance, "
        "first_seen_at, last_seen_at, updated_at "
        "FROM cases WHERE case_number = %s",
        (case_number,),
    ).fetchone()


def _fetch_party_rows(db, case_number):
    return db.execute(
        "SELECT party_ordinal, role, name, address, updated_at "
        "FROM parties WHERE case_number = %s ORDER BY party_ordinal",
        (case_number,),
    ).fetchall()


# ---------------------------------------------------------------------------
# Task 1: the two SQL guard functions' truth table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stored, incoming, expected",
    [
        ("replay", "replay", True),
        ("live", "replay", False),
        (None, "replay", False),
        ("live", "live", True),
        (None, "live", True),
        ("replay", "live", True),
        ("live", None, False),
    ],
)
def test_provenance_write_allowed_truth_table(db, stored, incoming, expected):
    result = db.execute(
        "SELECT provenance_write_allowed(%s, %s)", (stored, incoming)
    ).fetchone()[0]
    assert result is expected


def test_case_provenance_write_allowed_agrees_with_the_direct_call(db):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO cases (case_number, case_id, provenance) VALUES (%s, %s, %s)",
            ("26-90001-P", "CID-90001", "live"),
        )
    db.commit()

    direct = db.execute(
        "SELECT provenance_write_allowed(%s, %s)", ("live", "replay")
    ).fetchone()[0]
    via_case = db.execute(
        "SELECT case_provenance_write_allowed(%s, %s)", ("26-90001-P", "replay")
    ).fetchone()[0]
    assert via_case == direct is False


def test_case_provenance_write_allowed_for_a_nonexistent_case_refuses_replay(db):
    result = db.execute(
        "SELECT case_provenance_write_allowed(%s, %s)", ("26-NONEXISTENT-P", "replay")
    ).fetchone()[0]
    assert result is False


def test_provenance_check_constraint_rejects_bogus_value_accepts_null(db):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO cases (case_number, case_id) VALUES (%s, %s)",
            ("26-90002-P", "CID-90002"),
        )
    db.commit()

    import psycopg

    with pytest.raises(psycopg.errors.CheckViolation):
        with db.cursor() as cur:
            cur.execute(
                "UPDATE cases SET provenance = %s WHERE case_number = %s",
                ("bogus", "26-90002-P"),
            )
    db.rollback()

    with db.cursor() as cur:
        cur.execute(
            "UPDATE cases SET provenance = NULL WHERE case_number = %s",
            ("26-90002-P",),
        )
    db.commit()


# ---------------------------------------------------------------------------
# Task 2: the guarded upsert statements + provenance_for_engine
# ---------------------------------------------------------------------------


def test_replay_write_over_live_case_is_refused_byte_identical(db):
    """The regression test for the 2026-08-02 incident's shape #1: a live
    row, overwritten by a replay write."""
    case = _load_three_party_case()
    upsert_case(db, case, provenance=LIVE_PROVENANCE)
    before = _fetch_case_row(db, case.case_number)

    changed = dataclasses.replace(
        case, case_type="Administration-AUGUSTINEhip-Independent", case_status="Corrupted"
    )
    result = upsert_case(db, changed, provenance=REPLAY_PROVENANCE)

    assert result.status == "refused"
    after = _fetch_case_row(db, case.case_number)
    assert after == before


def test_replay_write_over_null_provenance_case_is_refused_byte_identical(db):
    """The regression test for the 2026-08-02 incident's actual shape: the
    212 pre-guard rows read `provenance IS NULL` (no backfill), not `'live'`
    -- this proves NULL is protected too, not merely the explicit label."""
    case = _load_three_party_case()
    upsert_case(db, case, provenance=LIVE_PROVENANCE)
    with db.cursor() as cur:
        cur.execute(
            "UPDATE cases SET provenance = NULL WHERE case_number = %s",
            (case.case_number,),
        )
    db.commit()
    before = _fetch_case_row(db, case.case_number)
    assert before[4] is None  # sanity: provenance really is NULL

    changed = dataclasses.replace(case, case_type="CORRUPTED-BY-REPLAY")
    result = upsert_case(db, changed, provenance=REPLAY_PROVENANCE)

    assert result.status == "refused"
    after = _fetch_case_row(db, case.case_number)
    assert after == before


def test_live_write_over_replay_provenance_row_applies_and_stamps_live(db):
    case = _load_three_party_case()
    upsert_case(db, case, provenance=REPLAY_PROVENANCE)
    before = _fetch_case_row(db, case.case_number)

    time.sleep(0.01)
    changed = dataclasses.replace(case, case_status="Closed")
    result = upsert_case(db, changed, provenance=LIVE_PROVENANCE)

    assert result.status == "updated"
    after = _fetch_case_row(db, case.case_number)
    assert after[3] == "Closed"
    assert after[4] == "live"
    assert after[7] > before[7]


def test_live_write_over_null_provenance_row_restamps_live_without_freezing(db):
    case = _load_three_party_case()
    upsert_case(db, case, provenance=LIVE_PROVENANCE)
    with db.cursor() as cur:
        cur.execute(
            "UPDATE cases SET provenance = NULL WHERE case_number = %s",
            (case.case_number,),
        )
    db.commit()

    upsert_case(db, case, provenance=LIVE_PROVENANCE)

    after = _fetch_case_row(db, case.case_number)
    assert after[4] == "live"


def test_live_write_over_live_row_still_applies(db):
    case = _load_three_party_case()
    upsert_case(db, case, provenance=LIVE_PROVENANCE)
    before = _fetch_case_row(db, case.case_number)

    time.sleep(0.01)
    changed = dataclasses.replace(case, case_status="Closed")
    result = upsert_case(db, changed, provenance=LIVE_PROVENANCE)

    assert result.status == "updated"
    after = _fetch_case_row(db, case.case_number)
    assert after[3] == "Closed"
    assert after[4] == "live"
    assert after[7] > before[7]


def test_replay_write_over_replay_row_with_changed_content_still_applies(db):
    case = _load_three_party_case()
    upsert_case(db, case, provenance=REPLAY_PROVENANCE)
    before = _fetch_case_row(db, case.case_number)

    time.sleep(0.01)
    changed = dataclasses.replace(case, case_status="Closed")
    result = upsert_case(db, changed, provenance=REPLAY_PROVENANCE)

    assert result.status == "updated"
    after = _fetch_case_row(db, case.case_number)
    assert after[3] == "Closed"
    assert after[4] == "replay"
    assert after[7] > before[7]


def test_replay_write_for_a_new_case_number_still_inserts(db):
    case = _load_three_party_case()
    new_case = dataclasses.replace(case, case_number="26-30099-P", case_id="CID-30099")

    result = upsert_case(db, new_case, provenance=REPLAY_PROVENANCE)

    assert result.status == "inserted"
    row = db.execute(
        "SELECT provenance FROM cases WHERE case_number = %s", ("26-30099-P",)
    ).fetchone()
    assert row[0] == "replay"


def test_replay_upsert_parties_against_live_case_leaves_parties_byte_identical(db):
    case = _load_three_party_case()
    upsert_case(db, case, provenance=LIVE_PROVENANCE)
    upsert_parties(db, case, provenance=LIVE_PROVENANCE)
    before = _fetch_party_rows(db, case.case_number)

    time.sleep(0.01)
    mutated = dataclasses.replace(case.parties[0], address="999 FAKE REPLAY ST, NOWHERE TX")
    changed_case = dataclasses.replace(
        case, parties=[mutated, case.parties[1], case.parties[2]]
    )
    tally = upsert_parties(db, changed_case, provenance=REPLAY_PROVENANCE)

    after = _fetch_party_rows(db, case.case_number)
    assert after == before
    assert tally.updated == 0


def test_replay_upsert_parties_shrink_against_live_case_deletes_nothing(db):
    case = _load_three_party_case()
    upsert_case(db, case, provenance=LIVE_PROVENANCE)
    upsert_parties(db, case, provenance=LIVE_PROVENANCE)
    assert len(_fetch_party_rows(db, case.case_number)) == 3

    shrunk_case = dataclasses.replace(case, parties=case.parties[:2])
    tally = upsert_parties(db, shrunk_case, provenance=REPLAY_PROVENANCE)

    assert tally.deleted == 0
    remaining = _fetch_party_rows(db, case.case_number)
    assert len(remaining) == 3


def test_live_upsert_parties_against_live_case_still_inserts_updates_deletes(db):
    """Mirrors tests/test_upsert_idempotency.py's own shrink assertion, with
    an explicit live provenance -- no regression to real harvesting."""
    case = _load_three_party_case()
    upsert_case(db, case, provenance=LIVE_PROVENANCE)
    upsert_parties(db, case, provenance=LIVE_PROVENANCE)

    shrunk_case = dataclasses.replace(case, parties=case.parties[:2])
    tally = upsert_parties(db, shrunk_case, provenance=LIVE_PROVENANCE)

    assert tally.deleted == 1
    remaining = _fetch_party_rows(db, case.case_number)
    assert [row[0] for row in remaining] == [0, 1]


def test_provenance_for_engine_maps_httpx_and_playwright_to_live():
    assert provenance_for_engine("httpx") == LIVE_PROVENANCE
    assert provenance_for_engine("playwright") == LIVE_PROVENANCE
    assert provenance_for_engine("HTTPX") == LIVE_PROVENANCE  # case-insensitive


def test_provenance_for_engine_maps_replay_labels_to_replay():
    assert provenance_for_engine("httpx-replay") == REPLAY_PROVENANCE
    assert provenance_for_engine("replay") == REPLAY_PROVENANCE


def test_provenance_for_engine_unrecognized_label_falls_to_replay_with_one_warning(caplog):
    with caplog.at_level("WARNING", logger="src.data.upsert"):
        result = provenance_for_engine("some-unknown-engine")
    assert result == REPLAY_PROVENANCE
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    assert warnings[0].engine == "some-unknown-engine"


def test_provenance_for_engine_empty_or_none_label_falls_to_replay_with_one_warning(caplog):
    with caplog.at_level("WARNING", logger="src.data.upsert"):
        result_empty = provenance_for_engine("")
    with caplog.at_level("WARNING", logger="src.data.upsert"):
        result_none = provenance_for_engine(None)
    assert result_empty == REPLAY_PROVENANCE
    assert result_none == REPLAY_PROVENANCE
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 2


def test_live_engine_labels_matches_accepted_engines():
    assert LIVE_ENGINE_LABELS == ACCEPTED_ENGINES


# ---------------------------------------------------------------------------
# Task 3: the MCAD write guard, the two AST call-site gates, and
# worker_loop's provenance derivation
# ---------------------------------------------------------------------------


def _fetch_mcad_columns(db, case_number):
    return db.execute(
        "SELECT prop_street, prop_city, prop_state, prop_zip, "
        "mailing_street, mailing_city, mailing_state, mailing_zip "
        "FROM cases WHERE case_number = %s",
        (case_number,),
    ).fetchone()


_REAL_MCAD_COLUMNS = (
    "1 REAL ST",
    "REAL CITY",
    "TX",
    "77301",
    "1 REAL ST",
    "REAL CITY",
    "TX",
    "77301",
)

_FAKE_REPLAY_ENRICHMENT = {
    "prop_street": "999 FAKE REPLAY ST",
    "prop_city": "FAKE CITY",
    "prop_state": "TX",
    "prop_zip": "00000",
    "mailing_street": "999 FAKE REPLAY ST",
    "mailing_city": "FAKE CITY",
    "mailing_state": "TX",
    "mailing_zip": "00000",
}


def test_replay_mcad_enrichment_against_live_case_leaves_columns_byte_identical(db):
    case = _load_three_party_case()
    upsert_case(db, case, provenance=LIVE_PROVENANCE)
    with db.cursor() as cur:
        cur.execute(
            "UPDATE cases SET prop_street=%s, prop_city=%s, prop_state=%s, prop_zip=%s, "
            "mailing_street=%s, mailing_city=%s, mailing_state=%s, mailing_zip=%s "
            "WHERE case_number=%s",
            (*_REAL_MCAD_COLUMNS, case.case_number),
        )
    db.commit()
    before = _fetch_mcad_columns(db, case.case_number)
    assert before == _REAL_MCAD_COLUMNS

    _apply_mcad_enrichment(
        db, case.case_number, _FAKE_REPLAY_ENRICHMENT, provenance=REPLAY_PROVENANCE
    )
    db.commit()

    after = _fetch_mcad_columns(db, case.case_number)
    assert after == before


def test_live_mcad_enrichment_against_live_case_applies(db):
    case = _load_three_party_case()
    upsert_case(db, case, provenance=LIVE_PROVENANCE)

    enrichment = dict(
        zip(
            (
                "prop_street",
                "prop_city",
                "prop_state",
                "prop_zip",
                "mailing_street",
                "mailing_city",
                "mailing_state",
                "mailing_zip",
            ),
            _REAL_MCAD_COLUMNS,
        )
    )
    _apply_mcad_enrichment(db, case.case_number, enrichment, provenance=LIVE_PROVENANCE)
    db.commit()

    after = _fetch_mcad_columns(db, case.case_number)
    assert after == _REAL_MCAD_COLUMNS


def test_process_item_requires_provenance_keyword_only_with_no_default():
    sig = inspect.signature(_process_item)
    param = sig.parameters["provenance"]
    assert param.kind == inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty


def test_apply_mcad_enrichment_requires_provenance_keyword_only_with_no_default():
    sig = inspect.signature(_apply_mcad_enrichment)
    param = sig.parameters["provenance"]
    assert param.kind == inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty


class _NoOpBucket:
    def acquire(self, host_key: str) -> None:
        return None


def test_worker_loop_derives_provenance_once_from_engine_and_passes_to_process_item(monkeypatch):
    """worker_loop must derive provenance from its OWN `engine` argument --
    the same value main() records on job_runs.engine -- and hand it to
    _process_item, never leaving _process_item to guess or default."""

    class _Item:
        job_id = 1

    captured: list[str] = []

    def _fake_process_item(item, source, enricher, pool, bucket, *, provenance):
        captured.append(provenance)
        stop_event.set()

    monkeypatch.setattr(worker_module, "_process_item", _fake_process_item)
    monkeypatch.setattr(worker_module, "claim_next", lambda *a, **k: [_Item()])
    monkeypatch.setattr(worker_module, "maybe_finalize", lambda *a, **k: False)

    stop_event = threading.Event()
    worker_module.worker_loop(
        "worker-1",
        1,
        object(),
        object(),
        None,
        _NoOpBucket(),
        stop_event=stop_event,
        engine="httpx-replay",
    )
    assert captured == ["replay"]

    captured.clear()
    stop_event = threading.Event()
    worker_module.worker_loop(
        "worker-1",
        1,
        object(),
        object(),
        None,
        _NoOpBucket(),
        stop_event=stop_event,
        engine="httpx",
    )
    assert captured == ["live"]


# --- Static gate 1: every cases/parties write statement in src/ is guarded --


_WRITE_STATEMENT_RE = re.compile(
    r"(INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(cases|parties)\b", re.IGNORECASE
)
_GUARD_CALL_NAMES = ("provenance_write_allowed(", "case_provenance_write_allowed(")

# Nothing belongs here today. A pure INSERT with no ON CONFLICT/UPDATE/DELETE
# branch has nothing to overwrite, so it would legitimately need no guard --
# but none of the four current cases/parties write statements has that
# shape. A future exemption must be added here explicitly, never silently
# absorbed by loosening the regex or the guard-name check above.
_UNGUARDED_WRITE_ALLOWLIST: tuple[str, ...] = ()


def _iter_src_files() -> list[Path]:
    return sorted(SRC_ROOT.rglob("*.py"))


def _find_unguarded_write_offenders(source: str, label: str) -> list[str]:
    tree = ast.parse(source, filename=label)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            match = _WRITE_STATEMENT_RE.search(node.value)
            if match and not any(guard in node.value for guard in _GUARD_CALL_NAMES):
                key = f"{label}:{node.lineno}"
                if key in _UNGUARDED_WRITE_ALLOWLIST:
                    continue
                offenders.append(f"{key} ({match.group(2).lower()})")
    return offenders


def test_no_cases_or_parties_write_statement_in_src_is_unguarded():
    """The real, permanent gate: run against every module in src/."""
    offenders: list[str] = []
    for path in _iter_src_files():
        offenders.extend(
            _find_unguarded_write_offenders(path.read_text(encoding="utf-8"), str(path))
        )
    assert offenders == [], f"unguarded cases/parties write statement(s): {offenders}"


def test_unguarded_write_gate_fails_on_synthetic_input():
    """Proves the gate can fail, without permanently breaking a real module."""
    offending_source = (
        "SOME_SQL = '''\n"
        "UPDATE cases SET case_type = %(case_type)s WHERE case_number = %(case_number)s\n"
        "'''\n"
    )
    offenders = _find_unguarded_write_offenders(offending_source, "synthetic.py")
    assert len(offenders) == 1
    assert "synthetic.py:1" in offenders[0]


# --- Static gate 2: every call site of the guarded functions in src/ names
#     provenance= explicitly ---------------------------------------------


_GUARDED_CALL_NAMES = ("upsert_case", "upsert_parties", "_apply_mcad_enrichment")


def _enclosing_function_name(tree: ast.AST, node: ast.AST) -> str:
    best: ast.FunctionDef | None = None
    for candidate in ast.walk(tree):
        if isinstance(candidate, ast.FunctionDef):
            end = getattr(candidate, "end_lineno", candidate.lineno)
            if candidate.lineno <= node.lineno <= end:
                if best is None or candidate.lineno > best.lineno:
                    best = candidate
    return best.name if best is not None else "<module>"


def _find_missing_provenance_keyword_offenders(source: str, label: str) -> list[str]:
    tree = ast.parse(source, filename=label)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in _GUARDED_CALL_NAMES
        ):
            if not any(kw.arg == "provenance" for kw in node.keywords):
                enclosing = _enclosing_function_name(tree, node)
                offenders.append(f"{label}:{node.lineno} (in {enclosing})")
    return offenders


def test_every_call_site_of_guarded_functions_in_src_names_provenance():
    """The real, permanent gate: run against every module in src/."""
    offenders: list[str] = []
    for path in _iter_src_files():
        offenders.extend(
            _find_missing_provenance_keyword_offenders(path.read_text(encoding="utf-8"), str(path))
        )
    assert offenders == [], f"call site(s) missing explicit provenance= keyword: {offenders}"


def test_missing_provenance_keyword_gate_fails_on_synthetic_input():
    """Proves the gate can fail, without permanently breaking a real module."""
    offending_source = "def some_caller(conn, case):\n    upsert_case(conn, case)\n"
    offenders = _find_missing_provenance_keyword_offenders(offending_source, "synthetic.py")
    assert len(offenders) == 1
    assert "some_caller" in offenders[0]
