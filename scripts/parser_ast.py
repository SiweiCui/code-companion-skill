"""AST & structural line-locking parser for code-companion.

Identifies lines that MUST stay verbatim from file B:
1. Unchanged lines (diff `equal` blocks between A and B) that are NOT part of a
   touched logical statement
2. Module import / include statements
3. Class / method / function / definition declaration headers (and decorators)
4. Blank separator lines (preserves visual paragraph rhythm and keeps slots compact)

When a multi-line logical statement (e.g. a wrapped call, tuple/dict literal or
assignment) contains at least one changed line, the WHOLE statement joins the
replaceable slot even if some of its physical lines are diff-equal. This keeps a
companion explanation from splitting one definition into "half comment, half raw
code" fragments.

All remaining changed lines are grouped into contiguous replaceable slots with
exact line budgets, indentation metadata, enclosing symbol context, per-statement
spans, and corresponding removed lines from file A.
"""

from __future__ import annotations

import ast
import difflib
import io
import os
import re
import tokenize
from dataclasses import dataclass, field
from typing import Any


EXT_LANGUAGE_MAP: dict[str, tuple[str, str]] = {
    ".py": ("python", "#"),
    ".pyi": ("python", "#"),
    ".sh": ("shell", "#"),
    ".bash": ("shell", "#"),
    ".zsh": ("shell", "#"),
    ".rb": ("ruby", "#"),
    ".r": ("r", "#"),
    ".yaml": ("yaml", "#"),
    ".yml": ("yaml", "#"),
    ".toml": ("toml", "#"),
    ".js": ("javascript", "//"),
    ".jsx": ("javascript", "//"),
    ".mjs": ("javascript", "//"),
    ".cjs": ("javascript", "//"),
    ".ts": ("typescript", "//"),
    ".tsx": ("typescript", "//"),
    ".c": ("c", "//"),
    ".h": ("c", "//"),
    ".cc": ("cpp", "//"),
    ".cpp": ("cpp", "//"),
    ".cxx": ("cpp", "//"),
    ".hpp": ("cpp", "//"),
    ".hh": ("cpp", "//"),
    ".cu": ("cuda", "//"),
    ".cuh": ("cuda", "//"),
    ".go": ("go", "//"),
    ".rs": ("rust", "//"),
    ".java": ("java", "//"),
    ".kt": ("kotlin", "//"),
    ".kts": ("kotlin", "//"),
    ".cs": ("csharp", "//"),
    ".swift": ("swift", "//"),
    ".scala": ("scala", "//"),
    ".lua": ("lua", "--"),
    ".sql": ("sql", "--"),
}


def detect_language(path: str) -> tuple[str, str]:
    ext = os.path.splitext(path)[1].lower()
    return EXT_LANGUAGE_MAP.get(ext, ("text", "#"))


def split_lines_keep_none(text: str) -> list[str]:
    if not text:
        return []
    return text.splitlines()


def leading_whitespace(line: str) -> str:
    idx = 0
    n = len(line)
    while idx < n and line[idx] in (" ", "\t"):
        idx += 1
    return line[:idx]


_HASH_COMMENT_LANGS = {"python", "shell", "ruby", "r", "yaml", "toml"}
_DASH_COMMENT_LANGS = {"lua", "sql"}


def _python_logical_groups(source: str) -> list[tuple[int, int]]:
    """Logical lines of a Python source via tokenize (1-based inclusive)."""
    groups: list[tuple[int, int]] = []
    cur_start: int | None = None
    cur_end = 0
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            ttype = tok.type
            if ttype in (tokenize.NL, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT):
                continue
            if ttype == tokenize.ENDMARKER:
                break
            if ttype == tokenize.NEWLINE:
                if cur_start is not None:
                    groups.append((cur_start, max(cur_end, tok.start[0])))
                cur_start, cur_end = None, 0
                continue
            if cur_start is None:
                cur_start = tok.start[0]
            cur_end = max(cur_end, tok.end[0])
    except (tokenize.TokenError, IndentationError):
        return []
    if cur_start is not None:
        groups.append((cur_start, cur_end))
    return groups


