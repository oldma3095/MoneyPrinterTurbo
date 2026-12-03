"""Google Flow (Web) AI video generation via local `agy` CLI + Chrome DevTools MCP.

Automates the official Google Flow web application (`https://labs.google/fx/tools/flow`)
through the locally installed `agy` CLI and its configured `chrome-devtools` MCP
server (`chrome-devtools-mcp`) using a persistent signed-in Chrome profile.

Key safety guarantees:
- Serializes Chrome profile and download-directory access across threads and
  worker processes using a cross-process `FileLock` (`storage/cache/google_flow.lock`).
- Never attempts to bypass Google login, 2FA, CAPTCHA, or access/region blocks:
  instructs `agy` to abort immediately with `{"status": "blocked", "reason": ...}`
  and raises `GoogleFlowBlockedError` so the user can refresh their browser session.
- Confines located video files strictly to expected output/work/download directories
  and probes every saved `.mp4` with MoviePy before returning it to the pipeline.
"""

from __future__ import annotations

import hashlib
import math
import os
from pathlib import Path
import shutil
import tempfile
import uuid
from typing import Any
from urllib.parse import urlsplit

from filelock import FileLock, Timeout as FileLockTimeout
from loguru import logger

from app.config import config
from app.models.schema import MaterialInfo, VideoAspect
from app.services import agy_cli, video
from app.utils import utils

DEFAULT_URL = "https://labs.google/fx/tools/flow"
DEFAULT_TIMEOUT = 600.0
SUPPORTED_ASPECTS = frozenset(
    {VideoAspect.landscape.value, VideoAspect.portrait.value}
)
MAX_VIDEO_BYTES = 512 * 1024 * 1024
_ALLOWED_VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".webm", ".mkv"})


class GoogleFlowError(RuntimeError):
    """Raised when Google Flow (Web) video generation fails."""


class GoogleFlowBlockedError(GoogleFlowError):
    """Raised when Google Flow requires manual login, 2FA, CAPTCHA, or access."""


def _settings(app_config=None) -> dict[str, Any]:
    if app_config is not None:
        return app_config
    return config.app


def _cli_paths(app_config=None) -> tuple[str, str]:
    settings = _settings(app_config)
    cli_path = str(settings.get("google_flow_cli_path", "") or "").strip()
    fallback_path = str(settings.get("agy_cli_path", "") or "").strip()
    return cli_path, fallback_path


def is_valid_url(url: str) -> bool:
    text = str(url or "").strip()
    if not text:
        return False
    try:
        parsed = urlsplit(text)
    except ValueError:
        return False
    return (
        parsed.scheme in {"http", "https"}
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
    )


def configured_url(app_config=None) -> str:
    settings = _settings(app_config)
    raw = str(settings.get("google_flow_url", "") or "").strip()
    return raw or DEFAULT_URL


def configured_model(app_config=None) -> str:
    """Optional web UI model preference (never passed to `agy --model`)."""
    settings = _settings(app_config)
    return str(settings.get("google_flow_model", "") or "").strip()


def configured_download_dir(app_config=None) -> str:
    settings = _settings(app_config)
    raw = str(settings.get("google_flow_download_dir", "") or "").strip()
    if not raw:
        return ""
    return str(Path(raw).expanduser())


def configured_timeout(app_config=None) -> float:
    settings = _settings(app_config)
    return agy_cli.coerce_timeout(
        settings.get("google_flow_timeout"),
        config_key="google_flow_timeout",
        default=DEFAULT_TIMEOUT,
    )


def format_prompt(search_term: str, app_config=None) -> str:
    """Apply optional `google_flow_prompt_template` (supporting `{term}`)."""
    term = str(search_term or "").strip()
    settings = _settings(app_config)
    template = str(settings.get("google_flow_prompt_template", "") or "").strip()
    if not template:
        return term
    if "{term}" in template:
        return template.replace("{term}", term).strip()
    if not term:
        return template
    return f"{template}\n{term}".strip()


def is_enabled(app_config=None) -> bool:
    """Return True when local `agy` CLI is available and `google_flow_url` is valid."""
    cli_path, fallback_path = _cli_paths(app_config)
    return agy_cli.is_cli_available(
        cli_path, fallback_path=fallback_path
    ) and is_valid_url(configured_url(app_config))


