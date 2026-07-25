"""Static gate enforcing SSEH-01/D-24: no credential ever travels as a URL
query parameter, anywhere in `src/` or `frontend/src/`.

Three checks:
1. No `token=`/`access_token=` query-parameter CONSTRUCTION under `src/` or
   `frontend/src/` (regex text scan, comment-stripped, mirrors
   `test_no_silent_except.py`'s `SWALLOW_PATTERN` approach).
2. `get_current_user_from_query` -- the retired query-param auth dependency
   (D-22) -- no longer exists anywhere in `src/api/deps.py`'s text. This is
   a whole-file substring check by design: the point is that the NAME is
   gone, not merely that the callable is gone, so a leftover docstring
   reference is a failure too.
3. The `job_events` route signature in `src/api/sse.py` carries no `token`
   parameter (AST-inspects the function def; the frontend half of check 1
   stays regex-based since TypeScript has no `ast` module available here).

`frontend/nginx.conf` is exempt from this scan BY CONSTRUCTION -- it lives
outside both `SRC_ROOT` and `FRONTEND_SRC_ROOT`, not via an allowlist entry
that could drift (D-24/D-23). Its own `map`/`log_format` redaction
mechanism is a deliberate, KEPT defense-in-depth backstop against a future
regression (D-23), not an oversight this gate needs to know about.
"""

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
SRC_ROOT = REPO_ROOT / "src"
FRONTEND_SRC_ROOT = REPO_ROOT / "frontend" / "src"

QUERY_TOKEN_PATTERN = re.compile(r"[?&](token|access_token)=")
COMMENT_LINE = re.compile(r"^\s*[#/]")  # Python "#" or JS/TS "//" line comments

DEPS_PATH = SRC_ROOT / "api" / "deps.py"
SSE_PATH = SRC_ROOT / "api" / "sse.py"
RETIRED_SYMBOL = "get_current_user_from_query"


def _iter_py_files():
    return sorted(SRC_ROOT.rglob("*.py"))


def _iter_ts_files():
    return sorted(FRONTEND_SRC_ROOT.rglob("*.ts")) + sorted(FRONTEND_SRC_ROOT.rglob("*.tsx"))


def _strip_comment_lines(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not COMMENT_LINE.match(line))


def test_no_query_param_credential_construction():
    offenders = []
    for path in list(_iter_py_files()) + list(_iter_ts_files()):
        stripped = _strip_comment_lines(path.read_text(encoding="utf-8"))
        if QUERY_TOKEN_PATTERN.search(stripped):
            offenders.append(str(path))
    assert offenders == [], f"query-param credential construction found in: {offenders}"


def test_get_current_user_from_query_deleted():
    deps_text = DEPS_PATH.read_text(encoding="utf-8")
    assert RETIRED_SYMBOL not in deps_text, (
        f"{RETIRED_SYMBOL!r} must not appear anywhere in {DEPS_PATH} (D-22) -- "
        "this is a whole-file text check, so even a stray docstring or "
        "comment reference is a failure."
    )


def test_job_events_route_takes_no_token_param():
    tree = ast.parse(SSE_PATH.read_text(encoding="utf-8"), filename=str(SSE_PATH))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "job_events":
            arg_names = {a.arg for a in node.args.args}
            assert "token" not in arg_names, (
                f"job_events must carry no 'token' parameter (D-22); found args: {arg_names}"
            )
            return
    raise AssertionError(f"job_events route function not found in {SSE_PATH}")