def _generic_logical_groups(
    lines: list[str],
    hash_comments: bool = False,
    dash_comments: bool = False,
) -> list[tuple[int, int]]:
    """Bracket / line-continuation logical lines for non-Python sources.

    Only parentheses and square brackets continue a logical line; braces are
    treated as statement blocks (function/class bodies), so one changed line
    never swallows an entire block.
    """
    groups: list[tuple[int, int]] = []
    start: int | None = None
    depth = 0
    continued = False
    for idx, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if start is None and not stripped:
            continue
        if start is None:
            start = idx
        quote: str | None = None
        escaped = False
        i = 0
        while i < len(raw):
            ch = raw[i]
            nxt = raw[i + 1] if i + 1 < len(raw) else ""
            if quote:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == quote:
                    quote = None
            elif ch in ("'", '"', "`"):
                quote = ch
            elif ch == "/" and nxt == "/":
                break
            elif ch == "/" and nxt == "*":
                endpos = raw.find("*/", i + 2)
                if endpos == -1:
                    break
                i = endpos + 1
            elif hash_comments and ch == "#":
                break
            elif dash_comments and ch == "-" and nxt == "-":
                break
            elif ch in "([":
                depth += 1
            elif ch in ")]":
                depth = max(0, depth - 1)
            i += 1
        continued = raw.rstrip().endswith("\\")
        if depth == 0 and not continued:
            groups.append((start, idx))
            start = None
    if start is not None:
        groups.append((start, len(lines)))
    return groups


def compute_logical_line_groups(source: str, language: str) -> list[tuple[int, int]]:
    """Return (start, end) logical-statement spans for the given source."""
    lines = split_lines_keep_none(source)
    if language == "python":
        groups = _python_logical_groups(source)
        if groups:
            return groups
        return _generic_logical_groups(lines, hash_comments=True)
    return _generic_logical_groups(
        lines,
        hash_comments=language in _HASH_COMMENT_LANGS,
        dash_comments=language in _DASH_COMMENT_LANGS,
    )


def expand_to_logical_statements(
    changed_lines: set[int], logical_groups: list[tuple[int, int]]
) -> set[int]:
    """Grow changed lines so a touched logical statement is never split."""
    expanded = set(changed_lines)
    for g_start, g_end in logical_groups:
        if g_end <= g_start:
            continue
        if any(ln in changed_lines for ln in range(g_start, g_end + 1)):
            expanded.update(range(g_start, g_end + 1))
    return expanded


@dataclass
class SymbolInfo:
    kind: str  # "class" | "def" | "async def" | "fn" ...
    name: str
    qualname: str
    header_start: int  # 1-based inclusive (including decorators if any)
    sig_start: int     # 1-based inclusive (keyword line)
    header_end: int    # 1-based inclusive (line ending with `:` or `{`)
    body_end: int      # 1-based inclusive
    signature: str


@dataclass
class StructureAnalysis:
    language: str
    comment_prefix: str
    import_lines: set[int] = field(default_factory=set)
    definition_lines: set[int] = field(default_factory=set)
    symbols: list[SymbolInfo] = field(default_factory=list)
    parser_backend: str = "fallback"


def _find_python_header_end(
    tokens: list[tokenize.TokenInfo],
    sig_start_line: int,
    sig_start_col: int,
    fallback_end: int,
) -> int:
    """Locate the line number of the `:` terminating a Python def/class header."""
    started = False
    depth = 0
    for tok in tokens:
        if not started:
            if tok.start[0] > sig_start_line or (
                tok.start[0] == sig_start_line and tok.start[1] >= sig_start_col
            ):
                if tok.type == tokenize.NAME and tok.string in ("def", "async", "class"):
                    started = True
            continue

        if tok.type == tokenize.OP:
            if tok.string in ("(", "[", "{"):
                depth += 1
            elif tok.string in (")", "]", "}"):
                depth = max(0, depth - 1)
            elif tok.string == ":" and depth == 0:
                return tok.end[0]
    return fallback_end


