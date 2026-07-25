"""Regression tests for the 2026-07 core-hardening pass (Fixes A-F).

Each test class below maps to one fix from the hardening task:

- TestFixA: dead ``MemoryAdaptiveDispatcher`` construction removed from
  ``DocumentationScraper.scrape_documentation``.
- TestFixB: ``DocumentSorter.classify_document`` retries transient OpenAI
  errors, propagates non-retryable ones, and aborts loudly on a sustained
  failure rate instead of silently degrading every document.
- TestFixC: ``DocumentStructurer`` rejects ``chunk_overlap >= chunk_size``.
- TestFixD: scraper output directories are created with ``parents=True``.
- TestFixE: ``DocumentPostProcessor`` normalizes paths before containment
  checks, and ``clean_filename`` bounds filename length.
- TestFixF: ``DocumentationScraper`` and ``SimpleDocumentationScraper``
  share a single implementation of their URL/filename/link/save helpers.
"""
from __future__ import annotations

import inspect
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai
import pytest
from tenacity import wait_none

from docscraper.core.processor import (
    ClassificationAbortedError,
    DocumentPostProcessor,
    DocumentSorter,
    DocumentStructurer,
    ProcessedDocument,
)
from docscraper.core.scraper import DocumentationScraper
from docscraper.core.simple import SimpleDocumentationScraper
from docscraper.utils import scraper_helpers


# ---------------------------------------------------------------------------
# Fix A -- dead MemoryAdaptiveDispatcher construction removed
# ---------------------------------------------------------------------------


class _FakeCrawlResult(SimpleNamespace):
    """Duck-typed stand-in for crawl4ai's CrawlResult."""


class _FakeAsyncWebCrawler:
    """Minimal async-context-manager crawler used to drive scrape_page/scrape_documentation
    without any real network access or the crawl4ai dispatcher machinery."""

    def __init__(self, html: str = "<html><head><title>T</title></head><body>hi</body></html>"):
        self._html = html
        self.arun_calls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def arun(self, url, config=None, **kwargs):
        self.arun_calls.append(url)
        return _FakeCrawlResult(
            success=True,
            error=None,
            html=self._html,
            cleaned_html=None,
            markdown="# hi",
        )


class TestFixA:
    """`scrape_documentation` no longer constructs a dead crawl4ai dispatcher."""

    def test_scraper_module_has_no_dead_dispatcher_imports(self):
        import docscraper.core.scraper as scraper_module

        for dead_name in ("RateLimiter", "CrawlerMonitor", "MemoryAdaptiveDispatcher", "DisplayMode"):
            assert not hasattr(scraper_module, dead_name), (
                f"{dead_name} should no longer be imported into scraper.py -- "
                "it was constructed but never wired into any crawl4ai call."
            )

    def test_installed_crawl4ai_arun_has_no_dispatcher_param(self):
        """Locks in the Fix A decision against the installed crawl4ai package.

        `arun()` (used per-page by `scrape_page`) has no `dispatcher` kwarg --
        only `arun_many()` / `MemoryAdaptiveDispatcher.run_urls()` accept one,
        and those take over the fetch step themselves, which would bypass the
        `scrape_page()` override hook `GUIScraper` depends on. If a future
        crawl4ai upgrade adds a `dispatcher` param to `arun()`, this test
        fails and the Fix A decision should be revisited.
        """
        from crawl4ai import AsyncWebCrawler

        sig = inspect.signature(AsyncWebCrawler.arun)
        assert "dispatcher" not in sig.parameters

    @pytest.mark.asyncio
    async def test_scrape_documentation_completes_without_dispatcher(self, tmp_path, monkeypatch):
        """The manual batch_size throttle alone is enough to drive a full scrape."""
        import docscraper.core.scraper as scraper_module

        fake_crawler = _FakeAsyncWebCrawler()
        monkeypatch.setattr(scraper_module, "AsyncWebCrawler", lambda *a, **kw: fake_crawler)

        doc_scraper = DocumentationScraper(output_dir=str(tmp_path / "out"))
        await doc_scraper.scrape_documentation("https://docs.example.com/start", max_pages=1)

        assert doc_scraper.visited_urls == {"https://docs.example.com/start"}
        assert (tmp_path / "out" / "_scrape_summary.json").exists()

    @pytest.mark.asyncio
    async def test_subclass_scrape_page_override_hook_still_used(self, tmp_path, monkeypatch):
        """Regression for the exact reason Fix A did NOT switch to arun_many():
        a subclass overriding `scrape_page` (as GUIScraper does) must still be
        invoked by `scrape_documentation`'s per-page loop."""
        import docscraper.core.scraper as scraper_module

        fake_crawler = _FakeAsyncWebCrawler()
        monkeypatch.setattr(scraper_module, "AsyncWebCrawler", lambda *a, **kw: fake_crawler)

        override_calls: list[str] = []

        class _LoggingScraper(DocumentationScraper):
            async def scrape_page(self, crawler, url):
                override_calls.append(url)
                return await super().scrape_page(crawler, url)

        sub_scraper = _LoggingScraper(output_dir=str(tmp_path / "out2"))
        await sub_scraper.scrape_documentation("https://docs.example.com/start", max_pages=1)

        assert override_calls == ["https://docs.example.com/start"]


