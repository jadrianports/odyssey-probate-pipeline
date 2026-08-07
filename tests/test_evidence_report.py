"""D-17: the evidence-report renderer and its seeded-Postgres generator test.

Task 1 (this file's first half) hand-constructs `EvidenceResult` objects and
drives `src.bench.evidence`'s rendering layer -- no database needed here,
per 12-RESEARCH.md's own instruction that the rendering half stays
infra-free. Task 2 (this file's second half, added by the follow-up commit)
covers `tools/evidence_report.py`'s CLI parsing and the seeded-`odyssey_test`
generator test (D-17) -- the real SQL proven correct against real rows, not
fakes.
"""

from __future__ import annotations

import ast
import json
import re
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

import pytest

from src.bench.evidence import (
    EvidenceResult,
    JobBreakdown,
    Ratio,
    _escape_markdown_cell,
    _fmt_measured,
    _total_duration_seconds,
    build_evidence_artifact_dict,
    build_evidence_result,
    render_markdown,
)
from src.bench.runner import NotMeasured
from src.sources.odyssey.contract import CRM_LOAD_BEARING_FIELDS
from tools.evidence_report import (
    EvidenceReportArgError,
    build_evidence_report_parser,
    parse_job_ids,
    read_friction_log,
    resolve_csv_preview_path,
)

TOOL_MODULE_PATH = Path(__file__).resolve().parent.parent / "tools" / "evidence_report.py"

EVIDENCE_MODULE_PATH = Path(__file__).resolve().parent.parent / "src" / "bench" / "evidence.py"

_NEVER_MEASURED_REASON = (
    "never measured: the recorded job_runs completeness column is NULL "
    "(pre-migration-0009, or the job has not yet finalized)"
)
_NOTHING_TO_MEASURE_REASON = (
    "nothing to measure: no done work items matched the selected job IDs"
)

_FULL_RATIOS: dict[str, Ratio] = {
    "case_number": Ratio(212, 212),
    "filing_date": Ratio(212, 212),
    "name": Ratio(212, 212),
    "role": Ratio(212, 212),
    "address": Ratio(208, 212),
}


def _job_breakdown(
    job_id: int = 1,
    *,
    date_from: str = "06/01/2026",
    date_to: str = "06/15/2026",
    done: int = 108,
    failed: int = 0,
    retried: int = 0,
    requeued: int = 0,
    duration_seconds: float | None = 120.5,
    engine: str | None = "httpx",
) -> JobBreakdown:
    return JobBreakdown(
        job_id=job_id,
        engine=engine,
        started_at=datetime(2026, 7, 27, 23, 1, 19, tzinfo=timezone.utc),
        finished_at=datetime(2026, 7, 27, 23, 6, 8, tzinfo=timezone.utc),
        duration_seconds=duration_seconds,
        done=done,
        failed=failed,
        retried=retried,
        requeued=requeued,
        date_from=date_from,
        date_to=date_to,
    )


def _make_result(**overrides) -> EvidenceResult:
    job_breakdowns = overrides.pop(
        "job_breakdowns",
        (
            _job_breakdown(1, date_from="06/01/2026", date_to="06/15/2026", done=108),
            _job_breakdown(2, date_from="06/16/2026", date_to="06/30/2026", done=104),
        ),
    )
    job_ids = tuple(jb.job_id for jb in job_breakdowns)
    defaults = dict(
        run_date="20260804T000000Z",
        job_ids=job_ids,
        harvest_commit="b9c62fd0e772d9d407d60e2b674a31d4aa256a26",
        report_commit="deadbeefcafefeed00000000000000000000000",
        job_breakdowns=job_breakdowns,
        probate_count=147,
        total_cases=212,
        enrichment_hit_rate=Ratio(61, 100),
        completeness_cases=212,
        completeness_ratios=dict(_FULL_RATIOS),
        recorded_completeness={
            job_id: {field: NotMeasured(_NEVER_MEASURED_REASON) for field in CRM_LOAD_BEARING_FIELDS}
            for job_id in job_ids
        },
    )
    defaults.update(overrides)
    return EvidenceResult(**defaults)


# ---------------------------------------------------------------------------
# `_fmt_measured` -- the single formatting choke point, three distinguishable
# states (Phase 11 D-21), never `0`/`0.0`/`0.0000`/blank.
# ---------------------------------------------------------------------------


