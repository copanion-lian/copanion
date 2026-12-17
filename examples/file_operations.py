import asyncio
from copanion.main import main

async def run_file_operations_example():
    """
    An example that uses the file tools to create and read a file.
    """
    task = """
    1. Write the text 'Hello, World!' to a file named 'hello.txt'.
    2. Read the content of the 'hello.txt' file.
    3. Return the content of the file.
    """
    print(f"Running task: {task}")
    await main(task)

if __name__ == "__main__":
    asyncio.run(run_file_operations_example())