# ---------------------------------------------------------------------------
# Fix B -- retry propagation + failure-rate abort in DocumentSorter
# ---------------------------------------------------------------------------


def _make_success_response(category: str) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=category))])


class _FakeChatCompletions:
    """Fake `client.chat.completions` returning/raising scripted responses."""

    def __init__(self, responses):
        self._responses = iter(responses)
        self.calls = 0

    async def create(self, **kwargs):
        self.calls += 1
        item = next(self._responses)
        if isinstance(item, Exception):
            raise item
        return item


class _FakeOpenAIClient:
    def __init__(self, responses):
        self.completions = _FakeChatCompletions(responses)
        self.chat = SimpleNamespace(completions=self.completions)


def _make_doc(idx: int) -> ProcessedDocument:
    return ProcessedDocument(
        file_path=f"doc_{idx}.md",
        original_url=f"https://docs.example.com/guides/doc-{idx}",
        title=f"Guide {idx}",
    )


@pytest.fixture(autouse=True)
def _fast_retries(monkeypatch):
    """Remove the real 4-10s exponential backoff so retry tests run instantly."""
    monkeypatch.setattr(DocumentSorter.classify_document.retry, "wait", wait_none())


class TestFixB:
    """DocumentSorter distinguishes retryable vs. non-retryable OpenAI errors
    and aborts loudly instead of silently degrading an entire run."""

    @pytest.mark.asyncio
    async def test_classify_document_retries_transient_errors_then_succeeds(self):
        doc = _make_doc(1)
        sorter = DocumentSorter(api_key=None)
        req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        timeout_err = openai.APITimeoutError(request=req)
        fake_client = _FakeOpenAIClient([timeout_err, timeout_err, _make_success_response("guides")])
        sorter.client = fake_client

        category = await sorter.classify_document(doc)

        assert category == "guides"
        assert fake_client.completions.calls == 3

    @pytest.mark.asyncio
    async def test_classify_document_does_not_retry_auth_errors(self):
        doc = _make_doc(1)
        sorter = DocumentSorter(api_key=None)
        req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        resp = httpx.Response(401, request=req, json={"error": {"message": "Invalid API key"}})
        auth_err = openai.AuthenticationError("Invalid API key", response=resp, body=None)
        fake_client = _FakeOpenAIClient([auth_err])
        sorter.client = fake_client

        with pytest.raises(openai.AuthenticationError):
            await sorter.classify_document(doc)

        # Exactly one attempt -- an invalid key will not resolve on retry.
        assert fake_client.completions.calls == 1

    @pytest.mark.asyncio
    async def test_persistent_auth_failure_aborts_run_loudly(self):
        """The core regression for Fix B: a permanently-broken API key must
        abort the run with a loud, aggregated error instead of silently
        falling back to rule-based classification for every document.

        Mirrors the task's own "5000 documents, invalid key" scenario at a
        test-friendly scale (200 docs): with `_CLASSIFICATION_ERROR_CHECK_WINDOW
        = 20` and a batch size of 8, the abort surfaces once the batch
        containing the 20th attempt finishes (i.e. within the first 3
        batches / 24 attempts) -- `asyncio.gather` waits for every
        concurrently-running task in that batch, so a handful of attempts
        beyond the window are expected, but processing must stop there
        rather than continuing through all 200 documents.
        """
        docs = [_make_doc(i) for i in range(200)]
        sorter = DocumentSorter(api_key=None)
        req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        resp = httpx.Response(401, request=req, json={"error": {"message": "Invalid API key"}})

        class _AlwaysFailingCompletions:
            def __init__(self):
                self.calls = 0

            async def create(self, **kwargs):
                self.calls += 1
                raise openai.AuthenticationError("Invalid API key", response=resp, body=None)

        completions = _AlwaysFailingCompletions()
        sorter.client = SimpleNamespace(chat=SimpleNamespace(completions=completions))

        with pytest.raises(ClassificationAbortedError):
            await sorter.sort_documents(docs)

        # Aborted within the first few batches -- nowhere near all 200
        # documents were silently reclassified via the rule-based fallback.
        assert completions.calls <= 32
        assert completions.calls < len(docs)

    @pytest.mark.asyncio
    async def test_unknown_category_falls_back_without_counting_as_api_failure(self):
        """An LLM returning a category outside the known set is a data-quality
        fallback (logged), not an API failure -- it must not count toward the
        abort threshold."""
        doc = _make_doc(1)
        sorter = DocumentSorter(api_key=None)
        fake_client = _FakeOpenAIClient([_make_success_response("not_a_real_category")])
        sorter.client = fake_client

        category = await sorter.classify_document(doc)

        assert category in sorter.categories
        assert sorter._api_failures == 0


