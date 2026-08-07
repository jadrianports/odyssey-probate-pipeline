"""CI PII pattern scan (FIX-03) -- D-23's second, defense-in-depth layer.

**This is defense in depth, not the primary control.** CI runs *after* `git commit`, so
by the time this scan sees a fixture it is already sitting in local history, and one
`git push` publishes it. The scan protects `main`, not history. The primary guarantee is
D-23 layer 1: the capture path (a later plan) anonymizes in-memory before the first file
write, so no code path exists that can put an unscrubbed file on disk in the first
place. Pre-commit hooks were rejected as a third layer -- they are not tracked in git,
do not survive a fresh clone, and `--no-verify` skips them.

**Positive allowlist by construction, not a blocklist.** The name and street-address
checks below ask "is every component of this value a known *synthetic* pool entry?"
rather than "does this match a list of known real values?" -- a blocklist would need
real names/addresses to compare against, i.e. exactly the PII file this whole design
exists to avoid ever creating. The phone check is a structural range split instead (the
555-01xx reserved fictional range vs. everything else), for the same reason: it needs no
list of real numbers, only a fixed, published, un-real range.

Per RESEARCH.md's Pitfall 3, every pattern here is validated against BOTH a
known-real-shaped corpus (must fail) and the anonymizer's own synthetic output (must
pass) -- see tests/test_pii_scan.py. A scan tuned only against real data risks
false-positive CI failures on the anonymizer's own pool that eventually get suppressed,
quietly defeating the point.

**Five scanned surfaces, one shared predicate.** `_scan_names`/`_scan_case_caption`/
`_scan_search_result_style`/`_scan_addresses` anchor on HTML markup -- a `<th>` id, a
caption regex, a search-results table, a role-header sibling row. `_scan_csv` (D-09)
anchors on a CSV header COLUMN instead, parsed from the text's own first line, because
a committed CRM CSV carries no `<th>` at all for the HTML-anchored checks to key off
of. Same positive-allowlist question either way (`_name_is_synthetic`/
`_address_is_synthetic`): is every component of this value a known synthetic pool
entry? Only the structural anchor differs.
"""

from __future__ import annotations

import csv
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from bs4 import BeautifulSoup

from src.anonymize import pools
from src.export.csv_writer import HEADERS

# Kept as this module's own separate literal rather than importing the promoted
# public `CONFIDENTIAL_MARKER` from `src.anonymize.anonymizer` -- this scanner is
# the second, independent layer of the two-layer PII defence (anonymizer.py is
# layer 1, the row/HTML substitution; this module is layer 2, the post-write
# scan). Coupling the scanner's copy to the anonymizer's would let a single edit
# silently move both layers at once, which is exactly the failure mode having two
# independent layers exists to prevent (mirrors the comment already recorded next
# to `CONFIDENTIAL_MARKER` in anonymizer.py).
_CONFIDENTIAL_MARKER = "** Confidential Address **"

# Matches a 10-digit (area-code) or 7-digit (local) phone shape -- the legacy attorney-
# phone regex (montgomery_probate_odyssey_mctx_org.py:650) only covers the 10-digit
# form; the 7-digit form is added here specifically so the reserved-range exclusion
# below has something concrete to exclude (pools.PHONES entries are 7-digit).
_PHONE_CANDIDATE_RE = re.compile(r"\b(?:\d{3}[-.]?)?\d{3}[-.]?\d{4}\b")

# Same DOD/DOB label + MM/DD/YYYY value shape as the legacy regex
# (montgomery_probate_odyssey_mctx_org.py:638, :748).
#
# Widened (2026-08-07, retroactive Phase 10/12 security audit): the abbreviated
# `DOD:`/`DOB:` labels are the *portal HTML* shape. This repo's own CRM export
# writes the spelled-out form instead -- `src/export/csv_writer.py` fills the
# `Notes` column with `"Date of Death: MM/DD/YYYY"` -- so every date of death in
# the committed anonymized CSV (EVID-03) sat outside this gate entirely: an
# unsynthetic date injected into that column produced zero findings while the
# identical value labelled `DOD:` was caught. A date of death is PII the phase's
# own threat register names explicitly (T-10-27/T-10-32: "no name, address,
# caption, phone or date of death appears"), and this module is layer 2 of a
# two-layer defence, so a surface layer 1 substitutes but layer 2 cannot see is
# "defense in depth in name only" -- the exact failure this module's docstring
# warns against. IGNORECASE so a lowercased prose variant cannot reopen the gap.
_DATE_LABEL_RE = re.compile(
    r"(?:DOD|DOB|Date\s+of\s+Death|Date\s+of\s+Birth):\s*(\d{2}/\d{2}/\d{4})",
    re.IGNORECASE,
)

