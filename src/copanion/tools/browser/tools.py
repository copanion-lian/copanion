"""Browser tools for web interaction."""

import asyncio
import contextvars
import tempfile
import os
import shutil
from urllib.parse import unquote, urlparse
from pathlib import Path
from typing import Any, Dict, Optional, TYPE_CHECKING

import httpx
from loguru import logger

from copanion.tools.base import (
    BaseTool,
    create_boolean_property,
    create_integer_property,
    create_json_schema,
    create_string_property,
)
from copanion.core.exceptions import BrowserError
from copanion.utils.downloads import download_url_for_path

if TYPE_CHECKING:
    from copanion.core.execution_context import ExecutionContext


_pdf_output_dir_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "copanion_fetch_pdf_output_dir", default=None
)


class NavigateTool(BaseTool):
    """Navigate to a URL."""

    # mutates browser page state; must serialize. Defaults (False, False)
    # already reflect this; annotated here for readability.
    is_destructive = False

    # Shared storage for httpx-fetched content (used when Playwright fails)
    _httpx_content_cache: Dict[str, str] = {}

    # Track the last navigated URL (including httpx fallback URLs)
    _last_navigated_url: Optional[str] = None

    # Track URL -> page mapping for multi-page scenarios
    # Key: URL, Value: page index in browser_context.pages
    _url_to_page: Dict[str, Any] = {} # URL → Playwright Page object (not index — indices shift when popups open)

    # Latest live browser context. NavigateTool can recover a dead Playwright
    # context; sibling tools created with the old context consult this pointer.
    _current_browser_context: Optional[Any] = None

    # Maximum number of Playwright page tabs to keep open concurrently.
    # When the pool is full, the least-recently-used page is closed before
    # opening a new one. This prevents unbounded page accumulation when
    # the agent iterates through many URLs (e.g., browsing 100 paper pages).
    MAX_OPEN_PAGES: int = 10

    @classmethod
    async def reset_browser_state(cls, browser_context) -> int:
        """Close all open pages and reset tracking state.

        Called between tasks to prevent stale pages from interfering
        with the new task's browser interactions (e.g. screenshot
        capturing the wrong page because pages[-1] pointed to a
        page opened by a previous task).

        Args:
            browser_context: The Playwright browser context.

        Returns:
            Number of pages that were closed.
        """
        closed = 0
        if browser_context:
            for page in browser_context.pages[:]: # copy list — closing mutates it
                try:
                    await page.close()
                    closed += 1
                except Exception:
                    pass
        cls._httpx_content_cache.clear()
        cls._last_navigated_url = None
        cls._url_to_page.clear()
        cls._current_browser_context = browser_context
        if closed:
            logger.info(f"Browser state reset: closed {closed} stale page(s)")
        return closed

    async def _enforce_page_pool_limit(self) -> None:
        """Close the oldest tracked page when the pool exceeds MAX_OPEN_PAGES.

        Uses a simple LRU-like strategy: close the page whose URL was
        navigated to longest ago (first entry in _url_to_page, which is
        insertion-ordered in Python 3.7+). Skips the page that belongs
        to ``_last_navigated_url`` so we don't close the active page.
        """
        if not self.browser_context:
            return
        open_pages = [p for p in self.browser_context.pages if not p.is_closed()]
        if len(open_pages) < self.MAX_OPEN_PAGES:
            return

        # Find the oldest tracked URL that is NOT the currently active page
        for old_url, old_page in list(NavigateTool._url_to_page.items()):
            if old_url == NavigateTool._last_navigated_url:
                continue
            if old_page.is_closed():
                del NavigateTool._url_to_page[old_url]
                continue
            try:
                await old_page.close()
                logger.debug(f"Closed LRU page for {old_url} (pool was {len(open_pages)})")
            except Exception:
                pass
            NavigateTool._url_to_page.pop(old_url, None)
            NavigateTool._httpx_content_cache.pop(old_url, None)
            return # Close one page at a time

    def __init__(self, browser_context: Optional[Any] = None):
        """Initialize navigate tool.

        Args:
            browser_context: Browser context instance
        """
        self.browser_context = browser_context
        if browser_context is not None:
            NavigateTool._current_browser_context = browser_context

    @staticmethod
    def _is_blocked_response(status: Optional[int], title: str) -> bool:
        normalized_title = (title or "").casefold()
        return status == 403 or any(
            marker in normalized_title
            for marker in (
                "403",
                "forbidden",
                "access denied",
                "captcha",
                "just a moment",
                "verify you are human",
                "security check",
            )
        )

    @classmethod
    def _page_is_live(cls, page: Any, pages: Optional[list[Any]] = None) -> bool:
        try:
            if pages is not None and page not in pages:
                return False
            return not page.is_closed()
        except Exception:
            return False

    @classmethod
    def _prune_stale_page_mappings(cls, pages: Optional[list[Any]] = None) -> None:
        """Drop URL entries that point at closed pages or old contexts."""
        for tracked_url, tracked_page in list(cls._url_to_page.items()):
            if not cls._page_is_live(tracked_page, pages):
                cls._url_to_page.pop(tracked_url, None)

    @classmethod
    def _remember_page(cls, requested_url: str, page: Any) -> None:
        """Record every stable URL that can resolve back to ``page``.

        Browser recovery may rebuild the Playwright context while tools still
        hold older instances. Keeping the registry keyed by both the requested
        URL and the post-redirect page URL lets later tools resolve the page
        without depending on a fragile tab index.
        """
        try:
            actual_url = page.url or ""
        except Exception:
            actual_url = ""
        for tracked_url, tracked_page in list(cls._url_to_page.items()):
            if tracked_page is page and tracked_url not in {requested_url, actual_url}:
                cls._url_to_page.pop(tracked_url, None)
        if requested_url:
            cls._url_to_page[requested_url] = page
            cls._last_navigated_url = requested_url
        if actual_url and actual_url != requested_url:
            cls._url_to_page[actual_url] = page

    @property
    def name(self) -> str:
        """Tool name."""
        return "navigate"

    @property
    def description(self) -> str:
        """Tool description."""
        return "Navigate to a URL in the browser"

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema."""
        return create_json_schema(
            properties={
                "url": create_string_property(description="URL to navigate to"),
            },
            required=["url"],
        )

    async def _fetch_with_httpx(self, url: str) -> tuple[bool, str, str]:
        """Fallback: fetch page content using httpx when Playwright fails.

        Returns:
            Tuple of (success, title_or_error, content)
        """
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate, br",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
        }

        try:
            async with httpx.AsyncClient(headers=headers, follow_redirects=True, timeout=15.0) as client:
                resp = await client.get(url)
                if resp.status_code == 200:
                    content = resp.text
                    # Extract title from HTML
                    import re
                    title_match = re.search(r'<title[^>]*>([^<]+)</title>', content, re.IGNORECASE)
                    title = title_match.group(1).strip() if title_match else "No title"
                    if self._is_blocked_response(resp.status_code, title):
                        return False, f"Blocked response: {title}", ""
                    # Cache the content for GetTextTool to use
                    NavigateTool._httpx_content_cache[url] = content
                    return True, title, content
                else:
                    return False, f"HTTP {resp.status_code}", ""
        except Exception as e:
            return False, str(e), ""

    async def execute(self, **kwargs) -> str:
        """Execute navigate tool.

        Args:
            **kwargs: Tool parameters (url)

        Returns:
            Result message
        """
        url = kwargs.get("url")
        if not url:
            raise BrowserError("URL is required")

        # Check if URL points to a downloadable file (PDF, docs, etc.)
        download_extensions = ['.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
                               '.zip', '.rar', '.tar', '.gz', '.exe', '.dmg', '.pkg']
        url_lower = url.lower().split('?')[0] # Remove query params for extension check
        for ext in download_extensions:
            if url_lower.endswith(ext):
                return (f"Cannot navigate to {url} - this is a downloadable file ({ext}). "
                        f"Browser navigation only works for web pages. "
                        f"For PDFs, consider using a different approach like searching for "
                        f"the paper abstract or finding an HTML version.")

        try:
            if not self.browser_context:
                raise BrowserError("Browser context not initialized")

            active_context = NavigateTool._current_browser_context or self.browser_context
            if active_context is not self.browser_context:
                self.browser_context = active_context
            pages = active_context.pages if active_context else []

            # ── Page reuse / pool management ──────────────────────────────
            # Instead of accumulating a new tab per unique URL, reuse
            # an existing tab when the URL was already visited OR when the
            # page pool is full. This prevents unbounded page growth and
            # removes the "Already on" short-circuit that confused the agent
            # into thinking it could not navigate.

            page = None

            # 1. Check if this URL is already tracked — reuse that page
            if url in NavigateTool._url_to_page:
                existing_page = NavigateTool._url_to_page[url]
                if existing_page in pages and not existing_page.is_closed():
                    page = existing_page
                    logger.debug(f"Reusing tracked page for {url}")
                else:
                    # Stale reference — remove it
                    del NavigateTool._url_to_page[url]

            # 2. If not tracked, check if any existing page has this URL
            if page is None:
                for p in pages:
                    if not p.is_closed() and (p.url == url or p.url.rstrip('/') == url.rstrip('/')):
                        page = p
                        logger.debug(f"Found existing page already at {url}")
                        break

            # 3. If still no page, create one — but enforce pool limit first
            if page is None:
                await self._enforce_page_pool_limit()
                page = await self.browser_context.new_page()
                logger.debug(f"Created new page for {url} (pool size: {len(self.browser_context.pages)})")

            # Clean up stale URL→page mappings when we're about to reuse a
            # page for a different URL (the old URL is no longer valid for
            # this page object).
            for tracked_url, tracked_page in list(NavigateTool._url_to_page.items()):
                if tracked_page is page and tracked_url != url:
                    del NavigateTool._url_to_page[tracked_url]

            # Try with domcontentloaded first (faster and more reliable)
            try:
                response = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                title = await page.title()

                status = response.status if response else None
                if self._is_blocked_response(status, title):
                    raise BrowserError(
                        f"Blocked browser response for {url}: "
                        f"HTTP {status or 'unknown'}, title={title!r}"
                    )

                # Wait for JS-rendered content to settle (AJAX/fetch calls).
                # domcontentloaded fires before async data loads; networkidle
                # waits until the page has no pending network requests.
                try:
                    await page.wait_for_load_state("networkidle", timeout=10000)
                except Exception:
                    pass # Best-effort; some pages never go fully idle

                # Playwright succeeded - remove this URL from httpx cache if it was there
                # (but keep other cached URLs)
                if url in NavigateTool._httpx_content_cache:
                    del NavigateTool._httpx_content_cache[url]

                # Track URL -> page object (not index — indices shift when popups open)
                NavigateTool._remember_page(url, page)
                logger.info(f"Navigated to {url}, title: {title}, page_id={id(page)}, pages={len(self.browser_context.pages)}")
                return f"Successfully navigated to {url}. Page title: {title}"
            except Exception as dom_error:
                if isinstance(dom_error, BrowserError):
                    raise
                logger.warning(f"Navigation with domcontentloaded failed, trying with load: {str(dom_error)}")

                # Fallback to basic load event
                try:
                    response = await page.goto(url, wait_until="load", timeout=30000)
                    title = await page.title()
                    status = response.status if response else None
                    if self._is_blocked_response(status, title):
                        raise BrowserError(
                            f"Blocked browser response for {url}: "
                            f"HTTP {status or 'unknown'}, title={title!r}"
                        )
                    if url in NavigateTool._httpx_content_cache:
                        del NavigateTool._httpx_content_cache[url]
                    NavigateTool._remember_page(url, page)
                    logger.debug(f"Navigated to {url} with fallback, title: {title}")
                    return f"Successfully navigated to {url}. Page title: {title}"
                except Exception as load_error:
                    if isinstance(load_error, BrowserError):
                        raise
                    logger.warning(f"Navigation with load failed, trying without wait: {str(load_error)}")

                    # Last resort - no wait condition
                    response = await page.goto(url, timeout=30000)
                    # Wait a bit for basic content to load
                    await page.wait_for_timeout(2000)
                    title = await page.title()
                    status = response.status if response else None
                    if self._is_blocked_response(status, title):
                        raise BrowserError(
                            f"Blocked browser response for {url}: "
                            f"HTTP {status or 'unknown'}, title={title!r}"
                        )
                    if url in NavigateTool._httpx_content_cache:
                        del NavigateTool._httpx_content_cache[url]
                    NavigateTool._remember_page(url, page)
                    logger.debug(f"Navigated to {url} without wait condition, title: {title}")
                    return f"Successfully navigated to {url}. Page title: {title}"

        except Exception as e:
            error_msg = str(e)
            # Check if this is a download error
            if "Download is starting" in error_msg:
                logger.warning(f"URL triggered a download instead of navigation: {url}")
                return (f"Cannot navigate to {url} - this URL triggers a file download. "
                        f"Browser navigation only works for web pages. "
                        f"Consider searching for an HTML version or the paper's abstract page instead.")

            # Detect dead browser context and attempt recovery
            _is_context_dead = (
                "has been closed" in error_msg
                or "Target closed" in error_msg
                or "browser has been closed" in error_msg.lower()
            )
            recovery_succeeded = False
            if _is_context_dead and not getattr(self, '_recovery_attempted', False):
                # Mark before the work — `finally` was previously resetting
                # this to False, defeating the once-per-call guard and
                # causing every dead-context error to spawn a brand-new
                # Playwright runtime.
                self._recovery_attempted = True
                try:
                    logger.warning("Browser context is dead — attempting auto-recovery")
                    import playwright.async_api as _pw
                    from copanion.tools.browser.launcher import chromium_launch_options
                    _playwright = await _pw.async_playwright().start()
                    _browser = await _playwright.chromium.launch(
                        **chromium_launch_options(headless=True)
                    )
                    self.browser_context = await _browser.new_context(
                        viewport={"width": 1920, "height": 1080}
                    )
                    NavigateTool._current_browser_context = self.browser_context
                    NavigateTool._url_to_page.clear()
                    recovery_succeeded = True
                    logger.info("Browser context recovered")
                except Exception as recover_err:
                    logger.error(f"Browser recovery failed: {recover_err}")

            # If we just recovered the context, give Playwright one more
            # try with a fresh page before falling back to httpx — many
            # sites (ResearchGate, Cloudflare-fronted journals) only
            # render through a real browser.
            if recovery_succeeded:
                try:
                    page = await self.browser_context.new_page()
                    response = await page.goto(
                        url, wait_until="domcontentloaded", timeout=30000
                    )
                    title = await page.title()
                    status = response.status if response else None
                    if self._is_blocked_response(status, title):
                        raise BrowserError(
                            f"Blocked browser response for {url}: "
                            f"HTTP {status or 'unknown'}, title={title!r}"
                        )
                    NavigateTool._remember_page(url, page)
                    logger.info(
                        f"Navigated to {url} via recovered context, title: {title}"
                    )
                    return (
                        f"Successfully navigated to {url} (recovered browser). "
                        f"Page title: {title}"
                    )
                except Exception as retry_err:
                    logger.warning(
                        f"Playwright retry on recovered context failed: {retry_err}"
                    )

            # Try httpx as last resort for any navigation failure
            logger.warning(f"Playwright navigation failed ({error_msg}), trying httpx fallback...")
            success, title_or_error, content = await self._fetch_with_httpx(url)
            if success:
                logger.info(f"httpx fallback succeeded for {url}")
                NavigateTool._last_navigated_url = url # Track last URL
                return f"Successfully fetched {url} (via direct request). Page title: {title_or_error}"

            # Surface BOTH errors so the agent (and the human reading the
            # log) knows the real reason. The previous message reused
            # ``error_msg`` from Playwright even when httpx had a more
            # informative failure (e.g. "HTTP 403"), making it look like
            # the dead-context error was the cause.
            logger.error(
                f"Navigation failed: playwright={error_msg!r} "
                f"httpx={title_or_error!r}"
            )
            raise BrowserError(
                f"Navigation failed for {url}. "
                f"Playwright: {error_msg}. "
                f"httpx fallback: {title_or_error}."
            )


class ClickTool(BaseTool):
    """Click an element on the page."""

    def __init__(self, browser_context: Optional[Any] = None):
        """Initialize click tool.

        Args:
            browser_context: Browser context instance
        """
        self.browser_context = browser_context

    @property
    def name(self) -> str:
        """Tool name."""
        return "click"

    @property
    def description(self) -> str:
        """Tool description."""
        return (
            "Click an element on the page. Supports CSS selectors (e.g., 'button.submit', '#my-id') "
            "and text-based selectors (e.g., 'text=YEAR', 'text=Submit'). "
            "If you don't know the exact CSS selector, use text= with the visible link/button text."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema."""
        return create_json_schema(
            properties={
                "selector": create_string_property(
                    description=(
                        "Selector of element to click. Can be a CSS selector (e.g., 'a.my-link', '#button-id') "
                        "or a text selector (e.g., 'text=YEAR', 'text=Submit', 'text=Next Page'). "
                        "Prefer text selectors when you know the visible text but not the CSS class/id."
                    )
                ),
            },
            required=["selector"],
        )

    @staticmethod
    async def _find_clickable_elements(page, limit: int = 100) -> str:
        """Use JS to enumerate clickable elements on the page.

        Returns a compact, LLM-friendly listing so the agent can pick
        the right selector on the next attempt.
        """
        js = """
        (limit) => {
            const seen = new Set();
            const cssCounts = {};   // cap repetitive elements per CSS class
            const MAX_PER_CSS = 3; // show at most 3 elements sharing the same selector
            const results = [];
            const els = document.querySelectorAll(
                'a, button, [role="button"], [onclick], input[type="submit"], input[type="button"], [tabindex]'
            );
            for (const el of els) {
                if (results.length >= limit) break;
                // Skip truly invisible elements
                const rect = el.getBoundingClientRect();
                if (rect.width === 0 && rect.height === 0) continue;
                const style = window.getComputedStyle(el);
                if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') continue;
                // Skip elements inside hidden ancestors (modals, drawers, etc.)
                const parent = el.closest('[style*="display: none"], [style*="display:none"], [aria-hidden="true"]');
                if (parent) continue;
                const text = (el.innerText || el.textContent || '').trim().replace(/\\s+/g, ' ').substring(0, 80);
                if (!text) continue;
                const tag = el.tagName.toLowerCase();
                const id = el.id ? '#' + el.id : '';
                const href = el.href || '';
                // Build a usable CSS selector
                let css = tag;
                if (id) css += id;
                else if (el.className && typeof el.className === 'string') {
                    const cls = el.className.trim().split(/\\s+/).filter(Boolean).slice(0, 2).join('.');
                    if (cls) css += '.' + cls;
                }
                // Cap repetitive elements with the same CSS selector (e.g. 20 chart bars)
                if (!id) {
                    cssCounts[css] = (cssCounts[css] || 0) + 1;
                    if (cssCounts[css] > MAX_PER_CSS) continue;
                }
                const key = text + '|' + css;
                if (seen.has(key)) continue;
                seen.add(key);
                results.push({text, css, href: href.substring(0, 150)});
            }
            return results;
        }
        """
        try:
            elements = await page.evaluate(js, limit)
            if not elements:
                return ""
            lines = []
            for e in elements:
                line = f" text='{e['text']}' | css='{e['css']}'"
                if e.get("href"):
                    line += f" | href='{e['href']}'"
                lines.append(line)
            return "\n".join(lines)
        except Exception as exc:
            logger.debug(f"_find_clickable_elements JS failed: {exc}")
            return ""

    async def execute(self, **kwargs) -> str:
        """Execute click tool.

        Args:
            **kwargs: Tool parameters (selector)

        Returns:
            Result message
        """
        selector = kwargs.get("selector")
        if not selector:
            raise BrowserError("Selector is required")

        try:
            if not self.browser_context:
                raise BrowserError("Browser context not initialized")

            active_context, pages = _resolve_browser_context(self.browser_context)
            if active_context is not self.browser_context:
                self.browser_context = active_context
            if not pages:
                raise BrowserError("No pages open")

            # Use URL-tracking to find the correct page instead of blind pages[-1]
            last_url = NavigateTool._last_navigated_url
            page = pages[-1] # fallback
            if last_url and last_url in NavigateTool._url_to_page:
                tracked_page = NavigateTool._url_to_page[last_url]
                if tracked_page in pages:
                    page = tracked_page

            try:
                await page.click(selector, timeout=15000)
            except Exception as e:
                logger.warning(f"Click failed for '{selector}': {e}")
                # Fundamental recovery: tell the agent what IS on the page
                elements_listing = await self._find_clickable_elements(page)
                msg = f"Click failed for selector '{selector}'."
                if elements_listing:
                    msg += (
                        f"\n\nClickable elements currently on the page:\n"
                        f"{elements_listing}\n\n"
                        f"Pick the right selector from above (use css= value as a CSS selector, "
                        f"or text='...' value as text=... selector), or navigate to a URL with "
                        f"the desired parameters directly."
                    )
                else:
                    msg += (
                        "\n\nCould not enumerate clickable elements. "
                        "Try get_text to inspect the page, or navigate to a URL with the desired parameters."
                    )
                raise BrowserError(msg)

            # Wait for the page to settle after click.
            try:
                await page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass

            # Include current URL + title so the agent knows where it landed
            # and doesn't fabricate/guess URLs for the next step.
            current_url = page.url or ""
            current_title = ""
            try:
                current_title = await page.title()
            except Exception:
                pass

            # Update navigation tracking so get_text can resolve this URL.
            # Clicks on SPA pages (e.g., tab navigation) change the URL without
            # a full page load — NavigateTool's tracking won't know about it.
            if current_url:
                NavigateTool._last_navigated_url = current_url
                NavigateTool._url_to_page[current_url] = page

            location_info = ""
            if current_url:
                location_info = f". Current page: {current_url}"
                if current_title:
                    location_info += f" ({current_title})"

            logger.debug(f"Clicked element: {selector}")
            return f"Successfully clicked element: {selector}{location_info}"

        except BrowserError:
            raise
        except Exception as e:
            logger.error(f"Click failed: {str(e)}")
            raise BrowserError(f"Click failed: {str(e)}")


