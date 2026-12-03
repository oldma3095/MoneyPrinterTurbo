import json
import math
import subprocess
from unittest.mock import patch

import pytest

from app.services import agy_cli


def test_resolve_cli_path_and_availability(tmp_path):
    fake_bin = tmp_path / "agy-custom"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    with patch("app.services.agy_cli.shutil.which", return_value=None):
        assert agy_cli.resolve_cli_path(str(fake_bin)) == str(fake_bin)
        assert agy_cli.is_cli_available(str(fake_bin)) is True
        assert agy_cli.resolve_cli_path("", fallback_path=str(fake_bin)) == str(fake_bin)
        assert agy_cli.is_cli_available("", fallback_path=str(fake_bin)) is True
        assert agy_cli.is_cli_available("missing-agy-binary") is False
        with pytest.raises(agy_cli.AgyCLINotFoundError, match="missing-agy-binary"):
            agy_cli.resolve_cli_path("missing-agy-binary", config_key="agy_cli_path")


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, 300.0),
        ("", 300.0),
        ("  ", 300.0),
        (120, 120.0),
        (45.5, 45.5),
        ("90", 90.0),
    ],
)
def test_coerce_timeout_valid(raw, expected):
    assert agy_cli.coerce_timeout(raw, config_key="agy_timeout") == expected


@pytest.mark.parametrize(
    "bad",
    [True, False, 0, -5, "0", "-1", "abc", math.nan, math.inf, -math.inf, []],
)
def test_coerce_timeout_invalid(bad):
    with pytest.raises(ValueError, match="agy_timeout"):
        agy_cli.coerce_timeout(bad, config_key="agy_timeout")


def test_sanitize_text_strips_ansi_and_redacts_secrets():
    raw = "\x1b[31merror calling https://alice:secret@example.com/v1?api_key=sk-123&token=abc\x1b[0m"
    cleaned = agy_cli.sanitize_text(raw)
    assert "\x1b[" not in cleaned
    assert "alice:secret" not in cleaned
    assert "sk-123" not in cleaned
    assert "abc" not in cleaned
    assert "***:***@example.com/v1" in cleaned
    assert "api_key=***" in cleaned
    assert "token=***" in cleaned


def test_extract_json_object_handles_direct_fenced_and_inline():
    assert agy_cli.extract_json_object('{"status": "ok"}') == {"status": "ok"}
    fenced = 'Done!\n```json\n{"status": "ok", "file_path": "/tmp/a.png"}\n```'
    assert agy_cli.extract_json_object(fenced) == {
        "status": "ok",
        "file_path": "/tmp/a.png",
    }
    inline = 'Step 1 {"ignored": 1} then final {"status": "blocked", "reason": "login"}'
    assert agy_cli.extract_json_object(inline) == {
        "status": "blocked",
        "reason": "login",
    }
    assert agy_cli.extract_json_object("no json here") is None


def test_run_headless_builds_verified_flags_and_parses_json_envelope(tmp_path):
    completed = subprocess.CompletedProcess(
        args=["agy"],
        returncode=0,
        stdout=json.dumps(
            {
                "conversation_id": "conv-123",
                "status": "SUCCESS",
                "response": "OK\n",
                "duration_seconds": 1.2,
            }
        ),
        stderr="",
    )
    prompt = "- bullet 1\n- bullet 2\nReply OK"
    with (
        patch("app.services.agy_cli.resolve_cli_path", return_value="/usr/bin/agy"),
        patch("app.services.agy_cli.subprocess.run", return_value=completed) as run_mock,
    ):
        result = agy_cli.run_headless(
            prompt,
            model="gemini-4-neon-high",
            timeout=120,
            cwd=str(tmp_path),
            allow_tools=True,
            add_dirs=(str(tmp_path),),
        )

    assert result.text == "OK\n"
    assert result.conversation_id == "conv-123"
    assert result.status == "SUCCESS"

    called_cmd = run_mock.call_args.args[0]
    assert called_cmd[0] == "/usr/bin/agy"
    assert "--output-format" in called_cmd
    assert "json" in called_cmd
    assert "--disable-slash-commands" in called_cmd
    assert "--model" in called_cmd
    assert "gemini-4-neon-high" in called_cmd
    assert "--dangerously-skip-permissions" in called_cmd
    assert "--add-dir" in called_cmd
    assert str(tmp_path) in called_cmd
    assert "--print-timeout" in called_cmd
    assert "120s" in called_cmd
    assert called_cmd[-1] == f"--print={prompt}"
    assert run_mock.call_args.kwargs["encoding"] == "utf-8"
    assert run_mock.call_args.kwargs["timeout"] == 120.0
    assert run_mock.call_args.kwargs["cwd"] == str(tmp_path)


def test_run_headless_parses_json_after_diagnostic_line_and_falls_back_to_plain_text():
    noisy = subprocess.CompletedProcess(
        args=["agy"],
        returncode=0,
        stdout='Warning: starting daemon\n{"status":"SUCCESS","response":"hello"}\n',
        stderr="",
    )
    plain = subprocess.CompletedProcess(
        args=["agy"], returncode=0, stdout="plain response text", stderr=""
    )
    with (
        patch("app.services.agy_cli.resolve_cli_path", return_value="/usr/bin/agy"),
        patch("app.services.agy_cli.subprocess.run", side_effect=[noisy, plain]),
    ):
        assert agy_cli.run_headless("hi").text == "hello"
        assert agy_cli.run_headless("hi").text == "plain response text"


def test_run_headless_handles_error_envelope_timeout_and_auth_hint():
    err_proc = subprocess.CompletedProcess(
        args=["agy"],
        returncode=1,
        stdout=json.dumps(
            {
                "status": "ERROR",
                "response": "",
                "error": "Unauthenticated: please sign in at https://u:p@example.com?token=secret",
            }
        ),
        stderr="",
    )
    with (
        patch("app.services.agy_cli.resolve_cli_path", return_value="/usr/bin/agy"),
        patch("app.services.agy_cli.subprocess.run", return_value=err_proc),
    ):
        with pytest.raises(agy_cli.AgyCLIError) as exc_info:
            agy_cli.run_headless("hi")
    msg = str(exc_info.value)
    assert "u:p" not in msg
    assert "token=secret" not in msg
    assert "logged in" in msg

    with (
        patch("app.services.agy_cli.resolve_cli_path", return_value="/usr/bin/agy"),
        patch(
            "app.services.agy_cli.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["agy"], timeout=10),
        ),
    ):
        with pytest.raises(agy_cli.AgyCLITimeoutError, match="timed out after 10s"):
            agy_cli.run_headless("hi", timeout=10)
