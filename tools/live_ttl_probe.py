"""D-18's concurrent half: absolute-vs-sliding session-TTL probe (LIVE-02/LIVE-04).

Designed to run in a second terminal DURING the live harvest, not before it,
so its wall-clock cost is time already being spent -- its handful of
requests share the harvest's Redis `odyssey` token bucket, so politeness is
unaffected (`RedisTokenBucket` built on the shipped `ODYSSEY_RATE_PER_SEC` /
`ODYSSEY_BURST` constants, never a tool-local rate or burst number).

Two hypotheses, tested by holding one session idle and pinging the other:

    Absolute expiration:  both sessions bounce past the TTL boundary --
                           activity does not extend the session's life.
    Sliding expiration:   only the idle session bounces -- the actively
                           pinged session's own requests keep renewing it.

`01-RECON.md` deliberately left this unmeasured (the reactive re-auth design,
D-28, is correct under either answer); this closes that question and feeds
D-15's fix-or-log decision on whether proactive renewal is ever warranted.

D-18's passive half -- session-age logging at establishment and re-auth --
lives inside `src/sources/odyssey/httpx_source.py`'s existing request path,
not here; this module is the concurrent measurement only.

Usage:
    python -m tools.live_ttl_probe
    python -m tools.live_ttl_probe --minutes 25 --ping-interval 300
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    # Allows `python tools/live_ttl_probe.py ...` (a direct script
    # invocation, not `python -m`) to import the `src` package -- direct
    # script invocation puts only `tools/` on sys.path, not the repo root.
    sys.path.insert(0, str(_REPO_ROOT))

import redis  # noqa: E402

from src.common.logging import get_logger  # noqa: E402
from src.sources.odyssey.errors import AuthExpiredError, BlockedError  # noqa: E402
from src.sources.odyssey.httpx_source import SEARCH, HttpxOdysseySource  # noqa: E402
from src.throttle.interface import ODYSSEY_BURST, ODYSSEY_RATE_PER_SEC  # noqa: E402
from src.throttle.redis_bucket import RedisTokenBucket  # noqa: E402

logger = get_logger(__name__)

# A git-excluded working artifact (D-21) -- never committed. Phase 12 lifts
# reviewed findings into the committed report, not this file itself.
_DEFAULT_OUT = (
    _REPO_ROOT
    / ".planning"
    / "phases"
    / "10-live-harvest-the-first-real-run"
    / "10-TTL-PROBE.json"
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log(msg: str) -> None:
    print(f"[ttl-probe] {msg}", flush=True)


# --------------------------------------------------------------------------
# Classification -- two booleans in, a categorical verdict out. Deliberately
# no arithmetic and no numeric-literal comparison: the verdict is
# categorical (which session bounced), and deriving it from an
# elapsed-seconds comparison would let a clock adjustment or a float
# rounding artifact flip the recorded verdict (T-10-19).
# --------------------------------------------------------------------------


def classify_ttl_kind(idle_bounced: bool, active_bounced: bool) -> dict:
    """Classify the TTL kind from WHICH session bounced, never from a float
    threshold comparison -- see module docstring for the two hypotheses.
    """
    if idle_bounced and active_bounced:
        kind = "absolute"
        settled = True
        reason = (
            "both the idle and the actively-pinged session bounced past the wait -- "
            "expiration held regardless of activity"
        )
    elif idle_bounced and not active_bounced:
        kind = "sliding"
        settled = True
        reason = (
            "only the idle session bounced -- the actively-pinged session's own "
            "requests kept renewing it"
        )
    elif not idle_bounced and not active_bounced:
        kind = "inconclusive"
        settled = False
        reason = "neither session bounced -- the wait was too short to observe either TTL semantics"
    else:
        kind = "anomalous"
        settled = False
        reason = (
            "the actively-pinged session bounced but the idle one survived -- this "
            "contradicts both the absolute and the sliding model and must be reported, "
            "not coerced into one of them"
        )
    return {"kind": kind, "settled": settled, "reason": reason}


# --------------------------------------------------------------------------
# The probe itself -- both sources arrive as parameters so tests inject
# fakes; this function constructs no source, client, bucket or Redis
# connection of its own.
# --------------------------------------------------------------------------


def probe_session_ttl(
    idle_source: HttpxOdysseySource,
    active_source: HttpxOdysseySource,
    *,
    minutes: float = 25.0,
    ping_interval_s: float = 300.0,
    time_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict:
    """Run D-18's concurrent absolute-vs-sliding probe.

    Establishes both sessions, then waits `minutes` of wall clock, issuing a
    `GET SEARCH` ping against `active_source` every `ping_interval_s` (an
    `AuthExpiredError` mid-wait is itself data -- recorded as
    `active_pings_bounced`, not a failure). After the wait, probes each
    source once and records whether that probe raised `AuthExpiredError`.

    A `BlockedError` at any point (D-10's immediate-stop condition -- a
    403/429/captcha during the harvest) returns early with `settled=False`
    and a reason naming it; no further request follows.
    """
    result: dict = {
        "run_at": _now_iso(),
        "minutes_waited": minutes,
        "ping_interval_s": ping_interval_s,
        "active_pings_sent": 0,
        "active_pings_bounced": 0,
    }

    try:
        idle_source.new_session()
        active_source.new_session()
    except BlockedError as exc:
        result["settled"] = False
        result["reason"] = f"blocked during session establishment: {exc}"
        return result

    start = time_fn()
    deadline = start + minutes * 60.0
    next_ping = start + ping_interval_s

    while True:
        now = time_fn()
        if now >= deadline:
            break
        if now >= next_ping:
            try:
                active_source._do_request("GET", SEARCH)
                result["active_pings_sent"] += 1
            except AuthExpiredError:
                result["active_pings_sent"] += 1
                result["active_pings_bounced"] += 1
            except BlockedError as exc:
                result["settled"] = False
                result["reason"] = f"blocked mid-probe: {exc}"
                return result
            next_ping += ping_interval_s
            continue
        sleep_fn(min(next_ping - now, deadline - now))

    def _probe(source: HttpxOdysseySource) -> bool:
        try:
            source._do_request("GET", SEARCH)
            return False
        except AuthExpiredError:
            return True

    try:
        idle_bounced = _probe(idle_source)
        active_bounced = _probe(active_source)
    except BlockedError as exc:
        result["settled"] = False
        result["reason"] = f"blocked during the final probe: {exc}"
        return result

    result["idle_bounced"] = idle_bounced
    result["active_bounced"] = active_bounced
    result["idle_session_age_s"] = idle_source.session_age_s
    result["active_session_age_s"] = active_source.session_age_s
    result.update(classify_ttl_kind(idle_bounced, active_bounced))
    return result


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "D-18's concurrent absolute-vs-sliding session-TTL probe. Run this in a "
            "second terminal DURING the live harvest -- its requests share the "
            "harvest's Redis odyssey token bucket."
        )
    )
    parser.add_argument(
        "--minutes",
        type=float,
        default=25.0,
        help="Wall-clock minutes to wait before probing both sessions (default: 25.0)",
    )
    parser.add_argument(
        "--ping-interval",
        type=float,
        default=300.0,
        dest="ping_interval",
        help="Seconds between keep-alive pings on the actively-pinged session (default: 300.0)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=_DEFAULT_OUT,
        help=f"Where to write the JSON result (default: {_DEFAULT_OUT})",
    )
    args = parser.parse_args(argv)

    redis_url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    redis_client = redis.Redis.from_url(redis_url, decode_responses=True)
    bucket = RedisTokenBucket(redis_client, ODYSSEY_RATE_PER_SEC, ODYSSEY_BURST)
    idle_source = HttpxOdysseySource(throttle=bucket)
    active_source = HttpxOdysseySource(throttle=bucket)

    _log(
        f"starting: minutes={args.minutes} ping_interval_s={args.ping_interval} "
        "(run this alongside the harvest, not before it)"
    )
    data = probe_session_ttl(
        idle_source, active_source, minutes=args.minutes, ping_interval_s=args.ping_interval
    )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    _log(f"wrote {args.out}")
    _log(
        f"result: kind={data.get('kind')} idle_bounced={data.get('idle_bounced')} "
        f"active_bounced={data.get('active_bounced')} "
        f"idle_session_age_s={data.get('idle_session_age_s')} "
        f"active_session_age_s={data.get('active_session_age_s')}"
    )
    return 0 if data.get("settled") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
