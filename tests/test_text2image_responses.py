"""Responses transport and attachment tests; no live API charges."""

import base64
import hashlib
import json
from io import BytesIO

import httpx
import pytest
from openai import OpenAI
from PIL import Image

from copanion.tools.vision.text_to_image import TextToImageTool


def png_bytes():
    out = BytesIO()
    Image.new("RGB", (16, 16), "white").save(out, format="PNG")
    return out.getvalue()


def response_body(**overrides):
    body = {
        "id": "resp_test",
        "object": "response",
        "created_at": 0,
        "model": "gpt-5.4",
        "status": "completed",
        "output": [
            {
                "type": "image_generation_call",
                "id": "ig_test",
                "status": "completed",
                "result": base64.b64encode(png_bytes()).decode(),
                "revised_prompt": "A diagram grounded in the attached paper.",
            }
        ],
        "usage": {"input_tokens": 30, "output_tokens": 10, "total_tokens": 40},
    }
    body.update(overrides)
    return body


def tool_with_transport(tmp_path, monkeypatch, handler):
    client = OpenAI(
        api_key="test", http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    tool = TextToImageTool(api_mode="responses", base_path=str(tmp_path), responses_model="gpt-5.4")
    monkeypatch.setattr(tool, "_build_client", lambda: client)
    return tool


@pytest.mark.asyncio
async def test_pdf_and_image_sent_to_responses_and_provenance_saved(tmp_path, monkeypatch):
    import fitz

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with fitz.open() as doc:
        doc.new_page().insert_text((30, 40), "Method: encoder then decoder.")
        doc.save(workspace / "paper.pdf")
    (workspace / "reference.png").write_bytes(png_bytes())
    (workspace / "notes.md").write_text("Use blue for the encoder.")
    captured = []

    def handler(request):
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        captured.append(body)
        return httpx.Response(200, json=response_body())

    tool = tool_with_transport(tmp_path, monkeypatch, handler)
    tool._get_active_workspace = lambda: str(workspace)
    result = await tool.execute(
        prompt="Draw the method from the PDF.",
        attachments=["paper.pdf", "reference.png", "notes.md"],
        output_dir="figures",
        filename="method",
        action="generate",
    )
    assert "generated successfully" in result
    body = captured[0]
    assert body["model"] == "gpt-5.4"
    assert body["tools"] == [
        {
            "type": "image_generation",
            "model": "gpt-image-1",
            "action": "generate",
            "size": "auto",
            "output_format": "png",
        }
    ]
    assert body["tool_choice"] == {"type": "image_generation"}
    assert body["store"] is False
    parts = body["input"][0]["content"]
    assert [p["type"] for p in parts] == ["input_text", "input_file", "input_image", "input_file"]
    assert (
        base64.b64decode(parts[1]["file_data"].split(",", 1)[1])
        == (workspace / "paper.pdf").read_bytes()
    )
    assert parts[1]["file_data"].startswith("data:application/pdf;base64,")
    manifest = json.loads((workspace / "figures/method_manifest.json").read_text())
    assert manifest["api"] == "responses"
    assert manifest["responses_model"] == "gpt-5.4"
    assert (
        manifest["attachments"][0]["sha256"]
        == hashlib.sha256((workspace / "paper.pdf").read_bytes()).hexdigest()
    )
    assert "grounded in the attached paper" in (workspace / "figures/method_prompt.md").read_text()
    with Image.open(workspace / "figures/method.png") as image:
        assert image.size == (16, 16)


@pytest.mark.asyncio
async def test_legacy_reference_images_and_prompt_only(tmp_path, monkeypatch):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=response_body())

    tool = tool_with_transport(tmp_path, monkeypatch, handler)
    (tmp_path / "previous.png").write_bytes(png_bytes())
    for name, inputs in [
        ("first", {}),
        ("edited", {"reference_images": ["previous.png"], "action": "edit"}),
    ]:
        result = await tool.execute(
            prompt="Draw a box", output_dir="figures", filename=name, **inputs
        )
        assert "generated successfully" in result
    assert len(requests[0]["input"][0]["content"]) == 1
    assert requests[1]["input"][0]["content"][1]["type"] == "input_image"
    assert requests[1]["tools"][0]["action"] == "edit"


@pytest.mark.asyncio
@pytest.mark.parametrize("attachment", ["missing.pdf", "../outside.pdf", "bad.zip", "empty.txt"])
async def test_invalid_attachments_make_no_network_call(tmp_path, monkeypatch, attachment):
    (tmp_path / "bad.zip").write_bytes(b"not supported")
    (tmp_path / "empty.txt").touch()
    tool = TextToImageTool(api_mode="responses", base_path=str(tmp_path))
    monkeypatch.setattr(tool, "_build_client", lambda: pytest.fail("must validate before API call"))
    result = await tool.execute(prompt="draw", attachments=[attachment], output_dir="figures")
    assert result.startswith("Error: invalid")
    assert not (tmp_path / "figures").exists()