def analyze_python(source: str) -> StructureAnalysis:
    result = StructureAnalysis(language="python", comment_prefix="#", parser_backend="python-ast")
    if not source.strip():
        return result

    lines = split_lines_keep_none(source)
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return analyze_generic(source, "python", "#")

    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except tokenize.TokenError:
        tokens = []

    def visit(node: ast.AST, parent_qual: str = "") -> None:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
            for ln in range(node.lineno, end_ln + 1):
                result.import_lines.add(ln)
            return

        # Lock `if TYPE_CHECKING:` guard header when it wraps type-only imports
        if isinstance(node, ast.If) and not node.orelse:
            test = node.test
            is_tc = (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
                isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
            )
            if is_tc and node.body and all(
                isinstance(stmt, (ast.Import, ast.ImportFrom)) for stmt in node.body
            ):
                result.import_lines.add(node.lineno)
                for stmt in node.body:
                    visit(stmt, parent_qual)
                return

        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            kind = (
                "class"
                if isinstance(node, ast.ClassDef)
                else ("async def" if isinstance(node, ast.AsyncFunctionDef) else "def")
            )
            qualname = f"{parent_qual}.{node.name}" if parent_qual else node.name

            # Lock decorators
            dec_starts: list[int] = []
            for dec in node.decorator_list:
                d_start = dec.lineno
                d_end = getattr(dec, "end_lineno", d_start) or d_start
                dec_starts.append(d_start)
                for ln in range(d_start, d_end + 1):
                    result.definition_lines.add(ln)

            header_start = min(dec_starts) if dec_starts else node.lineno
            fallback_end = node.lineno
            if node.body:
                first_body = node.body[0].lineno
                if first_body > node.lineno:
                    fallback_end = first_body - 1
            header_end = _find_python_header_end(tokens, node.lineno, node.col_offset, fallback_end)

            for ln in range(node.lineno, header_end + 1):
                result.definition_lines.add(ln)

            body_end = getattr(node, "end_lineno", header_end) or header_end
            sig_snippet = " ".join(
                lines[ln - 1].strip() for ln in range(node.lineno, min(header_end, len(lines)) + 1)
            )
            result.symbols.append(
                SymbolInfo(
                    kind=kind,
                    name=node.name,
                    qualname=qualname,
                    header_start=header_start,
                    sig_start=node.lineno,
                    header_end=header_end,
                    body_end=body_end,
                    signature=sig_snippet,
                )
            )
            for child in ast.iter_child_nodes(node):
                visit(child, qualname)
            return

        # Lock module-level `__all__ = [...]` / `__all__: ... = [...]` export declarations
        if parent_qual == "" and isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
                end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
                for ln in range(node.lineno, end_ln + 1):
                    result.import_lines.add(ln)
                return

        for child in ast.iter_child_nodes(node):
            visit(child, parent_qual)

    visit(tree)
    return result


_GENERIC_IMPORT_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "python": [re.compile(r"^\s*(from\s+\S+\s+import\b|import\b)")],
    "c": [re.compile(r"^\s*#\s*include\b")],
    "cpp": [re.compile(r"^\s*(#\s*include\b|using\s+namespace\b|import\b)")],
    "cuda": [re.compile(r"^\s*(#\s*include\b|using\s+namespace\b)")],
    "javascript": [re.compile(r"^\s*(import\b|export\s+.*\s+from\b|const\s+.*=\s*require\()")],
    "typescript": [re.compile(r"^\s*(import\b|export\s+.*\s+from\b)")],
    "go": [re.compile(r"^\s*(package\b|import\b)")],
    "rust": [re.compile(r"^\s*(use\b|extern\s+crate\b|mod\b)")],
    "java": [re.compile(r"^\s*(package\b|import\b)")],
}

_GENERIC_DEF_PATTERN = re.compile(
    r"^\s*("
    r"(?:public|private|protected|internal|static|async|export|default|abstract|virtual|inline|constexpr|__global__|__device__|__host__|template\s*<[^>]*>)\s+)*"
    r"(class|struct|interface|enum|trait|impl|namespace|def|async\s+def|fn|func|function)\s+([A-Za-z_][A-Za-z0-9_:<>,\s]*)"
)


