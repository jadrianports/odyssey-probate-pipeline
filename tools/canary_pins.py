"""Loader for the canary's pinned CaseID + warm-up range file (D-02).

This is the *one* loader for `tools/canary_pins.json`, and that file's *only*
reader: `tools/parse_drift_canary.py` and this module's own tests are the
only two consumers. The pinned CaseIDs and their warm-up date range travel
together in this one file because `CaseDetail.aspx` authorizes only cases in
a session's most-recently-rendered search result (10-08's live-proven
finding, `10-FRICTION-LOG.md`) -- a pinned CaseID and the range that
authorizes it are one fact, not two, and keeping them in separate files (or
letting one drift out of sync with the other) would silently reintroduce the
exact failure mode 10-08 spent a live VPN window discovering.

Per D-02, this module deliberately does NOT import `src/bench/caseids.py`
or `src/bench/session_bench.py`'s `LIVE_WARMUP_DATE_RANGE`. Coupling the
canary's health to a benchmark constant serving a different purpose is the
failure mode D-02 exists to avoid -- and `caseids.py`'s own module docstring
is explicit that it is the one loader for the one *benchmark* file, not a
general-purpose CaseID loader. This module mirrors `caseids.py`'s discipline
(numeric-CaseID validation, loud-on-empty, a single default path resolved
relative to this module's own location) without importing from it.

`tools/` sits outside `tests/test_no_silent_except.py`'s AST gate (that gate
scans `src/` only) -- this module follows the no-bare-`except Exception`
discipline by convention anyway: every `except` clause below names a
specific exception type (`json.JSONDecodeError`, `OSError`), never a bare
`except Exception`.

The numeric-only validation on every pinned CaseID is a security control,
not a nicety: loaded CaseIDs are interpolated into a `CaseDetail.aspx` URL
downstream (`tools/parse_drift_canary.py`), so a single non-numeric entry
must reject the whole file loudly by name rather than being silently
skipped -- an attacker-controlled or corrupted entry must never reach a URL.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from src.sources.odyssey.errors import OdysseyError

_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PINS_PATH = _REPO_ROOT / "tools" / "canary_pins.json"

_CASE_ID_PATTERN = re.compile(r"^\d+$")
_DATE_PATTERN = re.compile(r"^\d{2}/\d{2}/\d{4}$")


@dataclass(frozen=True)
class CanaryPins:
    """The canary's pinned CaseID set plus the warm-up range that
    authorizes it, and the structural-diversity property map (D-03).

    `properties` intentionally carries only the properties that ARE mapped
    to a real CaseID -- a property genuinely absent from the harvest (see
    `known_gaps`) is never given a placeholder value here; the raw file may
    record it as `null`, but a `null` is not a CaseID and does not belong in
    a `dict[str, str]`. `known_gaps` is the authoritative record of what is
    NOT covered.
    """

    case_ids: tuple[str, ...]
    warmup_date_range: tuple[str, str]
    properties: dict[str, str]
    warmup_row_count: int
    known_gaps: tuple[str, ...]


def _fail(target: Path, detail: str) -> None:
    raise OdysseyError(f"canary pins file {target}: {detail}")


def load_canary_pins(path: Path | None = None) -> CanaryPins:
    """Load and validate `tools/canary_pins.json` (or `path`, for tests).

    Raises a typed `OdysseyError` naming the offending file (and, where
    applicable, the offending field/values) for any of:
      - the file does not exist
      - the file is not valid JSON, or is not a JSON object
      - `case_ids` is absent, not a list, or an empty list -- never returns
        an empty tuple that a caller would read as a clean run of zero cases
      - any entry in `case_ids` does not match `^\\d+$` (lists every
        offending entry)
      - `case_ids` contains a duplicate entry (lists every duplicate)
      - `warmup_date_range` is absent, not a two-element list, or either
        element does not match `MM/DD/YYYY`
      - any non-null `properties` value is not a member of `case_ids`

    On success, returns a frozen `CanaryPins` whose `properties` dict omits
    any `null`-valued (known-gap) property -- see `CanaryPins`'s docstring.
    """
    target = path or DEFAULT_PINS_PATH

    if not target.exists():
        _fail(target, "file not found")

    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise OdysseyError(f"canary pins file {target}: not valid JSON") from exc
    except OSError as exc:
        raise OdysseyError(f"canary pins file {target}: could not be read ({exc})") from exc

    if not isinstance(raw, dict):
        _fail(target, "top-level JSON value must be an object")

    case_ids_raw = raw.get("case_ids")
    if not case_ids_raw:
        _fail(target, "field 'case_ids' is absent or empty")
    if not isinstance(case_ids_raw, list):
        _fail(target, "field 'case_ids' must be a list")

    case_ids = [str(cid) for cid in case_ids_raw]

    invalid = [cid for cid in case_ids if not _CASE_ID_PATTERN.match(cid)]
    if invalid:
        _fail(target, f"field 'case_ids' contains non-numeric entries: {invalid}")

    seen: set[str] = set()
    duplicates: list[str] = []
    for cid in case_ids:
        if cid in seen and cid not in duplicates:
            duplicates.append(cid)
        seen.add(cid)
    if duplicates:
        _fail(target, f"field 'case_ids' contains duplicate entries: {duplicates}")

    date_range_raw = raw.get("warmup_date_range")
    if not isinstance(date_range_raw, list) or len(date_range_raw) != 2:
        _fail(
            target,
            "field 'warmup_date_range' must be a two-element ['MM/DD/YYYY', "
            "'MM/DD/YYYY'] list",
        )
    start, end = str(date_range_raw[0]), str(date_range_raw[1])
    if not (_DATE_PATTERN.match(start) and _DATE_PATTERN.match(end)):
        _fail(
            target,
            f"field 'warmup_date_range' entries must match MM/DD/YYYY, got {date_range_raw!r}",
        )

    properties_raw = raw.get("properties")
    if not isinstance(properties_raw, dict):
        _fail(target, "field 'properties' must be an object")

    case_id_set = set(case_ids)
    properties: dict[str, str] = {}
    for key, value in properties_raw.items():
        if value is None:
            continue
        value_str = str(value)
        if value_str not in case_id_set:
            _fail(
                target,
                f"field 'properties' maps '{key}' to '{value_str}', which is not "
                "in 'case_ids'",
            )
        properties[key] = value_str

    known_gaps_raw = raw.get("known_gaps", [])
    if not isinstance(known_gaps_raw, list):
        _fail(target, "field 'known_gaps' must be a list")
    known_gaps = tuple(str(gap) for gap in known_gaps_raw)

    warmup_row_count_raw = raw.get("warmup_row_count")
    if not isinstance(warmup_row_count_raw, int) or isinstance(warmup_row_count_raw, bool):
        _fail(target, "field 'warmup_row_count' must be an integer")

    return CanaryPins(
        case_ids=tuple(case_ids),
        warmup_date_range=(start, end),
        properties=properties,
        warmup_row_count=warmup_row_count_raw,
        known_gaps=known_gaps,
    )