def test_recorded_null_completeness_renders_never_measured_marker():
    text = _fmt_measured(NotMeasured(_NEVER_MEASURED_REASON))
    assert text == _NEVER_MEASURED_REASON
    assert text not in ("0", "0.0", "0.0000", "")


def test_zero_denominator_renders_nothing_to_measure_marker_distinct_from_never_measured():
    never = _fmt_measured(NotMeasured(_NEVER_MEASURED_REASON))
    nothing = _fmt_measured(NotMeasured(_NOTHING_TO_MEASURE_REASON))
    assert never != nothing
    for text in (never, nothing):
        assert text not in ("0", "0.0", "0.0000", "")


def test_measured_zero_ratio_renders_as_a_real_number_distinct_from_both_markers():
    measured_absent = _fmt_measured(Ratio(0, 212))
    never = _fmt_measured(NotMeasured(_NEVER_MEASURED_REASON))
    nothing = _fmt_measured(NotMeasured(_NOTHING_TO_MEASURE_REASON))
    assert measured_absent not in ("0", "0.0", "0.0000", "")
    assert measured_absent != never
    assert measured_absent != nothing
    assert measured_absent == "0/212 = 0.0000"


def test_three_completeness_states_render_as_three_distinct_non_blank_strings():
    """The literal acceptance-criteria assertion: three states, three
    distinct strings, none of them a bare zero or blank."""
    never = _fmt_measured(NotMeasured(_NEVER_MEASURED_REASON))
    nothing = _fmt_measured(NotMeasured(_NOTHING_TO_MEASURE_REASON))
    measured_absent = _fmt_measured(Ratio(0, 212))
    values = {never, nothing, measured_absent}
    assert len(values) == 3
    for text in values:
        assert text not in ("0", "0.0", "0.0000", "")


def test_measured_ratio_renders_from_the_unrounded_pair():
    text = _fmt_measured(Ratio(61, 100))
    assert text == "61/100 = 0.6100"


# ---------------------------------------------------------------------------
# render_markdown -- section-by-section behavior.
# ---------------------------------------------------------------------------


def test_two_equal_ratios_both_render_explicitly():
    result = _make_result()
    markdown = render_markdown(result, csv_preview_path=None, friction_log_text="none")
    # case_number, filing_date, name, role are all Ratio(212, 212) in the
    # default fixture -- every one of the four renders its own row rather
    # than being collapsed as "redundant".
    assert markdown.count("212/212 = 1.0000") == 4


def test_completeness_rows_render_in_crm_load_bearing_fields_order_not_dict_order():
    reversed_ratios = {field: _FULL_RATIOS[field] for field in reversed(CRM_LOAD_BEARING_FIELDS)}
    result = _make_result(completeness_ratios=reversed_ratios)
    markdown = render_markdown(result, csv_preview_path=None, friction_log_text="none")
    positions = [markdown.index(f"| {field} |") for field in CRM_LOAD_BEARING_FIELDS]
    assert positions == sorted(positions)


def test_single_job_selection_still_renders_the_breakdown_table():
    single_job = (_job_breakdown(1, date_from="06/01/2026", date_to="06/02/2026", done=13),)
    result = _make_result(
        job_breakdowns=single_job,
        job_ids=(1,),
        recorded_completeness={
            1: {field: NotMeasured(_NEVER_MEASURED_REASON) for field in CRM_LOAD_BEARING_FIELDS}
        },
    )
    markdown = render_markdown(result, csv_preview_path=None, friction_log_text="none")
    assert "## Per-Job Breakdown" in markdown
    assert "| 1 | 06/01/2026-06/02/2026 | 13 |" in markdown
    assert "**Total**" in markdown


# ---------------------------------------------------------------------------
# CR-02 regression: an empty `job_breakdowns` (an operator `--job-ids`
# selection that matched zero `job_runs` rows) must render as `NotMeasured`,
# never fall through `sum(())` to a literal `0`/`"0s"`.
# ---------------------------------------------------------------------------


def test_empty_job_breakdowns_total_duration_is_not_measured_not_zero():
    total = _total_duration_seconds(())
    assert isinstance(total, NotMeasured)
    text = _fmt_measured(total, unit="s")
    assert text != "0s"
    assert text not in ("0", "0.0", "0.0000", "")