def analyze_generic(source: str, language: str, comment_prefix: str) -> StructureAnalysis:
    """Fallback structural analyzer for non-Python languages when Tree-sitter is absent."""
    result = StructureAnalysis(
        language=language,
        comment_prefix=comment_prefix,
        parser_backend="regex-heuristic",
    )
    lines = split_lines_keep_none(source)
    import_pats = _GENERIC_IMPORT_PATTERNS.get(language, [])
    in_paren_import = False

    for idx, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if in_paren_import:
            result.import_lines.add(idx)
            if ")" in stripped:
                in_paren_import = False
            continue

        if any(p.match(raw) for p in import_pats):
            result.import_lines.add(idx)
            if "(" in stripped and ")" not in stripped:
                in_paren_import = True
            continue

        m = _GENERIC_DEF_PATTERN.match(raw)
        if m:
            kind = m.group(2)
            name = m.group(3).split("(")[0].split("{")[0].split(":")[0].strip()
            result.definition_lines.add(idx)
            result.symbols.append(
                SymbolInfo(
                    kind=kind,
                    name=name,
                    qualname=name,
                    header_start=idx,
                    sig_start=idx,
                    header_end=idx,
                    body_end=idx,
                    signature=stripped,
                )
            )
    return result


def analyze_structure(path: str, source: str) -> StructureAnalysis:
    language, comment_prefix = detect_language(path)
    if language == "python":
        return analyze_python(source)
    return analyze_generic(source, language, comment_prefix)


