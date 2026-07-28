## Session-Topology Benchmark -- live-portal target (supplementary)

- **Target:** `live-portal` -- a LIVE measurement against the real `odyssey.mctx.org` portal, driving the SAME `run_pool`/`source_builder` seam the modeled arms use. This is SUPPLEMENTARY evidence on top of 03-09's modeled-replay artifact, which alone closes ROADMAP Success Criterion #4.
- **Run date:** 20260728T002806Z
- **Workers:** 8
- **Item count:** 13
- **Measured passes:** 2 (plus 1 discarded warmup)
- **Declared request budget:** 78 requests
- **Pass criterion:** no threshold applies -- the live portal is an uncontrolled third-party target, so this run is supplementary evidence only, never a pass/fail measurement; the 2.0x floor stays modeled-only

| Arm | Workers | Item Count | Median | Min-Max |
|---|---|---|---|---|
| independent | 8 | 13 | 21.256s | 17.102s-25.410s |
| shared | 8 | 13 | 24.359s | 21.575s-27.143s |

**Speedup (shared_median / independent_median): 1.15x -- no pass/fail verdict; see pass criterion above.**

## Sizing rationale (10-08 re-run)

The earlier `20260728T001126Z-session-topology-live.json`/`.md` pair (preserved
below, not overwritten) ran at `item_count=8` with `workers=8` -- exactly one
item per worker, so the independent arm paid a full session-establishment-plus-
warm-up cost for a single detail fetch each, measuring session SETUP cost
rather than concurrent throughput. That run reported `0.77x` (shared faster),
the inverse of this project's core claim.

This run raises `item_count` to `13` -- every CaseID in the harvested
`cases` table filed `06/01/2026` or `06/02/2026`, the full extent of the
already-committed, chunk-free `LIVE_WARMUP_DATE_RANGE` (commit `22ad993`).
CaseDetail.aspx authorization is scoped to "this case appeared in this
session's own most recently rendered search result" (D-12): a CaseID outside
that exact two-day window would not be authorized by this range's warm-up
search and would fail as a stub, not a slow fetch. Widening the range further
risks re-triggering the 200-row-cap chunking D-17 already measured (full
month = 200 rows, truncated) and was out of this re-run's authorized scope --
the instruction was to select from within the range already committed, not to
widen it. `13` is therefore the full available population, not an arbitrary
choice: it is short of the ~40-item / ~5-per-worker target that would have
amortized session cost more convincingly, and that shortfall is recorded
honestly rather than manufactured additional CaseIDs or extra live requests
to reach a bigger number.

Even at this modest ~1.6 items/worker average (vs. exactly 1/worker in the
n=8 run), the result flips: independent arm median `21.256s` vs. shared arm
median `24.359s`, i.e. the independent arm is now faster (`1.15x` by this
artifact's own `shared/independent` convention -- shared is *slower*).
Directionally consistent with the project's core claim (per-worker session
amortizes better as items-per-worker rises), but nowhere near the `2.0x`
modeled floor and drawn from only 2 measured passes per arm on a small,
noisy sample -- reported as supplementary evidence only, per this harness's
own stated framing, not a second pass/fail measurement.

**Machine load:** 16 containers were running locally during this run
(the demo stack plus an unrelated local Supabase stack) -- this benchmark is
network-bound against a remote portal, so local container contention was
judged unlikely to materially affect the wall-clock timings, and no attempt
was made to stop unrelated containers before this run.

**Both live attempts, side by side:**

| Run | item_count | workers | independent median | shared median | speedup (shared/independent) |
|---|---|---|---|---|---|
| `20260728T001126Z` (first attempt) | 8 | 8 | 22.580s | 17.452s | 0.77x |
| `20260728T002806Z` (this re-run) | 13 | 8 | 21.256s | 24.359s | 1.15x |

Both artifacts are preserved in `benchmarks/`; neither replaces the other.