@pytest.mark.asyncio
async def test_symlink_attachment_cannot_escape_base(tmp_path, monkeypatch):
    (tmp_path / "escape.pdf").symlink_to("/etc/passwd")
    tool = TextToImageTool(api_mode="responses", base_path=str(tmp_path))
    result = await tool.execute(prompt="draw", attachments=["escape.pdf"], output_dir="figures")
    assert "traversal blocked" in result


@pytest.mark.asyncio
async def test_oversized_input_and_pdf_only_edit_rejected(tmp_path):
    tool = TextToImageTool(api_mode="responses", base_path=str(tmp_path))
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-test")
    result = await tool.execute(
        prompt="edit", attachments=["paper.pdf"], action="edit", output_dir="figures"
    )
    assert "requires an input image" in result
    with pdf.open("wb") as f:
        f.truncate(50 * 1024 * 1024)
    result = await tool.execute(prompt="draw", attachments=["paper.pdf"], output_dir="figures")
    assert "50 MB" in result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        response_body(output=[]),
        response_body(status="incomplete", incomplete_details={"reason": "max_output_tokens"}),
        response_body(
            output=[
                {
                    "type": "image_generation_call",
                    "id": "ig_test",
                    "status": "failed",
                    "result": None,
                }
            ]
        ),
    ],
)
async def test_no_success_or_artifacts_for_failed_generation(tmp_path, monkeypatch, body):
    tool = tool_with_transport(
        tmp_path, monkeypatch, lambda request: httpx.Response(200, json=body)
    )
    result = await tool.execute(prompt="draw", output_dir="figures")
    assert "Error generating figure via Responses API" in result
    assert not list((tmp_path / "figures").glob("*.png"))
    assert not list((tmp_path / "figures").glob("*manifest.json"))


@pytest.mark.asyncio
async def test_unsupported_endpoint_does_not_fall_back(tmp_path, monkeypatch):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "image_generation unsupported",
                    "type": "invalid_request_error",
                }
            },
        )

    tool = tool_with_transport(tmp_path, monkeypatch, handler)
    result = await tool.execute(prompt="draw", output_dir="figures")
    assert "must support Responses" in result
    assert paths == ["/v1/responses"]


@pytest.mark.asyncio
async def test_azure_responses_version_and_image_deployment_header(tmp_path, monkeypatch):
    from openai import AzureOpenAI

    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=response_body())

    client = AzureOpenAI(
        azure_endpoint="https://example.openai.azure.com",
        api_key="test",
        api_version="2025-04-01-preview",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    tool = TextToImageTool(api_mode="responses",
        base_path=str(tmp_path),
        model="gpt-image-2.5-sunburst",
        responses_model="mainline-deployment",
        azure_image_deployment="drawing-deployment",
    )
    monkeypatch.setattr(tool, "_build_client", lambda: client)
    result = await tool.execute(prompt="draw", output_dir="figures")
    assert "generated successfully" in result
    request = seen[0]
    assert request.url.path == "/openai/responses"
    assert request.url.params["api-version"] == "2025-04-01-preview"
    assert request.headers["x-ms-oai-image-generation-deployment"] == "drawing-deployment"
    body = json.loads(request.content)
    assert body["model"] == "mainline-deployment"
    assert body["tools"][0]["model"] == "gpt-image-2.5-sunburst"


def test_settings_default_uses_responses_capable_azure_version():
    from copanion.utils.config import Settings

    assert Settings.model_fields["text2image_azure_api_version"].default == "2025-04-01-preview"


@pytest.mark.asyncio
async def test_rate_limits_wait_inside_tool_until_image(tmp_path, monkeypatch):
    import asyncio

    attempts = []
    sleeps = []

    def handler(request):
        attempts.append(request)
        if len(attempts) <= 6:
            headers = {"retry-after-ms": "125000"} if len(attempts) == 1 else {}
            return httpx.Response(
                429, headers=headers,
                json={"statusCode": 429, "message": "Token limit is exceeded. Try again in 17 seconds."},
            )
        return httpx.Response(200, json=response_body())

    async def sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    client = OpenAI(api_key="test", max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    tool = TextToImageTool(api_mode="responses", base_path=str(tmp_path), responses_model="gpt-5.4")
    tool._max_retries = 1
    monkeypatch.setattr(tool, "_build_client", lambda: client)
    result = await tool.execute(prompt="Draw a method.", output_dir="figures")
    assert "generated successfully" in result
    assert len(attempts) == 7
    assert sleeps == [125.0] + [17.0] * 5
    assert (tmp_path / "figures/output.png").exists()


@pytest.mark.asyncio
async def test_rate_limit_wait_can_be_cancelled(tmp_path, monkeypatch):
    import asyncio

    def handler(request):
        return httpx.Response(429, json={"message": "Try again in 17 seconds."})

    async def sleep(delay):
        raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", sleep)
    client = OpenAI(api_key="test", max_retries=0,
                    http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    tool = TextToImageTool(api_mode="responses", base_path=str(tmp_path))
    monkeypatch.setattr(tool, "_build_client", lambda: client)
    with pytest.raises(asyncio.CancelledError):
        await tool.execute(prompt="Draw.", output_dir="figures")
    assert not (tmp_path / "figures/output.png").exists()
