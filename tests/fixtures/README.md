# Fixture set

This directory holds every fixture the offline test suite (and Phase 6's
no-VPN compose default, OPS-02) runs against. Two independent things are true
about it, and both matter more than they might look at first glance.

## These are dated snapshots, not a live contract

Every fixture under `happy_path/` and the real-derived fixtures under
`scenarios/` were captured from `odyssey.mctx.org` on **2026-07-17**, via
`python -m src.replay.capture --refresh` (D-13). They are a snapshot of what
the portal returned that day -- not a currently-verified guarantee of what it
returns today. If the portal's markup drifts, this fixture set does not
notice until someone re-runs the capture.

**Re-recording:** connect the US VPN, then run:

```
python -m src.replay.capture --refresh
```

This re-fetches the session, node-select, within-cap search, one detail page
per pinned CaseID (`benchmark_caseids.json`), any CaseID listed in that file's
`additions` (each gets its own separate search context -- see
`src/replay/capture.py`'s `run_capture` docstring for why), and a wide-range
search that deliberately hits the portal's 200-row truncation cap. Every
fixture is anonymized in memory before the first `write()` call (D-23 layer
1) -- see `src/replay/capture.py`'s module docstring.

**Accepted limitation, recorded rather than engineered away (D-13):** CI runs
offline against this committed snapshot and stays green even if the live
portal has since changed shape. Only the author has portal access
(`odyssey.mctx.org` is source-IP filtered; datacenter egress, including CI
runners, is filtered), so no CI job can re-record without a proxy credential
-- real infrastructure this portfolio project deliberately does not build.
The parse-failure rate (API-10, Phase 4) is the compensating control: it
catches drift on the next live run, not on the next CI run.

## These fixtures are linkable, not unlinkable

The anonymizer (`src/anonymize/anonymizer.py`, D-20) scrubs every
person-identifying value -- party names, the case-caption heading ("Estate of"
plus the decedent name), street addresses, attorney names/phones, dates of
death and birth --
and replaces each with a deterministic synthetic value drawn from a public,
committed pool (`src/anonymize/pools.py`). It deliberately **keeps** case
numbers, CaseIDs, filing dates, case types, and case statuses: they carry no
personal detail, and the parser's own tests need real ones (the `-P` probate
filter keys off the real case-number format; the pinned benchmark CaseID list
depends on real CaseIDs resolving against the live portal).

That tradeoff has a consequence worth stating plainly: **because CaseIDs are
retained, these fixtures remain linkable.** Anyone with portal access can take
a retained CaseID from this repo and fetch the real, unredacted case record
from `odyssey.mctx.org` directly. This is a "don't republish PII" measure, not
an "unlinkable" one -- defensible for public-record court data, but a
materially weaker privacy property than "these names can never be connected
back to a real person." Say it here plainly rather than implying a stronger
guarantee than actually exists; Phase 6's top-level README repeats this note
for anyone who only reads that file.

## Layout

- `happy_path/` -- stateless, semantic-keyed fixtures (D-10): one fixture per
  distinct `(method, url, whitelisted fields)` key, covering the session GET,
  the node-select POST, the within-cap Date-Filed search, a wide-range search
  that hits the 200-row truncation cap (the portal does not paginate this
  search type at all -- see `src/replay/keys.py`'s module docstring), and one
  detail page per CaseID in `benchmark_caseids.json`. Each `.html` has a
  `.json` sidecar recording its semantic key, the `__VIEWSTATE` the portal
  actually served (for Plan 08's separate echo assertion -- the key itself
  deliberately excludes `__VIEWSTATE`), the capture timestamp, and the request
  URL.
- `scenarios/` -- scripted, **separate** fixtures for TRAN-07's three error
  codes (D-12): a stateless key cannot return two different responses for the
  same request, so failure modes live here instead, declared in
  `manifest.json`. See that file for the auth-expired, parser-drift, blocked,
  and session-expiry-then-success entries.
- `synthetic/` -- Plan 04's hand-authored, PII-free-by-construction fixtures
  that make the parser buildable and testable before any live capture exists.
  `tests/test_real_fixture_parity.py` (Plan 07) is the honest check behind
  these: it runs the same parser over the real fixtures in `happy_path/`.
- `benchmark_caseids.json` -- the pinned CaseID list (D-04), loaded by
  `src/bench/caseids.py`. Its `additions` list documents any CaseID added
  after the initial pin, and why.

## Verifying this tree is clean

```
python -m src.anonymize.ci_scan tests/fixtures/
```

Exits 0 with zero findings, tree-wide. This is D-23's second, defense-in-depth
layer -- the primary guarantee is that `src/replay/capture.py` has no code
path that can write raw HTML to disk in the first place (see that module's
docstring).
