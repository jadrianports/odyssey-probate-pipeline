"""Demo-only `work_items` seeder for the offline docker-kill durability demo
(03-08-PLAN.md, Success Criterion #1).

**Why this exists (03-08 deviation).** `src/queue/consumer.py::run_discovery`
/`collect_all_pages` is the REAL discovery path (search + pagination) and is
left completely untouched by this script -- it is correct and already
tested (`tests/test_stream_dispatch.py`, `tests/test_discovery_reconciliation.py`).
But every captured `tests/fixtures/happy_path/search_*.html` fixture is
itself over the portal's 200-row display cap
(`src/sources/odyssey/pager.py::is_truncated` is `True` for all three
captured search fixtures -- confirmed by direct inspection, not assumed).
`collect_all_pages`'s recursive date-range narrowing therefore always
bisects past the one captured fixture at each range and raises
`UnmatchedFixtureError` on the very first narrowed sub-range -- no
non-truncated search result was ever captured to terminate the recursion,
and capturing one requires live VPN egress to `odyssey.mctx.org`
(PROJECT.md's "Network" constraint), which this environment does not have.

This script seeds `work_items` directly from the CaseIDs already present in
the committed `tests/fixtures/happy_path/detail_*.json` sidecars --
bypassing the (separately gapped) search-replay path entirely -- so the
worker-pool/reaper/fencing-token durability guarantee this plan packages
(the actual headline claim, Success Criterion #1: kill a worker mid-run,
lose nothing) can still be demonstrated fully offline. It does not touch
`jobs:discover` or the `discoverers` consumer group -- run
`python -m src.queue.dispatch` first to create the `jobs` row this script's
`--job-id` refers to.

Runnable as `python -m tools.seed_demo_work_items --job-id 1` (or
`docker compose run --rm worker python /app/tools/seed_demo_work_items.py
--job-id 1`, since `tools/` is bind-mounted alongside the replay fixtures --
see docker-compose.yml's `worker` service).
"""

from __future__ import annotations

import argparse
import json
import os
from typing import TYPE_CHECKING

from src.data.pool import build_pool
from src.replay.happy_path import HAPPY_PATH_DIR

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

_SEED_SQL = """
INSERT INTO work_items (job_id, case_id)
VALUES (%(job_id)s, %(case_id)s)
ON CONFLICT (job_id, case_id) DO NOTHING
"""


def seed_from_detail_fixtures(pool: "ConnectionPool", job_id: int) -> int:
    """Insert one `work_items` row per CaseID found in
    `tests/fixtures/happy_path/detail_*.json`, idempotently (`ON CONFLICT
    (job_id, case_id) DO NOTHING`, D-15's same convention). Returns the
    count actually inserted (not attempted) -- a second call for the same
    `job_id` inserts zero.
    """
    case_ids: list[str] = []
    for sidecar_path in sorted(HAPPY_PATH_DIR.glob("detail_*.json")):
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        case_id = sidecar.get("semantic_key", {}).get("fields", {}).get("CaseID")
        if case_id:
            case_ids.append(case_id)

    seeded = 0
    with pool.connection() as conn:
        for case_id in case_ids:
            cur = conn.execute(_SEED_SQL, {"job_id": job_id, "case_id": case_id})
            if cur.rowcount == 1:
                seeded += 1
    return seeded


def main(argv: list[str] | None = None) -> int:
    arg_parser = argparse.ArgumentParser(
        description="Seed work_items directly from happy_path detail fixtures (demo-only, "
        "bypasses the search/discovery phase -- see module docstring)."
    )
    arg_parser.add_argument("--job-id", type=int, required=True, dest="job_id")
    args = arg_parser.parse_args(argv)

    dsn = os.environ.get("DATABASE_URL")
    pool = build_pool(dsn=dsn)
    try:
        seeded = seed_from_detail_fixtures(pool, args.job_id)
    finally:
        pool.close()

    print(f"seeded={seeded}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
