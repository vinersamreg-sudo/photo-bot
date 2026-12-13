"""Replaceable image-edit provider boundary."""

from __future__ import annotations

import base64
import binascii
import io
import mimetypes
import time
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol

from PIL import Image, ImageDraw, ImageOps
from openai import (
    APIConnectionError,
    APITimeoutError,
    BadRequestError,
    OpenAIError,
    RateLimitError,
)

from app.domain import (
    PolicyRejectedError,
    ProviderQuotaError,
    ProviderContextRequest,
    ProviderResult,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from app.ai_diagnostics import OBSERVED, note_upstream
from app.ai_refusals import refusal_reason


class ImageProvider(Protocol):
    name: str
    model: str

    def edit(self, source_path: Path, prompt: str) -> ProviderResult: ...
    def edit_many(self, source_paths: tuple[Path, ...], prompt: str) -> ProviderResult: ...


def _validate_provider_prompt(prompt: str) -> None:
    if not prompt.strip():
        raise ValueError("Image providers require a non-empty prompt")


def _resolve_output_size(configured_size: str, source_path: Path) -> str:
    """Map an automatic edit request to a provider-supported aspect ratio."""

    if configured_size != "auto":
        return configured_size
    with Image.open(source_path) as opened:
        width, height = ImageOps.exif_transpose(opened).size
    if height > width:
        return "1024x1536"
    if width > height:
        return "1536x1024"
    return "1024x1024"


def _provider_error_code(exc: OpenAIError) -> str | None:
    direct = getattr(exc, "code", None)
    if direct:
        return str(direct)
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        nested = body.get("error")
        if isinstance(nested, dict) and nested.get("code"):
            return str(nested["code"])
        if body.get("code"):
            return str(body["code"])
    return None


def _policy_error(exc: BadRequestError, prompt: str) -> PolicyRejectedError:
    body = getattr(exc, "body", None)
    error = body if isinstance(body, dict) else {}
    if isinstance(error.get("error"), dict):
        error = error["error"]
    return PolicyRejectedError("The image request was rejected by provider policy",
                               reason=refusal_reason(error, prompt))


class OpenAIImageProvider:
    name = "openai"

    def __init__(
        self,
        client: Any,
        model: str,
        quality: str = "high",
        size: str = "auto",
        input_fidelity: str = "auto",
        output_format: str = "png",
    ) -> None:
        self.client = client
        self.model = model
        self.quality = quality
        self.size = size
        self.input_fidelity = input_fidelity
        self.output_format = output_format

    def resolve_size(self, source_path: Path) -> str:
        return _resolve_output_size(self.size, source_path)

    def edit(self, source_path: Path, prompt: str) -> ProviderResult:
        return self.edit_many((source_path,), prompt)

    def edit_many(
        self, source_paths: tuple[Path, ...], prompt: str
    ) -> ProviderResult:
        _validate_provider_prompt(prompt)
        if not 1 <= len(source_paths) <= 2:
            raise ValueError("OpenAI provider accepts one or two source images")
        started = time.monotonic()
        with ExitStack() as stack:
            sources = [stack.enter_context(path.open("rb")) for path in source_paths]
            return self._edit_open_files(sources, prompt, self.resolve_size(source_paths[0]), started)

    def edit_bytes(self, source_images: tuple[bytes, ...], prompt: str) -> ProviderResult:
        """Use the same provider contract without staging images on disk."""
        _validate_provider_prompt(prompt)
        if not 1 <= len(source_images) <= 2:
            raise ValueError("OpenAI provider accepts one or two source images")
        started = time.monotonic()
        with ExitStack() as stack:
            sources = []
            for data in source_images:
                source = stack.enter_context(io.BytesIO(data))
                with Image.open(io.BytesIO(data)) as opened:
                    ext = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}.get(opened.format)
                if not ext:
                    raise ValueError("Unsupported gateway image format")
                source.name = f"image.{ext}"
                sources.append(source)
            size = _resolve_output_size(self.size, io.BytesIO(source_images[0]))
            return self._edit_open_files(sources, prompt, size, started)

    def _edit_open_files(self, sources, prompt: str, resolved_size: str, started: float) -> ProviderResult:
        http_status = None
        try:
            request: dict[str, Any] = dict(
                model=self.model,
                image=sources[0] if len(sources) == 1 else sources,
                prompt=prompt,
                quality=self.quality,
                size=resolved_size,
                output_format=self.output_format,
            )
            # GPT Image 2 rejects attempts to override input fidelity.
            if not self.model.startswith("gpt-image-2") and self.input_fidelity != "auto":
                request["input_fidelity"] = self.input_fidelity
            raw_api = getattr(self.client.images, "with_raw_response", None)
            if raw_api is not None:
                raw_response = raw_api.edit(**request)
                if OBSERVED.get() is not None:
                    try:
                        note_upstream(status=raw_response.status_code,
                                      request_id=raw_response.headers.get("x-request-id"))
                    except Exception:
                        pass
                response = raw_response.parse()
                retries = int(getattr(raw_response, "retries_taken", 0) or 0)
                http_status = getattr(raw_response, "status_code", None)
            else:
                response = self.client.images.edit(**request)
                retries = 0
        except APITimeoutError as exc:
            raise ProviderTimeoutError("Image provider timed out") from exc
        except APIConnectionError as exc:
            raise ProviderUnavailableError("Image provider network failure") from exc
        except RateLimitError as exc:
            if OBSERVED.get() is not None:
                note_upstream(code=_provider_error_code(exc))
            if _provider_error_code(exc) == "insufficient_quota":
                raise ProviderQuotaError("Image provider quota is unavailable") from exc
            raise ProviderUnavailableError("Image provider rate limit") from exc
        except BadRequestError as exc:
            if OBSERVED.get() is not None:
                note_upstream(code=_provider_error_code(exc))
            if _provider_error_code(exc) in {
                "moderation_blocked", "content_policy_violation",
            }:
                raise _policy_error(exc, prompt) from exc
            raise ProviderUnavailableError("Image provider rejected the request") from exc
        except OpenAIError as exc:
            raise ProviderUnavailableError("Image provider request failed") from exc
        encoded = response.data[0].b64_json
        if not encoded:
            raise RuntimeError("Provider returned no image bytes")
        usage_object = getattr(response, "usage", None)
        if hasattr(usage_object, "model_dump"):
            usage = usage_object.model_dump(mode="json")
        elif isinstance(usage_object, dict):
            usage = usage_object
        else:
            usage = {}
        note_upstream(status=http_status, request_id=getattr(response, "_request_id", None), usage=usage)
        try:
            image_bytes = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError, TypeError) as exc:
            raise ProviderUnavailableError(
                "Image provider returned invalid image bytes"
            ) from exc
        return ProviderResult(
            image_bytes=image_bytes,
            request_id=getattr(response, "_request_id", None),
            usage=usage,
            retries=retries,
            provider_name=self.name,
            provider_model=self.model,
            image_model=self.model,
            provider_mode="stateless",
            http_status=http_status,
            provider_duration_ms=int((time.monotonic() - started) * 1000),
        )


