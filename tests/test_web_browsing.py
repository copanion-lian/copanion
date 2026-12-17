"""
Test: Web Browsing — Browser Tool Integration Tests

Verifies that the agent can use browser tools (navigate, click,
screenshot, get_text, get_page_markdown) to interact with live
web pages.  Each test gives the agent a browsing task and checks
that the expected tools were invoked and that the final response
indicates success rather than an inability to complete the task.

Scenarios covered:
    1. Navigate & screenshot — open Google News, click Technology tab, screenshot
    2. Navigate & extract text — open a page and extract visible text
    3. Navigate & get markdown — open a page and retrieve markdown content
    4. Multi-step navigation — navigate, click a link, then screenshot
    5. Fill form — navigate to a search page, fill a query, and report results

Prerequisites:
    Set OPENAI_API_KEY (or configure Azure) in your .env file.
    Playwright browsers must be installed: ``playwright install chromium``

Usage:
    pytest tests/test_web_browsing.py -v
    pytest tests/test_web_browsing.py -v -k technology_tab
    python tests/test_web_browsing.py
"""

import os
import shutil
import sys
import tempfile

import pytest
import pytest_asyncio

# All async tests and fixtures in this module share one event loop
pytestmark = pytest.mark.asyncio(loop_scope="module")

# Ensure project root is importable when run standalone
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

# Keywords that indicate the agent refused or failed to browse
_FAILURE_PHRASES = [
    "i can't",
    "i cannot",
    "i'm unable",
    "i am unable",
    "not able to",
    "unable to browse",
    "unable to open",
    "unable to access",
    "don't have access",
    "do not have access",
    "cannot interact with",
    "can't interact with",
    "cannot browse",
    "can't browse",
    "cannot click",
    "can't click",
    "cannot take a screenshot",
    "can't take a screenshot",
    "no browser",
    "not supported",
    "i don't have the ability",
    "beyond my capabilities",
]


def _agent_refused(result: str) -> bool:
    """Return True if the agent's response indicates it could not do the task."""
    lower = result.lower()
    return any(phrase in lower for phrase in _FAILURE_PHRASES)


# ─── LLM Judge Helper ──────────────────────────────────────────────────

async def llm_judge(llm_client, task_description: str, result: str, criteria: str) -> bool:
    """Use LLM-as-judge to verify whether an agent result meets criteria."""
    system_prompt = (
        "You are a strict QA judge evaluating whether an AI agent's output "
        "meets the specified acceptance criteria.\n\n"
        "Reply with ONLY one word: PASS or FAIL.\n"
        "Do not add any explanation."
    )
    user_msg = (
        f"## Task\n{task_description}\n\n"
        f"## Agent Output\n{result[:10000]}\n\n"
        f"## Acceptance Criteria\n{criteria}"
    )
    try:
        resp = await llm_client.call(
            system_prompt=system_prompt,
            messages=[{"role": "user", "content": user_msg}],
            tools=None,
            temperature=0.0,
        )
        verdict = resp.get("content", "").strip().upper()
        return "PASS" in verdict
    except Exception:
        return False


# ─── Fixtures ───────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def tmp_base_dir():
    """Create and tear down a temp directory for isolation."""
    tmpdir = tempfile.mkdtemp(prefix="copanion_web_test_")
    yield tmpdir
    shutil.rmtree(tmpdir, ignore_errors=True)
    if "FILE_BASE_PATH" in os.environ:
        del os.environ["FILE_BASE_PATH"]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def components(tmp_base_dir):
    """Bootstrap a real agent with browser tools under tmp_base_dir."""
    os.environ["FILE_BASE_PATH"] = tmp_base_dir

    from copanion.utils.config import get_settings
    settings = get_settings()
    settings.file_base_path = tmp_base_dir
    settings.resolve_paths()
    settings.memory_enabled = False
    settings.scheduler_enabled = False

    from copanion.core.bootstrap import bootstrap_agent, create_browser_context, cleanup_browser

    playwright, browser, browser_context = await create_browser_context(headless=True)

    comps = await bootstrap_agent(
        settings=settings,
        browser_context=browser_context,
        debug=False,
        include_search_tools=False,
        validate_llm=False,
    )
    assert comps.agent is not None, "Agent failed to bootstrap — check LLM config."

    yield comps

    await cleanup_browser(playwright, browser, browser_context)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def agent(components):
    return components.agent


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def llm_client(components):
    return components.llm_client


# ─── Helpers ────────────────────────────────────────────────────────────

def _used_tool(agent, tool_name: str) -> bool:
    """Check whether the agent invoked a specific tool during the last run."""
    return any(
        a.tool_name == tool_name for a in agent.context.action_history
    )


def _used_any_browser_tool(agent) -> bool:
    """Check whether the agent invoked any browser tool."""
    browser_tools = {"navigate", "click", "fill", "get_text", "screenshot", "get_page_markdown"}
    return any(
        a.tool_name in browser_tools for a in agent.context.action_history
    )


# ─── 1. Navigate, Click Tab, Screenshot ────────────────────────────────

