from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from openai.types.chat import ChatCompletion
from streamlit.testing.v1 import AppTest

from app.config import config
from app.models.llm_provider import get_llm_provider
from app.services import agy_cli, llm
from webui.settings_providers import configured_llm_providers

ROOT_DIR = Path(__file__).parent.parent.parent
WEBUI_MAIN = ROOT_DIR / "webui" / "Main.py"


def _fake_chat_completion(content: str):
    completion = MagicMock(spec=ChatCompletion)
    completion.choices = [
        SimpleNamespace(
            finish_reason="stop",
            message=SimpleNamespace(content=content),
        )
    ]
    return completion


def _widget_by_key(elements, key):
    return next(
        item
        for item in elements
        if str(getattr(item, "key", "")) == key
        or str(getattr(item, "key", "")).startswith(f"{key}_")
    )


def test_registry_specs_for_opencode_go_custom_openai_and_agy():
    opencode = get_llm_provider("opencode_go")
    assert opencode is not None
    assert opencode.adapter == "openai_compatible"
    assert opencode.default_base_url == "https://opencode.ai/zen/go/v1"
    assert opencode.default_model == "deepseek-v4-pro"
    assert opencode.requires_api_key is True

    custom = get_llm_provider("custom_openai")
    assert custom is not None
    assert custom.adapter == "openai_compatible"
    assert custom.default_base_url == ""
    assert custom.default_model == ""
    assert custom.requires_api_key is True
    assert custom.requires_base_url is True
    assert custom.requires_model_name is True

    agy = get_llm_provider("agy")
    assert agy is not None
    assert agy.adapter == "agy"
    assert agy.requires_api_key is False
    assert agy.show_api_key is False
    assert agy.requires_base_url is False
    assert agy.show_base_url is False
    assert agy.requires_model_name is False
    assert [f.config_suffix for f in agy.extra_fields] == ["cli_path", "timeout"]


def test_opencode_go_and_custom_openai_generate_response():
    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = _fake_chat_completion("hello")

    with patch.object(llm, "OpenAI", return_value=mock_client) as openai_cls:
        out = llm._generate_response(
            "Write a script",
            app_config={
                "llm_provider": "opencode_go",
                "opencode_go_api_key": "oc-key",
                "opencode_go_base_url": "",
                "opencode_go_model_name": "",
            },
        )
    assert out == "hello"
    openai_cls.assert_called_once_with(
        api_key="oc-key",
        base_url="https://opencode.ai/zen/go/v1",
    )
    assert (
        mock_client.chat.completions.create.call_args.kwargs["model"]
        == "deepseek-v4-pro"
    )

    # custom_openai must reject missing base_url / model_name cleanly
    err_missing_base = llm._generate_response(
        "hi",
        app_config={
            "llm_provider": "custom_openai",
            "custom_openai_api_key": "ck-1",
            "custom_openai_base_url": "",
            "custom_openai_model_name": "my-model",
        },
    )
    assert "base_url is not set" in err_missing_base

    mock_client.reset_mock()
    with patch.object(llm, "OpenAI", return_value=mock_client) as openai_cls:
        out2 = llm._generate_response(
            "Write a script",
            app_config={
                "llm_provider": "custom_openai",
                "custom_openai_api_key": "ck-1",
                "custom_openai_base_url": "https://gateway.example.com/v1",
                "custom_openai_model_name": "my-custom-model",
            },
        )
    assert out2 == "hello"
    openai_cls.assert_called_once_with(
        api_key="ck-1",
        base_url="https://gateway.example.com/v1",
    )
    assert (
        mock_client.chat.completions.create.call_args.kwargs["model"]
        == "my-custom-model"
    )


def test_agy_llm_adapter_and_connection_test_clamp_timeout():
    fake_result = agy_cli.AgyCLIResult(text="OK", status="SUCCESS")
    with (
        patch.dict(
            config.app,
            {
                "llm_provider": "agy",
                "agy_model_name": "gemini-4-neon-high",
                "agy_cli_path": "/custom/agy",
                "agy_timeout": "300",
            },
        ),
        patch.object(agy_cli, "run_headless", return_value=fake_result) as run_mock,
    ):
        ok, err, elapsed = llm.test_connection()
    assert ok is True
    assert err == ""
    assert elapsed >= 0
    kwargs = run_mock.call_args.kwargs
    assert kwargs["allow_tools"] is False
    assert kwargs["cli_path"] == "/custom/agy"
    assert kwargs["model"] == "gemini-4-neon-high"
    assert kwargs["timeout"] == llm.LLM_CONNECTION_TEST_TIMEOUT_SECONDS
    assert kwargs["cwd"] is not None

    with (
        patch.dict(
            config.app,
            {
                "llm_provider": "agy",
                "agy_model_name": "",
                "agy_cli_path": "",
                "agy_timeout": "",
            },
        ),
        patch.object(
            agy_cli, "run_headless", side_effect=agy_cli.AgyCLIError("auth failed")
        ),
    ):
        ok2, err2, _ = llm.test_connection()
    assert ok2 is False
    assert "auth failed" in err2


def test_configured_llm_providers_includes_new_providers():
    with (
        patch("webui.settings_providers.shutil.which", return_value=None),
        patch.object(agy_cli, "is_cli_available", return_value=True),
    ):
        configured = configured_llm_providers(
            {
                "opencode_go_api_key": "oc-key",
                "custom_openai_api_key": "ck-key",
                "custom_openai_base_url": "https://custom.example/v1",
                "custom_openai_model_name": "gpt-custom",
            },
            oauth_status={},
        )
    assert "opencode_go" in configured
    assert "custom_openai" in configured
    assert "agy" in configured

    with (
        patch("webui.settings_providers.shutil.which", return_value=None),
        patch.object(agy_cli, "is_cli_available", return_value=False),
    ):
        configured_without_agy = configured_llm_providers(
            {"custom_openai_api_key": "ck-key"},
            oauth_status={},
        )
    assert "agy" not in configured_without_agy
    assert "custom_openai" not in configured_without_agy


def test_webui_renders_agy_and_opencode_go_llm_settings():
    app_config = dict(
        config.app,
        llm_provider="agy",
        agy_model_name="",
        agy_cli_path="",
        agy_timeout="",
    )
    with (
        patch.object(config, "app", app_config),
        patch.object(config, "ui", dict(config.ui, language="zh")),
        patch.object(config, "try_save_config", return_value=True),
        patch.object(llm, "test_connection", return_value=(True, "", 0.1)) as conn,
    ):
        app = AppTest.from_file(str(WEBUI_MAIN), default_timeout=60)
        app.session_state["ui_language"] = "zh"
        app.session_state["settings_dialog_open"] = True
        app.session_state["settings_dialog_target_tab"] = "llm"
        app.run()
        assert not app.exception
        assert _widget_by_key(app.selectbox, "llm_provider_select").value == "agy"
        assert _widget_by_key(app.text_input, "agy_timeout_input").value == "300"
        _widget_by_key(app.text_input, "agy_cli_path_input").set_value("/opt/agy").run()
        assert app_config["agy_cli_path"] == "/opt/agy"
        _widget_by_key(app.button, "test_llm_connection_button").click().run()
        conn.assert_called_once()
        assert not app.exception
