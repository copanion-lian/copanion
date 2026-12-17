"""Human-assisted website login tool.

Opens a **visible** browser window for the human to log in manually,
then transfers the authenticated cookies back to the agent's headless
browser context. Generalized for any website that requires interactive
login (LinkedIn, GitHub, etc.).

The agent never handles credentials — the human types directly in a
visible Chromium window. After login, the cookies are injected into the
agent's headless BrowserContext so subsequent browser tool calls
(navigate, get_page_markdown, etc.) are authenticated.
"""

import asyncio
from typing import Any, Dict, Optional

from loguru import logger

from copanion.tools.base import (
    BaseTool,
    create_json_schema,
    create_string_property,
)


class RequestHumanLoginTool(BaseTool):
    """Open a website and ask the human to log in via a visible browser window.

    After the human confirms login, verifies the session by checking for
    an expected URL pattern on the final page. The authenticated cookies
    are then transferred to the shared headless BrowserContext for
    subsequent browser tool calls within the same task.
    """

    is_destructive = False

    def __init__(self, browser_context, ask_human_tool):
        """
        Args:
            browser_context: The shared Playwright BrowserContext.
            ask_human_tool: An AskHumanTool instance for prompting the user.
        """
        self._browser_context = browser_context
        self._ask_human = ask_human_tool

    @property
    def name(self) -> str:
        return "request_human_login"

    @property
    def description(self) -> str:
        return (
            "Open a website in the browser panel and ask the human user to "
            "log in manually. Use this when you need to access authenticated "
            "content on sites like LinkedIn, GitHub, or any service that "
            "requires login. The agent never handles credentials — the user "
            "types directly in the browser. After login, all browser tools "
            "(navigate, get_page_markdown, click, etc.) share the "
            "authenticated session for the rest of the task."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "url": create_string_property(
                    description=(
                        "The login page URL to open. For best results, use "
                        "the site's login page directly (e.g., "
                        "'https://www.linkedin.com/login', "
                        "'https://github.com/login')."
                    ),
                ),
                "site_name": create_string_property(
                    description=(
                        "Human-readable name of the site (e.g., 'LinkedIn', "
                        "'GitHub'). Used in the prompt shown to the user."
                    ),
                ),
                "purpose": create_string_property(
                    description=(
                        "Brief explanation of why login is needed, shown to "
                        "the user (e.g., 'to look up John Doe\\'s education "
                        "history')."
                    ),
                ),
                "success_url_pattern": create_string_property(
                    description=(
                        "Optional URL substring to verify login succeeded. "
                        "After the user says 'done', the tool checks if the "
                        "current page URL contains this string. For LinkedIn, "
                        "use 'linkedin.com/feed' or 'linkedin.com/in/'. "
                        "Leave empty to skip verification."
                    ),
                ),
            },
            required=["url", "site_name"],
            description=(
                "Open a website login page and ask the human to log in. "
                "Returns a status message indicating success or failure."
            ),
        )

    async def execute(self, **kwargs) -> str:
        url: str = kwargs["url"]
        site_name: str = kwargs["site_name"]
        purpose: str = kwargs.get("purpose", "")
        success_url_pattern: str = kwargs.get("success_url_pattern", "")

        # ── Step 1: Launch a VISIBLE browser window for the user ──
        # The agent's browser runs headless — the user can't see it.
        # We launch a separate visible Chromium instance so the user
        # can physically see and interact with the login form.
        from playwright.async_api import async_playwright

        visible_pw = None
        visible_browser = None
        try:
            from copanion.tools.browser.launcher import chromium_launch_options
            visible_pw = await async_playwright().start()
            visible_browser = await visible_pw.chromium.launch(
                **chromium_launch_options(
                    headless=False,
                    args=[
                    "--no-sandbox",
                    "--disable-blink-features=AutomationControlled",
                    ],
                )
            )
            visible_context = await visible_browser.new_context(
                viewport={"width": 1280, "height": 900},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
            )
            page = await visible_context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            logger.info(f"Opened visible {site_name} login window: {page.url}")
        except Exception as e:
            # Clean up on failure
            if visible_browser:
                await visible_browser.close()
            if visible_pw:
                await visible_pw.stop()
            return (
                f"Failed to open {site_name} login window ({url}): {e}\n"
                f"Please check that Chromium/Playwright is installed."
            )

        # ── Step 2: Ask the human to log in ──
        purpose_text = f" ({purpose})" if purpose else ""
        question = (
            f"A {site_name} login window has opened on your screen"
            f"{purpose_text}.\n\n"
            f"Please log in with your {site_name} account in that window, "
            f"then reply **done** when you've successfully logged in.\n\n"
            f"If you don't want to log in, reply **skip** to continue "
            f"without authentication."
        )

        response = await self._ask_human.execute(
            question=question,
            context=f"Need {site_name} login to access authenticated content",
        )

        # ── Step 3: Handle user response ──
        response_lower = response.strip().lower().rstrip(".!,")

        if response_lower in ("skip", "cancel", "no", "abort"):
            await visible_browser.close()
            await visible_pw.stop()
            return (
                f"Login to {site_name} was skipped by the user. "
                f"Proceeding without authentication — some content may "
                f"not be accessible."
            )

        # Require an explicit confirmation that login is complete.
        # BYPASS_APPROVALS auto-responses ("yes", "proceed", "go ahead")
        # and actual user "done" both count as confirmation.
        _CONFIRM = {"done", "logged in", "yes", "ok", "proceed", "go ahead",
                     "sure", "continue", "ready", "finished"}
        if response_lower not in _CONFIRM:
            # Unrecognized response — treat as not confirmed, clean up
            await visible_browser.close()
            await visible_pw.stop()
            return (
                f"Login to {site_name} was not confirmed "
                f"(received: '{response.strip()}'). Please try again and "
                f"reply 'done' after logging in, or 'skip' to proceed "
                f"without authentication."
            )

        # ── Step 4: Transfer cookies from visible browser to headless context ──
        try:
            # Wait briefly for any post-login redirects to settle
            await asyncio.sleep(2)
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=5_000)
            except Exception:
                pass

            current_url = page.url

            # Extract cookies, filtered to the target site's domain to
            # avoid injecting unrelated third-party cookies (SSO, captcha,
            # analytics) into the agent's shared browser context.
            from urllib.parse import urlparse
            target_domain = urlparse(url).netloc.lower()
            # Extract eTLD+1 (e.g., "linkedin.com" from "www.linkedin.com")
            domain_parts = target_domain.split(".")
            etld1 = ".".join(domain_parts[-2:]) if len(domain_parts) >= 2 else target_domain

            all_cookies = await visible_context.cookies()
            filtered_cookies = [
                c for c in all_cookies
                if c.get("domain", "").lstrip(".").endswith(etld1)
            ]
            cookie_count = len(filtered_cookies)

            # Inject filtered cookies into the agent's headless browser context
            if filtered_cookies and self._browser_context:
                await self._browser_context.add_cookies(filtered_cookies)
                logger.info(
                    f"Transferred {cookie_count}/{len(all_cookies)} cookies "
                    f"(filtered to *{etld1}) from {site_name} login to "
                    f"agent browser context"
                )

        except Exception as e:
            logger.warning(f"Cookie transfer failed: {e}")
            current_url = url
            cookie_count = 0
        finally:
            # Close the visible browser — we no longer need it
            try:
                await visible_browser.close()
            except Exception:
                pass
            try:
                await visible_pw.stop()
            except Exception:
                pass

        # ── Step 5: Check login status from visible browser's final URL ──
        verified = True
        if success_url_pattern and success_url_pattern.lower() in current_url.lower():
            logger.info(
                f"{site_name} login verified: URL contains "
                f"'{success_url_pattern}'"
            )
        elif success_url_pattern:
            verified = False
            logger.warning(
                f"{site_name} login verification uncertain: "
                f"final URL '{current_url}' does not contain "
                f"'{success_url_pattern}'"
            )

        if cookie_count > 0 and verified:
            return (
                f"Successfully logged in to {site_name}. "
                f"Transferred {cookie_count} session cookies to the agent's "
                f"browser. You can now use navigate, get_page_markdown, "
                f"click, and other browser tools to access {site_name} "
                f"content with the authenticated session."
            )
        elif cookie_count > 0:
            return (
                f"Login to {site_name} completed — transferred "
                f"{cookie_count} cookies. Login verification was uncertain "
                f"(final URL: {current_url}). Try navigating to the target "
                f"page — the session cookies should work."
            )
        else:
            return (
                f"Login to {site_name} may not have succeeded — "
                f"no cookies were captured. You can still try navigating "
                f"to the target page."
            )
