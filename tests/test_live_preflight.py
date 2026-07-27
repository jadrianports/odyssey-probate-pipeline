"""Network-free unit tests for tools/live_preflight.py (LIVE-02, D-16, D-19).

No `live`, `requires_postgres` or `requires_redis` marker -- every test here
runs in CI with no network and no services. Every check function under test
takes its dependencies (enricher, throttle) as parameters, so a fake stands
in for the real MCAD accessor/enricher with zero monkeypatching of module
internals.
"""

from __future__ import annotations

import dataclasses
import json
import threading

import tools.live_preflight as live_preflight
from src.sources.mcad.enricher import McadRequestError
from src.sources.odyssey.errors import ParserDriftError
from src.sources.odyssey.pager import TRUNCATION_WARNING
from src.throttle.interface import (
    MCAD_BURST,
    MCAD_RATE_PER_SEC,
    ODYSSEY_BURST,
    ODYSSEY_RATE_PER_SEC,
)
from src.validation.completeness import Party, ValidatedCase
from tools.live_preflight import (
    _field_presence,
    _render_cross_validate_body,
    _render_dry_run_body,
    _render_mcad_concurrency_body,
    _split_sections,
    build_mcad_throttle,
    build_odyssey_throttle,
    check_cross_validate,
    check_dry_run,
    check_mcad_concurrency,
    main,
    write_preflight_md,
)


class _FakeAccessor:
    """Mimics `McadTokenAccessor`'s single-shared-token behavior: the first
    `get_token()` call increments `fetch_count` (a genuine token fetch);
    every subsequent call returns the cached token with no additional
    fetch -- proving `token_fetches` measures token-endpoint requests, not
    `get_token()` call count.
    """

    def __init__(self) -> None:
        self.fetch_count = 0
        self._lock = threading.Lock()
        self._token: str | None = None

    def get_token(self) -> str:
        with self._lock:
            if self._token is None:
                self.fetch_count += 1
                self._token = "fake-mcad-token"
            return self._token


class _FakeEnricher:
    """Configurable per-name behavior map: a name maps to a returned dict (a
    "hit"), `None` (a "miss"), or a raised exception instance (an "error").
    Calls a shared `_FakeAccessor.get_token()` per lookup, mirroring
    `src/sources/mcad/enricher.py::McadEnricher.lookup`'s own per-lookup
    token access.
    """

    def __init__(self, accessor: _FakeAccessor, behaviors: dict[str, object]) -> None:
        self._accessor = accessor
        self._behaviors = behaviors

    def lookup(self, full_name: str, case_number: str | None = None):
        self._accessor.get_token()
        behavior = self._behaviors[full_name]
        if isinstance(behavior, BaseException):
            raise behavior
        return behavior


class _FakeThrottle:
    """Records every `acquire()`'d host_key and returns immediately -- lets a
    test assert the tool asked for the `mcad` key without a real Redis.
    """

    def __init__(self) -> None:
        self.acquired_keys: list[str] = []

    def acquire(self, host_key: str) -> None:
        self.acquired_keys.append(host_key)


class _FakeRedisClient:
    """A `register_script`-only stand-in -- enough for `RedisTokenBucket.__init__`,
    never opens a real connection.
    """

    def register_script(self, script: str):
        return lambda keys, args: "0"


def _eight_names() -> list[str]:
    return [f"SURNAME{i}" for i in range(8)]


def test_main_with_no_flags_prints_help_and_returns_2(capsys):
    exit_code = main([])
    captured = capsys.readouterr()
    assert exit_code == 2
    assert "--mcad-concurrency" in captured.out


def test_mcad_concurrency_runs_eight_threads_and_reports_per_thread_records():
    names = _eight_names()
    accessor = _FakeAccessor()
    behaviors = {name: {"pid": index, "owner": "irrelevant"} for index, name in enumerate(names)}
    enricher = _FakeEnricher(accessor, behaviors)

    result = check_mcad_concurrency(enricher, names)

    assert result["settled"] is True
    assert result["threads"] == 8
    assert len(result["records"]) == 8
    for record in result["records"]:
        assert "name_index" in record
        assert "latency_s" in record
        assert "outcome" in record
        assert record["outcome"] == "hit"