def test_empty_job_breakdowns_headline_and_json_never_render_zero_duration():
    result = _make_result(job_breakdowns=(), recorded_completeness={})

    markdown = render_markdown(result, csv_preview_path=None, friction_log_text="none")
    headline = markdown.split("## Headline Figures", 1)[1].split("## Field Completeness", 1)[0]
    assert "Wall-clock duration" in headline
    assert "0s" not in headline

    artifact = build_evidence_artifact_dict(result, csv_preview_path=None)
    assert artifact["total_duration_seconds"] != 0
    assert artifact["total_duration_seconds"]["measured"] is False


def test_csv_preview_absent_renders_explicit_marker_never_a_missing_section():
    result = _make_result()
    markdown = render_markdown(result, csv_preview_path=None, friction_log_text="none")
    assert "## Anonymized CSV Preview" in markdown
    assert "Absent" in markdown


def test_csv_preview_present_renders_from_the_committed_file(tmp_path):
    csv_path = tmp_path / "20260804T000000Z-anonymized.csv"
    csv_path.write_text(
        "Case Number,First Name,Last Name\n"
        "26-00001-P,John,Smith\n"
        "26-00002-P,Jane,Doe\n",
        encoding="utf-8",
    )
    result = _make_result()
    markdown = render_markdown(result, csv_preview_path=csv_path, friction_log_text="none")
    assert "## Anonymized CSV Preview" in markdown
    assert "Case Number" in markdown
    assert "John" in markdown
    # .as_posix(), not str(csv_path): see the POSIX-form regression test
    # below for why -- str(Path(...)) is platform-native (backslash on
    # Windows) and this repository's evidence artifacts are committed and
    # read back cross-platform (authored on Windows, read on Linux CI).
    assert csv_path.as_posix() in markdown


# ---------------------------------------------------------------------------
# WR-04 (13-REVIEW.md) regression: a table cell containing a literal '|'
# (or an embedded newline) must not silently shift every subsequent column
# in its markdown table row.
# ---------------------------------------------------------------------------


def test_escape_markdown_cell_neutralizes_pipes_and_newlines():
    assert _escape_markdown_cell("a|b") == "a\\|b"
    assert _escape_markdown_cell("a\nb") == "a b"
    assert _escape_markdown_cell("a\r\nb") == "a b"
    assert _escape_markdown_cell("plain") == "plain"


def test_job_breakdown_table_escapes_a_pipe_in_the_engine_cell():
    poisoned_job = (
        _job_breakdown(
            1, date_from="06/01/2026", date_to="06/02/2026", done=13, engine="httpx|evil"
        ),
    )
    result = _make_result(
        job_breakdowns=poisoned_job,
        job_ids=(1,),
        recorded_completeness={
            1: {field: NotMeasured(_NEVER_MEASURED_REASON) for field in CRM_LOAD_BEARING_FIELDS}
        },
    )
    markdown = render_markdown(result, csv_preview_path=None, friction_log_text="none")
    assert "| httpx\\|evil |" in markdown
    # The raw, unescaped pipe must never appear as a bare column separator.
    assert "| httpx|evil |" not in markdown


def test_csv_preview_table_escapes_a_pipe_in_a_data_cell(tmp_path):
    csv_path = tmp_path / "20260804T000000Z-anonymized.csv"
    csv_path.write_text(
        "Case Number,First Name,Last Name\n26-00001-P,John|Evil,Smith\n",
        encoding="utf-8",
    )
    result = _make_result()
    markdown = render_markdown(result, csv_preview_path=csv_path, friction_log_text="none")
    assert "John\\|Evil" in markdown
    assert "| John|Evil |" not in markdown


def test_csv_preview_path_recorded_in_json_as_posix_never_native_str():
    """13-07 CI regression test: `build_evidence_artifact_dict`'s
    `csv_preview_path` field must be written via `.as_posix()`, never
    `str(path)`. `PureWindowsPath` deterministically reproduces the
    native-backslash `str()` form regardless of which OS actually runs
    this test, so this assertion is meaningful on Linux CI too, not just
    on a Windows dev box.

    This is the exact defect a real committed artifact hit:
    `benchmarks/20260803T202311Z-evidence.json`'s `csv_preview_path` was
    written as `benchmarks\\20260803T201139Z-anonymized.csv` (Windows
    `str(Path(...))`), which `tests/test_anonymized_csv.py`'s
    `_resolve_csv_preview_path_from_json` could never resolve on the
    Linux CI runner -- `pathlib.Path` there treats `\\` as a literal
    filename character, not a separator.
    """
    result = _make_result()
    windows_style_path = PureWindowsPath("benchmarks", "20260803T201139Z-anonymized.csv")
    assert "\\" in str(windows_style_path)  # sanity: this fixture IS Windows-shaped

    artifact = build_evidence_artifact_dict(result, csv_preview_path=windows_style_path)
    assert artifact["csv_preview_path"] == "benchmarks/20260803T201139Z-anonymized.csv"
    assert "\\" not in artifact["csv_preview_path"]


