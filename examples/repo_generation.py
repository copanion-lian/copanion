import asyncio
from copanion.main import main

async def run_file_operations_example():
    """
    An example that uses the file tools to generate a repo.
    """
    task = """
Write an Copanion repo that can use web search to help HR managers find candidates for job openings. Output the repo to a folder named HRAgentv5
Requirements of the Copanion:
1. The agent should accept a job description as input.
2. It should use web search to find potential candidates from professional networking sites.
3. The agent should compile a list of candidate names, profiles, and contact information.
4. Finally, it should generate a summary report of the findings.

So your output should be a repo that implements this Copanion with all necessary files.
Requirements of the repo:
1. A README.md that explains what the repo does and how to use it.
2. A requirements.txt or pyproject.toml listing all dependencies.
3. Well-structured code with appropriate modules and functions.
4. Use DuckDuckGo for web search functionality; use other tools as needed to crawl and parse web pages.
5. Include example usage and test cases to demonstrate the agent's capabilities.
    """
    print(f"Running task: {task}")
    await main(task, stream=True)

if __name__ == "__main__":
    asyncio.run(run_file_operations_example())