def test_mcad_concurrency_single_error_does_not_propagate():
    names = _eight_names()
    accessor = _FakeAccessor()
    behaviors = {name: {"pid": index} for index, name in enumerate(names)}
    behaviors[names[3]] = McadRequestError("MCAD search request failed: boom")
    enricher = _FakeEnricher(accessor, behaviors)

    result = check_mcad_concurrency(enricher, names)

    assert result["settled"] is True
    error_records = [r for r in result["records"] if r["outcome"] == "error"]
    assert len(error_records) == 1
    assert error_records[0]["error_class"] == "McadRequestError"
    # Never a response body -- only name_index/latency_s/outcome/error_class/
    # status_code are ever present on a record.
    assert set(error_records[0].keys()) <= {
        "name_index",
        "latency_s",
        "outcome",
        "error_class",
        "status_code",
    }


def test_mcad_concurrency_all_errors_reports_unsettled():
    names = _eight_names()
    accessor = _FakeAccessor()
    behaviors = {name: McadRequestError("MCAD search request failed: boom") for name in names}
    enricher = _FakeEnricher(accessor, behaviors)

    result = check_mcad_concurrency(enricher, names)

    assert result["settled"] is False
    assert isinstance(result["reason"], str)
    assert result["reason"]


def test_mcad_concurrency_records_shared_accessor_token_fetch_count():
    names = _eight_names()
    accessor = _FakeAccessor()
    behaviors = {name: {"pid": index} for index, name in enumerate(names)}
    enricher = _FakeEnricher(accessor, behaviors)

    result = check_mcad_concurrency(
        enricher, names, token_fetch_counter=lambda: accessor.fetch_count
    )

    # All 8 lookups called get_token() once each, but the shared,
    # lock-guarded accessor only fetched a new token once (cached
    # thereafter) -- token_fetches must reflect that single fetch, not the
    # eight get_token() calls.
    assert accessor.fetch_count == 1
    assert result["token_fetches"] == accessor.fetch_count


def test_mcad_concurrency_does_not_echo_lookup_payloads():
    names = _eight_names()
    accessor = _FakeAccessor()
    behaviors = {
        name: {"pid": index, "owner": "SENTINEL-PAYLOAD-VALUE", "fullSitus": "SENTINEL-PAYLOAD-VALUE"}
        for index, name in enumerate(names)
    }
    enricher = _FakeEnricher(accessor, behaviors)

    result = check_mcad_concurrency(enricher, names)
    rendered = _render_mcad_concurrency_body(result)

    assert "SENTINEL-PAYLOAD-VALUE" not in rendered


def test_build_throttles_use_shipped_constants():
    fake_redis = _FakeRedisClient()

    odyssey_bucket = build_odyssey_throttle(fake_redis)
    mcad_bucket = build_mcad_throttle(fake_redis)

    assert odyssey_bucket._rate == ODYSSEY_RATE_PER_SEC
    assert odyssey_bucket._burst == ODYSSEY_BURST
    assert mcad_bucket._rate == MCAD_RATE_PER_SEC
    assert mcad_bucket._burst == MCAD_BURST


