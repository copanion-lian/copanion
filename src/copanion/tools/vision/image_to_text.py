"""Image-to-text (multimodal VLM) tool.

General-purpose tool that sends an image + text prompt to a
vision-language model and returns the text response. The model
configuration is read from environment / Settings; callers supply
the image path and prompt.

Supports a ``prompt_file`` parameter so that callers can point at a
static template file instead of reproducing the prompt inline. This
guarantees the exact prompt text is used (LLM agents tend to
paraphrase when asked to copy long text). Optional ``prompt_vars``
(a JSON object) fills ``{key}`` placeholders in the template.
"""

import base64
import os
from typing import Any, Dict, Optional

from loguru import logger

from copanion.tools.base import (
    BaseTool,
    create_json_schema,
    create_string_property,
)


_DEFAULT_DESCRIBE_PROMPT = (
    "Describe this image in detail for a text-only AI assistant that cannot "
    "see it. Transcribe ALL visible text verbatim, and describe layout, "
    "charts, tables, UI elements, and anything else relevant. Be thorough "
    "and faithful; do not speculate beyond what is shown."
)


def _source_to_data_url(source: str) -> str:
    """Return an OpenAI-style ``image_url`` value for any image source.

    Remote ``http(s)://`` and inline ``data:`` URLs pass through; a local file
    path is base64-encoded into a ``data:`` URL.
    """
    if source.startswith(("http://", "https://", "data:")):
        return source
    path = os.path.expanduser(source)
    ext = os.path.splitext(path)[1].lower()
    mime_map = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }
    mime = mime_map.get(ext, "image/png")
    with open(path, "rb") as f:
        encoded = base64.b64encode(f.read()).decode("utf-8")
    return f"data:{mime};base64,{encoded}"


async def describe_image_source(
    source: str,
    prompt: Optional[str] = None,
    *,
    settings: Any = None,
    on_usage: Any = None,
) -> str:
    """Convert one image into a text description via the configured VLM.

    Provider-neutral graceful-degradation helper: when the main agent model is
    text-only, image content can be routed through the configured
    ``IMAGE2TEXT`` model (a vision-capable auxiliary) and folded back into the
    prompt as text. ``source`` may be a local path, an ``http(s)://`` URL, or a
    ``data:`` URL. Returns the description, or ``""`` on any failure (callers
    degrade safely rather than crashing).
    """
    if settings is None:
        try:
            from copanion.utils.config import get_settings

            settings = get_settings()
        except Exception:
            return ""
    if not getattr(settings, "image2text_enabled", True):
        return ""

    model = getattr(settings, "image2text_model", "") or getattr(settings, "openai_model", "")
    endpoint = getattr(settings, "image2text_endpoint", "") or getattr(settings, "openai_base_url", "")
    api_type = getattr(settings, "image2text_api_type", "") or getattr(settings, "api_type", "APIKey")
    api_key = getattr(settings, "image2text_api_key", None) or getattr(settings, "openai_api_key", "")
    api_ver = getattr(settings, "image2text_azure_api_version", "") or getattr(
        settings, "azure_api_version", "2024-12-01-preview"
    )
    try:
        data_url = _source_to_data_url(source)
    except (OSError, ValueError) as e:
        logger.debug(f"describe_image_source: cannot read {source!r}: {e}")
        return ""

    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": prompt or _DEFAULT_DESCRIBE_PROMPT},
            {"type": "image_url", "image_url": {"url": data_url}},
        ],
    }]
    try:
        from copanion.tools.vision.client_factory import (
            build_openai_client,
            call_with_retry,
            record_usage,
        )

        client = build_openai_client(
            endpoint=endpoint, api_key=api_key, api_type=api_type,
            azure_api_version=api_ver, async_=True,
        )

        async def _call():
            return await client.chat.completions.create(model=model, messages=messages)

        response = await call_with_retry(_call, max_retries=2, label="describe_image_source")
        record_usage(response, on_usage=on_usage, model=model)
        return response.choices[0].message.content or ""
    except Exception as e:
        logger.warning(f"describe_image_source: VLM call failed for {source!r}: {e}")
        return ""