async def test_google_news_technology_tab(agent, llm_client, tmp_base_dir):
    """Agent opens Google News, clicks the Technology tab, and takes a screenshot."""
    task = (
        "Please do the following:\n"
        "1. Navigate to https://news.google.com/home?hl=en-US&gl=US&ceid=US:en\n"
        "2. Click on the 'Technology' tab/section.\n"
        "3. Take a screenshot of the resulting page.\n"
        "Report what you see on the page."
    )
    result = await agent.run(task)

    # The agent must NOT refuse
    assert not _agent_refused(result), (
        f"Agent refused the web browsing task:\n{result[:5000]}"
    )

    # The agent must have used navigate
    assert _used_tool(agent, "navigate"), (
        f"Agent did not call 'navigate' tool. Result:\n{result[:5000]}"
    )

    # The agent must have attempted to click
    assert _used_tool(agent, "click"), (
        f"Agent did not call 'click' tool. Result:\n{result[:5000]}"
    )

    # The agent must have taken a screenshot
    assert _used_tool(agent, "screenshot"), (
        f"Agent did not call 'screenshot' tool. Result:\n{result[:5000]}"
    )

    # LLM judge: did the agent actually interact with the page?
    passed = await llm_judge(
        llm_client,
        task_description=task,
        result=result,
        criteria=(
            "The agent must have navigated to Google News, attempted to click "
            "the Technology section/tab, and taken a screenshot. The response "
            "should describe technology-related news content or confirm the "
            "actions were performed. FAIL if the agent says it cannot browse "
            "web pages or cannot take screenshots."
        ),
    )
    assert passed, f"LLM judge FAILED:\n{result[:5000]}"


# ─── 2. Navigate & Extract Text ────────────────────────────────────────

async def test_navigate_and_get_text(agent, llm_client):
    """Agent navigates to a page and extracts visible text."""
    task = (
        "Navigate to https://httpbin.org and extract the visible text "
        "from the page. Tell me what the page says."
    )
    result = await agent.run(task)

    assert not _agent_refused(result), (
        f"Agent refused the task:\n{result[:5000]}"
    )

    assert _used_tool(agent, "navigate"), (
        f"Agent did not call 'navigate'. Result:\n{result[:5000]}"
    )

    assert _used_any_browser_tool(agent), (
        f"Agent did not use any browser tool. Result:\n{result[:5000]}"
    )

    # httpbin.org has known content
    lower = result.lower()
    assert "httpbin" in lower or "http" in lower or "api" in lower or "request" in lower, (
        f"Expected httpbin.org content in result:\n{result[:5000]}"
    )


# ─── 3. Navigate & Get Page Markdown ───────────────────────────────────

async def test_navigate_and_get_markdown(agent, llm_client):
    """Agent navigates to a page and retrieves its markdown content."""
    task = (
        "Navigate to https://httpbin.org and get the full page content "
        "as markdown. Show me the markdown."
    )
    result = await agent.run(task)

    assert not _agent_refused(result), (
        f"Agent refused the task:\n{result[:5000]}"
    )

    assert _used_tool(agent, "navigate"), (
        f"Agent did not call 'navigate'. Result:\n{result[:5000]}"
    )

    passed = await llm_judge(
        llm_client,
        task_description=task,
        result=result,
        criteria=(
            "The agent must have navigated to httpbin.org and returned "
            "content from that page (text about httpbin, HTTP, API, or similar). "
            "FAIL if the agent says it cannot browse or the result is empty."
        ),
    )
    assert passed, f"LLM judge FAILED:\n{result[:5000]}"


# ─── 4. Multi-Step: Navigate, Click Link, Screenshot ───────────────────

async def test_multi_step_browse_and_screenshot(agent, llm_client, tmp_base_dir):
    """Agent navigates, clicks a link, and screenshots the resulting page."""
    task = (
        "Do the following steps:\n"
        "1. Navigate to https://news.ycombinator.com\n"
        "2. Click on the first story link on the page.\n"
        "3. Take a screenshot of the page you land on.\n"
        "Describe what you see."
    )
    result = await agent.run(task)

    assert not _agent_refused(result), (
        f"Agent refused the task:\n{result[:5000]}"
    )

    assert _used_tool(agent, "navigate"), (
        f"Agent did not call 'navigate'. Result:\n{result[:5000]}"
    )

    # Agent should have used click or navigate (for the link)
    used_click_or_nav = _used_tool(agent, "click") or (
        sum(1 for a in agent.context.action_history if a.tool_name == "navigate") >= 2
    )
    assert used_click_or_nav, (
        f"Agent did not click or navigate to a story. Result:\n{result[:5000]}"
    )

    assert _used_tool(agent, "screenshot"), (
        f"Agent did not take a screenshot. Result:\n{result[:5000]}"
    )


# ─── 5. Navigate & Fill Search Form ────────────────────────────────────

async def test_fill_search_form(agent, llm_client):
    """Agent navigates to a search page, fills a query, and reports results."""
    task = (
        "Navigate to https://www.google.com, type 'OpenAI GPT-4' into the "
        "search box, and tell me what you see on the page after searching."
    )
    result = await agent.run(task)

    assert not _agent_refused(result), (
        f"Agent refused the task:\n{result[:5000]}"
    )

    assert _used_tool(agent, "navigate"), (
        f"Agent did not call 'navigate'. Result:\n{result[:5000]}"
    )

    # Agent should have used fill or click (to interact with the search)
    used_interaction = _used_tool(agent, "fill") or _used_tool(agent, "click")
    assert used_interaction, (
        f"Agent did not fill or click on the search page. Result:\n{result[:5000]}"
    )

    passed = await llm_judge(
        llm_client,
        task_description=task,
        result=result,
        criteria=(
            "The agent attempted to navigate to Google, interact with the search "
            "form, and report results. FAIL only if the agent says it cannot "
            "browse or interact with web pages at all."
        ),
    )
    assert passed, f"LLM judge FAILED:\n{result[:5000]}"


# ─── Standalone runner ─────────────────────────────────────────────────

if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