class FillTool(BaseTool):
    """Fill a text input field."""

    def __init__(self, browser_context: Optional[Any] = None):
        """Initialize fill tool.

        Args:
            browser_context: Browser context instance
        """
        self.browser_context = browser_context

    @property
    def name(self) -> str:
        """Tool name."""
        return "fill"

    @property
    def description(self) -> str:
        return (
            "Fill a text input field with text. Set ``submit=true`` (or "
            "``press_enter=true``) to also press Enter after typing — useful "
            "for search boxes / forms that submit on Enter."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema."""
        return create_json_schema(
            properties={
                "selector": create_string_property(description="CSS selector of input field"),
                "text": create_string_property(description="Text to fill"),
                "submit": create_string_property(
                    description=(
                        "Optional. Set to 'true' to press Enter on the "
                        "field after typing (alias: press_enter). Useful "
                        "for search boxes that submit on Enter."
                    ),
                ),
                "press_enter": create_string_property(
                    description="Alias of 'submit'. Set to 'true' to press Enter after typing.",
                ),
            },
            required=["selector", "text"],
        )

    async def execute(self, **kwargs) -> str:
        """Execute fill tool.

        Args:
            **kwargs: Tool parameters (selector, text, submit/press_enter)

        Returns:
            Result message
        """
        selector = kwargs.get("selector")
        text = kwargs.get("text")
        # Accept either 'submit' or 'press_enter'; treat truthy strings/bools as True.
        submit_raw = kwargs.get("submit", kwargs.get("press_enter", False))
        if isinstance(submit_raw, str):
            submit = submit_raw.strip().lower() in {"true", "1", "yes", "y", "on"}
        else:
            submit = bool(submit_raw)

        if not selector or not text:
            raise BrowserError("Selector and text are required")

        try:
            if not self.browser_context:
                raise BrowserError("Browser context not initialized")

            active_context, pages = _resolve_browser_context(self.browser_context)
            if active_context is not self.browser_context:
                self.browser_context = active_context
            if not pages:
                raise BrowserError("No pages open")

            # Use URL-tracking to find the correct page instead of blind pages[-1]
            last_url = NavigateTool._last_navigated_url
            page = pages[-1] # fallback
            if last_url and last_url in NavigateTool._url_to_page:
                tracked_page = NavigateTool._url_to_page[last_url]
                if tracked_page in pages:
                    page = tracked_page

            await page.fill(selector, text)

            extra = ""
            if submit:
                # Press Enter on the focused field. After form submission
                # the URL often changes (search results, login redirect),
                # so update tracking too.
                try:
                    await page.locator(selector).first.press("Enter", timeout=10_000)
                    try:
                        await page.wait_for_load_state("networkidle", timeout=5000)
                    except Exception:
                        pass
                    cur_url = page.url or ""
                    if cur_url:
                        NavigateTool._last_navigated_url = cur_url
                        NavigateTool._url_to_page[cur_url] = page
                    extra = f" then pressed Enter. Current page: {cur_url}"
                except Exception as press_err:
                    logger.warning(f"fill+submit: Enter press failed: {press_err}")
                    extra = " (Enter press failed; element filled)"

            logger.debug(f"Filled element {selector} with text: {text}{extra}")
            return f"Successfully filled element: {selector}{extra}"

        except Exception as e:
            logger.error(f"Fill failed: {str(e)}")
            raise BrowserError(f"Fill failed: {str(e)}")


class GetTextTool(BaseTool):
    """Get text content from an element."""

    # read-only in effect, but operates on a *shared* Playwright page;
    # concurrent readers would race on `pages[-1]` tracking. Keep serial.
    # Web snapshots are large (anchor text, data attributes) — we raise
    # the inline ceiling so a single fetch doesn't immediately trigger
    # disk persistence.  Compaction may later summarise this content;
    # the agent can re-navigate when exact text is required.
    is_read_only = True
    is_concurrency_safe = False
    max_result_chars = 40_000

    def __init__(self, browser_context: Optional[Any] = None):
        """Initialize get text tool.

        Args:
            browser_context: Browser context instance
        """
        self.browser_context = browser_context
        if browser_context is not None and NavigateTool._current_browser_context is None:
            NavigateTool._current_browser_context = browser_context

    @property
    def name(self) -> str:
        """Tool name."""
        return "get_text"

    @property
    def description(self) -> str:
        """Tool description."""
        return (
            "Get text content from an element on the page. "
            "IMPORTANT: Always specify the 'url' parameter with the exact URL you just navigated to, "
            "to ensure you extract content from the correct page. This is critical when working with multiple pages."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema."""
        return create_json_schema(
            properties={
                "selector": create_string_property(description="CSS selector of element (use 'body' for full page content)"),
                "url": create_string_property(description="The URL of the page to extract from. STRONGLY RECOMMENDED: Always provide the URL you just navigated to, to ensure correct page extraction."),
            },
            required=["selector"],
        )

    def _extract_text_from_html(self, html_content: str, selector: str, url: str) -> str:
        """Extract text from raw HTML content.

        When using httpx fallback, we only have raw HTML, not a Playwright DOM.
        This method extracts visible text from the HTML.
        """
        import re
        import html as html_lib

        # For specific selectors, we can't use them on raw HTML - just get all text
        if selector.lower() != "body" and selector != "*":
            logger.info(f"Selector '{selector}' requested but using httpx-cached HTML for {url}, extracting full body text instead")

        # Remove script and style elements
        text = re.sub(r'<script[^>]*>.*?</script>', '', html_content, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.DOTALL | re.IGNORECASE)
        # Remove comments
        text = re.sub(r'<!--.*?-->', '', text, flags=re.DOTALL)
        # Remove HTML tags
        text = re.sub(r'<[^>]+>', ' ', text)
        # Clean up whitespace
        text = re.sub(r'\s+', ' ', text).strip()
        # Decode HTML entities
        text = html_lib.unescape(text)

        # Don't truncate here. The orchestrator's ToolResultStore takes
        # care of oversize outputs (persists to disk + adds a paginated
        # read_file hint). Truncating inside the tool would silently drop
        # data the agent needs.
        return text

    async def execute(self, **kwargs) -> str:
        """Execute get text tool.

        Args:
            **kwargs: Tool parameters (selector, url)

        Returns:
            Text content
        """
        selector = kwargs.get("selector")
        target_url = kwargs.get("url") # Optional: specific URL to extract from
        if not selector:
            raise BrowserError("Selector is required")

        try:
            if not self.browser_context:
                raise BrowserError("Browser context not initialized")

            active_context = NavigateTool._current_browser_context or self.browser_context
            if active_context is not self.browser_context:
                self.browser_context = active_context
            pages = active_context.pages if active_context else []
            NavigateTool._prune_stale_page_mappings(pages)

            # SMART DEFAULT: If no URL specified but we have a last navigated URL, use it
            if not target_url and NavigateTool._last_navigated_url:
                target_url = NavigateTool._last_navigated_url
                logger.info(f"No URL specified for get_text, using last navigated URL: {target_url}")

            # If a specific URL is provided, try to find that page first
            if target_url:
                target_url_normalized = target_url.rstrip('/')

                # Check if we have httpx-cached content for this specific URL
                if target_url in NavigateTool._httpx_content_cache:
                    logger.debug(f"Using httpx-cached content for specified URL: {target_url}")
                    return self._extract_text_from_html(
                        NavigateTool._httpx_content_cache[target_url],
                        selector,
                        target_url
                    )

                # Look for the page with this URL in the URL->page mapping
                # Trust the mapping - the page was created for this URL even if it redirected
                if target_url in NavigateTool._url_to_page:
                    tracked_page = NavigateTool._url_to_page[target_url]
                    if NavigateTool._page_is_live(tracked_page, pages):
                        page = tracked_page
                        logger.debug(f"Found tracked page for specified URL: {target_url} (current page URL: {page.url})")
                        return await self._extract_from_playwright_page(page, selector)
                    NavigateTool._url_to_page.pop(target_url, None)

                # Fallback: Search through all open pages with flexible URL matching
                from urllib.parse import urlparse
                target_parsed = urlparse(target_url_normalized)
                target_host = target_parsed.netloc.lower()
                target_path = target_parsed.path.rstrip('/')

                for idx, p in enumerate(pages):
                    page_parsed = urlparse(p.url)
                    page_host = page_parsed.netloc.lower()
                    page_path = page_parsed.path.rstrip('/')

                    # Match by host + exact path (ignore query params and trailing slashes)
                    # NOTE: Do NOT use substring matching (e.g., path_a in path_b) — it causes
                    # false matches like /api/posts matching /api/posts/509/review
                    if target_host == page_host and target_path == page_path:
                        logger.debug(f"Found matching page {idx} for URL: {target_url} via host+path matching")
                        NavigateTool._remember_page(target_url, p)
                        return await self._extract_from_playwright_page(p, selector)

                    # Also try exact URL match (full URL including query params)
                    if p.url.rstrip('/') == target_url_normalized:
                        logger.debug(f"Found matching page {idx} for URL: {target_url} via exact matching")
                        NavigateTool._remember_page(target_url, p)
                        return await self._extract_from_playwright_page(p, selector)

                # URL not found in live bookkeeping. This often happens after
                # browser-context recovery cleared stale pages. Re-navigate
                # idempotently instead of forcing the agent through a brittle
                # navigate/get_text retry sequence.
                logger.info(
                    f"URL {target_url} not found in open pages or cache; "
                    "attempting fresh navigation before extraction."
                )
                try:
                    await NavigateTool(active_context).execute(url=target_url)
                except Exception as nav_err:
                    raise BrowserError(
                        f"Error: No page is currently open at {target_url}, "
                        f"and automatic re-navigation failed: {nav_err}"
                    ) from nav_err
                active_context = NavigateTool._current_browser_context or active_context
                if active_context is not self.browser_context:
                    self.browser_context = active_context
                pages = active_context.pages if active_context else []
                NavigateTool._prune_stale_page_mappings(pages)
                if target_url in NavigateTool._httpx_content_cache:
                    logger.debug(f"Using httpx-cached content after re-navigation: {target_url}")
                    return self._extract_text_from_html(
                        NavigateTool._httpx_content_cache[target_url],
                        selector,
                        target_url
                    )
                tracked_page = NavigateTool._url_to_page.get(target_url)
                if NavigateTool._page_is_live(tracked_page, pages):
                    return await self._extract_from_playwright_page(tracked_page, selector)
                if pages:
                    return await self._extract_from_playwright_page(pages[-1], selector)
                raise BrowserError(
                    f"Error: No page is currently open at {target_url} after re-navigation."
                )

            # Default behavior: check last navigated URL
            last_url = NavigateTool._last_navigated_url

            # If last URL has httpx cache BUT we have Playwright pages, prefer Playwright
            # This fixes the bug where httpx cache from a failed page overrides good Playwright pages
            if pages and len(pages) > 0:
                # Try to find a valid Playwright page first
                page = None
                if last_url and last_url in NavigateTool._url_to_page:
                    tracked_page = NavigateTool._url_to_page[last_url]
                    if NavigateTool._page_is_live(tracked_page, pages):
                        page = tracked_page
                        # Verify the page is still on this URL
                        if page.url != last_url and page.url.rstrip('/') != last_url.rstrip('/'):
                            logger.debug(f"Tracked page no longer on {last_url}")
                            page = None

                # If we found a valid page for last_url, use it
                if page is not None:
                    return await self._extract_from_playwright_page(page, selector)

                # Otherwise, use the last page (most recently created)
                page = pages[-1]
                current_url = page.url

                # Check if current page's URL has httpx-cached content
                if current_url in NavigateTool._httpx_content_cache:
                    logger.debug(f"Using httpx-cached content for {current_url}")
                    return self._extract_text_from_html(
                        NavigateTool._httpx_content_cache[current_url],
                        selector,
                        current_url
                    )

                # Use the Playwright page
                return await self._extract_from_playwright_page(page, selector)

            # No Playwright pages - check httpx cache
            if last_url and last_url in NavigateTool._httpx_content_cache:
                logger.debug(f"Using httpx-cached content for last navigated URL: {last_url}")
                return self._extract_text_from_html(
                    NavigateTool._httpx_content_cache[last_url],
                    selector,
                    last_url
                )

            if NavigateTool._httpx_content_cache:
                cached_url = list(NavigateTool._httpx_content_cache.keys())[-1]
                logger.debug(f"Using httpx-cached content from {cached_url}")
                return self._extract_text_from_html(
                    NavigateTool._httpx_content_cache[cached_url],
                    selector,
                    cached_url
                )

            raise BrowserError("No pages open and no cached content available")

        except Exception as e:
            logger.error(f"Get text failed: {str(e)}")
            raise BrowserError(f"Get text failed: {str(e)}")

    async def _extract_from_playwright_page(self, page, selector: str) -> str:
        """Extract text from a Playwright page.

        Args:
            page: Playwright page object
            selector: CSS selector

        Returns:
            Extracted text content
        """
        current_url = page.url

        # Check if current page is a 403 error page
        try:
            title = await page.title()
            if "403" in title.lower() or "forbidden" in title.lower():
                # Current page is 403, check if we have cached content for this URL
                if current_url in NavigateTool._httpx_content_cache:
                    logger.debug(f"Current page is 403, using cached content for {current_url}")
                    return self._extract_text_from_html(
                        NavigateTool._httpx_content_cache[current_url],
                        selector,
                        current_url
                    )
        except:
            pass

        # Wait for the page to be ready before extracting text.
        # This helps when get_text is called right after a click or navigation
        # that triggers SPA rendering (XHR/fetch + DOM update).
        # Prefer networkidle (no outstanding requests for 500ms) because
        # domcontentloaded only fires once and stays fired even after SPA
        # client-side navigation — it won't wait for new AJAX content.
        # Use a short timeout: on already-loaded pages this resolves instantly;
        # on SPA pages it gives AJAX a chance to finish; on pages with
        # persistent connections (WebSocket, long-poll) we give up quickly.
        try:
            await page.wait_for_load_state("networkidle", timeout=2000)
        except Exception:
            pass

        # Use inner_text() instead of text_content() so that <script> and
        # <style> contents are excluded and only *visible* text is returned.
        if selector.lower() != "body" and selector != "*":
            try:
                # Use shorter timeout for specific selectors (5 seconds)
                text = await page.inner_text(selector, timeout=5000)
                if text:
                    logger.debug(f"Got text from {selector} on {current_url}")
                    return text
            except Exception as selector_error:
                logger.warning(f"Selector '{selector}' not found or timed out, falling back to body content")
                # Fall back to body content
                selector = "body"

        # Get body content — inner_text returns only visible/rendered text,
        # unlike text_content which includes <script>/<style> tag contents.
        text = await page.inner_text(selector, timeout=10000)
        logger.debug(f"Got text from {selector} on {current_url}")
        return text or "No text found"


class ScreenshotTool(BaseTool):
    """Take a screenshot of the current page.

    Uses NavigateTool's URL-tracking to screenshot the correct page,
    rather than blindly using pages[-1] which may point to a stale page
    from a previous task (browser context is shared across tasks).
    """

    # read-only but shares Playwright page state. Keep serial.
    is_read_only = True
    is_concurrency_safe = False

    def __init__(self, browser_context: Optional[Any] = None, output_dir: str = "/tmp"):
        """Initialize screenshot tool.

        Args:
            browser_context: Browser context instance
            output_dir: Directory to save screenshots
        """
        self.browser_context = browser_context
        self.output_dir = output_dir
        # Set by ``execute`` on a successful capture; read by
        # ``execute_with_context`` to register the native visual observation.
        self._last_capture_path: Optional[str] = None

    @property
    def name(self) -> str:
        """Tool name."""
        return "screenshot"

    @property
    def description(self) -> str:
        """Tool description."""
        return (
            "Take a screenshot of the current page. "
            "Optionally specify 'url' to ensure the correct page is captured "
            "when multiple pages are open. Captures the full page by default; "
            "set full_page=false only when the user specifically wants the "
            "currently visible viewport."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema."""
        return create_json_schema(
            properties={
                "filename": create_string_property(
                    description=(
                        "Filename or output path for screenshot (optional). "
                        "Relative paths are saved under the agent tmp output "
                        "directory; absolute paths are saved exactly there."
                    ),
                    default="screenshot.png",
                ),
                "url": create_string_property(
                    description="URL of the page to screenshot (optional). "
                    "If omitted, screenshots the last navigated page.",
                ),
                "full_page": create_boolean_property(
                    description=(
                        "Whether to capture the full scrollable page. Defaults "
                        "to true so webpage screenshots are not clipped to the "
                        "currently visible browser viewport."
                    ),
                    default=True,
                ),
            },
        )

    @staticmethod
    def _page_is_usable(page) -> bool:
        """Check if a Playwright page object is still alive and usable."""
        try:
            return not page.is_closed()
        except Exception:
            return False

    @staticmethod
    def _find_page_by_url(pages, url: str):
        """Scan all open pages for one whose current URL matches *url*.

        Uses progressively looser matching:
        1. Exact URL match (ignoring trailing slash)
        2. Same host + path (ignoring query string / fragment)

        Returns the matching page or None.
        """
        if not url:
            return None
        norm = url.rstrip('/')
        # Pass 1 — exact
        for p in pages:
            try:
                if p.is_closed():
                    continue
                if p.url.rstrip('/') == norm:
                    return p
            except Exception:
                continue
        # Pass 2 — host + path
        from urllib.parse import urlparse
        try:
            target = urlparse(url)
        except Exception:
            return None
        target_host = target.netloc.lower()
        target_path = target.path.rstrip('/')
        for p in pages:
            try:
                if p.is_closed():
                    continue
                pp = urlparse(p.url)
                if pp.netloc.lower() == target_host and pp.path.rstrip('/') == target_path:
                    return p
            except Exception:
                continue
        return None

    def _resolve_page(self, pages, target_url: Optional[str] = None):
        """Find the correct page to screenshot.

        Resolution order:
        1. Explicit target_url → look up in NavigateTool._url_to_page
           (verify still alive + URL domain matches)
        2. Scan all open pages for matching URL (safety net)
        3. NavigateTool._last_navigated_url → look up in _url_to_page
        4. Fallback: pages[-1]

        Returns:
            Tuple of (page, source_description) for logging
        """
        # 1. Explicit URL provided — look up tracked page
        if target_url:
            if target_url in NavigateTool._url_to_page:
                tracked_page = NavigateTool._url_to_page[target_url]
                if tracked_page in pages and self._page_is_usable(tracked_page):
                    return tracked_page, f"url-param:{target_url} (page.url={tracked_page.url})"

            # Flexible match: try without trailing slash
            target_norm = target_url.rstrip('/')
            for url, tracked_page in NavigateTool._url_to_page.items():
                if url.rstrip('/') == target_norm and tracked_page in pages and self._page_is_usable(tracked_page):
                    return tracked_page, f"url-param-normalized:{target_url} (page.url={tracked_page.url})"

            # 2. Tracking missed — scan all pages by URL
            scanned = self._find_page_by_url(pages, target_url)
            if scanned:
                return scanned, f"url-scan:{target_url} (page.url={scanned.url})"

        # 3. Last navigated URL
        last_url = NavigateTool._last_navigated_url
        if last_url and last_url in NavigateTool._url_to_page:
            tracked_page = NavigateTool._url_to_page[last_url]
            if tracked_page in pages and self._page_is_usable(tracked_page):
                return tracked_page, f"last-navigated:{last_url} (page.url={tracked_page.url})"
            # Tracking stale — scan all pages
            scanned = self._find_page_by_url(pages, last_url)
            if scanned:
                return scanned, f"last-nav-scan:{last_url} (page.url={scanned.url})"

        # 4. Fallback — try to find any non-closed page
        for p in reversed(pages):
            if self._page_is_usable(p):
                logger.warning(f"Screenshot fallback to page with url={p.url}")
                return p, f"fallback (page.url={p.url})"
        return pages[-1], f"fallback-last (page.url={pages[-1].url})"

    @staticmethod
    def _urls_match(url_a: str, url_b: str) -> bool:
        """Check whether two URLs point to the same page (ignoring trailing
        slash and query string differences)."""
        from urllib.parse import urlparse
        try:
            a, b = urlparse(url_a), urlparse(url_b)
            return (a.netloc.lower() == b.netloc.lower()
                    and a.path.rstrip('/') == b.path.rstrip('/'))
        except Exception:
            return url_a.rstrip('/') == url_b.rstrip('/')

    @staticmethod
    def _trim_trailing_blank_area(
        filepath: str,
        *,
        enabled: bool,
        margin_px: int = 64,
        min_blank_px: int = 160,
    ) -> tuple[bool, tuple[int, int] | None]:
        """Trim a long blank tail from a full-page screenshot.

        Some sites report a scrollable document height that extends far past
        the last visible content. Playwright's ``full_page`` screenshot is
        technically correct in that case, but the artifact is mostly white
        space. This post-process is deliberately conservative: it only trims
        when the bottom region is visually uniform and leaves a small margin
        after the last non-background row.
        """
        if not enabled:
            return False, None
        try:
            from PIL import Image
        except Exception:
            return False, None

        try:
            with Image.open(filepath) as img:
                rgb = img.convert("RGB")
                width, height = rgb.size
                if width <= 0 or height <= 0:
                    return False, None

                step = 4 if width > 1200 else 2
                sample_xs = range(0, width, step)
                bottom_y = max(0, height - 2)
                bottom_samples = [rgb.getpixel((x, bottom_y)) for x in sample_xs]
                if not bottom_samples:
                    return False, None
                bg = tuple(
                    int(sum(pixel[channel] for pixel in bottom_samples) / len(bottom_samples))
                    for channel in range(3)
                )

                def row_has_content(y: int) -> bool:
                    different = 0
                    for x in sample_xs:
                        pixel = rgb.getpixel((x, y))
                        if sum(abs(pixel[i] - bg[i]) for i in range(3)) > 36:
                            different += 1
                            if different >= max(8, width // (step * 250)):
                                return True
                    return False

                last_content_y = height - 1
                for y in range(height - 1, -1, -2):
                    if row_has_content(y):
                        last_content_y = min(height - 1, y + 2)
                        break

                crop_height = min(height, last_content_y + margin_px)
                if height - crop_height < min_blank_px:
                    return False, (width, height)

                img.crop((0, 0, width, crop_height)).save(filepath)
                return True, (width, crop_height)
        except Exception as exc:
            logger.debug(f"Could not trim trailing screenshot whitespace: {exc}")
        return False, None

    def _resolve_output_path(self, filename: str) -> Path:
        """Return the exact filesystem path where a screenshot should be saved."""
        requested = Path(str(filename or "screenshot.png"))
        if requested.is_absolute():
            path = requested
        else:
            path = Path(self.output_dir) / requested
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _web_url_for_output_path(self, filepath: Path) -> str:
        """Return a browser-displayable URL for a saved screenshot."""
        from urllib.parse import quote

        resolved = filepath.resolve()
        try:
            rel = resolved.relative_to(Path(self.output_dir).resolve())
            return "/agent-files/" + quote(rel.as_posix(), safe="/")
        except Exception:
            return download_url_for_path(resolved, inline=True)

    async def execute(self, **kwargs) -> str:
        """Execute screenshot tool.

        Args:
            **kwargs: Tool parameters (filename, url)

        Returns:
            Path to screenshot with web-accessible URL
        """
        filename = kwargs.get("filename", "screenshot.png")
        target_url = kwargs.get("url")
        full_page = kwargs.get("full_page", True)
        if full_page is None:
            full_page = True
        if isinstance(full_page, str):
            full_page = full_page.strip().lower() not in {"0", "false", "no", "off"}
        else:
            full_page = bool(full_page)

        self._last_capture_path = None
        try:
            if not self.browser_context:
                raise BrowserError("Browser context not initialized")

            active_context, pages = _resolve_browser_context(self.browser_context)
            if active_context is not self.browser_context:
                self.browser_context = active_context
            if not pages:
                raise BrowserError("No pages open")

            page, source = self._resolve_page(pages, target_url)
            logger.info(f"Screenshot resolved via {source} (total pages: {len(pages)})")

            # ---- CRITICAL: verify the page is ACTUALLY on the target URL ----
            # The tracking/fallback may have returned a wrong page (e.g.
            # a popup, a stale page from a prior task, or a page that was
            # JS-redirected after goto() returned). If the caller told us
            # which URL to screenshot we can detect the mismatch and
            # re-navigate the page to guarantee correctness.
            actual_url = page.url
            url_to_verify = target_url or NavigateTool._last_navigated_url
            if url_to_verify and not self._urls_match(actual_url, url_to_verify):
                logger.warning(
                    f"Screenshot URL mismatch! Expected {url_to_verify}, "
                    f"got {actual_url}. Re-navigating to correct page."
                )
                try:
                    await page.goto(url_to_verify, wait_until="domcontentloaded", timeout=30000)
                    actual_url = page.url
                    logger.info(f"Re-navigated page to {actual_url}")
                except Exception as nav_err:
                    logger.warning(f"Re-navigate failed ({nav_err}), trying new page")
                    page = await self.browser_context.new_page()
                    await page.goto(url_to_verify, wait_until="domcontentloaded", timeout=30000)
                    actual_url = page.url
                    logger.info(f"New page navigated to {actual_url}")

            # Let the page settle before screenshotting — sites like
            # microsoft.com run heavy JS that can redirect the page
            # after goto() returns but before the content is stable.
            try:
                await page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass

            # Log the *actual* URL at screenshot time for debugging
            logger.info(f"Screenshotting page with actual URL: {page.url}")

            filepath_path = self._resolve_output_path(filename)
            filepath = str(filepath_path)
            viewport = page.viewport_size or {}
            width = int(viewport.get("width") or 0)
            height = int(viewport.get("height") or 0)
            if width < 1920 or height < 1080:
                try:
                    await page.set_viewport_size(
                        {"width": max(width, 1920), "height": max(height, 1080)}
                    )
                    viewport = page.viewport_size or viewport
                    logger.info(f"Expanded screenshot viewport to {viewport}")
                except Exception as viewport_err:
                    logger.debug(f"Could not expand screenshot viewport: {viewport_err}")

            await page.screenshot(path=filepath, full_page=full_page)
            trimmed, final_size = self._trim_trailing_blank_area(
                filepath,
                enabled=full_page,
            )

            # Record the on-disk path so ``execute_with_context`` can register
            # this capture as a native visual observation (Phase 2 auto-attach).
            self._last_capture_path = filepath

            logger.debug(f"Screenshot saved to {filepath}")

            # Return markdown image that will be rendered in the chat UI
            # The /agent-files route serves files from output_dir.
            # ALSO expose the on-disk path on a clearly-labelled second line
            # so the agent can pass it to follow-up tools (image2text, file
            # read, etc.). Without that the agent inferred a fake
            # `/agent-files/<name>.png` filesystem path and image2text
            # rejected it as path-traversal (B-#screenshot-path bug).
            web_url = self._web_url_for_output_path(filepath_path)
            capture_mode = (
                "full page, trimmed"
                if trimmed
                else ("full page" if full_page else "viewport only")
            )
            size_line = (
                f"Final image size: {final_size[0]}x{final_size[1]}\n"
                if final_size
                else ""
            )
            return (
                "Screenshot captured successfully. The image is displayed below:\n\n"
                f"![Screenshot]({web_url})\n\n"
                f"Capture mode: {capture_mode}\n"
                f"{size_line}"
                f"Local disk path (use this for follow-up tools like image2text): {filepath}"
            )

        except Exception as e:
            logger.error(f"Screenshot failed: {str(e)}")
            raise BrowserError(f"Screenshot failed: {str(e)}")

    async def execute_with_context(
        self,
        exec_ctx: Optional[Any] = None,
        **kwargs: Any,
    ) -> str:
        """Run the screenshot, then register it as a native visual observation.

        The text/markdown/path result is returned unchanged (so the chat UI
        still renders the image and the user can download it). Additionally,
        unless the screenshot-attach policy is ``off``, the captured PNG is
        registered on ``exec_ctx.pending_visual_observations`` so the agent
        loop can attach it to the next model request as native image input —
        letting the backbone *see* the page rather than only a path string.
        """
        result = await self.execute(**kwargs)
        try:
            if exec_ctx is not None and self._last_capture_path:
                from copanion.utils.config import get_settings

                policy = str(
                    getattr(get_settings(), "agent_screenshot_attach_policy", "on_demand")
                    or "on_demand"
                ).lower()
                if policy != "off":
                    from copanion.core.multimodal import ImageInput

                    obs = getattr(exec_ctx, "pending_visual_observations", None)
                    if obs is not None:
                        obs.append(
                            ImageInput(
                                source=self._last_capture_path,
                                role="environment_observation",
                                detail="high",
                                alt_text="Browser screenshot",
                            )
                        )
        except Exception:
            logger.debug("screenshot visual-observation registration failed", exc_info=True)
        return result


class GetPageMarkdownTool(BaseTool):
    """Convert the current page's full HTML to Markdown, preserving links and structure.

    Unlike get_text (which returns plain visible text with no links),
    this tool returns Markdown with all hyperlinks, headings, and lists intact.
    Useful for extracting article URLs from listing pages and reading full article content.
    """

    # read-only but shares Playwright page. Keep serial.
    is_read_only = True
    is_concurrency_safe = False

    def __init__(self, browser_context: Optional[Any] = None):
        self.browser_context = browser_context

    @property
    def name(self) -> str:
        return "get_page_markdown"

    @property
    def description(self) -> str:
        return (
            "Convert the current page's HTML to Markdown with all links preserved. "
            "Returns clean Markdown text where hyperlinks appear as [text](url). "
            "Much richer than get_text which loses all link URLs. "
            "Use this when you need to extract article URLs from a listing page "
            "or read full article content with links intact."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "url": create_string_property(
                    description="Optional: the URL of the page to convert. "
                    "If omitted, uses the last navigated page."
                ),
            },
            required=[],
        )

    async def execute(self, **kwargs) -> str:
        target_url = kwargs.get("url")

        page = _resolve_active_page(self.browser_context, target_url)

        if page is None:
            return "No page available. Navigate to a URL first."

        try:
            # Wait for JS-rendered content (AJAX/fetch) to settle before capturing.
            # Without this, SPA pages may only have skeleton HTML.
            try:
                await page.wait_for_load_state("networkidle", timeout=10000)
            except Exception:
                pass # Best-effort; proceed even if timeout

            # Get the full rendered HTML (includes JS-generated content)
            html = await page.evaluate("document.documentElement.outerHTML")
            if not html or len(html) < 50:
                return "Page HTML is empty or too short."

            # Convert HTML to Markdown using markitdown
            import io
            try:
                from markitdown import MarkItDown
            except ImportError:
                # Fallback: use a simple regex-based HTML-to-text with link extraction
                return await self._fallback_extract(page, html)

            converter = MarkItDown()
            url = page.url
            result = converter.convert_stream(
                io.BytesIO(html.encode("utf-8")),
                file_extension=".html",
                url=url,
            )
            markdown = result.text_content or ""

            # Truncate if too long (keep first 30000 chars)
            if len(markdown) > 30000:
                markdown = markdown[:30000] + "\n\n[... content truncated ...]"

            return markdown if markdown.strip() else "No content extracted from page."

        except Exception as e:
            logger.error(f"get_page_markdown failed: {e}")
            return f"Failed to convert page to markdown: {e}"

    async def _fallback_extract(self, page, html: str) -> str:
        """Fallback when markitdown is not installed: extract text + links from HTML."""
        import re
        # Extract all <a href="...">text</a> patterns
        links = re.findall(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html, re.DOTALL)
        link_lines = []
        for href, text in links:
            clean_text = re.sub(r'<[^>]+>', '', text).strip()
            if clean_text and href.startswith('http'):
                link_lines.append(f"- [{clean_text}]({href})")

        # Also get the visible text
        try:
            visible_text = await page.inner_text("body", timeout=10000)
        except Exception:
            visible_text = ""

        parts = []
        if visible_text:
            parts.append(visible_text[:15000])
        if link_lines:
            parts.append("\n## Links found on page:\n" + "\n".join(link_lines[:200]))

        return "\n\n".join(parts) if parts else "No content extracted."

class FetchPDFTool(BaseTool):
    """Fetch and extract text content from a PDF URL."""

    # pure HTTP fetch + PDF parse, independent per URL. Safe to parallelize.
    is_read_only = True
    is_concurrency_safe = True

    def __init__(self, max_pages: int = 100, max_chars: int = 0, output_dir: str = "/tmp"):
        """Initialize fetch PDF tool.

        Args:
            max_pages: Maximum number of pages to extract (default 100)
            max_chars: Soft cap on returned characters. ``0`` disables the
                internal truncation entirely; oversize outputs are then
                handled by the orchestrator's ``ToolResultStore`` via the
                ``max_result_chars`` property below (PDF is auto-persisted
                to disk and the in-conversation message becomes a paginated
                preview + ``read_file`` hint, so no content is silently lost).
            output_dir: Directory to save downloaded PDFs (default /tmp)
        """
        self.max_pages = max_pages
        self.max_chars = max_chars
        self.output_dir = output_dir

    @property
    def name(self) -> str:
        """Tool name."""
        return "fetch_pdf"

    @property
    def max_result_chars(self) -> int:
        # Allow up to ~80k chars (~25k tokens) of PDF text inline before the
        # orchestrator persists the full result to disk and replaces the
        # in-conversation message with a preview + read_file hint. This is
        # enough for most single-paper extractions; longer PDFs are still
        # fully captured on disk and paginatable.
        return 80_000

    @property
    def description(self) -> str:
        """Tool description."""
        return (
            "Fetch and extract text content from a PDF file URL. "
            "Use this tool when you need to read the content of a PDF document "
            "(research papers, reports, documentation, etc.). "
            "Returns the extracted text from the PDF."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema."""
        return create_json_schema(
            properties={
                "url": create_string_property(
                    description="URL or local path of the PDF file to fetch and extract text from"
                ),
                "max_pages": create_integer_property(
                    description="Maximum number of pages to extract (default: 100)"
                ),
            },
            required=["url"],
        )

    async def execute_with_context(
        self,
        exec_ctx: "Optional[ExecutionContext]",
        **kwargs: Any,
    ) -> str:
        workspace = None
        if exec_ctx is not None:
            workspace = getattr(exec_ctx, "workspace_root", None) or getattr(exec_ctx, "cwd", None)
        output_dir = None
        if workspace:
            output_dir = str(Path(str(workspace)).expanduser() / "source" / "pdf")
        token = _pdf_output_dir_var.set(output_dir) if output_dir else None
        try:
            return await self.execute(**kwargs)
        finally:
            if token is not None:
                _pdf_output_dir_var.reset(token)

    async def execute(self, **kwargs) -> str:
        """Execute fetch PDF tool.

        Args:
            **kwargs: Tool parameters (url, max_pages)

        Returns:
            Extracted text content from the PDF
        """
        url = kwargs.get("url")
        max_pages = kwargs.get("max_pages", self.max_pages)

        if not url:
            raise BrowserError("URL is required")

        try:
            # Try to import pymupdf (preferred) or fallback to PyPDF2
            try:
                import pymupdf # fitz
                use_pymupdf = True
            except ImportError:
                try:
                    import PyPDF2
                    use_pymupdf = False
                except ImportError:
                    raise BrowserError(
                        "No PDF library available. Install pymupdf: pip install pymupdf"
                    )

            # Generate a filename from URL and save to output_dir
            import hashlib
            from datetime import datetime
            url_hash = hashlib.md5(url.encode()).hexdigest()[:8]
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            pdf_filename = f"pdf_{timestamp}_{url_hash}.pdf"
            output_dir = _pdf_output_dir_var.get() or self.output_dir
            os.makedirs(output_dir, exist_ok=True)
            pdf_path = os.path.join(output_dir, pdf_filename)

            local_pdf_path = self._resolve_local_pdf_path(url)
            if local_pdf_path is not None:
                logger.info(f"Reading local PDF from {local_pdf_path}")
                if not local_pdf_path.is_file():
                    raise BrowserError(f"Local PDF file not found: {local_pdf_path}")
                if local_pdf_path.suffix.lower() != ".pdf":
                    logger.warning(f"Local file may not be a PDF: {local_pdf_path}")
                if local_pdf_path.resolve() != Path(pdf_path).resolve():
                    shutil.copyfile(local_pdf_path, pdf_path)
            else:
                # Download PDF to temp file
                logger.info(f"Downloading PDF from {url}")
                async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
                    response = await client.get(url, headers={
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                    })
                    response.raise_for_status()

                    # Check content type
                    content_type = response.headers.get("content-type", "")
                    if "pdf" not in content_type.lower() and not url.lower().endswith(".pdf"):
                        logger.warning(f"URL may not be a PDF (content-type: {content_type})")

                    pdf_bytes = response.content

                # Save PDF to output directory
                with open(pdf_path, "wb") as pdf_file:
                    pdf_file.write(pdf_bytes)

            logger.debug(f"PDF saved to {pdf_path}")

            try:
                if use_pymupdf:
                    text = self._extract_with_pymupdf(pdf_path, max_pages)
                else:
                    text = self._extract_with_pypdf2(pdf_path, max_pages)
            except Exception as e:
                logger.error(f"Failed to extract text from PDF: {e}")
                return f"PDF downloaded and saved to {pdf_path} but text extraction failed: {e}"

            if not text.strip():
                return f"PDF downloaded from {url} and saved to {pdf_path} but no text could be extracted (might be image-based or scanned)."

            # No internal truncation: the orchestrator's ToolResultStore
            # handles oversize outputs via the ``max_result_chars`` property
            # (full text persisted to disk, in-conversation message becomes a
            # preview + paginated ``read_file`` hint). The legacy
            # ``self.max_chars`` knob still lets callers opt in to
            # in-tool truncation by passing a positive value.
            if self.max_chars and len(text) > self.max_chars:
                text = text[:self.max_chars] + f"\n\n[... Content truncated at {self.max_chars} characters ...]"

            logger.info(f"Extracted {len(text)} characters from PDF: {url} (saved to {pdf_path})")
            return f"=== PDF Content from {url} ===\n(Saved to: {pdf_path})\n\n{text}"

        except httpx.HTTPStatusError as e:
            logger.error(f"Failed to download PDF: HTTP {e.response.status_code}")
            raise BrowserError(f"Failed to download PDF: HTTP {e.response.status_code}")
        except Exception as e:
            logger.error(f"Failed to fetch/parse PDF: {str(e)}")
            raise BrowserError(f"Failed to fetch/parse PDF: {str(e)}")

    def _resolve_local_pdf_path(self, url: str) -> Optional[Path]:
        """Return a local PDF path for file URLs or direct filesystem paths."""
        parsed = urlparse(url)
        if parsed.scheme == "file":
            return Path(unquote(parsed.path)).expanduser()
        if parsed.scheme:
            return None
        path = Path(url).expanduser()
        if path.is_absolute() or path.exists():
            return path
        return None

    def _extract_with_pymupdf(self, pdf_path: str, max_pages: int) -> str:
        """Extract text using PyMuPDF (fitz).

        Args:
            pdf_path: Path to PDF file
            max_pages: Maximum pages to extract

        Returns:
            Extracted text
        """
        import pymupdf

        text_parts = []
        doc = pymupdf.open(pdf_path)

        total_pages = len(doc)
        num_pages = min(total_pages, max_pages)
        for page_num in range(num_pages):
            page = doc[page_num]
            page_text = page.get_text()
            if page_text.strip():
                text_parts.append(f"--- Page {page_num + 1} ---\n{page_text}")

        doc.close()

        if total_pages > max_pages:
            text_parts.append(f"\n[... Remaining {total_pages - max_pages} pages not extracted ...]")

        return "\n\n".join(text_parts)

    def _extract_with_pypdf2(self, pdf_path: str, max_pages: int) -> str:
        """Extract text using PyPDF2.

        Args:
            pdf_path: Path to PDF file
            max_pages: Maximum pages to extract

        Returns:
            Extracted text
        """
        import PyPDF2

        text_parts = []
        with open(pdf_path, "rb") as f:
            reader = PyPDF2.PdfReader(f)
            num_pages = min(len(reader.pages), max_pages)

            for page_num in range(num_pages):
                page = reader.pages[page_num]
                page_text = page.extract_text() or ""
                if page_text.strip():
                    text_parts.append(f"--- Page {page_num + 1} ---\n{page_text}")

            if len(reader.pages) > max_pages:
                text_parts.append(f"\n[... Remaining {len(reader.pages) - max_pages} pages not extracted ...]")

        return "\n\n".join(text_parts)


# ─────────────────────────────────────────────────────────────────────────
# Helpers shared by the new web-agent primitives
# ─────────────────────────────────────────────────────────────────────────


def _live_pages(browser_context) -> list[Any]:
    """Return non-closed pages for a Playwright context."""
    if browser_context is None:
        return []
    try:
        return [p for p in browser_context.pages if not p.is_closed()]
    except Exception:
        return []


def _resolve_browser_context(browser_context):
    """Return the best live browser context plus its open pages.

    Browser recovery can replace the Playwright context while sibling tools
    still hold the original object. Prefer the shared current context when it
    has pages, but keep the caller's context if that is the one with live tabs.
    """
    candidates = []
    for context in (NavigateTool._current_browser_context, browser_context):
        if context is not None and all(context is not c for c in candidates):
            candidates.append(context)

    fallback = None
    for context in candidates:
        if fallback is None:
            fallback = context
        pages = _live_pages(context)
        if pages:
            NavigateTool._prune_stale_page_mappings(pages)
            NavigateTool._current_browser_context = context
            return context, pages

    if fallback is not None:
        NavigateTool._prune_stale_page_mappings([])
        NavigateTool._current_browser_context = fallback
    return fallback, []


def _resolve_active_page(browser_context, target_url: Optional[str] = None):
    """Return the Playwright page that should receive the next action.

    Resolution order (mirrors the convention used by ClickTool/FillTool):
      1. ``target_url`` exact match in NavigateTool._url_to_page
      2. NavigateTool._last_navigated_url match
      3. ``browser_context.pages[-1]`` (most recently opened tab)

    Returns ``None`` when the context is empty.
    """
    browser_context, pages = _resolve_browser_context(browser_context)
    if browser_context is None:
        return None
    if not pages:
        return None
    if target_url and target_url in NavigateTool._url_to_page:
        cand = NavigateTool._url_to_page[target_url]
        if cand in pages:
            return cand
    last_url = NavigateTool._last_navigated_url
    if last_url and last_url in NavigateTool._url_to_page:
        cand = NavigateTool._url_to_page[last_url]
        if cand in pages:
            return cand
    return pages[-1]


def _post_action_locator(page) -> str:
    """Return ``current_url (title)`` for inclusion in tool outputs.

    Always returns a string; never raises. Used so the agent always
    knows where it landed after an action and doesn't have to guess
    the URL on the next call. Long URLs (> 240 chars, e.g. data:
    URIs encoding inline HTML) are truncated to keep the tool result
    compact — the cache fingerprint, prompt-cache prefix, and
    in-context tool history all benefit from short observation tails.
    """
    if page is None:
        return ""
    try:
        url = page.url or ""
    except Exception:
        url = ""
    if not url:
        return ""
    if len(url) > 240:
        url = url[:200] + f"...[+{len(url) - 200} chars truncated]"
    return f" Current page: {url}"


# ─────────────────────────────────────────────────────────────────────────
# ScrollTool
# ─────────────────────────────────────────────────────────────────────────


class ScrollTool(BaseTool):
    """Scroll the current page.

    WebArena-style web tasks frequently require scrolling to bring
    list items / pagination controls / footers into view before they
    become clickable. Without this primitive the agent has to fall
    back to JavaScript injection or guesswork. The tool supports
    ``direction`` (up / down / top / bottom) plus an optional
    pixel ``amount``.
    """

    is_destructive = False
    is_concurrency_safe = False

    def __init__(self, browser_context: Optional[Any] = None):
        self.browser_context = browser_context

    @property
    def name(self) -> str:
        return "scroll"

    @property
    def description(self) -> str:
        return (
            "Scroll the current browser page. Direction is one of "
            "'up', 'down', 'top', 'bottom'. For 'up'/'down' the optional "
            "'amount' parameter (in pixels) controls how far to scroll "
            "(default: one viewport height). Use this when content / pagination "
            "controls / footers are below the fold."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "direction": create_string_property(
                    description="One of: 'up', 'down', 'top', 'bottom'.",
                ),
                "amount": create_integer_property(
                    description=(
                        "Pixels to scroll for direction='up'/'down'. "
                        "Defaults to one viewport height. Ignored for top/bottom."
                    ),
                    minimum=1,
                    maximum=100_000,
                ),
            },
            required=["direction"],
        )

    async def execute(self, **kwargs) -> str:
        direction = (kwargs.get("direction") or "").strip().lower()
        amount = kwargs.get("amount")
        if direction not in {"up", "down", "top", "bottom"}:
            raise BrowserError(
                "scroll: direction must be one of 'up', 'down', 'top', 'bottom'"
            )
        page = _resolve_active_page(self.browser_context)
        if page is None:
            raise BrowserError("No browser page open. Call navigate first.")

        try:
            if direction == "top":
                await page.evaluate("window.scrollTo(0, 0)")
            elif direction == "bottom":
                await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            else:
                # Use the viewport size when amount is not given so the
                # default scroll matches the user's visible window.
                px = int(amount) if amount else 0
                if px <= 0:
                    try:
                        vp = page.viewport_size or {"height": 720}
                        px = int(vp.get("height") or 720)
                    except Exception:
                        px = 720
                if direction == "up":
                    px = -px
                await page.evaluate(f"window.scrollBy(0, {px})")
            # Tiny settle to let lazy-loaded images / infinite scroll fire.
            try:
                await page.wait_for_load_state("networkidle", timeout=1000)
            except Exception:
                pass
            return f"Scrolled {direction}." + _post_action_locator(page)
        except Exception as e:
            logger.error(f"scroll failed: {e}")
            raise BrowserError(f"scroll failed: {e}")


# ─────────────────────────────────────────────────────────────────────────
# PressKeyTool
# ─────────────────────────────────────────────────────────────────────────


class PressKeyTool(BaseTool):
    """Press a keyboard key (or chord) on the active page.

    Mirrors WebArena's ``key_press`` action. Useful for submitting
    forms with Enter, opening shortcuts (Ctrl+L for the address bar),
    closing modals (Escape), focusing search (/), etc.
    """

    is_destructive = False
    is_concurrency_safe = False

    def __init__(self, browser_context: Optional[Any] = None):
        self.browser_context = browser_context

    @property
    def name(self) -> str:
        return "press_key"

    @property
    def description(self) -> str:
        return (
            "Press a keyboard key or chord on the active page. "
            "Examples: 'Enter' to submit a form, 'Escape' to close a "
            "modal, 'Tab' to move focus, 'Control+L' for the address "
            "bar, 'PageDown' to scroll one page. Optionally pass a CSS "
            "'selector' to focus that element first."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "key": create_string_property(
                    description=(
                        "Playwright key name. Single keys like 'Enter', "
                        "'Escape', 'Tab', 'ArrowDown', 'PageUp', or chords "
                        "like 'Control+L', 'Shift+Tab'."
                    ),
                ),
                "selector": create_string_property(
                    description=(
                        "Optional: CSS selector of the element to focus "
                        "before sending the key. If omitted the key is "
                        "delivered to the page's currently focused element."
                    ),
                ),
            },
            required=["key"],
        )

    async def execute(self, **kwargs) -> str:
        key = kwargs.get("key")
        selector = kwargs.get("selector")
        if not key:
            raise BrowserError("press_key: 'key' is required")
        page = _resolve_active_page(self.browser_context)
        if page is None:
            raise BrowserError("No browser page open. Call navigate first.")

        try:
            if selector:
                # press() on a Playwright Locator focuses the element first.
                await page.locator(selector).first.press(key, timeout=10_000)
                detail = f" on selector '{selector}'"
            else:
                await page.keyboard.press(key)
                detail = ""
            try:
                await page.wait_for_load_state("networkidle", timeout=2000)
            except Exception:
                pass
            # Update last-navigated tracking in case the keypress caused
            # an in-page navigation (very common: Enter in a search box).
            try:
                cur_url = page.url or ""
                if cur_url:
                    NavigateTool._last_navigated_url = cur_url
                    NavigateTool._url_to_page[cur_url] = page
            except Exception:
                pass
            return f"Pressed key '{key}'{detail}." + _post_action_locator(page)
        except Exception as e:
            logger.error(f"press_key failed: {e}")
            raise BrowserError(f"press_key '{key}' failed: {e}")