class OpenAIResponsesImageProvider:
    """Optional Responses image-tool adapter used only for iterative corrections."""

    name = "openai-responses"

    def __init__(
        self,
        client: Any,
        model: str,
        image_model: str,
        quality: str = "medium",
        size: str = "auto",
        output_format: str = "png",
    ) -> None:
        self.client = client
        self.model = model
        self.image_model = image_model
        self.quality = quality
        self.size = size
        self.output_format = output_format

    def resolve_size(self, source_path: Path) -> str:
        return _resolve_output_size(self.size, source_path)

    @staticmethod
    def _image_data_url(source_path: Path) -> str:
        mime_type = mimetypes.guess_type(source_path.name)[0] or "image/png"
        encoded = base64.b64encode(source_path.read_bytes()).decode("ascii")
        return f"data:{mime_type};base64,{encoded}"

    @staticmethod
    def _field(item: Any, name: str) -> Any:
        return item.get(name) if isinstance(item, dict) else getattr(item, name, None)

    def edit_with_context(
        self,
        source_path: Path,
        prompt: str,
        context: ProviderContextRequest,
    ) -> ProviderResult:
        _validate_provider_prompt(prompt)
        started = time.monotonic()
        request: dict[str, Any] = {
            "model": self.model,
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": prompt},
                        {
                            "type": "input_image",
                            "image_url": self._image_data_url(source_path),
                            "detail": "high",
                        },
                    ],
                }
            ],
            "tools": [
                {
                    "type": "image_generation",
                    "action": "edit",
                    "model": self.image_model,
                    "quality": self.quality,
                    "size": self.resolve_size(source_path),
                    "output_format": self.output_format,
                }
            ],
            "tool_choice": {"type": "image_generation"},
            # A response chain cannot work with store=false. Retention is guarded
            # before this adapter is called and cleanup deletes stored responses.
            "store": True,
        }
        if context.previous_response_id:
            request["previous_response_id"] = context.previous_response_id
        elif context.conversation_id:
            request["conversation"] = context.conversation_id
        http_status = None
        retries = 0
        raw_response = None
        try:
            raw_api = getattr(self.client.responses, "with_raw_response", None)
            if raw_api is not None:
                raw_response = raw_api.create(**request)
                response = raw_response.parse()
                http_status = getattr(raw_response, "status_code", None)
                retries = int(getattr(raw_response, "retries_taken", 0) or 0)
            else:
                response = self.client.responses.create(**request)
        except APITimeoutError as exc:
            raise ProviderTimeoutError("Responses image provider timed out") from exc
        except APIConnectionError as exc:
            raise ProviderUnavailableError("Responses image provider network failure") from exc
        except RateLimitError as exc:
            if _provider_error_code(exc) == "insufficient_quota":
                raise ProviderQuotaError("Responses image provider quota is unavailable") from exc
            raise ProviderUnavailableError("Responses image provider rate limit") from exc
        except BadRequestError as exc:
            if _provider_error_code(exc) in {
                "moderation_blocked", "content_policy_violation",
            }:
                raise _policy_error(exc, prompt) from exc
            raise ProviderUnavailableError("Responses image provider rejected the context") from exc
        except OpenAIError as exc:
            raise ProviderUnavailableError("Responses image provider request failed") from exc

        encoded = None
        refusal = None
        for item in getattr(response, "output", ()) or ():
            if self._field(item, "type") == "message":
                for part in self._field(item, "content") or ():
                    if self._field(part, "type") == "refusal":
                        refusal = self._field(part, "refusal") or ""
            if self._field(item, "type") == "image_generation_call":
                encoded = self._field(item, "result")
                if encoded:
                    break
        if not encoded:
            if refusal is not None:
                raise PolicyRejectedError("The image provider returned a refusal",
                                          reason=refusal_reason({"message": refusal}, prompt))
            raise ProviderUnavailableError("Responses image provider returned no image bytes")
        usage_object = getattr(response, "usage", None)
        if hasattr(usage_object, "model_dump"):
            usage = usage_object.model_dump(mode="json")
        elif isinstance(usage_object, dict):
            usage = usage_object
        else:
            usage = {}
        request_id = getattr(response, "_request_id", None)
        if request_id is None and raw_response is not None:
            headers = getattr(raw_response, "headers", {})
            request_id = headers.get("x-request-id") if headers else None
        response_id = getattr(response, "id", None)
        if not response_id:
            raise ProviderUnavailableError("Responses image provider returned no response id")
        try:
            image_bytes = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError, TypeError) as exc:
            raise ProviderUnavailableError(
                "Responses image provider returned invalid image bytes"
            ) from exc
        return ProviderResult(
            image_bytes=image_bytes,
            request_id=request_id,
            usage=usage,
            retries=retries,
            provider_name=self.name,
            provider_model=self.model,
            image_model=self.image_model,
            provider_response_id=response_id,
            provider_conversation_id=context.conversation_id,
            provider_mode="responses",
            context_depth=context.depth,
            http_status=http_status,
            provider_duration_ms=int((time.monotonic() - started) * 1000),
        )


