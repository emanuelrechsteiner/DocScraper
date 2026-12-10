"""
Regression tests for cleaning-hardening fixes on
fix/api-auth-ssrf-hardening (src/docscraper/cleaning/ only).

  Fix A (CRITICAL) -- RuleBasedCleaner.clean() now protects fenced code
                       blocks and inline code from the 26 regex patterns
                       (and from whitespace normalization) via
                       _CodeSpanProtector, mirroring the placeholder
                       approach already used by the older
                       core/processor.py::DocumentCleaner.
  Fix B (HIGH)     -- CleaningPattern.dotall is now a per-pattern opt-in
                       (default False) instead of a blanket
                       re.MULTILINE | re.DOTALL on every pattern. Several
                       line-oriented patterns had their '.'/'.+?'/'.*?'
                       wildcards bounded to '[^\\n]' so they cannot cross
                       line boundaries under DOTALL-style matching.
  Fix C (MEDIUM)   -- LLMValidator._parse_validation_response() no longer
                       treats an unparseable LLM response as a passed
                       validation (is_valid=True); per fail-loud.md it now
                       reports is_valid=False with low confidence and logs
                       the parse failure with a truncated response snippet.

Every test in this file is scoped to src/docscraper/cleaning/ -- no
imports from api/, dashboard/, or src/docscraper/core/.
"""

from __future__ import annotations

import logging
import time

import pytest

from docscraper.cleaning.cleaner import (
    CleaningConfig,
    RuleBasedCleaner,
    _CodeSpanProtector,
)
from docscraper.cleaning.rules import (
    CleaningPattern,
    PatternCategory,
    PatternRegistry,
)
from docscraper.cleaning.llm import LLMConfig, LLMValidator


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


# ---------------------------------------------------------------------------
# FIX B -- ReDoS hardening / DOTALL audit
# ---------------------------------------------------------------------------


class TestDotallIsPerPatternOptIn:
    def test_dotall_defaults_to_false(self) -> None:
        pattern = CleaningPattern(
            name="test_default",
            pattern=r"foo.*bar",
            replacement="",
            confidence=0.9,
            category=PatternCategory.REDUNDANT,
            description="test",
        )
        assert pattern.dotall is False
        # '.' must NOT cross a newline with the default flags.
        result, count = pattern.apply("foo\nbar")
        assert count == 0
        assert result == "foo\nbar"

    def test_dotall_true_is_still_available_when_explicitly_requested(self) -> None:
        pattern = CleaningPattern(
            name="test_explicit_dotall",
            pattern=r"foo.*bar",
            replacement="X",
            confidence=0.9,
            category=PatternCategory.REDUNDANT,
            description="test",
            dotall=True,
        )
        result, count = pattern.apply("foo\nbar")
        assert count == 1
        assert result == "X"

    def test_no_active_pattern_needs_dotall_after_the_audit(self) -> None:
        """All 26 shipped patterns were audited (see rules.py comments);
        only cookie_banner needed cross-line matching and it now achieves
        that via explicit length-bounded [\\s\\S]{0,N}? groups instead of
        the flag. So the shipped registry should not require dotall=True
        anywhere."""
        registry = PatternRegistry()
        dotall_patterns = [p.name for p in registry.patterns if p.dotall]
        assert dotall_patterns == []


class TestTocNavCorrectnessRegression:
    """Fix B is not just a performance fix -- the blanket DOTALL flag was
    also a CORRECTNESS bug: '.' crossing newlines let toc_nav's greedy
    '.*' swallow content far past the intended list, including unrelated
    subsequent sections. This test fails on the pre-fix pattern (verified
    manually against the original `.*` + DOTALL regex, which consumes the
    entire remainder of the document) and passes after bounding '.' to
    '[^\\n]'."""

    def test_toc_nav_does_not_swallow_content_after_a_blank_line(self) -> None:
        doc = (
            "Contents\n"
            "- Item A\n"
            "- Item B\n"
            "\n"
            "## Real Section\n"
            "\n"
            "This paragraph must survive cleaning.\n"
        )

        cleaner = _make_cleaner()
        cleaned, metadata = cleaner.clean(doc)

        assert "toc_nav" in metadata["removed_sections"]
        assert "## Real Section" in cleaned
        assert "This paragraph must survive cleaning." in cleaned

    def test_toc_nav_still_removes_a_legitimate_table_of_contents(self) -> None:
        registry = PatternRegistry()
        pattern = registry.get_pattern("toc_nav")
        doc = "Contents\n- Item A\n- Item B\n- Item C\n"

        result, count = pattern.apply(doc)

        assert count == 1
        assert "Item A" not in result


