import ast
import asyncio
import base64
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest


sys.path.append(str(Path(__file__).resolve().parents[1] / "app"))

from models.inference import InferenceCredentials
import services.provider_image_generation as provider_module
from services.alibaba_token_plan_media import AlibabaImageResult, AlibabaVideoResult


def _load_provider_image_generation_functions():
    source_path = Path(__file__).resolve().parents[1] / "app/services/provider_image_generation.py"
    module = ast.parse(source_path.read_text())
    selected_names = {
        "OPENROUTER_IMAGE_GENERATION_URL",
        "OPENROUTER_VIDEO_GENERATION_URL",
        "OPENROUTER_IMAGE_HEADERS",
        "ImageGenerationProviderError",
        "GeneratedImageResult",
        "_provider_error_message",
        "_extract_error_message",
        "_normalize_openrouter_headers",
        "_openrouter_video_download_headers",
        "_openrouter_video_polling_url",
        "_openrouter_video_response_payload",
        "_openrouter_payload_error",
        "_build_openrouter_image_modalities",
        "_generate_image_with_openrouter",
    }
    selected_nodes = []
    for node in module.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id in selected_names for target in node.targets
        ):
            selected_nodes.append(node)
        if (
            isinstance(node, (ast.ClassDef, ast.AsyncFunctionDef, ast.FunctionDef))
            and node.name in selected_names
        ):
            selected_nodes.append(node)

    isolated_module = ast.Module(body=selected_nodes, type_ignores=[])
    namespace = {
        "Any": Any,
        "base64": base64,
        "dataclass": dataclass,
        "json": json,
        "httpx": httpx,
        "InferenceCredentials": InferenceCredentials,
    }
    exec(compile(isolated_module, str(source_path), "exec"), namespace)
    return namespace


_provider_image_generation_functions = _load_provider_image_generation_functions()
_build_openrouter_image_modalities = _provider_image_generation_functions[
    "_build_openrouter_image_modalities"
]
_generate_image_with_openrouter = _provider_image_generation_functions[
    "_generate_image_with_openrouter"
]
_openrouter_video_download_headers = _provider_image_generation_functions[
    "_openrouter_video_download_headers"
]
_openrouter_video_polling_url = _provider_image_generation_functions[
    "_openrouter_video_polling_url"
]
_openrouter_video_response_payload = _provider_image_generation_functions[
    "_openrouter_video_response_payload"
]
_openrouter_payload_error = _provider_image_generation_functions["_openrouter_payload_error"]
_provider_error_message = _provider_image_generation_functions["_provider_error_message"]


def test_openrouter_image_modalities_match_model_outputs():
    assert _build_openrouter_image_modalities(["image"]) == ["image"]
    assert _build_openrouter_image_modalities(["text", "image"]) == ["image", "text"]
    assert _build_openrouter_image_modalities(None) == ["image"]


def test_openrouter_image_only_models_request_image_modality_only():
    class FakeResponse:
        status_code = 200

        def json(self):
            encoded = base64.b64encode(b"image-bytes").decode("utf-8")
            return {
                "choices": [
                    {
                        "message": {
                            "images": [{"image_url": {"url": f"data:image/png;base64,{encoded}"}}]
                        }
                    }
                ]
            }

    class FakeClient:
        def __init__(self):
            self.payload = None

        async def post(self, url, headers, json):
            self.payload = json
            return FakeResponse()

    fake_client = FakeClient()
    result = asyncio.run(
        _generate_image_with_openrouter(
            credentials=InferenceCredentials(openrouter_api_key="test-key"),
            model="sourceful/riverflow-v2-pro",
            message_content="Create an image",
            aspect_ratio="1:1",
            resolution="1K",
            source_image_ids=[],
            output_modalities=["image"],
            http_client=fake_client,
        )
    )

    assert fake_client.payload["modalities"] == ["image"]
    assert result.image_bytes == b"image-bytes"


def test_openrouter_video_download_headers_only_for_openrouter_api_urls():
    headers = {"Authorization": "Bearer test-key"}

    assert (
        _openrouter_video_download_headers(
            "https://openrouter.ai/api/v1/videos/job-123/content?index=0",
            headers,
        )
        == headers
    )
    assert _openrouter_video_download_headers("https://cdn.example.com/video.mp4", headers) is None


def test_openrouter_video_polling_url_falls_back_to_job_endpoint():
    assert (
        _openrouter_video_polling_url("job-123", "")
        == "https://openrouter.ai/api/v1/videos/job-123"
    )
    assert (
        _openrouter_video_polling_url(
            "job-123",
            "https://openrouter.ai/api/v1/videos/custom-job",
        )
        == "https://openrouter.ai/api/v1/videos/custom-job"
    )


