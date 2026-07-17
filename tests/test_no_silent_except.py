"""Static gate enforcing ROADMAP Phase 1 Success Criterion 5 over src/.

`grep -c 'except Exception: pass'` returning zero over `src/` is the literal
criterion this gate encodes. A second, stricter AST-based assertion also
rejects any `except` clause naming bare `Exception` as its only caught type
(Pitfall 1: a generic `except Exception as e: raise SomeError(e)` is
functionally identical to swallowing — it logs nothing structured and
distinguishes nothing). This gate runs against `src/` only and must keep
passing as every later plan adds files to `src/`.
"""

import ast
import re
from pathlib import Path

SRC_ROOT = Path(__file__).parent.parent / "src"

# planner-discipline-allow: except Exception: pass
SWALLOW_PATTERN = re.compile(r"except\s+Exception\s*:\s*pass")

COMMENT_LINE = re.compile(r"^\s*#")


def _iter_src_files():
    return sorted(SRC_ROOT.rglob("*.py"))


def _strip_comment_lines(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not COMMENT_LINE.match(line))


def test_no_bare_swallow_and_continue_idiom_in_src():
    offenders = []
    for path in _iter_src_files():
        stripped = _strip_comment_lines(path.read_text(encoding="utf-8"))
        if SWALLOW_PATTERN.search(stripped):
            offenders.append(str(path))
    assert offenders == [], f"bare 'except Exception: pass' found in: {offenders}"


def _is_bare_exception_only(type_node: ast.expr | None) -> bool:
    return isinstance(type_node, ast.Name) and type_node.id == "Exception"


def test_no_bare_exception_only_except_handler_in_src():
    offenders = []
    for path in _iter_src_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and _is_bare_exception_only(node.type):
                offenders.append(f"{path}:{node.lineno}")
    assert offenders == [], f"'except Exception' (only) handler found in: {offenders}"
