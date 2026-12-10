#!/usr/bin/env python3
"""
Documentation Website Scraper
Crawls entire documentation websites and converts pages to markdown files.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from urllib.parse import urlparse
import logging
from pathlib import Path

from crawl4ai import AsyncWebCrawler, CrawlerRunConfig, CacheMode
from bs4 import BeautifulSoup

from ..utils.scraper_helpers import (
    clean_filename,
    extract_internal_links,
    is_valid_doc_url,
    save_content,
)

logger = logging.getLogger(__name__)


class DocumentationScraper:
    """Scrapes documentation websites and saves content as markdown files."""

    def __init__(self, output_dir: str = "scraped_docs"):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.visited_urls: set[str] = set()
        self.failed_urls: set[str] = set()
        self.domain: str | None = None
        self.should_stop = False

    def _is_valid_doc_url(self, url: str) -> bool:
        """Check if URL is a valid documentation page."""
        return is_valid_doc_url(url, self.domain)

    def _clean_filename(self, url: str) -> str:
        """Convert URL to a safe filename."""
        return clean_filename(url)

    def _extract_internal_links(self, html: str, base_url: str) -> list[str]:
        """Extract all internal documentation links from HTML."""
        return extract_internal_links(html, base_url, self.domain)

    def _save_content(self, url: str, content: str, metadata: dict) -> str:
        """Save content to markdown file."""
        return save_content(self.output_dir, url, content, metadata)
    
    async def scrape_page(self, crawler, url: str) -> dict | None:
        """Scrape a single page and extract links."""
        try:
            config = CrawlerRunConfig(
                cache_mode=CacheMode.BYPASS,
                wait_for="article, main, .content, .documentation, body",
                delay_before_return_html=2.0,
            )
            
            result = await crawler.arun(url, config=config)
            
            if not result.success:
                logger.error(f"Failed to crawl {url}: {result.error}")
                self.failed_urls.add(url)
                return None
                
            # Extract internal links for further crawling
            internal_links = self._extract_internal_links(result.cleaned_html or result.html, url)
            
            # Get page title
            soup = BeautifulSoup(result.html, 'html.parser')
            title = soup.find('title')
            title_text = title.text.strip() if title else "Untitled"
            
            # Save the content
            metadata = {
                'scraped_at': datetime.now().isoformat(),
                'title': title_text,
                'links_found': len(internal_links)
            }
            
            filepath = self._save_content(url, result.markdown, metadata)
            
            logger.info(f"Saved {url} -> {filepath} (found {len(internal_links)} links)")
            
            return {
                'url': url,
                'links': internal_links,
                'filepath': filepath
            }
            
        except Exception as e:
            logger.error(f"Error scraping {url}: {str(e)}")
            self.failed_urls.add(url)
            return None
    
    async def scrape_documentation(self, start_url: str, max_pages: int = 1000) -> None:
        """Scrape entire documentation website starting from a URL.

        Concurrency note (2026-07, hardening pass):
            The only concurrency/throttling bound in this method is the
            manual ``batch_size = min(10, ...)`` below, fanned out via
            ``asyncio.gather`` over per-page ``self.scrape_page(...)`` calls.
            There is deliberately **no** memory-based throttling.

            An earlier version constructed a ``crawl4ai`` ``RateLimiter`` +
            ``CrawlerMonitor`` + ``MemoryAdaptiveDispatcher`` here (with a
            three-level fallback for API drift) but never passed the
            dispatcher into a crawl call, so it had zero effect -- pure dead
            weight. It was removed rather than "properly wired" after
            verifying, against the installed ``crawl4ai==0.8.5`` package,
            that dispatcher-based throttling is fundamentally incompatible
            with this class's per-page hook architecture:

            - ``AsyncWebCrawler.arun()`` (used for each individual page
              below) has no ``dispatcher`` parameter at all -- dispatchers
              only plug into ``AsyncWebCrawler.arun_many()`` /
              ``MemoryAdaptiveDispatcher.run_urls()``, which take a full
              URL list and perform the fetching *themselves*, internally.
            - Switching to ``arun_many()`` would mean crawl4ai does the
              fetch step directly, bypassing ``self.scrape_page()`` per
              URL. That per-page method is a public override point --
              ``GUIScraper`` in ``gui/scraper_gui.py`` subclasses
              ``DocumentationScraper`` and overrides ``scrape_page()`` to
              stream per-page progress into the GUI log. Routing the fetch
              through the dispatcher would silently stop calling that
              override, breaking GUI progress reporting with no error.

            If real memory-adaptive throttling is wanted here, it requires
            either restructuring the crawl loop to hand ``arun_many()`` the
            full frontier per round (dropping the override hook, or
            re-implementing progress callbacks via ``CrawlerRunConfig``
            hooks instead), or a manual memory check before each batch --
            neither of which this hardening pass scopes in. Until then,
            ``batch_size`` (capped at 10 concurrent pages) is the only
            defense against unbounded memory growth from parallel crawls.
        """
        # Parse domain
        parsed = urlparse(start_url)
        self.domain = parsed.netloc

        logger.info(f"Starting documentation scrape for domain: {self.domain}")
        logger.info(f"Output directory: {self.output_dir}")

        # URLs to process
        urls_to_crawl = {start_url}
        self.visited_urls = set()
        
        async with AsyncWebCrawler() as crawler:
            while urls_to_crawl and len(self.visited_urls) < max_pages and not self.should_stop:
                # Check for stop condition
                if self.should_stop:
                    logger.info("Scraping stopped by user")
                    break
                    
                # Get next batch of URLs
                batch_size = min(10, len(urls_to_crawl))
                current_batch = set(list(urls_to_crawl)[:batch_size])
                urls_to_crawl -= current_batch
                
                # Filter out already visited
                current_batch = {url for url in current_batch if url not in self.visited_urls}
                
                if not current_batch:
                    continue
                    
                logger.info(f"Processing batch of {len(current_batch)} URLs...")
                
                # Scrape pages in parallel
                tasks = [self.scrape_page(crawler, url) for url in current_batch]
                
                # Process tasks with early termination support
                try:
                    results = await asyncio.gather(*tasks)
                except asyncio.CancelledError:
                    logger.info("Batch processing cancelled")
                    break
                
                # Process results
                for result in results:
                    if result and not self.should_stop:
                        self.visited_urls.add(result['url'])
                        
                        # Add new links to queue only if not stopping
                        if not self.should_stop:
                            for link in result['links']:
                                if link not in self.visited_urls and link not in self.failed_urls:
                                    urls_to_crawl.add(link)
                
                # Check stop condition again
                if self.should_stop:
                    logger.info("Scraping stopped by user during result processing")
                    break
                
                # Progress update
                logger.info(f"Progress: {len(self.visited_urls)} pages scraped, "
                          f"{len(urls_to_crawl)} in queue, "
                          f"{len(self.failed_urls)} failed")
                
                # Small delay between batches (with stop check)
                for _ in range(10):  # Check stop every 100ms for 1 second
                    if self.should_stop:
                        break
                    await asyncio.sleep(0.1)
        
        # Save crawl summary
        summary = {
            'start_url': start_url,
            'domain': self.domain,
            'total_pages_scraped': len(self.visited_urls),
            'failed_urls': list(self.failed_urls),
            'visited_urls': list(self.visited_urls),
            'scrape_completed_at': datetime.now().isoformat()
        }
        
        summary_path = self.output_dir / '_scrape_summary.json'
        with open(summary_path, 'w') as f:
            json.dump(summary, f, indent=2)
            
        logger.info("\nScraping completed!")
        logger.info(f"Total pages scraped: {len(self.visited_urls)}")
        logger.info(f"Failed URLs: {len(self.failed_urls)}")
        logger.info(f"Summary saved to: {summary_path}")


async def main():
    """Main entry point."""
    import sys
    
    if len(sys.argv) < 2:
        print("Usage: python DocScraper.py <documentation_url> [output_dir] [max_pages]")
        print("\nExample:")
        print("  python DocScraper.py https://docs.anthropic.com")
        print("  python DocScraper.py https://docs.anthropic.com anthropic_docs 500")
        sys.exit(1)
    
    start_url = sys.argv[1]
    output_dir = sys.argv[2] if len(sys.argv) > 2 else "scraped_docs"
    max_pages = int(sys.argv[3]) if len(sys.argv) > 3 else 1000
    
    scraper = DocumentationScraper(output_dir)
    await scraper.scrape_documentation(start_url, max_pages)


if __name__ == "__main__":
    asyncio.run(main())