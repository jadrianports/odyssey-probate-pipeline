"""Tests for `src/replay/keys.py` and `src/replay/capture.py` (D-10, D-13, D-23 layer 1).

Every test here runs offline via `httpx.MockTransport`-served canned pages -- no live
network. The critical test (`test_capture_module_has_no_unsafe_write_path`) is the
negative one D-23 actually promises: not "we remembered to anonymize" but "the
alternative does not exist". It is implemented with `ast`, tracing every filesystem-write
call in `capture.py` back to `anonymize_html`, and is itself proven (in this same file)
to detect an injected raw-write violation.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import httpx
import pytest

from src.anonymize.ci_scan import scan_text
from src.replay.capture import capture_response, run_capture
from src.replay.keys import SEMANTIC_FIELDS, semantic_key

CAPTURE_MODULE_PATH = Path(__file__).resolve().parents[1] / "src" / "replay" / "capture.py"

_SAFE_CALL_NAMES = {"anonymize_html", "dumps"}

_DETAIL_HTML_TEMPLATE = """<html>
<body>
<table>
  <tr><th class="ssTableHeaderLabel">Date Filed:</th><td><b>06/01/2026</b></td></tr>
  <tr>
    <th class="ssTableHeader" id="PIr01">Applicant</th>
    <th class="ssTableHeader" id="PIr11">{name}</th>
    <td></td>
    <td></td>
    <td></td>
  </tr>
  <tr><td>{address}</td></tr>
