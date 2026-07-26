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
from src.sources.mcad.enricher import McadEnricher, McadRequestError, McadResponseError  # noqa: E402
from src.sources.mcad.token import McadTokenAccessor, McadTokenError  # noqa: E402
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
    args = parser.parse_args(argv)

    if not any([args.mcad_concurrency]):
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

    write_preflight_md(new_sections)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
