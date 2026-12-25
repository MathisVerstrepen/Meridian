import asyncio
import base64
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from models.inference import InferenceCredentials, InferenceProviderEnum
from services.alibaba_token_plan_media import (
    AlibabaMediaCancelled,
    AlibabaTokenPlanMediaError,
    generate_alibaba_image,
    generate_alibaba_video,
)
from services.image_playground.constants import AUTO_ASPECT_RATIO
from services.inference import resolve_model_provider

OPENROUTER_IMAGE_GENERATION_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_VIDEO_GENERATION_URL = "https://openrouter.ai/api/v1/videos"
OPENROUTER_IMAGE_HEADERS = {
    "Content-Type": "application/json",
    "HTTP-Referer": "https://meridian.diikstra.fr/",
    "X-Title": "Meridian",
}


class ImageGenerationProviderError(RuntimeError):
    pass


class VideoGenerationProviderError(RuntimeError):
    pass


@dataclass
class GeneratedImageResult:
    image_bytes: bytes
    extension: str
    model: str


@dataclass
class GeneratedVideoResult:
    video_bytes: bytes
    extension: str
    model: str
    job_id: str


def _provider_error_message(value: Any) -> str:
    if isinstance(value, dict):
        error = value.get("error")
        if isinstance(error, dict):
            raw_message = error.get("message")
            message = _provider_error_message(raw_message) if raw_message else ""
            code = str(error.get("code") or "").strip()
            if raw_message and "{" in str(raw_message):
                return message
            if message and code:
                return f"{message} ({code})"
            if message:
                return message
            if code:
                return code
        if error:
            return _provider_error_message(error)
        raw_message = value.get("message")
        if raw_message:
            return _provider_error_message(raw_message)
        return str(value)

    text = str(value).strip()
    json_start = text.find("{")
    if json_start >= 0:
        try:
            nested_payload, _ = json.JSONDecoder().raw_decode(text[json_start:])
            return _provider_error_message(nested_payload)
        except (TypeError, ValueError):
            pass
    return text


def _extract_error_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return _provider_error_message(response.text) or "Unknown image generation error."

    if isinstance(payload, dict):
        message = _provider_error_message(payload)
        if message:
            return message

    return response.text or "Unknown image generation error."


def _extract_video_extension(content_type: str | None, url: str) -> str:
    content_type = (content_type or "").lower()
    if "webm" in content_type:
        return "webm"
    if "quicktime" in content_type or "mov" in content_type:
        return "mov"
    if "mp4" in content_type or "mpeg" in content_type:
        return "mp4"

    clean_url = url.split("?", 1)[0].lower()
    for extension in ("webm", "mov", "mp4"):
        if clean_url.endswith(f".{extension}"):
            return extension
    return "mp4"


def _normalize_openrouter_headers(api_key: str) -> dict[str, str]:
    return {
        **OPENROUTER_IMAGE_HEADERS,
        "Authorization": f"Bearer {api_key}",
    }


def _openrouter_video_download_headers(
    content_url: str, headers: dict[str, str]
) -> dict[str, str] | None:
    if content_url.startswith("https://openrouter.ai/api/"):
        return headers
    return None


def _openrouter_video_polling_url(job_id: str, polling_url: str) -> str:
    if polling_url:
        return polling_url
    return f"{OPENROUTER_VIDEO_GENERATION_URL}/{job_id}"