# ─────────────────────────────────────────────────────────────────────────
# GoBackTool / GoForwardTool
# ─────────────────────────────────────────────────────────────────────────


class GoBackTool(BaseTool):
    """Navigate one step back in the active page's history."""

    is_destructive = False
    is_concurrency_safe = False

    def __init__(self, browser_context: Optional[Any] = None):
        self.browser_context = browser_context

    @property
    def name(self) -> str:
        return "go_back"

    @property
    def description(self) -> str:
        return (
            "Navigate one step back in the active page's history "
            "(equivalent to the browser back button). Useful when an "
            "earlier search-result page is needed again after drilling "
            "into a detail page."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(properties={}, required=[])

    async def execute(self, **kwargs) -> str:
        page = _resolve_active_page(self.browser_context)
        if page is None:
            raise BrowserError("No browser page open.")
        try:
            resp = await page.go_back(wait_until="domcontentloaded", timeout=15_000)
            cur_url = page.url or ""
            if cur_url:
                NavigateTool._last_navigated_url = cur_url
                NavigateTool._url_to_page[cur_url] = page
            return (
                f"Went back to {cur_url}." if resp is not None
                else "No previous page in history; nothing to go back to."
            )
        except Exception as e:
            raise BrowserError(f"go_back failed: {e}")


class GoForwardTool(BaseTool):
    """Navigate one step forward in the active page's history."""

    is_destructive = False
    is_concurrency_safe = False

    def __init__(self, browser_context: Optional[Any] = None):
        self.browser_context = browser_context

    @property
    def name(self) -> str:
        return "go_forward"

    @property
    def description(self) -> str:
        return (
            "Navigate one step forward in the active page's history "
            "(after a previous go_back). Returns a no-op message if "
            "there is no forward history."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(properties={}, required=[])

    async def execute(self, **kwargs) -> str:
        page = _resolve_active_page(self.browser_context)
        if page is None:
            raise BrowserError("No browser page open.")
        try:
            resp = await page.go_forward(wait_until="domcontentloaded", timeout=15_000)
            cur_url = page.url or ""
            if cur_url:
                NavigateTool._last_navigated_url = cur_url
                NavigateTool._url_to_page[cur_url] = page
            return (
                f"Went forward to {cur_url}." if resp is not None
                else "No forward history; nothing to go forward to."
            )
        except Exception as e:
            raise BrowserError(f"go_forward failed: {e}")


# ─────────────────────────────────────────────────────────────────────────
# HoverTool
# ─────────────────────────────────────────────────────────────────────────


class HoverTool(BaseTool):
    """Hover the mouse over an element (often reveals dropdowns / tooltips)."""

    is_destructive = False
    is_concurrency_safe = False

    def __init__(self, browser_context: Optional[Any] = None):
        self.browser_context = browser_context

    @property
    def name(self) -> str:
        return "hover"

    @property
    def description(self) -> str:
        return (
            "Hover the mouse pointer over an element (CSS or text= "
            "selector). Use this to reveal dropdown menus, tooltips, "
            "or hover-only navigation panels before clicking the "
            "newly-visible target."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "selector": create_string_property(
                    description="CSS selector or 'text=...' to hover over.",
                ),
            },
            required=["selector"],
        )

    async def execute(self, **kwargs) -> str:
        selector = kwargs.get("selector")
        if not selector:
            raise BrowserError("hover: 'selector' is required")
        page = _resolve_active_page(self.browser_context)
        if page is None:
            raise BrowserError("No browser page open.")
        try:
            await page.hover(selector, timeout=10_000)
            return f"Hovered over '{selector}'." + _post_action_locator(page)
        except Exception as e:
            raise BrowserError(f"hover failed for '{selector}': {e}")


# ─────────────────────────────────────────────────────────────────────────
# TabManagementTool
# ─────────────────────────────────────────────────────────────────────────


class TabManagementTool(BaseTool):
    """List / open / close / switch browser tabs.

    Single tool with an ``action`` field rather than four separate
    tools, to keep the agent's tool palette compact while still
    covering WebArena's tab_focus / new_tab / tab_close action set.
    """

    is_destructive = False
    is_concurrency_safe = False

    def __init__(self, browser_context: Optional[Any] = None):
        self.browser_context = browser_context

    @property
    def name(self) -> str:
        return "manage_tabs"

    @property
    def description(self) -> str:
        return (
            "Manage browser tabs. Actions: 'list' (returns numbered "
            "list of open tabs with URL and title), 'new' (opens a "
            "new tab; requires 'url'), 'close' (closes tab at "
            "'tab_index'; 0-based), 'switch' (makes 'tab_index' the "
            "active tab for subsequent click/fill/get_text). Use "
            "'list' first to discover indices."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "action": create_string_property(
                    description="One of: 'list', 'new', 'close', 'switch'."
                ),
                "tab_index": create_integer_property(
                    description="0-based tab index for 'close' / 'switch'.",
                    minimum=0,
                ),
                "url": create_string_property(
                    description="URL to open for 'new'.",
                ),
            },
            required=["action"],
        )

    async def execute(self, **kwargs) -> str:
        action = (kwargs.get("action") or "").strip().lower()
        if action not in {"list", "new", "close", "switch"}:
            raise BrowserError(
                "manage_tabs: action must be 'list', 'new', 'close', or 'switch'"
            )
        if self.browser_context is None:
            raise BrowserError("Browser context not initialised")

        active_context, pages = _resolve_browser_context(self.browser_context)
        if active_context is not self.browser_context:
            self.browser_context = active_context

        if action == "list":
            if not pages:
                return "No tabs are open."
            lines = ["Open tabs:"]
            for i, p in enumerate(pages):
                try:
                    url = p.url or ""
                except Exception:
                    url = "(unknown)"
                try:
                    title = await p.title()
                except Exception:
                    title = ""
                marker = " *" if (
                    NavigateTool._last_navigated_url == url
                ) else ""
                lines.append(f"  [{i}]{marker} {url}  — {title[:80]}")
            lines.append("(* = current active tab)")
            return "\n".join(lines)

        if action == "new":
            url = kwargs.get("url")
            if not url:
                raise BrowserError("manage_tabs(new): 'url' is required")
            try:
                page = await self.browser_context.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                cur_url = page.url or url
                NavigateTool._remember_page(url, page)
                idx = self.browser_context.pages.index(page)
                return f"Opened new tab [{idx}] at {cur_url}."
            except Exception as e:
                raise BrowserError(f"manage_tabs(new) failed: {e}")

        idx = kwargs.get("tab_index")
        if idx is None or not isinstance(idx, int):
            raise BrowserError(
                f"manage_tabs({action}): 'tab_index' (int) is required"
            )
        if idx < 0 or idx >= len(pages):
            raise BrowserError(
                f"manage_tabs({action}): tab_index {idx} out of range "
                f"(0..{len(pages) - 1})"
            )
        target = pages[idx]

        if action == "close":
            url = target.url
            try:
                await target.close()
            except Exception as e:
                raise BrowserError(f"manage_tabs(close) failed: {e}")
            NavigateTool._url_to_page.pop(url, None)
            if NavigateTool._last_navigated_url == url:
                # Pick another open tab as the new active one
                remaining = [
                    p for p in self.browser_context.pages if not p.is_closed()
                ]
                if remaining:
                    new_active = remaining[-1]
                    NavigateTool._remember_page(new_active.url, new_active)
                else:
                    NavigateTool._last_navigated_url = None
            return f"Closed tab [{idx}] ({url})."

        # action == 'switch'
        try:
            await target.bring_to_front()
        except Exception:
            pass
        cur_url = target.url
        NavigateTool._remember_page(cur_url, target)
        try:
            title = await target.title()
        except Exception:
            title = ""
        return (
            f"Switched to tab [{idx}]: {cur_url}"
            + (f" ({title[:80]})" if title else "")
        )


