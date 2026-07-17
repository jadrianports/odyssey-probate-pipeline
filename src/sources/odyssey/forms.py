"""Browser-grade ASP.NET WebForms serializer (TRAN-03).

Lifted verbatim from `.planning/spikes/spike_httpx.py` lines 44-56 (identical
to `.planning/spikes/spike_detail.py` lines 26-39 — this module is the single
home for both). A browser submitting this form would send exactly these
fields; the serializer must replicate that behavior precisely, because the
portal is unforgiving about deviations:

1. `input[name]` — for `radio`/`checkbox`, include only when the element
   `has_attr("checked")`, using its `value` or `"on"` when no `value`
   attribute is present; skip `submit` entirely; otherwise (plain text/hidden
   inputs) include with `value` defaulting to `""` when absent. This is what
   echoes `__VIEWSTATE` / `__EVENTVALIDATION` / `__VIEWSTATEGENERATOR` back
   verbatim — they are opaque ASP.NET state blobs and must never be
   synthesized, mutated, or re-encoded.
2. `select[name]` — take `option[selected]` if present, else the first
   `option`, using its `value`. Do NOT skip `<select>` elements: `SortBy`
   lives in one, not an `<input>`, and omitting it produced a silent HTTP 500
   in the spike's own debugging history (`spike_httpx.py` line 52's inline
   comment records the gotcha in those words).
3. An empty form (no matching inputs/selects) yields `{}` rather than
   raising — this is a valid, if unusual, page state.

Callers are responsible for parser choice: `serialize_form` takes an
already-constructed `BeautifulSoup` object, and every construction site in
this phase must use the `lxml` backend, never the pure-Python stdlib one
(CLAUDE.md's "What NOT to Use" forbids the stdlib backend for production
runs; the spikes use it only because they predate the lxml decision).
"""

from __future__ import annotations

from bs4 import BeautifulSoup


def serialize_form(soup: BeautifulSoup) -> dict[str, str]:
    """Serialize a parsed HTML form the way a browser would submit it.

    Returns a flat dict of field name -> string value, covering hidden/text
    inputs (verbatim), checked radios/checkboxes only, and every `<select>`'s
    selected (or first) option. Submit inputs are excluded. An empty form
    yields `{}`, never raises.
    """
    form: dict[str, str] = {}
    for i in soup.select("input[name]"):
        input_type = (i.get("type") or "text").lower()
        if input_type in ("radio", "checkbox"):
            if i.has_attr("checked"):
                form[i["name"]] = i.get("value", "on")
        elif input_type != "submit":
            form[i["name"]] = i.get("value", "")
    for s in soup.select("select[name]"):
        opt = s.select_one("option[selected]") or s.select_one("option")
        if opt is not None:
            form[s["name"]] = opt.get("value", opt.get_text(strip=True))
    return form
