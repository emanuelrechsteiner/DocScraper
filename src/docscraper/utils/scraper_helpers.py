#!/usr/bin/env python3
"""Shared helpers for the documentation scrapers.

Extracted from ``core/scraper.py`` and ``core/simple.py``, where the same
four methods (``_is_valid_doc_url``, ``_clean_filename``,
``_extract_internal_links``, ``_save_content``) were duplicated
byte-for-byte between :class:`~docscraper.core.scraper.DocumentationScraper`
and :class:`~docscraper.core.simple.SimpleDocumentationScraper`. The
duplication had already let a bug (missing ``parents=True`` on
``output_dir.mkdir``) exist in one copy and not the other -- a single
source of truth removes that class of divergence going forward.

Both scraper classes keep their existing ``self._is_valid_doc_url(...)``
style instance methods as thin delegators to the module-level functions
here, so their public surface is unchanged for any external caller.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

# Most filesystems cap an individual path component at 255 bytes. UTF-8
# multi-byte characters in the URL path and the appended "_<hash>.md" suffix
# both eat into that budget, so the stem is truncated well below the hard
# limit rather than cutting it close.
MAX_FILENAME_LENGTH = 200
_HASH_SUFFIX_LENGTH = 8

SKIP_URL_PATTERNS = [
    r'/api/', r'/login', r'/signup', r'/auth/',
    r'\.pdf$', r'\.zip$', r'\.tar\.gz$',
    r'#', r'mailto:', r'javascript:',
    r'/download/', r'/releases/download/'
]


def is_valid_doc_url(url: str, domain: str | None) -> bool:
    """Check whether a URL is a same-domain, non-excluded documentation page.

    Args:
        url: Absolute URL to validate.
        domain: The ``netloc`` of the site being crawled. ``None`` means no
            domain has been established yet, so every URL is rejected.

    Returns:
        True if the URL should be treated as a crawlable documentation page.
    """
    if not url or not domain:
        return False

    parsed = urlparse(url)

    if parsed.netloc != domain:
        return False

    for pattern in SKIP_URL_PATTERNS:
        if re.search(pattern, url.lower()):
            return False

    return True


def clean_filename(url: str, max_length: int = MAX_FILENAME_LENGTH) -> str:
    """Convert a URL into a filesystem-safe, length-bounded ``.md`` filename.

    Very long URL paths can exceed the filesystem's filename length limit,
    which previously raised an ``OSError`` that the caller's broad
    ``except Exception`` swallowed -- the page silently landed in
    ``failed_urls`` with no indication of *why* it failed. Long stems are
    now truncated and suffixed with a short hash of the original URL so
    two distinct long URLs that share a truncated prefix don't collide on
    the same output file.

    Args:
        url: The source URL to derive a filename from.
        max_length: Maximum length, in characters, of the filename stem
            before the ``.md`` suffix (and any appended hash) is added.

    Returns:
        A filename ending in ``.md``, safe to use as a single path
        component.
    """
    parsed = urlparse(url)
    path = parsed.path.strip('/')

    if not path:
        path = "index"

    filename = re.sub(r'[^\w\-_\.]', '_', path)
    filename = re.sub(r'_+', '_', filename)

    if len(filename) > max_length:
        url_hash = hashlib.sha1(url.encode('utf-8')).hexdigest()[:_HASH_SUFFIX_LENGTH]
        filename = f"{filename[:max_length]}_{url_hash}"

    if not filename.endswith('.md'):
        filename += '.md'

    return filename


def extract_internal_links(html: str, base_url: str, domain: str | None) -> list[str]:
    """Extract same-domain documentation links from HTML.

    Args:
        html: Raw or cleaned HTML content of the page.
        base_url: The URL the HTML was fetched from, used to resolve
            relative ``href`` values.
        domain: The ``netloc`` of the site being crawled.

    Returns:
        A de-duplicated list of absolute, fragment-stripped internal links.
    """
    soup = BeautifulSoup(html, 'html.parser')
    links = set()

    for tag in soup.find_all(['a', 'link']):
        href = tag.get('href')
        if href:
            absolute_url = urljoin(base_url, href)
            if is_valid_doc_url(absolute_url, domain):
                parsed = urlparse(absolute_url)
                clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
                if parsed.query:
                    clean_url += f"?{parsed.query}"
                links.add(clean_url)

    return list(links)


def save_content(output_dir: Path, url: str, content: str, metadata: dict) -> str:
    """Save page content to a markdown file under ``output_dir``.

    Args:
        output_dir: Root directory scraped content is saved under.
        url: The source URL, recorded in the frontmatter.
        content: Markdown body content.
        metadata: Optional ``scraped_at`` / ``title`` keys for the
            frontmatter.

    Returns:
        The string path of the written file.
    """
    filename = clean_filename(url)
    filepath = output_dir / filename

    # Create subdirectories if needed
    filepath.parent.mkdir(parents=True, exist_ok=True)

    markdown_content = f"""---
url: {url}
scraped_at: {metadata.get('scraped_at', datetime.now().isoformat())}
title: {metadata.get('title', 'Untitled')}
---

{content}
"""

    with open(filepath, 'w', encoding='utf-8') as f:
        f.write(markdown_content)

    return str(filepath)