# ─────────────────────────────────────────────────────────────────────────
# ListInteractiveElementsTool — accessibility-tree-style observation
# ─────────────────────────────────────────────────────────────────────────


class ListInteractiveElementsTool(BaseTool):
    """Return a numbered enumeration of interactive elements on the page.

    This is the WebArena-style ``observation`` complement to ClickTool /
    FillTool. The agent can call this once after navigation, then refer
    to elements by their numeric index in subsequent click/fill calls.

    Output format (one element per line):
        [N] <role> '<accessible_name>'  (selector='<css_selector>')

    The selector column is the **canonical CSS selector** the agent
    should pass back to ``click(selector=...)``  / ``fill(selector=...)``
    — copanion's existing tools accept that directly, so this tool
    bridges the WebArena-style numeric IDs to the existing CSS-based
    primitives without a separate dispatcher.
    """

    is_read_only = True
    is_concurrency_safe = False
    max_result_chars = 30_000

    def __init__(self, browser_context: Optional[Any] = None):
        self.browser_context = browser_context

    @property
    def name(self) -> str:
        return "list_interactive_elements"

    @property
    def description(self) -> str:
        return (
            "Return a numbered list of interactive elements on the "
            "current page (links, buttons, inputs, selects, "
            "textareas, role=button/checkbox/menuitem/tab). Each line "
            "shows '[N] role \"name\"  (selector=\"...\")' where the "
            "selector can be passed directly to click/fill/hover. Call "
            "after navigate / scroll / click whenever you need to "
            "discover what's on the page; far cheaper than failing a "
            "click and reading the recovery hint."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "limit": create_integer_property(
                    description="Max elements to return (default 200).",
                    minimum=1,
                    maximum=2000,
                ),
                "kinds": create_string_property(
                    description=(
                        "Comma-separated subset to keep: 'link,button,"
                        "input,textarea,select,role'. Default: all."
                    ),
                ),
            },
            required=[],
        )

    async def execute(self, **kwargs) -> str:
        limit = int(kwargs.get("limit") or 200)
        kinds_raw = (kwargs.get("kinds") or "").strip().lower()
        kinds = (
            {k.strip() for k in kinds_raw.split(",") if k.strip()}
            if kinds_raw else None
        )

        page = _resolve_active_page(self.browser_context)
        if page is None:
            raise BrowserError("No browser page open. Call navigate first.")

        js = r"""
        ({limit, kinds}) => {
            const want = kinds ? new Set(kinds) : null;
            const inWant = (k) => !want || want.has(k);
            const cssEscape = (s) => {
                if (!s) return '';
                if (window.CSS && CSS.escape) return CSS.escape(s);
                return String(s).replace(/([^a-zA-Z0-9_-])/g, '\\$1');
            };
            const isVisible = (el) => {
                const r = el.getBoundingClientRect();
                if (r.width === 0 && r.height === 0) return false;
                const s = window.getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
                if (el.closest('[aria-hidden="true"]')) return false;
                return true;
            };
            const accName = (el) => {
                const a = el.getAttribute('aria-label')
                       || el.getAttribute('alt')
                       || el.getAttribute('title')
                       || el.getAttribute('placeholder')
                       || (el.value && typeof el.value === 'string' ? el.value : '')
                       || (el.innerText || el.textContent || '');
                return (a || '').replace(/\s+/g, ' ').trim().slice(0, 120);
            };
            const buildCss = (el) => {
                if (el.id) return '#' + cssEscape(el.id);
                const tag = el.tagName.toLowerCase();
                // Prefer name= attribute for inputs (very stable on real sites).
                const name = el.getAttribute && el.getAttribute('name');
                if (name) return tag + '[name="' + name.replace(/"/g, '\\"') + '"]';
                // data-testid is commonly used.
                const dt = el.getAttribute && el.getAttribute('data-testid');
                if (dt) return tag + '[data-testid="' + dt.replace(/"/g, '\\"') + '"]';
                // Fall back to nth-of-type path from nearest ancestor with id, capped at 4 levels.
                const path = [];
                let cur = el;
                let hops = 0;
                while (cur && cur.nodeType === 1 && hops < 5) {
                    let part = cur.tagName.toLowerCase();
                    if (cur.id) { path.unshift('#' + cssEscape(cur.id)); break; }
                    const parent = cur.parentElement;
                    if (parent) {
                        const sibs = Array.from(parent.children).filter(c => c.tagName === cur.tagName);
                        if (sibs.length > 1) {
                            const idx = sibs.indexOf(cur) + 1;
                            part += ':nth-of-type(' + idx + ')';
                        }
                    }
                    path.unshift(part);
                    cur = parent;
                    hops++;
                }
                return path.join(' > ');
            };
            const out = [];
            const seen = new Set();
            const TAGS = ['a', 'button', 'input', 'textarea', 'select'];
            const ROLES = ['button', 'link', 'checkbox', 'menuitem', 'tab', 'option', 'switch', 'radio'];
            const els = document.querySelectorAll([
                ...TAGS, '[role]', '[onclick]', '[tabindex]'
            ].join(','));
            for (const el of els) {
                if (out.length >= limit) break;
                if (!isVisible(el)) continue;
                const tag = el.tagName.toLowerCase();
                let kind = null;
                if (tag === 'a') kind = 'link';
                else if (tag === 'button') kind = 'button';
                else if (tag === 'input') {
                    const t = (el.getAttribute('type') || 'text').toLowerCase();
                    kind = (t === 'submit' || t === 'button') ? 'button' : 'input';
                } else if (tag === 'textarea') kind = 'textarea';
                else if (tag === 'select') kind = 'select';
                else {
                    const role = (el.getAttribute('role') || '').toLowerCase();
                    if (role && ROLES.indexOf(role) !== -1) kind = 'role';
                    else if (el.hasAttribute('onclick') || el.hasAttribute('tabindex')) kind = 'button';
                    else continue;
                }
                if (!inWant(kind)) continue;
                const name = accName(el);
                if (kind === 'link' && !name) continue; // headless anchors are rarely actionable
                const role = (el.getAttribute('role') || kind).toLowerCase();
                const css = buildCss(el);
                const href = (tag === 'a' && el.href) ? el.href : '';
                const dedupKey = role + '|' + name + '|' + css;
                if (seen.has(dedupKey)) continue;
                seen.add(dedupKey);
                out.push({role, name, css, href, kind});
            }
            return out;
        }
        """
        try:
            elements = await page.evaluate(js, {"limit": limit, "kinds": list(kinds) if kinds else None})
        except Exception as e:
            raise BrowserError(f"list_interactive_elements: page eval failed: {e}")

        if not elements:
            return f"No interactive elements found on the current page ({page.url})."

        lines = [
            f"Interactive elements on {page.url} ({len(elements)} shown):",
        ]
        for i, el in enumerate(elements):
            role = el.get("role") or el.get("kind") or "element"
            name = el.get("name") or ""
            css = el.get("css") or ""
            href = el.get("href") or ""
            line = f"  [{i}] {role} '{name}'  (selector='{css}')"
            if href:
                line += f"  href='{href[:120]}'"
            lines.append(line)
        lines.append(
            "\nUsage: pass the selector string directly to "
            "click(selector=...), fill(selector=..., text=...), or "
            "hover(selector=...)."
        )
        return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────