class ImageToTextTool(BaseTool):
    """Send an image + text prompt to a VLM and return the text response.

    Supports local image files (encoded as base64 data-URIs). The caller
    is free to craft any prompt — this tool is not tied to a specific
    use-case such as figure review.
    """

    # pure LLM call, independent per invocation. Safe to parallelize.
    is_read_only = True


    def __init__(
        self,
        base_path: str = "/tmp",
        model: str = "gpt-4-turbo",
        endpoint: str = "",
        api_type: str = "APIKey",
        api_key: Optional[str] = None,
        azure_api_version: str = "2024-12-01-preview",
        llm_client: Optional[Any] = None,
    ):
        self._base_path = base_path
        self._model = model
        self._endpoint = endpoint or os.getenv("OPENAI_BASE_URL", "")
        self._api_type = api_type
        self._api_key = api_key or os.getenv("OPENAI_API_KEY", "")
        self._azure_api_version = azure_api_version
        self._on_usage = getattr(llm_client, "_on_usage", None) if llm_client else None
        self._max_retries = getattr(llm_client, "max_retries", 3) if llm_client else 3

    # ── BaseTool interface ────────────────────────────────────────────

    @property
    def name(self) -> str:
        return "image2text"

    @property
    def description(self) -> str:
        return (
            "Send an image together with a text prompt to a multimodal "
            "vision-language model. Returns the model's text response. "
            "Useful for image description, visual Q&A, figure review, "
            "OCR verification, and any task that needs to 'see' an image. "
            "You can supply the prompt inline via 'prompt', or point at "
            "a file via 'prompt_file' (with optional 'prompt_vars' for "
            "{placeholder} substitution). When 'prompt_file' is given "
            "it takes precedence over 'prompt'."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "image_path": create_string_property(
                    "Relative path to the image file "
                    "(e.g. 'paper/figures/main_figure.png')."
                ),
                "prompt": create_string_property(
                    "The text prompt / question to send alongside the "
                    "image. Ignored when 'prompt_file' is provided."
                ),
                "prompt_file": create_string_property(
                    "Absolute or relative path to a text file whose "
                    "contents will be used as the prompt verbatim. "
                    "Supports {placeholder} substitution via "
                    "'prompt_vars'. Takes precedence over 'prompt'. "
                    "Use the absolute skill directory path from the "
                    "activation message for skill-bundled templates."
                ),
                "prompt_vars": {
                    "type": "object",
                    "description": (
                        "Key-value pairs for {placeholder} substitution "
                        "in the prompt template loaded from 'prompt_file'. "
                        "E.g. {\"paper_context\": \"...\", \"caption\": \"...\"}."
                    ),
                    "additionalProperties": {"type": "string"},
                },
            },
            required=["image_path"],
        )

    async def execute(self, **kwargs) -> str:
        image_path: str = kwargs["image_path"]

        # ── Resolve prompt: prompt_file > prompt ──────────────────────
        prompt_file: Optional[str] = kwargs.get("prompt_file")
        prompt_vars: Optional[Dict[str, str]] = kwargs.get("prompt_vars")

        if prompt_file:
            abs_pf = self._resolve_prompt_file(prompt_file)
            if not os.path.exists(abs_pf):
                return f"Error: prompt_file not found at {prompt_file}"
            with open(abs_pf, "r", encoding="utf-8") as f:
                prompt = f.read()
            if prompt_vars and isinstance(prompt_vars, dict):
                # Use str.format_map with a defaultdict-like fallback so
                # missing keys are left as-is (avoids KeyError).
                class _SafeDict(dict):
                    def __missing__(self, key: str) -> str:
                        return "{" + key + "}"
                prompt = prompt.format_map(_SafeDict(prompt_vars))
        else:
            prompt = kwargs.get("prompt", "")
            if not prompt:
                return "Error: either 'prompt' or 'prompt_file' must be provided."

        # ── Resolve and validate image path ───────────────────────────
        abs_image = self._resolve(image_path)
        if not os.path.exists(abs_image):
            return f"Error: image not found at {image_path}"

        # ── Encode image as base64 data-URI ───────────────────────────
        ext = os.path.splitext(abs_image)[1].lower()
        mime_map = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
            ".gif": "image/gif",
        }
        mime = mime_map.get(ext, "image/png")

        with open(abs_image, "rb") as f:
            img_b64 = base64.b64encode(f.read()).decode("utf-8")
        data_url = f"data:{mime};base64,{img_b64}"

        # ── Build messages ────────────────────────────────────────────
        messages: list[dict] = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": data_url},
                    },
                ],
            },
        ]

        # ── Call VLM ──────────────────────────────────────────────────
        try:
            from copanion.tools.vision.client_factory import call_with_retry, record_usage

            client = self._build_async_client()

            async def _call():
                return await client.chat.completions.create(
                    model=self._model,
                    messages=messages,
                )

            response = await call_with_retry(
                _call, max_retries=self._max_retries, label="image2text",
            )
            record_usage(response, on_usage=self._on_usage, model=self._model)
            reply = response.choices[0].message.content or ""
        except Exception as e:
            logger.error(f"image2text call failed: {e}")
            return f"Error: VLM call failed — {e}"

        return reply

    # ── Internals ─────────────────────────────────────────────────────

    def _resolve(self, path: str) -> str:
        """Resolve path against base_path, preventing traversal.

        Accepts both relative paths (joined with base_path) and absolute
        paths (used directly if they fall within base_path).
        """
        if not os.path.isabs(path):
            path = os.path.join(self._base_path, path)
        resolved = os.path.normpath(path)
        if not resolved.startswith(os.path.normpath(self._base_path)):
            raise ValueError(f"Path traversal blocked: {path}")
        return resolved

    @staticmethod
    def _resolve_prompt_file(path: str) -> str:
        """Resolve a prompt_file path.

        Unlike ``_resolve`` (which restricts to *base_path* for images),
        prompt_file is a read-only text template that may live outside the
        research workspace — e.g. in the skill directory. Absolute paths
        are used as-is; relative paths are resolved from the current
        working directory.
        """
        return os.path.normpath(os.path.abspath(path))

    def _build_async_client(self):
        """Build an AsyncOpenAI / AsyncAzureOpenAI client."""
        from copanion.tools.vision.client_factory import build_openai_client

        return build_openai_client(
            endpoint=self._endpoint,
            api_key=self._api_key,
            api_type=self._api_type,
            azure_api_version=self._azure_api_version,
            async_=True,
        )
