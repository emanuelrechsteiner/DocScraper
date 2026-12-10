"""
PostScraperCleaner - Advanced Documentation Cleaning and Optimization

This module provides rule-based and LLM-enhanced cleaning for scraped documentation.
It removes navigation elements, boilerplate, and redundant content while preserving
valuable documentation content.

Phase 1: Rule-based cleaning with pattern matching
Phase 2: LLM validation and intelligent content analysis (future)
"""

from __future__ import annotations

import re
import time
import logging
from pathlib import Path
from dataclasses import dataclass, field
from typing import Callable

from .rules import (
    PatternRegistry,
    PatternCategory
)

# Phase 2: LLM and Chunk Optimization (optional imports)
try:
    from .llm import LLMValidator, LLMConfig, ValidationResult
except ImportError:
    LLMValidator = None
    LLMConfig = None
    ValidationResult = None

try:
    from .intelligent import IntelligentContentAnalyzer, ContentAnalysis
except ImportError:
    IntelligentContentAnalyzer = None
    ContentAnalysis = None

try:
    from ..optimization.chunker import ChunkOptimizer, ChunkMetadata
except ImportError:
    ChunkOptimizer = None
    ChunkMetadata = None

logger = logging.getLogger(__name__)


@dataclass
class CleaningConfig:
    """Configuration for PostScraperCleaner"""
    remove_navigation: bool = True
    remove_headers_footers: bool = True
    remove_boilerplate: bool = True
    enable_llm_validation: bool = False
    llm_confidence_threshold: float = 0.85
    target_chunk_size: int = 512
    overlap_size: int = 50
    max_cost_per_document: float = 0.05
    rate_limit_rpm: int = 500
    openai_api_key: str | None = None
    enable_chunk_optimization: bool = True

    def __post_init__(self):
        """Validate configuration values"""
        if not 0.0 <= self.llm_confidence_threshold <= 1.0:
            raise ValueError("llm_confidence_threshold must be between 0.0 and 1.0")
        if self.target_chunk_size < 100:
            raise ValueError("target_chunk_size must be at least 100")
        if self.overlap_size >= self.target_chunk_size:
            raise ValueError("overlap_size must be less than target_chunk_size")
        if self.max_cost_per_document < 0:
            raise ValueError("max_cost_per_document must be non-negative")
        if self.rate_limit_rpm < 1:
            raise ValueError("rate_limit_rpm must be at least 1")


@dataclass
class CleaningResult:
    """Result of cleaning operation on a single document"""
    input_file: Path
    output_file: Path | None = None
    success: bool = False
    original_size: int = 0
    cleaned_size: int = 0
    reduction_percentage: float = 0.0
    removed_sections: list[str] = field(default_factory=list)
    preserved_sections: list[str] = field(default_factory=list)
    structure_score: float = 0.0
    rule_based_cleaning: bool = False
    llm_validation_used: bool = False
    llm_validation: dict | None = None
    llm_cost: float = 0.0
    chunk_optimization_used: bool = False
    chunk_metadata: dict | None = None
    processing_time: float = 0.0
    content_quality_score: float = 0.0
    chunk_optimization_score: float = 0.0
    error_message: str | None = None
    warnings: list[str] = field(default_factory=list)

    def calculate_reduction(self) -> None:
        """Calculate reduction percentage from sizes"""
        if self.original_size > 0:
            self.reduction_percentage = (
                (self.original_size - self.cleaned_size) / self.original_size * 100
            )

    def to_dict(self) -> dict:
        """Convert result to dictionary for serialization"""
        return {
            "input_file": str(self.input_file),
            "output_file": str(self.output_file) if self.output_file else None,
            "success": self.success,
            "original_size": self.original_size,
            "cleaned_size": self.cleaned_size,
            "reduction_percentage": round(self.reduction_percentage, 2),
            "removed_sections": self.removed_sections,
            "rule_based_cleaning": self.rule_based_cleaning,
            "processing_time": round(self.processing_time, 3),
            "error_message": self.error_message,
        }


