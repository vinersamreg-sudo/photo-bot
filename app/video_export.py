"""Offline video export. Do not send an unvalidated provider result to MAX."""

import json
import re
import shutil
import subprocess
from fractions import Fraction


class VideoExportError(RuntimeError):
    """Fixed diagnostic codes; ffmpeg output can contain local paths."""


def available():
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _run(*args):
    try:
        return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=90, check=True)
    except (OSError, subprocess.SubprocessError):
        raise VideoExportError("export_tool_failed") from None


def _probe(path):
    if not path.is_file():
        raise VideoExportError("export_file_missing")
    try:
        info = json.loads(_run("ffprobe", "-v", "error", "-show_streams", "-show_format",
                               "-of", "json", str(path)).stdout)
        tracks = info["streams"]
        video = [s for s in tracks if s["codec_type"] == "video"]
        audio = [s for s in tracks if s["codec_type"] == "audio"]
        fmt = info["format"]
        if len(video) != 1 or len(audio) > 1 or len(tracks) != len(video) + len(audio):
            raise ValueError()
        return video[0], audio[0] if audio else None, float(fmt["duration"])
    except (KeyError, ValueError, TypeError):
        raise VideoExportError("invalid_video_tracks") from None


def _audio_filter(path):
    analysis = _run("ffmpeg", "-nostdin", "-hide_banner", "-i", str(path), "-map", "0:a:0",
                    "-vn", "-af", "volumedetect", "-f", "null", "-").stderr
    mean = re.search(r"mean_volume:\s+(-?[\d.]+) dB", analysis)
    peak = re.search(r"max_volume:\s+(-?[\d.]+) dB", analysis)
    if not mean or not peak or float(mean[1]) <= -65:
        raise VideoExportError("audio_inaudible")
    if not -30 <= float(mean[1]) <= -12 or float(peak[1]) > -0.5:
        return "loudnorm=I=-16:TP=-2:LRA=11"
    return None


def validate_final(path, profile, mode):
    video, audio, duration = _probe(path)
    try:
        if (not 16 <= path.stat().st_size <= profile.max_bytes
                or not abs(duration - profile.seconds) <= 0.12
                or not abs(float(video["duration"]) - profile.seconds) <= 0.001
                or (video["width"], video["height"]) != (profile.width, profile.height)
                or video["codec_name"] != "h264" or video["pix_fmt"] != "yuv420p"
                or Fraction(video["avg_frame_rate"]) != profile.fps
                or video.get("sample_aspect_ratio") != "1:1"):
            raise ValueError()
    except (KeyError, ValueError, TypeError, ZeroDivisionError, OSError):
        raise VideoExportError("invalid_export_profile") from None
    if mode == "silent":
        if audio:
            raise VideoExportError("unexpected_audio")
    elif mode == "auto" and not audio:
        return
    elif not audio or audio.get("codec_name") != "aac":
        raise VideoExportError("audio_missing_or_invalid")
    elif _audio_filter(path):
        raise VideoExportError("audio_loudness_out_of_range")


def export_video(source, output, profile, mode):
    _, audio, duration = _probe(source)
    if not abs(duration - profile.seconds) <= 0.25:
        raise VideoExportError("invalid_provider_duration")
    if mode not in {"silent", "auto"} and not audio:
        raise VideoExportError("audio_missing_or_invalid")
    # Center crop at source resolution and only then scale; do not generate padding.
    ratio = f"{profile.width}/{profile.height}"
    crop = f"crop='trunc(min(iw,ih*{ratio})/2)*2':'trunc(min(ih,iw/({ratio}))/2)*2'"
    video_filter = (f"{crop},scale={profile.width}:{profile.height}:flags=lanczos,"
                    f"setsar=1,fps={profile.fps},tpad=stop_mode=clone:stop_duration=0.25")
    audio_args = ["-an"]
    if mode != "silent" and audio:
        try:
            normalize = _audio_filter(source)
        except VideoExportError as error:
            if mode != "auto" or str(error) != "audio_inaudible":
                raise
        else:
            audio_args = ["-map", "0:a:0", "-c:a", "aac", "-b:a", "128k", "-ar", "48000"]
            if normalize:
                audio_args += ["-af", normalize]
    _run("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-n", "-threads", "2",
         "-i", str(source), "-map", "0:v:0", "-map_metadata", "-1", "-map_chapters", "-1",
         "-t", str(profile.seconds), "-vf", video_filter, "-filter_threads", "2", "-c:v",
         "libx264", "-threads", "2", "-preset", "fast", "-crf", "21", "-maxrate", "8M",
         "-bufsize", "8M", "-pix_fmt", "yuv420p", *audio_args, "-movflags", "+faststart",
         "-f", "mp4", str(output))
    validate_final(output, profile, mode)