def _openrouter_video_response_payload(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise VideoGenerationProviderError(
            f"Video generation service returned an unexpected response: {str(data)[:500]}"
        )

    nested_data = data.get("data")
    if isinstance(nested_data, dict) and (nested_data.get("id") or nested_data.get("error")):
        return nested_data
    return data


def _openrouter_payload_error(data: dict[str, Any]) -> str | None:
    if data.get("error") or data.get("message"):
        return _provider_error_message(data)
    return None


def _build_openrouter_image_modalities(output_modalities: list[str] | None) -> list[str]:
    normalized_modalities = [
        modality.lower() for modality in output_modalities or [] if isinstance(modality, str)
    ]
    if "image" in normalized_modalities and "text" in normalized_modalities:
        return ["image", "text"]
    return ["image"]


async def _generate_image_with_openrouter(
    *,
    credentials: InferenceCredentials,
    model: str,
    message_content: str | list[dict[str, Any]],
    aspect_ratio: str,
    resolution: str,
    source_image_ids: list[str],
    output_modalities: list[str] | None,
    http_client: httpx.AsyncClient,
) -> GeneratedImageResult:
    if not credentials.openrouter_api_key:
        raise ImageGenerationProviderError("OpenRouter is not connected for image generation.")

    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": message_content}],
        "modalities": _build_openrouter_image_modalities(output_modalities),
    }
    if "gemini" in model.lower():
        payload["image_config"] = {"image_size": resolution}
        # Omitting the ratio lets the model pick the output shape itself.
        if not source_image_ids and aspect_ratio != AUTO_ASPECT_RATIO:
            payload["image_config"]["aspect_ratio"] = aspect_ratio

    response = await http_client.post(
        OPENROUTER_IMAGE_GENERATION_URL,
        headers=_normalize_openrouter_headers(credentials.openrouter_api_key),
        json=payload,
    )
    if response.status_code != 200:
        raise ImageGenerationProviderError(
            f"Image generation failed (status {response.status_code}): "
            f"{_extract_error_message(response)}"
        )

    try:
        data = response.json()
    except ValueError as exc:
        raise ImageGenerationProviderError(
            "Image generation service returned invalid JSON."
        ) from exc

    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ImageGenerationProviderError("No image generation result returned by the model.")

    message = choices[0].get("message", {}) if isinstance(choices[0], dict) else {}
    images = message.get("images", []) if isinstance(message, dict) else []
    if not isinstance(images, list) or not images:
        raise ImageGenerationProviderError("No images returned by the model.")

    image_obj = images[0] if isinstance(images[0], dict) else {}
    image_url = image_obj.get("image_url", {}).get("url", "") if isinstance(image_obj, dict) else ""
    if not isinstance(image_url, str) or not image_url:
        raise ImageGenerationProviderError("Image URL missing in response.")

    if image_url.startswith("data:"):
        try:
            header, encoded = image_url.split(",", 1)
            image_bytes = base64.b64decode(encoded)
        except Exception as exc:
            raise ImageGenerationProviderError(f"Failed to decode base64 image: {exc}") from exc

        extension = "png"
        if "jpeg" in header or "jpg" in header:
            extension = "jpg"
        elif "webp" in header:
            extension = "webp"
        return GeneratedImageResult(image_bytes=image_bytes, extension=extension, model=model)

    image_response = await http_client.get(image_url)
    if image_response.status_code != 200:
        raise ImageGenerationProviderError("Failed to download generated image from URL.")
    return GeneratedImageResult(image_bytes=image_response.content, extension="png", model=model)