class _CodeSpanProtector:
    """Protects fenced code blocks and inline code spans from pattern cleaning.

    ``RuleBasedCleaner.clean()`` applies 25+ regex patterns (see ``rules.py``)
    plus whitespace normalization directly across the whole document. Those
    patterns are designed to strip navigation/boilerplate prose -- but
    applied blindly they also match legitimate content *inside* code
    examples (e.g. a bash snippet that echoes "Was this page helpful?", or
    a markdown tutorial showing a ``](url)`` link fragment). This protector
    extracts fenced code blocks (``` ``` ``` / ``~~~``, including unclosed
    fences that run to end-of-document, fences using 3+ delimiter
    characters, and fences indented inside list items) and inline code
    spans (`` `code` ``, ` ``code`` `) into single-line, pattern-proof
    placeholders before cleaning runs, then restores the original text
    byte-for-byte afterwards.

    Placeholders use NUL-wrapped tokens (``\\x00...\\x00``). None of the
    patterns in ``rules.py`` reference control characters, so a placeholder
    can never itself trigger a pattern -- this is verified by
    ``tests/test_cleaning_hardening.py``.

    A fresh instance must be created per ``clean()`` call -- it accumulates
    per-call state and is not safe to reuse or share across calls.
    """

    # Opening fence: optional leading indent, 3+ backticks or tildes, then
    # an optional (untouched) info string. Leading indent is intentionally
    # unrestricted (not capped at 3 spaces per strict CommonMark) so fences
    # nested deeper inside list items are still recognized.
    _FENCE_OPEN_RE = re.compile(r'^([ \t]*)(`{3,}|~{3,})([^\n]*)$')

    # Inline code spans: prefer the double-backtick form (used to wrap
    # literal backticks) before falling back to the single-backtick form.
    # Both are bounded to non-newline content, so this cannot cross into a
    # multi-line match and cannot backtrack catastrophically (no nested
    # unbounded quantifiers -- see rules.py ReDoS hardening).
    _INLINE_CODE_RE = re.compile(r'``[^`\n]*(?:`[^`\n]+)*``|`[^`\n]+`')

    def __init__(self) -> None:
        self._code_blocks: list[str] = []
        self._inline_spans: list[str] = []

    def protect(self, content: str) -> str:
        """Replace fenced code blocks and inline code with opaque placeholders."""
        content = self._protect_fenced_blocks(content)
        content = self._protect_inline_code(content)
        return content

    def restore(self, content: str) -> str:
        """Restore the original fenced code blocks and inline code spans."""
        for i, span in enumerate(self._inline_spans):
            content = content.replace(self._inline_placeholder(i), span, 1)
        for i, block in enumerate(self._code_blocks):
            content = content.replace(self._block_placeholder(i), block, 1)
        return content

    @staticmethod
    def _block_placeholder(index: int) -> str:
        return f"\x00DSCRAPER_CODEBLOCK_{index:06d}\x00"

    @staticmethod
    def _inline_placeholder(index: int) -> str:
        return f"\x00DSCRAPER_INLINECODE_{index:06d}\x00"

    def _protect_fenced_blocks(self, content: str) -> str:
        """Extract fenced code blocks line-by-line (not via a single regex).

        A line-based scanner -- rather than a regex spanning the whole
        document -- is used deliberately: it is the only way to correctly
        resolve unbalanced/nested fences (an outer fence of N backticks is
        only closed by a line of >= N of the *same* character) and an
        unterminated trailing fence (which, per CommonMark, runs to the end
        of the document) without introducing the same class of ambiguous,
        backtracking-prone regex this whole task is hardening against.
        """
        lines = content.split('\n')
        out: list[str] = []
        n = len(lines)
        i = 0
        while i < n:
            match = self._FENCE_OPEN_RE.match(lines[i])
            if match is None:
                out.append(lines[i])
                i += 1
                continue

            fence_char = match.group(2)[0]
            fence_len = len(match.group(2))

            close_idx = None
            for j in range(i + 1, n):
                stripped = lines[j].strip()
                if stripped and set(stripped) == {fence_char} and len(stripped) >= fence_len:
                    close_idx = j
                    break

            # Unterminated fence: per CommonMark, an unclosed code fence
            # extends to the end of the document rather than being treated
            # as plain text.
            end_idx = close_idx if close_idx is not None else n - 1

            block_text = '\n'.join(lines[i:end_idx + 1])
            placeholder_index = len(self._code_blocks)
            self._code_blocks.append(block_text)
            out.append(self._block_placeholder(placeholder_index))
            i = end_idx + 1

        return '\n'.join(out)

    def _protect_inline_code(self, content: str) -> str:
        def _replace(match: re.Match) -> str:
            index = len(self._inline_spans)
            self._inline_spans.append(match.group(0))
            return self._inline_placeholder(index)

        return self._INLINE_CODE_RE.sub(_replace, content)


