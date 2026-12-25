"""Client for OpenRouter's dedicated Images API.

Image-only models are not served by chat/completions, so they have to go through this endpoint.
"""

import base64
import logging
import time
from dataclasses import dataclass
from typing import Any

import httpx
from models.inference import InferenceCredentials
from services.image_playground.constants import ASPECT_RATIOS, AUTO_ASPECT_RATIO
from services.provider_image_generation import (
    GeneratedImageResult,
    ImageGenerationProviderError,
    _extract_error_message,
    _normalize_openrouter_headers,
)

logger = logging.getLogger("uvicorn.error")

OPENROUTER_IMAGES_URL = "https://openrouter.ai/api/v1/images"
OPENROUTER_IMAGE_MODELS_URL = f"{OPENROUTER_IMAGES_URL}/models"
IMAGE_MODELS_CACHE_SECONDS = 60 * 60
# The response is not streamed: nothing is received until the image is fully rendered.
IMAGES_TIMEOUT = httpx.Timeout(120.0, connect=10.0, read=600.0)
EXTENSIONS_BY_MEDIA_TYPE = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
}


@dataclass
class _ImageModelsCache:
    models: dict[str, dict[str, Any]]
    expires_at: float


_image_models_cache = _ImageModelsCache(models={}, expires_at=0.0)


async def get_openrouter_image_model(
    model: str, http_client: httpx.AsyncClient
) -> dict[str, Any] | None:
    """Return the Images API catalog entry of a model, or None when it is not available."""
    if time.monotonic() >= _image_models_cache.expires_at:
        try:
            response = await http_client.get(OPENROUTER_IMAGE_MODELS_URL)
            response.raise_for_status()
            _image_models_cache.models = {
                item["id"]: item
                for item in response.json()["data"]
                if isinstance(item, dict) and isinstance(item.get("id"), str)
            }
            _image_models_cache.expires_at = time.monotonic() + IMAGE_MODELS_CACHE_SECONDS
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            logger.warning("Could not load the OpenRouter image model catalog: %s", exc)
    return _image_models_cache.models.get(model.split(":", 1)[0])


async def uses_openrouter_images_api(
    model: str,
    output_modalities: list[str] | None,
    http_client: httpx.AsyncClient,
) -> bool:
    if output_modalities is None:
        catalog_model = await get_openrouter_image_model(model, http_client)
        output_modalities = ((catalog_model or {}).get("architecture") or {}).get(
            "output_modalities"
        )
    normalized_modalities = {str(modality).lower() for modality in output_modalities or []}
    return "image" in normalized_modalities and "text" not in normalized_modalities


def _ratio_value(aspect_ratio: str) -> float | None:
    try:
        width, height = (float(part) for part in aspect_ratio.split(":"))
        return width / height
    except (ValueError, ZeroDivisionError):
        return None


def select_aspect_ratio(aspect_ratio: str, supported: list[str] | None) -> str | None:
    """Return the ratio to request, or None to leave the choice to the provider."""
    if supported is None:
        return aspect_ratio if aspect_ratio in ASPECT_RATIOS else None
    if aspect_ratio in supported:
        return aspect_ratio
    requested_value = _ratio_value(aspect_ratio)
    candidates = {ratio: value for ratio in supported if (value := _ratio_value(ratio))}
    if aspect_ratio == AUTO_ASPECT_RATIO or not requested_value or not candidates:
        return None
    return min(
        candidates,
        key=lambda ratio: max(
            candidates[ratio] / requested_value, requested_value / candidates[ratio]
        ),
    )


def _enum_values(parameters: dict[str, Any], name: str) -> list[str]:
    values = (parameters.get(name) or {}).get("values")
    return values if isinstance(values, list) else []


def build_openrouter_images_payload(
    *,
    model: str,
    message_content: str | list[dict[str, Any]],
    aspect_ratio: str,
    resolution: str,
    catalog_model: dict[str, Any] | None,
) -> dict[str, Any]:
    if isinstance(message_content, str):
        prompt = message_content
        references: list[dict[str, Any]] = []
    else:
        prompt = "\n\n".join(
            str(part.get("text") or "") for part in message_content if part.get("type") == "text"
        )
        references = [part for part in message_content if part.get("type") == "image_url"]

    payload: dict[str, Any] = {"model": model, "prompt": prompt}
    parameters = (catalog_model or {}).get("supported_parameters")
    if isinstance(parameters, dict):
        max_references = (parameters.get("input_references") or {}).get("max", 0)
        if len(references) > max_references:
            raise ImageGenerationProviderError(
                f"{model} accepts at most {max_references} reference image(s)."
            )
        if _enum_values(parameters, "output_format") == ["svg"]:
            raise ImageGenerationProviderError(
                f"{model} only generates SVG images, which are not supported."
            )
        # Providers may reject the parameters that their model does not advertise.
        selected_ratio = select_aspect_ratio(aspect_ratio, _enum_values(parameters, "aspect_ratio"))
        supports_resolution = resolution in _enum_values(parameters, "resolution")
    else:
        selected_ratio = select_aspect_ratio(aspect_ratio, None)
        supports_resolution = True

    if selected_ratio:
        payload["aspect_ratio"] = selected_ratio
    if supports_resolution:
        payload["resolution"] = resolution
    if references:
        payload["input_references"] = references
    return payload


def _parse_images_response(response: httpx.Response, model: str) -> GeneratedImageResult:
    try:
        data = response.json()
    except ValueError as exc:
        raise ImageGenerationProviderError(
            "Image generation service returned invalid JSON."
        ) from exc

    images = data.get("data") if isinstance(data, dict) else None
    image = images[0] if isinstance(images, list) and images else None
    encoded = image.get("b64_json") if isinstance(image, dict) else None
    if not isinstance(image, dict) or not isinstance(encoded, str) or not encoded:
        raise ImageGenerationProviderError("No images returned by the model.")

    media_type = str(image.get("media_type") or "image/png").lower()
    extension = EXTENSIONS_BY_MEDIA_TYPE.get(media_type)
    if extension is None:
        raise ImageGenerationProviderError(f"Unsupported generated image format: {media_type}.")
    try:
        image_bytes = base64.b64decode(encoded)
    except ValueError as exc:
        raise ImageGenerationProviderError(f"Failed to decode base64 image: {exc}") from exc
    return GeneratedImageResult(image_bytes=image_bytes, extension=extension, model=model)


async def generate_image_with_openrouter_images_api(
    *,
    credentials: InferenceCredentials,
    model: str,
    message_content: str | list[dict[str, Any]],
    aspect_ratio: str,
    resolution: str,
    http_client: httpx.AsyncClient,
) -> GeneratedImageResult:
    if not credentials.openrouter_api_key:
        raise ImageGenerationProviderError("OpenRouter is not connected for image generation.")

    payload = build_openrouter_images_payload(
        model=model,
        message_content=message_content,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
        catalog_model=await get_openrouter_image_model(model, http_client),
    )
    response = await http_client.post(
        OPENROUTER_IMAGES_URL,
        headers=_normalize_openrouter_headers(credentials.openrouter_api_key),
        json=payload,
        timeout=IMAGES_TIMEOUT,
    )
    if response.status_code != 200:
        raise ImageGenerationProviderError(
            f"Image generation failed (status {response.status_code}): "
            f"{_extract_error_message(response)}"
        )
    return _parse_images_response(response, model)
