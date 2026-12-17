"""Check the configured provider; --smoke opts into one small generation."""

import argparse
import asyncio
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit, urlunsplit


def display_endpoint(value: str) -> str:
    """Exclude URL credentials and query parameters from diagnostics."""
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    if parsed.port is not None:
        host += f":{parsed.port}"
    return urlunsplit((parsed.scheme, host, parsed.path, "", ""))


async def check(smoke: bool) -> int:
    from loguru import logger

    # The client can log the original URL at debug level. Print only our
    # sanitized connection summary, never raw provider errors or credentials.
    logger.disable("copanion")
    from copanion.llm.openai_client import OpenAIClient
    from copanion.utils.config import get_settings

    settings = get_settings()
    print(f"Endpoint: {display_endpoint(settings.openai_base_url)}")
    print(f"Model: {settings.openai_model}; authentication: {settings.api_type}")
    client = OpenAIClient(
        api_key=settings.openai_api_key, model=settings.openai_model,
        base_url=settings.openai_base_url, api_type=settings.api_type,
        azure_api_version=settings.azure_api_version, timeout=30, max_retries=0,
    )
    try:
        await client._ensure_auth_ready_async()
        if not smoke:
            models = await client.async_client.models.list()
            for model in sorted(models.data, key=lambda model: model.id):
                print(f"  {model.id}")
            print("Model metadata returned (first page). No inference requested.")
            return 0
        if settings.openai_use_responses_api:
            response = await client.async_client.responses.create(
                model=client.model, input="Reply with exactly: ok",
                max_output_tokens=128, store=False,
            )
            content = response.output_text
        else:
            response = await client.async_client.chat.completions.create(
                model=client.model,
                messages=[{"role": "user", "content": "Reply with exactly: ok"}],
                max_completion_tokens=128,
            )
            content = response.choices[0].message.content if response.choices else ""
        if not content or content.strip().lower() != "ok":
            print("The request returned without the expected 'ok' response.")
            return 1
        print("Inference check passed: ok")
        return 0
    finally:
        await client.async_client.close()
        client.client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="Send one small inference request")
    args = parser.parse_args()
    env_file = os.getenv("COPANION_ENV_FILE")
    if env_file and not Path(env_file).is_file():
        parser.error("COPANION_ENV_FILE must name an existing file")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    try:
        return asyncio.run(check(args.smoke))
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        print(f"Connection check failed: {type(exc).__name__}" + (f" (HTTP {status})" if status else ""))
        if not args.smoke and status == 404:
            print("Model listing may be unavailable. Confirm a model in the provider catalog,")
            print("then use --smoke for one small inference request (consumes quota).")
        print("Check the connection, model, and login. See docs/usage/model-connections.md.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
