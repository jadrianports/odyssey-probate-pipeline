"""Thin CLI wiring the engine factory, throttle, and parser together (TRAN-09).

Deliberately minimal: this module's job is `--engine` selection plus the
date-range arguments `fetch_search` needs. The benchmark gets its own entry
point in Plan 11 -- this is not that. Date arguments are validated through
`src.common.dates.parse_court_date` at the CLI boundary (not left to the
portal to reject), so a malformed date fails at the flag with a clear
argparse error rather than producing a confusing D-27 misclassification deep
inside a request.
"""

from __future__ import annotations

import argparse
import sys

from src.common.dates import parse_court_date
from src.sources.odyssey.errors import OdysseyError
from src.sources.odyssey.factory import ACCEPTED_ENGINES, DEFAULT_ENGINE, build_source


def _court_date(value: str) -> str:
    """argparse `type=` callback: validate MM/DD/YYYY, return the original string.

    `fetch_search` wants the string form (it re-parses internally); this
    callback exists only to reject a malformed date at the flag boundary,
    per this plan's own action text.
    """
    try:
        parse_court_date(value)
    except OdysseyError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return value


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI's argument parser (kept separate from `main` for testability)."""
    parser = argparse.ArgumentParser(
        prog="python -m src.cli",
        description="Run a Date-Filed Odyssey search against the selected transport engine.",
    )
    parser.add_argument(
        "--engine",
        choices=list(ACCEPTED_ENGINES),
        default=DEFAULT_ENGINE,
        help=f"Transport engine to use (default: {DEFAULT_ENGINE}).",
    )
    parser.add_argument(
        "--start-date",
        type=_court_date,
        required=True,
        help="Date-Filed range start, MM/DD/YYYY (DateFiledOnAfter, inclusive per 01-RECON.md).",
    )
    parser.add_argument(
        "--end-date",
        type=_court_date,
        required=True,
        help="Date-Filed range end, MM/DD/YYYY (DateFiledOnBefore, inclusive per 01-RECON.md).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse args, build the selected engine, run the search, report byte count."""
    parser = build_parser()
    args = parser.parse_args(argv)

    source = build_source(args.engine)
    try:
        html = source.fetch_search(args.start_date, args.end_date)
    finally:
        close = getattr(source, "close", None)
        if callable(close):
            close()
    sys.stdout.write(
        f"fetched {len(html)} bytes of search-results HTML via --engine={args.engine}\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
