import asyncio
from copanion.main import main

async def run_basic_example():
    """
    A simple example that asks the agent a question.
    """
    task = "北京未来7天的天气如何？温度请用摄氏度表示。"
    print(f"Running task: {task}")
    await main(task)

if __name__ == "__main__":
    asyncio.run(run_basic_example())
