"""Generate optional OpenAI images and save them locally."""

from __future__ import annotations

import base64
import io
import json
import os
import re
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from PIL import Image


_SERVICE = "YURI OpenAI Images"
_ACCOUNT = "api-key"
_MAX_RESPONSE = 44 * 1024 * 1024
IMAGE_MODELS = ("gpt-image-2.6-sunburst", "gpt-image-2.6-flare", "gpt-image-2")
IMAGE_SIZES = {"Square": "1024x1024", "Landscape": "1536x1024", "Portrait": "1024x1536"}


class ImageGenerationError(RuntimeError):
    """A request could not produce a valid image."""


def _keyring():
    from yuri.integrations.google import _secure_keyring

    return _secure_keyring()


def image_key() -> str:
    return os.environ.get("OPENAI_API_KEY", "").strip() or (_keyring().get_password(_SERVICE, _ACCOUNT) or "")


def save_image_key(key: str) -> None:
    key = key.strip()
    if not key or any(not 33 <= ord(character) <= 126 for character in key):
        raise ImageGenerationError("Enter an OpenAI API key without spaces.")
    _keyring().set_password(_SERVICE, _ACCOUNT, key)


def forget_image_key() -> None:
    import keyring

    try:
        _keyring().delete_password(_SERVICE, _ACCOUNT)
    except keyring.errors.PasswordDeleteError:
        pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def generate_image(prompt: str, model: str, size: str, timeout: int = 180) -> bytes:
    prompt = prompt.strip()
    if not prompt:
        raise ImageGenerationError("Describe the image you want to generate.")
    if len(prompt) > 32_000:
        raise ImageGenerationError("Shorten the prompt to 32,000 characters or fewer.")
    if model != "chatgpt-image-latest" and not re.fullmatch(r"gpt-image-[A-Za-z0-9][A-Za-z0-9._-]{0,78}", model):
        raise ImageGenerationError("Choose a GPT Image model. Check YURI_IMAGE_MODEL if you set a custom ID.")
    if size not in IMAGE_SIZES.values():
        raise ImageGenerationError("Choose Square, Landscape or Portrait.")
    key = image_key()
    if not key:
        raise ImageGenerationError("Save an OpenAI API key or set OPENAI_API_KEY to generate an image.")
    if any(not 33 <= ord(character) <= 126 for character in key):
        raise ImageGenerationError("The OpenAI API key contains invalid characters. Check the key setting.")
    req = Request(
        "https://api.openai.com/v1/images/generations",
        json.dumps({"model": model, "prompt": prompt, "size": size, "quality": "medium",
                    "n": 1, "output_format": "png"}).encode(),
        {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "YURI"},
    )
    try:
        with build_opener(_NoRedirect()).open(req, timeout=timeout) as response:
            raw = response.read(_MAX_RESPONSE + 1)
    except HTTPError as exc:
        try:
            detail = json.loads(exc.read(8192)).get("error", {})
            code = detail.get("code") if isinstance(detail, dict) else None
            if not isinstance(code, str):
                code = None
        except (OSError, ValueError, AttributeError, HTTPException):
            code = None
        finally:
            exc.close()
        if code in {"model_not_found", "unsupported_model"}:
            error = "This image model is unavailable to the OpenAI project. Choose another model."
        elif code in {"insufficient_quota", "billing_hard_limit_reached"}:
            error = "OpenAI API credit or spend limit reached. Check billing and project limits."
        elif code in {"content_policy_violation", "moderation_blocked", "safety_violations"}:
            error = "OpenAI declined this prompt. Revise the description and try again."
        else:
            error = {
                400: "OpenAI declined the request. Review the prompt, model and size.",
                401: "OpenAI rejected the API key. Check or replace it.",
                403: "This OpenAI project cannot use the image model. Check its access and verification.",
                404: "This image model is unavailable to the OpenAI project. Choose another model.",
                429: "OpenAI is rate limiting requests. Wait a moment and check project limits.",
            }.get(exc.code, f"OpenAI could not complete image generation (HTTP {exc.code}).")
        raise ImageGenerationError(error) from None
    except (URLError, OSError, HTTPException) as exc:
        if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
            raise ImageGenerationError("OpenAI did not respond in time. Check your connection and try again.") from None
        raise ImageGenerationError("Could not reach OpenAI. Check your internet connection and try again.") from None
    try:
        if len(raw) > _MAX_RESPONSE:
            raise ValueError()
        image = base64.b64decode(json.loads(raw)["data"][0]["b64_json"], validate=True)
        with Image.open(io.BytesIO(image), formats=["PNG"]) as decoded:
            decoded.verify()
    except (OSError, ValueError, KeyError, IndexError, TypeError, Image.DecompressionBombError):
        raise ImageGenerationError("OpenAI did not return a valid PNG image.") from None
    return image


def save_generated_image(directory: Path, image: bytes) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    temporary = None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    try:
        with NamedTemporaryFile(dir=directory, prefix=".yuri-image-", delete=False) as file:
            temporary = Path(file.name)
            file.write(image)
            file.flush()
            os.fsync(file.fileno())
        for _ in range(5):
            path = directory / f"yuri-{stamp}-{uuid4().hex[:12]}.png"
            try:
                # Windows rename refuses to replace an existing name. Link has
                # the same no-overwrite behavior on POSIX.
                if os.name == "nt":
                    temporary.rename(path)
                else:
                    os.link(temporary, path)
            except FileExistsError:
                continue
            return path
        raise FileExistsError("Could not reserve a unique gallery filename.")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def list_generated_images(directory: Path) -> list[Path]:
    return sorted((path for path in directory.glob("yuri-*.png") if path.is_file()), reverse=True)