# SelectOptionTool — pick a value from a <select> dropdown
# ─────────────────────────────────────────────────────────────────────────


class SelectOptionTool(BaseTool):
    """Pick one (or more) options in a <select> element.

    Native ``<select>`` elements cannot be reliably operated via
    ``click`` because the browser renders OS-level dropdown widgets.
    Playwright's ``select_option`` handles this correctly across
    Chromium/Firefox/WebKit.
    """

    is_destructive = False
    is_concurrency_safe = False

    def __init__(self, browser_context: Optional[Any] = None):
        self.browser_context = browser_context

    @property
    def name(self) -> str:
        return "select_option"

    @property
    def description(self) -> str:
        return (
            "Choose one option in a native <select> dropdown. Pass "
            "either 'value' (the option's value attribute), 'label' "
            "(visible text), or 'index' (0-based). Use this whenever "
            "the agent sees a select element in list_interactive_elements."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "selector": create_string_property(
                    description="CSS selector of the <select> element.",
                ),
                "value": create_string_property(
                    description="Option's `value` attribute to select.",
                ),
                "label": create_string_property(
                    description="Visible text of the option to select.",
                ),
                "index": create_integer_property(
                    description="0-based option index.",
                    minimum=0,
                ),
            },
            required=["selector"],
        )

    async def execute(self, **kwargs) -> str:
        selector = kwargs.get("selector")
        if not selector:
            raise BrowserError("select_option: 'selector' is required")
        value = kwargs.get("value")
        label = kwargs.get("label")
        index = kwargs.get("index")
        if value is None and label is None and index is None:
            raise BrowserError(
                "select_option: provide one of 'value', 'label', or 'index'"
            )

        page = _resolve_active_page(self.browser_context)
        if page is None:
            raise BrowserError("No browser page open.")

        try:
            # Playwright's select_option takes value/label/index as
            # *keyword* arguments, not a dict. Build the kwargs dict
            # from whichever the caller supplied.
            kw: Dict[str, Any] = {"timeout": 10_000}
            if value is not None:
                kw["value"] = str(value)
                kind = f"value='{value}'"
            elif label is not None:
                kw["label"] = str(label)
                kind = f"label='{label}'"
            else:
                kw["index"] = int(index)
                kind = f"index={index}"

            picked = await page.select_option(selector, **kw)
            try:
                await page.wait_for_load_state("networkidle", timeout=2000)
            except Exception:
                pass
            return (
                f"Selected option in '{selector}' ({kind}). "
                f"Picked values: {picked}." + _post_action_locator(page)
            )
        except Exception as e:
            raise BrowserError(f"select_option failed: {e}")


