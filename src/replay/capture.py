"""`capture --refresh` (D-13) and D-23's **layer 1** anonymize-before-write guarantee.

**The guarantee is structural, not remembered.** `capture_response(request, response)`
is the *only* function in this module that touches the filesystem, and it takes a
`(request, response)` pair -- never a bare HTML string and a path. Internally it does
`anonymize_html(response.text)` before opening any file handle, and the value that
actually reaches `Path.write_text` is always that call's return value, never
`response.text` itself. There is no bare "write this html string to this path"
helper, no boolean flag anywhere in this module that would bypass anonymization, no
debug branch that dumps the unscrubbed body, and no intermediate temp file holding raw
HTML anywhere in this module. `response.text` is read at most twice inside
`capture_response` -- once (transiently, inside `_extract_viewstate`) to locate the
served `__VIEWSTATE` value for the sidecar, using the same "locate via bs4, never
write via bs4" discipline `anonymizer.py` itself uses -- and once as the direct
argument to `anonymize_html`. It is never bound to an outliving name, never logged,
and never cached.

D-23 chose "make it impossible" over "remember to do it" deliberately: this is a
mistake with no undo (unscrubbed PII in public git history is unrecoverable).
`tests/test_capture.py` proves the guarantee mechanically with an `ast`-based check
that traces every filesystem-write call's data argument back to `anonymize_html` (or,
for the metadata sidecar, `json.dumps`) -- and that check is itself proven, in the same
test file, to detect an injected raw-write violation.

**Fixture filenames are derived from `semantic_key`** (`src/replay/keys.py`), hashed to
a short stable digest with a human-readable prefix (`session_`, `nodeselect_`,
`search_`, `detail_`) so the tree stays browsable, and so the fixture-replay transport
(Plan 08) can derive the same filename from the same key by construction, not
convention.

**`capture --refresh` is manual and VPN-only (D-13).** `odyssey.mctx.org` is
source-IP filtered; only the author's own VPN-connected machine can reach it
(datacenter egress, including CI, is filtered). CI therefore stays offline and
deterministic against the committed, dated fixture snapshot this CLI produces --
green CI while the portal has drifted is an accepted, documented limitation
(`tests/fixtures/README.md`), caught on the next live run by the parse-failure rate
(API-10), not by CI.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

from src.anonymize.anonymizer import anonymize_html
from src.bench.caseids import load_benchmark_caseids
from src.replay.keys import SemanticKey, semantic_key
from src.sources.odyssey.config import OdysseyConfig
from src.sources.odyssey.forms import serialize_form
from src.sources.odyssey.httpx_source import BASE, NODE, SEARCH
from src.throttle.interface import (
    ODYSSEY_BURST,
    ODYSSEY_RATE_PER_SEC,
    InProcessTokenBucket,
    RateLimiter,
)

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "happy_path"


def _digest_for(key: SemanticKey) -> str:
    """Short, stable-across-processes digest of a semantic key.

    `hashlib.sha256` on a fixed string, not Python's builtin `hash` function --
    the builtin is salted per-process by default (`PYTHONHASHSEED`) and would make
    the derived filename different on every run, breaking `capture --refresh`'s
    "re-recording an unchanged case produces a byte-identical fixture" guarantee
    (D-21) before the anonymizer even gets a chance to be deterministic.
    """
    return hashlib.sha256(repr(key).encode("utf-8")).hexdigest()[:12]


def _prefix_for(key: SemanticKey) -> str:
    """Human-readable filename prefix so the fixture tree stays browsable."""
    method, url, field_pairs = key
    fields = dict(field_pairs)
    if url.endswith("CaseDetail.aspx"):
        return "detail_"
    if method == "POST" and "SearchBy" in fields:
        return "search_"
    if method == "POST" and "NodeID" in fields:
        return "nodeselect_"
    return "session_"


def _extract_viewstate(html: str) -> str:
    """Locate the `__VIEWSTATE` value the portal served, for the capture sidecar.

    Uses bs4 purely to *locate* the value -- the same "locate via bs4, never write
    via bs4" discipline `anonymizer.py` uses -- and returns a plain string to the
    caller. `__VIEWSTATE` is opaque ASP.NET session state, not PII (D-20 scrubs
    person-identifying values; this is neither a name, address, phone, nor date).
    This function never touches the filesystem and never returns anything the
    caller writes verbatim to a fixture's `.html` file -- only to the metadata
    sidecar, and only after `anonymize_html` has already produced the `.html`
    file's own content independently.
    """
    soup = BeautifulSoup(html, "lxml")
    field = soup.select_one('input[name="__VIEWSTATE"]')
    if field is None:
        return ""
    return field.get("value", "") or ""


def capture_response(
    request: httpx.Request,
    response: httpx.Response,
    *,
    out_dir: Path | None = None,
) -> Path:
    """Anonymize `response.text` and write it -- the only filesystem-writing
    function in this module (D-23 layer 1). See module docstring.

    Writes two files: `<stem>.html` (the anonymized fixture, byte-identical across
    repeat captures of an unchanged case per D-21) and `<stem>.json` (a metadata
    sidecar recording the semantic key, the served `__VIEWSTATE`, the capture
    timestamp, and the request URL -- `served_viewstate` is what makes Plan 08's
    VIEWSTATE-echo assertion possible, since the key itself deliberately excludes
    it). Returns the `.html` path.
    """
    target_dir = out_dir or FIXTURES_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    key = semantic_key(request)
    stem = f"{_prefix_for(key)}{_digest_for(key)}"
    html_path = target_dir / f"{stem}.html"
    sidecar_path = target_dir / f"{stem}.json"

    served_viewstate = _extract_viewstate(response.text)
    scrubbed = anonymize_html(response.text)
    html_path.write_text(scrubbed, encoding="utf-8")

    sidecar = {
        "semantic_key": {"method": key[0], "url": key[1], "fields": dict(key[2])},
        "served_viewstate": served_viewstate,
        "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "request_url": str(request.url),
    }
    sidecar_path.write_text(json.dumps(sidecar, indent=2, sort_keys=True), encoding="utf-8")

    return html_path


def _send(
    client: httpx.Client, throttle: RateLimiter, method: str, url: str, **kwargs: object
) -> httpx.Response:
    throttle.acquire("odyssey")
    return client.request(method, url, **kwargs)  # type: ignore[arg-type]


def run_capture(
    *,
    date_from: str = "06/01/2026",
    date_to: str = "06/30/2026",
    wide_date_from: str = "01/01/2015",
    wide_date_to: str = "12/31/2026",
    case_ids: list[str] | None = None,
    out_dir: Path | None = None,
    client: httpx.Client | None = None,
    throttle: RateLimiter | None = None,
) -> list[Path]:
    """Run the live capture flow: session, node-select, a within-cap search, a
    wide-range search that hits the portal's 200-row truncation cap, and one
    detail fetch per pinned CaseID. Every request is throttled through
    `RateLimiter.acquire("odyssey")` (T-01-05); one `httpx.Client` for the whole
    run, sequential, matching PROJECT.md's politeness constraint.

    **No multi-page/pager fixture.** `.planning/phases/.../01-RECON.md` measured
    that the Date-Filed search does not paginate at all -- it hard-caps at 200 rows
    and returns a literal truncation warning instead of a pager. The wide-range
    search captured here is the boundary-evidence fixture that replaces the
    originally-planned "multi-page search + page 2" pair; see this plan's SUMMARY
    for the full reasoning.
    """
    config = OdysseyConfig()
    owns_client = client is None
    active_client = client or httpx.Client(
        follow_redirects=True,
        headers={"User-Agent": config.user_agent},
        timeout=config.timeout_s,
        mounts=config.mounts,
    )
    active_throttle = throttle or InProcessTokenBucket(ODYSSEY_RATE_PER_SEC, ODYSSEY_BURST)
    resolved_case_ids = case_ids if case_ids is not None else load_benchmark_caseids()

    captured: list[Path] = []
    try:
        # 1. session establishment
        r1 = _send(active_client, active_throttle, "GET", SEARCH)
        captured.append(capture_response(r1.request, r1, out_dir=out_dir))

        # 2. node select -- the "click Civil & Probate" step
        r2 = _send(
            active_client,
            active_throttle,
            "POST",
            SEARCH,
            data=NODE,
            headers={"Referer": f"{BASE}/County/default.aspx"},
        )
        captured.append(capture_response(r2.request, r2, out_dir=out_dir))
        soup = BeautifulSoup(r2.text, "lxml")

        # 3. within-cap Date-Filed search (the happy-path result set)
        form = serialize_form(soup)
        form.update(NODE)
        form.update(
            {
                "SearchBy": "6",
                "SearchType": "CASE",
                "SearchMode": "FILED",
                "DateFiledOnAfter": date_from,
                "DateFiledOnBefore": date_to,
                "CaseStatusType": "0",
                "StatusType": "true",
                "AllStatusTypes": "true",
                "SearchSubmit": "Search",
            }
        )
        r3 = _send(
            active_client, active_throttle, "POST", SEARCH, data=form, headers={"Referer": SEARCH}
        )
        captured.append(capture_response(r3.request, r3, out_dir=out_dir))

        # 4. wide-range search hitting the 200-row truncation cap -- see docstring
        wide_form = dict(form)
        wide_form.update({"DateFiledOnAfter": wide_date_from, "DateFiledOnBefore": wide_date_to})
        r4 = _send(
            active_client,
            active_throttle,
            "POST",
            SEARCH,
            data=wide_form,
            headers={"Referer": SEARCH},
        )
        captured.append(capture_response(r4.request, r4, out_dir=out_dir))

        # 5. one detail fetch per pinned CaseID
        for case_id in resolved_case_ids:
            url = f"{BASE}/County/CaseDetail.aspx?CaseID={case_id}"
            rd = _send(active_client, active_throttle, "GET", url)
            captured.append(capture_response(rd.request, rd, out_dir=out_dir))
    finally:
        if owns_client:
            active_client.close()
    return captured


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m src.replay.capture",
        description=(
            "Manual, VPN-only fixture capture against the live Odyssey portal (D-13). "
            "Run this when the transport changes, or periodically -- CI stays offline "
            "and deterministic against the committed snapshot. Only the author has "
            "portal access (odyssey.mctx.org is source-IP filtered; datacenter egress, "
            "including CI, is filtered), so no CI job could run this without a proxy "
            "credential -- real infrastructure for a portfolio piece. Accepted "
            "limitation: CI can be green while the portal has drifted; the "
            "parse-failure rate (API-10) catches it on the next live run, not CI."
        ),
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Connect to the live portal (requires the VPN client to be connected) "
        "and (re)capture the fixture set.",
    )
    parser.add_argument("--date-from", default="06/01/2026")
    parser.add_argument("--date-to", default="06/30/2026")
    parser.add_argument("--wide-date-from", default="01/01/2015")
    parser.add_argument("--wide-date-to", default="12/31/2026")
    parser.add_argument(
        "--case-ids",
        nargs="*",
        default=None,
        help="Override the pinned benchmark CaseID list "
        "(tests/fixtures/benchmark_caseids.json).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if not args.refresh:
        print("Nothing to do: pass --refresh to run the live capture.", file=sys.stderr)
        return 2
    captured = run_capture(
        date_from=args.date_from,
        date_to=args.date_to,
        wide_date_from=args.wide_date_from,
        wide_date_to=args.wide_date_to,
        case_ids=args.case_ids,
    )
    print(f"Captured {len(captured)} fixture(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