async def _generate_video_with_openrouter(
    *,
    credentials: InferenceCredentials,
    model: str,
    prompt: str,
    aspect_ratio: str | None,
    resolution: str | None,
    duration: int | None,
    generate_audio: bool,
    input_references: list[dict[str, Any]],
    http_client: httpx.AsyncClient,
) -> GeneratedVideoResult:
    if not credentials.openrouter_api_key:
        raise VideoGenerationProviderError("OpenRouter is not connected for video generation.")

    payload: dict[str, Any] = {"model": model, "prompt": prompt}
    if aspect_ratio:
        payload["aspect_ratio"] = aspect_ratio
    if resolution:
        payload["resolution"] = resolution
    if duration is not None:
        payload["duration"] = duration
    payload["generate_audio"] = generate_audio
    if input_references:
        payload["input_references"] = input_references

    headers = _normalize_openrouter_headers(credentials.openrouter_api_key)
    response = await http_client.post(
        OPENROUTER_VIDEO_GENERATION_URL,
        headers=headers,
        json=payload,
    )
    if response.status_code not in (200, 202):
        raise VideoGenerationProviderError(
            f"Video generation failed (status {response.status_code}): "
            f"{_extract_error_message(response)}"
        )

    try:
        data = response.json()
    except ValueError as exc:
        raise VideoGenerationProviderError(
            "Video generation service returned invalid JSON."
        ) from exc

    status_payload = _openrouter_video_response_payload(data)
    payload_error = _openrouter_payload_error(status_payload)
    if payload_error:
        raise VideoGenerationProviderError(f"Video generation failed: {payload_error}")

    job_id = str(status_payload.get("id") or "")
    if not job_id:
        raise VideoGenerationProviderError(
            "Video generation job response was missing a job id. "
            f"Response: {str(status_payload)[:500]}"
        )
    polling_url = _openrouter_video_polling_url(
        job_id, str(status_payload.get("polling_url") or "")
    )

    for _ in range(20):
        status = str(status_payload.get("status") or "").lower()
        if status == "completed":
            unsigned_urls = status_payload.get("unsigned_urls")
            if not isinstance(unsigned_urls, list) or not unsigned_urls:
                raise VideoGenerationProviderError(
                    "Video generation completed without a video URL."
                )
            content_url = unsigned_urls[0]
            if not isinstance(content_url, str) or not content_url:
                raise VideoGenerationProviderError("Video URL missing in response.")

            video_response = await http_client.get(
                content_url,
                headers=_openrouter_video_download_headers(content_url, headers),
                follow_redirects=True,
            )
            if video_response.status_code != 200:
                raise VideoGenerationProviderError(
                    f"Failed to download generated video from URL "
                    f"(status {video_response.status_code}): "
                    f"{_extract_error_message(video_response)}"
                )
            extension = _extract_video_extension(
                video_response.headers.get("content-type"),
                content_url,
            )
            return GeneratedVideoResult(
                video_bytes=video_response.content,
                extension=extension,
                model=model,
                job_id=job_id,
            )
        if status == "failed":
            error = status_payload.get("error") or "Unknown video generation error."
            raise VideoGenerationProviderError(
                f"Video generation failed: {_provider_error_message(error)}"
            )

        await asyncio.sleep(30)
        poll_response = await http_client.get(polling_url, headers=headers)
        if poll_response.status_code != 200:
            raise VideoGenerationProviderError(
                f"Video generation polling failed (status {poll_response.status_code}): "
                f"{_extract_error_message(poll_response)}"
            )
        try:
            status_payload = poll_response.json()
        except ValueError as exc:
            raise VideoGenerationProviderError(
                "Video generation polling returned invalid JSON."
            ) from exc

    raise VideoGenerationProviderError("Video generation timed out while waiting for completion.")