</table>
</body>
</html>
"""

_SEARCH_FORM_HTML = """<html>
<body>
<form>
<input type="hidden" name="__VIEWSTATE" value="{viewstate}" />
<input type="hidden" name="__EVENTVALIDATION" value="EVAL-ABC" />
<input type="hidden" name="__VIEWSTATEGENERATOR" value="GEN-1" />
<input type="text" name="DateFiledOnAfter" value="" />
<input type="text" name="DateFiledOnBefore" value="" />
<select name="SortBy"><option value="1" selected>Filed Date</option></select>
</form>
</body>
</html>
"""


# --------------------------------------------------------------------------------
# semantic_key behavior (Task 1 <behavior>)
# --------------------------------------------------------------------------------


def _search_request(viewstate: str = "VS-1", date_after: str = "06/01/2026") -> httpx.Request:
    return httpx.Request(
        "POST",
        "https://odyssey.mctx.org/County/Search.aspx?ID=200",
        data={
            "__VIEWSTATE": viewstate,
            "__EVENTVALIDATION": "EVAL-ABC",
            "__VIEWSTATEGENERATOR": "GEN-1",
            "SearchBy": "6",
            "SearchType": "CASE",
            "SearchMode": "FILED",
            "DateFiledOnAfter": date_after,
            "DateFiledOnBefore": "06/30/2026",
            "NodeID": "100,105,110,120,130,140,150,160,180",
        },
    )


def test_semantic_key_excludes_viewstate_fields():
    assert "__VIEWSTATE" not in SEMANTIC_FIELDS
    assert "__EVENTVALIDATION" not in SEMANTIC_FIELDS
    assert "__VIEWSTATEGENERATOR" not in SEMANTIC_FIELDS
    _, _, fields = semantic_key(_search_request())
    field_names = {name for name, _ in fields}
    assert "__VIEWSTATE" not in field_names
    assert "__EVENTVALIDATION" not in field_names
    assert "__VIEWSTATEGENERATOR" not in field_names


def test_semantic_key_equal_when_only_viewstate_differs():
    key_a = semantic_key(_search_request(viewstate="VS-1"))
    key_b = semantic_key(_search_request(viewstate="VS-2-DIFFERENT"))
    assert key_a == key_b


def test_semantic_key_differs_when_date_filed_on_after_differs():
    key_a = semantic_key(_search_request(date_after="06/01/2026"))
    key_b = semantic_key(_search_request(date_after="06/15/2026"))
    assert key_a != key_b


def test_semantic_key_for_detail_get_keys_on_case_id():
    request_a = httpx.Request(
        "GET", "https://odyssey.mctx.org/County/CaseDetail.aspx?CaseID=1111111"
    )
    request_b = httpx.Request(
        "GET", "https://odyssey.mctx.org/County/CaseDetail.aspx?CaseID=2222222"
    )
    key_a = semantic_key(request_a)
    key_b = semantic_key(request_b)
    assert key_a != key_b
    assert ("CaseID", "1111111") in key_a[2]
    assert ("CaseID", "2222222") in key_b[2]


def test_semantic_key_stable_across_calls():
    request = _search_request()
    assert semantic_key(request) == semantic_key(request)
    # A fresh, independently-constructed request with identical semantic content
    # must yield an identical key -- this is what "stable across processes" means
    # in practice for a single-process test (a second process would re-import this
    # module and re-run the same pure function over the same input).
    assert semantic_key(request) == semantic_key(_search_request(viewstate="VS-1"))


# --------------------------------------------------------------------------------
# capture_response behavior (Task 1 <behavior>)
# --------------------------------------------------------------------------------


def test_capture_response_writes_anonymized_html_not_raw_text(tmp_path):
    real_name = "MCFADDEN, GARSTON"  # not present in any anonymizer pool entry
    request = httpx.Request(
        "GET", "https://odyssey.mctx.org/County/CaseDetail.aspx?CaseID=9999999"
    )
    html = _DETAIL_HTML_TEMPLATE.format(name=real_name, address="1 UNPOOLED WAY, NOWHERE TX 00000")
    response = httpx.Response(200, request=request, text=html)

    path = capture_response(request, response, out_dir=tmp_path)

    written = path.read_text(encoding="utf-8")
    assert "MCFADDEN" not in written
    assert "GARSTON" not in written
    assert "UNPOOLED" not in written


def test_capture_response_output_passes_ci_scan(tmp_path):
    real_name = "MCFADDEN, GARSTON"
    request = httpx.Request(
        "GET", "https://odyssey.mctx.org/County/CaseDetail.aspx?CaseID=9999998"
    )
    html = _DETAIL_HTML_TEMPLATE.format(name=real_name, address="1 UNPOOLED WAY, NOWHERE TX 00000")
    response = httpx.Response(200, request=request, text=html)

    path = capture_response(request, response, out_dir=tmp_path)

    findings = scan_text(path.read_text(encoding="utf-8"), source=str(path))
    assert findings == []


def test_capture_response_writes_sidecar_with_served_viewstate(tmp_path):
    request = _search_request(viewstate="REAL-VIEWSTATE-BLOB")
    response = httpx.Response(200, request=request, text=_SEARCH_FORM_HTML.format(viewstate="REAL-VIEWSTATE-BLOB"))

    html_path = capture_response(request, response, out_dir=tmp_path)
    sidecar_path = html_path.with_suffix(".json")

    assert sidecar_path.exists()
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert sidecar["served_viewstate"] == "REAL-VIEWSTATE-BLOB"
    assert "semantic_key" in sidecar
    assert "captured_at" in sidecar
    assert "request_url" in sidecar
    assert "__VIEWSTATE" not in json.dumps(sidecar["semantic_key"])


def test_capture_response_deterministic_html_across_two_calls(tmp_path):
    request = _search_request(viewstate="REAL-VIEWSTATE-BLOB")
    html = _SEARCH_FORM_HTML.format(viewstate="REAL-VIEWSTATE-BLOB")
    response_1 = httpx.Response(200, request=request, text=html)
    response_2 = httpx.Response(200, request=request, text=html)

    path_1 = capture_response(request, response_1, out_dir=tmp_path)
    content_1 = path_1.read_text(encoding="utf-8")

    path_2 = capture_response(request, response_2, out_dir=tmp_path)
    content_2 = path_2.read_text(encoding="utf-8")

    assert path_1 == path_2
    assert content_1 == content_2


def test_capture_response_derives_filenames_by_prefix(tmp_path):
    search_request = _search_request()
    search_response = httpx.Response(
        200, request=search_request, text=_SEARCH_FORM_HTML.format(viewstate="VS-1")
    )
    detail_request = httpx.Request(
        "GET", "https://odyssey.mctx.org/County/CaseDetail.aspx?CaseID=1234567"
    )
    detail_response = httpx.Response(
        200,
        request=detail_request,
        text=_DETAIL_HTML_TEMPLATE.format(name="MCFADDEN, GARSTON", address=""),
    )
    node_request = httpx.Request(
        "POST",
        "https://odyssey.mctx.org/County/Search.aspx?ID=200",
        data={"NodeID": "100,105,110,120,130,140,150,160,180", "NodeDesc": "All County Courts"},
    )
    node_response = httpx.Response(200, request=node_request, text=_SEARCH_FORM_HTML.format(viewstate="VS-1"))
    session_request = httpx.Request("GET", "https://odyssey.mctx.org/County/Search.aspx?ID=200")
    session_response = httpx.Response(200, request=session_request, text="<html></html>")

    search_path = capture_response(search_request, search_response, out_dir=tmp_path)
    detail_path = capture_response(detail_request, detail_response, out_dir=tmp_path)
    node_path = capture_response(node_request, node_response, out_dir=tmp_path)
    session_path = capture_response(session_request, session_response, out_dir=tmp_path)

    assert search_path.name.startswith("search_")
    assert detail_path.name.startswith("detail_")
    assert node_path.name.startswith("nodeselect_")
    assert session_path.name.startswith("session_")


# --------------------------------------------------------------------------------
# run_capture wiring (offline, via a MockTransport-backed httpx.Client)
# --------------------------------------------------------------------------------


def test_run_capture_writes_one_fixture_per_step_offline(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("CaseDetail.aspx"):
            return httpx.Response(
                200,
                request=request,
                text=_DETAIL_HTML_TEMPLATE.format(name="MCFADDEN, GARSTON", address=""),
            )
        return httpx.Response(200, request=request, text=_SEARCH_FORM_HTML.format(viewstate="VS-1"))

    transport = httpx.MockTransport(handler)
    client = httpx.Client(transport=transport, follow_redirects=True)

    captured = run_capture(
        case_ids=["1111111", "2222222"],
        extra_cases=[],
        out_dir=tmp_path,
        client=client,
        throttle=_NoopThrottle(),
    )

    # session GET + node POST + within-cap search POST + wide-range search POST
    # + one detail GET per case id
    assert len(captured) == 4 + 2
    for path in captured:
        assert path.exists()
        assert path.parent == tmp_path


class _NoopThrottle:
    def acquire(self, host_key: str) -> None:  # pragma: no cover - trivial
        del host_key


def test_run_capture_gives_each_extra_case_its_own_search_and_fetch(tmp_path):
    """A pinned CaseID outside the primary date window gets its own separate
    search POST (its own date_range) immediately followed by its own detail GET --
    see `_load_benchmark_additions`'s docstring for why a shared search context
    cannot cover both windows at once (measured against the live portal, Plan 07).
    """
    requests_seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("CaseDetail.aspx"):
            requests_seen.append(("detail", dict(request.url.params)))
            return httpx.Response(
                200,
                request=request,
                text=_DETAIL_HTML_TEMPLATE.format(name="MCFADDEN, GARSTON", address=""),
            )
        request.read()
        from urllib.parse import parse_qsl

        body_fields = dict(parse_qsl(request.content.decode("utf-8"), keep_blank_values=True))
        if "SearchBy" in body_fields:
            requests_seen.append(("search", body_fields))
        return httpx.Response(200, request=request, text=_SEARCH_FORM_HTML.format(viewstate="VS-1"))

    transport = httpx.MockTransport(handler)
    client = httpx.Client(transport=transport, follow_redirects=True)

    captured = run_capture(
        case_ids=["1111111"],
        extra_cases=[{"case_id": "9999999", "date_from": "01/01/2020", "date_to": "01/31/2020"}],
        out_dir=tmp_path,
        client=client,
        throttle=_NoopThrottle(),
    )

    # session GET + node POST + primary search POST + primary detail GET
    # + extra node POST + extra search POST + extra detail GET + wide-range search POST
    assert len(captured) == 8

    search_calls = [fields for kind, fields in requests_seen if kind == "search"]
    detail_calls = [fields for kind, fields in requests_seen if kind == "detail"]
    assert len(search_calls) == 3  # primary, extra, wide-range
    assert any(f.get("DateFiledOnAfter") == "01/01/2020" for f in search_calls)
    assert any(f.get("CaseID") == "9999999" for f in detail_calls)
    assert any(f.get("CaseID") == "1111111" for f in detail_calls)


def test_load_benchmark_additions_returns_empty_list_when_no_additions_key(tmp_path, monkeypatch):
    fixture_path = tmp_path / "benchmark_caseids.json"
    fixture_path.write_text(json.dumps({"case_ids": ["1"]}), encoding="utf-8")
    monkeypatch.setattr("src.replay.capture.DEFAULT_CASEIDS_PATH", fixture_path)
    from src.replay.capture import _load_benchmark_additions

    assert _load_benchmark_additions() == []


# --------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------


def test_cli_help_exits_zero_and_documents_refresh_as_manual_vpn_only(capsys):
    from src.replay.capture import build_arg_parser

    parser = build_arg_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--help"])
    assert exc_info.value.code == 0
    out = capsys.readouterr().out
    assert "--refresh" in out
    assert "manual" in out.lower()
    assert "vpn" in out.lower()


# --------------------------------------------------------------------------------
# The AST-based "no raw-write path exists" proof (D-23 layer 1)
# --------------------------------------------------------------------------------


def _resolve_call_name(expr: ast.expr, assigns: dict[str, ast.expr]) -> str | None:
    """Follow a chain of `Name -> assignment` lookups to the underlying `ast.Call`
    (if any) that ultimately produced `expr`'s value, and return its function name.
    """
    seen: set[str] = set()
    current = expr
    while isinstance(current, ast.Name):
        if current.id in seen or current.id not in assigns:
            return None
        seen.add(current.id)
        current = assigns[current.id]
    if isinstance(current, ast.Call):
        func = current.func
        if isinstance(func, ast.Name):
            return func.id
        if isinstance(func, ast.Attribute):
            return func.attr
    return None


def find_unsafe_writes(source: str) -> list[tuple[int, str]]:
    """Return `(lineno, reason)` for every filesystem-write call (`open(...)` in a
    write mode, `.write_text(...)`, `.write_bytes(...)`) whose first argument does
    not trace back to a call to `anonymize_html` or `json.dumps`.

    This is the mechanical form of D-23's structural guarantee: not "does the code
    call anonymize_html somewhere" but "does *this specific write call's data* come
    from anonymize_html (or, for non-HTML metadata, json.dumps)".
    """
    tree = ast.parse(source)
    violations: list[tuple[int, str]] = []

    for func in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        assigns: dict[str, ast.expr] = {}
        for node in ast.walk(func):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        assigns[target.id] = node.value

        for node in ast.walk(func):
            if not isinstance(node, ast.Call):
                continue

            is_write = False
            if isinstance(node.func, ast.Attribute) and node.func.attr in (
                "write_text",
                "write_bytes",
            ):
                is_write = True
            elif isinstance(node.func, ast.Name) and node.func.id == "open":
                mode_arg: ast.expr | None = None
                if len(node.args) >= 2:
                    mode_arg = node.args[1]
                else:
                    for kw in node.keywords:
                        if kw.arg == "mode":
                            mode_arg = kw.value
                mode_str = (
                    mode_arg.value
                    if isinstance(mode_arg, ast.Constant) and isinstance(mode_arg.value, str)
                    else ""
                )
                if "w" in mode_str or "a" in mode_str or "x" in mode_str:
                    is_write = True

            if not is_write or not node.args:
                continue

            call_name = _resolve_call_name(node.args[0], assigns)
            if call_name not in _SAFE_CALL_NAMES:
                violations.append(
                    (
                        node.lineno,
                        "write call's data does not trace to anonymize_html/json.dumps "
                        f"(resolved: {call_name!r})",
                    )
                )

    return violations


def test_capture_module_has_no_unsafe_write_path():
    source = CAPTURE_MODULE_PATH.read_text(encoding="utf-8")
    violations = find_unsafe_writes(source)
    assert violations == [], f"Unsafe write path(s) found in capture.py: {violations}"


def test_ast_checker_detects_an_injected_raw_write_violation():
    bad_source = """
from pathlib import Path

def write_fixture(html, path):
    Path(path).write_text(html)
"""
    violations = find_unsafe_writes(bad_source)
    assert violations, "checker failed to detect an injected raw-write violation"


def test_capture_module_declares_no_raw_write_function():
    source = CAPTURE_MODULE_PATH.read_text(encoding="utf-8")
    assert "def write_fixture(" not in source
    assert "raw=True" not in source
