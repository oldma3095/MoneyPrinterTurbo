"""Shared headless runner for the local Antigravity (`agy`) CLI.

Used by:
- ``app.services.llm`` (``llm_provider = "agy"``)
- ``app.services.agy_image`` (``video_source = "agy_image"``, Nano Banana)
- ``app.services.google_flow`` (``video_source = "google_flow"``, Chrome DevTools MCP)

Keeping binary discovery, timeout coercion, CLI flags, UTF-8 decoding, JSON
envelope parsing, and error sanitization in one module guarantees consistent
behavior and straightforward unit testing across all three features.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
import re
import shutil
import subprocess
from typing import Any

from loguru import logger

DEFAULT_CLI_COMMAND = "agy"
DEFAULT_TIMEOUT = 300.0

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_URL_USERINFO_RE = re.compile(
    r"((?:https?|wss?)://)([^/\s?#@]+@)", re.IGNORECASE
)
_SENSITIVE_QUERY_RE = re.compile(
    r"([?&](?:api[_-]?key|access[_-]?token|token|key|secret|password)=)([^&#\s]+)",
    re.IGNORECASE,
)
_FENCED_BLOCK_RE = re.compile(
    r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE
)
_AUTH_HINT_MARKERS = (
    "login",
    "logged in",
    "sign in",
    "authenticate",
    "authentication",
    "unauthenticated",
    "unauthorized",
    "oauth",
)


class AgyCLIError(RuntimeError):
    """Base error raised when invoking the local `agy` CLI fails."""


class AgyCLINotFoundError(AgyCLIError):
    """Raised when the configured or default `agy` binary cannot be found."""


class AgyCLITimeoutError(AgyCLIError):
    """Raised when the `agy` CLI subprocess exceeds its timeout budget."""


@dataclass(frozen=True, slots=True)
class AgyCLIResult:
    """Structured output returned by `run_headless()`."""

    text: str
    conversation_id: str = ""
    status: str = ""
    raw_payload: dict[str, Any] | None = None
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0


def sanitize_text(value: object) -> str:
    """Strip ANSI escapes and redact credentials embedded in URLs."""
    text = str(value or "")
    text = _ANSI_ESCAPE_RE.sub("", text)
    text = _URL_USERINFO_RE.sub(r"\1***:***@", text)
    text = _SENSITIVE_QUERY_RE.sub(r"\1***", text)
    return text.strip()


def _resolve_candidate(
    configured_path: str | None = None,
    *,
    fallback_path: str | None = None,
) -> tuple[str, str]:
    """Return (resolved_path_or_empty, display_candidate)."""
    raw = str(configured_path or "").strip()
    if not raw:
        raw = str(fallback_path or "").strip()
    candidate = raw or DEFAULT_CLI_COMMAND
    resolved = shutil.which(candidate)
    if not resolved and os.path.isfile(candidate):
        resolved = candidate
    return resolved or "", candidate


def resolve_cli_path(
    configured_path: str | None = None,
    *,
    fallback_path: str | None = None,
    config_key: str = "agy_cli_path",
) -> str:
    """Resolve the local `agy` executable path or raise `AgyCLINotFoundError`."""
    resolved, candidate = _resolve_candidate(
        configured_path, fallback_path=fallback_path
    )
    if not resolved:
        raise AgyCLINotFoundError(
            f"agy CLI not found ('{candidate}'); install Antigravity CLI in "
            f"this runtime or set {config_key} in config.toml."
        )
    return resolved


def is_cli_available(
    configured_path: str | None = None,
    *,
    fallback_path: str | None = None,
) -> bool:
    """Non-throwing local check used by WebUI readiness and preflight helpers."""
    resolved, _ = _resolve_candidate(configured_path, fallback_path=fallback_path)
    return bool(resolved)


def coerce_timeout(
    value: Any,
    config_key: str = "agy_timeout",
    default: float = DEFAULT_TIMEOUT,
) -> float:
    """Parse a positive finite timeout in seconds from TOML/UI config values."""
    if value is None:
        return float(default)

    if isinstance(value, bool):
        raise ValueError(f"{config_key} must be a number of seconds, got {value!r}")

    if isinstance(value, str):
        text = value.strip()
        if not text:
            return float(default)
        try:
            seconds = float(text)
        except ValueError:
            raise ValueError(
                f"{config_key} must be a number of seconds, got {value!r}"
            ) from None
    elif isinstance(value, (int, float)):
        seconds = float(value)
    else:
        raise ValueError(f"{config_key} must be a number of seconds, got {value!r}")

    if not math.isfinite(seconds):
        raise ValueError(f"{config_key} must be a finite number, got {value!r}")
    if seconds <= 0:
        raise ValueError(f"{config_key} must be greater than 0, got {value!r}")
    return seconds


def _parse_json_envelope(stdout: str) -> dict[str, Any] | None:
    """Parse `agy --output-format json` stdout into a JSON object if possible."""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # Fallback: scan lines from the end in case the CLI emitted a warning or
    # progress line before the final JSON envelope.
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not (stripped.startswith("{") and stripped.endswith("}")):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _extract_text_from_payload(payload: dict[str, Any]) -> str:
    """Extract the primary assistant text from an `agy` JSON response envelope."""
    for key in ("response", "result", "text", "output"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    structured = payload.get("structured_output")
    if isinstance(structured, str) and structured.strip():
        return structured
    if isinstance(structured, (dict, list)):
        return json.dumps(structured, ensure_ascii=False)
    return ""


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract the last valid JSON object from an agent's text reply.

    Used by tool-enabled workflows (`agy_image`, `google_flow`) where the agent
    is instructed to finish with a structured JSON status object.
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    try:
        direct = json.loads(cleaned)
        if isinstance(direct, dict):
            return direct
    except json.JSONDecodeError:
        pass

    fenced_blocks = _FENCED_BLOCK_RE.findall(cleaned)
    for block in reversed(fenced_blocks):
        candidate = block.strip()
        if not candidate:
            continue
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    decoder = json.JSONDecoder()
    candidates: list[dict[str, Any]] = []
    idx = 0
    while idx < len(cleaned):
        brace = cleaned.find("{", idx)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(cleaned, brace)
        except json.JSONDecodeError:
            idx = brace + 1
            continue
        if isinstance(obj, dict):
            candidates.append(obj)
        idx = max(end, brace + 1)

    return candidates[-1] if candidates else None


def run_headless(
    prompt: str,
    *,
    cli_path: str | None = None,
    fallback_cli_path: str | None = None,
    config_key: str = "agy_cli_path",
    model: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    cwd: str | None = None,
    allow_tools: bool = False,
    add_dirs: tuple[str, ...] = (),
    disable_slash_commands: bool = True,
    extra_args: tuple[str, ...] = (),
) -> AgyCLIResult:
    """Execute a single non-interactive turn via the local `agy` CLI.

    Verified against `agy` 1.2.13 on Linux:
    - `--print=<prompt>` attaches the prompt directly to the flag so multiline
      prompts and prompts starting with `-` are never misinterpreted as flags.
    - `--output-format json` emits `{"conversation_id", "status", "response",
      "error", ...}` on stdout.
    - `--dangerously-skip-permissions` enables non-interactive tool calls when
      `allow_tools=True`.
    """
    prompt_text = str(prompt or "")
    if not prompt_text.strip():
        raise AgyCLIError("agy CLI prompt must not be empty")

    timeout_seconds = coerce_timeout(timeout, config_key="agy_timeout")
    resolved_cli = resolve_cli_path(
        cli_path,
        fallback_path=fallback_cli_path,
        config_key=config_key,
    )

    command = [resolved_cli, "--output-format", "json"]
    if disable_slash_commands:
        command.append("--disable-slash-commands")
    model_name = str(model or "").strip()
    if model_name:
        command += ["--model", model_name]
    if allow_tools:
        command.append("--dangerously-skip-permissions")
    for directory in add_dirs:
        directory_str = str(directory or "").strip()
        if directory_str:
            command += ["--add-dir", directory_str]
    command += ["--print-timeout", f"{max(int(math.ceil(timeout_seconds)), 1)}s"]
    if extra_args:
        command.extend(str(arg) for arg in extra_args)
    command.append(f"--print={prompt_text}")

    logger.info(
        f"invoking agy cli, model: {model_name or 'cli default'}, "
        f"allow_tools: {allow_tools}, timeout: {timeout_seconds:.0f}s"
    )
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            cwd=cwd,
        )
    except subprocess.TimeoutExpired:
        raise AgyCLITimeoutError(
            f"agy CLI timed out after {timeout_seconds:.0f}s"
        ) from None
    except OSError as exc:
        raise AgyCLIError(
            f"failed to start agy CLI: {sanitize_text(exc)[:300]}"
        ) from exc

    stdout = (completed.stdout or "").strip()
    stderr = (completed.stderr or "").strip()
    payload = _parse_json_envelope(stdout)

    if payload is None:
        if completed.returncode != 0:
            detail = sanitize_text(stderr or stdout)
            if any(marker in detail.lower() for marker in _AUTH_HINT_MARKERS):
                detail = (
                    f"{detail} (ensure local agy CLI is installed and logged in)"
                )
            raise AgyCLIError(
                f"agy CLI exited with code {completed.returncode}: "
                f"{detail[:500]}"
            )
        if not stdout:
            raise AgyCLIError("agy CLI returned an empty response")
        return AgyCLIResult(
            text=stdout,
            status="SUCCESS",
            raw_payload=None,
            stdout=stdout,
            stderr=stderr,
            returncode=completed.returncode,
        )

    status = str(payload.get("status") or "").strip()
    error_detail = str(payload.get("error") or "").strip()
    extracted_text = _extract_text_from_payload(payload)
    is_error = (
        bool(payload.get("is_error"))
        or status.upper() in {"ERROR", "FAILED", "CANCELLED"}
        or bool(error_detail)
    )

    if is_error or completed.returncode != 0:
        reason = sanitize_text(
            error_detail
            or extracted_text
            or stderr
            or f"agy CLI exited with code {completed.returncode}"
        )
        if any(marker in reason.lower() for marker in _AUTH_HINT_MARKERS):
            reason = f"{reason} (ensure local agy CLI is installed and logged in)"
        raise AgyCLIError(reason[:500])

    if not extracted_text.strip():
        raise AgyCLIError("agy CLI returned an empty response")

    return AgyCLIResult(
        text=extracted_text,
        conversation_id=str(payload.get("conversation_id") or "").strip(),
        status=status or "SUCCESS",
        raw_payload=payload,
        stdout=stdout,
        stderr=stderr,
        returncode=completed.returncode,
    )