class RuleBasedCleaner:
    """Rule-based content cleaning using pattern matching"""

    def __init__(self, config: CleaningConfig, pattern_registry: PatternRegistry = None):
        """Initialize rule-based cleaner"""
        self.config = config
        # Use a fresh, independently-owned registry (deep-copied patterns) when
        # none is supplied — never the shared mutable DEFAULT_REGISTRY, since
        # _filter_patterns_by_config() toggles pattern.enabled and would
        # otherwise corrupt other cleaner instances / concurrent requests.
        self.registry = pattern_registry or PatternRegistry()
        self._filter_patterns_by_config()

    def _filter_patterns_by_config(self) -> None:
        """Disable patterns based on config settings"""
        if not self.config.remove_navigation:
            for pattern in self.registry.get_patterns_by_category(PatternCategory.NAVIGATION):
                pattern.enabled = False

        if not self.config.remove_headers_footers:
            for name in ["header_section", "footer_section"]:
                pattern = self.registry.get_pattern(name)
                if pattern:
                    pattern.enabled = False

        if not self.config.remove_boilerplate:
            for pattern in self.registry.get_patterns_by_category(PatternCategory.BOILERPLATE):
                pattern.enabled = False

    def clean(self, content: str) -> tuple[str, dict]:
        """Clean content using rule-based patterns"""
        if not content or not content.strip():
            return "", {"patterns_applied": 0, "total_replacements": 0, "removed_sections": [], "confidence_score": 0.0}

        # Protect fenced code blocks + inline code before any pattern runs
        # (and before whitespace normalization) so cleaning patterns can
        # never match content that merely *looks* like navigation/boilerplate
        # inside a code example. See _CodeSpanProtector for rationale.
        protector = _CodeSpanProtector()
        cleaned = protector.protect(content)
        metadata = {
            "patterns_applied": 0,
            "total_replacements": 0,
            "removed_sections": [],
            "confidence_scores": []
        }

        for pattern in self.registry.get_enabled_patterns():
            result, count = pattern.apply(cleaned)
            if count > 0:
                cleaned = result
                metadata["patterns_applied"] += 1
                metadata["total_replacements"] += count
                metadata["removed_sections"].append(pattern.name)
                metadata["confidence_scores"].append(pattern.confidence)

        if metadata["confidence_scores"]:
            metadata["confidence_score"] = sum(metadata["confidence_scores"]) / len(metadata["confidence_scores"])
        else:
            metadata["confidence_score"] = 1.0

        cleaned = self._normalize_whitespace(cleaned)
        cleaned = protector.restore(cleaned)
        cleaned = self._extract_main_content(cleaned)
        metadata["structure_score"] = self._calculate_structure_score(cleaned)

        return cleaned, metadata

    def _normalize_whitespace(self, content: str) -> str:
        """Normalize whitespace in content"""
        lines = [line.rstrip() for line in content.split('\n')]
        normalized = []
        blank_count = 0
        for line in lines:
            if not line.strip():
                blank_count += 1
                # Collapse runs of blank lines to a single blank line (markdown
                # standard) — never emit 3+ consecutive newlines.
                if blank_count <= 1:
                    normalized.append(line)
            else:
                blank_count = 0
                normalized.append(line)
        return '\n'.join(normalized)

    def _extract_main_content(self, content: str) -> str:
        """Extract main documentation content"""
        lines = content.split('\n')
        start_idx = 0
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped and not stripped.startswith('---') and stripped != '===':
                start_idx = i
                break

        end_idx = len(lines) - 1
        for i in range(len(lines) - 1, -1, -1):
            stripped = lines[i].strip()
            if stripped and not stripped.startswith('---') and stripped != '===':
                end_idx = i + 1
                break

        return '\n'.join(lines[start_idx:end_idx])

    def _calculate_structure_score(self, content: str) -> float:
        """Calculate content structure quality score"""
        if not content:
            return 0.0

        score = 0.0
        max_score = 4.0

        header_count = len(re.findall(r'^#{1,6}\s+\S', content, re.MULTILINE))
        score += min(1.0, header_count / 3)

        code_block_count = len(re.findall(r'```[\s\S]*?```', content))
        score += min(1.0, code_block_count / 2)

        list_item_count = len(re.findall(r'^\s*[-*+]\s+', content, re.MULTILINE))
        score += min(1.0, list_item_count / 5)

        paragraph_count = len([p for p in content.split('\n\n') if p.strip()])
        score += min(1.0, paragraph_count / 3)

        return score / max_score