# ─────────────────────────────────────────────────────────────────────────
# SetCheckboxTool — check / uncheck a checkbox or radio button
# ─────────────────────────────────────────────────────────────────────────


class SetCheckboxTool(BaseTool):
    """Set a checkbox or radio button to the desired state."""

    is_destructive = False
    is_concurrency_safe = False

    def __init__(self, browser_context: Optional[Any] = None):
        self.browser_context = browser_context

    @property
    def name(self) -> str:
        return "set_checkbox"

    @property
    def description(self) -> str:
        return (
            "Set a checkbox / radio / role=checkbox element to the "
            "desired boolean state. ``checked=true`` to tick, ``false`` "
            "to untick. For radio buttons (which can only be checked) "
            "always pass ``checked=true``."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "selector": create_string_property(
                    description="CSS selector of the checkbox/radio.",
                ),
                "checked": create_string_property(
                    description="'true' to check, 'false' to uncheck.",
                ),
            },
            required=["selector", "checked"],
        )

    async def execute(self, **kwargs) -> str:
        selector = kwargs.get("selector")
        checked_raw = kwargs.get("checked")
        if not selector or checked_raw is None:
            raise BrowserError("set_checkbox: 'selector' and 'checked' are required")
        if isinstance(checked_raw, str):
            checked = checked_raw.strip().lower() in {"true", "1", "yes", "y", "on"}
        else:
            checked = bool(checked_raw)

        page = _resolve_active_page(self.browser_context)
        if page is None:
            raise BrowserError("No browser page open.")

        try:
            loc = page.locator(selector).first
            if checked:
                await loc.check(timeout=10_000)
            else:
                await loc.uncheck(timeout=10_000)
            return (
                f"Set '{selector}' to checked={checked}." + _post_action_locator(page)
            )
        except Exception as e:
            raise BrowserError(f"set_checkbox failed: {e}")


