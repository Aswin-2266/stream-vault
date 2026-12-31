"""Reads titles, years and languages out of library file names and search queries.

Pure functions only: no network, no database.
"""
import datetime
import os
import re
import unicodedata
from dataclasses import dataclass

VIDEO_EXTENSIONS = (".mkv", ".mp4", ".avi", ".mov", ".flv", ".webm", ".ts", ".m4v", ".wmv", ".3gp")

# name -> (ISO 639-1 used by TMDB, ISO 639-2 used in audio tracks, short tag used in file names)
LANGUAGES = {
    "tamil": ("ta", "tam", "tam"),
    "telugu": ("te", "tel", "tel"),
    "hindi": ("hi", "hin", "hin"),
    "malayalam": ("ml", "mal", "mal"),
    "kannada": ("kn", "kan", "kan"),
    "english": ("en", "eng", "eng"),
}
_LANGUAGE_BY_CODE = {code: name for name, codes in LANGUAGES.items() for code in (name, *codes)}
# Two-letter codes such as "hi" and "te" are ordinary words, so typed text only matches longer forms.
_LANGUAGE_BY_WORD = {code: name for code, name in _LANGUAGE_BY_CODE.items() if len(code) > 2}

# Words people add around a language ("leo in tamil", "leo tamil dubbed").
_FILLER_WORDS = {"in", "dubbed", "dub", "audio", "version", "language"}
# Dropped only from the very end ("leo tamil movie"), because titles use them: 'Scary Movie 2000'.
_ENDING_WORDS = _FILLER_WORDS | {"movie", "film"}

# The first of these ends the title when a file name has no year.
_RELEASE_WORDS = {
    "2160p", "1440p", "1080p", "720p", "576p", "480p", "360p", "4k", "uhd", "hdr", "hdr10",
    "bluray", "brrip", "bdrip", "webrip", "webdl", "hdrip", "dvdrip", "hdtv", "remux",
    "x264", "x265", "h264", "h265", "hevc", "avc", "av1", "aac", "ac3", "eac3", "dts", "truehd",
    "atmos", "10bit", "8bit", "esub", "esubs", "multi", "dual",
}
_EPISODE = re.compile(r"\b(s\d{1,2}[ ._-]*e\d{1,3}|\d{1,2}x\d{2,3})\b", re.IGNORECASE)
_SPLIT_PART = re.compile(r"\.part\d+$", re.IGNORECASE)


@dataclass(frozen=True)
class Reading:
    """One way to understand a search query."""
    title: str
    year: int | None = None
    language: str | None = None


def _words(text: str) -> list[str]:
    """Splits on punctuation and spaces. Keeps vowel signs, which `\\w` drops from Indian scripts."""
    text = re.sub(r"['’`]", "", text or "").replace("&", " and ")
    return "".join(" " if unicodedata.category(c)[0] in "PSZC" else c for c in text).split()


def title_key(title: str) -> str:
    """Form used to compare titles: 'Schindler’s List' and 'schindlers.list' give the same key."""
    plain = "".join(
        c for c in unicodedata.normalize("NFKD", title or "") if not "\u0300" <= c <= "\u036f"
    )
    return " ".join(_words(unicodedata.normalize("NFC", plain))).casefold()


def language_name(code: str | None) -> str | None:
    """'ta', 'tam' or 'Tamil' -> 'tamil'. Unknown or missing codes give None."""
    return _LANGUAGE_BY_CODE.get((code or "").strip().lower())


def _as_year(word: str) -> int | None:
    if re.fullmatch(r"\d{4}", word) and 1888 <= int(word) <= datetime.date.today().year + 1:
        return int(word)
    return None


def parse_query(query: str) -> list[Reading]:
    """
    Returns every sensible reading of a query, most literal first.

    A year or language counts only at the end, so 'The English Patient' keeps its title.
    'Johnny English' could be a title or 'Johnny' in English: both are returned, and the
    search picks the one that is a real film.
    """
    words = _words(query)
    readings = [Reading(" ".join(words))] if words else []

    def strip_end(rest: list[str], year: int | None, language: str | None) -> None:
        if len(rest) < 2:
            return
        last = rest[-1].lower()
        found_year = None if year else _as_year(last)
        found_language = None if language else _LANGUAGE_BY_WORD.get(last)
        if found_year or found_language:
            shorter = rest[:-1]
            reading = Reading(" ".join(shorter), year or found_year, language or found_language)
            readings.append(reading)
            strip_end(shorter, reading.year, reading.language)
        elif last in (_FILLER_WORDS if year or language else _ENDING_WORDS):
            shorter = rest[:-1]
            if year or language:
                readings.append(Reading(" ".join(shorter), year, language))
            strip_end(shorter, year, language)

    strip_end(words, None, None)
    return readings


def parse_file_name(file_name: str) -> dict:
    """Best guess at a library file's title, year and languages from its name alone."""
    stem, extension = os.path.splitext(file_name or "")
    if not re.fullmatch(r"\.[A-Za-z0-9]{2,4}", extension):
        stem = file_name or ""
    stem = _SPLIT_PART.sub("", stem)

    episode = _EPISODE.search(stem)
    words = _words(stem[:episode.start()] if episode else stem)
    lowered = [w.lower() for w in words]

    release_at = next((i for i, w in enumerate(lowered) if i and w in _RELEASE_WORDS), len(words))
    # The last year wins, and never the first word: '2012 (2009)', '1917 (2019)'.
    year_at = next((i for i in range(release_at - 1, 0, -1) if _as_year(words[i])), None)
    title_end = release_at if year_at is None else year_at

    details = lowered[title_end:]
    if episode:
        details += [w.lower() for w in _words(stem[episode.end():])]
    languages = list(dict.fromkeys(_LANGUAGE_BY_WORD[w] for w in details if w in _LANGUAGE_BY_WORD))

    title = " ".join(words[:title_end])
    return {
        "title": title,
        "title_keys": [title_key(title)] if title else [],
        "year": _as_year(words[year_at]) if year_at is not None else None,
        "languages": languages,
        "is_episode": episode is not None,
    }
