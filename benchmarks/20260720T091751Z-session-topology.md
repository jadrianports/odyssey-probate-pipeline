## Session-Topology Benchmark -- modeled-replay target

- **Target:** `modeled-replay` -- a replay transport modeling the live portal's per-session writer lock (`.planning/spikes/spike_sessions.py`'s measured mechanism) at a declared delay of 0.050s per serialized request. This is a reproduction of the mechanism inside Phase 3's `run_pool`, NOT a live-portal measurement.
- **Run date:** 20260720T091751Z
- **Workers:** 8
- **Item count:** 11
- **Measured passes:** 3 (plus 1 discarded warmup)
- **Pass floor:** speedup (shared_median_s / independent_median_s) >= 2.0x
- **Modeled ceiling (worker count):** 8x

| Arm | Workers | Item Count | Median | Min-Max |
|---|---|---|---|---|
| independent | 8 | 11 | 0.406s | 0.377s-0.600s |
| shared | 8 | 11 | 0.635s | 0.614s-0.649s |

**Speedup (shared_median / independent_median): 1.56x -- FAIL**
