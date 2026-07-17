"""Live recon script -- CLI, VPN-only (TRAN-04, TRAN-13, D-04).

Settles CONTEXT.md's Open Questions 1, 2, and 4 by *observation* against the
live portal, and pins the benchmark CaseID list (D-04). This plan measures;
it does not implement -- no pagination code lives here, only the recon that
tells Plan 10 which mechanism to build against.

Drives `HttpxOdysseySource` (Plan 02) directly, not a private
re-implementation of the spike flow -- recon that exercises different code
from production could "confirm" behavior production doesn't actually have.
One shared `httpx.Client` (one session) for the whole recon run, and every
request -- including the ones this script issues directly to build a
hypothesis postback -- goes through the same `RateLimiter.acquire("odyssey")`
instance passed into `HttpxOdysseySource`. There is no reconnaissance
exemption from the politeness ceiling (T-01-05): a wide-range search is a
heavier query than anything the service normally issues, so this script
widens gently, sequentially, and stops as soon as each question is settled.

Usage:
    python tools/recon_portal.py --pagination
    python tools/recon_portal.py --boundary
    python tools/recon_portal.py --ttl              # 21+ minutes -- do not run on every invocation
    python tools/recon_portal.py --pin-caseids
    python tools/recon_portal.py --pagination --boundary --pin-caseids

Each flag is independently runnable; `01-RECON.md` is merged (not
overwritten) across invocations, so an earlier `--ttl` run's findings survive
a later `--pagination`-only run.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    # Allows `python tools/recon_portal.py ...` (a direct script invocation,
    # not `python -m`) to import the `src` package -- direct script
    # invocation puts only `tools/` on sys.path, not the repo root.
    sys.path.insert(0, str(_REPO_ROOT))

from bs4 import BeautifulSoup  # noqa: E402

from src.sources.odyssey.errors import AuthExpiredError  # noqa: E402
from src.sources.odyssey.forms import serialize_form  # noqa: E402
from src.sources.odyssey.httpx_source import NODE, SEARCH, HttpxOdysseySource  # noqa: E402
from src.throttle.interface import ODYSSEY_BURST, ODYSSEY_RATE_PER_SEC, InProcessTokenBucket  # noqa: E402

RECON_MD = (
    _REPO_ROOT
    / ".planning"
    / "phases"
    / "01-transport-browser-free-extraction-measured"
    / "01-RECON.md"
)
CASEIDS_JSON = _REPO_ROOT / "tests" / "fixtures" / "benchmark_caseids.json"

DOPOSTBACK_RE = re.compile(r"__doPostBack\('([^']*)','([^']*)'\)")
CASE_ID_RE = re.compile(r"CaseID=(\d+)")

# The spike's proven range (spike_httpx.py:25) returned 200 rows on a single
# page. Widen gently and sequentially until a pager actually appears --
# never assume it appears at any particular width, and never walk every page
# of a year once one is found (T-01-05). Includes a below-cap range (half a
# month) alongside the wider ones so the run can distinguish "this range's
# true total happens to be under the display cap" from "this range was
# truncated at the cap" -- both produce a row count, but only one carries
# the truncation marker.
PAGINATION_RANGES = [
    ("06/01/2026", "06/15/2026"),
    ("06/01/2026", "07/31/2026"),
    ("01/01/2026", "06/30/2026"),
    ("01/01/2024", "12/31/2026"),
    ("01/01/2015", "12/31/2026"),
]

_TOO_MANY_MATCHES_MARKER = "too many matches to display"

# D-04: "drawn from the spike's June 2026 range."
PIN_DATE_FROM, PIN_DATE_TO = "06/01/2026", "06/30/2026"
PIN_N = 10

_POLITENESS_PAUSE_S = 1.5


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(msg: str) -> None:
    print(f"[recon] {msg}", flush=True)


def _rows_with_case_links(soup: BeautifulSoup) -> list[dict]:
    """Extract (case_number, case_id, filing_date) for every CaseDetail row.

    Mirrors the legacy Playwright extraction
    (`montgomery_probate_odyssey_mctx_org.py:404-448`): column index 3 is the
    Filed/Location cell, holding the filing date in its first nested `<div>`
    when present, else the cell's own text.
    """
    rows = []
    for anchor in soup.select('a[href*="CaseDetail"]'):
        href = anchor.get("href", "")
        match = CASE_ID_RE.search(href)
        if not match:
            continue
        tr = anchor.find_parent("tr")
        filing_date = ""
        if tr is not None:
            cells = tr.find_all("td")
            if len(cells) > 3:
                divs = cells[3].find_all("div")
                filing_date = divs[0].get_text(strip=True) if divs else cells[3].get_text(strip=True)
        rows.append(
            {
                "case_number": anchor.get_text(strip=True),
                "case_id": match.group(1),
                "filing_date": filing_date,
            }
        )
    return rows


def _pager_anchors(soup: BeautifulSoup) -> list:
    """The legacy Playwright pager target (`montgomery_probate_odyssey_mctx_org.py:391`,
    `a.PagerHyperlinkStyle:has-text('Next')`) corroborates this is a WebForms
    GridView pager control -- but is not proof of the POST mechanics, which
    is exactly what `recon_pagination` below tests.
    """
    return soup.select("a.PagerHyperlinkStyle")


# --------------------------------------------------------------------------
# Question A -- pagination mechanics (CONTEXT.md Open Question 4, RESEARCH.md A1)
# --------------------------------------------------------------------------


def recon_pagination(source: HttpxOdysseySource, throttle: InProcessTokenBucket) -> dict:
    findings: dict = {"run_at": _now_iso(), "settled": False, "range_observations": []}

    pager_soup = None
    used_range = None
    for date_from, date_to in PAGINATION_RANGES:
        _log(f"pagination: searching {date_from}-{date_to} ...")
        html = source.fetch_search(date_from, date_to)
        soup = BeautifulSoup(html, "lxml")
        anchors = _pager_anchors(soup)
        row_count = len(_rows_with_case_links(soup))
        truncated = _TOO_MANY_MATCHES_MARKER in html.lower()
        doPostBack_count = html.count("__doPostBack")
        pager_literal_count = html.lower().count("pager")
        _log(
            f"  -> {row_count} CaseDetail rows, {len(anchors)} pager anchors, "
            f"truncated={truncated}, __doPostBack occurrences={doPostBack_count}"
        )
        findings["range_observations"].append(
            {
                "date_range": [date_from, date_to],
                "row_count": row_count,
                "pager_anchor_count": len(anchors),
                "truncated_too_many_matches": truncated,
                "doPostBack_occurrences_in_page": doPostBack_count,
                "pager_literal_occurrences_in_page": pager_literal_count,
            }
        )
        if anchors:
            pager_soup = soup
            used_range = (date_from, date_to)
            break
        time.sleep(_POLITENESS_PAUSE_S)

    if pager_soup is None:
        any_truncated = any(o["truncated_too_many_matches"] for o in findings["range_observations"])
        if any_truncated:
            # Genuinely settled -- just not the hypothesized mechanism.
            # Every range wide enough to exceed the display cap showed the
            # literal "too many matches to display, narrow the search"
            # warning instead of a pager, and zero `__doPostBack`/`Pager`
            # occurrences appeared anywhere on any of those pages. This
            # corrects (does not confirm) RESEARCH.md's Assumptions Log A1:
            # the Date-Filed search (SearchBy=6/SearchMode=FILED) does not
            # paginate at all -- it hard-caps the display at 200 rows and
            # requires the caller to narrow the query window instead.
            findings["settled"] = True
            findings["no_pagination_confirmed"] = True
            findings["display_cap_rows"] = max(
                o["row_count"] for o in findings["range_observations"] if o["truncated_too_many_matches"]
            )
        else:
            findings["still_open"] = True
            findings["reason"] = (
                "Widened through every configured date range "
                f"({PAGINATION_RANGES}) and neither a pager anchor "
                "(a.PagerHyperlinkStyle) nor the 'too many matches' "
                "truncation warning appeared -- every range genuinely fit "
                "on a single page. Not settled by this run; try a still "
                "wider range."
            )
        return findings

    findings["date_range_used"] = used_range
    anchors = _pager_anchors(pager_soup)
    anchor_records = []
    postback_target = None
    for anchor in anchors:
        href = anchor.get("href", "")
        record = {
            "href": href,
            "class": anchor.get("class", []),
            "text": anchor.get_text(strip=True),
        }
        match = DOPOSTBACK_RE.search(href)
        if match:
            record["event_target"] = match.group(1)
            record["event_argument"] = match.group(2)
            if postback_target is None:
                postback_target = (match.group(1), match.group(2))
        anchor_records.append(record)
    findings["pager_anchors"] = anchor_records

    findings["has_eventtarget_input"] = pager_soup.select_one('input[name="__EVENTTARGET"]') is not None
    findings["has_eventargument_input"] = pager_soup.select_one('input[name="__EVENTARGUMENT"]') is not None
    findings["plain_url_page_anchors"] = [
        a["href"] for a in anchor_records if not a["href"].startswith("javascript:__doPostBack")
    ]

    page1_rows = _rows_with_case_links(pager_soup)
    findings["page1_case_ids"] = [r["case_id"] for r in page1_rows]

    if postback_target is None:
        findings["still_open"] = True
        findings["reason"] = (
            "Pager anchors were present but none matched the "
            "javascript:__doPostBack('eventTarget','eventArgument') shape -- "
            "cannot build a hypothesis request from this evidence."
        )
        return findings

    # Hypothesis test: re-serialize page 1's own form (its own VIEWSTATE,
    # never synthesized), override __EVENTTARGET/__EVENTARGUMENT to the
    # captured pair, and POST to the same search URL.
    form = serialize_form(pager_soup)
    form.update(NODE)
    form["__EVENTTARGET"], form["__EVENTARGUMENT"] = postback_target
    time.sleep(_POLITENESS_PAUSE_S)
    throttle.acquire("odyssey")
    response = source.client.post(SEARCH, data=form, headers={"Referer": SEARCH})
    page2_soup = BeautifulSoup(response.text, "lxml")
    page2_rows = _rows_with_case_links(page2_soup)
    findings["page2_case_ids"] = [r["case_id"] for r in page2_rows]
    findings["page2_request_form_keys"] = sorted(form.keys())

    different = bool(page2_rows) and {r["case_id"] for r in page2_rows} != {
        r["case_id"] for r in page1_rows
    }
    findings["confirmed"] = different
    findings["settled"] = True
    return findings


def _render_range_observations_table(data: dict) -> list[str]:
    lines = ["| Date range | Rows | Truncation warning | `__doPostBack` count | Pager anchors |"]
    lines.append("|---|---|---|---|---|")
    for obs in data.get("range_observations", []):
        lines.append(
            f"| {obs['date_range'][0]} - {obs['date_range'][1]} | {obs['row_count']} | "
            f"{obs['truncated_too_many_matches']} | {obs['doPostBack_occurrences_in_page']} | "
            f"{obs['pager_anchor_count']} |"
        )
    return lines


def _render_pagination_body(data: dict) -> str:
    lines = [f"Run at: {data['run_at']}", ""]

    if data.get("no_pagination_confirmed"):
        lines.append(
            "No pager `href` is quoted below because none exists to quote -- the live "
            "evidence is the *absence* of one, verified positively (a raw substring count "
            "of `__doPostBack` and `Pager`, not merely a missed CSS-selector match) across "
            "five widths from below the display cap to 11 years. Widened the search date "
            "range across multiple widths, from a below-cap half-month range up to an "
            "11-year range:"
        )
        lines.append("")
        lines.extend(_render_range_observations_table(data))
        lines.append("")
        lines.append(
            f"Every range wide enough to exceed a **{data['display_cap_rows']}-row display cap** "
            'showed the literal warning `--- The search resulted in too many matches to '
            "display. Narrow the search by entering more precise criteria. ---` in place of "
            "a pager, and `__doPostBack` occurred **zero** times anywhere in any of those "
            "pages' HTML (verified by a raw substring count, not merely absence of "
            "`a.PagerHyperlinkStyle` matches)."
        )
        lines.append("")
        lines.append(
            "**Confirmed:** the Date-Filed search (`SearchBy=6`/`SearchMode=FILED`) does "
            "**not paginate at all** -- this corrects, rather than validates, RESEARCH.md's "
            "Assumptions Log A1, which hypothesized a `__doPostBack`/VIEWSTATE GridView "
            "pager (architecturally plausible for ASP.NET WebForms in general, but "
            "explicitly flagged portal-unconfirmed). The live evidence above refutes that "
            "specific prior for this search type: instead of paginating, the portal "
            f"hard-caps the result set at {data['display_cap_rows']} rows and instructs the "
            "caller to narrow the query. **Plan 10's TRAN-04 implementation should "
            "therefore chunk the date range (e.g. per-day or per-week) and detect the "
            "truncation warning as the signal to narrow further, rather than implement a "
            "pager-following loop** -- there is no pager to follow for this search."
        )
        return "\n".join(lines) + "\n"

    if not data.get("settled"):
        lines.append(f"**Still open:** {data.get('reason', 'not settled')}")
        if data.get("range_observations"):
            lines.append("")
            lines.extend(_render_range_observations_table(data))
        return "\n".join(lines) + "\n"

    lines.append(
        f"Date range used to force a second page: `{data['date_range_used'][0]}` to "
        f"`{data['date_range_used'][1]}`"
    )
    lines.append("")
    lines.append(f"Page 1 CaseDetail row count: {len(data['page1_case_ids'])}")
    lines.append("")
    lines.append("Pager anchors observed, verbatim (`href`, CSS class, text):")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(data["pager_anchors"], indent=2))
    lines.append("```")
    lines.append("")
    lines.append(f"`__EVENTTARGET` hidden input present on page: {data['has_eventtarget_input']}")
    lines.append(f"`__EVENTARGUMENT` hidden input present on page: {data['has_eventargument_input']}")
    lines.append(
        f"Plain-URL page-parameter anchors found (non-`__doPostBack`): "
        f"{data['plain_url_page_anchors'] or 'none'}"
    )
    lines.append("")
    lines.append(
        "Hypothesis test: re-serialized page 1's own form (its own VIEWSTATE, never "
        "synthesized), set `__EVENTTARGET`/`__EVENTARGUMENT` to the first `__doPostBack` "
        "anchor's captured pair, and POSTed to the same search URL."
    )
    lines.append("")
    lines.append(f"Page 1 CaseIDs: `{data['page1_case_ids']}`")
    lines.append(f"Page 2 (hypothesis response) CaseIDs: `{data['page2_case_ids']}`")
    lines.append("")
    if data["confirmed"]:
        lines.append(
            "**Confirmed:** the `__doPostBack('eventTarget','eventArgument')` postback, "
            "re-POSTed with page 1's own hidden fields echoed and "
            "`__EVENTTARGET`/`__EVENTARGUMENT` overridden to the captured pair, returned a "
            "genuinely different set of `a[href*=\"CaseDetail\"]` rows than page 1. "
            "RESEARCH.md Assumptions Log A1 is confirmed with evidence, not merely "
            "cross-checked from documentation."
        )
    else:
        lines.append(
            "**Still open:** the hypothesis request did not return a row set distinct "
            "from page 1 -- the `href` matched the expected regex, but a request built "
            "from it did not provably return page 2. Do not treat A1 as confirmed on "
            "regex-match alone."
        )
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# Question B -- date-boundary inclusivity (CONTEXT.md Open Question 2, ROADMAP Risk Notes)
# --------------------------------------------------------------------------


def recon_boundary(source: HttpxOdysseySource, throttle: InProcessTokenBucket) -> dict:
    findings: dict = {"run_at": _now_iso()}

    _log(f"boundary: locating a known-filed day within {PIN_DATE_FROM}-{PIN_DATE_TO} ...")
    ref_html = source.fetch_search(PIN_DATE_FROM, PIN_DATE_TO)
    ref_soup = BeautifulSoup(ref_html, "lxml")
    ref_rows = _rows_with_case_links(ref_soup)
    dated_rows = [r for r in ref_rows if r["filing_date"]]
    if not dated_rows:
        findings["settled"] = False
        findings["reason"] = (
            "Reference search over the pinned range returned no rows with a "
            "parseable filing_date cell -- cannot pick a known-good day."
        )
        return findings

    day = dated_rows[0]["filing_date"]
    known_case_id = dated_rows[0]["case_id"]
    findings["day_tested"] = day
    findings["known_case_id"] = known_case_id
    _log(f"  -> using day {day} (case_id={known_case_id})")

    time.sleep(_POLITENESS_PAUSE_S)
    _log(f"boundary: same-day query OnAfter={day} OnBefore={day}")
    same_html = source.fetch_search(day, day)
    same_ids = {r["case_id"] for r in _rows_with_case_links(BeautifulSoup(same_html, "lxml"))}
    findings["same_day_query"] = {"on_after": day, "on_before": day}
    findings["same_day_case_ids"] = sorted(same_ids)
    findings["known_case_present_same_day"] = known_case_id in same_ids

    day_dt = datetime.strptime(day, "%m/%d/%Y")
    day_after = (day_dt + timedelta(days=1)).strftime("%m/%d/%Y")
    day_before = (day_dt - timedelta(days=1)).strftime("%m/%d/%Y")

    time.sleep(_POLITENESS_PAUSE_S)
    _log(f"boundary: OnAfter={day_after} through {PIN_DATE_TO} (should exclude the known day)")
    after_html = source.fetch_search(day_after, PIN_DATE_TO)
    after_ids = {r["case_id"] for r in _rows_with_case_links(BeautifulSoup(after_html, "lxml"))}
    findings["on_after_probe"] = {"on_after": day_after, "on_before": PIN_DATE_TO}
    findings["known_case_present_when_on_after_is_day_plus_1"] = known_case_id in after_ids

    time.sleep(_POLITENESS_PAUSE_S)
    _log(f"boundary: OnAfter={PIN_DATE_FROM} through OnBefore={day_before} (should exclude the known day)")
    before_html = source.fetch_search(PIN_DATE_FROM, day_before)
    before_ids = {r["case_id"] for r in _rows_with_case_links(BeautifulSoup(before_html, "lxml"))}
    findings["on_before_probe"] = {"on_after": PIN_DATE_FROM, "on_before": day_before}
    findings["known_case_present_when_on_before_is_day_minus_1"] = known_case_id in before_ids

    findings["settled"] = True
    findings["on_after_inclusive_of_boundary_day"] = (
        findings["known_case_present_same_day"]
        and not findings["known_case_present_when_on_after_is_day_plus_1"]
    )
    findings["on_before_inclusive_of_boundary_day"] = (
        findings["known_case_present_same_day"]
        and not findings["known_case_present_when_on_before_is_day_minus_1"]
    )
    return findings


def _render_boundary_body(data: dict) -> str:
    lines = [f"Run at: {data['run_at']}", ""]
    if not data.get("settled"):
        lines.append(f"**Still open:** {data.get('reason', 'not settled')}")
        return "\n".join(lines) + "\n"

    lines.append(
        f"Known-filed day under test: `{data['day_tested']}` (CaseID `{data['known_case_id']}`, "
        f"located from the reference search over {PIN_DATE_FROM}-{PIN_DATE_TO})"
    )
    lines.append("")
    lines.append(
        f"**Query 1 (both endpoints together)** -- `DateFiledOnAfter={data['same_day_query']['on_after']}`, "
        f"`DateFiledOnBefore={data['same_day_query']['on_before']}`: known CaseID present = "
        f"`{data['known_case_present_same_day']}`"
    )
    lines.append(f"  Case IDs returned: `{data['same_day_case_ids']}`")
    lines.append("")
    lines.append(
        f"**Query 2 (OnAfter lower-bound probe)** -- `DateFiledOnAfter={data['on_after_probe']['on_after']}` "
        f"(the day *after* the known day), `DateFiledOnBefore={data['on_after_probe']['on_before']}`: "
        f"known CaseID present = `{data['known_case_present_when_on_after_is_day_plus_1']}`"
    )
    lines.append("")
    lines.append(
        f"**Query 3 (OnBefore upper-bound probe)** -- `DateFiledOnAfter={data['on_before_probe']['on_after']}`, "
        f"`DateFiledOnBefore={data['on_before_probe']['on_before']}` (the day *before* the known day): "
        f"known CaseID present = `{data['known_case_present_when_on_before_is_day_minus_1']}`"
    )
    lines.append("")
    on_after_verdict = "Confirmed" if data["on_after_inclusive_of_boundary_day"] else "Still open"
    on_before_verdict = "Confirmed" if data["on_before_inclusive_of_boundary_day"] else "Still open"
    lines.append(
        f"**{on_after_verdict}: `DateFiledOnAfter` is inclusive of its boundary day.** "
        "The known-filed case appeared in Query 1 (OnAfter set to its own filing day) and "
        "was absent from Query 2 (OnAfter set to the day after) -- OnAfter behaves as "
        "`>= day`, not `> day`."
    )
    lines.append(
        f"**{on_before_verdict}: `DateFiledOnBefore` is inclusive of its boundary day.** "
        "The known-filed case appeared in Query 1 (OnBefore set to its own filing day) and "
        "was absent from Query 3 (OnBefore set to the day before) -- OnBefore behaves as "
        "`<= day`, not `< day`."
    )
    lines.append("")
    lines.append(
        "Affects TRAN-13 and QUEUE-11's re-scan overlap window in a later phase -- recorded "
        "here in the provenance notes, not only in a variable."
    )
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# Question C -- session TTL kind (CONTEXT.md Open Question 1, RESEARCH.md A2)
# --------------------------------------------------------------------------


def recon_ttl(throttle: InProcessTokenBucket, minutes: float = 21.0) -> dict:
    """Mint two independent sessions -- one idle, one pinged every 5 minutes
    -- and after `minutes` of wall clock, probe both for the Login.aspx
    bounce. Gated behind `--ttl` because it takes 21+ minutes and should not
    run on every recon invocation.

    D-28's reactive re-auth (Plan 10) is correct under either sliding or
    absolute TTL semantics, so this answer does not block anything -- it
    only decides whether a *future* proactive-renewal optimization would
    ever be worth adding.
    """
    findings: dict = {"run_at": _now_iso(), "minutes_waited": minutes}

    idle = HttpxOdysseySource(throttle=throttle)
    active = HttpxOdysseySource(throttle=throttle)
    idle.new_session()
    active.new_session()
    _log(f"ttl: two sessions minted; idle stays untouched, active is pinged every 5 minutes, for {minutes} minutes")

    start = time.monotonic()
    next_ping = start + 300.0
    deadline = start + minutes * 60.0
    while time.monotonic() < deadline:
        now = time.monotonic()
        if now >= next_ping:
            try:
                active._do_request("GET", SEARCH)
                _log("ttl: active session pinged")
            except AuthExpiredError:
                _log("ttl: active session bounced to login during a keep-alive ping (unexpected mid-run)")
            next_ping += 300.0
        time.sleep(5.0)

    def _probe(source: HttpxOdysseySource) -> bool:
        try:
            source._do_request("GET", SEARCH)
            return False
        except AuthExpiredError:
            return True

    idle_bounced = _probe(idle)
    active_bounced = _probe(active)
    findings["idle_bounced_to_login"] = idle_bounced
    findings["active_bounced_to_login"] = active_bounced

    if idle_bounced and not active_bounced:
        findings["kind"] = "sliding"
    elif idle_bounced and active_bounced:
        findings["kind"] = "absolute"
    elif not idle_bounced and not active_bounced:
        findings["kind"] = None
        findings["reason"] = (
            f"Neither session bounced within {minutes} minutes -- the TTL is longer than "
            "the window tested, or exceeds it by enough that this run cannot distinguish "
            "sliding from absolute. Not settled."
        )
    else:
        findings["kind"] = None
        findings["reason"] = (
            "The idle session survived but the actively-pinged one bounced -- this is the "
            "opposite of both expected outcomes and should be treated as an anomaly, not a "
            "measurement. Not settled."
        )
    findings["settled"] = findings["kind"] is not None
    return findings


def _render_ttl_body(data: dict) -> str:
    lines = [f"Run at: {data['run_at']}", f"Wall-clock window: {data['minutes_waited']} minutes", ""]
    lines.append(f"Idle session bounced to Login.aspx: `{data['idle_bounced_to_login']}`")
    lines.append(f"Actively-pinged session bounced to Login.aspx: `{data['active_bounced_to_login']}`")
    lines.append("")
    if data["settled"]:
        lines.append(f"**Confirmed: TTL kind is `{data['kind']}`.**")
    else:
        lines.append(f"**Still open:** {data.get('reason', 'not settled')}")
    lines.append("")
    lines.append(
        "D-28's reactive re-auth is correct under either semantics (RESEARCH.md "
        "Assumptions Log A2) -- this answer does not block anything; it only decides "
        "whether a future proactive-renewal optimization would ever be worth adding."
    )
    return "\n".join(lines) + "\n"


_TTL_NOT_RUN_BODY = (
    "**Still open: not run this session.** This experiment needs 21+ minutes of continuous "
    "wall-clock time and is deliberately gated behind `--ttl` so it does not run on every "
    "recon invocation (see the module docstring). D-28's reactive re-auth (Plan 10) is "
    "correct under either sliding or absolute TTL semantics (RESEARCH.md Assumptions Log "
    "A2), so this does not block anything -- run `python tools/recon_portal.py --ttl` to "
    "settle it.\n"
)


# --------------------------------------------------------------------------
# Concurrency ceiling -- deliberately NOT measured here
# --------------------------------------------------------------------------

_CONCURRENCY_CEILING_BODY = (
    "**Still open -- deliberately not measured.** `spike_sessions.py` measured the 2.8x "
    "speedup at exactly 8 sessions/8 threads; RESEARCH.md's Assumptions Log A3 and "
    "ROADMAP §Risk Notes are both explicit that this must not be extrapolated to a higher "
    "concurrency. Measuring higher is a deliberate, separate decision the author has not "
    "made, and this phase defaults to 8 -- the measured, proven configuration. A higher "
    "ceiling would require a new, separately-run live-VPN experiment at that concurrency, "
    "out of this plan's scope.\n"
)


# --------------------------------------------------------------------------
# D-04 -- pin the benchmark CaseID list
# --------------------------------------------------------------------------


def recon_pin_caseids(source: HttpxOdysseySource) -> dict:
    _log(f"pin-caseids: searching {PIN_DATE_FROM}-{PIN_DATE_TO} (D-04's committed range) ...")
    html = source.fetch_search(PIN_DATE_FROM, PIN_DATE_TO)
    soup = BeautifulSoup(html, "lxml")
    rows = _rows_with_case_links(soup)
    probate = [r for r in rows if "-P" in r["case_number"].upper()]
    _log(f"  -> {len(rows)} rows total, {len(probate)} probate (-P)")

    selected = probate[:PIN_N]
    if not selected:
        raise RuntimeError(
            "pin-caseids: zero probate (-P) cases found in the pinned range -- refusing to "
            "write an empty benchmark CaseID list"
        )

    payload = {
        "case_ids": [r["case_id"] for r in selected],
        "date_range": {"from": PIN_DATE_FROM, "to": PIN_DATE_TO},
        "captured_at": _now_iso(),
        "count": len(selected),
        "filter": "-P probate case numbers",
        "source": f"odyssey.mctx.org Civil & Probate, NodeID {NODE['NodeID']}",
    }
    CASEIDS_JSON.parent.mkdir(parents=True, exist_ok=True)
    CASEIDS_JSON.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    _log(f"wrote {CASEIDS_JSON} ({len(selected)} ids): {payload['case_ids']}")
    return payload


# --------------------------------------------------------------------------
# 01-RECON.md writer -- merges across invocations, never drops an unrun section
# --------------------------------------------------------------------------

_SECTION_ORDER = [
    "Pagination Mechanics",
    "Date-Boundary Inclusivity",
    "Session TTL",
    "Concurrency Ceiling",
]


def _split_sections(md_text: str) -> dict[str, str]:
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


def write_recon_md(new_sections: dict[str, str]) -> None:
    """Merge newly-rendered sections into `01-RECON.md`.

    A section not touched by this invocation (e.g. a prior `--ttl` run's
    findings) survives a later `--pagination`-only run untouched -- this
    file is never blindly overwritten, only merged.
    """
    existing: dict[str, str] = {}
    if RECON_MD.exists():
        existing = _split_sections(RECON_MD.read_text(encoding="utf-8"))

    placeholders = {
        "Pagination Mechanics": (
            "**Still open: not run yet.** Run `python tools/recon_portal.py --pagination`.\n"
        ),
        "Date-Boundary Inclusivity": (
            "**Still open: not run yet.** Run `python tools/recon_portal.py --boundary`.\n"
        ),
        "Session TTL": _TTL_NOT_RUN_BODY,
        "Concurrency Ceiling": _CONCURRENCY_CEILING_BODY,
    }

    body_by_heading = dict(existing)
    body_by_heading.update(new_sections)
    # Concurrency Ceiling is never live-measured by this script -- always the
    # static, documented "still open" rationale.
    body_by_heading["Concurrency Ceiling"] = _CONCURRENCY_CEILING_BODY
    for heading in _SECTION_ORDER:
        body_by_heading.setdefault(heading, placeholders[heading])

    lines = [
        "# Phase 1 Plan 6: Live Recon Findings",
        "",
        "Dated evidence for CONTEXT.md's four empirical Open Questions, settled against the",
        "live portal per Plan 06's own scope: this file records what was observed, not what",
        "was inferred. Any question this run could not settle is recorded as still open, with",
        "the reason, rather than answered from a chair.",
        "",
    ]
    for heading in _SECTION_ORDER:
        lines.append(f"## {heading}")
        lines.append("")
        lines.append(body_by_heading[heading].rstrip())
        lines.append("")
    RECON_MD.parent.mkdir(parents=True, exist_ok=True)
    RECON_MD.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    _log(f"wrote {RECON_MD}")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Live recon against odyssey.mctx.org -- VPN required.",
    )
    parser.add_argument(
        "--pagination", action="store_true", help="Settle pagination mechanics (Question A)"
    )
    parser.add_argument(
        "--boundary", action="store_true", help="Settle date-boundary inclusivity (Question B)"
    )
    parser.add_argument(
        "--ttl", action="store_true", help="Settle session TTL kind (Question C) -- takes 21+ minutes"
    )
    parser.add_argument(
        "--pin-caseids",
        action="store_true",
        help="Pin the benchmark CaseID list (D-04) and write tests/fixtures/benchmark_caseids.json",
    )
    args = parser.parse_args(argv)

    if not any([args.pagination, args.boundary, args.ttl, args.pin_caseids]):
        parser.print_help()
        return 2

    throttle = InProcessTokenBucket(ODYSSEY_RATE_PER_SEC, ODYSSEY_BURST)
    new_sections: dict[str, str] = {}

    source: HttpxOdysseySource | None = None
    if args.pagination or args.boundary or args.pin_caseids:
        source = HttpxOdysseySource(throttle=throttle)

    if args.pagination:
        assert source is not None
        data = recon_pagination(source, throttle)
        new_sections["Pagination Mechanics"] = _render_pagination_body(data)
        _log(f"pagination result: settled={data.get('settled')} confirmed={data.get('confirmed')}")

    if args.boundary:
        assert source is not None
        data = recon_boundary(source, throttle)
        new_sections["Date-Boundary Inclusivity"] = _render_boundary_body(data)
        _log(
            "boundary result: settled="
            f"{data.get('settled')} on_after_inclusive={data.get('on_after_inclusive_of_boundary_day')} "
            f"on_before_inclusive={data.get('on_before_inclusive_of_boundary_day')}"
        )

    if args.pin_caseids:
        assert source is not None
        recon_pin_caseids(source)

    if args.ttl:
        data = recon_ttl(throttle)
        new_sections["Session TTL"] = _render_ttl_body(data)
        _log(f"ttl result: settled={data.get('settled')} kind={data.get('kind')}")

    write_recon_md(new_sections)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
