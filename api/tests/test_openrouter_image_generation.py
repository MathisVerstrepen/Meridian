import asyncio
import base64
import sys
from pathlib import Path

import httpx
import pytest

sys.path.append(str(Path(__file__).resolve().parents[1] / "app"))

import services.openrouter_image_generation as images_module
import services.provider_image_generation as provider_module
from models.inference import InferenceCredentials

GPT_IMAGE = "openai/gpt-image-2.6-sunburst"
GEMINI = "google/gemini-3-pro-image"
CATALOG = [
    {
        "id": GPT_IMAGE,
        "architecture": {"output_modalities": ["image"]},
        "supported_parameters": {
            "aspect_ratio": {"type": "enum", "values": ["1:1", "3:2", "16:9", "auto"]},
            "input_references": {"type": "range", "min": 0, "max": 2},
        },
    },
    {"id": GEMINI, "architecture": {"output_modalities": ["image", "text"]}},
]
REFERENCE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,cmVm"}}
ENCODED_IMAGE = base64.b64encode(b"image-bytes").decode()


@pytest.fixture(autouse=True)
def reset_catalog_cache(monkeypatch):
    monkeypatch.setattr(
        images_module, "_image_models_cache", images_module._ImageModelsCache({}, 0.0)
    )


def _generate(handler, **overrides):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            arguments = {
                "credentials": InferenceCredentials(openrouter_api_key="test-key"),
                "model": GPT_IMAGE,
                "message_content": "draw",
                "aspect_ratio": "auto",
                "resolution": "1K",
                "source_image_ids": [],
                "output_modalities": ["image"],
                "http_client": client,
                **overrides,
            }
            return await provider_module.generate_image_with_provider(**arguments)

    return asyncio.run(run())


def _handler(requests, response=None):
    def handle(request):
        requests.append(request)
        if request.url.path == "/api/v1/images/models":
            return httpx.Response(200, json={"data": CATALOG})
        if request.url.path == "/api/v1/images":
            return response or httpx.Response(
                200, json={"data": [{"b64_json": ENCODED_IMAGE, "media_type": "image/webp"}]}
            )
        image = {"image_url": {"url": f"data:image/png;base64,{ENCODED_IMAGE}"}}
        return httpx.Response(200, json={"choices": [{"message": {"images": [image]}}]})

    return handle


# The chat image tool does not know the modalities: they are then read from the catalog.
@pytest.mark.parametrize("output_modalities", [["image"], None])
def test_image_only_models_use_the_images_endpoint(output_modalities):
    requests = []
    result = _generate(
        _handler(requests),
        message_content=[{"type": "text", "text": "edit"}, REFERENCE],
        output_modalities=output_modalities,
    )

    assert (result.image_bytes, result.extension) == (b"image-bytes", "webp")
    assert [request.url.path for request in requests] == [
        "/api/v1/images/models",
        "/api/v1/images",
    ]
    assert httpx.Response(200, content=requests[1].content).json() == {
        "model": GPT_IMAGE,
        "prompt": "edit",
        "aspect_ratio": "auto",
        "input_references": [REFERENCE],
    }
    assert requests[1].headers["authorization"] == "Bearer test-key"
    assert requests[1].extensions["timeout"]["read"] == 600.0


@pytest.mark.parametrize("output_modalities", [["image", "text"], None])
def test_models_with_text_output_keep_using_chat_completions(output_modalities):
    requests = []
    _generate(_handler(requests), model=GEMINI, output_modalities=output_modalities)

    assert requests[-1].url.path == "/api/v1/chat/completions"


def test_images_endpoint_errors_are_reported():
    response = httpx.Response(400, json={"error": {"code": 400, "message": "Bad prompt"}})
    with pytest.raises(
        provider_module.ImageGenerationProviderError, match=r"\(status 400\): Bad prompt"
    ):
        _generate(_handler([], response))


def test_images_endpoint_without_image_is_reported():
    with pytest.raises(provider_module.ImageGenerationProviderError, match="No images returned"):
        _generate(_handler([], httpx.Response(200, json={"data": []})))


def test_too_many_references_are_rejected_before_the_paid_request():
    requests = []
    with pytest.raises(provider_module.ImageGenerationProviderError, match="at most 2 reference"):
        _generate(
            _handler(requests),
            message_content=[{"type": "text", "text": "edit"}, *[REFERENCE] * 3],
        )
    assert [request.url.path for request in requests] == ["/api/v1/images/models"]


def test_generation_still_works_when_the_catalog_is_unavailable():
    requests = []
    handler = _handler(requests)

    def handle(request):
        if request.url.path == "/api/v1/images/models":
            return httpx.Response(503)
        return handler(request)

    _generate(handle, aspect_ratio="16:9", resolution="2K")

    payload = httpx.Response(200, content=requests[0].content).json()
    assert (payload["aspect_ratio"], payload["resolution"]) == ("16:9", "2K")


@pytest.mark.parametrize(
    ("requested", "supported", "expected"),
    [
        ("auto", ["1:1", "auto"], "auto"),
        ("auto", ["1:1"], None),
        ("16:9", ["1:1", "16:9"], "16:9"),
        ("437:291", ["1:1", "3:2", "2:3", "auto"], "3:2"),
        ("1:1", [], None),
        ("437:291", None, None),
    ],
)
def test_select_aspect_ratio(requested, supported, expected):
    assert images_module.select_aspect_ratio(requested, supported) == expected