class PostScraperCleaner:
    """Main orchestrator for document cleaning operations"""

    def __init__(
        self,
        config: CleaningConfig,
        progress_callback: Callable | None = None
    ):
        """Initialize PostScraperCleaner"""
        self.config = config
        self.progress_callback = progress_callback
        self.rule_cleaner = RuleBasedCleaner(config)

        # Phase 2: Initialize LLM validator if enabled
        self.llm_validator = None
        if config.enable_llm_validation and LLMValidator:
            llm_config = LLMConfig(
                api_key=config.openai_api_key,
                rate_limit_rpm=config.rate_limit_rpm
            )
            self.llm_validator = LLMValidator(llm_config)
            logger.info("LLM validator initialized")

        # Phase 2: Initialize intelligent content analyzer if LLM enabled
        self.intelligent_cleaner = None
        if config.enable_llm_validation and IntelligentContentAnalyzer and LLMConfig:
            llm_config = LLMConfig(
                api_key=config.openai_api_key,
                rate_limit_rpm=config.rate_limit_rpm,
                model="gpt-4o",
                temperature=0.1,
                max_tokens=1500
            )
            self.intelligent_cleaner = IntelligentContentAnalyzer(llm_config)
            logger.info("Intelligent content analyzer initialized with GPT-4o")

        # Phase 2: Initialize chunk optimizer if enabled
        self.chunk_optimizer = None
        if config.enable_chunk_optimization and ChunkOptimizer:
            self.chunk_optimizer = ChunkOptimizer(
                chunk_size=config.target_chunk_size,
                overlap=config.overlap_size
            )
            logger.info("Chunk optimizer initialized")

        self.stats = {
            "total_processed": 0,
            "total_success": 0,
            "total_failed": 0,
            "total_bytes_before": 0,
            "total_bytes_after": 0,
            "total_processing_time": 0.0,
            "total_llm_cost": 0.0,
            "total_chunks_created": 0,
        }

        logger.info("PostScraperCleaner initialized")

    def clean_document(self, input_path: Path, output_path: Path) -> CleaningResult:
        """Clean a single document"""
        result = CleaningResult(
            input_file=input_path,
            output_file=output_path
        )

        start_time = time.time()

        try:
            if not input_path.exists():
                raise FileNotFoundError(f"Input file not found: {input_path}")

            if input_path.suffix.lower() != '.md':
                raise ValueError(f"Input file must be markdown (.md): {input_path}")

            logger.info(f"Processing: {input_path.name}")
            with open(input_path, 'r', encoding='utf-8') as f:
                content = f.read()

            result.original_size = len(content)
            self.stats["total_bytes_before"] += result.original_size

            # Pass 1: Intelligent content analysis (optional, LLM-powered)
            # IMPORTANT: Run this FIRST on original content to get accurate line numbers
            if self.intelligent_cleaner:
                try:
                    logger.info(f"Applying intelligent content analysis to {input_path.name}")
                    analysis = self.intelligent_cleaner.analyze_structure(
                        content,  # Use ORIGINAL content, not cleaned
                        filename=input_path.name
                    )
                    cleaned_content = self.intelligent_cleaner.extract_main_content(
                        content,  # Use ORIGINAL content
                        analysis
                    )
                    result.llm_cost = analysis.analysis_cost
                    self.stats["total_llm_cost"] += analysis.analysis_cost

                    # Add analysis metadata to result
                    result.removed_sections.extend([
                        f"{s.section_type}:{s.start_line}-{s.end_line}"
                        for s in analysis.sections_to_remove
                    ])

                    logger.info(f"Intelligent analysis: {len(analysis.sections_to_remove)} sections removed")
                except Exception as e:
                    logger.warning(f"Intelligent content analysis failed: {e}")
                    result.warnings.append(f"Intelligent analysis error: {e}")
                    # Fallback to original content if LLM fails
                    cleaned_content = content
            else:
                cleaned_content = content

            # Pass 2: Rule-based cleaning (universal patterns) on LLM-cleaned content
            if cleaned_content:
                cleaned_content, metadata = self.rule_cleaner.clean(cleaned_content)
                result.rule_based_cleaning = True
                result.removed_sections.extend(metadata["removed_sections"])
                result.structure_score = metadata["structure_score"]

            result.content_quality_score = self._calculate_content_quality(cleaned_content)
            result.chunk_optimization_score = self._calculate_chunk_score(cleaned_content)

            # Phase 2: LLM Validation (optional)
            # Skip if intelligent analyzer already ran — running both is
            # redundant and double-counts LLM costs (see issue #11).
            if self.llm_validator and not self.intelligent_cleaner:
                try:
                    llm_result = self.llm_validator.validate_content(
                        cleaned_content,
                        metadata={"original_size": result.original_size}
                    )
                    result.llm_validation_used = True
                    result.llm_validation = llm_result.to_dict() if hasattr(llm_result, 'to_dict') else {"is_valid": True, "confidence": 0.7}
                    validation_cost = llm_result.cost if hasattr(llm_result, 'cost') else 0.0
                    result.llm_cost += validation_cost
                    self.stats["total_llm_cost"] += validation_cost
                except Exception as e:
                    logger.warning(f"LLM validation failed: {e}")
                    result.warnings.append(f"LLM validation error: {e}")

            # Phase 2: Chunk Optimization (optional)
            if self.chunk_optimizer:
                try:
                    optimized_content, chunk_meta = self.chunk_optimizer.optimize(
                        cleaned_content,
                        preserve_structure=True
                    )
                    result.chunk_optimization_used = True
                    result.chunk_metadata = chunk_meta.to_dict() if hasattr(chunk_meta, 'to_dict') else {}
                    self.stats["total_chunks_created"] += chunk_meta.total_chunks if hasattr(chunk_meta, 'total_chunks') else 0
                    cleaned_content = optimized_content
                except Exception as e:
                    logger.warning(f"Chunk optimization failed: {e}")
                    result.warnings.append(f"Chunk optimization error: {e}")

            output_path.parent.mkdir(parents=True, exist_ok=True)
            with open(output_path, 'w', encoding='utf-8') as f:
                f.write(cleaned_content)

            result.cleaned_size = len(cleaned_content)
            result.calculate_reduction()
            result.success = True

            logger.info(f"Cleaned {input_path.name}: {result.reduction_percentage:.1f}% reduction")

        except Exception as e:
            result.success = False
            result.error_message = str(e)
            logger.error(f"Error cleaning {input_path.name}: {e}")

        finally:
            result.processing_time = time.time() - start_time
            self._update_statistics(result)

        return result

    def clean_batch(
        self,
        input_folder: Path,
        output_folder: Path,
        pattern: str = "*.md"
    ) -> list[CleaningResult]:
        """Clean multiple documents in batch"""
        if not input_folder.exists():
            raise FileNotFoundError(f"Input folder not found: {input_folder}")

        input_files = list(input_folder.glob(pattern))
        if not input_files:
            logger.warning(f"No files matching '{pattern}' in {input_folder}")
            return []

        logger.info(f"Processing {len(input_files)} files from {input_folder}")

        results = []

        for i, input_path in enumerate(input_files):
            output_path = output_folder / input_path.name
            result = self.clean_document(input_path, output_path)
            results.append(result)

            if self.progress_callback:
                self.progress_callback({
                    "type": "progress",
                    "processed": i + 1,
                    "total": len(input_files),
                    "current_file": input_path.name
                })

        return results

    def _calculate_content_quality(self, content: str) -> float:
        """Calculate overall content quality score"""
        if not content:
            return 0.0

        score = 0.0
        word_count = len(content.split())
        score += min(1.0, word_count / 100)

        if '```' in content:
            score += 0.5

        if re.search(r'^#{1,6}\s+', content, re.MULTILINE):
            score += 0.3

        if re.search(r'^\s*[-*+]\s+', content, re.MULTILINE):
            score += 0.2

        return min(1.0, score / 2.0)

    def _calculate_chunk_score(self, content: str) -> float:
        """Calculate how well content fits chunking strategy"""
        if not content:
            return 0.0

        content_size = len(content)
        target = self.config.target_chunk_size

        if content_size < target * 0.5:
            return 0.5
        elif content_size <= target * 1.5:
            return 1.0
        else:
            chunks_needed = content_size / target
            return max(0.3, 1.0 / chunks_needed)

    def _update_statistics(self, result: CleaningResult) -> None:
        """Update running statistics"""
        self.stats["total_processed"] += 1
        if result.success:
            self.stats["total_success"] += 1
            self.stats["total_bytes_after"] += result.cleaned_size
        else:
            self.stats["total_failed"] += 1

        self.stats["total_processing_time"] += result.processing_time

    def clean_directory_tree(
        self,
        input_root: Path,
        output_root: Path,
        pattern: str = "**/*.md"
    ) -> list[CleaningResult]:
        """
        Process directory tree with mirrored structure and '_cleaned' suffix.

        Example:
            Input:  /input/docs/chroma/file.md
            Output: /output/docs/chroma_cleaned/file.md

        Args:
            input_root: Root input directory
            output_root: Root output directory
            pattern: Glob pattern for finding files (default: **/*.md for recursive)

        Returns:
            List of CleaningResult objects
        """
        input_root = Path(input_root)
        output_root = Path(output_root)

        if not input_root.exists():
            logger.error(f"Input directory not found: {input_root}")
            return []

        if not input_root.is_dir():
            logger.error(f"Input path is not a directory: {input_root}")
            return []

        # Find all markdown files recursively
        input_files = sorted(list(input_root.glob(pattern)))

        if not input_files:
            logger.warning(f"No files matching '{pattern}' in {input_root}")
            return []

        logger.info(f"Processing {len(input_files)} files from {input_root}")
        logger.info(f"Mirroring directory structure to {output_root} with '_cleaned' suffix")

        results = []

        for i, input_file in enumerate(input_files, 1):
            try:
                # Calculate relative path from input root
                rel_path = input_file.relative_to(input_root)

                # Transform directory names by appending '_cleaned'
                # Example: docs/chroma/file.md -> docs/chroma_cleaned/file.md
                transformed_parts = []
                for part in rel_path.parts[:-1]:  # All parts except the filename
                    transformed_parts.append(f"{part}_cleaned")

                # Add the filename back (without modification)
                transformed_parts.append(rel_path.parts[-1])

                # Build output path
                output_file = output_root / Path(*transformed_parts)

                # Log the transformation
                logger.info(f"[{i}/{len(input_files)}] {rel_path} -> {output_file.relative_to(output_root)}")

                # Process the file
                result = self.clean_document(input_file, output_file)
                results.append(result)

                # Progress callback
                if self.progress_callback:
                    self.progress_callback({
                        "type": "progress",
                        "processed": i,
                        "total": len(input_files),
                        "current_file": str(rel_path),
                        "output_file": str(output_file.relative_to(output_root))
                    })

            except Exception as e:
                logger.error(f"Error processing {input_file}: {e}")
                result = CleaningResult(
                    input_file=input_file,
                    success=False,
                    error_message=str(e)
                )
                results.append(result)

        # Print summary
        successful = sum(1 for r in results if r.success)
        failed = len(results) - successful
        total_cost = sum(r.llm_cost for r in results)

        logger.info(f"\n{'='*80}")
        logger.info("Directory tree processing complete:")
        logger.info(f"✅ Successful: {successful}/{len(results)}")
        logger.info(f"❌ Failed: {failed}/{len(results)}")
        logger.info(f"💰 Total LLM cost: ${total_cost:.6f}")
        logger.info(f"📁 Output: {output_root}")
        logger.info(f"{'='*80}\n")

        return results

    def get_statistics(self) -> dict:
        """Get processing statistics"""
        stats = self.stats.copy()

        if stats["total_processed"] > 0:
            stats["success_rate"] = stats["total_success"] / stats["total_processed"]
            stats["average_processing_time"] = (
                stats["total_processing_time"] / stats["total_processed"]
            )
        else:
            stats["success_rate"] = 0.0
            stats["average_processing_time"] = 0.0

        if stats["total_bytes_before"] > 0:
            stats["overall_reduction_percentage"] = (
                (stats["total_bytes_before"] - stats["total_bytes_after"]) /
                stats["total_bytes_before"] * 100
            )
        else:
            stats["overall_reduction_percentage"] = 0.0

        return stats
