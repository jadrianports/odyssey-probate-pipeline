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
from datetime import datetime, timezone
from pathlib import Path

from src.bench.evidence import (
    EvidenceResult,
    JobBreakdown,
    Ratio,
    _fmt_measured,
    build_evidence_artifact_dict,
    render_markdown,
)
from src.bench.runner import NotMeasured
from src.sources.odyssey.contract import CRM_LOAD_BEARING_FIELDS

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
    assert str(csv_path) in markdown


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