def test_write_preflight_md_merges_and_preserves_other_sections(tmp_path, monkeypatch):
    target = tmp_path / "10-PREFLIGHT.md"
    target.write_text(
        "# Phase 10: Live Harvest -- Preflight Findings\n\n"
        "## Heading A\n\n"
        "Original A body.\n\n"
        "## Heading B\n\n"
        "Original B body, must survive untouched.\n\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(live_preflight, "PREFLIGHT_MD", target)

    write_preflight_md({"Heading A": "Updated A body.\n"})

    written = target.read_text(encoding="utf-8")
    sections = _split_sections(written)
    assert sections["Heading A"].strip() == "Updated A body."
    assert sections["Heading B"].strip() == "Original B body, must survive untouched."


# ---------------------------------------------------------------------------
# check_dry_run / check_cross_validate -- shared fake source
# ---------------------------------------------------------------------------


def _search_page(case_ids: list[str]) -> str:
    """Real-shaped-enough search-results HTML: one `CaseID=` link per id,
    matching `src.queue.consumer._CASE_ID_LINK_RE`.
    """
    links = "".join(f"<a href='CaseDetail.aspx?CaseID={case_id}'>x</a>" for case_id in case_ids)
    return f"<html><body>{links}</body></html>"


def _truncated_page(case_ids: list[str]) -> str:
    return _search_page(case_ids) + TRUNCATION_WARNING


class _FakeSource:
    """`new_session`/`fetch_search`/`fetch_detail`/`collect_all_pages` return
    canned HTML from a per-test map; every call is recorded in `calls`, in
    order, so a test can assert stage/call ordering.

    `search_htmls`, when given, is consumed sequentially across successive
    `fetch_search` calls (the full-window call first, then one per
    sub-range, matching `check_cross_validate`'s own call order). Otherwise
    every `fetch_search` call returns the fixed `search_html`.
    """

    def __init__(
        self,
        *,
        search_html: str = "",
        search_htmls: list[str] | None = None,
        detail_html: str = "",
        pages: list[str] | None = None,
    ) -> None:
        self.calls: list[str] = []
        self._search_html = search_html
        self._search_htmls = list(search_htmls) if search_htmls is not None else None
        self._search_index = 0
        self._detail_html = detail_html
        self._pages = pages if pages is not None else []

    def new_session(self) -> None:
        self.calls.append("new_session")

    def fetch_search(self, date_from: str, date_to: str) -> str:
        self.calls.append("fetch_search")
        if self._search_htmls is not None:
            html = self._search_htmls[self._search_index]
            self._search_index += 1
            return html
        return self._search_html

    def fetch_detail(self, case_id: str) -> str:
        self.calls.append("fetch_detail")
        return self._detail_html

    def collect_all_pages(self, date_from: str, date_to: str) -> list[str]:
        self.calls.append("collect_all_pages")
        return self._pages


def _complete_case(case_id: str = "123") -> ValidatedCase:
    return ValidatedCase(
        case_number="24-12345-P1",
        case_id=case_id,
        filing_date="06/01/2026",
        case_type="Probate",
        case_status="Open",
        parties=[Party(role="Decedent", name="Jane Doe", address="123 Main St, Conroe, TX 77301")],
    )


# ---------------------------------------------------------------------------
# check_dry_run
# ---------------------------------------------------------------------------


def test_dry_run_happy_path_returns_log_and_continue():
    source = _FakeSource(search_html=_search_page(["123"]), detail_html="<html>detail</html>")

    result = check_dry_run(
        source,
        date_from="06/01/2026",
        date_to="06/07/2026",
        parse_fn=lambda html, info: _complete_case(info["case_id"]),
    )

    assert result["settled"] is True
    assert result["severity"] == "log-and-continue"
    assert [stage["name"] for stage in result["stages"]] == ["session", "search", "detail", "parse"]
    assert all(stage["ok"] for stage in result["stages"])
    assert source.calls == ["new_session", "fetch_search", "fetch_detail"]


def test_dry_run_parser_drift_aborts():
    source = _FakeSource(search_html=_search_page(["123"]), detail_html="<html>detail</html>")

    def _raiser(html: str, info: dict) -> ValidatedCase:
        raise ParserDriftError("structural anchors absent", case_id=info["case_id"])

    result = check_dry_run(source, date_from="06/01/2026", date_to="06/07/2026", parse_fn=_raiser)

    assert result["severity"] == "abort"
    assert result["stages"][-1]["error_class"] == "ParserDriftError"


def test_dry_run_blank_load_bearing_field_aborts():
    source = _FakeSource(search_html=_search_page(["123"]), detail_html="<html>detail</html>")

    def _blank_case_number(html: str, info: dict) -> ValidatedCase:
        return dataclasses.replace(_complete_case(info["case_id"]), case_number="")

    result = check_dry_run(
        source, date_from="06/01/2026", date_to="06/07/2026", parse_fn=_blank_case_number
    )

    assert result["severity"] == "abort"
    assert "case_number" in result["blank_load_bearing_fields"]


def test_dry_run_blank_non_load_bearing_field_continues():
    source = _FakeSource(search_html=_search_page(["123"]), detail_html="<html>detail</html>")

    def _blank_case_type(html: str, info: dict) -> ValidatedCase:
        return dataclasses.replace(_complete_case(info["case_id"]), case_type="")

    result = check_dry_run(
        source, date_from="06/01/2026", date_to="06/07/2026", parse_fn=_blank_case_type
    )

    assert result["severity"] == "log-and-continue"
    assert "case_type" in result["blank_other_fields"]


def test_dry_run_empty_search_returns_unsettled_and_skips_detail():
    source = _FakeSource(search_html="<html><body>no results</body></html>")
    parse_called = {"value": False}

    def _parse_fn(html: str, info: dict) -> ValidatedCase:
        parse_called["value"] = True
        return _complete_case(info["case_id"])

    result = check_dry_run(
        source, date_from="06/01/2026", date_to="06/07/2026", parse_fn=_parse_fn
    )

    assert result["settled"] is False
    assert result["reason"]
    assert "fetch_detail" not in source.calls
    assert parse_called["value"] is False


def test_dry_run_records_field_presence_without_values():
    source = _FakeSource(search_html=_search_page(["123"]), detail_html="<html>detail</html>")
    sentinel_case = ValidatedCase(
        case_number="SENTINEL-FIELD-VALUE",
        case_id="123",
        filing_date="SENTINEL-FIELD-VALUE",
        case_type="SENTINEL-FIELD-VALUE",
        case_status="SENTINEL-FIELD-VALUE",
        parties=[
            Party(
                role="SENTINEL-FIELD-VALUE",
                name="SENTINEL-FIELD-VALUE",
                address="SENTINEL-FIELD-VALUE",
                gender="SENTINEL-FIELD-VALUE",
                dod="SENTINEL-FIELD-VALUE",
                attorney="SENTINEL-FIELD-VALUE",
                attorney_phone="SENTINEL-FIELD-VALUE",
            )
        ],
    )

    result = check_dry_run(
        source,
        date_from="06/01/2026",
        date_to="06/07/2026",
        parse_fn=lambda html, info: sentinel_case,
    )
    rendered = _render_dry_run_body(result)

    assert all(isinstance(value, bool) for value in result["field_presence"].values())
    assert "SENTINEL-FIELD-VALUE" not in json.dumps(result)
    assert "SENTINEL-FIELD-VALUE" not in rendered


def test_dry_run_extracts_case_number_from_detail_html_with_the_real_default_parse_fn():
    """Regression for a live-run finding (10-06): `check_dry_run` used to hand
    `parse_fn` a hardcoded `case_number=""`, so the dry-run's own default
    `parse_fn=parse_case_detail` (the REAL production parse function, never
    overridden here) always reported `case_number` blank and always aborted
    -- even against a page that has a perfectly good "Case No." header. The
    real worker pipeline (`src/queue/worker.py::_process_item`) extracts
    `case_number` from the detail HTML via a regex over the page's own
    header before calling `parse_case_detail`; `check_dry_run` must mirror
    that exactly, or the dry-run is not validating the real live parse path
    it claims to (D-02 stage 4). Uses a real captured detail fixture
    (`tests/fixtures/happy_path/`), not synthetic HTML, and does not pass a
    `parse_fn` override -- this exercises `check_dry_run`'s actual default.
    """
    from tests.conftest import HAPPY_PATH_DIR

    detail_path = HAPPY_PATH_DIR / "detail_007673af80c1.html"
    detail_html = detail_path.read_text(encoding="utf-8")
    source = _FakeSource(search_html=_search_page(["007673af80c1"]), detail_html=detail_html)

    result = check_dry_run(source, date_from="06/01/2026", date_to="06/07/2026")

    assert result["field_presence"]["case_number"] is True
    assert "case_number" not in result["blank_load_bearing_fields"]
    assert result["severity"] == "log-and-continue"


def test_field_presence_finds_dod_on_a_non_first_party():
    """Regression for a live-run finding (10-06, CaseID 2876734): the
    Applicant and Decedent are separate `Party` rows, and only the
    Decedent's row carries a `dod` -- the portal renders it as
    `"<gender> DOD: <mm/dd/yyyy>"` in a cell shared with that party's own
    gender, never on the Applicant's row. Document order on every observed
    real page puts Applicant before Decedent, so `case.parties[0]` is
    always the Applicant. The live dry-run reported `dod: false` even
    though `parse_case_detail` correctly attached the date to the
    Decedent's `Party.dod` -- the bug was `_field_presence` reading only
    `parties[0]` instead of checking whether ANY parsed party carries the
    field. `gender` was unaffected only by coincidence (this Applicant also
    had a gender-only cell), which is exactly why the browser eyeball saw
    `gender: true, dod: false` together and first suspected the cell-split
    itself, not the presence check.
    """
    case = ValidatedCase(
        case_number="26-50286-P",
        case_id="2876734",
        filing_date="06/02/2026",
        case_type="Probate of Will-Independent",
        case_status="",
        parties=[
            Party(role="Applicant", name="Kingsley, Imogen", address="1 Main St", gender="Female", dod=None),
            Party(
                role="Decedent",
                name="Lockhart, Kieran",
                address="2 Oak Ave",
                gender="Male",
                dod="12/11/2024",
            ),
        ],
    )

    presence = _field_presence(case)

    assert presence["gender"] is True
    assert presence["dod"] is True


def test_dry_run_field_presence_finds_dod_via_real_two_party_fixture():
    """Same regression as `test_field_presence_finds_dod_on_a_non_first_party`,
    exercised end-to-end through `check_dry_run`'s real default `parse_fn`
    against a captured fixture whose Applicant and Decedent rows both carry
    a gender cell (matching the live page's shape) -- not a synthetic
    `ValidatedCase`, so this also proves `parse_case_detail` itself was
    never the defect.
    """
    from tests.conftest import HAPPY_PATH_DIR

    detail_path = HAPPY_PATH_DIR / "detail_dd594dddf732.html"
    detail_html = detail_path.read_text(encoding="utf-8")
    # The fixture filename is an anonymized content hash, not a numeric
    # CaseID -- `extract_case_ids` only recognizes `CaseID=<digits>` in the
    # search page, independent of the detail HTML's own content, exactly as
    # `test_dry_run_extracts_case_number_from_detail_html_...` establishes.
    source = _FakeSource(search_html=_search_page(["2876734"]), detail_html=detail_html)

    result = check_dry_run(source, date_from="06/01/2026", date_to="06/07/2026")

    assert result["field_presence"]["gender"] is True
    assert result["field_presence"]["dod"] is True


# ---------------------------------------------------------------------------
# check_cross_validate
# ---------------------------------------------------------------------------

_TWO_HALVES = [("06/01/2026", "06/15/2026"), ("06/16/2026", "06/30/2026")]


def test_cross_validate_clean_partition_passes():
    source = _FakeSource(
        search_htmls=[_truncated_page(["1", "2", "3"]), _search_page(["1", "2"]), _search_page(["3"])],
        pages=[_search_page(["1", "2", "3"])],
    )

    result = check_cross_validate(
        source, date_from="06/01/2026", date_to="06/30/2026", sub_ranges=_TWO_HALVES
    )

    assert result["passed"] is True
    assert result["full_truncated"] is True
    assert result["duplicated_ids"] == []
    assert result["missing_ids"] == []
    assert result["extra_ids"] == []


def test_cross_validate_detects_duplicate_at_shared_edge():
    source = _FakeSource(
        search_htmls=[_truncated_page(["1", "2", "3"]), _search_page(["1", "2"]), _search_page(["2", "3"])],
        pages=[_search_page(["1", "2", "3"])],
    )

    result = check_cross_validate(
        source, date_from="06/01/2026", date_to="06/30/2026", sub_ranges=_TWO_HALVES
    )

    assert result["duplicated_ids"] == ["2"]
    assert result["passed"] is False


def test_cross_validate_detects_gap_against_chunked_result():
    source = _FakeSource(
        search_htmls=[_truncated_page(["1", "2", "3"]), _search_page(["1"]), _search_page(["2"])],
        pages=[_search_page(["1", "2", "3"])],
    )

    result = check_cross_validate(
        source, date_from="06/01/2026", date_to="06/30/2026", sub_ranges=_TWO_HALVES
    )

    assert result["missing_ids"] == ["3"]
    assert result["passed"] is False


def test_cross_validate_tolerates_empty_sub_range():
    source = _FakeSource(
        search_htmls=[
            _truncated_page(["1", "2"]),
            _search_page(["1", "2"]),
            "<html><body>no results</body></html>",
        ],
        pages=[_search_page(["1", "2"])],
    )

    result = check_cross_validate(
        source, date_from="06/01/2026", date_to="06/30/2026", sub_ranges=_TWO_HALVES
    )

    assert result["sub_ranges"][1]["rows"] == 0
    assert result["passed"] is True


def test_cross_validate_records_untruncated_full_window():
    source = _FakeSource(
        search_htmls=[_search_page(["1", "2"]), _search_page(["1"]), _search_page(["2"])],
        pages=[_search_page(["1", "2"])],
    )

    result = check_cross_validate(
        source, date_from="06/01/2026", date_to="06/30/2026", sub_ranges=_TWO_HALVES
    )

    assert result["full_truncated"] is False
    assert result["settled"] is True
    assert result["reason"]


def test_cross_validate_is_order_independent_and_deterministic():
    source_a = _FakeSource(
        search_htmls=[_truncated_page(["1", "2", "3"]), _search_page(["1", "2"]), _search_page(["3"])],
        pages=[_search_page(["3", "2", "1"])],
    )
    source_b = _FakeSource(
        search_htmls=[_truncated_page(["1", "2", "3"]), _search_page(["2", "1"]), _search_page(["3"])],
        pages=[_search_page(["1", "3", "2"])],
    )

    result_a = check_cross_validate(
        source_a, date_from="06/01/2026", date_to="06/30/2026", sub_ranges=_TWO_HALVES
    )
    result_b = check_cross_validate(
        source_b, date_from="06/01/2026", date_to="06/30/2026", sub_ranges=_TWO_HALVES
    )

    assert result_a["duplicated_ids"] == result_b["duplicated_ids"]
    assert result_a["missing_ids"] == result_b["missing_ids"]
    assert result_a["extra_ids"] == result_b["extra_ids"]


def test_cross_validate_never_fetches_detail():
    source = _FakeSource(
        search_htmls=[_truncated_page(["1", "2"]), _search_page(["1"]), _search_page(["2"])],
        pages=[_search_page(["1", "2"])],
    )

    check_cross_validate(source, date_from="06/01/2026", date_to="06/30/2026", sub_ranges=_TWO_HALVES)

    assert "fetch_detail" not in source.calls


def test_cross_validate_does_not_use_collect_all_pages_to_build_the_union():
    source = _FakeSource(
        search_htmls=[_truncated_page(["1", "2"]), _search_page(["1"]), _search_page(["2"])],
        pages=[_search_page(["1", "2", "999"])],  # 999 only ever appears in collect_all_pages' output
    )

    result = check_cross_validate(
        source, date_from="06/01/2026", date_to="06/30/2026", sub_ranges=_TWO_HALVES
    )

    assert result["missing_ids"] == ["999"]
    assert "999" not in result["extra_ids"]
    rendered = _render_cross_validate_body(result)
    assert "999" in rendered
