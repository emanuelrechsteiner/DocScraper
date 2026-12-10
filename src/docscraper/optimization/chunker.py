"""
Chunk Optimization for Vector Database Ingestion

This module prepares markdown content for optimal embedding and chunking.
Handles semantic boundaries, code block preservation, and token estimation.

Phase 2: Optimize cleaned content for vector databases
"""

from __future__ import annotations

import re
import logging
from dataclasses import dataclass, field

from .markdown_structure import (
    compute_boundary_line_indices,
    detect_fence_states,
    detect_table_row_flags,
)

logger = logging.getLogger(__name__)


@dataclass
class ChunkMetadata:
    """Metadata about content chunks"""
    total_chunks: int = 0
    heading_levels: dict[int, int] = field(default_factory=dict)
    code_blocks: int = 0
    tables: int = 0
    lists: int = 0
    semantic_boundaries: list[int] = field(default_factory=list)
    avg_chunk_size: int = 0
    optimization_notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """Convert to dictionary"""
        return {
            "total_chunks": self.total_chunks,
            "heading_levels": self.heading_levels,
            "code_blocks": self.code_blocks,
            "tables": self.tables,
            "lists": self.lists,
            "avg_chunk_size": self.avg_chunk_size,
            "optimization_notes": self.optimization_notes,
        }


