"""
Boundary-Correctness Tests for ChunkOptimizer (Fix A + Fix B)

Fix A: `split_into_chunks` must never cut inside an open fenced code block
or in the middle of a Markdown table, and must prefer cutting at semantic
boundaries (headings, fence delimiters, table rows, paragraph gaps) over
an arbitrary token-count cutoff.

Fix B: `_normalize_headings` must not treat a line inside a fenced code
block (e.g. a Python comment starting with ``#``) as a Markdown heading,
and must clamp illegal heading-level jumps (H1 -> H4) down to a
contiguous hierarchy (H1 -> H2).

Also covers the underlying `markdown_structure` scanning primitives
directly, since they are the shared correctness core for both fixes.
"""

import pytest

from docscraper.optimization.chunker import ChunkOptimizer
from docscraper.optimization.markdown_structure import (
    compute_boundary_line_indices,
    detect_fence_states,
    detect_table_row_flags,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fence_marker_lines(chunk: str, marker: str = "```") -> list[str]:
    """Lines in `chunk` whose stripped content starts with `marker`."""
    return [ln for ln in chunk.split("\n") if ln.strip().startswith(marker)]


# ---------------------------------------------------------------------------
# TestDetectFenceStates -- the shared scanning primitive
# ---------------------------------------------------------------------------


class TestDetectFenceStates:
    """Unit tests for markdown_structure.detect_fence_states."""

    def test_simple_backtick_fence(self):
        lines = ["text", "```python", "code", "```", "more"]
        assert detect_fence_states(lines) == [
            "outside", "open", "inside", "close", "outside",
        ]

    def test_tilde_fence(self):
        lines = ["text", "~~~", "code", "~~~", "more"]
        assert detect_fence_states(lines) == [
            "outside", "open", "inside", "close", "outside",
        ]

    def test_four_backtick_fence_contains_triple_backtick_content(self):
        """A 4-backtick fence can safely contain a literal 3-backtick line
        as content -- it is not long enough to close the outer fence.
        """
        lines = ["````", "```", "````"]
        assert detect_fence_states(lines) == ["open", "inside", "close"]

    def test_unclosed_fence_marks_rest_as_inside(self):
        """No infinite loop / no crash on an unterminated fence -- the
        remainder of the document is simply reported as still-open.
        """
        lines = ["```python", "a = 1", "b = 2"]
        assert detect_fence_states(lines) == ["open", "inside", "inside"]

    def test_mismatched_fence_type_does_not_close(self):
        """A run of tildes never closes a backtick fence, and vice versa."""
        lines = ["```python", "~~~", "```"]
        assert detect_fence_states(lines) == ["open", "inside", "close"]

    def test_shorter_run_inside_longer_fence_does_not_close(self):
        lines = ["````", "```", "content", "````"]
        assert detect_fence_states(lines) == [
            "open", "inside", "inside", "close",
        ]

    def test_closing_marker_with_trailing_text_does_not_close(self):
        """A line that starts with the fence marker but has trailing
        non-whitespace content is not a valid close -- it is code content.
        """
        lines = ["```python", "code", "``` trailing text"]
        assert detect_fence_states(lines) == ["open", "inside", "inside"]

    def test_indented_fence_is_still_detected(self):
        """Fences indented under a list item are still recognized (see
        module docstring for the deliberate CommonMark deviation)."""
        lines = ["- item", "  ```bash", "  echo hi", "  ```"]
        assert detect_fence_states(lines) == [
            "outside", "open", "inside", "close",
        ]

    def test_no_fence_all_outside(self):
        lines = ["a", "b", "c"]
        assert detect_fence_states(lines) == ["outside", "outside", "outside"]


# ---------------------------------------------------------------------------
# TestComputeBoundaryLineIndices / TestDetectTableRowFlags
# ---------------------------------------------------------------------------


class TestComputeBoundaryLineIndices:
    def test_table_row_inside_fence_is_not_a_boundary(self):
        lines = ["# Title", "```", "| a | b |", "```", "## Sub"]
        fence_states = detect_fence_states(lines)
        boundaries = compute_boundary_line_indices(
            lines, fence_states, ChunkOptimizer.TABLE_PATTERN
        )
        assert 2 not in boundaries  # fenced content, not a real table row
        assert 0 in boundaries  # H1
        assert 4 in boundaries  # H2
        assert 1 in boundaries  # fence open
        assert 3 in boundaries  # fence close

    def test_heading_like_line_inside_fence_is_not_a_boundary(self):
        lines = ["Intro.", "```python", "# not a heading", "```"]
        fence_states = detect_fence_states(lines)
        boundaries = compute_boundary_line_indices(
            lines, fence_states, ChunkOptimizer.TABLE_PATTERN
        )
        assert 2 not in boundaries


class TestDetectTableRowFlags:
    def test_table_row_inside_fence_not_flagged(self):
        lines = ["```", "| a | b |", "```", "| c | d |"]
        fence_states = detect_fence_states(lines)
        flags = detect_table_row_flags(
            lines, fence_states, ChunkOptimizer.TABLE_PATTERN
        )
        assert flags == [False, False, False, True]


# ---------------------------------------------------------------------------
# TestFixA_FenceIntegrity -- split_into_chunks never cuts inside a fence
# ---------------------------------------------------------------------------


class TestFixAFenceIntegrity:
    """Fix A, test case (a): a code block spanning what would have been a
    naive chunk boundary must remain fence-balanced in every chunk.
    """

    def test_code_block_spanning_chunk_boundary_stays_fence_balanced(self):
        prose_before = (
            "This is an introductory paragraph that explains the example "
            "shown immediately below in a moderate amount of detail so "
            "that the chunk accumulates a meaningful number of tokens "
            "before the fenced code block begins.\n\n"
        )
        code_lines = "\n".join(f"    value_{i} = {i}" for i in range(20))
        code_block = f"```python\n{code_lines}\n```\n"
        trailing = "\n\nSome trailing prose that follows the example.\n"
        content = prose_before + code_block + trailing

        opt = ChunkOptimizer(chunk_size=100, overlap=0)
        chunks = opt.split_into_chunks(content)

        assert len(chunks) >= 1
        for chunk in chunks:
            markers = _fence_marker_lines(chunk)
            assert len(markers) % 2 == 0, (
                f"Unbalanced fence markers in chunk: {markers!r}\n{chunk!r}"
            )

        all_text = "\n".join(chunks)
        for i in range(20):
            assert f"value_{i} = {i}" in all_text

    def test_oversized_code_block_exceeds_chunk_size_but_stays_whole(self):
        """Fix A, test case (b): a single code block bigger than
        chunk_size engages the documented "exceed budget, stay whole"
        strategy rather than being split mid-fence.
        """
        code_lines = "\n".join(f"line_{i} = {i} * 2" for i in range(150))
        code_block = f"```python\n{code_lines}\n```\n"
        content = "# Title\n\n" + code_block + "\nAfter code text.\n"

        opt = ChunkOptimizer(chunk_size=100, overlap=0)
        chunks = opt.split_into_chunks(content)

        code_chunks = [c for c in chunks if "```python" in c]
        assert len(code_chunks) == 1, (
            "the oversized code block must not be split across chunks"
        )
        code_chunk = code_chunks[0]
        assert code_chunk.count("```") == 2
        assert opt._estimate_tokens(code_chunk) > opt.chunk_size, (
            "the documented strategy is to let the chunk exceed chunk_size "
            "rather than split the fence"
        )
        for i in range(150):
            assert f"line_{i} = {i} * 2" in code_chunk

    def test_tilde_and_four_backtick_fences_preserved(self):
        """Fix A, test case (c): ~~~ fences and 4-backtick fences (used to
        contain literal triple-backtick text) both stay balanced.
        """
        tilde_block = "~~~yaml\nkey: value\nother: 1\n~~~\n"
        quad_block = (
            "````markdown\nExample with ```triple``` backticks inline.\n````\n"
        )
        filler = "Filler prose sentence used only to pad chunk size.\n"
        content = (
            "# Doc\n\n"
            + filler * 6
            + "\n"
            + tilde_block
            + "\n"
            + filler * 6
            + "\n"
            + quad_block
        )

        opt = ChunkOptimizer(chunk_size=100, overlap=0)
        chunks = opt.split_into_chunks(content)

        all_text = "\n".join(chunks)
        assert "key: value" in all_text
        assert "Example with ```triple``` backticks inline." in all_text

        for chunk in chunks:
            tilde_markers = _fence_marker_lines(chunk, "~~~")
            assert len(tilde_markers) % 2 == 0, f"Unbalanced ~~~ in: {chunk!r}"
            quad_markers = _fence_marker_lines(chunk, "````")
            assert len(quad_markers) % 2 == 0, f"Unbalanced ```` in: {chunk!r}"

    def test_unclosed_fence_at_eof_no_data_loss_no_hang(self):
        """Fix A, test case (d): an unterminated fence at end-of-document
        must not hang and must not drop content.
        """
        code_lines = "\n".join(f"x_{i} = {i}" for i in range(30))
        content = "# Title\n\nIntro prose line.\n\n```python\n" + code_lines
        # deliberately no closing ``` -- extends to EOF

        opt = ChunkOptimizer(chunk_size=100, overlap=0)
        chunks = opt.split_into_chunks(content)  # must return promptly

        all_text = "\n".join(chunks)
        assert "```python" in all_text
        for i in range(30):
            assert f"x_{i} = {i}" in all_text

    def test_indented_fence_inside_list_item_not_split(self):
        """A fence indented under a list item is still treated atomically."""
        content = (
            "# Guide\n\n"
            "- Step one, a plain instruction with no code attached.\n"
            "- Step two, with an example:\n\n"
            "  ```bash\n"
            + "".join(f"  echo line_{i}\n" for i in range(20))
            + "  ```\n\n"
            "- Step three, the final instruction in this short guide.\n"
        )
        opt = ChunkOptimizer(chunk_size=100, overlap=0)
        chunks = opt.split_into_chunks(content)

        for chunk in chunks:
            markers = _fence_marker_lines(chunk)
            assert len(markers) % 2 == 0

        all_text = "\n".join(chunks)
        for i in range(20):
            assert f"echo line_{i}" in all_text


class TestFixATableIntegrity:
    """Markdown tables are treated analogously to fences: never split
    mid-table (the existing boundary logic already marks every table row,
    which this generalizes into a hard "no cut mid-table" constraint).
    """

    def test_table_not_split_mid_table(self):
        header = "| Name | Value |\n"
        sep = "| ---- | ----- |\n"
        rows = "".join(f"| row{i} | {i} |\n" for i in range(20))
        content = "# Data\n\n" + header + sep + rows + "\nTrailing prose.\n"

        opt = ChunkOptimizer(chunk_size=100, overlap=0)
        chunks = opt.split_into_chunks(content)

        table_chunks = [c for c in chunks if "| Name | Value |" in c]
        assert len(table_chunks) == 1
        table_chunk = table_chunks[0]
        for i in range(20):
            assert f"| row{i} | {i} |" in table_chunk


class TestFixAOverlapFenceSafety:
    """Overlap recombination must never emit a partial or complete fence
    fragment into the next chunk."""

    def test_overlap_never_contains_fence_content(self):
        code_lines = "\n".join(f"a_{i} = {i}" for i in range(10))
        code_block = f"```python\n{code_lines}\n```\n"
        content = (
            "Filler prose sentence used only to pad chunk size here now.\n" * 4
            + code_block
            + "Filler prose sentence used only to pad chunk size here now.\n" * 4
        )

        opt = ChunkOptimizer(chunk_size=100, overlap=20)
        chunks = opt.split_into_chunks(content)

        for chunk in chunks:
            markers = _fence_marker_lines(chunk)
            assert len(markers) % 2 == 0


# ---------------------------------------------------------------------------
# TestFixB_HeadingsInCodeBlocks
# ---------------------------------------------------------------------------


class TestFixBHeadingsInCodeBlocks:
    """A `#`-prefixed line inside a fenced code block (e.g. a Python
    comment) must never be treated as a Markdown heading -- neither for
    heading counting/normalization nor for semantic-boundary detection.
    """

    def test_heading_like_comment_inside_code_block_not_counted(self):
        content = (
            "# Real Title\n\n"
            "```python\n"
            "# This looks like an H1 but is a Python comment\n"
            "## So does this\n"
            "x = 1\n"
            "```\n\n"
            "## Real Subheading\n"
        )
        opt = ChunkOptimizer()
        normalized, heading_stats = opt._normalize_headings(content)

        assert heading_stats == {1: 1, 2: 1}
        assert "# This looks like an H1 but is a Python comment" in normalized
        assert "## So does this" in normalized

    def test_heading_like_comment_inside_code_block_not_a_boundary(self):
        content = (
            "Intro text.\n\n"
            "```python\n"
            "# fake heading in code\n"
            "code_line = 1\n"
            "```\n\n"
            "## Real Heading\n"
        )
        opt = ChunkOptimizer()
        _, boundaries = opt._mark_semantic_boundaries(content, True)

        lines = content.split("\n")

        def char_pos_of(line_text: str) -> int:
            idx = lines.index(line_text)
            return sum(len(preceding_line) + 1 for preceding_line in lines[:idx])

        assert char_pos_of("# fake heading in code") not in boundaries
        assert char_pos_of("## Real Heading") in boundaries

    def test_split_into_chunks_does_not_break_on_in_code_headings(self):
        """End-to-end: a document with in-code '#' lines and small
        chunk_size still splits without ever cutting mid-fence, and the
        in-code lines never trigger a spurious "boundary" cut.
        """
        content = (
            "# Doc\n\n"
            + "Filler prose sentence padding the first chunk out somewhat.\n" * 4
            + "\n```python\n"
            + "\n".join(f"# comment {i}\nvalue_{i} = {i}" for i in range(15))
            + "\n```\n\n"
            + "Filler prose sentence padding the last chunk out somewhat.\n" * 4
        )
        opt = ChunkOptimizer(chunk_size=100, overlap=0)
        chunks = opt.split_into_chunks(content)

        for chunk in chunks:
            markers = _fence_marker_lines(chunk)
            assert len(markers) % 2 == 0


# ---------------------------------------------------------------------------
# TestFixB_HeadingHierarchyClamping
# ---------------------------------------------------------------------------


class TestFixBHeadingHierarchyClamping:
    """`_normalize_headings` actually enforces contiguous H1->H2->H3
    nesting now (see chunker.py docstring for the documented design
    decisions this test set locks in).
    """

    def test_illegal_jump_is_clamped_down(self):
        content = "# H1\n\n#### H4\n"
        normalized, heading_stats = ChunkOptimizer()._normalize_headings(content)
        assert heading_stats == {1: 1, 2: 1}
        assert "## H4" in normalized
        assert "#### H4" not in normalized

    def test_chained_illegal_jumps_each_clamp_relative_to_previous(self):
        content = "# H1\n\n##### H5\n\n###### H6\n"
        normalized, heading_stats = ChunkOptimizer()._normalize_headings(content)
        # H1 -> H5 clamps to H2; the next heading (H6) is only one level
        # above the *clamped* H2, so H3 -> H6 clamps to H3 (prev+1), not H6.
        assert heading_stats == {1: 1, 2: 1, 3: 1}

    def test_decreasing_jump_is_legal_and_untouched(self):
        content = "# Intro\n\n### Deep\n\n# New Chapter\n"
        opt = ChunkOptimizer()
        normalized, heading_stats = opt._normalize_headings(content)
        # H1 -> H3 clamps to H2 (illegal increase), but the following
        # H1 (a decrease from H2) is always legal and untouched.
        assert "# New Chapter" in normalized
        assert heading_stats == {1: 2, 2: 1}


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