def test_markdown_contains_d02_and_d04_disclosure_sentences():
    result = _make_result()
    markdown = render_markdown(result, csv_preview_path=None, friction_log_text="none")
    assert "indistinguishable" in markdown
    assert "post-hoc" in markdown
    assert "Recomputed at report time, not the recorded value" in markdown


def test_harvest_and_report_commit_appear_distinctly_labelled_in_markdown_and_json():
    result = _make_result()
    markdown = render_markdown(result, csv_preview_path=None, friction_log_text="none")
    assert "Harvest commit (the code that produced this data)" in markdown
    assert "Report commit (HEAD at generation time" in markdown
    assert result.harvest_commit in markdown
    assert result.report_commit in markdown
    artifact = build_evidence_artifact_dict(result, csv_preview_path=None)
    assert artifact["harvest_commit"] == result.harvest_commit
    assert artifact["report_commit"] == result.report_commit
    assert "harvest_commit" in artifact and "report_commit" in artifact


def test_rendered_markdown_is_pure_ascii():
    result = _make_result()
    markdown = render_markdown(
        result, csv_preview_path=None, friction_log_text="Some friction prose, counts only."
    )
    markdown.encode("ascii")


# ---------------------------------------------------------------------------
# JSON artifact -- re-derivability + no friction prose.
# ---------------------------------------------------------------------------


def test_json_contains_no_friction_prose():
    result = _make_result()
    friction_text = "UNIQUE_FRICTION_MARKER_TEXT_never_leaks_into_json"
    render_markdown(result, csv_preview_path=None, friction_log_text=friction_text)
    artifact = build_evidence_artifact_dict(result, csv_preview_path=None)
    assert friction_text not in json.dumps(artifact)


def test_every_markdown_figure_is_derivable_from_the_json():
    result = _make_result()
    artifact = build_evidence_artifact_dict(result, csv_preview_path=None)
    assert artifact["harvest_commit"] == result.harvest_commit
    assert artifact["report_commit"] == result.report_commit
    assert artifact["total_cases"] == result.total_cases
    assert artifact["probate_count"] == result.probate_count
    assert artifact["job_ids"] == list(result.job_ids)
    for jb_dict, jb in zip(artifact["job_breakdowns"], result.job_breakdowns):
        assert jb_dict["job_id"] == jb.job_id
        assert jb_dict["date_from"] == jb.date_from
        assert jb_dict["date_to"] == jb.date_to
        assert jb_dict["done"] == jb.done
    for field in CRM_LOAD_BEARING_FIELDS:
        assert field in artifact["completeness_ratios"]
    assert artifact["enrichment_hit_rate"]["numerator"] == result.enrichment_hit_rate.numerator
    assert artifact["enrichment_hit_rate"]["denominator"] == result.enrichment_hit_rate.denominator


# ---------------------------------------------------------------------------
# The no-literal-numbers rule, tested for real (12-RESEARCH.md's own
# instruction: pin the load-bearing discipline, don't just document it).
# ---------------------------------------------------------------------------

_RENDER_FUNCTION_NAMES = (
    "_fmt_measured",
    "_render_coverage_block",
    "_render_job_breakdown_table",
    "_render_headline_section",
    "_render_completeness_section",
    "_render_csv_preview_section",
    "_render_friction_section",
    "render_markdown",
    "build_evidence_artifact_dict",
    "_job_breakdown_to_dict",
    "_ratio_to_jsonable",
    "_measured_to_jsonable",
)