class ChunkOptimizer:
    """Optimizes content for vector database chunking"""

    # Configuration
    DEFAULT_CHUNK_SIZE = 512  # tokens
    DEFAULT_OVERLAP = 50  # tokens
    APPROX_TOKENS_PER_CHAR = 0.25  # ~4 chars per token
    APPROX_CHARS_PER_TOKEN = 4

    # Regex patterns
    HEADING_PATTERN = re.compile(r"^(#{1,6})\s+(.+)$", re.MULTILINE)
    CODE_BLOCK_PATTERN = re.compile(r"```[\s\S]*?```", re.MULTILINE)
    TABLE_PATTERN = re.compile(r"^\|.+\|$", re.MULTILINE)
    LIST_PATTERN = re.compile(r"^[\s]*[-*+]\s+", re.MULTILINE)
    HORIZONTAL_RULE_PATTERN = re.compile(r"^---+$", re.MULTILINE)

    def __init__(
        self,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        overlap: int = DEFAULT_OVERLAP,
        preserve_structure: bool = True,
    ) -> None:
        """Initialize chunk optimizer"""
        self.chunk_size = max(100, min(chunk_size, 2048))  # Clamp 100-2048
        self.overlap = min(overlap, self.chunk_size // 2)
        self.preserve_structure = preserve_structure

        logger.info(
            f"ChunkOptimizer initialized: chunk_size={self.chunk_size}, "
            f"overlap={self.overlap}, preserve_structure={preserve_structure}"
        )

    def optimize(
        self, content: str, preserve_structure: bool = True
    ) -> tuple[str, ChunkMetadata]:
        """
        Optimize content for chunking.
        Returns (optimized_content, metadata)
        """
        if not content or not content.strip():
            return "", ChunkMetadata(
                optimization_notes=["Empty content provided"]
            )

        optimized = content
        metadata = ChunkMetadata()

        # Step 1: Normalize headings
        optimized, heading_stats = self._normalize_headings(optimized)
        metadata.heading_levels = heading_stats

        # Step 2: Mark semantic boundaries
        optimized, boundaries = self._mark_semantic_boundaries(
            optimized, preserve_structure
        )
        metadata.semantic_boundaries = boundaries

        # Step 3: Count special elements
        metadata.code_blocks = len(self.CODE_BLOCK_PATTERN.findall(optimized))
        metadata.tables = len(self.TABLE_PATTERN.findall(optimized))
        metadata.lists = len(self.LIST_PATTERN.findall(optimized))

        # Step 4: Estimate chunks
        chunks = self.split_into_chunks(optimized)
        metadata.total_chunks = len(chunks)
        if chunks:
            metadata.avg_chunk_size = sum(len(c) for c in chunks) // len(chunks)

        metadata.optimization_notes = [
            f"Normalized {len(heading_stats)} heading levels",
            f"Marked {len(boundaries)} semantic boundaries",
            f"Estimated {len(chunks)} chunks (avg {metadata.avg_chunk_size} tokens)",
        ]

        return optimized, metadata

    def _normalize_headings(self, content: str) -> tuple[str, dict[int, int]]:
        """
        Normalize heading hierarchy and count headings by (normalized) level.

        Fix B (2026-07): this used to only *count* heading levels while
        claiming to "ensure proper H1->H2->H3 nesting" -- no renumbering
        ever happened. This implementation actually enforces that
        contract: an illegal jump in the heading hierarchy (e.g. an H1
        immediately followed by an H4, skipping H2/H3) is clamped down to
        the next valid level (H1 -> H2) so a reader/embedder never sees an
        unexplained jump.

        Design choices, made explicit because both are defensible:
          - Only *increasing* jumps of more than one level are clamped
            (H1 -> H4 becomes H1 -> H2). Decreasing jumps are always legal
            Markdown (H3 -> H1 is a normal "back to a new top-level
            section" and is left untouched) -- clamping those would
            destroy real document structure, not fix a mistake.
          - The very *first* heading encountered is never clamped,
            regardless of its level: a document is allowed to start at H2
            or H3 (e.g. a fragment embedded inside a larger doc). There is
            no "previous level" to violate yet.
          - Headings inside a fenced code block (e.g. a Python comment
            ``# like this`` or a Markdown example showing ``## heading``
            as literal text) are never treated as headings at all -- see
            `markdown_structure.detect_fence_states`. This is a real bug
            class in this codebase: without it, a code sample that happens
            to contain a line starting with ``#`` would corrupt both the
            heading count and the hierarchy-clamping logic.

        Returns:
            (normalized_content, heading_levels) where heading_levels maps
            heading level -> count, using the *normalized* (post-clamp)
            levels, and omits levels below the lowest level actually
            present (after normalization) -- preserving the historical
            "prune unused levels below minimum" behavior.
        """
        lines = content.split("\n")
        fence_states = detect_fence_states(lines)
        heading_levels = {i: 0 for i in range(1, 7)}
        min_level = 7
        prev_level: int | None = None
        adjusted_lines: list[str] = []

        for line, state in zip(lines, fence_states):
            if state != "outside":
                adjusted_lines.append(line)
                continue

            match = self.HEADING_PATTERN.match(line)
            if not match:
                adjusted_lines.append(line)
                continue

            raw_level = len(match.group(1))
            heading_text = match.group(2)

            if prev_level is not None and raw_level > prev_level + 1:
                effective_level = prev_level + 1
            else:
                effective_level = raw_level

            heading_levels[effective_level] += 1
            min_level = min(min_level, effective_level)
            prev_level = effective_level

            adjusted_lines.append(f"{'#' * effective_level} {heading_text}")

        # Remove empty heading levels below minimum
        if min_level > 1:
            for i in range(1, min_level):
                del heading_levels[i]

        normalized = "\n".join(adjusted_lines)
        return normalized, {k: v for k, v in heading_levels.items() if v > 0}

    def _mark_semantic_boundaries(
        self, content: str, preserve_structure: bool
    ) -> tuple[str, list[int]]:
        """
        Mark semantic boundaries for optimal chunking.
        Boundaries: headings, code blocks, tables, major gaps.

        Fix A (2026-07): boundary detection is now fence-aware, delegating
        to `markdown_structure.compute_boundary_line_indices`. Two bugs
        this fixes:
          - A fence line using ``~~~`` (or any run of 3+ tildes) never
            produced a boundary before -- only a literal ``` prefix did.
          - A line inside a fenced code block that happens to start with
            ``# `` (a Python comment) or match the table-row pattern (a
            debug print of ``| a | b |``) was previously marked as a
            heading/table boundary. It no longer is.

        The `char_pos`-based return contract (character offsets, not line
        indices) is preserved unchanged for existing callers/tests --
        internally this now computes boundaries in line-index space (via
        `markdown_structure`) once, and converts to character offsets.
        """
        lines = content.split("\n")
        fence_states = detect_fence_states(lines)
        boundary_line_indices = compute_boundary_line_indices(
            lines, fence_states, self.TABLE_PATTERN
        )

        boundaries: list[int] = []
        char_pos = 0
        for i, line in enumerate(lines):
            if i in boundary_line_indices:
                boundaries.append(char_pos)
            char_pos += len(line) + 1  # +1 for newline

        return content, sorted(set(boundaries))

    def split_into_chunks(self, content: str) -> list[str]:
        """
        Split content into chunks respecting token limits and semantic
        boundaries, and NEVER breaking inside an open fenced code block or
        in the middle of a Markdown table.

        Fix A (2026-07): the previous implementation accumulated lines
        purely by token count and cut wherever the budget was exceeded,
        completely ignoring `_mark_semantic_boundaries` -- a >chunk_size
        code example would be sliced mid-fence, leaving one chunk with an
        unclosed ``` and the next starting with a dangling one. This
        version:
          1. Prefers cutting at the most recent semantic boundary (H1/H2
             heading, fence delimiter, table row, blank-line paragraph
             gap) found within the chunk being built, falling back to
             cutting exactly at the token limit when no boundary was seen
             (this preserves the old, purely size-driven behavior for
             plain-text content with no structure -- see the "no
             boundaries present" branch below).
          2. Treats an open fence and a contiguous table run as atomic:
             a cut is never permitted while inside either, no matter how
             far over `chunk_size` the running total grows.

        Oversized single code block -- documented strategy: when a single
        fenced code block (or table) is larger than `chunk_size` on its
        own, this method lets the enclosing chunk EXCEED `chunk_size`
        rather than split the block with a re-opened fence. Chosen over
        "split + reopen fence with language tag" because:
          - It guarantees every returned chunk has a balanced fence count
            (open count == close count) with zero risk of a subtly
            malformed re-opened fence (wrong/missing language tag on the
            continuation, an off-by-one line dropped or duplicated at the
            reopen boundary, broken indentation for a fence nested in a
            list item).
          - A code example's meaning is per-function/per-snippet; slicing
            it even at an otherwise "safe" line still hands an embedding
            model half an example -- reopening the fence buys little
            semantic value over simply keeping the block whole, oversized.
          - `avg_chunk_size` in the caller-facing metadata is already only
            an estimate; one oversized-but-structurally-valid chunk is
            safer than two cheaper-looking but broken ones.

        Returns:
            List of chunk strings (each stripped of leading/trailing
            whitespace). Never returns a chunk with an unterminated fence
            unless the SOURCE document itself has an unterminated fence
            (see `markdown_structure.detect_fence_states` -- in that case
            the trailing, never-closed fence content lands in the final
            chunk verbatim; no content is dropped).
        """
        if not content or not content.strip():
            return []

        lines = content.split("\n")
        fence_states = detect_fence_states(lines)
        table_row_flags = detect_table_row_flags(lines, fence_states, self.TABLE_PATTERN)
        boundary_line_indices = compute_boundary_line_indices(
            lines, fence_states, self.TABLE_PATTERN
        )

        chunks: list[str] = []
        chunk_lines: list[str] = []
        chunk_tokens = 0
        fence_open = False
        prev_was_table_row = False
        preferred_cut_at: int | None = None  # index into chunk_lines

        for i, line in enumerate(lines):
            state = fence_states[i]
            is_table_row = table_row_flags[i]

            # A cut immediately before `line` is safe only if no fence is
            # currently open AND we are not mid-table (i.e. the previous
            # line and this line are not both rows of the same table).
            can_cut_here = not fence_open and not (prev_was_table_row and is_table_row)

            if can_cut_here and chunk_lines and i in boundary_line_indices:
                preferred_cut_at = len(chunk_lines)

            line_tokens = self._estimate_tokens(line)

            if (
                chunk_tokens + line_tokens > self.chunk_size
                and chunk_lines
                and can_cut_here
            ):
                if preferred_cut_at is not None and 0 < preferred_cut_at < len(chunk_lines):
                    cut_at = preferred_cut_at
                else:
                    # No usable semantic boundary was seen in this window --
                    # fall back to cutting exactly at the limit, matching
                    # the original (pre-Fix-A) behavior for unstructured
                    # content.
                    cut_at = len(chunk_lines)

                finished_lines = chunk_lines[:cut_at]
                remainder_lines = chunk_lines[cut_at:]

                finished_text = "\n".join(finished_lines).strip()
                if finished_text:
                    chunks.append(finished_text)

                if self.overlap > 0:
                    overlap_text = self._get_overlap_lines("\n".join(finished_lines))
                    overlap_lines = overlap_text.split("\n") if overlap_text else []
                else:
                    overlap_lines = []

                chunk_lines = overlap_lines + remainder_lines
                chunk_tokens = (
                    self._estimate_tokens("\n".join(chunk_lines)) if chunk_lines else 0
                )
                preferred_cut_at = None
                # `can_cut_here` being True is exactly the guarantee that no
                # fence/table is open at this point in the ORIGINAL
                # document, independent of how lines get bucketed into
                # chunks -- so the new chunk-in-progress starts clean.
                fence_open = False

            chunk_lines.append(line)
            chunk_tokens += line_tokens

            if state in ("open", "inside"):
                fence_open = True
            elif state == "close":
                fence_open = False

            prev_was_table_row = is_table_row

        final_text = "\n".join(chunk_lines).strip()
        if final_text:
            chunks.append(final_text)

        return chunks

    def _get_overlap_lines(self, content: str, max_tokens: int | None = None) -> str:
        """Extract trailing lines for overlap.

        Fix A (2026-07): fence-aware. `content` here is always a single,
        already-finished chunk, which by construction (see
        `split_into_chunks`) never ends with an open/unclosed fence -- but
        it may well END with a *complete* fenced block (open+close both
        present). We walk backward and stop as soon as we reach any line
        whose fence state is not "outside" (i.e. any fence delimiter or
        fence-interior line), which means we never copy a fence fragment
        -- partial OR complete -- into the overlap. This is deliberately
        stricter than "just avoid partial fragments": duplicating a whole
        code block purely for overlap purposes wastes most of the overlap
        token budget on content with little retrieval value, so we skip
        fenced content entirely and only pull plain-text tail lines.

        A chunk that ends exactly at a fence close therefore contributes
        no overlap (empty string) rather than risk re-emitting a stray,
        unmatched fence delimiter into the next chunk.
        """
        if max_tokens is None:
            max_tokens = self.overlap

        lines = content.split("\n")
        fence_states = detect_fence_states(lines)
        overlap_lines: list[str] = []
        token_count = 0

        # Walk backward to collect overlap, stopping at any fence content.
        for idx in range(len(lines) - 1, -1, -1):
            if fence_states[idx] != "outside":
                break
            line = lines[idx]
            line_tokens = self._estimate_tokens(line)
            if token_count + line_tokens > max_tokens:
                break
            overlap_lines.insert(0, line)
            token_count += line_tokens

        return "\n".join(overlap_lines)

    def _estimate_tokens(self, text: str) -> int:
        """Estimate token count (4 chars ≈ 1 token)"""
        return max(1, len(text) // self.APPROX_CHARS_PER_TOKEN)

    def estimate_total_tokens(self, content: str) -> int:
        """Estimate total tokens in content"""
        return self._estimate_tokens(content)

    def get_chunk_info(self, chunks: list[str]) -> dict:
        """Get information about chunks"""
        if not chunks:
            return {"total_chunks": 0, "avg_size": 0, "min_size": 0, "max_size": 0}

        sizes = [self._estimate_tokens(c) for c in chunks]
        return {
            "total_chunks": len(chunks),
            "avg_size": sum(sizes) // len(sizes) if sizes else 0,
            "min_size": min(sizes) if sizes else 0,
            "max_size": max(sizes) if sizes else 0,
            "total_tokens": sum(sizes),
        }
