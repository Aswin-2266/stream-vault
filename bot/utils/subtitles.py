"""Subtitles for the web player: files sent to the bot, and files next to a video on disk."""
import glob
import os
import re

from bot.utils.titles import LANGUAGES, language_name

SUBTITLE_EXTENSIONS = (".srt", ".vtt")
MAX_BYTES = 5 * 1024 * 1024

_SRT_TIME = re.compile(r"(\d{1,2}:\d{2}:\d{2}),(\d{1,3})")


def to_vtt(data: bytes) -> str:
    """Converts .srt or .vtt bytes to WebVTT, the only format browsers read."""
    encodings = ("utf-16",) if data[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp1252")
    for encoding in encodings:
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = data.decode("utf-8", errors="replace")

    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if "-->" not in text:
        raise ValueError("no subtitle timings found")
    if text.startswith("WEBVTT"):
        return text + "\n"
    lines = [_SRT_TIME.sub(r"\1.\2", line) if "-->" in line else line for line in text.split("\n")]
    return "WEBVTT\n\n" + "\n".join(lines) + "\n"


def split_name(file_name: str) -> tuple[str, str | None]:
    """'Film.2010.tam.srt' -> ('Film.2010', 'tamil'). The language is None when not given."""
    stem = os.path.splitext(file_name)[0]
    base, dot, last = stem.rpartition(".")
    language = language_name(last) if dot else None
    return (base, language) if language else (stem, None)


def track(language: str | None, **content) -> dict:
    return {
        "label": language.title() if language else "Subtitles",
        "code": LANGUAGES[language][0] if language else "und",
        **content,
    }


def beside_video(local_path: str | None) -> list[dict]:
    """Subtitle files sharing a video's name, as Jellyfin expects them: 'Film (2010).ta.srt'."""
    if not local_path or not os.path.isfile(local_path):
        return []
    base = os.path.splitext(local_path)[0]
    found = []
    for path in sorted(glob.glob(glob.escape(base) + ".*")):
        if path.lower().endswith(SUBTITLE_EXTENSIONS) and os.path.getsize(path) <= MAX_BYTES:
            found.append(track(split_name(os.path.basename(path))[1], path=path))
    return found


def read_track(item: dict) -> str:
    if "vtt" in item:
        return item["vtt"]
    with open(item["path"], "rb") as f:
        return to_vtt(f.read())