def check_aspect(video_aspect: VideoAspect | str) -> VideoAspect:
    """Validate that the requested aspect ratio is supported by Google Flow Web."""
    aspect = VideoAspect(video_aspect)
    if aspect.value not in SUPPORTED_ASPECTS:
        raise GoogleFlowError(
            "Google Flow (Web) currently supports 16:9 and 9:16 aspect ratios; "
            f"{aspect.value} is not supported."
        )
    return aspect


def _lock_file_path() -> Path:
    return Path(utils.storage_dir("cache", create=True)) / "google_flow.lock"


def _snapshot_video_files(directory: Path) -> dict[Path, tuple[int, int]]:
    snapshot: dict[Path, tuple[int, int]] = {}
    if not directory.is_dir():
        return snapshot
    try:
        entries = list(directory.iterdir())
    except OSError:
        return snapshot
    for entry in entries:
        try:
            if not entry.is_file():
                continue
            if entry.suffix.lower() not in _ALLOWED_VIDEO_EXTENSIONS:
                continue
            stat = entry.stat()
            snapshot[entry.resolve()] = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            continue
    return snapshot


def _find_new_video_in_dir(
    directory: Path, before: dict[Path, tuple[int, int]]
) -> Path | None:
    if not directory.is_dir():
        return None
    candidates: list[tuple[int, Path]] = []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return None
    for entry in entries:
        try:
            if not entry.is_file():
                continue
            if entry.suffix.lower() not in _ALLOWED_VIDEO_EXTENSIONS:
                continue
            resolved = entry.resolve()
            stat = resolved.stat()
            if stat.st_size <= 0:
                continue
            prev = before.get(resolved)
            if prev is None or prev != (stat.st_mtime_ns, stat.st_size):
                candidates.append((stat.st_mtime_ns, resolved))
        except OSError:
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _build_automation_prompt(
    *,
    flow_url: str,
    video_prompt: str,
    aspect: VideoAspect,
    model_preference: str,
    target_path: Path,
    download_dir: str,
) -> str:
    aspect_label = (
        "16:9 (Landscape / horizontal)"
        if aspect == VideoAspect.landscape
        else "9:16 (Portrait / vertical)"
    )
    model_line = (
        f"- Preferred web UI model: {model_preference}\n"
        if model_preference
        else "- Preferred web UI model: keep the page default video model\n"
    )
    download_hint = (
        f"- Chrome downloads folder: {download_dir}\n"
        if download_dir
        else ""
    )
    return (
        "You are a headless browser automation worker controlling Google Flow "
        "via the installed `chrome-devtools` MCP server (`list_pages`, `new_page`, "
        "`navigate_page`, `take_snapshot`, `click`, `fill`, `wait_for`, `evaluate_script`).\n\n"
        "STRICT RULES:\n"
        f"1. Open or reuse a browser page and navigate to: {flow_url}\n"
        "2. Immediately inspect the page snapshot. If Google Sign-In, 2FA, CAPTCHA, "
        "anti-bot verification, waitlist, quota block, or region/access restriction appears, "
        "STOP IMMEDIATELY. Do NOT attempt to solve or bypass any verification or login gate. "
        'Reply with ONLY this JSON: {"status": "blocked", "reason": "<clear explanation>"}\n'
        "3. Otherwise, start or open a Google Flow project, select Text-to-Video mode, "
        f"set the aspect ratio to {aspect_label}, and apply these settings:\n"
        f"{model_line}"
        f"{download_hint}"
        f"- Video prompt: {video_prompt}\n"
        "4. Submit the generation and wait until the resulting video finishes rendering.\n"
        "5. Download the generated MP4 video (via the page download button or authenticated "
        f"browser session) and move/save the final `.mp4` file to this exact path: {target_path}\n"
        "6. Verify the saved file exists and is non-empty, then reply with ONLY this JSON:\n"
        '   {"status": "ok", "file_path": "<absolute path to saved mp4>"}\n'
        "7. If generation or download fails for any other reason, reply with ONLY this JSON:\n"
        '   {"status": "error", "reason": "<short actionable error>"}\n'
    )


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
    return resolved.suffix.lower() in _ALLOWED_VIDEO_EXTENSIONS