# ---------------------------------------------------------------------------
# Fix C -- chunk_overlap must be smaller than chunk_size
# ---------------------------------------------------------------------------


class TestFixC:
    def test_rejects_overlap_equal_to_chunk_size(self):
        with pytest.raises(ValueError):
            DocumentStructurer(chunk_size=500, chunk_overlap=500)

    def test_rejects_overlap_greater_than_chunk_size(self):
        with pytest.raises(ValueError):
            DocumentStructurer(chunk_size=500, chunk_overlap=600)

    def test_accepts_valid_overlap(self):
        structurer = DocumentStructurer(chunk_size=500, chunk_overlap=100)
        assert structurer.chunk_size == 500
        assert structurer.chunk_overlap == 100

    def test_invalid_overlap_does_not_explode_chunk_count(self):
        """Direct evidence of the bug this fix prevents: without the guard,
        chunk_overlap >= chunk_size causes `current_size` to stay >=
        chunk_size after every overlap reset, producing a near-identical
        chunk per remaining word."""
        with pytest.raises(ValueError):
            structurer = DocumentStructurer(chunk_size=5, chunk_overlap=5)
            # If construction didn't raise, this call would have produced a
            # chunk count close to len(words), i.e. quadratic blowup.
            structurer._create_semantic_chunks(" ".join(f"word{i}" for i in range(200)), {})


# ---------------------------------------------------------------------------
# Fix D -- output directories created with parents=True
# ---------------------------------------------------------------------------


class TestFixD:
    def test_documentation_scraper_creates_nested_output_dir(self, tmp_path):
        nested = tmp_path / "a" / "b" / "c"
        assert not nested.exists()

        DocumentationScraper(output_dir=str(nested))

        assert nested.is_dir()

    def test_simple_documentation_scraper_creates_nested_output_dir(self, tmp_path):
        nested = tmp_path / "x" / "y" / "z"
        assert not nested.exists()

        SimpleDocumentationScraper(output_dir=str(nested))

        assert nested.is_dir()


# ---------------------------------------------------------------------------
# Fix E -- resolved-path containment check + bounded filenames
# ---------------------------------------------------------------------------


