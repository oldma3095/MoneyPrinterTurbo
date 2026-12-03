import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from filelock import Timeout as FileLockTimeout
import pytest

import cli
from app.config import config
from app.models.schema import MaterialInfo, VideoAspect, VideoParams
from app.services import agy_cli, google_flow, material, task, video


def test_google_flow_url_enabled_and_aspect_validation():
    assert google_flow.is_valid_url("https://labs.google/fx/tools/flow") is True
    assert google_flow.is_valid_url("https://user:pass@labs.google/fx/tools/flow") is False
    assert google_flow.is_valid_url("file:///tmp/flow") is False
    assert google_flow.is_valid_url("") is False

    assert google_flow.check_aspect(VideoAspect.landscape) == VideoAspect.landscape
    assert google_flow.check_aspect(VideoAspect.portrait) == VideoAspect.portrait
    with pytest.raises(google_flow.GoogleFlowError, match="16:9 and 9:16"):
        google_flow.check_aspect(VideoAspect.square)

    with patch.object(agy_cli, "is_cli_available", return_value=True):
        assert google_flow.is_enabled({"google_flow_url": google_flow.DEFAULT_URL}) is True
        assert google_flow.is_enabled({"google_flow_url": "ftp://invalid"}) is False


def test_google_flow_generate_video_blocked_aborts_cleanly(tmp_path):
    def fake_blocked(prompt, **kwargs):
        assert kwargs["model"] == ""
        assert kwargs["allow_tools"] is True
        return agy_cli.AgyCLIResult(
            text=json.dumps({"status": "blocked", "reason": "Google Sign-In required"}),
            status="SUCCESS",
        )

    with (
        patch.object(google_flow, "_lock_file_path", return_value=tmp_path / "gf.lock"),
        patch.object(agy_cli, "run_headless", side_effect=fake_blocked),
    ):
        with pytest.raises(google_flow.GoogleFlowBlockedError, match="Google Sign-In required"):
            google_flow.generate_video(
                "ocean waves",
                video_aspect=VideoAspect.portrait,
                output_dir=str(tmp_path / "out"),
                app_config={"google_flow_model": "Veo 3.1 Fast"},
            )


def test_google_flow_generate_video_stages_from_download_dir_and_probes(tmp_path):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    old_file = downloads / "existing.mp4"
    old_file.write_bytes(b"old-video")

    out_dir = tmp_path / "out"

    def fake_generate(prompt, **kwargs):
        assert kwargs["model"] == ""
        assert "Veo 3.1 Fast" in prompt
        new_clip = downloads / "flow_output.mp4"
        new_clip.write_bytes(b"new-mp4-bytes")
        return agy_cli.AgyCLIResult(
            text=json.dumps({"status": "ok", "file_path": str(new_clip)}),
            status="SUCCESS",
        )

    fake_clip = MagicMock()
    fake_clip.duration = 8.0
    fake_clip.size = (720, 1280)

    with (
        patch.object(google_flow, "_lock_file_path", return_value=tmp_path / "gf.lock"),
        patch.object(agy_cli, "run_headless", side_effect=fake_generate),
        patch.object(video, "_open_video_clip_quietly", return_value=fake_clip),
    ):
        item = google_flow.generate_video(
            "neon cyberpunk street",
            video_aspect=VideoAspect.portrait,
            output_dir=str(out_dir),
            app_config={
                "google_flow_model": "Veo 3.1 Fast",
                "google_flow_download_dir": str(downloads),
            },
        )

    assert item.provider == "google_flow"
    assert Path(item.url).is_file()
    assert Path(item.url).parent == out_dir.resolve()
    assert item.duration == 8.0
    assert item.source_info["rendition"] == {"width": 720, "height": 1280, "duration": 8.0}
    fake_clip.close.assert_called_once()