class TestRedosAdversarialInputTerminatesQuickly:
    """Timing-based regression guard: a large, adversarially-shaped
    multi-pattern document (thousands of unterminated list-like lines
    across toc_nav/related_links/social_share triggers -- the exact shape
    that carried nested-quantifier risk under the old blanket-DOTALL
    compilation) must still clean in well under a second. The threshold
    (5s) is deliberately generous to avoid CI flakiness while remaining
    far below what would indicate pathological (quadratic/exponential)
    backtracking."""

    def test_large_adversarial_toc_and_related_block_terminates_within_threshold(
        self,
    ) -> None:
        toc_block = "Contents\n" + ("- " + ("x" * 40) + "\n") * 3000
        related_block = "Related\n" + ("- [" + ("y" * 40) + "](url)\n") * 3000
        share_block = "Share this: " + ("[icon](url) " * 500) + "\n"
        adversarial_doc = toc_block + related_block + share_block

        cleaner = _make_cleaner()

        start = time.time()
        cleaner.clean(adversarial_doc)
        elapsed = time.time() - start

        assert elapsed < 5.0, (
            f"cleaning the adversarial document took {elapsed:.2f}s, "
            "which suggests pathological regex backtracking has regressed"
        )


# ---------------------------------------------------------------------------
# FIX C -- Fail-loud JSON parsing in LLMValidator
# ---------------------------------------------------------------------------


def _make_validator() -> LLMValidator:
    return LLMValidator(LLMConfig())


class TestParseValidationResponse:
    def test_parses_well_formed_json(self) -> None:
        validator = _make_validator()
        response = (
            '{"is_valid": false, "confidence": 0.42, "issues": ["x"], '
            '"suggestions": ["y"], "validation_type": "quality"}'
        )

        result = validator._parse_validation_response(response)

        assert result.is_valid is False
        assert result.confidence == pytest.approx(0.42)
        assert result.issues == ["x"]
        assert result.suggestions == ["y"]
        assert result.validation_type == "quality"

    def test_parses_json_wrapped_in_markdown_fence(self) -> None:
        """Mirrors IntelligentContentAnalyzer's find('{')/rfind('}')
        extraction -- tolerates a ```json fence around the JSON payload
        even though the prompt asked for raw JSON."""
        validator = _make_validator()
        response = 'Sure, here you go:\n```json\n{"is_valid": true, "confidence": 0.9}\n```\n'

        result = validator._parse_validation_response(response)

        assert result.is_valid is True
        assert result.confidence == pytest.approx(0.9)

    def test_unparseable_response_is_fail_loud_not_silently_valid(self) -> None:
        """This is the exact bug from the ticket: a response the model
        returns that isn't JSON at all must NOT be reported as a passed
        validation. Before the fix, this returned is_valid=True."""
        validator = _make_validator()
        response = "I'm sorry, I cannot comply with this request."

        result = validator._parse_validation_response(response)

        assert result.is_valid is False
        assert result.confidence < 0.5
        assert result.issues  # non-empty: the failure is reported, not hidden

    def test_malformed_truncated_json_is_fail_loud(self) -> None:
        validator = _make_validator()
        response = 'Result: {"is_valid": true, "confidence": '

        result = validator._parse_validation_response(response)

        assert result.is_valid is False
        assert result.confidence < 0.5

    def test_parse_failure_logs_error_with_truncated_snippet(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        validator = _make_validator()
        long_garbage = "not json at all " * 50  # far longer than 200 chars
        assert len(long_garbage) > 200

        with caplog.at_level(logging.ERROR, logger="docscraper.cleaning.llm"):
            result = validator._parse_validation_response(long_garbage)

        assert result.is_valid is False
        error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert error_records, "expected the parse failure to be logged at ERROR level"
        logged_message = error_records[-1].getMessage()
        assert "could not be parsed as JSON" in logged_message
        # The raw response must be truncated in the log, not dumped in full.
        assert long_garbage not in logged_message

    def test_missing_json_object_entirely_is_fail_loud(self) -> None:
        validator = _make_validator()
        response = "no braces here whatsoever"

        result = validator._parse_validation_response(response)

        assert result.is_valid is False
        assert result.confidence < 0.5
