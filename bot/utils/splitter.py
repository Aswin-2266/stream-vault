"""Splits videos that are too big for Telegram, without re-encoding them."""
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile

logger = logging.getLogger("Splitter")

TELEGRAM_MAX_BYTES = 1950 * 1024 * 1024  # Safely under Telegram's 2000 MiB limit

# Aim a little under the limit, because parts of equal length are rarely of equal size.
_TARGET = 0.95
_MAX_ROUNDS = 6


def get_video_duration(file_path: str) -> float:
    """Length in seconds, or 0 when it cannot be read."""
    try:
        output = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", file_path],
            stderr=subprocess.DEVNULL,
        )
        return float(output.decode().strip())
    except Exception as e:
        logger.warning(f"Could not read video duration: {type(e).__name__}")
        return 0.0


def split_video_file(file_path: str, max_bytes: int = TELEGRAM_MAX_BYTES) -> list[str]:
    """
    Returns the paths of parts that each fit in max_bytes, named '<name>.part00<ext>' onwards.
    A file that already fits is returned as it is. Raises RuntimeError, leaving no parts
    behind, when the video cannot be split.
    """
    if os.path.getsize(file_path) <= max_bytes:
        return [file_path]

    directory = os.path.dirname(file_path) or "."
    base, extension = os.path.splitext(file_path)
    _remove_parts(directory, base, extension)
    # Working under a plain name also keeps '%' in a title from confusing ffmpeg.
    work_dir = tempfile.mkdtemp(prefix=".split_", dir=directory)
    try:
        parts = []
        for number, piece in enumerate(_split(file_path, max_bytes, work_dir, extension)):
            part = f"{base}.part{number:02d}{extension}"
            os.replace(piece, part)
            parts.append(part)
        logger.info(f"Split video into {len(parts)} parts")
        return parts
    except Exception as e:
        _remove_parts(directory, base, extension)
        raise RuntimeError(f"Could not split {os.path.basename(file_path)}: {e}") from e
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _split(path: str, max_bytes: int, work_dir: str, extension: str, rounds: int = 0) -> list[str]:
    """Cuts by time, then cuts again any piece that is still too big."""
    size = os.path.getsize(path)
    if size <= max_bytes:
        return [path]
    duration = get_video_duration(path)
    if duration <= 0:
        raise RuntimeError("its length could not be read")
    if rounds == _MAX_ROUNDS:
        raise RuntimeError("one scene is larger than the upload limit")

    count = max(2, math.ceil(size / (max_bytes * _TARGET)))
    out_dir = tempfile.mkdtemp(dir=work_dir)
    try:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", path, "-map", "0", "-dn", "-c", "copy",
             "-f", "segment", "-segment_time", str(duration / count), "-reset_timestamps", "1",
             os.path.join(out_dir, f"%03d{extension}")],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True,
        )
    except subprocess.CalledProcessError as e:
        raise RuntimeError((e.stderr or b"").decode(errors="replace").strip()[-300:] or "ffmpeg failed") from e

    pieces = [os.path.join(out_dir, name) for name in sorted(os.listdir(out_dir))]
    pieces = [p for p in pieces if os.path.getsize(p) > 0]
    if len(pieces) < 2:
        raise RuntimeError("it has no point where it can be cut")
    if rounds:
        os.remove(path)  # An oversized piece that has now been cut further.
    return [part for piece in pieces for part in _split(piece, max_bytes, work_dir, extension, rounds + 1)]


def _remove_parts(directory: str, base: str, extension: str) -> None:
    """Clears parts of this same video left by an earlier or failed attempt."""
    pattern = re.compile(re.escape(os.path.basename(base)) + r"\.part\d+" + re.escape(extension))
    for name in os.listdir(directory):
        if pattern.fullmatch(name):
            os.remove(os.path.join(directory, name))