def test_google_flow_rejects_outside_reported_path_and_lock_timeout(tmp_path):
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"secret-bytes")

    def fake_outside(prompt, **kwargs):
        return agy_cli.AgyCLIResult(
            text=json.dumps({"status": "ok", "file_path": str(outside)}),
            status="SUCCESS",
        )

    with (
        patch.object(google_flow, "_lock_file_path", return_value=tmp_path / "gf.lock"),
        patch.object(agy_cli, "run_headless", side_effect=fake_outside),
    ):
        with pytest.raises(google_flow.GoogleFlowError, match="outside allowed"):
            google_flow.generate_video(
                "forest",
                video_aspect=VideoAspect.landscape,
                output_dir=str(tmp_path / "out"),
                app_config={},
            )

    fake_lock = MagicMock()
    fake_lock.__enter__.side_effect = FileLockTimeout(str(tmp_path / "gf.lock"))
    with (
        patch.object(google_flow, "_lock_file_path", return_value=tmp_path / "gf.lock"),
        patch.object(google_flow, "FileLock", return_value=fake_lock),
    ):
        with pytest.raises(google_flow.GoogleFlowError, match="waiting for another"):
            google_flow.generate_video(
                "forest",
                video_aspect=VideoAspect.landscape,
                output_dir=str(tmp_path / "out"),
                app_config={},
            )


def test_material_download_videos_google_flow_on_demand_and_blocked_stop(tmp_path):
    calls = []

    def fake_gen(search_term, *, video_aspect, output_dir, app_config=None):
        calls.append(search_term)
        clip_path = Path(output_dir) / f"gf-{len(calls)}.mp4"
        clip_path.write_bytes(b"mp4")
        return MaterialInfo(
            provider="google_flow",
            url=str(clip_path),
            duration=8.0,
            source_info={"provider": "google_flow", "search_term": search_term},
        )

    with (
        patch.dict(config.app, {"material_directory": str(tmp_path)}),
        patch.object(google_flow, "generate_video", side_effect=fake_gen),
        patch.object(material, "_persist_material_sources") as persist_mock,
    ):
        paths = material.download_videos(
            task_id="t-gf-1",
            search_terms=["term 1", "term 2", "term 3"],
            source="google_flow",
            video_aspect=VideoAspect.portrait,
            audio_duration=10.0,
            max_clip_duration=5,
        )

    assert len(paths) == 2
    assert calls == ["term 1", "term 2"]
    persist_mock.assert_called_once()
    assert len(persist_mock.call_args.args[1]) == 2

    # Blocked error on second clip stops loop immediately and persists first clip
    calls.clear()

    def fake_gen_blocked(search_term, *, video_aspect, output_dir, app_config=None):
        calls.append(search_term)
        if len(calls) == 2:
            raise google_flow.GoogleFlowBlockedError("CAPTCHA required")
        clip_path = Path(output_dir) / f"gf-ok-{len(calls)}.mp4"
        clip_path.write_bytes(b"mp4")
        return MaterialInfo(
            provider="google_flow",
            url=str(clip_path),
            duration=6.0,
            source_info={"provider": "google_flow", "search_term": search_term},
        )

    with (
        patch.dict(config.app, {"material_directory": str(tmp_path)}),
        patch.object(google_flow, "generate_video", side_effect=fake_gen_blocked),
        patch.object(material, "_persist_material_sources") as persist_mock2,
    ):
        with pytest.raises(google_flow.GoogleFlowBlockedError, match="CAPTCHA required"):
            material.download_videos(
                task_id="t-gf-2",
                search_terms=["term 1", "term 2", "term 3"],
                source="google_flow",
                video_aspect=VideoAspect.portrait,
                audio_duration=15.0,
                max_clip_duration=5,
            )
    assert calls == ["term 1", "term 2"]
    persist_mock2.assert_called_once()
    assert len(persist_mock2.call_args.args[1]) == 1


def test_task_preflight_and_cli_confirmation_for_google_flow():
    square_params = VideoParams(
        video_subject="test",
        video_source="google_flow",
        video_aspect=VideoAspect.square,
    )
    with (
        patch.object(google_flow, "is_enabled", return_value=True),
        patch.object(task, "_mark_task_failed", return_value={"failed": True}) as mark_failed,
    ):
        res = task.start("t-gf-square", square_params, stop_at="materials")
    assert res == {"failed": True}
    assert mark_failed.call_args.args[1] == "preflight"
    assert "16:9 and 9:16" in mark_failed.call_args.args[2]

    # CLI must require --confirm-google-flow-charge
    with pytest.raises(SystemExit):
        cli.parse_args(
            ["--video-subject", "test", "--video-source", "google_flow"]
        )

    args = cli.parse_args(
        [
            "--video-subject",
            "test",
            "--video-source",
            "google_flow",
            "--confirm-google-flow-charge",
        ]
    )
    params = cli.build_video_params(args)
    assert args.confirm_google_flow_charge is True
    assert params.video_source == "google_flow"