def compute_diff_opcodes(a_lines: list[str], b_lines: list[str]) -> list[dict[str, Any]]:
    matcher = difflib.SequenceMatcher(None, a_lines, b_lines, autojunk=False)
    opcodes: list[dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        opcodes.append(
            {
                "tag": tag,
                "a_start": i1 + 1,  # 1-based inclusive if i2 > i1
                "a_end": i2,        # 1-based inclusive
                "b_start": j1 + 1,
                "b_end": j2,
                "a_len": i2 - i1,
                "b_len": j2 - j1,
            }
        )
    return opcodes


def build_file_slots(
    relpath: str,
    a_text: str,
    b_text: str,
    status: str = "modified",
) -> dict[str, Any]:
    """Compute locked lines and replaceable slots for file B relative to A."""
    a_lines = split_lines_keep_none(a_text)
    b_lines = split_lines_keep_none(b_text)
    opcodes = compute_diff_opcodes(a_lines, b_lines)
    analysis = analyze_structure(relpath, b_text)

    unchanged_lines: set[int] = set()
    changed_lines: set[int] = set()
    b_line_to_a_removed: dict[int, list[dict[str, Any]]] = {}

    for op in opcodes:
        tag = op["tag"]
        if tag == "equal":
            for ln in range(op["b_start"], op["b_end"] + 1):
                unchanged_lines.add(ln)
        elif tag in ("insert", "replace"):
            for ln in range(op["b_start"], op["b_end"] + 1):
                changed_lines.add(ln)
            if tag == "replace" and op["a_len"] > 0:
                removed_block = [
                    {"line": a_ln, "code": a_lines[a_ln - 1]}
                    for a_ln in range(op["a_start"], op["a_end"] + 1)
                ]
                for ln in range(op["b_start"], op["b_end"] + 1):
                    b_line_to_a_removed[ln] = removed_block
        elif tag == "delete" and op["a_len"] > 0:
            # Attach pure deletion note to nearest following line in B (if any)
            anchor_b = min(op["b_start"], len(b_lines)) if b_lines else 0
            if anchor_b >= 1:
                removed_block = [
                    {"line": a_ln, "code": a_lines[a_ln - 1]}
                    for a_ln in range(op["a_start"], op["a_end"] + 1)
                ]
                b_line_to_a_removed.setdefault(anchor_b, []).extend(removed_block)

    blank_lines: set[int] = {
        idx for idx, line in enumerate(b_lines, start=1) if line.strip() == ""
    }

    # A touched multi-line statement must be explained and replaced as a whole:
    # diff-equal interior lines (e.g. an unchanged comprehension line inside a
    # renamed tuple assignment) join the slot instead of staying raw code.
    logical_groups = compute_logical_line_groups(b_text, analysis.language)
    touched_statements = [
        (g_start, g_end)
        for g_start, g_end in logical_groups
        if g_end > g_start
        and any(ln in changed_lines for ln in range(g_start, g_end + 1))
    ]
    changed_lines = expand_to_logical_statements(changed_lines, logical_groups)
    unchanged_lines -= changed_lines
    # Only blank lines *inside* a touched statement (e.g. a multi-line string or
    # parenthesised expression) join the slot; separator blank lines stay locked.
    for g_start, g_end in touched_statements:
        blank_lines.difference_update(range(g_start, g_end + 1))

    locked_lines: set[int] = (
        unchanged_lines
        | analysis.import_lines
        | analysis.definition_lines
        | blank_lines
    )

    # Group contiguous unlocked changed lines into replaceable slots
    slots: list[dict[str, Any]] = []
    n_b = len(b_lines)
    ln = 1
    slot_idx = 0
    while ln <= n_b:
        if ln in locked_lines or ln not in changed_lines:
            ln += 1
            continue
        start = ln
        while ln <= n_b and ln not in locked_lines and ln in changed_lines:
            ln += 1
        end = ln - 1
        slot_idx += 1

        enclosing = [
            {
                "kind": sym.kind,
                "qualname": sym.qualname,
                "header_start": sym.header_start,
                "header_end": sym.header_end,
                "signature": sym.signature,
            }
            for sym in analysis.symbols
            if sym.sig_start <= start <= sym.body_end
        ]
        enclosing.sort(key=lambda s: s["header_start"])

        # Collect deduplicated removed lines from A overlapping this slot
        seen_a: set[int] = set()
        a_removed: list[dict[str, Any]] = []
        for cur in range(start, end + 1):
            for item in b_line_to_a_removed.get(cur, []):
                if item["line"] not in seen_a:
                    seen_a.add(item["line"])
                    a_removed.append(item)
        a_removed.sort(key=lambda x: x["line"])

        ctx_before_start = max(1, start - 3)
        ctx_after_end = min(n_b, end + 2)

        slot_lines = [
            {
                "line": cur,
                "indent": leading_whitespace(b_lines[cur - 1]),
                "code": b_lines[cur - 1],
            }
            for cur in range(start, end + 1)
        ]

        slots.append(
            {
                "slot_id": f"S{slot_idx}",
                "start_line": start,
                "end_line": end,
                "line_budget": end - start + 1,
                "logical_statements": [
                    {"start": g_start, "end": g_end}
                    for g_start, g_end in logical_groups
                    if g_start >= start and g_end <= end
                ],
                "enclosing_symbols": enclosing,
                "a_removed": a_removed,
                "context_before": [
                    {"line": c, "code": b_lines[c - 1]}
                    for c in range(ctx_before_start, start)
                ],
                "context_after": [
                    {"line": c, "code": b_lines[c - 1]}
                    for c in range(end + 1, ctx_after_end + 1)
                ],
                "lines": slot_lines,
            }
        )

    return {
        "path": relpath,
        "status": status,
        "language": analysis.language,
        "comment_prefix": analysis.comment_prefix,
        "parser_backend": analysis.parser_backend,
        "a_line_count": len(a_lines),
        "b_line_count": len(b_lines),
        "opcodes": opcodes,
        "locked_lines": {
            "unchanged": sorted(unchanged_lines),
            "imports": sorted(analysis.import_lines),
            "definitions": sorted(analysis.definition_lines),
            "blanks": sorted(blank_lines),
        },
        "symbols": [
            {
                "kind": s.kind,
                "name": s.name,
                "qualname": s.qualname,
                "header_start": s.header_start,
                "sig_start": s.sig_start,
                "header_end": s.header_end,
                "body_end": s.body_end,
                "signature": s.signature,
            }
            for s in analysis.symbols
        ],
        "slot_count": len(slots),
        "replaceable_line_count": sum(s["line_budget"] for s in slots),
        "slots": slots,
    }
