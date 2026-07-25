"""
Regression tests for cleaning-hardening fixes on
fix/api-auth-ssrf-hardening (src/docscraper/cleaning/ only).

  Fix A (CRITICAL) -- RuleBasedCleaner.clean() now protects fenced code
                       blocks and inline code from the 26 regex patterns
                       (and from whitespace normalization) via
                       _CodeSpanProtector, mirroring the placeholder
                       approach already used by the older
                       core/processor.py::DocumentCleaner.

Fix B (ReDoS/DOTALL audit) and Fix C (fail-loud LLM JSON parsing) tests
are added to this same file in follow-up commits.

Every test in this file is scoped to src/docscraper/cleaning/ -- no
imports from api/, dashboard/, or src/docscraper/core/.
"""

from __future__ import annotations

from docscraper.cleaning.cleaner import (
    CleaningConfig,
    RuleBasedCleaner,
    _CodeSpanProtector,
)
from docscraper.cleaning.rules import (
    PatternRegistry,
)


def _make_cleaner() -> RuleBasedCleaner:
    config = CleaningConfig(enable_llm_validation=False, enable_chunk_optimization=False)
    return RuleBasedCleaner(config)


# ---------------------------------------------------------------------------
# FIX A -- Code-block / inline-code protection
# ---------------------------------------------------------------------------


class TestCodeSpanProtectorRoundtrip:
    """Direct (white-box) tests for _CodeSpanProtector's extraction logic."""

    def test_simple_fenced_block_roundtrips_byte_identical(self) -> None:
        protector = _CodeSpanProtector()
        doc = "Intro\n```python\nx = 1\ny = 2\n```\nOutro\n"

        protected = protector.protect(doc)
        assert "```" not in protected  # block replaced by an opaque placeholder
        restored = protector.restore(protected)

        assert restored == doc

    def test_unclosed_fence_runs_to_end_of_document(self) -> None:
        """Per CommonMark, an unterminated fence extends to EOF rather than
        being left as unprotected plain text."""
        protector = _CodeSpanProtector()
        doc = "Intro\n```python\ndef f():\n    pass\n"

        protected = protector.protect(doc)
        restored = protector.restore(protected)

        assert restored == doc
        # The whole unterminated tail became a single placeholder, so there
        # is exactly one code-block placeholder and no leftover ``` marker.
        assert protected.count("\x00DSCRAPER_CODEBLOCK_") == 1

    def test_fence_with_more_than_three_backticks(self) -> None:
        """A 4-backtick fence must only be closed by another 4+ backtick run
        -- a nested 3-backtick example inside it must NOT close it early."""
        protector = _CodeSpanProtector()
        doc = (
            "Docs:\n"
            "````markdown\n"
            "Here is how to write a fenced code block:\n"
            "```python\n"
            "print(1)\n"
            "```\n"
            "````\n"
            "After.\n"
        )

        protected = protector.protect(doc)
        restored = protector.restore(protected)

        assert restored == doc
        # The nested 3-backtick example must be swallowed into the SAME
        # placeholder as the outer 4-backtick fence, not treated as its own
        # separate (and therefore unbalanced) block.
        assert protected.count("\x00DSCRAPER_CODEBLOCK_") == 1

    def test_indented_fence_inside_list_item(self) -> None:
        protector = _CodeSpanProtector()
        doc = "- Item\n\n    ```python\n    x = 1\n    ```\n\nAfter list.\n"

        protected = protector.protect(doc)
        restored = protector.restore(protected)

        assert restored == doc
        assert "x = 1" not in protected  # content is opaque while protected

    def test_tilde_fence_supported(self) -> None:
        protector = _CodeSpanProtector()
        doc = "Before\n~~~bash\necho hi\n~~~\nAfter\n"

        protected = protector.protect(doc)
        restored = protector.restore(protected)

        assert restored == doc

    def test_inline_code_span_roundtrips(self) -> None:
        protector = _CodeSpanProtector()
        doc = "See `git status` for details.\n"

        protected = protector.protect(doc)
        assert "`git status`" not in protected
        restored = protector.restore(protected)

        assert restored == doc

    def test_double_backtick_inline_span_with_literal_backtick(self) -> None:
        protector = _CodeSpanProtector()
        doc = "Use ``the ` character`` carefully.\n"

        protected = protector.protect(doc)
        restored = protector.restore(protected)

        assert restored == doc

    def test_placeholders_never_match_any_of_the_26_cleaning_patterns(self) -> None:
        """Actively verify (per the task's explicit requirement) that the
        placeholder tokens themselves cannot be matched by any registered
        pattern -- protecting content behind a placeholder that itself
        triggers a pattern would defeat the whole fix."""
        registry = PatternRegistry()
        protector = _CodeSpanProtector()
        placeholders = [protector._block_placeholder(i) for i in range(10)] + [
            protector._inline_placeholder(i) for i in range(10)
        ]

        for pattern in registry.patterns:
            for placeholder in placeholders:
                _, count = pattern.apply(placeholder)
                assert count == 0, (
                    f"placeholder {placeholder!r} unexpectedly triggered "
                    f"pattern {pattern.name!r}"
                )