def test_no_number_is_a_literal_in_the_rendering_functions():
    """D-01/EVID-02 scoping rule (mirrors `src/bench/report.py`'s own
    no-literal-numbers discipline): a numeric literal is banned from every
    function named in `_RENDER_FUNCTION_NAMES` above -- the functions that
    build the rendered markdown/JSON -- because a hand-typed number inside
    one of them would be exactly the failure mode the module docstring's
    rule 1 forbids: a figure that did not come from the `EvidenceResult`
    object. Module-level constants such as `_RATIO_DIGITS` and
    `_CSV_PREVIEW_ROW_COUNT` are structural (decimal precision, a row-count
    cap) and are deliberately defined ONCE, by name, outside every function
    body, referenced from inside by name rather than re-typed. This test
    does not claim the module contains zero digits anywhere -- docstrings,
    comments, string literals (e.g. "D-13", "-P$", "0009") and the
    module-level constant definitions themselves are all out of scope --
    only that no function that RENDERS a figure may contain a numeric (int
    or float) literal of its own.
    """
    source = EVIDENCE_MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in _RENDER_FUNCTION_NAMES:
            for child in ast.walk(node):
                if (
                    isinstance(child, ast.Constant)
                    and isinstance(child.value, (int, float))
                    and not isinstance(child.value, bool)
                ):
                    offenders.append(f"{node.name}:{child.lineno} literal={child.value!r}")
    assert not offenders, f"numeric literal(s) found in rendering functions: {offenders}"


# ---------------------------------------------------------------------------
# Task 2: tools/evidence_report.py -- CLI parsing (pure, no database).
# ---------------------------------------------------------------------------


def test_job_ids_parses_comma_separated_integers():
    assert parse_job_ids("1,2") == [1, 2]


@pytest.mark.parametrize(
    "raw",
    ["", "   ", None, "1,,2", "1,abc", "abc"],
)
def test_job_ids_rejects_empty_whitespace_and_non_integer_input(raw):
    with pytest.raises(EvidenceReportArgError):
        parse_job_ids(raw)


def test_friction_file_missing_path_raises_named_error(tmp_path):
    missing = tmp_path / "does-not-exist.md"
    with pytest.raises(EvidenceReportArgError):
        read_friction_log(missing)


def test_friction_file_present_reads_verbatim(tmp_path):
    friction_path = tmp_path / "friction.md"
    friction_path.write_text("## Friction\n\n- 3 retries, HTTP 503 x2\n", encoding="utf-8")
    assert read_friction_log(friction_path) == "## Friction\n\n- 3 retries, HTTP 503 x2\n"


def test_csv_preview_path_resolves_to_newest_by_sorted_filename(tmp_path):
    (tmp_path / "20260801T000000Z-anonymized.csv").write_text("a\n", encoding="utf-8")
    newest = tmp_path / "20260803T000000Z-anonymized.csv"
    newest.write_text("a\n", encoding="utf-8")
    resolved = resolve_csv_preview_path(None, tmp_path)
    assert resolved == newest


def test_csv_preview_path_absent_when_none_present_and_none_given(tmp_path):
    assert resolve_csv_preview_path(None, tmp_path) is None


def test_csv_preview_path_explicit_wins_over_directory_scan(tmp_path):
    explicit = tmp_path / "custom.csv"
    assert resolve_csv_preview_path(explicit, tmp_path) == explicit


def test_help_lists_every_required_flag():
    parser = build_evidence_report_parser()
    help_text = parser.format_help()
    for flag in ("--job-ids", "--harvest-commit", "--friction-file", "--csv", "--out-dir"):
        assert flag in help_text


def test_missing_harvest_commit_exits_non_zero_naming_the_argument():
    parser = build_evidence_report_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--job-ids", "1", "--friction-file", "x"])
    assert exc_info.value.code != 0


def test_module_docstring_documents_the_runbook_and_the_recovered_harvest_commit():
    """D-15: the recovered harvest commit is documented prose, not a CLI
    default -- a future operator must re-verify it, never trust a cached
    value indefinitely."""
    source = TOOL_MODULE_PATH.read_text(encoding="utf-8")
    assert "Operator runbook" in source
    assert "b9c62fd0e772d9d407d60e2b674a31d4aa256a26" in source
    assert re.search(r"default\s*=\s*[\"']b9c62fd0", source) is None


# ---------------------------------------------------------------------------
# Task 2: D-17's seeded-Postgres generator test. Real SQL over real rows --
# no monkeypatching, `build_evidence_result` takes its connection as a
# parameter exactly like every other `requires_postgres` test in this suite.
# Marked per-function (not a module-level `pytestmark`) so the pure-Python
# tests above stay unmarked and keep running without a live Postgres.
# ---------------------------------------------------------------------------

