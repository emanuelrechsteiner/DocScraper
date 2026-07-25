"""Directory structure mirroring tests for ``PostScraperCleaner.clean_directory_tree``.

Tests that ``clean_directory_tree`` mirrors an input directory structure with
a ``_cleaned`` suffix appended to every subdirectory name (never to the
filename), recursively, and leaves root-level files unaffected.

Example:
    Input:  /input/docs/chroma/file.md
    Output: /output/docs/chroma_cleaned/file.md

Rewrite note (test-quality audit): the previous version of this file was a
manual smoke-test script (a bare function returning ``True``/``False``,
requiring a real ``OPENAI_API_KEY`` and a hardcoded absolute path specific to
one developer's machine, e.g.
``/Volumes/NvME-Satechi/Documentation/2025_Emanuels_Tech_Stack_Docs``).
Because it *returned* instead of *asserted*, pytest only emitted a
``PytestReturnNotNoneWarning`` and always reported the test as PASSED,
regardless of what the code under test actually did. It also could not run
in this environment or CI (`OPENAI_API_KEY` unset, directory absent) without
vacuously "passing" for the wrong reason. This version exercises the exact
same production method (``clean_directory_tree`` in
``src/docscraper/cleaning/cleaner.py``) with real assertions, fully offline
(``enable_llm_validation=False`` — no OpenAI calls, no personal-machine
paths — see ``testing-quality.md``: never call real APIs in unit tests).

Investigation finding: despite this file's name and the module docstring
above referencing "directory mirroring," the code path it exercises has
*never* been ``src/docscraper/core/processor.py``. It has always been
``PostScraperCleaner.clean_directory_tree`` in
``src/docscraper/cleaning/cleaner.py`` — a separate class with its own,
independent mirroring implementation. ``DocumentPostProcessor`` (home of
``_relative_to_input_dir`` / ``save_processed_documents``) is not imported or
invoked anywhere in this file. See the accompanying fix report for the full
note on this discrepancy.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from docscraper.cleaning.cleaner import CleaningConfig, PostScraperCleaner


def _offline_cleaner() -> PostScraperCleaner:
    """Build a ``PostScraperCleaner`` that never calls an external API.

    LLM validation and chunk optimization are both disabled, so only
    deterministic, offline rule-based cleaning plus the directory-mirroring
    logic under test in ``clean_directory_tree`` run.

    Returns:
        A ``PostScraperCleaner`` configured for fully offline unit testing.
    """
    config = CleaningConfig(
        remove_navigation=True,
        remove_headers_footers=True,
        remove_boilerplate=True,
        enable_llm_validation=False,
        enable_chunk_optimization=False,
    )
    return PostScraperCleaner(config)


@pytest.fixture
def nested_docs_tree(tmp_path: Path) -> Path:
    """A two-level-deep input tree mirroring a real scrape layout.

    Layout:
        input/root-notes.md             (top-level, no subdirectory)
        input/en/getting-started.md     (one level deep)
        input/en/docs/api-reference.md  (two levels deep)

    Args:
        tmp_path: Pytest's per-test temporary directory.

    Returns:
        Path to the ``input`` root directory.
    """
    input_root = tmp_path / "input"
    (input_root / "en" / "docs").mkdir(parents=True)

    (input_root / "root-notes.md").write_text(
        "# Root Notes\n\nTop-level file, no subdirectory.\n"
    )
    (input_root / "en" / "getting-started.md").write_text(
        "# Getting Started\n\nOne level deep.\n\n## Install\n\nRun the setup.\n"
    )
    (input_root / "en" / "docs" / "api-reference.md").write_text(
        "# API Reference\n\nTwo levels deep.\n\n## Endpoints\n\nList of routes.\n"
    )
    return input_root


class TestDirectoryMirroring:
    """Real, offline assertions for ``clean_directory_tree``."""

    def test_mirrors_nested_directories_with_cleaned_suffix(
        self, nested_docs_tree: Path, tmp_path: Path
    ) -> None:
        """Every directory segment (never the filename) gains a ``_cleaned``
        suffix, recursively, and root-level files are left where they are."""
        output_root = tmp_path / "output"

        results = _offline_cleaner().clean_directory_tree(
            input_root=nested_docs_tree,
            output_root=output_root,
            pattern="**/*.md",
        )

        assert len(results) == 3
        failures = [(r.input_file, r.error_message) for r in results if not r.success]
        assert failures == [], f"unexpected cleaning failures: {failures}"

        assert (output_root / "root-notes.md").is_file()
        assert (output_root / "en_cleaned" / "getting-started.md").is_file()
        assert (
            output_root / "en_cleaned" / "docs_cleaned" / "api-reference.md"
        ).is_file()

        # The un-suffixed directory names must not appear in the output tree
        # at all -- this proves the transform renames each directory rather
        # than copying alongside an un-suffixed original.
        assert not (output_root / "en").exists()
        assert not (output_root / "docs").exists()

    def test_cleaned_output_files_contain_processed_content(
        self, nested_docs_tree: Path, tmp_path: Path
    ) -> None:
        """The mirrored files are real cleaned output, not empty placeholders."""
        output_root = tmp_path / "output"

        _offline_cleaner().clean_directory_tree(
            input_root=nested_docs_tree,
            output_root=output_root,
            pattern="**/*.md",
        )

        cleaned = (output_root / "en_cleaned" / "getting-started.md").read_text()
        assert cleaned.strip() != ""
        assert "# Getting Started" in cleaned

    def test_missing_input_directory_returns_empty_results(
        self, tmp_path: Path
    ) -> None:
        """A nonexistent input root is a graceful empty result, not a crash."""
        results = _offline_cleaner().clean_directory_tree(
            input_root=tmp_path / "does-not-exist",
            output_root=tmp_path / "output",
        )
        assert results == []

    def test_empty_directory_returns_empty_results(self, tmp_path: Path) -> None:
        """A directory with no matching files returns an empty list, not an
        error, and creates no output."""
        empty_input = tmp_path / "empty-input"
        empty_input.mkdir()
        output_root = tmp_path / "output"

        results = _offline_cleaner().clean_directory_tree(
            input_root=empty_input, output_root=output_root
        )

        assert results == []
        assert not output_root.exists()
