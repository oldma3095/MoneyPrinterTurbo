"""Local AGY (Antigravity CLI) Nano Banana image generation service.

Invokes the locally installed and authenticated `agy` CLI via `app.services.agy_cli`
so the agent uses its built-in Nano Banana image generation capability to create
one image per script segment, then validates and normalizes the image to PNG for
the existing image-to-video clip pipeline in `app.services.material`.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import tempfile
import uuid
import warnings
from typing import Any

from loguru import logger
from PIL import Image, UnidentifiedImageError

from app.config import config
from app.models.schema import VideoAspect
from app.services import agy_cli
from app.utils import utils

DEFAULT_TIMEOUT = agy_cli.DEFAULT_TIMEOUT
MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_IMAGE_PIXELS = 50_000_000
_ALLOWED_IMAGE_EXTENSIONS = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
)


class AgyImageError(RuntimeError):
    """Raised when local AGY Nano Banana image generation cannot complete."""


def _settings(app_config=None) -> dict[str, Any]:
    if app_config is not None:
        return app_config
    return config.app


def _cli_paths(app_config=None) -> tuple[str, str]:
    settings = _settings(app_config)
    cli_path = str(settings.get("agy_image_cli_path", "") or "").strip()
    fallback_path = str(settings.get("agy_cli_path", "") or "").strip()
    return cli_path, fallback_path


def is_enabled(app_config=None) -> bool:
    """Return True when the configured or default `agy` CLI is available locally."""
    cli_path, fallback_path = _cli_paths(app_config)
    return agy_cli.is_cli_available(cli_path, fallback_path=fallback_path)


def configured_model_hint(app_config=None) -> str:
    """Optional Nano Banana model hint passed in the prompt, never to `--model`."""
    settings = _settings(app_config)
    return str(settings.get("agy_image_model_name", "") or "").strip()


def configured_timeout(app_config=None) -> float:
    settings = _settings(app_config)
    return agy_cli.coerce_timeout(
        settings.get("agy_image_timeout"),
        config_key="agy_image_timeout",
        default=DEFAULT_TIMEOUT,
    )


def format_prompt(search_term: str, app_config=None) -> str:
    """Apply optional `agy_image_prompt_template` (supporting `{term}`)."""
    term = str(search_term or "").strip()
    settings = _settings(app_config)
    template = str(settings.get("agy_image_prompt_template", "") or "").strip()
    if not template:
        return term
    if "{term}" in template:
        return template.replace("{term}", term).strip()
    if not term:
        return template
    return f"{template}\n{term}".strip()


def _aspect_description(aspect: VideoAspect) -> tuple[str, str]:
    if aspect == VideoAspect.landscape:
        return "16:9", "horizontal 16:9 widescreen"
    if aspect == VideoAspect.square:
        return "1:1", "square 1:1"
    return "9:16", "vertical 9:16 portrait"


def _build_agent_prompt(
    image_prompt: str,
    *,
    aspect: VideoAspect,
    target_path: Path,
    model_hint: str,
) -> str:
    ratio, orientation = _aspect_description(aspect)
    model_line = (
        f"- Preferred Nano Banana image model: {model_hint}\n"
        if model_hint
        else "- Preferred Nano Banana image model: default\n"
    )
    return (
        "You are an automated media generation worker.\n"
        "Generate exactly ONE clean, high-resolution, photorealistic or cohesive "
        "illustration image using your built-in Nano Banana image generation tool "
        "(`image-generator` / `generate_image`).\n"
        "Requirements:\n"
        f"- Image subject / visual prompt: {image_prompt}\n"
        f"- Aspect ratio: {ratio} ({orientation})\n"
        f"{model_line}"
        "- Do not include watermarks, logos, borders, or overlaid text unless explicitly requested.\n"
        f"- Save or copy the generated image file to this exact path: {target_path}\n"
        "- After verifying the file exists and is non-empty, reply with ONLY a JSON object:\n"
        '  {"status": "ok", "file_path": "<absolute path to saved image>"}\n'
        "- If generation fails, reply with ONLY a JSON object:\n"
        '  {"status": "error", "reason": "<short reason>"}\n'
    )


def _allowed_image_roots(save_dir: Path, work_dir: Path) -> tuple[Path, ...]:
    home = Path.home().resolve()
    roots = [
        save_dir.resolve(),
        work_dir.resolve(),
        home / ".gemini" / "antigravity" / "brain",
        home / ".gemini" / "antigravity-cli" / "brain",
        home / ".gemini" / "antigravity" / "scratch",
        home / ".gemini" / "antigravity-cli" / "scratch",
    ]
    unique: list[Path] = []
    for root in roots:
        if root not in unique:
            unique.append(root)
    return tuple(unique)


def _is_within_allowed_roots(
    candidate: Path, allowed_roots: tuple[Path, ...]
) -> bool:
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return False
    if not resolved.is_file():
        return False
    if not any(resolved.is_relative_to(root) for root in allowed_roots):
        return False
    return resolved.suffix.lower() in _ALLOWED_IMAGE_EXTENSIONS


def _extract_reported_paths(payload: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ("file_path", "image_path", "path", "output_path"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            paths.append(value.strip())
    for key in ("file_paths", "files", "paths", "images"):
        value = payload.get(key)
        if isinstance(value, list):
            for entry in value:
                if isinstance(entry, str) and entry.strip():
                    paths.append(entry.strip())
    return paths


def _locate_generated_image(
    *,
    target_path: Path,
    reply_text: str,
    work_dir: Path,
    allowed_roots: tuple[Path, ...],
) -> Path:
    payload = agy_cli.extract_json_object(reply_text)
    if isinstance(payload, dict):
        status = str(payload.get("status") or "").strip().lower()
        if status in {"error", "failed", "blocked"}:
            reason = agy_cli.sanitize_text(
                payload.get("reason") or payload.get("error") or "image generation failed"
            )
            raise AgyImageError(f"agy_image generation failed: {reason[:400]}")

    if target_path.is_file() and target_path.stat().st_size > 0:
        return target_path

    if isinstance(payload, dict):
        reported_paths = _extract_reported_paths(payload)
        for raw_path in reported_paths:
            candidate = Path(raw_path)
            if not candidate.is_absolute():
                candidate = work_dir / candidate
            if _is_within_allowed_roots(candidate, allowed_roots):
                if candidate.stat().st_size > 0:
                    return candidate.resolve()
            else:
                raise AgyImageError(
                    "agy_image reported a file path outside allowed output directories"
                )

    work_images = sorted(
        (
            path
            for path in work_dir.rglob("*")
            if path.is_file()
            and path.suffix.lower() in _ALLOWED_IMAGE_EXTENSIONS
            and path.stat().st_size > 0
        ),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    if work_images:
        return work_images[0].resolve()

    raise AgyImageError(
        "agy CLI completed without producing a valid generated image file"
    )


def _normalize_and_save_png(source_path: Path, target_path: Path) -> tuple[str, int, int]:
    try:
        file_size = source_path.stat().st_size
    except OSError as exc:
        raise AgyImageError(f"cannot access generated image file: {exc}") from exc

    if file_size <= 0:
        raise AgyImageError("generated image file is empty")
    if file_size > MAX_IMAGE_BYTES:
        raise AgyImageError("generated image exceeds the 25 MB limit")

    image = None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(source_path)
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise ValueError("generated image exceeds the 50 million pixel limit")
            image.load()
    except (
        Image.DecompressionBombWarning,
        Image.DecompressionBombError,
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        if image is not None:
            image.close()
        raise AgyImageError(
            f"generated image is not a valid image ({type(exc).__name__}: {exc})"
        ) from exc

    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with image:
            if image.mode not in ("RGB", "RGBA", "L", "LA", "P"):
                image = image.convert("RGB")
            image.save(tmp_path, format="PNG")
            width, height = image.size
        os.replace(tmp_path, target_path)
    except OSError as exc:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise AgyImageError(f"failed to save normalized PNG image: {exc}") from exc

    return str(target_path), width, height


def generate_image(
    search_term: str,
    *,
    video_aspect: VideoAspect = VideoAspect.portrait,
    save_dir: str = "",
    app_config=None,
) -> tuple[str, int, int]:
    """Generate one Nano Banana image via local `agy` CLI and return `(path, width, height)`."""
    aspect = VideoAspect(video_aspect)
    prompt_text = format_prompt(search_term, app_config=app_config)
    if not prompt_text:
        raise AgyImageError("agy_image prompt must not be empty")

    if not save_dir:
        save_dir = utils.storage_dir("cache_images", create=True)
    save_dir_path = Path(save_dir).resolve()
    save_dir_path.mkdir(parents=True, exist_ok=True)

    term_hash = hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()[:10]
    target_path = save_dir_path / f"agy-img-{term_hash}-{uuid.uuid4().hex[:8]}.png"

    cli_path, fallback_path = _cli_paths(app_config)
    model_hint = configured_model_hint(app_config)
    try:
        timeout_seconds = configured_timeout(app_config)
    except ValueError as exc:
        raise AgyImageError(str(exc)) from None

    agent_prompt = _build_agent_prompt(
        prompt_text,
        aspect=aspect,
        target_path=target_path,
        model_hint=model_hint,
    )

    logger.info(
        f"generating image via local agy (Nano Banana): "
        f"aspect={aspect.value}, model_hint={model_hint or 'default'}, "
        f"term={search_term!r}"
    )

    with tempfile.TemporaryDirectory(prefix="mpt_agy_image_") as work_dir:
        work_dir_path = Path(work_dir).resolve()
        try:
            # Never pass `agy_image_model_name` to `agy --model`: `--model`
            # chooses the driving agent LLM, while Nano Banana is invoked as a tool.
            result = agy_cli.run_headless(
                agent_prompt,
                cli_path=cli_path,
                fallback_cli_path=fallback_path,
                config_key="agy_image_cli_path",
                model="",
                timeout=timeout_seconds,
                cwd=str(work_dir_path),
                allow_tools=True,
                add_dirs=(str(save_dir_path),),
            )
        except agy_cli.AgyCLIError as exc:
            raise AgyImageError(str(exc)) from exc

        allowed_roots = _allowed_image_roots(save_dir_path, work_dir_path)
        located = _locate_generated_image(
            target_path=target_path,
            reply_text=result.text,
            work_dir=work_dir_path,
            allowed_roots=allowed_roots,
        )
        return _normalize_and_save_png(located, target_path)
