"""Search over files already in the vault, and the film details that make it accurate."""
import asyncio
import datetime
import difflib
import json
import logging
import os
import re
import shutil
from dataclasses import dataclass, field

import config
from bot.utils import tmdb
from bot.utils.database import db
from bot.utils.titles import Reading, language_name, parse_file_name, parse_query, title_key

logger = logging.getLogger("Library")

# Raise this when the stored details change, so /refresh updates every file again.
METADATA_VERSION = 1
RESULT_LIMIT = 50
_PROBE_TIMEOUT = 45

# How well a file's title matches the search, best first.
_EXACT, _SAME_FILM, _WHOLE_WORDS, _PART_OF_WORD = 4, 3, 2, 1

_refresh_lock = asyncio.Lock()


@dataclass
class LibraryResult:
    title: str
    year: int | None = None
    language: str | None = None
    files: list[dict] = field(default_factory=list)
    note: str | None = None


# --- Search ---------------------------------------------------------------------------------

async def search_library(query: str) -> LibraryResult:
    """Finds vault files for 'title', 'title year', 'title language' or all three in either order."""
    readings = parse_query(query)
    if not readings:
        return LibraryResult(title=query)

    skipped: Reading | None = None
    for reading in readings:
        files = await db.find_files({"title_keys": title_key(reading.title)})
        is_last = reading is readings[-1]
        if not files:
            films = await tmdb.search_films(reading.title, reading.year) or []
            key = title_key(reading.title)
            exact = [f for f in films if key in f.title_keys]
            # Without an exact name, trust TMDB's top hits only for the final reading: that is
            # how a translated or alternative title finds its film.
            wanted = exact or (films[:3] if is_last else [])
            if wanted:
                files = await db.find_files({"tmdb_id": {"$in": [f.tmdb_id for f in wanted]}})
            if exact and not files and not is_last:
                skipped = skipped or reading
        if files:
            result = await _build_result(reading, files)
            if skipped:
                result.note = f"“{skipped.title}” is not in your library. Showing “{reading.title}”."
            return result

    reading = readings[-1]
    result = await _build_result(reading, [])
    if not result.files:
        result = await _search_misspelt(reading)
    if skipped and result.files and not result.note:
        result.note = f"“{skipped.title}” is not in your library. Showing the closest matches."
    return result


async def _search_misspelt(reading: Reading) -> LibraryResult:
    known = await db.distinct_title_keys()
    close = await asyncio.to_thread(
        difflib.get_close_matches, title_key(reading.title), known, 3, 0.8
    )
    if not close:
        return LibraryResult(reading.title, reading.year, reading.language)
    files = await db.find_files({"title_keys": {"$in": close}})
    result = _rank(reading, files, {f["_id"]: _EXACT for f in files})
    result.note = f"No exact match for “{reading.title}”. Showing the closest titles."
    return result


async def _build_result(reading: Reading, matched: list[dict]) -> LibraryResult:
    """Adds other copies of the same films and partial title matches, then ranks everything."""
    key = title_key(reading.title)
    levels: dict[str, int] = {}
    files: dict[str, dict] = {}

    def add(found: list[dict], level: int) -> None:
        for doc in found:
            files.setdefault(doc["_id"], doc)
            levels.setdefault(doc["_id"], level)

    add([f for f in matched if key in f.get("title_keys", [])], _EXACT)
    add(matched, _SAME_FILM)
    film_ids = list({f["tmdb_id"] for f in matched if f.get("tmdb_id")})
    if film_ids:
        add(await db.find_files({"tmdb_id": {"$in": film_ids}}), _SAME_FILM)

    wanted = set(key.split())
    for doc in await db.search_files(reading.title, limit=200):
        title_words = set(" ".join(doc.get("title_keys") or [title_key(doc.get("file_name", ""))]).split())
        add([doc], _WHOLE_WORDS if wanted <= title_words else _PART_OF_WORD)

    if any(level > _PART_OF_WORD for level in levels.values()):
        files = {i: f for i, f in files.items() if levels[i] > _PART_OF_WORD}
    return _rank(reading, list(files.values()), levels)


def _rank(reading: Reading, files: list[dict], levels: dict[str, int]) -> LibraryResult:
    """Orders by title match, then year, language, resolution and size."""
    result = LibraryResult(reading.title, reading.year, reading.language)
    notes = []

    if reading.year and files:
        right_year = [f for f in files if _year_score(f, reading.year) >= 2]
        unknown_year = [f for f in files if _year_score(f, reading.year) == 1]
        if right_year or unknown_year:
            files = right_year + unknown_year
        else:
            notes.append(f"No {reading.year} version in your library. Showing other years.")

    if reading.language and files and not any(_language_score(f, reading.language) >= 2 for f in files):
        notes.append(f"No file is marked as {reading.language.title()} audio.")

    files = sorted(
        files,
        key=lambda f: (
            levels[f["_id"]],
            _year_score(f, reading.year),
            _language_score(f, reading.language),
            _resolution(f),
            f.get("file_size") or 0,
        ),
        reverse=True,
    )
    result.files = files[:RESULT_LIMIT]
    result.note = " ".join(notes) or None
    return result


