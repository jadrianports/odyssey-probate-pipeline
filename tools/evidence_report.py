"""Evidence-report CLI (D-13, D-15, D-16, D-17, EVID-01, EVID-02).

The operator surface for `src/bench/evidence.py`: builds one Postgres pool,
resolves an explicit job-ID selection and the two D-15 commit hashes, reads
the reviewed friction-log file, resolves the anonymized-CSV preview path,
and calls `build_evidence_result` + `write_evidence_artifact` to produce the
committed `benchmarks/{run_date}-evidence.{md,json}` pair.

Sits alongside `tools/live_preflight.py` and `tools/parse_drift_canary.py` as
their direct structural sibling: same `sys.path` bootstrap for direct-script
invocation, same dependencies-as-parameters discipline (this module builds
the pool in `main()` and passes a live connection into
`src.bench.evidence.build_evidence_result`, which itself constructs nothing
-- D-17's whole reason the seeded-Postgres test needs zero monkeypatching),
and the same loud-on-malformed-input validation `tools/canary_pins.py`
established for `--job-ids`-shaped input.

**Operator runbook.**

1. **Selecting coverage (D-13).** `--job-ids` is a comma-separated list of
   integer `jobs.id` values, required and validated before it ever reaches
   SQL: empty, whitespace-only, or any non-integer token raises a named
   error and exits non-zero. There is no default and no heuristic (e.g.
   "the latest job", "every job where engine='httpx'") -- the local
   Postgres holds replay demos, `demo-seed` rows, and Phase 11 walkthrough
   jobs alongside the two real harvest jobs, and a report whose coverage
   can silently drift is not evidence. For the real Phase 10 harvest, that
   selection is `--job-ids 1,2` (verify against `10-07-SUMMARY.md` if the
   local job IDs ever differ).

2. **Recovering `--harvest-commit` (D-15).** This is a repeatable
   procedure, not a remembered fact -- re-run it if repo history is ever
   rewritten:

       a. Read the harvest's recorded UTC start/finish window from
          `.planning/phases/10-live-harvest-the-first-real-run/10-07-SUMMARY.md`.
       b. Run `git log --pretty=format:"%H %ad %s" --date=iso-strict`
          (newest first).
       c. Take the commit immediately preceding the harvest window's start
          time -- the code state the harvest actually ran against.

   This session's recovery (2026-08-02, cross-checked against both sources)
   produced `b9c62fd0e772d9d407d60e2b674a31d4aa256a26`. That value is
   recorded here as prose for the next operator to re-verify, never as a
   `--harvest-commit` default -- D-15 requires it be supplied explicitly on
   every invocation, so a stale cached value can never silently substitute
   for a fresh recovery.

3. **Supplying the friction log (D-16).** `--friction-file` points at a
   reviewed, hand-authored file (the content ceiling is Phase 10 D-21's:
   counts, durations, error/status codes, CaseIDs -- never a name, address,
   case caption, or attorney phone). This tool embeds it verbatim into the
   report markdown; it does not generate, summarise, or paraphrase it. A
   missing path raises a named error rather than silently emitting a report
   with an empty friction section.

4. **Where artifacts land.** `--out-dir` (default `benchmarks/`) receives
   `{run_date}-evidence.md` and `{run_date}-evidence.json`, following
   `src/bench/report.py`'s existing accumulate-not-overwrite convention.

5. **The pre-commit PII scan obligation.** Every artifact this tool writes
   lands under `benchmarks/`, which is committed. Before committing, run
   `python -m src.anonymize.ci_scan tests/fixtures/ benchmarks/` locally
   (D-05/D-22) and read the generated markdown by eye -- the automated scan
   is a backstop, not a substitute for the human pass.

Usage:

    python -m tools.evidence_report \\
        --job-ids 1,2 \\
        --harvest-commit b9c62fd0e772d9d407d60e2b674a31d4aa256a26 \\
        --friction-file .planning/phases/10-live-harvest-the-first-real-run/10-FRICTION-LOG.md
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    # Allows `python tools/evidence_report.py ...` (a direct script
    # invocation, not `python -m`) to import the `src` package -- mirrors
    # `tools/live_preflight.py`'s own bootstrap exactly.
    sys.path.insert(0, str(_REPO_ROOT))

from src.bench.evidence import build_evidence_result, write_evidence_artifact  # noqa: E402
from src.data.pool import build_pool  # noqa: E402

_DEFAULT_OUT_DIR = _REPO_ROOT / "benchmarks"


class EvidenceReportArgError(ValueError):
    """Raised for a malformed CLI input this tool must reject loudly --
    `main()` turns this into a named, non-zero-exit `parser.error()` call
    rather than a raw traceback."""


def parse_job_ids(raw: str) -> list[int]:
    """Validate and parse `--job-ids` (D-13's explicit selection).

    Comma-separated, non-empty, every token a plain integer -- raises
    `EvidenceReportArgError` naming the offending token(s) rather than
    silently defaulting to a heuristic or to every job. The parsed integers
    are the only thing ever passed to `build_evidence_result`, which binds
    them as a `%(job_ids)s` array parameter (ASVS V5, T-12-05) -- this
    function builds no SQL fragment of any kind.
    """
    if raw is None or not raw.strip():
        raise EvidenceReportArgError(
            f"--job-ids must be a non-empty comma-separated list of integers (D-13); got: {raw!r}"
        )
    tokens = [token.strip() for token in raw.split(",")]
    invalid: list[str] = []
    parsed: list[int] = []
    for token in tokens:
        if not token:
            invalid.append(token)
            continue
        try:
            parsed.append(int(token))
        except ValueError:
            invalid.append(token)
    if invalid:
        raise EvidenceReportArgError(
            f"--job-ids contains non-integer or empty token(s) {invalid!r} in {raw!r}"
        )
    return parsed


def read_friction_log(path: Path) -> str:
    """Read `--friction-file`'s reviewed, lifted prose (D-16).

    A missing path raises `EvidenceReportArgError` naming the path -- never
    a report silently emitted with an empty friction section.
    """
    if not path.exists():
        raise EvidenceReportArgError(f"--friction-file not found: {path}")
    return path.read_text(encoding="utf-8")


def resolve_csv_preview_path(explicit: Path | None, out_dir: Path) -> Path | None:
    """Resolve the CSV preview path (D-07): `explicit` when given, else the
    newest `{out_dir}/*-anonymized.csv` by sorted filename -- mirroring
    `src/bench/report.py`'s own `sorted(glob(...))[-1]` "most recent run"
    convention. Returns `None` when no explicit path was given and none
    exists yet -- `render_markdown` renders the section's explicit absent
    marker in that case rather than failing.
    """
    if explicit is not None:
        return explicit
    candidates = sorted(out_dir.glob("*-anonymized.csv"))
    return candidates[-1] if candidates else None


def resolve_report_commit(repo_root: Path = _REPO_ROOT) -> str:
    """HEAD at generation time (D-15) -- deliberately the commit BEFORE
    this report's own commit, since the report has not been committed yet
    when this runs. Never guessed, never cached -- read fresh every
    invocation via `git rev-parse HEAD`."""
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def build_evidence_report_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.evidence_report",
        description=(
            "Evidence-report CLI (EVID-01/EVID-02): recomputes probate count, "
            "MCAD enrichment hit-rate and field completeness over an explicit "
            "job-ID selection (D-13) and writes the committed markdown + JSON "
            "pair into benchmarks/. See this module's own docstring, the "
            "'Operator runbook.' heading, for the harvest-commit recovery "
            "procedure."
        ),
    )
    parser.add_argument(
        "--job-ids",
        required=True,
        help="Comma-separated job IDs to include (D-13, explicit -- never a heuristic), e.g. 1,2",
    )
    parser.add_argument(
        "--harvest-commit",
        required=True,
        help="The commit that produced the harvest data (D-15) -- recovered via the "
        "runbook procedure in this module's docstring, never guessed and never defaulted",
    )
    parser.add_argument(
        "--friction-file",
        required=True,
        type=Path,
        help="Path to the reviewed, lifted friction-log prose (D-16) -- embedded verbatim",
    )
    parser.add_argument(
        "--csv",
        default=None,
        type=Path,
        help="Path to the committed anonymized CSV for the inline preview (D-07); default: "
        "the newest benchmarks/*-anonymized.csv by sorted filename, or absent if none exists",
    )
    parser.add_argument(
        "--out-dir",
        default=_DEFAULT_OUT_DIR,
        type=Path,
        help="Directory the dated JSON + markdown artifact pair is written under (default: %(default)s)",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Postgres DSN (default: the DATABASE_URL env var, same as every other build_pool caller)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_evidence_report_parser()
    args = parser.parse_args(argv)

    try:
        job_ids = parse_job_ids(args.job_ids)
        friction_log_text = read_friction_log(args.friction_file)
    except EvidenceReportArgError as exc:
        parser.error(str(exc))
        return 2  # pragma: no cover - parser.error() always raises SystemExit

    out_dir = args.out_dir
    csv_preview_path = resolve_csv_preview_path(args.csv, out_dir)
    report_commit = resolve_report_commit()

    pool = build_pool(dsn=args.database_url)
    try:
        with pool.connection() as conn:
            result = build_evidence_result(
                conn,
                job_ids,
                harvest_commit=args.harvest_commit,
                report_commit=report_commit,
            )
    finally:
        pool.close()

    json_path, md_path = write_evidence_artifact(
        result,
        out_dir,
        csv_preview_path=csv_preview_path,
        friction_log_text=friction_log_text,
    )
    sys.stdout.write(f"artifact written: {json_path}\n")
    sys.stdout.write(f"table written: {md_path}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