class TestFixE:
    def test_relative_to_input_dir_normalizes_mixed_relative_absolute(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        nested_dir = tmp_path / "relative_sub" / "nested"
        nested_dir.mkdir(parents=True)
        doc_file = nested_dir / "doc.md"
        doc_file.write_text("content")

        processor = DocumentPostProcessor(
            input_dir="relative_sub", output_dir=str(tmp_path / "output")
        )

        # doc.file_path given in ABSOLUTE form while input_dir was
        # constructed RELATIVE -- the pre-fix `in Path(...).parents` check
        # fails silently for exactly this combination.
        absolute_file_path = str(doc_file.resolve())
        relative = processor._relative_to_input_dir(absolute_file_path)

        assert relative == Path("nested/doc.md")

    def test_relative_to_input_dir_returns_none_when_truly_outside(self, tmp_path):
        processor = DocumentPostProcessor(
            input_dir=str(tmp_path / "input"), output_dir=str(tmp_path / "output")
        )
        outside_file = tmp_path / "elsewhere" / "doc.md"

        assert processor._relative_to_input_dir(str(outside_file)) is None

    def test_clean_filename_bounds_length_for_long_url_paths(self):
        long_path = "/".join(f"segment{i}" for i in range(60))  # far over 255 bytes
        url = f"https://docs.example.com/{long_path}"

        filename = scraper_helpers.clean_filename(url)

        assert len(filename.encode("utf-8")) < 255
        assert filename.endswith(".md")

    def test_clean_filename_stays_unique_for_colliding_long_prefixes(self):
        long_prefix = "segment" * 40
        url_a = f"https://docs.example.com/{long_prefix}/page-a"
        url_b = f"https://docs.example.com/{long_prefix}/page-b"

        filename_a = scraper_helpers.clean_filename(url_a)
        filename_b = scraper_helpers.clean_filename(url_b)

        assert filename_a != filename_b


# ---------------------------------------------------------------------------
# Fix F -- shared helpers, single source of truth
# ---------------------------------------------------------------------------


class TestFixF:
    def test_both_scrapers_delegate_to_the_same_shared_functions(self):
        assert DocumentationScraper._clean_filename is not SimpleDocumentationScraper._clean_filename
        # But both delegate to the exact same underlying pure function.
        doc_scraper = DocumentationScraper.__new__(DocumentationScraper)
        simple_scraper = SimpleDocumentationScraper.__new__(SimpleDocumentationScraper)
        doc_scraper.domain = "docs.example.com"
        simple_scraper.domain = "docs.example.com"

        url = "https://docs.example.com/guides/intro"
        assert doc_scraper._clean_filename(url) == simple_scraper._clean_filename(url)
        assert doc_scraper._clean_filename(url) == scraper_helpers.clean_filename(url)

    def test_both_scrapers_agree_on_url_validity(self):
        doc_scraper = DocumentationScraper.__new__(DocumentationScraper)
        simple_scraper = SimpleDocumentationScraper.__new__(SimpleDocumentationScraper)
        doc_scraper.domain = "docs.example.com"
        simple_scraper.domain = "docs.example.com"

        for url in (
            "https://docs.example.com/guides/intro",
            "https://docs.example.com/login",
            "https://other-domain.com/guides/intro",
        ):
            assert doc_scraper._is_valid_doc_url(url) == simple_scraper._is_valid_doc_url(url)

    def test_save_content_delegates_to_the_shared_helper_for_both_classes(self, tmp_path, monkeypatch):
        """Both classes now go through the same `save_content` helper, so the
        Fix D mkdir bug (present in one class but not the other) structurally
        cannot happen again for `_save_content`."""
        calls: list[tuple] = []
        original = scraper_helpers.save_content

        def _tracking_save_content(*args, **kwargs):
            calls.append(args)
            return original(*args, **kwargs)

        monkeypatch.setattr(scraper_helpers, "save_content", _tracking_save_content)
        # The core modules imported the function by name, so they must be
        # patched too for the tracking wrapper to take effect.
        import docscraper.core.scraper as scraper_module
        import docscraper.core.simple as simple_module

        monkeypatch.setattr(scraper_module, "save_content", _tracking_save_content)
        monkeypatch.setattr(simple_module, "save_content", _tracking_save_content)

        doc_scraper = DocumentationScraper(output_dir=str(tmp_path / "a"))
        simple_scraper = SimpleDocumentationScraper(output_dir=str(tmp_path / "b"))

        doc_scraper._save_content("https://docs.example.com/x", "content", {})
        simple_scraper._save_content("https://docs.example.com/x", "content", {})

        assert len(calls) == 2
