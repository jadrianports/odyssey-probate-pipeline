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
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    # Allows `python tools/live_preflight.py ...` (a direct script
    # invocation, not `python -m`) to import the `src` package -- direct
    # script invocation puts only `tools/` on sys.path, not the repo root.
    sys.path.insert(0, str(_REPO_ROOT))

import redis  # noqa: E402

from src.anonymize import pools  # noqa: E402
from src.common.logging import get_logger  # noqa: E402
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

    # D-19's check itself lands in the next plan task -- this shell only
    # proves the CLI surface, the shared-throttle builders, and the
    # merge-by-heading artifact writer.
    write_preflight_md({})
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
