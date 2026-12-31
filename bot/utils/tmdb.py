"""Small TMDB client used to identify films. Every lookup is optional: failures return nothing."""
import asyncio
import logging
from dataclasses import dataclass

import aiohttp

import config
from bot.utils.titles import language_name, title_key

logger = logging.getLogger("TMDB")

SEARCH_URL = "https://api.themoviedb.org/3/search/movie"
POSTER_URL = "https://image.tmdb.org/t/p/w342"
ATTRIBUTION = "This product uses the TMDB API but is not endorsed or certified by TMDB."

_CACHE_LIMIT = 1000
_cache: dict[tuple[str, int | None], list["Film"]] = {}


@dataclass(frozen=True)
class Film:
    tmdb_id: int
    title: str
    original_title: str
    year: int | None
    language: str | None
    poster_path: str | None

    @property
    def title_keys(self) -> list[str]:
        return list(dict.fromkeys(k for k in (title_key(self.title), title_key(self.original_title)) if k))


def is_configured() -> bool:
    return bool(config.TMDB_API_KEY)


def _to_film(item: dict) -> Film:
    released = item.get("release_date") or ""
    return Film(
        tmdb_id=item["id"],
        title=item.get("title") or "",
        original_title=item.get("original_title") or "",
        year=int(released[:4]) if released[:4].isdigit() else None,
        language=language_name(item.get("original_language")),
        poster_path=item.get("poster_path"),
    )


async def search_films(title: str, year: int | None = None) -> list[Film] | None:
    """
    Films matching a title, in TMDB's order. Returns None when TMDB could not be asked,
    so callers can tell 'no such film' from 'try again later'.
    """
    if not is_configured() or not title.strip():
        return None

    cache_key = (title_key(title), year)
    if cache_key in _cache:
        return _cache[cache_key]

    params = {"query": title, "include_adult": "false"}
    if year:
        params["primary_release_year"] = str(year)
    headers = {"Accept": "application/json"}
    # TMDB issues a short v3 key and a long v4 token (a JWT). Either one works here.
    if config.TMDB_API_KEY.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {config.TMDB_API_KEY}"
    else:
        params["api_key"] = config.TMDB_API_KEY

    try:
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(SEARCH_URL, params=params, headers=headers) as response:
                if response.status != 200:
                    logger.warning(f"TMDB search returned HTTP {response.status}")
                    return None
                films = [_to_film(item) for item in (await response.json()).get("results", [])]
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError) as e:
        # The error text can contain the request URL, which may carry the API key.
        logger.warning(f"TMDB search failed: {type(e).__name__}")
        return None

    if len(_cache) >= _CACHE_LIMIT:
        _cache.pop(next(iter(_cache)))
    _cache[cache_key] = films
    return films


async def identify_film(title: str, year: int | None, languages: list[str]) -> tuple[Film | None, bool]:
    """
    Finds the one film a library file is. Returns (film, answered); answered is False when
    TMDB was unreachable. Remakes sharing a title are told apart by year, then by audio
    language. If that still leaves several, it returns no film instead of guessing.
    """
    films = await search_films(title, year)
    if films is None:
        return None, False
    if year and not films:
        # Release years differ by country, so accept a neighbouring year.
        films = await search_films(title)
        if films is None:
            return None, False
        nearby = [f for f in films if f.year and abs(f.year - year) <= 1]
        if not nearby:
            # The number may belong to the title: 'Wonder Woman 1984'.
            films = await search_films(f"{title} {year}")
            if films is None:
                return None, False
            title, nearby = f"{title} {year}", films
        films = nearby

    exact = [f for f in films if title_key(title) in f.title_keys]
    if len(exact) == 1:
        return exact[0], True
    for language in languages:
        spoken = [f for f in exact if f.language == language]
        if len(spoken) == 1:
            return spoken[0], True
    return None, True