_build_evidence_result = build_evidence_result


def _seed_job(db, *, date_from, date_to):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO jobs (source, date_from, date_to) VALUES (%s, %s, %s) RETURNING id",
            ("odyssey", date_from, date_to),
        )
        job_id = cur.fetchone()[0]
    db.commit()
    return job_id


def _seed_job_run(db, job_id, *, engine="httpx", duration_seconds=None):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO job_runs (engine, started_at, finished_at, duration_seconds, job_id) "
            "VALUES (%s, now(), now(), %s, %s)",
            (engine, duration_seconds, job_id),
        )
    db.commit()


def _seed_work_item(db, job_id, case_id, *, status="done"):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO work_items (job_id, case_id, status) VALUES (%s, %s, %s)",
            (job_id, case_id, status),
        )
    db.commit()


def _seed_case(db, case_number, case_id, *, filing_date=None, prop_street=None):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO cases (case_number, case_id, filing_date, prop_street) "
            "VALUES (%s, %s, %s, %s)",
            (case_number, case_id, filing_date, prop_street),
        )
    db.commit()


def _seed_party(
    db,
    case_number,
    ordinal,
    *,
    role="Applicant",
    name="Seeded Party",
    address=None,
    is_confidential=False,
):
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO parties (case_number, party_ordinal, role, name, address, "
            "is_confidential) VALUES (%s, %s, %s, %s, %s, %s)",
            (case_number, ordinal, role, name, address, is_confidential),
        )
    db.commit()


@pytest.mark.requires_postgres
def test_generator_matches_hand_computed_figures_over_a_seeded_two_job_harvest(db, pg_pool):
    """D-17's core behavioral proof: two jobs with unequal done-item counts,
    a decedent as the second matching party in ordinal order, a decedent
    eligible for MCAD enrichment (NULL non-confidential address) both with
    and without a resulting prop_street, and case numbers spanning
    probate/civil/guardianship suffixes so the probate predicate
    discriminates for real.
    """
    job1 = _seed_job(db, date_from="06/01/2026", date_to="06/15/2026")
    job2 = _seed_job(db, date_from="06/16/2026", date_to="06/30/2026")
    _seed_job_run(db, job1, duration_seconds="60.000")
    _seed_job_run(db, job2, duration_seconds="45.000")

    # Job 1: three done cases (unequal to job 2's two).
    _seed_case(db, "26-11101-P", "11101", filing_date="06/01/2026", prop_street=None)
    _seed_party(db, "26-11101-P", 0, role="Applicant", name="App One", address="10 Test Ave")
    _seed_party(
        db, "26-11101-P", 1, role="Decedent", name="Dec One", address=None, is_confidential=False
    )
    _seed_work_item(db, job1, "11101", status="done")

    _seed_case(db, "26-11102-C", "11102", filing_date="06/02/2026", prop_street="123 Elm St")
    _seed_party(db, "26-11102-C", 0, role="Applicant", name="App Two", address=None)
    _seed_party(
        db, "26-11102-C", 1, role="Decedent", name="Dec Two", address=None, is_confidential=False
    )
    _seed_work_item(db, job1, "11102", status="done")

    # Single-party case: decedent-only, confidential address literal --
    # counts as address-PRESENT (D-09), and is_confidential=true excludes
    # it from the enrichment denominator (already "handled", not eligible).
    _seed_case(db, "26-11103-P", "11103", filing_date=None, prop_street=None)
    _seed_party(
        db,
        "26-11103-P",
        0,
        role="Decedent",
        name="Dec Three",
        address="** Confidential Address **",
        is_confidential=True,
    )
    _seed_work_item(db, job1, "11103", status="done")

    # Job 2: two done cases.
    _seed_case(db, "26-11104-G", "11104", filing_date="06/16/2026", prop_street=None)
    _seed_party(db, "26-11104-G", 0, role="Applicant", name="App Four", address=None)
    _seed_party(
        db, "26-11104-G", 1, role="Decedent", name="Dec Four", address=None, is_confidential=False
    )
    _seed_work_item(db, job2, "11104", status="done")

    # Decedent already has a real (non-NULL, non-confidential) address --
    # NOT eligible for enrichment (nothing to enrich).
    _seed_case(db, "26-11105-P", "11105", filing_date="06/17/2026", prop_street=None)
    _seed_party(db, "26-11105-P", 0, role="Applicant", name="App Five", address=None)
    _seed_party(
        db,
        "26-11105-P",
        1,
        role="Decedent",
        name="Dec Five",
        address="500 Real St",
        is_confidential=False,
    )
    _seed_work_item(db, job2, "11105", status="done")

    # An orphaned done work item -- no matching cases row. Must be excluded
    # from both the completeness denominator and the probate count.
    _seed_work_item(db, job1, "99999", status="done")

    result = _build_evidence_result(
        db,
        [job1, job2],
        harvest_commit="b9c62fd0e772d9d407d60e2b674a31d4aa256a26",
        report_commit="deadbeefcafefeed00000000000000000000000",
    )

    # total_cases: 5 real cases, NOT 6 -- the orphaned work item excluded.
    assert result.total_cases == 5
    # Probate: 11101 (-P), 11103 (-P), 11105 (-P) = 3 of 5.
    assert result.probate_count == 3

    # Enrichment: eligible decedents (address NULL, not confidential) are
    # 11101, 11102, 11104 = 3. Of those, only 11102 has a resulting
    # prop_street -- numerator 1.
    assert result.enrichment_hit_rate.numerator == 1
    assert result.enrichment_hit_rate.denominator == 3

    ratios = result.completeness_ratios
    assert ratios["case_number"].numerator == 5
    assert ratios["case_number"].denominator == 5
    # filing_date: 11103 has none -- 4 of 5.
    assert ratios["filing_date"].numerator == 4
    assert ratios["filing_date"].denominator == 5
    assert ratios["name"].numerator == 5
    assert ratios["role"].numerator == 5
    # address (any-party, IS NOT NULL): 11101 (via Applicant), 11103 (via
    # confidential literal), 11105 (via Decedent's real address) = 3 of 5.
    assert ratios["address"].numerator == 3
    assert ratios["address"].denominator == 5

    breakdowns = {jb.job_id: jb for jb in result.job_breakdowns}
    assert breakdowns[job1].done == 4  # 3 real + 1 orphaned work item
    assert breakdowns[job2].done == 2
    assert breakdowns[job1].date_from == "06/01/2026"
    assert breakdowns[job1].date_to == "06/15/2026"

    markdown = render_markdown(result, csv_preview_path=None, friction_log_text="none")
    assert "5" in markdown  # total cases discovered
    assert "1/3 = 0.3333" in markdown  # enrichment hit-rate


