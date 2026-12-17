"""Provider-neutral native multimodal input model.

Copanion core represents a user turn as **text plus typed media attachments**
(currently images). Adapters translate these into provider-specific request
shapes (OpenAI-style ``image_url`` content parts) at dispatch time, so core
never binds to one provider's wire format.

Design (see ``docs`` / the multimodal spec):

- ``ImageInput`` — one image attachment: a ``source`` (local path, remote URL,
  or ``data:`` URL), optional ``mime_type``/``detail``/``alt_text``, and a
  ``role`` distinguishing user uploads from runtime observations.
- ``MultimodalInput`` — an optional convenience envelope (``text`` + ``images``)
  for callers that prefer a single object.
- ``normalize_input`` — collapses every accepted input form (plain ``str``,
  ``dict``, ``MultimodalInput``) into ``(text, images)``. The text stays the
  canonical task string used by planning/memory/workspace; images travel in a
  parallel lane and are only merged into message content by ``build_user_content``.
- ``build_user_content`` — returns a plain ``str`` when there are no images
  (fully backward compatible) or an OpenAI-style content-part list otherwise.
- ``content_text`` — extracts the text from either representation (for token
  estimation, logging, and memory).
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple, Union


# Roles distinguish where an image came from. Purely informational metadata —
# adapters treat all roles identically when emitting content parts.
ImageRole = str  # "user_input" | "environment_observation" | "tool_output" | "reference"

# Safe maximum long-edge (pixels) for an attached image. Providers reject very
# large images (e.g. Anthropic caps each dimension at 8000px) and gain no
# accuracy from resolutions beyond ~1568px while paying more tokens. Local
# images larger than this are downscaled before base64 encoding when Pillow is
# available; remote / data URLs are passed through untouched.
_MAX_IMAGE_LONG_EDGE = 1568

_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}


@dataclass
class ImageInput:
    """A single image attachment on a user turn.

    ``source`` is one of: an absolute/relative local file path, a remote
    ``http(s)://`` URL, or an inline ``data:`` URL. ``detail`` maps to the
    OpenAI ``image_url.detail`` hint (``low`` / ``auto`` / ``high``).
    """

    source: str
    mime_type: Optional[str] = None
    detail: Optional[str] = None
    role: ImageRole = "user_input"
    alt_text: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("ImageInput.source must be a non-empty string")
        self.source = self.source.strip()

    @property
    def is_remote(self) -> bool:
        return self.source.startswith(("http://", "https://"))

    @property
    def is_data_url(self) -> bool:
        return self.source.startswith("data:")

    def resolved_mime_type(self) -> str:
        if self.mime_type:
            return self.mime_type
        if self.is_data_url:
            # data:image/png;base64,.... -> image/png
            try:
                return self.source.split(":", 1)[1].split(";", 1)[0] or "image/png"
            except (IndexError, ValueError):
                return "image/png"
        ext = os.path.splitext(self.source)[1].lower()
        return _MIME_BY_EXT.get(ext, "image/png")

    def to_data_url(self) -> str:
        """Return a URL usable as an OpenAI ``image_url.url``.

        Remote and ``data:`` URLs pass through; local files are base64-encoded
        into a ``data:`` URL. Oversized local images are downscaled to a safe
        long edge (when Pillow is available) so providers that cap image
        dimensions (e.g. Anthropic's 8000px limit) don't reject the request.
        Raises ``FileNotFoundError`` for a missing local file so the caller can
        drop or report it.
        """
        if self.is_remote or self.is_data_url:
            return self.source
        path = os.path.expanduser(self.source)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"image source not found: {self.source}")
        data, mime = _encode_image_file(path, self.resolved_mime_type())
        return f"data:{mime};base64,{data}"

    def to_content_part(self) -> Dict[str, Any]:
        """Translate to an OpenAI-style ``image_url`` content part."""
        image_url: Dict[str, Any] = {"url": self.to_data_url()}
        if self.detail:
            image_url["detail"] = self.detail
        return {"type": "image_url", "image_url": image_url}


@dataclass
class MultimodalInput:
    """Optional convenience envelope: text plus image attachments."""

    text: str = ""
    images: List[ImageInput] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)


def _encode_image_file(path: str, mime_type: str) -> Tuple[str, str]:
    """Base64-encode a local image, downscaling it if it is oversized.

    Returns ``(base64_data, mime_type)``. When Pillow is available and either
    dimension exceeds ``_MAX_IMAGE_LONG_EDGE``, the image is resized (preserving
    aspect ratio) and re-encoded so providers that cap image dimensions don't
    reject it. Falls back to the raw bytes when Pillow is unavailable or the
    image cannot be decoded — callers still get a valid (if large) data URL.
    """
    raw = open(path, "rb").read()
    try:
        from PIL import Image  # type: ignore
        import io

        with Image.open(io.BytesIO(raw)) as img:
            width, height = img.size
            longest = max(width, height)
            if longest <= _MAX_IMAGE_LONG_EDGE:
                return base64.standard_b64encode(raw).decode("utf-8"), mime_type
            scale = _MAX_IMAGE_LONG_EDGE / float(longest)
            new_size = (max(1, int(width * scale)), max(1, int(height * scale)))
            resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", None)
            resized = img.resize(new_size, resample) if resample else img.resize(new_size)
            # Encode as PNG for lossless screenshots / unknown modes; JPEG for
            # photographic JPEG sources to keep the payload small.
            out_fmt = "JPEG" if mime_type == "image/jpeg" else "PNG"
            if out_fmt == "JPEG" and resized.mode not in ("RGB", "L"):
                resized = resized.convert("RGB")
            buf = io.BytesIO()
            resized.save(buf, format=out_fmt)
            out_mime = "image/jpeg" if out_fmt == "JPEG" else "image/png"
            return base64.standard_b64encode(buf.getvalue()).decode("utf-8"), out_mime
    except Exception:
        # Pillow missing or decode/resize failed — fall back to raw bytes.
        return base64.standard_b64encode(raw).decode("utf-8"), mime_type


def _coerce_image(item: Any) -> Optional[ImageInput]:
    """Best-effort coercion of one item into an ``ImageInput`` (or ``None``)."""
    if item is None:
        return None
    if isinstance(item, ImageInput):
        return item
    if isinstance(item, str):
        return ImageInput(source=item) if item.strip() else None
    if isinstance(item, dict):
        source = (
            item.get("source")
            or item.get("url")
            or item.get("path")
            or item.get("image_url")
        )
        if isinstance(source, dict):  # OpenAI-style {"image_url": {"url": ...}}
            source = source.get("url")
        if not isinstance(source, str) or not source.strip():
            return None
        return ImageInput(
            source=source,
            mime_type=item.get("mime_type"),
            detail=item.get("detail"),
            role=item.get("role", "user_input"),
            alt_text=item.get("alt_text"),
            metadata=item.get("metadata") or {},
        )
    return None


def coerce_images(items: Any) -> List[ImageInput]:
    """Coerce an arbitrary images argument into a list of ``ImageInput``."""
    if items is None:
        return []
    if isinstance(items, (ImageInput, str, dict)):
        items = [items]
    result: List[ImageInput] = []
    for it in items:
        img = _coerce_image(it)
        if img is not None:
            result.append(img)
    return result


def normalize_input(
    task: Union[str, Dict[str, Any], "MultimodalInput"],
    images: Any = None,
) -> Tuple[str, List[ImageInput]]:
    """Collapse accepted input forms into ``(text, images)``.

    Accepts:
    - a plain ``str`` task (with optional ``images`` argument),
    - a ``MultimodalInput`` envelope,
    - a ``dict`` with ``text`` (or ``task``) and ``images`` keys.

    The returned ``text`` is always a ``str`` so it stays usable as the
    canonical task string for planning, memory, and workspace resolution.
    """
    extra = coerce_images(images)
    if isinstance(task, MultimodalInput):
        return task.text or "", [*task.images, *extra]
    if isinstance(task, dict):
        text = task.get("text")
        if text is None:
            text = task.get("task")
        text = "" if text is None else str(text)
        imgs = coerce_images(task.get("images"))
        return text, [*imgs, *extra]
    # Plain string (or anything else stringifiable).
    return ("" if task is None else str(task)), extra


def build_user_content(
    text: str,
    images: Optional[List[ImageInput]] = None,
) -> Union[str, List[Dict[str, Any]]]:
    """Build a user-message ``content`` value.

    Returns the plain ``text`` string when there are no images (backward
    compatible), otherwise an OpenAI-style content-part list with the text part
    first followed by one ``image_url`` part per image. Images whose local
    source is missing are skipped (best-effort).
    """
    images = images or []
    if not images:
        return text
    parts: List[Dict[str, Any]] = []
    if text:
        parts.append({"type": "text", "text": text})
    for img in images:
        try:
            parts.append(img.to_content_part())
        except (FileNotFoundError, ValueError):
            continue
    if not parts:
        return text
    # If every image failed and there was no text, fall back to the string.
    if len(parts) == 1 and parts[0].get("type") == "text":
        return text
    return parts


def content_text(content: Union[str, List[Dict[str, Any]], None]) -> str:
    """Extract the human-readable text from a message ``content`` value.

    Handles both the plain-string form and the content-part list form, so
    token estimators / loggers / memory can treat multimodal messages
    uniformly without inlining image payloads.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: List[str] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                chunks.append(str(part.get("text") or ""))
        return "\n".join(chunks)
    return str(content)


def image_part_sources(content: Union[str, List[Dict[str, Any]], None]) -> List[str]:
    """Return the ``image_url`` sources from a content-part list (else empty).

    Used by the text-only graceful-degradation path to find which images need
    converting to text.
    """
    if not isinstance(content, list):
        return []
    sources: List[str] = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "image_url":
            url = part.get("image_url")
            if isinstance(url, dict):
                url = url.get("url")
            if isinstance(url, str) and url:
                sources.append(url)
    return sources


def fold_images_to_text(
    content: Union[str, List[Dict[str, Any]], None],
    descriptions: List[str],
) -> str:
    """Collapse a multimodal content-part list into a plain text string.

    Combines the original text parts with ``descriptions`` (one per image, in
    order) labelled as ``[Image description]`` blocks. Used to rewrite a user
    turn for a text-only model after the images have been described by a VLM.
    """
    text = content_text(content)
    blocks: List[str] = []
    if text:
        blocks.append(text)
    multiple = len(descriptions) > 1
    for idx, desc in enumerate(descriptions, start=1):
        label = f"[Image description {idx}]" if multiple else "[Image description]"
        blocks.append(f"{label}\n{desc}")
    return "\n\n".join(blocks)

