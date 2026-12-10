"""Check the size cap on the shared layer (helpers + ops + core).

A code line is a physical line that carries at least one Python token other
than a comment, and is not part of a docstring (the first string statement of
a module, class or function). Blank lines, comments and docstrings are free:
the rendered documentation is built from them. Only ``*.py`` files count;
templates do not.

Usage: ``python scripts/size_cap.py [--cap N] [--files]``; exits 1 above the cap.
"""

from __future__ import annotations

import argparse
import ast
import io
import sys
import tokenize
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "src" / "ops_deploy"
LAYERS = ("helpers", "ops", "core")
DEFAULT_CAP = 1700
_SKIP = {tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENDMARKER}


def docstring_spans(source: str) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    """(start, end) positions of module, class and function docstring expressions.

    In characters, like ``tokenize``; ``ast`` column offsets count UTF-8 bytes.
    """

    lines = io.StringIO(source).readlines()  # the lines tokenize sees

    def position(line: int, byte_offset: int) -> tuple[int, int]:
        return line, len(lines[line - 1].encode()[:byte_offset].decode())

    tree = ast.parse(source)
    spans: list[tuple[tuple[int, int], tuple[int, int]]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                end = position(first.end_lineno or first.lineno, first.end_col_offset or 0)
                spans.append((position(first.lineno, first.col_offset), end))
    return spans


def code_lines(source: str) -> int:
    spans = docstring_spans(source)
    lines: set[int] = set()
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        # Every token of a docstring expression (parentheses, concatenated parts) is documentation.
        if token.type in _SKIP or any(start <= token.start < end for start, end in spans):
            continue
        # A docstring statement's NEWLINE or ``;`` alone does not make a line code.
        if token.type == tokenize.OP and token.string == ";" and token.start[0] not in lines:
            continue
        lines.update(range(token.start[0], token.end[0] + 1))
    return len(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--cap", type=int, default=DEFAULT_CAP)
    parser.add_argument("--files", action="store_true", help="list every file's contribution to the total")
    args = parser.parse_args(argv)
    contributions: list[tuple[str, int]] = []
    total_lines = total_code = 0
    for layer in LAYERS:
        layer_lines = layer_code = 0
        for path in (PACKAGE / layer).rglob("*.py"):
            source = path.read_text()
            layer_lines += len(source.splitlines())
            count = code_lines(source)
            layer_code += count
            contributions.append((path.relative_to(PACKAGE).as_posix(), count))
        print(f"{layer:<8} {layer_lines:>5} lines {layer_code:>5} code lines")
        total_lines += layer_lines
        total_code += layer_code
    print(f"{'total':<8} {total_lines:>5} lines {total_code:>5} code lines (cap {args.cap})")
    exceeded = total_code > args.cap
    if exceeded:
        print(f"size cap exceeded by {total_code - args.cap} code lines", file=sys.stderr)
    if args.files or exceeded:
        contributions.sort(key=lambda item: (-item[1], item[0]))
        stream = sys.stdout if args.files else sys.stderr
        print("File contributions to the total (code lines):", file=stream)
        for name, count in contributions if args.files else contributions[:5]:
            print(f"{count:>5}  {name}", file=stream)
    return int(exceeded)


if __name__ == "__main__":
    sys.exit(main())
