import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from app.video_export import VideoExportError, available, export_video, validate_final
from app.video_profiles import PROFILES


class AutomaticVideoAudioTests(unittest.TestCase):
    def test_auto_export_preserves_audible_audio_but_allows_silence(self):
        profile = PROFILES["wb-v1"]
        for audio, filter_result, expected in (
            (None, None, "-an"),
            ({"codec_name": "aac"}, None, "-c:a"),
            ({"codec_name": "aac"}, VideoExportError("audio_inaudible"), "-an"),
        ):
            with (
                self.subTest(expected=expected, has_audio=bool(audio)),
                patch("app.video_export._probe", return_value=({}, audio, 6)),
                patch("app.video_export._audio_filter", side_effect=[filter_result]),
                patch("app.video_export._run") as run,
                patch("app.video_export.validate_final") as validate,
            ):
                out = Path("output.mp4")
                export_video(Path("input.mp4"), out, profile, "auto")
                args = run.call_args.args
                self.assertIn(expected, args)
                self.assertNotIn("-c:a" if expected == "-an" else "-an", args)
                validate.assert_called_once_with(out, profile, "auto")


@unittest.skipUnless(available(), "ffmpeg and ffprobe are required for offline export fixtures")
class VideoExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.root = Path(scratch.name)
        cls.original = cls.root / "six.mp4"
        cls.quiet = cls.root / "eight-quiet.mp4"
        fixture = os.environ.get("RAVUNA_TEST_PORTRAIT")
        if fixture:
            cls.original = Path(fixture)
            cls._ffmpeg("-stream_loop", "1", "-i", str(cls.original), "-t", "8",
                        "-c:v", "libx264", "-threads", "2", "-af", "volume=-5dB",
                        "-c:a", "aac", str(cls.quiet))
        else:
            for path, seconds, gain in ((cls.original, 6, 2), (cls.quiet, 8, 0.04)):
                cls._ffmpeg("-f", "lavfi", "-i", "testsrc2=s=360x640:r=25",
                            "-f", "lavfi", "-i", "sine=f=430:r=48000",
                            "-t", str(seconds), "-c:v", "libx264", "-threads", "2",
                            "-af", f"volume={gain}", "-c:a", "aac", str(path))

    @staticmethod
    def _ffmpeg(*args):
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *args], check=True,
                       capture_output=True, timeout=90)

    def test_wb_existing_aac_and_silent_export(self):
        profile = PROFILES["wb-v1"]
        audible = self.root / "wildberries.mp4"
        silent = self.root / "wildberries-silent.mp4"
        export_video(self.original, audible, profile, "natural")
        validate_final(audible, profile, "natural")
        export_video(self.original, silent, profile, "silent")
        validate_final(silent, profile, "silent")
        with self.assertRaisesRegex(VideoExportError, "audio_missing_or_invalid"):
            export_video(silent, self.root / "no_voice.mp4", profile, "voice")
        with self.assertRaisesRegex(VideoExportError, "invalid_export_profile"):
            validate_final(silent, replace(profile, max_bytes=16), "silent")

    def test_ozon_crop_and_normalize_without_new_generation(self):
        for key in ("ozon-portrait-v1", "ozon-square-v1"):
            with self.subTest(key=key):
                profile = PROFILES[key]
                path = self.root / f"{key}.mp4"
                with self.assertRaisesRegex(VideoExportError, "invalid_provider_duration"):
                    export_video(self.original, path, profile, "music")
                export_video(self.quiet, path, profile, "music")
                validate_final(path, profile, "music")
