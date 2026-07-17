"""Surgical leading-apostrophe CSV hardening (DATA-09, D-04/D-05, T-02-02/T-02-09).

One policy neutralizes both threats with a single, surgical, danger-predicate-
gated transform:

- CSV formula injection (CWE-1236): a cell whose first character is a
  formula-trigger character (`=`, `+`, `-`, `@`) is interpreted as a formula
  by a spreadsheet application on open. Prefixing a leading apostrophe forces
  the cell to be read as literal text (OWASP's documented standard
  mitigation).
- Excel numeric type-mangling: a leading-zero all-digit string in a
  ZIP-shaped column (e.g. a Connecticut/New Jersey ZIP like `06510`) is
  silently coerced to a number and loses its leading zero on open. The same
  leading-apostrophe prefix forces the cell to stay text.

Danger-predicate-gated means the transform only fires on cells that actually
match one of the two shapes above -- never a blanket transform over every
cell (D-04). This keeps DATA-08's byte-parity and DATA-09's hardening from
colliding: a cell that doesn't match either shape passes through unchanged.
"""

from __future__ import annotations

_FORMULA_LEAD_CHARS = ("=", "+", "-", "@")


def harden_cell(value: str, *, is_zip_field: bool = False) -> str:
    """Prefix a leading apostrophe iff `value` matches the danger predicate.

    Danger predicate: `value` starts with a formula-trigger character, OR
    (for a designated ZIP-shaped column, `is_zip_field=True`) `value` is a
    leading-zero all-digit string. Any other value -- including an empty
    string -- is returned unchanged.
    """
    if not value:
        return value
    if value[0] in _FORMULA_LEAD_CHARS:
        return "'" + value
    if is_zip_field and value[0] == "0" and value.isdigit():
        return "'" + value
    return value