class TestRuleBasedCleanerProtectsCodeBlocks:
    """End-to-end (black-box) tests through RuleBasedCleaner.clean()."""

    def test_code_block_content_that_would_trigger_a_pattern_survives_byte_identical(
        self,
    ) -> None:
        """The exact scenario from the bug report: a fenced code block whose
        CONTENT looks like navigation/UI boilerplate to the regex patterns
        must be preserved byte-for-byte, not stripped.

        This test would have FAILED before Fix A: helpful_feedback_widget
        and broken_link_fragments both match unprotected code content (see
        TestPatternsDoMatchUnprotectedCodeContent below for the isolated
        proof), so the old cleaner would have mutated these blocks.
        """
        markdown_block = "```markdown\n](https://example.com)\n```"
        cli_output_block = "```text\nWas this page helpful?\nYes\n```"

        doc = (
            "# Example Doc\n\n"
            "Here is a broken markdown link fragment shown as a teaching "
            "example:\n\n"
            f"{markdown_block}\n\n"
            "And here is sample CLI output an author captured verbatim:\n\n"
            f"{cli_output_block}\n\n"
            "This is the real content that must remain.\n"
        )

        cleaner = _make_cleaner()
        cleaned, _metadata = cleaner.clean(doc)

        assert markdown_block in cleaned
        assert cli_output_block in cleaned
        assert "This is the real content that must remain." in cleaned

    def test_blank_lines_inside_code_block_are_not_collapsed(self) -> None:
        """_normalize_whitespace collapses runs of blank lines to one --
        that must not reach INSIDE a fenced code block."""
        doc = (
            "# Title\n\n\n"
            "```python\n"
            "def f():\n"
            "\n\n"
            "    return 1\n"
            "```\n\n\n"
            "Trailing paragraph.\n"
        )

        cleaner = _make_cleaner()
        cleaned, _metadata = cleaner.clean(doc)

        assert "def f():\n\n\n    return 1" in cleaned
        # Outside the code block, blank-line runs ARE still collapsed.
        assert "\n\n\n" not in cleaned.replace("def f():\n\n\n    return 1", "")

    def test_inline_code_content_is_not_mutated_by_patterns(self) -> None:
        doc = "Run this: `Was this page helpful?` is just an example string.\n"

        cleaner = _make_cleaner()
        cleaned, _metadata = cleaner.clean(doc)

        assert "`Was this page helpful?`" in cleaned


class TestPatternsDoMatchUnprotectedCodeContent:
    """Isolates the raw vulnerability: proves the named patterns DO match
    code-example content when applied directly (i.e. without protection),
    which is why Fix A is necessary."""

    def test_helpful_feedback_widget_matches_raw_code_content(self) -> None:
        registry = PatternRegistry()
        pattern = registry.get_pattern("helpful_feedback_widget")
        raw_code_content = "Was this page helpful?\nYes\n"

        _, count = pattern.apply(raw_code_content)

        assert count == 1

    def test_broken_link_fragments_matches_raw_code_content(self) -> None:
        registry = PatternRegistry()
        pattern = registry.get_pattern("broken_link_fragments")
        raw_code_content = "](https://example.com)\n"

        _, count = pattern.apply(raw_code_content)

        assert count == 1