def _year_score(doc: dict, year: int | None) -> int:
    if not year:
        return 0
    if not doc.get("year"):
        return 1
    difference = abs(doc["year"] - year)
    return 3 if difference == 0 else 2 if difference == 1 else 0


def _language_score(doc: dict, language: str | None) -> int:
    """3 = this audio is present, 2 = the film was made in it, 1 = unknown, 0 = other audio."""
    if not language:
        return 0
    spoken = doc.get("audio_languages") or doc.get("languages")
    if spoken:
        return 3 if language in spoken else 0
    return 2 if doc.get("original_language") == language else 1


def _resolution(doc: dict) -> int:
    name = (doc.get("file_name") or "").lower()
    if re.search(r"\b(4k|uhd)\b", name):
        return 2160
    found = re.search(r"(?<!\d)(2160|1440|1080|720|576|480|360)p", name)
    return int(found.group(1)) if found else 0


def audio_label(doc: dict) -> str | None:
    """'Tamil + Telugu', or None when the audio language is not known."""
    spoken = doc.get("audio_languages") or doc.get("languages")
    return " + ".join(name.title() for name in spoken) if spoken else None


def films_to_choose_from(result: LibraryResult) -> list[dict]:
    """The remakes a search could mean, or nothing when it already points at one film."""
    if result.year:
        return []
    films = group_films(result.files, result.title)
    if result.language:
        films = [f for f in films if any(_language_score(d, result.language) >= 2 for d in f["files"])]
    return films if len(films) > 1 else []


def group_films(files: list[dict], title: str) -> list[dict]:
    """Different films in the results that share exactly this title, such as remakes."""
    films: dict[object, dict] = {}
    for doc in files:
        if title_key(title) not in (doc.get("title_keys") or []) or not doc.get("year"):
            continue
        film = films.setdefault(doc.get("tmdb_id") or doc["year"], {
            "title": doc.get("title") or title,
            "year": doc["year"],
            "language": doc.get("original_language"),
            "poster_path": doc.get("poster_path"),
            "files": [],
        })
        film["files"].append(doc)
    # A file TMDB could not identify still belongs with the only known film from its year.
    for year in [k for k in films if k == films[k]["year"]]:
        known = [f for k, f in films.items() if k != year and f["year"] == year]
        if len(known) == 1:
            known[0]["files"] += films.pop(year)["files"]
    return sorted(films.values(), key=lambda f: f["year"], reverse=True)


# --- Film details ---------------------------------------------------------------------------

async def probe_audio_languages(doc: dict) -> list[str] | None:
    """Reads the languages of a file's audio tracks. None means the file could not be read."""
    if not shutil.which("ffprobe"):
        return None
    source = doc.get("local_path")
    if not source or not os.path.isfile(source):
        # Our own stream server lets ffprobe read just the header of a file held in Telegram.
        host = "127.0.0.1" if config.HOST in ("", "0.0.0.0") else config.HOST
        source = f"http://{host}:{config.PORT}/stream/{doc['unique_id']}"

    process = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-probesize", "2M", "-analyzeduration", "1M",
        "-select_streams", "a", "-show_entries", "stream_tags=language", "-of", "json",
        "-i", source,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), _PROBE_TIMEOUT)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        return None
    if process.returncode != 0:
        return None
    streams = json.loads(output or b"{}").get("streams", [])
    names = (language_name(s.get("tags", {}).get("language")) for s in streams)
    return list(dict.fromkeys(n for n in names if n))


async def refresh_file(doc: dict) -> bool:
    """Works out and stores one file's film details. Returns True if TMDB identified it."""
    details = parse_file_name(doc.get("file_name", ""))
    is_episode = details.pop("is_episode")
    audio = await probe_audio_languages(doc)
    if audio is not None:
        details["audio_languages"] = audio

    film, answered = None, True
    if details["title"] and not is_episode:
        languages = audio or details["languages"]
        film, answered = await tmdb.identify_film(details["title"], details["year"], languages)
    if film:
        details.update(
            title=film.title,
            title_keys=list(dict.fromkeys(film.title_keys + details["title_keys"])),
            year=film.year or details["year"],
            tmdb_id=film.tmdb_id,
            original_language=film.language,
            poster_path=film.poster_path,
        )
    if answered:
        # Left unset when TMDB was unreachable or has no key yet, so the next /refresh retries.
        details["metadata_version"] = METADATA_VERSION
    details["metadata_at"] = datetime.datetime.now(datetime.timezone.utc)
    await db.set_file_details(doc["unique_id"], details)
    return film is not None


def refresh_running() -> bool:
    return _refresh_lock.locked()


async def refresh_library(on_progress=None) -> dict:
    """Updates every file that has no current details, one at a time to stay gentle on Telegram."""
    counts = {"checked": 0, "identified": 0, "failed": 0}
    async with _refresh_lock:
        pending = await db.files_without_details(METADATA_VERSION)
        for doc in pending:
            try:
                counts["identified"] += await refresh_file(doc)
            except Exception as e:
                counts["failed"] += 1
                logger.warning(f"Could not refresh {doc.get('unique_id')}: {type(e).__name__}: {e}")
            counts["checked"] += 1
            if on_progress and counts["checked"] % 25 == 0:
                await on_progress(counts, len(pending))
    return counts