async def generate_image_with_provider(
    *,
    credentials: InferenceCredentials,
    model: str,
    message_content: str | list[dict[str, Any]],
    aspect_ratio: str,
    resolution: str,
    source_image_ids: list[str],
    http_client: httpx.AsyncClient,
    output_modalities: list[str] | None = None,
) -> GeneratedImageResult:
    provider = resolve_model_provider(model)
    if provider == InferenceProviderEnum.CLAUDE_AGENT:
        raise ImageGenerationProviderError(
            "Claude Agent models do not support image generation yet."
        )
    if provider == InferenceProviderEnum.GITHUB_COPILOT:
        raise ImageGenerationProviderError(
            "GitHub Copilot models do not support direct image generation."
        )
    if provider == InferenceProviderEnum.Z_AI_CODING_PLAN:
        raise ImageGenerationProviderError(
            "Z.AI Coding Plan models do not support direct image generation."
        )
    if provider == InferenceProviderEnum.GEMINI_CLI:
        raise ImageGenerationProviderError(
            "Gemini CLI models do not support direct image generation."
        )
    if provider == InferenceProviderEnum.ALIBABA_TOKEN_PLAN:
        if not credentials.alibaba_token_plan_api_key:
            raise ImageGenerationProviderError(
                "Alibaba Token Plan is not connected for image generation."
            )
        try:
            alibaba_image = await generate_alibaba_image(
                api_key=credentials.alibaba_token_plan_api_key,
                model=model,
                message_content=message_content,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                http_client=http_client,
            )
        except AlibabaTokenPlanMediaError as exc:
            raise ImageGenerationProviderError(str(exc)) from exc
        return GeneratedImageResult(
            image_bytes=alibaba_image.image_bytes,
            extension=alibaba_image.extension,
            model=alibaba_image.model,
        )
    if provider == InferenceProviderEnum.OPENAI_CODEX:
        if not credentials.openai_codex_auth_json:
            raise ImageGenerationProviderError(
                "OpenAI Codex is not connected for image generation."
            )
        from services.openai_codex import generate_image_with_openai_codex

        try:
            generated_image = await generate_image_with_openai_codex(
                auth_json=credentials.openai_codex_auth_json,
                model=model,
                message_content=message_content,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                http_client=http_client,
            )
        except Exception as exc:
            raise ImageGenerationProviderError(str(exc)) from exc
        return GeneratedImageResult(
            image_bytes=generated_image.image_bytes,
            extension=generated_image.extension,
            model=generated_image.model,
        )
    from services.openrouter_image_generation import (
        generate_image_with_openrouter_images_api,
        uses_openrouter_images_api,
    )

    if await uses_openrouter_images_api(model, output_modalities, http_client):
        return await generate_image_with_openrouter_images_api(
            credentials=credentials,
            model=model,
            message_content=message_content,
            aspect_ratio=aspect_ratio,
            resolution=resolution,
            http_client=http_client,
        )
    return await _generate_image_with_openrouter(
        credentials=credentials,
        model=model,
        message_content=message_content,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
        source_image_ids=source_image_ids,
        output_modalities=output_modalities,
        http_client=http_client,
    )


async def generate_video_with_provider(
    *,
    credentials: InferenceCredentials,
    model: str,
    prompt: str,
    aspect_ratio: str | None,
    resolution: str | None,
    duration: int | None,
    input_references: list[dict[str, Any]],
    http_client: httpx.AsyncClient,
    generate_audio: bool = False,
    cancellation_callback: Callable[[], Awaitable[bool]] | None = None,
) -> GeneratedVideoResult:
    provider = resolve_model_provider(model)
    if provider == InferenceProviderEnum.ALIBABA_TOKEN_PLAN:
        if not credentials.alibaba_token_plan_api_key:
            raise VideoGenerationProviderError(
                "Alibaba Token Plan is not connected for video generation."
            )
        try:
            generated_video = await generate_alibaba_video(
                api_key=credentials.alibaba_token_plan_api_key,
                model=model,
                prompt=prompt,
                aspect_ratio=aspect_ratio,
                resolution=resolution,
                duration=duration,
                generate_audio=generate_audio,
                input_references=input_references,
                http_client=http_client,
                cancellation_callback=cancellation_callback,
            )
        except AlibabaMediaCancelled:
            raise
        except AlibabaTokenPlanMediaError as exc:
            raise VideoGenerationProviderError(str(exc)) from exc
        return GeneratedVideoResult(
            video_bytes=generated_video.video_bytes,
            extension=generated_video.extension,
            model=generated_video.model,
            job_id=generated_video.task_id,
        )
    if provider != InferenceProviderEnum.OPENROUTER:
        raise VideoGenerationProviderError(
            "Only OpenRouter models support video generation currently."
        )

    return await _generate_video_with_openrouter(
        credentials=credentials,
        model=model,
        prompt=prompt,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
        duration=duration,
        generate_audio=generate_audio,
        input_references=input_references,
        http_client=http_client,
    )