def _locate_video_file(
    *,
    target_path: Path,
    reply_text: str,
    work_dir: Path,
    download_dir: Path | None,
    download_snapshot: dict[Path, tuple[int, int]],
    allowed_roots: tuple[Path, ...],
) -> Path:
    payload = agy_cli.extract_json_object(reply_text)
    if isinstance(payload, dict):
        status = str(payload.get("status") or "").strip().lower()
        if status == "blocked":
            reason = agy_cli.sanitize_text(
                payload.get("reason")
                or payload.get("error")
                or "Google Flow login or verification is required"
            )
            raise GoogleFlowBlockedError(
                f"Google Flow requires manual action: {reason[:400]}. "
                "Refresh your login in the persistent Chrome profile (see docs/google-flow-web.md)."
            )
        if status in {"error", "failed"}:
            reason = agy_cli.sanitize_text(
                payload.get("reason") or payload.get("error") or "video generation failed"
            )
            raise GoogleFlowError(f"Google Flow generation failed: {reason[:400]}")

    if target_path.is_file() and target_path.stat().st_size > 0:
        return target_path.resolve()

    if isinstance(payload, dict):
        for key in ("file_path", "video_path", "path", "output_path"):
            raw = payload.get(key)
            if not (isinstance(raw, str) and raw.strip()):
                continue
            candidate = Path(raw.strip())
            if not candidate.is_absolute():
                candidate = work_dir / candidate
            if not _is_within_allowed_roots(candidate, allowed_roots):
                raise GoogleFlowError(
                    "Google Flow reported a video path outside allowed output/download directories"
                )
            if candidate.stat().st_size > 0:
                return candidate.resolve()

    if download_dir is not None:
        new_download = _find_new_video_in_dir(download_dir, download_snapshot)
        if new_download is not None:
            return new_download

    work_videos = sorted(
        (
            path
            for path in work_dir.rglob("*")
            if path.is_file()
            and path.suffix.lower() in _ALLOWED_VIDEO_EXTENSIONS
            and path.stat().st_size > 0
        ),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    if work_videos:
        return work_videos[0].resolve()

    raise GoogleFlowError(
        "Google Flow automation finished without producing a downloaded video file"
    )


def _stage_video_file(source_path: Path, target_path: Path) -> Path:
    try:
        file_size = source_path.stat().st_size
    except OSError as exc:
        raise GoogleFlowError(f"cannot access downloaded video file: {exc}") from exc

    if file_size <= 0:
        raise GoogleFlowError("Google Flow downloaded an empty video file")
    if file_size > MAX_VIDEO_BYTES:
        raise GoogleFlowError("Google Flow downloaded video exceeds the 512 MB limit")

    resolved_source = source_path.resolve()
    resolved_target = target_path.resolve()
    if resolved_source == resolved_target:
        return resolved_target

    resolved_target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = resolved_target.with_name(
        f".{resolved_target.name}.{uuid.uuid4().hex[:8]}.tmp"
    )
    try:
        shutil.copy2(resolved_source, tmp_path)
        os.replace(tmp_path, resolved_target)
    except OSError as exc:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise GoogleFlowError(f"failed to save Google Flow video clip: {exc}") from exc
    return resolved_target


def _probe_video_clip(video_path: Path) -> tuple[float, int, int]:
    """Verify the saved video clip is readable and return `(duration, width, height)`."""
    clip = None
    try:
        clip = video._open_video_clip_quietly(str(video_path), audio=False)
        raw_duration = getattr(clip, "duration", None)
        duration = float(raw_duration) if raw_duration is not None else 0.0
        size = getattr(clip, "size", None) or (0, 0)
        width = int(size[0]) if len(size) >= 1 and size[0] else 0
        height = int(size[1]) if len(size) >= 2 and size[1] else 0
    except Exception as exc:
        raise GoogleFlowError(
            f"Google Flow output video could not be decoded ({type(exc).__name__}: {exc})"
        ) from exc
    finally:
        if clip is not None:
            try:
                clip.close()
            except Exception:
                pass

    if not math.isfinite(duration) or duration <= 0:
        raise GoogleFlowError(
            f"Google Flow output video has invalid duration: {duration!r}"
        )
    return duration, width, height


def generate_video(
    search_term: str,
    *,
    video_aspect: VideoAspect = VideoAspect.portrait,
    output_dir: str = "",
    app_config=None,
) -> MaterialInfo:
    """Generate one video clip on Google Flow Web via local `agy` + `chrome-devtools` MCP."""
    aspect = check_aspect(video_aspect)
    flow_url = configured_url(app_config)
    if not is_valid_url(flow_url):
        raise GoogleFlowError(
            f"google_flow_url must be a valid http(s) URL without credentials, got {flow_url!r}"
        )

    prompt_text = format_prompt(search_term, app_config=app_config)
    if not prompt_text:
        raise GoogleFlowError("google_flow prompt must not be empty")

    try:
        timeout_seconds = configured_timeout(app_config)
    except ValueError as exc:
        raise GoogleFlowError(str(exc)) from None

    cli_path, fallback_path = _cli_paths(app_config)
    model_preference = configured_model(app_config)
    download_dir_str = configured_download_dir(app_config)
    download_dir_path = Path(download_dir_str).resolve() if download_dir_str else None

    if not output_dir:
        output_dir = utils.storage_dir("cache_videos", create=True)
    output_dir_path = Path(output_dir).resolve()
    output_dir_path.mkdir(parents=True, exist_ok=True)

    term_hash = hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()[:10]
    target_path = output_dir_path / f"google-flow-{term_hash}-{uuid.uuid4().hex[:8]}.mp4"

    lock = FileLock(str(_lock_file_path()), timeout=timeout_seconds)
    logger.info(
        f"generating video via Google Flow Web: aspect={aspect.value}, "
        f"model={model_preference or 'default'}, term={search_term!r}"
    )

    try:
        with lock:
            download_snapshot = (
                _snapshot_video_files(download_dir_path)
                if download_dir_path is not None
                else {}
            )
            with tempfile.TemporaryDirectory(prefix="mpt_google_flow_") as work_dir:
                work_dir_path = Path(work_dir).resolve()
                add_dirs = [str(output_dir_path)]
                if download_dir_path is not None and download_dir_path.is_dir():
                    add_dirs.append(str(download_dir_path))

                automation_prompt = _build_automation_prompt(
                    flow_url=flow_url,
                    video_prompt=prompt_text,
                    aspect=aspect,
                    model_preference=model_preference,
                    target_path=target_path,
                    download_dir=str(download_dir_path) if download_dir_path else "",
                )
                try:
                    # Never pass `google_flow_model` or `agy_model_name` to
                    # `agy --model`; let `agy` use its default agent model.
                    result = agy_cli.run_headless(
                        automation_prompt,
                        cli_path=cli_path,
                        fallback_cli_path=fallback_path,
                        config_key="google_flow_cli_path",
                        model="",
                        timeout=timeout_seconds,
                        cwd=str(work_dir_path),
                        allow_tools=True,
                        add_dirs=tuple(add_dirs),
                    )
                except agy_cli.AgyCLIError as exc:
                    raise GoogleFlowError(str(exc)) from exc

                allowed_roots = [output_dir_path, work_dir_path]
                if download_dir_path is not None:
                    allowed_roots.append(download_dir_path)

                located = _locate_video_file(
                    target_path=target_path,
                    reply_text=result.text,
                    work_dir=work_dir_path,
                    download_dir=download_dir_path,
                    download_snapshot=download_snapshot,
                    allowed_roots=tuple(allowed_roots),
                )
                saved_path = _stage_video_file(located, target_path)
    except FileLockTimeout:
        raise GoogleFlowError(
            "timed out waiting for another Google Flow browser generation to finish"
        ) from None

    actual_duration, width, height = _probe_video_clip(saved_path)

    item = MaterialInfo()
    item.provider = "google_flow"
    item.url = str(saved_path)
    item.duration = actual_duration
    item.source_info = {
        "provider": "google_flow",
        "search_term": search_term,
        "model": model_preference or "default",
        "rendition": {
            "width": width,
            "height": height,
            "duration": actual_duration,
        },
    }
    return item