_AKA_SPLIT_RE = re.compile(r"\s+[Aa]lso\s+[Kk]nown\s+[Aa]s\b")

# Attorney-cell text nodes that are pure boilerplate, never a name -- mirrors
# anonymizer.py::_queue_attorney's own `_ATTORNEY_LABEL_ONLY` exactly, so this
# scanner's "what counts as a name node" heuristic matches the redaction it is
# independently re-checking.
_ATTORNEY_LABEL_ONLY = frozenset({"Retained", "Attorney", "Attorneys"})

# The case-caption heading ("Estate of: <decedent name>") -- a name-bearing surface
# OUTSIDE the th.ssTableHeader[id^='PIr1'] role-header rows _scan_names below walks.
# Measured (Plan 07's live capture): present, and unscrubbed before anonymizer.py's
# matching fix, on every real captured probate detail page. Scanned here too (not
# just fixed in anonymizer.py) so this surface has the same two independent D-23
# layers as every other PII field -- a scanner that only re-checked what the
# anonymizer already claims to cover would be defense in depth in name only.
_ESTATE_CAPTION_RE = re.compile(r"Estate of:\s*([^<\n]+)")

# Non-phone contexts where a 7/10-digit phone-CANDIDATE match is structural, not PII
# (D-20 explicitly keeps CaseIDs and case numbers -- neither carries personal detail).
# Measured against real captured detail pages (Plan 07's live capture): every
# non-reserved-range phone-shaped match that survives anonymization in HTML falls into
# one of the first two categories -- a `CaseID=NNNNNNN` cross-reference in a
# related-case href, or the portal's own `YYYY-NNNNNNN` cause-number format -- never an
# actual undetected attorney phone number.
#
# Widening `scan_path` to JSON/Markdown (this plan) surfaced two more structural shapes
# that only exist in this repo's own committed test-fixture metadata, never in scraped
# portal HTML: the sidecar/manifest JSON files' `"case_id"`/`"CaseID"` key-value pairs
# (tests/fixtures/benchmark_caseids.json, tests/fixtures/happy_path/detail_*.json,
# tests/fixtures/scenarios/manifest.json) and prose that names a CaseID without the
# HTML href's `=` separator (tests/fixtures/scenarios/manifest.json's own commentary).
# Confirmed by running the widened scan_path against the full committed fixture tree
# before this addition existed: every one of the resulting findings was one of these
# two new shapes, none was a real phone number.
_CASE_ID_QUERY_RE = re.compile(r"CaseID=$")
_CASE_ID_JSON_KEY_RE = re.compile(r'"(?:case_id|CaseID)":\s*"$')
_CASE_ID_PROSE_RE = re.compile(r"CaseID\s+$")
# tests/fixtures/benchmark_caseids.json stores its CaseID list as a bare JSON array
# ("case_ids": ["2876734", ...]) -- each element has no per-item key immediately
# before it (only the array's own opening key does), so the fixed-window checks above
# cannot see it. _in_case_id_array walks back to the nearest unclosed array whose key
# names case IDs instead.
_CASE_ID_ARRAY_KEY_RE = re.compile(r'"(?:case_ids?|CaseIDs?)":\s*\[')
_CAUSE_NUMBER_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}-$")

# Widened again (12-06): the Phase 10 friction log, lifted verbatim into the
# evidence report's committed "Friction Log" section (D-16), uses a
# lowercase, underscore-joined "case_id=NNNNNN" prose convention -- distinct
# from the capitalized "CaseID=" URL-query-string shape _CASE_ID_QUERY_RE
# already covers, and from the quoted-JSON-key shape _CASE_ID_JSON_KEY_RE
# covers. This exact gap was already named and deferred to Phase 13
# (STATE.md, recorded during Phase 10) because until this plan it was only
# a theoretical risk -- the friction log itself was git-excluded, never
# scanned as committed content. Phase 12 is the first time this prose lands
# in a committed artifact, so the gap now genuinely blocks this plan's own
# pre-commit PII gate rather than remaining a deferred, non-blocking item.
_CASE_ID_PROSE_LOWERCASE_EQ_RE = re.compile(r"case_id=$")