def test_openrouter_video_response_payload_unwraps_data_envelope():
    payload = {"data": {"id": "job-123", "status": "pending"}}

    assert _openrouter_video_response_payload(payload) == {
        "id": "job-123",
        "status": "pending",
    }


def test_openrouter_payload_error_extracts_provider_message():
    assert (
        _openrouter_payload_error({"error": {"message": "Audio is not supported"}})
        == "Audio is not supported"
    )


def test_provider_error_message_parses_http_status_json_string():
    message = (
        'HTTP 400: {"error":{"code":"InputImageSensitiveContentDetected.PrivacyInformation",'
        '"message":"The request failed because the input image may contain real person.",'
        '"param":"","type":"BadRequest"}} (400)'
    )

    assert _provider_error_message(message) == (
        "The request failed because the input image may contain real person. "
        "(InputImageSensitiveContentDetected.PrivacyInformation)"
    )


def test_provider_error_message_parses_nested_http_status_json_message():
    payload = {
        "error": {
            "code": "400",
            "message": (
                'HTTP 400: {"error":{"code":"InputImageSensitiveContentDetected.PrivacyInformation",'
                '"message":"The request failed because the input image may contain real person.",'
                '"param":"","type":"BadRequest"}} (400)'
            ),
        }
    }

    assert _provider_error_message(payload) == (
        "The request failed because the input image may contain real person. "
        "(InputImageSensitiveContentDetected.PrivacyInformation)"
    )


@pytest.mark.parametrize(
    ("aspect_ratio", "expected_image_config"),
    [
        ("auto", {"image_size": "1K"}),
        ("16:9", {"image_size": "1K", "aspect_ratio": "16:9"}),
    ],
)
def test_openrouter_gemini_omits_auto_aspect_ratio(aspect_ratio, expected_image_config):
    encoded = base64.b64encode(b"image-bytes").decode("utf-8")
    payloads = []

    class FakeResponse:
        status_code = 200

        def json(self):
            image = {"image_url": {"url": f"data:image/png;base64,{encoded}"}}
            return {"choices": [{"message": {"images": [image]}}]}

    class FakeClient:
        async def post(self, url, headers, json):
            payloads.append(json)
            return FakeResponse()

    asyncio.run(
        provider_module._generate_image_with_openrouter(
            credentials=InferenceCredentials(openrouter_api_key="test-key"),
            model="google/gemini-image",
            message_content="Create an image",
            aspect_ratio=aspect_ratio,
            resolution="1K",
            source_image_ids=[],
            output_modalities=["image", "text"],
            http_client=FakeClient(),
        )
    )

    assert payloads[0]["image_config"] == expected_image_config


def test_dispatcher_routes_alibaba_image_without_changing_openrouter(monkeypatch):
    captured = {}

    async def fake_generate(**kwargs):
        captured.update(kwargs)
        return AlibabaImageResult(b"image", "png", kwargs["model"])

    monkeypatch.setattr(provider_module, "generate_alibaba_image", fake_generate)
    result = asyncio.run(
        provider_module.generate_image_with_provider(
            credentials=InferenceCredentials(alibaba_token_plan_api_key="sk-sp-secret"),
            model="alibaba-token-plan/future-image",
            message_content="draw",
            aspect_ratio="1:1",
            resolution="1K",
            source_image_ids=[],
            http_client=object(),
        )
    )

    assert result.image_bytes == b"image"
    assert captured["api_key"] == "sk-sp-secret"
    assert captured["model"] == "alibaba-token-plan/future-image"


def test_dispatcher_routes_alibaba_video_and_forwards_cancellation(monkeypatch):
    captured = {}

    async def fake_generate(**kwargs):
        captured.update(kwargs)
        return AlibabaVideoResult(b"video", "mp4", kwargs["model"], "opaque-task")

    async def cancellation_callback():
        return False

    monkeypatch.setattr(provider_module, "generate_alibaba_video", fake_generate)
    result = asyncio.run(
        provider_module.generate_video_with_provider(
            credentials=InferenceCredentials(alibaba_token_plan_api_key="sk-sp-secret"),
            model="alibaba-token-plan/happyhorse-future-t2v",
            prompt="move",
            aspect_ratio="16:9",
            resolution="720p",
            duration=None,
            input_references=[],
            http_client=object(),
            cancellation_callback=cancellation_callback,
        )
    )

    assert result.job_id == "opaque-task"
    assert captured["cancellation_callback"] is cancellation_callback
