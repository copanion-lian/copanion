import asyncio
from copanion.main import main

async def run_web_scraping_example():
    """
    An example that uses the browser tools to scrape a website.
    """
    task = """
    1. Navigate to https://news.ycombinator.com/
    2. Get the text of the first 5 story titles.
    3. Return the titles as a numbered list.
    """
    print(f"Running task: {task}")
    await main(task)

if __name__ == "__main__":
    asyncio.run(run_web_scraping_example())