# Search-results-page "Style/Defendant Info" column -- mirrors anonymizer.py's
# `_fake_case_style_for` classification exactly (same regexes, same structural
# anchor) so this scanner flags precisely what the anonymizer would otherwise
# still leave real, and never false-positives on what the anonymizer
# intentionally leaves alone (boilerplate, the fixed "State of Texas"
# plaintiff). See anonymizer.py's module comment above `_CASE_DETAIL_HREF_RE`
# for why this is a second PII surface distinct from `_scan_names`/
# `_scan_case_caption` above -- search-results markup carries no id/class on
# this column at all, so neither existing scanner ever visited it.
_CASE_DETAIL_HREF_RE = re.compile(r"CaseDetail\.aspx\?CaseID=")
_STYLE_LABEL_RE = re.compile(
    r"^\s*(estate of:|guardianship of:|ex parte:|in re:)\s*", re.IGNORECASE
)
_STYLE_VS_SPLIT_RE = re.compile(r"\s+vs?\.\s+", re.IGNORECASE)
_STYLE_BOILERPLATE_RE = re.compile(
    r"^\s*(location\s*:\s*all county courtshelp|filed in error\s*\(efile tech error\))\s*$",
    re.IGNORECASE,
)
_STATE_PLAINTIFF_RE = re.compile(r"^\s*state of texas\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class Finding:
    """A suspected real-PII match. Deliberately carries no matched value: a CI log is a
    public artifact too, and echoing the PII to prove PII was found would republish it.
    """

    file: str
    line: int
    pattern: str
    span: tuple[int, int]


def scan_text(text: str, source: str = "<text>") -> list[Finding]:
    """Scan `text` for shapes that look like real PII but do not resolve to this
    module's synthetic pools. Deterministic: identical input always yields an identical,
    identically-ordered finding list.
    """
    findings: list[Finding] = []
    findings.extend(_scan_phones(text, source))
    findings.extend(_scan_names(text, source))
    findings.extend(_scan_attorney_names(text, source))
    findings.extend(_scan_case_caption(text, source))
    findings.extend(_scan_search_result_style(text, source))
    findings.extend(_scan_addresses(text, source))
    findings.extend(_scan_dates(text, source))
    findings.extend(_scan_csv(text, source))
    return findings


# Widened from a single glob (previously "*.html" only) so this scanner covers
# every artifact type this phase's live-topology benchmark pair and
# preflight/friction records can actually land as: the benchmark artifacts are
# JSON and Markdown. `.txt` is included so a plain-text dump of a failure list
# is covered too. Before this widening, pointing scan_path at benchmarks/
# silently scanned zero files and exited 0 -- a clean scan that never actually
# read anything.
#
# `*.csv` (D-09, this plan) covers the committed anonymized-harvest CSV
# (EVID-03) -- see `_scan_csv` below for why the HTML-anchored checks above
# cannot see a CSV's content at all.
SCANNED_GLOBS: tuple[str, ...] = ("*.html", "*.json", "*.md", "*.txt", "*.csv")


class ScanDecodeError(ValueError):
    """Raised when a file matched by SCANNED_GLOBS is not valid UTF-8.

    A file this gate cannot decode is a file it did not actually check --
    silently skipping it (via errors="ignore"/"replace") would let real PII
    through unexamined instead of failing loudly. Carries the offending path
    so `main` can name it without echoing any file content.
    """

    def __init__(self, path: Path):
        self.path = path
        super().__init__(f"{path}: not valid UTF-8, cannot be scanned")


def scan_path(root: Path) -> list[Finding]:
    """Walk every file matching `SCANNED_GLOBS` under `root` and aggregate
    findings, in a stable (sorted-path) order across all globs -- never
    grouped by glob -- so two runs over the same tree agree exactly. The
    matched-file set is a union (a Python `set`, deduplicated by resolved
    identity), so a file matched by more than one pattern is read and scanned
    exactly once and can never produce a duplicate `Finding`. Each file is
    read as UTF-8; a file whose bytes are not valid UTF-8 raises
    `ScanDecodeError` rather than being silently skipped.
    """
    findings: list[Finding] = []
    root = Path(root)
    if not root.exists():
        return findings
    matched = sorted({p for pattern in SCANNED_GLOBS for p in root.rglob(pattern)})
    for file in matched:
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            raise ScanDecodeError(file) from None
        findings.extend(scan_text(text, source=str(file)))
    return findings


def main(argv: list[str] | None = None) -> int:
    """`python -m src.anonymize.ci_scan <path>` -- exit 0 on a clean tree, non-zero with
    findings printed to stderr (never the matched value) on a dirty one. Every path
    argument is scanned, not just the first; a decode failure on any matched file is a
    separate non-zero exit that names the offending path and reason, never any file
    content.
    """
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print("usage: python -m src.anonymize.ci_scan <path>", file=sys.stderr)
        return 2
    findings: list[Finding] = []
    for arg in args:
        try:
            findings.extend(scan_path(Path(arg)))
        except ScanDecodeError as exc:
            print(
                f"{exc.path}: could not be decoded as UTF-8 -- scan aborted, "
                "file content withheld",
                file=sys.stderr,
            )
            return 3
    if findings:
        for finding in findings:
            print(
                f"{finding.file}:{finding.line}: [{finding.pattern}] "
                f"suspected real PII at offset {finding.span}",
                file=sys.stderr,
            )
        return 1
    return 0


def _line_number(text: str, pos: int) -> int:
    if pos < 0:
        return 1
    return text.count("\n", 0, pos) + 1


def _locate_span(text: str, raw: str) -> tuple[int, int]:
    """Locate `raw` within the *source* `text`, as a `(start, end)` offset pair.

    `Tag.get_text()` resolves entities (`&nbsp;` -> `\\xa0`) and collapses nothing,
    while callers strip -- so an extracted value frequently does not appear verbatim
    in the source, and a plain `str.find` returns -1. A `Finding` deliberately
    carries no matched value, so its span is the reviewer's only pointer to what
    tripped the scan; reporting offset 0 on a failed lookup silently blames the top
    of the file. Retry with a whitespace-flexible pattern, and admit `(-1, -1)`
    rather than invent a location.
    """
    pos = text.find(raw)
    if pos != -1:
        return pos, pos + len(raw)
    parts = [re.escape(part) for part in raw.split()]
    if parts:
        separator = r"(?:\s|&nbsp;|&#160;|&#xa0;)+"
        match = re.search(separator.join(parts), text, re.IGNORECASE)
        if match:
            return match.start(), match.end()
    return -1, -1


def _is_reserved_fictional_phone(matched: str) -> bool:
    digits = re.sub(r"\D", "", matched)
    if len(digits) == 7:
        return digits[:3] == "555" and digits[3:5] == "01"
    if len(digits) == 10:
        return digits[3:6] == "555" and digits[6:8] == "01"
    return False


def _in_case_id_array(text: str, start: int) -> bool:
    """True if `start` falls inside a still-open JSON array whose key names case IDs
    (e.g. `"case_ids": [...]`) -- see the comment above `_CASE_ID_ARRAY_KEY_RE`.
    """
    prefix = text[:start]
    last_key_end = None
    for match in _CASE_ID_ARRAY_KEY_RE.finditer(prefix):
        last_key_end = match.end()
    if last_key_end is None:
        return False
    depth = 1
    for char in prefix[last_key_end:]:
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return False
    return True


def _is_structural_identifier_context(text: str, start: int) -> bool:
    """True if the phone-shaped match starting at `start` is immediately preceded by
    a known non-phone structural-identifier context -- see the module-level comment
    above `_CASE_ID_QUERY_RE` for what these contexts are and why they are
    D-20-permitted rather than PII.
    """
    context = text[max(0, start - 12) : start]
    return bool(
        _CASE_ID_QUERY_RE.search(context)
        or _CASE_ID_JSON_KEY_RE.search(context)
        or _CASE_ID_PROSE_RE.search(context)
        or _CASE_ID_PROSE_LOWERCASE_EQ_RE.search(context)
        or _CAUSE_NUMBER_YEAR_RE.search(context)
        or _in_case_id_array(text, start)
    )


def _scan_phones(text: str, source: str) -> list[Finding]:
    findings = []
    for match in _PHONE_CANDIDATE_RE.finditer(text):
        digits = re.sub(r"\D", "", match.group(0))
        if len(digits) not in (7, 10):
            continue
        if _is_reserved_fictional_phone(match.group(0)):
            continue
        if _is_structural_identifier_context(text, match.start()):
            continue
        findings.append(
            Finding(
                file=source,
                line=_line_number(text, match.start()),
                pattern="phone",
                span=(match.start(), match.end()),
            )
        )
    return findings


def _name_pool_words() -> set[str]:
    words: set[str] = set()
    for pool in (pools.SURNAMES, pools.GIVEN_NAMES, pools.MIDDLE_NAMES):
        for entry in pool:
            words.add(entry.upper())
            for token in entry.replace("-", " ").split():
                words.add(token.upper())
    return words


def _name_is_synthetic(raw_name: str, pool_words: set[str]) -> bool:
    segments = _AKA_SPLIT_RE.split(raw_name)
    tokens: list[str] = []
    for segment in segments:
        for piece in segment.split(","):
            for token in piece.strip().split():
                cleaned = token.strip(".,").upper()
                if cleaned:
                    tokens.append(cleaned)
    if not tokens:
        return True
    return all(token in pool_words for token in tokens)


def _scan_names(text: str, source: str) -> list[Finding]:
    findings = []
    soup = BeautifulSoup(text, "lxml")
    pool_words = _name_pool_words()
    for name_header in soup.select("th.ssTableHeader[id^='PIr1']"):
        raw = name_header.get_text().strip()
        if not raw:
            continue
        if _name_is_synthetic(raw, pool_words):
            continue
        start, end = _locate_span(text, raw)
        findings.append(
            Finding(
                file=source,
                line=_line_number(text, start),
                pattern="name",
                span=(start, end),
            )
        )
    return findings


def _scan_attorney_names(text: str, source: str) -> list[Finding]:
    """Mirror anonymizer.py::_queue_attorney's own selection heuristic: for
    every PIr0-role-header row whose sibling cells look attorney-shaped
    (a phone number, or "Retained"/"Attorney" boilerplate), check the first
    non-boilerplate, non-phone-only, non-DOD/DOB text node against the
    synthetic-name allowlist -- the independent check `_queue_attorney`'s own
    redaction currently has no counterpart for.

    Tracks a `named` flag exactly like `_queue_attorney` does: only the FIRST
    eligible node in a matched cell is ever treated as the attorney's name.
    Without this, a later node's phone-stripped remainder (e.g. the bare
    `"(W)"`/`"(H)"` extension marker `_queue_attorney` deliberately leaves
    untouched once a name has already been found) would be misread as a
    second, unpooled "name" and produce a false positive on every real
    multi-node attorney cell.
    """
    findings = []
    soup = BeautifulSoup(text, "lxml")
    pool_words = _name_pool_words()
    for role_header in soup.select("th.ssTableHeader[id^='PIr0']"):
        parent_row = role_header.find_parent("tr")
        if parent_row is None:
            continue
        for cell in parent_row.find_all("td"):
            cell_text = cell.get_text()
            stripped_cell = cell_text.strip()
            if not (
                _PHONE_CANDIDATE_RE.search(stripped_cell)
                or "Retained" in stripped_cell
                or "Attorney" in stripped_cell
            ):
                continue
            named = False
            for node in cell.find_all(string=True):
                node_stripped = str(node).strip()
                if not node_stripped:
                    continue
                remainder = _PHONE_CANDIDATE_RE.sub("", node_stripped).strip()
                if not remainder or remainder in _ATTORNEY_LABEL_ONLY:
                    continue
                if _DATE_LABEL_RE.search(node_stripped):
                    continue
                if named:
                    continue
                named = True
                if _name_is_synthetic(remainder, pool_words):
                    continue
                start, end = _locate_span(text, node_stripped)
                findings.append(
                    Finding(
                        file=source,
                        line=_line_number(text, start),
                        pattern="attorney-name",
                        span=(start, end),
                    )
                )
    return findings


def _scan_case_caption(text: str, source: str) -> list[Finding]:
    """Scan the `Estate of: <decedent name>` case-caption heading -- see the
    module-level comment above `_ESTATE_CAPTION_RE` for why this is checked
    separately from `_scan_names`.
    """
    findings = []
    pool_words = _name_pool_words()
    for match in _ESTATE_CAPTION_RE.finditer(text):
        raw = match.group(1).strip()
        if not raw:
            continue
        if _name_is_synthetic(raw, pool_words):
            continue
        findings.append(
            Finding(
                file=source,
                line=_line_number(text, match.start(1)),
                pattern="case-caption-name",
                span=(match.start(1), match.end(1)),
            )
        )
    return findings


def _style_cell_is_synthetic(raw: str, pool_words: set[str]) -> bool:
    """Return True if a search-results "Style/Defendant Info" cell's text contains
    only synthetic pool-derived name material -- mirrors anonymizer.py's
    `_fake_case_style_for` classification exactly, so a value the anonymizer would
    leave alone (boilerplate, the fixed "State of Texas" plaintiff) is not flagged,
    but every name-shaped substring is checked against the same synthetic pools
    `_scan_names`/`_scan_case_caption` already check above.
    """
    stripped = raw.strip()
    if not stripped or _STYLE_BOILERPLATE_RE.match(stripped):
        return True

    label_match = _STYLE_LABEL_RE.match(raw)
    if label_match:
        remainder = raw[label_match.end() :].strip()
        return _name_is_synthetic(remainder, pool_words) if remainder else True

    vs_match = _STYLE_VS_SPLIT_RE.search(raw)
    if vs_match:
        left = raw[: vs_match.start()].strip()
        right = raw[vs_match.end() :].strip()
        left_ok = bool(_STATE_PLAINTIFF_RE.match(left)) or _name_is_synthetic(
            left, pool_words
        )
        right_ok = _name_is_synthetic(right, pool_words)
        return left_ok and right_ok

    return _name_is_synthetic(stripped, pool_words)


def _scan_search_result_style(text: str, source: str) -> list[Finding]:
    """Scan every search-results "Style/Defendant Info" cell -- see the
    module-level comment above `_CASE_DETAIL_HREF_RE` for why this surface needed
    its own scanner (neither `_scan_names` nor `_scan_case_caption` above ever
    visits it: search-results markup carries no id/class this scanner or the
    anonymizer's role-header selector can key off of).
    """
    findings = []
    soup = BeautifulSoup(text, "lxml")
    pool_words = _name_pool_words()

    seen_tables: set[int] = set()
    tables = []
    for header in soup.select("th.ssSearchResultHeader"):
        table = header.find_parent("table")
        if table is not None and id(table) not in seen_tables:
            seen_tables.add(id(table))
            tables.append(table)

    for table in tables:
        for row in table.find_all("tr"):
            if row.find("a", href=_CASE_DETAIL_HREF_RE) is None:
                continue
            cells = row.find_all("td")
            if len(cells) < 3:
                continue
            raw = cells[2].get_text()
            if not raw.strip():
                continue
            if _style_cell_is_synthetic(raw, pool_words):
                continue
            start, end = _locate_span(text, raw.strip())
            findings.append(
                Finding(
                    file=source,
                    line=_line_number(text, start),
                    pattern="search-result-style",
                    span=(start, end),
                )
            )
    return findings


def _address_is_synthetic(raw_address: str) -> bool:
    upper = raw_address.upper()
    return any(street.upper() in upper for street in pools.STREETS)


def _scan_addresses(text: str, source: str) -> list[Finding]:
    findings = []
    soup = BeautifulSoup(text, "lxml")
    for role_header in soup.select("th.ssTableHeader[id^='PIr0']"):
        parent_row = role_header.find_parent("tr")
        if parent_row is None:
            continue
        next_row = parent_row.find_next_sibling("tr")
        if next_row is None:
            continue
        for cell in next_row.find_all("td"):
            raw = cell.get_text().strip()
            if not raw or _CONFIDENTIAL_MARKER in raw:
                continue
            if _address_is_synthetic(raw):
                break
            start, end = _locate_span(text, raw)
            findings.append(
                Finding(
                    file=source,
                    line=_line_number(text, start),
                    pattern="street-address",
                    span=(start, end),
                )
            )
            break
    return findings


# The CSV check's structural anchor (D-09): HEADERS column names, replacing the
# `<th>` selector the HTML scanners above use. Two explicit groups, named by their
# exact HEADERS string, so the scanned surface is inspectable here rather than
# buried inside `_scan_csv`'s body -- both decedent name columns, both relation
# name columns, and every property/mailing/relation STREET column. State and ZIP
# columns are deliberately excluded from the address group: `_address_is_synthetic`
# tests for a known pool STREET name and would false-positive on a bare state code
# or ZIP, which carries no street-name substring to match against.
_CSV_NAME_COLUMNS: tuple[str, ...] = (
    "First Name",
    "Last Name",
    "Relation 1 First Name",
    "Relation 1 Last Name",
)
_CSV_ADDRESS_COLUMNS: tuple[str, ...] = (
    "Property Street",
    "Mailing Street",
    "Relation 1 Mailing Street",
)


def _csv_header_column_map(first_line: str) -> dict[str, int] | None:
    """Return a `{column_name: index}` map if `first_line` is an exact match or a
    permutation of `HEADERS`; otherwise `None`.

    This is the content-sniff (RESEARCH.md Pitfall 2) that gates `_scan_csv` on the
    text's own shape rather than on file extension -- `scan_text` stays the single,
    unconditional dispatch point for every scanner, exactly like every other
    function it calls. A markdown or JSON file whose body happens to contain a
    comma-separated line resembling a CRM header is never misflagged, because only
    the text's FIRST line is ever sniffed here.
    """
    try:
        row = next(csv.reader([first_line]))
    except StopIteration:
        return None
    if sorted(row) != sorted(HEADERS):
        return None
    return {name: index for index, name in enumerate(row)}


def _scan_csv(text: str, source: str) -> list[Finding]:
    """Column-anchored CSV check (D-09).

    `_scan_names`/`_scan_addresses` above select on `th.ssTableHeader[...]` ids
    that simply do not exist in CSV text, so they walk a committed CRM CSV and
    return zero findings regardless of content -- a green scan that structurally
    cannot fail. This function gives the scanner a genuine failure mode on that
    artifact type: once the text's first line is confirmed (via
    `_csv_header_column_map`) to be HEADERS or a permutation of it, every
    remaining line is parsed as a CSV row and each name/address cell is asked the
    module's one allowlist question (`_name_is_synthetic`/`_address_is_synthetic`)
    -- never whether it matches a list of known real values.
    """
    findings: list[Finding] = []
    lines = text.splitlines()
    if not lines:
        return findings

    column_map = _csv_header_column_map(lines[0])
    if column_map is None:
        return findings

    pool_words = _name_pool_words()
    name_indexes = [
        column_map[name] for name in _CSV_NAME_COLUMNS if name in column_map
    ]
    address_indexes = [
        column_map[name] for name in _CSV_ADDRESS_COLUMNS if name in column_map
    ]

    for line_no, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        try:
            row = next(csv.reader([line]))
        except StopIteration:
            continue

        for index in name_indexes:
            if index >= len(row):
                continue
            value = row[index].strip()
            if not value or _name_is_synthetic(value, pool_words):
                continue
            start, end = _locate_span(text, value)
            findings.append(
                Finding(
                    file=source,
                    line=line_no,
                    pattern="csv-name",
                    span=(start, end),
                )
            )

        for index in address_indexes:
            if index >= len(row):
                continue
            value = row[index].strip()
            if not value or _CONFIDENTIAL_MARKER in value:
                continue
            if _address_is_synthetic(value):
                continue
            start, end = _locate_span(text, value)
            findings.append(
                Finding(
                    file=source,
                    line=line_no,
                    pattern="csv-address",
                    span=(start, end),
                )
            )

    return findings


def _date_in_synthetic_output_space(date_str: str) -> bool:
    # Matches fake_date_for's exact production range (anonymizer.py): month 1-12,
    # day 1-28 (never 29-31 -- fake_date_for cannot produce those), year 1990-2029.
    try:
        month_str, day_str, year_str = date_str.split("/")
        month, day, year = int(month_str), int(day_str), int(year_str)
    except ValueError:
        return False
    return 1 <= month <= 12 and 1 <= day <= 28 and 1990 <= year <= 2029


def _scan_dates(text: str, source: str) -> list[Finding]:
    findings = []
    for match in _DATE_LABEL_RE.finditer(text):
        date_str = match.group(1)
        if _date_in_synthetic_output_space(date_str):
            continue
        findings.append(
            Finding(
                file=source,
                line=_line_number(text, match.start(1)),
                pattern="dod",
                span=(match.start(1), match.end(1)),
            )
        )
    return findings


if __name__ == "__main__":
    raise SystemExit(main())
