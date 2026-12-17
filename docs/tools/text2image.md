# text2image

`text2image` uses the Responses API with the hosted `image_generation` tool.
The mainline model reads the prompt and attachments, then calls the image model.
PDF files are passed as `input_file` (original bytes, base64 encoded); image
files are passed as `input_image`. The service handles PDF text/page processing.
There is no Images API or Chat Completions fallback.

```json
{
  "prompt": "Read paper.pdf and draw its method architecture. Use style.png only as a visual style reference. Do not copy its scientific content.",
  "attachments": ["paper.pdf", "style.png"],
  "action": "generate",
  "output_dir": "paper/figures",
  "filename": "method_v1"
}
```

`attachments` accepts up to 10 local files: PDF, images (PNG/JPEG/WebP/GIF),
text/code (including TXT/MD/JSON/TEX), Word, PowerPoint and spreadsheets.
The configured provider must support the requested file type. Total local input
size must be less than 50 MB; provider context/token limits also apply.
Attachments are resolved under the active workspace using the existing file
access boundary. A path in `prompt` alone does not attach that file.

Existing `reference_images` remains supported for local image paths and HTTP(S)
or data URLs. Use `action="generate"` for a new image informed by references,
`action="edit"` for an existing image, or `auto` (default). PDF-only input is
supported for generation but is not an editable input image. To edit a diagram
from a PDF, extract the diagram as an image first.

The output remains PNG, derived PDF, prompt Markdown and manifest JSON.
The manifest records both model names, action, attachment paths and SHA256s,
the original prompt and the returned revised prompt. Existing outputs cannot
be overwritten; use a new filename for revisions. Each call is independent;
pass the previous PNG explicitly to continue editing.

## Configuration

- `TEXT2IMAGE_MODEL=gpt-image-2`: hosted image tool model.
- `TEXT2IMAGE_RESPONSES_MODEL`: mainline model; defaults to `OPENAI_MODEL`.
  This model must support vision/file input and the image generation tool.
- `TEXT2IMAGE_ENDPOINT`, `TEXT2IMAGE_API_TYPE`, `TEXT2IMAGE_API_KEY`:
  optional overrides of the existing OpenAI connection settings. The same
  endpoint must serve the mainline model and its hosted image tool.
- `TEXT2IMAGE_AZURE_API_VERSION=2025-04-01-preview`: Responses-capable Azure API
  version; override if required by your deployment.
- `TEXT2IMAGE_AZURE_IMAGE_DEPLOYMENT`: Azure image deployment name (defaults to
  `TEXT2IMAGE_MODEL`), sent in `x-ms-oai-image-generation-deployment`. This is
  separate from the mainline deployment selected by `TEXT2IMAGE_RESPONSES_MODEL`.
- `TEXT2IMAGE_SIZE=auto`: let the image service choose the output size.
  Normally omit `size` in tool calls and describe layout and aspect ratio in the
  prompt; specify a size only when fixed dimensions are needed.

Endpoints that only expose Images or Chat Completions no longer suffice.
An unsupported endpoint/model/file or missing image result returns an explicit
error. Mainline model usage is billed in addition to image generation usage.

Official references:
- https://developers.openai.com/api/docs/guides/image-generation
- https://developers.openai.com/api/docs/guides/file-inputs
