"""Versioned profile and sound choices for the isolated video pilot."""

import re
from dataclasses import dataclass


PRICE_MINOR = 19_900


def price_label(amount_minor=PRICE_MINOR):
    rubles, kopecks = divmod(amount_minor, 100)
    return f"{rubles},{kopecks:02d} ₽" if kopecks else f"{rubles} ₽"


DEFAULT_PROFILE = "vertical-v1"
AUDIO_LABELS = {
    "auto": "Звук по описанию",
    "music": "Фоновая музыка",
    "natural": "Естественные звуки",
    "voice": "Голосовая озвучка",
    "silent": "Без звука",
}


@dataclass(frozen=True)
class VideoProfile:
    seconds: int
    width: int
    height: int
    ratio: str
    max_bytes: int
    reserve_micros: int
    receipt: str
    fps: int = 25
    request_ratio: str = "9:16"
    request_resolution: str = "720p"

    @property
    def description(self):
        size = "720p" if self.ratio == "9:16" else f"{self.width}×{self.height}"
        cap = f" · до {self.max_bytes // 1_000_000} МБ" if self.max_bytes in (20_000_000, 50_000_000) else ""
        return f"{self.seconds} секунд · {size} · {self.ratio} · MP4{cap}"


# Do not change existing profile IDs in place: paid jobs bind to a version.
PROFILES = {
    DEFAULT_PROFILE: VideoProfile(6, 720, 1280, "9:16", 24 * 1024 * 1024, 600_000,
                                  "Ravuna: создание одного видео (6 секунд)"),
    "wb-v1": VideoProfile(6, 720, 1280, "9:16", 50_000_000, 600_000,
                          "Ravuna: видео для Wildberries (6 секунд, 9:16)"),
    "ozon-portrait-v1": VideoProfile(8, 900, 1200, "3:4", 20_000_000, 800_000,
                                     "Ravuna: видеообложка Ozon (8 секунд, 3:4)"),
    "ozon-square-v1": VideoProfile(8, 1080, 1080, "1:1", 20_000_000, 800_000,
                                   "Ravuna: видеообложка Ozon (8 секунд, 1:1)"),
}
PROFILE_CHOICES = {
    "wb": ("wb-v1",),
    "ozon": ("ozon-portrait-v1", "ozon-square-v1"),
}


def voice_limit(profile):
    return profile.seconds * 5 // 3


def validate_audio(profile, mode, voice):
    if mode not in AUDIO_LABELS or (mode != "voice" and voice):
        raise ValueError("Invalid audio option")
    if mode != "voice":
        return
    words = re.findall(r"[А-Яа-яЁё]+(?:[-‑][А-Яа-яЁё]+)*", voice)
    if (not 1 <= len(words) <= voice_limit(profile) or len(voice) > profile.seconds * 12
            or not re.fullmatch(r"[А-Яа-яЁё .,!?;:—–…‑\-]+", voice)):
        raise ValueError("Russian voice text does not fit the video")


def generation_prompt(visual, profile, mode, voice=""):
    validate_audio(profile, mode, voice)
    sound = {
        "auto": ("Follow the customer's audio instructions in the same brief, including requests for "
                 "music, ambience, speech or silence. If audio is not specified, choose a suitable soundtrack."),
        "music": "Add instrumental background music only. No speech or sound effects.",
        "natural": "Add natural environmental sounds only. No music or speech.",
        "voice": "Use a natural Russian voice; say exactly the quoted text once, finishing "
                 "within the clip. Do not speak anything else or add music or sound effects. "
                 f"Quoted speech: «{voice}».",
        "silent": "Do not add soundtrack, speech or ambient sounds.",
    }
    framing = (f"\nKeep the complete subject in the central {profile.ratio} crop of the vertical frame. "
               "Do not add borders; the video must make sense without audio."
               if profile.ratio != profile.request_ratio else "")
    return f"{visual}{framing}\nRequired audio: {sound[mode]}"
