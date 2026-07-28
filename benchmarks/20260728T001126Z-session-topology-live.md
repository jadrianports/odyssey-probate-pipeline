## Session-Topology Benchmark -- live-portal target (supplementary)

- **Target:** `live-portal` -- a LIVE measurement against the real `odyssey.mctx.org` portal, driving the SAME `run_pool`/`source_builder` seam the modeled arms use. This is SUPPLEMENTARY evidence on top of 03-09's modeled-replay artifact, which alone closes ROADMAP Success Criterion #4.
- **Run date:** 20260728T001126Z
- **Workers:** 8
- **Item count:** 8
- **Measured passes:** 2 (plus 1 discarded warmup)
- **Declared request budget:** 48 requests
- **Pass criterion:** no threshold applies -- the live portal is an uncontrolled third-party target, so this run is supplementary evidence only, never a pass/fail measurement; the 2.0x floor stays modeled-only

| Arm | Workers | Item Count | Median | Min-Max |
|---|---|---|---|---|
| independent | 8 | 8 | 22.580s | 19.967s-25.193s |
| shared | 8 | 8 | 17.452s | 16.293s-18.611s |

**Speedup (shared_median / independent_median): 0.77x -- no pass/fail verdict; see pass criterion above.**
