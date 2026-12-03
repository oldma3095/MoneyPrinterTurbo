import json
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import pytest

import cli
from app.config import config
from app.models.schema import VideoAspect, VideoParams
from app.services import agy_cli, agy_image, material, task


def _write_test_image(path: Path, size=(128, 224), fmt="PNG"):
    img = Image.new("RGB", size, color=(30, 120, 200))
    img.save(path, format=fmt)


def test_agy_image_format_prompt_and_availability():
    assert agy_image.format_prompt("sunset mountain", {}) == "sunset mountain"
    assert (
        agy_image.format_prompt(
            "sunset mountain",
            {"agy_image_prompt_template": "cinematic photo of {term}, 8k"},
        )
        == "cinematic photo of sunset mountain, 8k"
    )
    assert (
        agy_image.format_prompt(
            "sunset mountain",
            {"agy_image_prompt_template": "cinematic style"},
        )
        == "cinematic style\nsunset mountain"
    )

    with patch.object(agy_cli, "is_cli_available", return_value=True) as avail:
        assert (
            agy_image.is_enabled(
                {"agy_image_cli_path": "", "agy_cli_path": "/custom/agy"}
            )
            is True
        )
        avail.assert_called_once_with("", fallback_path="/custom/agy")


def test_agy_image_generate_image_normalizes_and_never_passes_model_flag(tmp_path):
    save_dir = tmp_path / "out"

    def fake_run_headless(prompt, **kwargs):
        # Must never pass agy_image_model_name to agy --model
        assert kwargs["model"] == ""
        assert kwargs["allow_tools"] is True
        assert "nano-banana-pro" in prompt
        # Write a JPEG into cwd and report it in JSON to test safe copy + PNG normalization
        work_jpg = Path(kwargs["cwd"]) / "generated.jpg"
        _write_test_image(work_jpg, size=(160, 288), fmt="JPEG")
        return agy_cli.AgyCLIResult(
            text=json.dumps({"status": "ok", "file_path": str(work_jpg)}),
            status="SUCCESS",
        )

    with patch.object(agy_cli, "run_headless", side_effect=fake_run_headless):
        saved_path, width, height = agy_image.generate_image(
            "cozy coffee shop",
            video_aspect=VideoAspect.portrait,
            save_dir=str(save_dir),
            app_config={"agy_image_model_name": "nano-banana-pro"},
        )

    assert Path(saved_path).is_file()
    assert Path(saved_path).parent == save_dir.resolve()
    assert saved_path.endswith(".png")
    assert (width, height) == (160, 288)
    with Image.open(saved_path) as img:
        assert img.format == "PNG"


def test_agy_image_rejects_outside_path_and_invalid_image(tmp_path):
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_img = outside_dir / "secret.png"
    _write_test_image(outside_img)

    save_dir = tmp_path / "save"
    save_dir.mkdir()

    def fake_outside(prompt, **kwargs):
        return agy_cli.AgyCLIResult(
            text=json.dumps({"status": "ok", "file_path": str(outside_img)}),
            status="SUCCESS",
        )

    with patch.object(agy_cli, "run_headless", side_effect=fake_outside):
        with pytest.raises(agy_image.AgyImageError, match="outside allowed"):
            agy_image.generate_image(
                "forest",
                video_aspect=VideoAspect.landscape,
                save_dir=str(save_dir),
                app_config={},
            )

    def fake_corrupt(prompt, **kwargs):
        bad = Path(kwargs["cwd"]) / "bad.png"
        bad.write_bytes(b"not a real image")
        return agy_cli.AgyCLIResult(
            text=json.dumps({"status": "ok", "file_path": str(bad)}),
            status="SUCCESS",
        )

    with patch.object(agy_cli, "run_headless", side_effect=fake_corrupt):
        with pytest.raises(agy_image.AgyImageError, match="not a valid image"):
            agy_image.generate_image(
                "forest",
                video_aspect=VideoAspect.landscape,
                save_dir=str(save_dir),
                app_config={},
            )


def test_material_download_videos_agy_image_stops_on_demand_and_on_error(tmp_path):
    calls = []

    def fake_gen(search_term, *, video_aspect, save_dir, app_config=None):
        calls.append(search_term)
        img_path = Path(save_dir) / f"img-{len(calls)}.png"
        _write_test_image(img_path, size=(100, 100))
        return str(img_path), 100, 100

    rendered_clips = []

    def fake_render(image_path, clip_duration, image_motion=None):
        clip = str(Path(image_path).with_suffix(".mp4"))
        Path(clip).write_bytes(b"fake-mp4")
        rendered_clips.append(clip)
        return clip

    with (
        patch.dict(config.app, {"material_directory": str(tmp_path)}),
        patch.object(agy_image, "generate_image", side_effect=fake_gen),
        patch.object(material, "_render_openai_image_video", side_effect=fake_render),
        patch.object(material, "_persist_material_sources") as persist_mock,
    ):
        videos = material.download_videos(
            task_id="t-agy-img",
            search_terms=["scene 1", "scene 2", "scene 3", "scene 4"],
            source="agy_image",
            video_aspect=VideoAspect.portrait,
            audio_duration=10.0,
            max_clip_duration=5,
        )

    assert len(videos) == 2
    assert calls == ["scene 1", "scene 2"]
    persist_mock.assert_called_once()
    assert len(persist_mock.call_args.args[1]) == 2

    # Failure on second clip must stop loop immediately and persist first clip's record
    calls.clear()

    def fake_gen_fail_second(search_term, *, video_aspect, save_dir, app_config=None):
        calls.append(search_term)
        if len(calls) == 2:
            raise agy_image.AgyImageError("nano banana unavailable")
        img_path = Path(save_dir) / f"img-ok-{len(calls)}.png"
        _write_test_image(img_path, size=(100, 100))
        return str(img_path), 100, 100

    with (
        patch.dict(config.app, {"material_directory": str(tmp_path)}),
        patch.object(agy_image, "generate_image", side_effect=fake_gen_fail_second),
        patch.object(material, "_render_openai_image_video", side_effect=fake_render),
        patch.object(material, "_persist_material_sources") as persist_mock2,
    ):
        with pytest.raises(material.AgyImageMaterialError, match="nano banana unavailable"):
            material.download_videos(
                task_id="t-agy-img-2",
                search_terms=["scene 1", "scene 2", "scene 3"],
                source="agy_image",
                video_aspect=VideoAspect.portrait,
                audio_duration=15.0,
                max_clip_duration=5,
            )
    assert calls == ["scene 1", "scene 2"]
    persist_mock2.assert_called_once()
    assert len(persist_mock2.call_args.args[1]) == 1


def test_task_preflight_and_cli_support_agy_image():
    params = VideoParams(
        video_subject="test subject",
        video_source="agy_image",
        video_aspect=VideoAspect.portrait,
    )
    with (
        patch.object(agy_image, "is_enabled", return_value=False),
        patch.object(task, "_mark_task_failed", return_value={"failed": True}) as mark_failed,
    ):
        result = task.start("task-agy-preflight", params, stop_at="materials")
    assert result == {"failed": True}
    assert mark_failed.call_args.args[1] == "preflight"
    assert "agy" in mark_failed.call_args.args[2].lower()

    with patch.dict(config.app, {}):
        args = cli.parse_args(
            ["--video-subject", "test", "--video-source", "agy_image"]
        )
        cli_params = cli.build_video_params(args)
    assert args.video_source == "agy_image"
    assert cli_params.video_source == "agy_image"