class ContextAwareImageProvider:
    """Keeps the proven Image API as the fail-open production baseline."""

    def __init__(
        self,
        stateless: ImageProvider,
        contextual: OpenAIResponsesImageProvider,
    ) -> None:
        self.stateless = stateless
        self.contextual = contextual
        self.name = stateless.name
        self.model = stateless.model
        self.quality = getattr(stateless, "quality", None)
        self.size = getattr(stateless, "size", None)
        self.output_format = getattr(stateless, "output_format", None)

    def edit(self, source_path: Path, prompt: str) -> ProviderResult:
        return self.stateless.edit(source_path, prompt)

    def edit_many(
        self, source_paths: tuple[Path, ...], prompt: str
    ) -> ProviderResult:
        return self.stateless.edit_many(source_paths, prompt)

    def resolve_size(self, source_path: Path) -> str:
        resolver = getattr(self.stateless, "resolve_size", None)
        return resolver(source_path) if resolver else str(self.size)

    def edit_with_context(
        self,
        source_path: Path,
        prompt: str,
        context: ProviderContextRequest,
    ) -> ProviderResult:
        try:
            return self.contextual.edit_with_context(source_path, prompt, context)
        except (ProviderTimeoutError, ProviderUnavailableError) as exc:
            fallback = self.stateless.edit(source_path, prompt)
            return replace(
                fallback,
                context_fallback_used=True,
                context_fallback_reason=type(exc).__name__,
            )


class FakeImageProvider:
    """Deterministic local provider for unit and integration tests."""

    name = "fake"
    model = "fake-image-edit-v1"
    quality = "fake"
    size = "source"
    output_format = "png"

    def __init__(self, fail: Exception | None = None, color: str = "#d7e8ff") -> None:
        self.fail = fail
        self.color = color
        self.calls = 0

    def edit(self, source_path: Path, prompt: str) -> ProviderResult:
        return self.edit_many((source_path,), prompt)

    def edit_many(
        self, source_paths: tuple[Path, ...], prompt: str
    ) -> ProviderResult:
        _validate_provider_prompt(prompt)
        if not source_paths or len(source_paths) > 2:
            raise ValueError("Fake provider accepts one or two source images")
        self.calls += 1
        if self.fail:
            raise self.fail
        with Image.open(source_paths[0]) as opened:
            image = opened.convert("RGB")
        overlay = Image.new("RGBA", image.size, self.color)
        overlay.putalpha(45)
        result = Image.alpha_composite(image.convert("RGBA"), overlay)
        draw = ImageDraw.Draw(result)
        draw.rectangle((0, 0, min(40, image.width), min(40, image.height)), fill=self.color)
        buffer = io.BytesIO()
        result.convert("RGB").save(buffer, format="PNG")
        return ProviderResult(
            image_bytes=buffer.getvalue(),
            request_id=f"fake-{self.calls}",
            usage={"fake": True},
            estimated_cost_rub=0.0,
            provider_name=self.name,
            provider_model=self.model,
            image_model=self.model,
        )
