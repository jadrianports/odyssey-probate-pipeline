"""LIVE-02 preflight CLI -- VPN-gated where noted (D-16).

This is the committed, re-runnable tool LIVE-02's checklist is executed
through. `--mcad-concurrency` (D-19) needs no VPN -- MCAD answers without
US/VPN egress (measured, PROJECT.md Environment section) -- while
`--dry-run` and `--cross-validate` (added by plan 10-03) require US/VPN
egress to odyssey.mctx.org. Every live request this tool issues draws on
the same Redis token bucket the worker pool uses (`src/queue/worker.py`),
so preflight and harvest share one politeness budget, never a tool-local
rate limiter.

Sits alongside the existing `tools/` family (`recon_portal.py`,
`demo_seed.py`, `capture_golden_csv.py`, `seed_demo_work_items.py`) and
follows the same shape: `argparse`, check functions that accept their
dependencies as parameters (never construct them internally, so tests can
substitute fakes with zero monkeypatching), and a result-object convention
(`settled`/`reason` keys) rather than raising on an expected negative
result.

Usage:
    python -m tools.live_preflight --mcad-concurrency
    python -m tools.live_preflight --mcad-concurrency --mcad-names "SMITH,JONES"

Findings merge into `10-PREFLIGHT.md` by heading across invocations -- an
earlier flag's findings survive a later, narrower invocation untouched
(mirrors `tools/recon_portal.py`'s `write_recon_md`). That file is a
git-excluded working artifact (D-21): counts, durations, status codes and
CaseIDs at most, never a name, address, case caption, or attorney phone
number.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    # Allows `python tools/live_preflight.py ...` (a direct script
    # invocation, not `python -m`) to import the `src` package -- direct
    # script invocation puts only `tools/` on sys.path, not the repo root.
    sys.path.insert(0, str(_REPO_ROOT))

import httpx  # noqa: E402
import redis  # noqa: E402

from src.anonymize import pools  # noqa: E402
from src.common.logging import get_logger  # noqa: E402
from src.queue.consumer import extract_case_ids  # noqa: E402
from src.sources.mcad.enricher import McadEnricher, McadRequestError, McadResponseError  # noqa: E402
from src.sources.mcad.token import McadTokenAccessor, McadTokenError  # noqa: E402
from src.sources.odyssey.contract import CRM_LOAD_BEARING_FIELDS  # noqa: E402
from src.sources.odyssey.errors import (  # noqa: E402
    AuthExpiredError,
    BlockedError,
    IncompleteCaseError,
    ParserDriftError,
)
from src.sources.odyssey.httpx_source import HttpxOdysseySource  # noqa: E402
from src.sources.odyssey.pager import is_truncated  # noqa: E402
from src.sources.odyssey.parser import parse_case_detail  # noqa: E402
from src.throttle.interface import (  # noqa: E402
    MCAD_BURST,
    MCAD_RATE_PER_SEC,
    ODYSSEY_BURST,
    ODYSSEY_RATE_PER_SEC,
)
from src.throttle.redis_bucket import RedisTokenBucket  # noqa: E402

logger = get_logger(__name__)

# A git-excluded working artifact (D-21) -- never committed. Phase 12 lifts
# reviewed findings into the committed report, not this file itself.
PREFLIGHT_MD = (
    _REPO_ROOT
    / ".planning"
    / "phases"
    / "10-live-harvest-the-first-real-run"
    / "10-PREFLIGHT.md"
)

# D-19: eight generic single-token surnames drawn from the committed
# synthetic pool (src/anonymize/pools.py) -- never a real person's name
# hardcoded into a committed tool. Filtered to single-token entries only:
# the pool also carries one hyphenated and one multi-word entry reserved
# for the anonymizer's own shape-preservation tests, neither of which
# belongs in a plain --mcad-names default.
_DEFAULT_MCAD_NAMES: tuple[str, ...] = tuple(
    name for name in pools.SURNAMES if " " not in name and "-" not in name
)[:8]

# Narrow, named exception types only -- never a bare `except Exception`
# (project-wide convention, tests/test_no_silent_except.py's AST gate over
# src/; tools/ sits outside that gate's walked tree but follows the same
# discipline by convention, per 10-CONTEXT.md's Conventions to match).
_MCAD_ERRORS = (McadTokenError, McadRequestError, McadResponseError)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(msg: str) -> None:
    print(f"[preflight] {msg}", flush=True)


def build_redis_client():
    """Build the one Redis client every throttle this tool constructs shares
    -- identical to `src/queue/worker.py:662-663`'s own construction, so
    preflight and the worker pool agree on the same connection shape and
    the same underlying Redis keys.
    """
    url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    return redis.Redis.from_url(url, decode_responses=True)


def build_odyssey_throttle(redis_client) -> RedisTokenBucket:
    """The only acceptable Odyssey throttle: `RedisTokenBucket` built on the
    shipped `ODYSSEY_RATE_PER_SEC`/`ODYSSEY_BURST` constants imported from
    `src/throttle/interface.py` -- never a tool-local rate or burst number.
    Mirrors `src/bench/session_bench.py::build_live_throttle` and
    `src/queue/worker.py:664`'s own construction exactly.
    """
    return RedisTokenBucket(redis_client, ODYSSEY_RATE_PER_SEC, ODYSSEY_BURST)


def build_mcad_throttle(redis_client) -> RedisTokenBucket:
    """The only acceptable MCAD throttle: `RedisTokenBucket` built on the
    shipped `MCAD_RATE_PER_SEC`/`MCAD_BURST` constants imported from
    `src/throttle/interface.py` -- never a tool-local rate or burst number.
    Mirrors `src/queue/worker.py:665`'s own construction exactly.
    """
    return RedisTokenBucket(redis_client, MCAD_RATE_PER_SEC, MCAD_BURST)


# --------------------------------------------------------------------------
# 10-PREFLIGHT.md writer -- merges across invocations, never drops a section
# an earlier, different flag already settled (mirrors tools/recon_portal.py).
# --------------------------------------------------------------------------


def _split_sections(md_text: str) -> dict[str, str]:
    """Split a preflight markdown document into `{heading: body}` by its
    `## ` headings, in file order.
    """
    sections: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []
    for line in md_text.splitlines():
        if line.startswith("## "):
            if current is not None:
                sections[current] = "\n".join(buf).strip() + "\n"
            current = line[3:].strip()
            buf = []
        elif current is not None:
            buf.append(line)
    if current is not None:
        sections[current] = "\n".join(buf).strip() + "\n"
    return sections


def write_preflight_md(new_sections: dict[str, str]) -> None:
    """Merge `new_sections` into `PREFLIGHT_MD` by heading.

    A heading this invocation did not touch survives untouched -- D-19's
    MCAD check, D-17's cross-validation, and D-18's TTL probe all run at
    different times (D-19 before the VPN window opens, the other two
    inside it), and a later narrow invocation must never erase an earlier
    one's record (mirrors `tools/recon_portal.py::write_recon_md`).
    """
    existing: dict[str, str] = {}
    if PREFLIGHT_MD.exists():
        existing = _split_sections(PREFLIGHT_MD.read_text(encoding="utf-8"))

    body_by_heading = dict(existing)
    body_by_heading.update(new_sections)

    lines = [
        "# Phase 10: Live Harvest -- Preflight Findings",
        "",
        "LIVE-02's preflight checklist, executed and recorded (D-16). Merged across",
        "invocations by heading, so an earlier check's findings survive a later,",
        "narrower invocation untouched. Counts, durations, error/status codes and",
        "CaseIDs only -- never a name, address, case caption, or attorney phone",
        "number (D-21).",
        "",
    ]
    for heading in sorted(body_by_heading):
        lines.append(f"## {heading}")
        lines.append("")
        lines.append(body_by_heading[heading].rstrip())
        lines.append("")
    PREFLIGHT_MD.parent.mkdir(parents=True, exist_ok=True)
    PREFLIGHT_MD.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    _log(f"wrote {PREFLIGHT_MD}")


# --------------------------------------------------------------------------
# D-19 -- MCAD 8-way concurrency check
# --------------------------------------------------------------------------


def _wire_mcad(redis_client):
    """The ONE-shared-accessor MCAD wiring D-19's check must replicate,
    matching `src/queue/worker.py:667-669` exactly: one `httpx.Client()`,
    one `McadTokenAccessor`, one `McadEnricher` -- eight independent
    accessors would measure a topology production never has.

    Returns `(client, accessor, enricher, token_fetch_counter)`.
    `token_fetch_counter` is a zero-arg callable returning the count of
    actual token-endpoint requests observed so far, instrumented by
    wrapping the accessor's own `_fetch_new_token` in a counting closure
    rather than editing `src/sources/mcad/token.py`.
    """
    mcad_throttle = build_mcad_throttle(redis_client)
    mcad_client = httpx.Client()
    accessor = McadTokenAccessor(mcad_client, mcad_throttle)
    enricher = McadEnricher(mcad_client, accessor, mcad_throttle)

    fetch_count = 0
    original_fetch_new_token = accessor._fetch_new_token

    def _counting_fetch_new_token() -> str:
        nonlocal fetch_count
        fetch_count += 1
        return original_fetch_new_token()

    accessor._fetch_new_token = _counting_fetch_new_token  # type: ignore[method-assign]

    def token_fetch_counter() -> int:
        return fetch_count

    return mcad_client, accessor, enricher, token_fetch_counter


def check_mcad_concurrency(
    enricher: McadEnricher,
    names: list[str],
    *,
    threads: int = 8,
    time_fn: Callable[[], float] = time.monotonic,
    token_fetch_counter: Callable[[], int] | None = None,
) -> dict:
    """D-19's MCAD 8-way concurrency probe.

    Fires `threads` concurrent `enricher.lookup(name)` calls (one thread
    per name, drawn from the first `threads` entries of `names`) against
    the ONE shared `enricher` the caller wired up via `_wire_mcad`. Never
    constructs a client, accessor, enricher or throttle itself -- that is
    what lets a test substitute a fake `enricher` with zero monkeypatching
    of module internals.

    Returns a result dict carrying `settled`/`reason` (never raises on an
    expected per-lookup failure) plus aggregate outcome/status-code counts
    and latencies. `records` never carries a lookup result payload -- only
    `name_index` (never the name itself), `latency_s`, `outcome`, and for
    an error `error_class` plus `status_code` when the exception carries
    one -- so this result can be rendered to a markdown artifact without
    ever leaking a real property/mailing address (T-10-01).
    """
    names_to_run = list(names)[:threads]
    records: list[dict] = [{} for _ in names_to_run]

    def _one_lookup(index: int, name: str) -> None:
        start = time_fn()
        try:
            result = enricher.lookup(name)
        except _MCAD_ERRORS as exc:
            record: dict = {
                "name_index": index,
                "latency_s": round(time_fn() - start, 3),
                "outcome": "error",
                "error_class": type(exc).__name__,
            }
            status_code = getattr(exc, "status_code", None)
            if status_code is not None:
                record["status_code"] = status_code
            records[index] = record
            return
        records[index] = {
            "name_index": index,
            "latency_s": round(time_fn() - start, 3),
            "outcome": "hit" if result is not None else "miss",
        }

    workers = [
        threading.Thread(target=_one_lookup, args=(index, name))
        for index, name in enumerate(names_to_run)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    outcomes: dict[str, int] = {}
    status_codes: dict[int, int] = {}
    latencies: list[float] = []
    for record in records:
        outcomes[record["outcome"]] = outcomes.get(record["outcome"], 0) + 1
        latencies.append(record["latency_s"])
        if "status_code" in record:
            code = record["status_code"]
            status_codes[code] = status_codes.get(code, 0) + 1

    all_errored = outcomes.get("error", 0) == len(names_to_run)

    result: dict = {
        "run_at": _now_iso(),
        "threads": len(names_to_run),
        "token_fetches": token_fetch_counter() if token_fetch_counter is not None else 0,
        "outcomes": outcomes,
        "latency_min_s": min(latencies) if latencies else 0.0,
        "latency_max_s": max(latencies) if latencies else 0.0,
        "latency_median_s": round(statistics.median(latencies), 3) if latencies else 0.0,
        "status_codes": status_codes,
        "throttled": 429 in status_codes,
        "settled": not all_errored,
        "records": records,
    }
    if all_errored:
        result["reason"] = (
            f"all {len(names_to_run)} MCAD lookups raised an error; see per-thread "
            "records for error_class/status_code detail"
        )
    return result


def _render_mcad_concurrency_body(data: dict) -> str:
    """Markdown body for the `MCAD 8-Way Concurrency` heading.

    Counts, status codes and latencies only. `data["records"]` never
    carries a lookup result payload (only `name_index`/`latency_s`/
    `outcome`/`error_class`/`status_code`), so rendering it verbatim
    cannot leak a property/mailing address (T-10-01).
    """
    lines = [f"Run at: {data['run_at']}", ""]
    lines.append(f"Threads: {data['threads']}")
    lines.append(
        "Token fetches observed (token-endpoint requests, not get_token() "
        f"calls): {data['token_fetches']}"
    )
    lines.append(f"Settled: {data['settled']}")
    if not data["settled"]:
        lines.append(f"Reason: {data.get('reason', '')}")
    lines.append("")
    lines.append(f"Outcome counts: {json.dumps(data['outcomes'], sort_keys=True)}")
    lines.append(f"Status codes observed: {json.dumps(data['status_codes'], sort_keys=True)}")
    lines.append(f"Throttled (429 observed): {data['throttled']}")
    lines.append(
        "Latency (s) min / median / max: "
        f"{data['latency_min_s']} / {data['latency_median_s']} / {data['latency_max_s']}"
    )
    lines.append("")
    lines.append(
        "Per-thread records (name_index, latency_s, outcome, error_class, "
        "status_code only -- never a lookup payload):"
    )
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(data["records"], indent=2, sort_keys=True))
    lines.append("```")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# D-02/D-03 -- dry-run gate (stages 2-4) with severity classification
# --------------------------------------------------------------------------

# D-03/D-22: the exact fields the CRM CSV depends on. `case_number`/
# `filing_date` are read straight off the parsed `ValidatedCase`
# (`src/validation/completeness.py`); `name`/`role`/`address` are read off
# its first `Party` -- these are that module's own field spellings, never
# guessed. Drift in any of these produces a worthless CRM deliverable and
# aborts the dry-run; drift anywhere else (`case_type`, `case_status`,
# `gender`, `dod`, `attorney`, `attorney_phone`) is merely interesting and
# is logged to the friction log while the run proceeds (D-03's severity
# rule). Promoted into `src/sources/odyssey/contract.py` (D-22) so the live
# canary and this preflight tool share one definition; imported above.

# Same header regex as `src/data/ingest.py::_extract_case_number` /
# `src/queue/worker.py::_extract_case_number` -- this module keeps its own
# copy rather than importing a same-package private helper across an
# unrelated module boundary (matches the established per-module
# duplication rationale documented in `src/queue/worker.py`'s module
# docstring / 03-07-SUMMARY.md).
_CASE_NUMBER_RE = re.compile(r"Case No\.\s*<span[^>]*>([^<]+)</span>")


def _extract_case_number(html: str) -> str:
    """Pull the `26-NNNNN-P`-shaped case number from the CaseDetail page
    header, exactly as the real worker pipeline does before calling
    `parse_case_detail` (`src/queue/worker.py::_process_item`). Returns
    `""` if absent -- a missing case number is a data gap, not a reason to
    crash the dry-run (mirrors `src/data/ingest.py`/`src/queue/worker.py`).
    """
    match = _CASE_NUMBER_RE.search(html)
    return match.group(1).strip() if match else ""


_CASE_LEVEL_FIELDS: tuple[str, ...] = (
    "case_number",
    "case_id",
    "filing_date",
    "case_type",
    "case_status",
)
_PARTY_LEVEL_FIELDS: tuple[str, ...] = (
    "role",
    "name",
    "address",
    "gender",
    "dod",
    "attorney",
    "attorney_phone",
)


def _field_presence(case: object) -> dict[str, bool]:
    """Map every parsed field name to a bool -- never the value itself
    (T-10-10). Case-level scalar fields are read straight off `case`.

    Party-level fields are read across every parsed party, not just the
    first one (10-06 live-run finding): `gender`/`dod`/`attorney`/
    `attorney_phone` are role-specific in practice -- `dod` is populated on
    the Decedent's row, not the Applicant's, and party order in
    `case.parties` follows document order on the page (Applicant before
    Decedent in every observed fixture), so reading only `parties[0]`
    reports the Applicant's blank `dod` cell and never reaches the
    Decedent's populated one, even though `parse_case_detail` attached the
    date correctly to the Decedent `Party`. A field counts as present if
    ANY parsed party carries it -- that is the question this diagnostic
    exists to answer ("did the parser extract this field from the page at
    all"), not "did the first party in document order happen to have it".
    """
    presence: dict[str, bool] = {name: bool(getattr(case, name)) for name in _CASE_LEVEL_FIELDS}
    parties = getattr(case, "parties", None) or []
    for name in _PARTY_LEVEL_FIELDS:
        presence[name] = any(bool(getattr(party, name, None)) for party in parties)
    return presence


def check_dry_run(
    source,
    *,
    date_from: str,
    date_to: str,
    parse_fn: Callable[[str, dict], object] = parse_case_detail,
) -> dict:
    """D-02's stages 2-4 dry run, through `source`'s own public methods only
    (never a reimplementation of session/search/detail), plus D-03's
    severity classification.

    Stage 1 of D-02 (the container-side `/healthz` portal probe) is
    deliberately NOT run here -- it is a separate operator command against
    the running stack (`src/api/health.py::_check_portal_live`), recorded
    by plan 10-06. This function starts at stage 2.

    Never raises: an `AuthExpiredError`/`BlockedError` from `new_session`,
    `fetch_search` or `fetch_detail` (a `BlockedError` here is D-10's
    immediate-stop signal) and a `ParserDriftError`/`IncompleteCaseError`
    from `parse_fn` are all caught and folded into the returned result dict.
    """
    stages: list[dict] = []
    result: dict = {"run_at": _now_iso(), "stages": stages}

    def _run_stage(name: str, fn: Callable[[], object]) -> tuple[object | None, bool]:
        start = time.monotonic()
        try:
            value = fn()
        except (AuthExpiredError, BlockedError) as exc:
            stages.append(
                {
                    "name": name,
                    "ok": False,
                    "duration_s": round(time.monotonic() - start, 3),
                    "error_class": type(exc).__name__,
                }
            )
            result["settled"] = False
            result["reason"] = f"{name} raised {type(exc).__name__}"
            return None, False
        stages.append({"name": name, "ok": True, "duration_s": round(time.monotonic() - start, 3)})
        return value, True

    _, ok = _run_stage("session", source.new_session)
    if not ok:
        return result

    search_html, ok = _run_stage("search", lambda: source.fetch_search(date_from, date_to))
    if not ok:
        return result
    case_ids = extract_case_ids(search_html)
    stages[-1]["rows"] = len(case_ids)
    if not case_ids:
        result["settled"] = False
        result["rows"] = 0
        result["reason"] = "search returned zero case ids for the dry-run range"
        return result

    case_id = case_ids[0]
    detail_html, ok = _run_stage("detail", lambda: source.fetch_detail(case_id))
    if not ok:
        return result
    stages[-1]["case_id"] = case_id

    parse_start = time.monotonic()
    try:
        case_info = {"case_id": case_id, "case_number": _extract_case_number(detail_html)}
        case = parse_fn(detail_html, case_info)
    except (ParserDriftError, IncompleteCaseError) as exc:
        stages.append(
            {
                "name": "parse",
                "ok": False,
                "duration_s": round(time.monotonic() - parse_start, 3),
                "error_class": type(exc).__name__,
            }
        )
        result.update(
            {
                "settled": True,
                "severity": "abort",
                "case_id": case_id,
                "rows": len(case_ids),
            }
        )
        return result

    stages.append(
        {"name": "parse", "ok": True, "duration_s": round(time.monotonic() - parse_start, 3)}
    )

    field_presence = _field_presence(case)
    blank_load_bearing = [
        name for name in CRM_LOAD_BEARING_FIELDS if not field_presence.get(name, False)
    ]
    blank_other = sorted(
        name
        for name, present in field_presence.items()
        if not present and name not in CRM_LOAD_BEARING_FIELDS
    )

    result.update(
        {
            "settled": True,
            "case_id": case_id,
            "rows": len(case_ids),
            "field_presence": field_presence,
            "blank_load_bearing_fields": blank_load_bearing,
            "blank_other_fields": blank_other,
            "severity": "abort" if blank_load_bearing else "log-and-continue",
        }
    )
    return result


def _render_dry_run_body(data: dict) -> str:
    """Markdown body for the `D-02 Dry Run` heading.

    `field_presence` values are booleans only (T-10-10) -- never a parsed
    field value -- so rendering the result verbatim cannot leak a real
    party name, address, or date of death.
    """
    lines = [f"Run at: {data['run_at']}", ""]
    lines.append(f"Settled: {data.get('settled')}")
    if not data.get("settled"):
        lines.append(f"Reason: {data.get('reason', '')}")
    if "severity" in data:
        lines.append(f"Severity: {data['severity']}")
    if "rows" in data:
        lines.append(f"Search rows: {data['rows']}")
    if "case_id" in data:
        lines.append(f"CaseID used: {data['case_id']}")
    lines.append("")
    lines.append("Stages:")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(data["stages"], indent=2, sort_keys=True))
    lines.append("```")
    if "field_presence" in data:
        lines.append("")
        lines.append("Field presence (booleans only, never a value):")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(data["field_presence"], indent=2, sort_keys=True))
        lines.append("```")
        lines.append("")
        lines.append(
            "Blank load-bearing fields (D-03 abort trigger): "
            f"{data.get('blank_load_bearing_fields', [])}"
        )
        lines.append(
            f"Blank other fields (logged, not aborted): {data.get('blank_other_fields', [])}"
        )
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# D-17 -- 200-row-cap cross-validation
# --------------------------------------------------------------------------

# Two adjacent, non-overlapping halves of the D-08 harvest window whose
# shared edge (06/15 -> 06/16) is exactly the boundary the adjacency check
# in `check_cross_validate` probes.
DEFAULT_SUB_RANGES: tuple[tuple[str, str], ...] = (
    ("06/01/2026", "06/15/2026"),
    ("06/16/2026", "06/30/2026"),
)


def check_cross_validate(
    source,
    *,
    date_from: str,
    date_to: str,
    sub_ranges: tuple[tuple[str, str], ...] = DEFAULT_SUB_RANGES,
) -> dict:
    """D-17's 200-row-cap cross-validation: search POSTs only, `fetch_detail`
    is never called.

    Compares `source.collect_all_pages` (the SUBJECT under validation)
    against a union built independently from `is_truncated`/
    `extract_case_ids` over the full window and each of `sub_ranges` (the
    VALIDATING mechanism). `collect_all_pages`'s own output is read only
    into `chunked_ids` and is never merged into the union -- T-10-12's
    self-validation trap this check must not fall into.

    Sets, not sequences, are compared throughout -- CaseID order is
    explicitly not part of the contract. Difference lists are sorted only
    when emitted, so two runs over identical input produce byte-identical
    output.
    """
    full_html = source.fetch_search(date_from, date_to)
    full_truncated = is_truncated(full_html)
    full_rows = len(extract_case_ids(full_html))

    sub_range_records: list[dict] = []
    union_ids: set[str] = set()
    duplicated: set[str] = set()
    for sub_from, sub_to in sub_ranges:
        sub_html = source.fetch_search(sub_from, sub_to)
        sub_ids = set(extract_case_ids(sub_html))
        # Shared-edge adjacency test: an id already in the union that also
        # appears in this sub-range means two adjacent sub-ranges overlapped
        # rather than partitioned.
        duplicated |= union_ids & sub_ids
        sub_range_records.append(
            {
                "date_from": sub_from,
                "date_to": sub_to,
                "rows": len(sub_ids),
                "truncated": is_truncated(sub_html),
            }
        )
        union_ids |= sub_ids

    chunked_pages = source.collect_all_pages(date_from, date_to)
    chunked_ids: set[str] = set()
    for page_html in chunked_pages:
        chunked_ids |= set(extract_case_ids(page_html))

    missing_ids = sorted(chunked_ids - union_ids)
    extra_ids = sorted(union_ids - chunked_ids)
    duplicated_ids = sorted(duplicated)
    passed = not duplicated_ids and not missing_ids and not extra_ids

    result: dict = {
        "run_at": _now_iso(),
        "settled": True,
        "full_truncated": full_truncated,
        "full_rows": full_rows,
        "sub_ranges": sub_range_records,
        "union_count": len(union_ids),
        "chunked_count": len(chunked_ids),
        "duplicated_ids": duplicated_ids,
        "missing_ids": missing_ids,
        "extra_ids": extra_ids,
        "passed": passed,
    }
    if not full_truncated:
        result["reason"] = (
            "full-window search did not trip the 200-row truncation cap -- "
            "the window genuinely holds under 200 rows; this is data, not a failure"
        )
    return result


def _render_cross_validate_body(data: dict) -> str:
    """Markdown body for the `D-17 200-Row Cap Cross-Validation` heading.

    CaseIDs are D-20-permitted content (they carry no personal detail), so
    the difference lists are rendered verbatim.
    """
    lines = [f"Run at: {data['run_at']}", ""]
    lines.append(f"Passed: {data['passed']}")
    lines.append(f"Full-window truncated (at 200-row cap): {data['full_truncated']}")
    lines.append(f"Full-window rows: {data['full_rows']}")
    if "reason" in data:
        lines.append(f"Reason: {data['reason']}")
    lines.append("")
    lines.append(f"Union count (independent sub-range fetches): {data['union_count']}")
    lines.append(f"Chunked count (collect_all_pages, the subject): {data['chunked_count']}")
    lines.append(f"Duplicated CaseIDs (shared-edge overlap): {data['duplicated_ids']}")
    lines.append(f"Missing CaseIDs (in chunked, absent from union): {data['missing_ids']}")
    lines.append(f"Extra CaseIDs (in union, absent from chunked): {data['extra_ids']}")
    lines.append("")
    lines.append("Sub-ranges:")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(data["sub_ranges"], indent=2, sort_keys=True))
    lines.append("```")
    return "\n".join(lines) + "\n"


def _parse_sub_ranges(raw: str) -> list[tuple[str, str]]:
    """Parse `--sub-ranges`'s semicolon-separated `from,to` pairs."""
    ranges: list[tuple[str, str]] = []
    for chunk in raw.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        sub_from, sub_to = (part.strip() for part in chunk.split(",", 1))
        ranges.append((sub_from, sub_to))
    return ranges


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "LIVE-02 preflight CLI (D-16). --mcad-concurrency needs no VPN; "
            "--dry-run and --cross-validate (added by plan 10-03) require US/VPN "
            "egress to odyssey.mctx.org. Every request this tool issues draws on "
            "the same Redis token bucket the worker pool uses, so preflight and "
            "harvest share one politeness budget."
        )
    )
    parser.add_argument(
        "--mcad-concurrency",
        action="store_true",
        help="D-19: fire 8 concurrent MCAD lookups through the shared production "
        "wiring (no VPN needed)",
    )
    parser.add_argument(
        "--mcad-names",
        default=",".join(_DEFAULT_MCAD_NAMES),
        help="Comma-separated surnames for --mcad-concurrency "
        "(default: 8 synthetic surnames from src/anonymize/pools.py)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="D-02 stages 2-4: mint a session, one narrow date search, one "
        "CaseDetail fetched and parsed, classified by D-03's severity rule "
        "(requires US/VPN egress)",
    )
    parser.add_argument(
        "--dry-run-from",
        default="06/01/2026",
        help="--dry-run's narrow search range start date (default: %(default)s)",
    )
    parser.add_argument(
        "--dry-run-to",
        default="06/07/2026",
        help="--dry-run's narrow search range end date (default: %(default)s)",
    )
    parser.add_argument(
        "--cross-validate",
        action="store_true",
        help="D-17: 200-row-cap cross-validation, search requests only, "
        "never fetch_detail (requires US/VPN egress)",
    )
    parser.add_argument(
        "--window-from",
        default="06/01/2026",
        help="--cross-validate's full-window search start date (default: %(default)s)",
    )
    parser.add_argument(
        "--window-to",
        default="06/30/2026",
        help="--cross-validate's full-window search end date (default: %(default)s)",
    )
    parser.add_argument(
        "--sub-ranges",
        default="06/01/2026,06/15/2026;06/16/2026,06/30/2026",
        help="Semicolon-separated from,to pairs for --cross-validate's "
        "independent sub-range fetches (default: %(default)s)",
    )
    args = parser.parse_args(argv)

    if not any([args.mcad_concurrency, args.dry_run, args.cross_validate]):
        parser.print_help()
        return 2

    exit_code = 0
    new_sections: dict[str, str] = {}

    if args.mcad_concurrency:
        names = [name.strip() for name in args.mcad_names.split(",") if name.strip()]
        redis_client = build_redis_client()
        mcad_client, _accessor, enricher, token_fetch_counter = _wire_mcad(redis_client)
        try:
            data = check_mcad_concurrency(enricher, names, token_fetch_counter=token_fetch_counter)
        finally:
            mcad_client.close()
        new_sections["MCAD 8-Way Concurrency"] = _render_mcad_concurrency_body(data)
        _log(
            f"mcad-concurrency: settled={data['settled']} "
            f"token_fetches={data['token_fetches']} throttled={data['throttled']} "
            f"latency_median_s={data['latency_median_s']}"
        )
        if not data["settled"]:
            exit_code = 1

    if args.dry_run or args.cross_validate:
        # One shared HttpxOdysseySource instance across both flags when both
        # are given in one invocation -- one client, one session, mirroring
        # tools/recon_portal.py's own one-source-per-run rule.
        redis_client = build_redis_client()
        odyssey_throttle = build_odyssey_throttle(redis_client)
        source = HttpxOdysseySource(throttle=odyssey_throttle)

        if args.dry_run:
            data = check_dry_run(source, date_from=args.dry_run_from, date_to=args.dry_run_to)
            new_sections["D-02 Dry Run"] = _render_dry_run_body(data)
            _log(
                f"dry-run: settled={data.get('settled')} severity={data.get('severity')} "
                f"rows={data.get('rows')} case_id={data.get('case_id')}"
            )
            if not (data.get("settled") and data.get("severity") == "log-and-continue"):
                exit_code = 1

        if args.cross_validate:
            sub_ranges = _parse_sub_ranges(args.sub_ranges)
            data = check_cross_validate(
                source,
                date_from=args.window_from,
                date_to=args.window_to,
                sub_ranges=sub_ranges,
            )
            new_sections["D-17 200-Row Cap Cross-Validation"] = _render_cross_validate_body(data)
            _log(
                f"cross-validate: passed={data['passed']} full_rows={data['full_rows']} "
                f"union_count={data['union_count']} chunked_count={data['chunked_count']}"
            )
            if not data["passed"]:
                exit_code = 1

    write_preflight_md(new_sections)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