# ─────────────────────────────────────────────────────────────────────────
# WaitForElementTool — block until an element appears (AJAX / SPA pages)
# ─────────────────────────────────────────────────────────────────────────


class WaitForElementTool(BaseTool):
    """Wait until a CSS selector becomes visible / attached on the page.

    Useful when a click triggers an AJAX request that takes seconds to
    populate the new content; without a wait the next ``get_text`` call
    would return stale DOM.
    """

    is_destructive = False
    is_concurrency_safe = False

    def __init__(self, browser_context: Optional[Any] = None):
        self.browser_context = browser_context

    @property
    def name(self) -> str:
        return "wait_for_element"

    @property
    def description(self) -> str:
        return (
            "Block until a CSS selector becomes visible on the active "
            "page (or until the timeout elapses). Returns immediately "
            "if the element is already present. Use after a click that "
            "triggers AJAX-rendered content."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "selector": create_string_property(
                    description="CSS selector to wait for.",
                ),
                "timeout_ms": create_integer_property(
                    description="Max wait in milliseconds (default 10000).",
                    minimum=100,
                    maximum=60_000,
                ),
                "state": create_string_property(
                    description=(
                        "Playwright wait state: 'visible' (default), "
                        "'attached', 'hidden', or 'detached'."
                    ),
                ),
            },
            required=["selector"],
        )

    async def execute(self, **kwargs) -> str:
        selector = kwargs.get("selector")
        if not selector:
            raise BrowserError("wait_for_element: 'selector' is required")
        timeout = int(kwargs.get("timeout_ms") or 10_000)
        state = (kwargs.get("state") or "visible").strip().lower()
        if state not in {"visible", "attached", "hidden", "detached"}:
            raise BrowserError(
                "wait_for_element: state must be visible/attached/hidden/detached"
            )

        page = _resolve_active_page(self.browser_context)
        if page is None:
            raise BrowserError("No browser page open.")

        try:
            await page.wait_for_selector(
                selector, state=state, timeout=timeout
            )
            return (
                f"Element '{selector}' reached state '{state}' within {timeout}ms."
                + _post_action_locator(page)
            )
        except Exception as e:
            raise BrowserError(
                f"wait_for_element timed out for '{selector}' (state={state}): {e}"
            )
