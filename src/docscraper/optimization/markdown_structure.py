"""
Markdown Structural Scanning Utilities

Line-level scanners for fenced code blocks and table rows, shared by
ChunkOptimizer's heading normalization, semantic boundary detection, and
chunk-splitting logic (see chunker.py). Kept as free functions rather than
methods -- they operate purely on a list of lines plus already-compiled
regex patterns, no ChunkOptimizer instance state is required.

Fence detection deliberately deviates from strict CommonMark in one way:
leading indentation is unbounded (CommonMark caps a fence's leading indent
at 3 spaces before treating it as an indented code block instead of a
fence). We accept fences indented arbitrarily deep -- e.g. nested inside a
list item -- because under-detecting a fence causes a chunk split in the
middle of code (a correctness bug for embedding-ready chunks), whereas
over-detecting a fence only costs a slightly less-than-ideal chunk
boundary. The asymmetry in failure cost is why we bias toward detection.
"""

from __future__ import annotations

import re

# Matches an ATX-style fence delimiter line: 3+ backticks or 3+ tildes,
# optionally preceded by whitespace (indentation), optionally followed by
# an info string (language tag for an opening fence; must be blank for a
# valid closing fence -- see `detect_fence_states`).
FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")


def detect_fence_states(lines: list[str]) -> list[str]:
    """Classify every line of a Markdown document by fenced-code-block status.

    Args:
        lines: The document split into individual lines (no line endings).

    Returns:
        A list, parallel to `lines`, where each entry is one of:
          - "outside": not part of any fenced code block.
          - "open": this line is the fence's opening delimiter.
          - "inside": this line is code content within an open fence.
          - "close": this line is the fence's closing delimiter.

        A backtick fence can only be closed by a run of backticks of at
        least the same length (never by tildes, and never by a shorter
        backtick run) -- and vice versa for tilde fences. This lets a
        4-backtick fence safely contain literal ```triple-backtick```
        text as content, and lets any fence contain a shorter/other-type
        fence marker as literal text without prematurely closing.

        An unterminated fence (no closing delimiter before end of
        document) stays open through the last line -- every remaining
        line is reported as "inside". This is a deliberate, finite,
        single forward pass: there is no search for a close that may not
        exist, so malformed/unterminated input cannot hang this function,
        and no content is dropped or duplicated.
    """
    states: list[str] = []
    open_fence: tuple[str, int] | None = None  # (fence_char, fence_length)

    for line in lines:
        if open_fence is None:
            match = FENCE_RE.match(line)
            if match:
                marker = match.group(1)
                open_fence = (marker[0], len(marker))
                states.append("open")
            else:
                states.append("outside")
            continue

        fence_char, fence_length = open_fence
        match = FENCE_RE.match(line)
        closes_fence = (
            match is not None
            and match.group(1)[0] == fence_char
            and len(match.group(1)) >= fence_length
            and match.group(2).strip() == ""
        )
        if closes_fence:
            states.append("close")
            open_fence = None
        else:
            states.append("inside")

    return states


def compute_boundary_line_indices(
    lines: list[str],
    fence_states: list[str],
    table_pattern: re.Pattern[str],
) -> set[int]:
    """Compute line indices that are preferred semantic chunk-boundary points.

    A boundary at index `i` means: it is preferable to end a chunk right
    before line `i` / start a new chunk at line `i`.

    Lines whose fence state is "inside" are pure fenced-code content and
    are never inspected for heading/table patterns -- a Python comment
    like ``# note`` must not be mistaken for a Markdown H1, and a debug
    print of ``| a | b |`` must not be mistaken for a table row. Fence
    delimiter lines ("open"/"close") are always boundaries, mirroring the
    historical behavior where any literal fence-marker line (open or
    close) was treated as a boundary.

    Args:
        lines: The document split into individual lines.
        fence_states: Parallel fence classification from
            `detect_fence_states`.
        table_pattern: Compiled regex matching a single Markdown table row
            (e.g. `ChunkOptimizer.TABLE_PATTERN`).

    Returns:
        A set of 0-based line indices considered good places to start a
        new chunk.
    """
    boundaries: set[int] = set()

    for i, line in enumerate(lines):
        state = fence_states[i]

        if state in ("open", "close"):
            boundaries.add(i)
            continue
        if state == "inside":
            continue

        # state == "outside": headings / tables / blank-line paragraph gaps.
        if line.startswith("# ") or line.startswith("## "):
            boundaries.add(i)
        if table_pattern.match(line):
            boundaries.add(i)
        if (
            i > 0
            and line.strip() == ""
            and i + 1 < len(lines)
            and lines[i + 1].strip() == ""
        ):
            boundaries.add(i)

    return boundaries


def detect_table_row_flags(
    lines: list[str],
    fence_states: list[str],
    table_pattern: re.Pattern[str],
) -> list[bool]:
    """Flag every line that is a genuine Markdown table row.

    A ``| a | b |``-shaped line that appears *inside* a fenced code block
    is example text (e.g. documentation showing table syntax), not a
    structural table, and must not be flagged -- otherwise the chunker
    would try to protect a "table" that is really code content already
    protected by fence detection.

    Args:
        lines: The document split into individual lines.
        fence_states: Parallel fence classification from
            `detect_fence_states`.
        table_pattern: Compiled regex matching a single Markdown table row.

    Returns:
        A list, parallel to `lines`, of booleans: True where the line is
        a real (non-fenced) table row.
    """
    return [
        fence_states[i] == "outside" and bool(table_pattern.match(line))
        for i, line in enumerate(lines)
    ]
