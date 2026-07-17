"""Synthetic PII replacement pools + the deterministic salted selector (D-21, FIX-01/02).

**Why a hand-written pool, not Faker.** CONTEXT.md's "Claude's Discretion" section
explicitly leaves "synthetic name/address pool contents" to the planner, and D-21 only
requires determinism plus a committed salt — not a specific generator. RESEARCH.md's own
package-legitimacy audit flags Faker as the phase's one genuinely optional dependency,
the only one it recommends gating behind a `checkpoint:human-verify` if selected. A
15-20 entry hand-written pool is more than enough for this project's fixture set, and
choosing it removes that dependency (and its gate) entirely rather than routing around it.

**Why the salt is safe to commit in the clear.** `SALT` below is public, on purpose. It
does not protect a secret mapping — there is no secret mapping. `pick()` hashes
`SALT + real_value` and uses the digest only to select an index into a small, fixed,
already-public pool of fake names. There is nothing to "reverse": knowing the salt and
the pool tells you nothing about which real value produced a given synthetic one,
because the pool has far fewer entries than there are possible real values (many real
values collide on the same synthetic one), and the mapping is one-way (index selection,
not encryption). What WOULD be a leak is a real-value -> fake-value lookup table --
that actually maps names to names. That table doesn't exist and is deliberately never
built: this module holds a salt and a set of tuples, nothing else. This is why the
rejected alternative (D-21) was a gitignored real->fake mapping table -- exactly that
kind of file, sitting in a public repo's working tree, one `git add -A` away from being
the leak this whole design exists to prevent.

**Determinism, not secrecy, is the point of the salt.** It exists so `pick()` is stable
across processes and re-runs (Python's builtin hash function is salted per-process by
default and would silently break `capture --refresh`'s "same person -> same fake person"
guarantee -- see `pick()`'s docstring). Generated once via `secrets.token_hex(16)` and
pasted below as a literal; it never changes without deliberately re-mapping every
committed fixture.
"""

from __future__ import annotations

import hashlib

# Generated once via `secrets.token_hex(16)`, committed as a literal per D-21.
# Public by design -- see module docstring "Why the salt is safe to commit in the clear."
SALT = "92c18a8eca9be17a7b4ec65aab41c2f5"

# Surnames: includes at least one hyphenated entry (PEMBERTON-VANCE) and at least one
# multi-word entry (VAN DER BERG) so anonymizer.py's shape-preserving substitution has a
# same-shape synthetic target available for a real hyphenated or multi-word surname.
SURNAMES: tuple[str, ...] = (
    "ASHWORTH",
    "BRANNIGAN",
    "CROSSFIELD",
    "DUNMORE",
    "ELDRIDGE",
    "FAIRWEATHER",
    "GARRISON",
    "HOLLISTER",
    "IVERSEN",
    "JENNINGS",
    "KINGSLEY",
    "LOCKHART",
    "MERIWETHER",
    "NORTHRIDGE",
    "OAKES",
    "PEMBERTON-VANCE",
    "VAN DER BERG",
)

GIVEN_NAMES: tuple[str, ...] = (
    "AUGUSTINE",
    "BRENNA",
    "CASSIUS",
    "DELPHINE",
    "EZRA",
    "FIONNUALA",
    "GRETCHEN",
    "HARLOW",
    "IMOGEN",
    "JOSEPHINE",
    "KIERAN",
    "LORELEI",
    "MARCELLUS",
    "NADIA",
    "OSWALD",
)

MIDDLE_NAMES: tuple[str, ...] = (
    "ALDER",
    "BEAUMONT",
    "CASPIAN",
    "DASHIELL",
    "EVERLY",
    "FAIRFAX",
    "GRAYSON",
    "HAWTHORNE",
    "INIGO",
    "JUNIPER",
)

STREETS: tuple[str, ...] = (
    "1420 WHISPERING PINE LN",
    "2288 COBBLESTONE CT",
    "375 MAGNOLIA HOLLOW DR",
    "906 SILVERLEAF WAY",
    "1152 CHESTNUT RIDGE RD",
    "64 HARBOR MIST AVE",
    "2039 QUAIL RUN BLVD",
    "811 TIMBERWOLF TRL",
    "1499 CLEARWATER PT",
    "230 FOXGLOVE PATH",
    "1785 SUNSTONE CIR",
    "92 MEADOWLARK XING",
    "1330 IRONBARK ST",
    "560 WILLOWBROOK TER",
    "1904 STARLING CRSG",
)

CITIES: tuple[str, ...] = (
    "PORT ASHDOWN",
    "LAKE BRAMBLEWOOD",
    "NEW CALDER",
    "SILVERBROOK",
    "FAIRHOLLOW",
    "MISTY GLEN",
    "STONE HARBOR",
    "CEDAR HOLLOW",
    "BLUEBONNET FALLS",
    "IRONWOOD CROSSING",
)

STATES: tuple[str, ...] = ("TX", "OK", "LA", "AR", "NM")

# All Montgomery-shaped (77xxx) or otherwise non-leading-zero TX ZIPs, by design (DATA-08
# D-04: "real Montgomery data is 77xxx ZIPs ... zero cells fire on real/anonymized
# fixtures"). A prior revision of this pool included two non-Montgomery, leading-zero
# entries (06510, 08540) "for diversity" -- that broke the D-04 assumption for this
# specific anonymized fixture set, since `harden_cell(is_zip_field=True)` (DATA-09,
# correctly) escapes a leading-zero ZIP but legacy's DATA-08 golden never does. Leading-
# zero-ZIP hardening itself stays proven independently by `tests/test_csv_hardening.py`'s
# own adversarial literal ("00501"), which does not read from this pool.
ZIPS: tuple[str, ...] = (
    "77301",
    "77304",
    "77316",
    "77354",
    "77380",
    "77385",
    "77302",
    "77386",
    "78701",
    "75201",
)

# All in the 555-01xx reserved fictional range (the North American convention for
# "definitely not a real subscriber line") -- this is what lets the CI scan (Task 3)
# distinguish real from synthetic phones by a clean structural range check rather than
# an ever-growing allowlist of specific numbers.
PHONES: tuple[str, ...] = tuple(f"555-01{n:02d}" for n in range(20))


def pick(pool: tuple[str, ...], real_value: str) -> str:
    """Deterministically select a pool entry for `real_value` -- same input, same output,
    across every process and every run, given the committed `SALT`.

    Returns `""` for an empty or whitespace-only `real_value`: an absent field is real
    data (D-16's three-valued model), not something to synthesize a fake value for.

    Case is normalized (`.strip().upper()`) before hashing so `SMITH` and `Smith` map to
    the same synthetic surname -- the portal is inconsistent about casing, and a
    case-sensitive map would produce two different fake people for one real person,
    breaking D-21's cross-fixture determinism.

    Deliberately does NOT use Python's builtin `hash` function: CPython salts it per
    process by default (`PYTHONHASHSEED`), so the same input would map to a different
    pool entry on every run -- silently defeating `capture --refresh`'s "same person ->
    same fake person" guarantee. `hashlib.sha256` is unsalted-by-process and stable.
    """
    if not real_value or not real_value.strip():
        return ""
    normalized = real_value.strip().upper()
    digest = hashlib.sha256((SALT + normalized).encode("utf-8")).hexdigest()
    index = int(digest, 16) % len(pool)
    return pool[index]