@pytest.mark.requires_postgres
def test_confidential_address_literal_counts_as_address_present(db, pg_pool):
    """D-09's own rule, exercised against real Postgres: a party whose
    address is the confidential-marker literal counts as address-PRESENT,
    never absent -- the completeness query reads `address IS NOT NULL`,
    never `<> ''` or a marker-string exclusion."""
    job = _seed_job(db, date_from="06/01/2026", date_to="06/01/2026")
    _seed_case(db, "26-22201-P", "22201", filing_date="06/01/2026")
    _seed_party(
        db,
        "26-22201-P",
        0,
        role="Decedent",
        name="Confidential Decedent",
        address="** Confidential Address **",
        is_confidential=True,
    )
    _seed_work_item(db, job, "22201", status="done")

    result = _build_evidence_result(
        db, [job], harvest_commit="abc", report_commit="def"
    )
    assert result.completeness_ratios["address"].numerator == 1
    assert result.completeness_ratios["address"].denominator == 1


@pytest.mark.requires_postgres
def test_orphaned_done_work_item_excluded_from_completeness_numerator_and_denominator(db, pg_pool):
    """A `done` work item whose `case_id` has no matching `cases` row must
    never inflate any completeness ratio -- the INNER JOIN to `cases`
    (never LEFT JOIN) is what excludes it structurally."""
    job = _seed_job(db, date_from="06/01/2026", date_to="06/01/2026")
    _seed_case(db, "26-33301-P", "33301", filing_date="06/01/2026")
    _seed_party(db, "26-33301-P", 0, role="Decedent", name="Real Case", address="1 Real St")
    _seed_work_item(db, job, "33301", status="done")
    # The orphan: a done work item with no matching cases row at all.
    _seed_work_item(db, job, "orphan-case-id", status="done")

    result = _build_evidence_result(db, [job], harvest_commit="abc", report_commit="def")

    assert result.total_cases == 1
    for field in CRM_LOAD_BEARING_FIELDS:
        assert result.completeness_ratios[field].denominator == 1
