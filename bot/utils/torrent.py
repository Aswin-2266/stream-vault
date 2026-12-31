import os
import re
import time
import base64
import hashlib
import logging
import requests
import subprocess
import shutil
import urllib.parse
import functools
from concurrent.futures import ThreadPoolExecutor, as_completed
import config
from bot.handlers.indexer import format_size
from bot.utils.titles import (
    LANGUAGES,
    Reading,
    language_name,
    parse_file_name,
    parse_query,
    title_key,
)

logger = logging.getLogger("TorrentSearch")

MAGNET_REGEX = re.compile(r"magnet:\?[^\s<>\"'`]+", re.IGNORECASE)

YTS_API_URL = "https://yts.mx/api/v2/list_movies.json"
APIBAY_API_URL = "https://apibay.org/q.php"
BITSEARCH_API_URL = "https://bitsearch.to/api/v1/search"
CINEMETA_MOVIE_SEARCH_URL = "https://v3-cinemeta.strem.io/catalog/movie/top/search={query}.json"
CINEMETA_SERIES_SEARCH_URL = "https://v3-cinemeta.strem.io/catalog/series/top/search={query}.json"
TMDB_MOVIE_SEARCH_URL = "https://api.themoviedb.org/3/search/movie"
TMDB_EXT_IDS_URL = "https://api.themoviedb.org/3/movie/{tmdb_id}/external_ids"

HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

# In-memory torrent release cache keyed by info_hash for instant 0ms lookups
TORRENT_CACHE: dict[str, dict] = {}
# Short TTL cache for torrent search responses: cache_key -> (timestamp, payload)
_SEARCH_TTL_CACHE: dict[tuple, tuple[float, dict]] = {}
_SEARCH_TTL_SECONDS = 600  # 10 minutes
_SEARCH_CACHE_LIMIT = 128

# 30+ Tier-1 Live BitTorrent DHT Trackers for peer acceleration
STANDARD_TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://tracker.qu.ax:6969/announce",
    "udp://open.tracker.cl:1337/announce",
    "udp://tracker.ducks.party:1984/announce",
    "udp://tracker.bittor.pw:1337/announce",
    "udp://explodie.org:6969/announce",
    "udp://tracker.tryhackx.org:6969/announce",
    "udp://tracker.therarbg.com:6969/announce",
    "udp://tracker.filemail.com:6969/announce",
    "udp://tracker.moeking.me:6969/announce",
    "udp://tracker-udp.gbitt.info:80/announce",
    "udp://p4p.arenabg.com:1337/announce",
    "udp://opentracker.i2p.rocks:6969/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
    "udp://tracker.dler.org:6969/announce",
    "udp://bt1.archive.org:6969/announce",
    "udp://newton.baskerville.pro:2710/announce",
    "udp://free-tracker.zooki.xyz:6969/announce",
    "udp://ep2020.ddns.net:6969/announce",
    "udp://ch3oh.ru:6969/announce",
    "udp://bubu.mapfactor.com:6969/announce",
    "udp://amigacity.xyz:6969/announce",
    "udp://admin.videoenpoche.info:6969/announce",
    "udp://9.rarbg.to:2920/announce",
    "http://tracker.openbittorrent.com:80/announce",
    "https://tracker.tamersunion.org:443/announce",
    "http://tracker.bt4g.com:2095/announce"
]

LANGUAGE_MAP = {
    "tamil": ["tamil", "tam"],
    "telugu": ["telugu", "tel"],
    "hindi": ["hindi", "hin"],
    "malayalam": ["malayalam", "mal"],
    "kannada": ["kannada", "kan"],
    "english": ["english", "eng"]
}

_COLLECTION_WORDS = {"collection", "complete", "trilogy", "anthology", "pack", "quadrilogy", "saga", "franchise"}
_EPISODE_RE = re.compile(r"\b(?:s(\d{1,2})\s*[._-]?\s*e(\d{1,3})|(\d{1,2})x(\d{2,3}))\b", re.IGNORECASE)
_SEASON_ONLY_RE = re.compile(r"\bseason\s+(\d{1,2})\b|\bs(\d{1,2})\b", re.IGNORECASE)

# Precompiled whole-word regexes for strict language detection
_LANG_WORD_PATTERNS: dict[str, re.Pattern] = {
    lang: re.compile(r"(?<![a-zA-Z0-9])(?:" + "|".join(re.escape(a) for a in aliases) + r")(?![a-zA-Z0-9])", re.IGNORECASE)
    for lang, aliases in LANGUAGE_MAP.items()
}
_MULTI_WORD_RE = re.compile(r"(?<![a-zA-Z0-9])(?:multi|dual)(?![a-zA-Z0-9])", re.IGNORECASE)


def parse_torrent_query(query: str) -> Reading:
    """
    Uses titles.parse_query() to cleanly split title, year, and language.
    Prefers the reading that extracts year and/or language while keeping a non-empty title.
    Example: 'kiss 2025 tamil' -> Reading(title='kiss', year=2025, language='tamil')
             'The English Patient' -> Reading(title='The English Patient', year=None, language=None)
    """
    cleaned = _EPISODE_RE.sub(" ", query or "")
    cleaned = re.sub(r"\bseason\s+\d{1,2}\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = " ".join(cleaned.split())
    readings = parse_query(cleaned)
    if not readings:
        return Reading(title=(query or "").strip())

    # Prefer reading extracting both year & language, then language/year, with non-empty title
    scored = [r for r in readings if r.title.strip()]
    if not scored:
        return readings[0]
    scored.sort(
        key=lambda r: (
            (1 if r.year else 0) + (1 if r.language else 0),
            1 if r.year else 0,
            1 if r.language else 0,
        ),
        reverse=True,
    )
    return scored[0]


def extract_episode_hint(query: str) -> tuple[int, int] | None:
    """Extracts (season, episode) from queries like 'Mirzapur S02E01' or 'Season 2'."""
    m = _EPISODE_RE.search(query or "")
    if m:
        s = int(m.group(1) or m.group(3))
        e = int(m.group(2) or m.group(4))
        return (s, e)
    ms = _SEASON_ONLY_RE.search(query or "")
    if ms:
        s = int(ms.group(1) or ms.group(2))
        return (s, 1)
    return None


def extract_language_and_title(query: str) -> tuple[str, str | None]:
    """
    Separates language keywords (and keeps clean title) using parse_torrent_query.
    Backwards-compatible wrapper for callers expecting (clean_title, language).
    """
    reading = parse_torrent_query(query)
    if reading.year:
        return f"{reading.title} {reading.year}".strip(), reading.language
    return reading.title or query.strip(), reading.language


def detect_audio_languages_strict(text: str) -> list[str]:
    """Whole-word audio language detection (prevents 'tam' matching 'stamp' or 'tel' matching 'hotel')."""
    if not text:
        return []
    found = []
    for lang, pat in _LANG_WORD_PATTERNS.items():
        if pat.search(text):
            found.append(lang)
    return found


def detect_audio_languages(title: str) -> str:
    """Detects audio languages present in release title and returns a clean display string."""
    strict = detect_audio_languages_strict(title)
    labels = [l.title() for l in strict]
    if not labels and any(k in (title or "").lower() for k in ("yts", "yify")):
        labels.append("English")
    if _MULTI_WORD_RE.search(title or ""):
        if not labels:
            return "Multi-Audio"
        if "Multi-Audio" not in labels:
            labels.insert(0, "Multi-Audio")
    return " + ".join(labels) if labels else "Original Audio"


def detect_resolution(title: str) -> str:
    lower = (title or "").lower()
    if any(k in lower for k in ["2160p", "4k", "uhd"]):
        return "2160p (4K)"
    if "1080p" in lower:
        return "1080p"
    if "720p" in lower:
        return "720p"
    if "480p" in lower:
        return "480p"
    if "hdrip" in lower:
        return "HDRip"
    if "webrip" in lower or "web-dl" in lower or "webdl" in lower:
        return "WEB-DL"
    return "HD"


def _quality_rank(quality: str) -> int:
    q = (quality or "").lower()
    if "2160p" in q or "4k" in q:
        return 4
    if "1080p" in q:
        return 3
    if "720p" in q:
        return 2
    if "web-dl" in q or "hdrip" in q:
        return 1
    return 0


def _make_seed_badge(seeds: int) -> str:
    if seeds >= 3:
        return f"⚡ {seeds} Seeds"
    if seeds > 0:
        return f"⚠️ {seeds} Seeds (Slow)"
    return "❌ 0 Seeds (Dead)"


def _parse_year_value(raw) -> int | None:
    if raw is None:
        return None
    m = re.search(r"(\d{4})", str(raw))
    if not m:
        return None
    yr = int(m.group(1))
    return yr if 1888 <= yr <= 2100 else None


# ---------------------------------------------------------------------------
# Multi-source movie resolver: TMDB (if key set) + Cinemeta + IMDb fallback
# ---------------------------------------------------------------------------

def _search_cinemeta(title: str, year: int | None = None, media_type: str = "movie") -> list[dict]:
    """Queries Stremio Cinemeta catalog (free, no key, strong regional coverage)."""
    results: list[dict] = []
    queries = []
    if year:
        queries.append(f"{title} {year}")
    queries.append(title)
    seen_ids = set()
    url_tpl = CINEMETA_SERIES_SEARCH_URL if media_type == "series" else CINEMETA_MOVIE_SEARCH_URL

    for q in queries:
        try:
            url = url_tpl.format(query=urllib.parse.quote(q))
            resp = requests.get(url, headers=HTTP_HEADERS, timeout=4)
            if resp.status_code != 200:
                continue
            for item in resp.json().get("metas", []):
                imdb_id = item.get("imdb_id") or item.get("id") or ""
                if not str(imdb_id).startswith("tt") or imdb_id in seen_ids:
                    continue
                seen_ids.add(imdb_id)
                results.append({
                    "id": imdb_id,
                    "title": (item.get("name") or "").strip(),
                    "original_title": "",
                    "year": _parse_year_value(item.get("releaseInfo") or item.get("year")),
                    "language": None,
                    "type": "series" if item.get("type") == "series" else "movie",
                    "poster": item.get("poster"),
                    "source": "Cinemeta",
                })
        except Exception as e:
            logger.debug(f"Cinemeta lookup failed for {q!r}: {type(e).__name__}")
        # Stop early once we found an exact title + year match
        if year and any(title_key(r["title"]) == title_key(title) and r["year"] == year for r in results):
            break
    return results


def _search_tmdb_sync(title: str, year: int | None = None) -> list[dict]:
    """Optional TMDB lookup with original language & IMDb ID resolution."""
    if not config.TMDB_API_KEY:
        return []
    params = {"query": title, "include_adult": "false"}
    if year:
        params["primary_release_year"] = str(year)
    headers = {"Accept": "application/json", **HTTP_HEADERS}
    if config.TMDB_API_KEY.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {config.TMDB_API_KEY}"
    else:
        params["api_key"] = config.TMDB_API_KEY

    items = []
    try:
        resp = requests.get(TMDB_MOVIE_SEARCH_URL, params=params, headers=headers, timeout=4)
        if resp.status_code != 200:
            return []
        raw_results = resp.json().get("results", [])[:8]
    except Exception as e:
        logger.debug(f"TMDB lookup failed: {type(e).__name__}")
        return []

    def _fetch_ext(entry: dict) -> dict | None:
        tmdb_id = entry.get("id")
        if not tmdb_id:
            return None
        try:
            ext_params = {} if config.TMDB_API_KEY.startswith("eyJ") else {"api_key": config.TMDB_API_KEY}
            r2 = requests.get(TMDB_EXT_IDS_URL.format(tmdb_id=tmdb_id), params=ext_params, headers=headers, timeout=3)
            imdb_id = r2.json().get("imdb_id") if r2.status_code == 200 else None
        except Exception:
            imdb_id = None
        if not imdb_id or not str(imdb_id).startswith("tt"):
            return None
        poster_path = entry.get("poster_path")
        return {
            "id": imdb_id,
            "title": (entry.get("title") or "").strip(),
            "original_title": (entry.get("original_title") or "").strip(),
            "year": _parse_year_value(entry.get("release_date")),
            "language": language_name(entry.get("original_language")),
            "type": "movie",
            "poster": f"https://image.tmdb.org/t/p/w342{poster_path}" if poster_path else None,
            "source": "TMDB",
        }

    with ThreadPoolExecutor(max_workers=4) as pool:
        for res in pool.map(_fetch_ext, raw_results):
            if res:
                items.append(res)
    return items


def _search_imdb_suggestions(title: str, year: int | None = None) -> list[dict]:
    """Fallback lookup using IMDb open suggestions endpoint."""
    if not title or len(title.strip()) < 2:
        return []
    clean = title.strip()
    first_char = clean[0].lower() if clean[0].isalnum() else "a"
    slug = clean.lower().replace(" ", "_")
    url = f"https://v3.sg.media-imdb.com/suggestion/{first_char}/{urllib.parse.quote(slug)}.json"
    results = []
    try:
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=3)
        if resp.status_code == 200:
            for x in resp.json().get("d", []):
                imdb_id = str(x.get("id") or "")
                if not imdb_id.startswith("tt"):
                    continue
                q_type = (x.get("q") or "").lower()
                if q_type and q_type not in ("feature", "tv series", "movie", "tv movie", "tv mini series", "video"):
                    continue
                results.append({
                    "id": imdb_id,
                    "title": (x.get("l") or "").strip(),
                    "original_title": "",
                    "year": _parse_year_value(x.get("y")),
                    "language": None,
                    "type": "series" if "series" in q_type else "movie",
                    "poster": (x.get("i") or {}).get("imageUrl") if isinstance(x.get("i"), dict) else None,
                    "source": "IMDb",
                })
    except Exception:
        pass
    return results


def resolve_movies(
    title: str,
    year: int | None = None,
    language: str | None = None,
    media_type: str = "movie",
    limit: int = 6,
) -> list[dict]:
    """
    Resolves candidate movies/series using TMDB (when configured) + Stremio Cinemeta
    + IMDb suggestions fallback, ranked by exact title, year, and original language.
    """
    clean_title = (title or "").strip()
    if len(clean_title) < 2:
        return []

    target_key = title_key(clean_title)
    by_id: dict[str, dict] = {}

    def _merge(cand: dict):
        cid = cand["id"]
        if cid not in by_id:
            by_id[cid] = cand
            return
        existing = by_id[cid]
        # Prefer richer TMDB metadata (original language, poster, original_title)
        if not existing.get("language") and cand.get("language"):
            existing["language"] = cand["language"]
        if not existing.get("original_title") and cand.get("original_title"):
            existing["original_title"] = cand["original_title"]
        if not existing.get("poster") and cand.get("poster"):
            existing["poster"] = cand["poster"]
        if not existing.get("year") and cand.get("year"):
            existing["year"] = cand["year"]
        if cand.get("source") == "TMDB":
            existing["source"] = "TMDB"

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(_search_cinemeta, clean_title, year, media_type)]
        if config.TMDB_API_KEY and media_type == "movie":
            futures.append(pool.submit(_search_tmdb_sync, clean_title, year))
        futures.append(pool.submit(_search_imdb_suggestions, clean_title, year))
        for fut in as_completed(futures):
            try:
                for cand in fut.result() or []:
                    _merge(cand)
            except Exception:
                pass

    candidates = list(by_id.values())
    if not candidates:
        return []

    target_tokens = set(target_key.split())

    def _cand_score(c: dict) -> tuple:
        c_keys = [title_key(c["title"])]
        if c.get("original_title"):
            c_keys.append(title_key(c["original_title"]))
        exact_title = 1 if target_key in c_keys else 0
        c_tokens = set(" ".join(c_keys).split())
        all_tokens_present = 1 if (target_tokens and target_tokens.issubset(c_tokens)) else 0
        c_year = c.get("year")
        if year:
            year_rank = 2 if c_year == year else (1 if (c_year and abs(c_year - year) <= 1) else 0)
        else:
            year_rank = 1 if c_year else 0
        lang_rank = 1 if (language and c.get("language") == language) else 0
        tmdb_bonus = 1 if c.get("source") == "TMDB" else 0
        # Penalize titles with far more extra words when exact match exists
        length_closeness = -abs(len(title_key(c["title"]).split()) - len(target_tokens))
        return (exact_title, year_rank, lang_rank, all_tokens_present, tmdb_bonus, length_closeness, c_year or 0)

    candidates.sort(key=_cand_score, reverse=True)

    # Keep strong candidates: prefer exact title matches when year is specified
    exact_filtered = []
    token_filtered = []
    for c in candidates:
        c_key = title_key(c["title"])
        orig_key = title_key(c.get("original_title") or "")
        is_exact = target_key in (c_key, orig_key)
        tokens_ok = bool(target_tokens) and target_tokens.issubset(set((c_key + " " + orig_key).split()))
        year_ok = (not year) or (c.get("year") is not None and abs(c["year"] - year) <= 1)
        if is_exact and year_ok:
            exact_filtered.append(c)
        elif tokens_ok and year_ok:
            token_filtered.append(c)

    if exact_filtered and year:
        filtered = exact_filtered
    elif exact_filtered or token_filtered:
        filtered = exact_filtered + token_filtered
    else:
        # Fall back to exact title matches ignoring year
        filtered = [c for c in candidates if target_key in (title_key(c["title"]), title_key(c.get("original_title") or ""))]
    if not filtered:
        filtered = candidates[:limit]

    return filtered[:limit]


@functools.lru_cache(maxsize=512)
def get_imdb_meta(query: str) -> dict | None:
    """
    Returns the single best resolved movie metadata dict {'id', 'title', 'year', ...}.
    Uses parse_torrent_query + resolve_movies (TMDB/Cinemeta/IMDb).
    """
    reading = parse_torrent_query(query)
    if not reading.title or len(reading.title.strip()) < 2:
        return None
    matches = resolve_movies(reading.title, reading.year, reading.language, limit=1)
    return matches[0] if matches else None


@functools.lru_cache(maxsize=512)
def get_imdb_suggestion(query: str) -> str | None:
    """Returns a suggested canonical title only if it differs from the user's typed title."""
    reading = parse_torrent_query(query)
    meta = get_imdb_meta(query)
    if not meta:
        return None
    suggested = meta.get("title")
    if suggested and title_key(suggested) != title_key(reading.title):
        return suggested
    return None


def get_cached_torrent(info_hash: str) -> dict | None:
    """Retrieves a cached torrent release by info hash"""
    return TORRENT_CACHE.get(info_hash.upper())


def cache_torrent(item: dict) -> None:
    """Stores a torrent release dict in TORRENT_CACHE keyed by uppercase hash."""
    info_hash = (item.get("hash") or "").upper()
    if info_hash:
        TORRENT_CACHE[info_hash] = item


def extract_magnets(text: str) -> list[str]:
    """Extracts unique magnet URIs from arbitrary pasted text."""
    if not text:
        return []
    found = []
    seen = set()
    for match in MAGNET_REGEX.findall(text):
        cleaned = match.rstrip(").,;!?]}]")
        if cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)
    return found


def enrich_magnet(magnet: str) -> str:
    """Appends missing STANDARD_TRACKERS to a magnet URI without duplicating existing ones."""
    if not magnet or not magnet.lower().startswith("magnet:?"):
        return magnet
    query_str = magnet.split("?", 1)[1]
    existing_params = urllib.parse.parse_qsl(query_str, keep_blank_values=True)
    existing_trackers = {v.strip().lower() for k, v in existing_params if k == "tr"}
    extra_parts = []
    for tr in STANDARD_TRACKERS:
        if tr.strip().lower() not in existing_trackers:
            extra_parts.append(f"tr={urllib.parse.quote(tr, safe='')}")
    if not extra_parts:
        return magnet
    sep = "&" if query_str and not query_str.endswith("&") else ""
    return f"{magnet}{sep}{'&'.join(extra_parts)}"


def parse_magnet(magnet: str) -> dict | None:
    """
    Parses a magnet URI (40-char hex or 32-char base32 btih), normalizes its hash
    to uppercase hex, extracts display name & trackers, and appends standard trackers.
    """
    if not magnet or not magnet.lower().startswith("magnet:?"):
        return None
    query_str = magnet.split("?", 1)[1]
    params = urllib.parse.parse_qs(query_str, keep_blank_values=True)

    xt_values = params.get("xt", [])
    raw_hash = ""
    for xt in xt_values:
        m = re.match(r"urn:btih:([a-zA-Z0-9]+)", xt.strip(), re.IGNORECASE)
        if m:
            raw_hash = m.group(1).strip()
            break

    if not raw_hash:
        return None

    info_hash = raw_hash.upper()
    if len(raw_hash) == 32:
        try:
            info_hash = base64.b32decode(raw_hash.upper()).hex().upper()
        except Exception:
            info_hash = raw_hash.upper()

    dn_list = params.get("dn", [])
    title = urllib.parse.unquote_plus(dn_list[0]).strip() if dn_list and dn_list[0].strip() else f"Magnet {info_hash[:10]}"
    trackers = params.get("tr", [])
    enriched = enrich_magnet(magnet)

    return {
        "hash": info_hash,
        "title": title,
        "magnet": enriched,
        "trackers": trackers,
        "size": "Detecting...",
        "seeds": 0,
        "languages": detect_audio_languages(title),
        "quality": detect_resolution(title),
        "source": "Direct Magnet"
    }


def _bdecode_next(data: bytes, idx: int):
    """Minimal bencode decoder that also tracks raw byte spans for exact info-hash calculation."""
    token = data[idx:idx + 1]
    if token == b"i":
        end = data.index(b"e", idx + 1)
        return int(data[idx + 1:end]), end + 1
    if token == b"l":
        idx += 1
        items = []
        while data[idx:idx + 1] != b"e":
            val, idx = _bdecode_next(data, idx)
            items.append(val)
        return items, idx + 1
    if token == b"d":
        idx += 1
        mapping = {}
        while data[idx:idx + 1] != b"e":
            key_raw, idx = _bdecode_next(data, idx)
            val_start = idx
            val, idx = _bdecode_next(data, idx)
            if isinstance(key_raw, bytes):
                key = key_raw.decode("utf-8", errors="replace")
            else:
                key = str(key_raw)
            mapping[key] = (val, val_start, idx)
        return mapping, idx + 1
    colon = data.index(b":", idx)
    length = int(data[idx:colon])
    start = colon + 1
    end = start + length
    if end > len(data):
        raise ValueError("Truncated bencode string")
    return data[start:end], end


def parse_torrent_file(file_path: str) -> dict | None:
    """
    Parses a .torrent file using pure-Python bencode decoding to extract its exact
    SHA-1 info_hash, display name, total payload size, trackers, and enriched magnet URI.
    """
    try:
        with open(file_path, "rb") as f:
            raw_data = f.read()
        root, _ = _bdecode_next(raw_data, 0)
        if not isinstance(root, dict) or "info" not in root:
            return None

        info_dict, info_start, info_end = root["info"]
        if not isinstance(info_dict, dict):
            return None

        info_hash = hashlib.sha1(raw_data[info_start:info_end]).hexdigest().upper()

        name_entry = info_dict.get("name.utf-8") or info_dict.get("name")
        if name_entry and isinstance(name_entry[0], bytes):
            title = name_entry[0].decode("utf-8", errors="replace").strip()
        else:
            title = os.path.splitext(os.path.basename(file_path))[0]

        total_bytes = 0
        if "length" in info_dict and isinstance(info_dict["length"][0], int):
            total_bytes = info_dict["length"][0]
        elif "files" in info_dict and isinstance(info_dict["files"][0], list):
            for entry in info_dict["files"][0]:
                if isinstance(entry, dict) and "length" in entry and isinstance(entry["length"][0], int):
                    total_bytes += entry["length"][0]

        trackers: list[str] = []
        seen_tr = set()
        if "announce" in root and isinstance(root["announce"][0], bytes):
            tr = root["announce"][0].decode("utf-8", errors="replace").strip()
            if tr and tr.lower() not in seen_tr:
                seen_tr.add(tr.lower())
                trackers.append(tr)
        if "announce-list" in root and isinstance(root["announce-list"][0], list):
            for tier in root["announce-list"][0]:
                if isinstance(tier, list):
                    for item in tier:
                        if isinstance(item, bytes):
                            tr = item.decode("utf-8", errors="replace").strip()
                            if tr and tr.lower() not in seen_tr:
                                seen_tr.add(tr.lower())
                                trackers.append(tr)

        parts = [f"xt=urn:btih:{info_hash}", f"dn={urllib.parse.quote_plus(title)}"]
        for tr in trackers:
            parts.append(f"tr={urllib.parse.quote(tr, safe='')}")
        base_magnet = f"magnet:?{'&'.join(parts)}"
        enriched_magnet = enrich_magnet(base_magnet)

        return {
            "hash": info_hash,
            "title": title,
            "magnet": enriched_magnet,
            "trackers": trackers,
            "size": format_size(total_bytes) if total_bytes > 0 else "Detecting...",
            "seeds": 0,
            "languages": detect_audio_languages(title),
            "quality": detect_resolution(title),
            "source": ".torrent File"
        }
    except Exception:
        return None


def build_magnet(info_hash: str, display_name: str) -> str:
    """Constructs a standard magnet URI with announce trackers (keeps urn:btih: unencoded)."""
    parts = [f"xt=urn:btih:{info_hash}", f"dn={urllib.parse.quote_plus(display_name)}"]
    for tr in STANDARD_TRACKERS:
        parts.append(f"tr={urllib.parse.quote(tr, safe='')}")
    return f"magnet:?{'&'.join(parts)}"


# ---------------------------------------------------------------------------
# Strict relevance scoring & filtering
# ---------------------------------------------------------------------------

def score_torrent_candidate(
    item: dict,
    target_title: str,
    target_year: int | None = None,
    requested_lang: str | None = None,
    extra_title_keys: list[str] | None = None,
) -> dict:
    """
    Scores a torrent release against the target movie title, year, and language.
    Uses whole-word language matching (never treats bare MULTI/DUAL as matching Tamil)
    and rejects unrelated collections / wrong titles.
    """
    name = item.get("title") or ""
    raw_haystack = item.get("_raw_haystack") or name
    parsed = parse_file_name(name)
    rel_key = title_key(parsed["title"])
    rel_tokens = rel_key.split()
    rel_token_set = set(rel_tokens)

    # Reject obvious unrelated franchise/collection packs unless the query asked for one
    query_key = title_key(target_title)
    query_tokens = query_key.split()
    query_set = set(query_tokens)
    all_name_tokens = set(title_key(name).split())

    accepted_keys = [query_key] if query_key else []
    for k in (extra_title_keys or []):
        if k and k not in accepted_keys:
            accepted_keys.append(k)

    # Best title match across canonical and alternate/original titles
    title_score = 0
    for ak in accepted_keys:
        ak_tokens = ak.split()
        ak_set = set(ak_tokens)
        if not ak_set:
            continue
        if rel_key == ak:
            title_score = max(title_score, 3)
        elif ak_set.issubset(rel_token_set):
            extra_words = len(rel_token_set) - len(ak_set)
            # Strip trailing site prefixes or language words from extra count
            lang_words = set()
            for aliases in LANGUAGE_MAP.values():
                lang_words.update(aliases)
            meaningful_extras = [t for t in rel_tokens if t not in ak_set and t not in lang_words]
            if len(meaningful_extras) <= 1:
                title_score = max(title_score, 2)
            elif len(ak_tokens) >= 2:
                title_score = max(title_score, 1)
            else:
                # Single-word title with many extra words (e.g. "Kiss of the Spider Woman" for "Kiss")
                title_score = max(title_score, 1)
        elif ak_set.issubset(all_name_tokens) and len(ak_tokens) >= 2:
            title_score = max(title_score, 1)

    # Reject collection packs unless requested
    if title_score < 3 and not (query_set & _COLLECTION_WORDS):
        if all_name_tokens & _COLLECTION_WORDS:
            title_score = 0

    # Year match
    rel_year = parsed.get("year")
    if target_year:
        if rel_year == target_year:
            year_match = 2
        elif rel_year is not None and abs(rel_year - target_year) <= 1:
            year_match = 1
        elif rel_year is None:
            year_match = 0
        else:
            year_match = -1
    else:
        year_match = 0

    # Strict whole-word language match (bare MULTI/DUAL never counts as Tamil/Hindi/etc.)
    found_langs = detect_audio_languages_strict(raw_haystack)
    if requested_lang:
        has_requested_lang = requested_lang in found_langs
        lang_rank = 2 if has_requested_lang else 0
    else:
        has_requested_lang = False
        lang_rank = 1

    # Match confidence badge
    if title_score == 3 and (not target_year or year_match >= 1) and (not requested_lang or has_requested_lang):
        match_badge = "✅ Exact"
    elif title_score >= 2 and (not target_year or year_match >= 0):
        match_badge = "🔹 Match"
    else:
        match_badge = "⚠️ Close"

    out = dict(item)
    out.pop("_raw_haystack", None)
    out["has_requested_lang"] = has_requested_lang
    out["title_score"] = title_score
    out["year_match"] = year_match
    out["lang_rank"] = lang_rank
    out["match_badge"] = match_badge
    out["rel_year"] = rel_year
    return out


# ---------------------------------------------------------------------------
# Individual indexer fetchers (run concurrently)
# ---------------------------------------------------------------------------

def search_torrentio(
    imdb_id: str,
    requested_lang: str | None = None,
    media_type: str = "movie",
    episode: tuple[int, int] | None = None,
) -> list[dict]:
    """Queries Torrentio Stream Aggregator for a verified IMDb ID."""
    results = []
    if episode or media_type == "series":
        s_num, e_num = episode or (1, 1)
        endpoints = [f"https://torrentio.strem.fun/stream/series/{imdb_id}:{s_num}:{e_num}.json"]
    else:
        endpoints = [
            f"https://torrentio.strem.fun/stream/movie/{imdb_id}.json",
            f"https://torrentio.strem.fun/stream/series/{imdb_id}:1:1.json",
        ]

    for url in endpoints:
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=5)
        if resp.status_code != 200:
            continue
        streams = resp.json().get("streams", [])
        if not streams:
            continue

        for s in streams:
            info_hash = (s.get("infoHash") or "").upper()
            if not info_hash or len(info_hash) != 40:
                continue

            raw_title = s.get("title", "")
            lines = [l.strip() for l in raw_title.split("\n") if l.strip()]
            name = lines[0] if lines else f"Release {info_hash[:8]}"

            seed_m = re.search(r"[👤👥]\s*(\d+)", raw_title)
            seeds = int(seed_m.group(1)) if seed_m else 0

            size_m = re.search(r"💾\s*([\d\.]+\s*[GMK]B)", raw_title, re.IGNORECASE)
            size_str = size_m.group(1).upper() if size_m else "N/A"

            src_m = re.search(r"⚙️\s*([^\n]+)", raw_title)
            source_tag = src_m.group(1).strip() if src_m else "Torrentio"

            # Strict whole-word language matching across stream metadata
            combined = f"{name} {raw_title}"
            has_requested_lang = (requested_lang in detect_audio_languages_strict(combined)) if requested_lang else False

            results.append({
                "title": name,
                "quality": detect_resolution(name),
                "languages": detect_audio_languages(combined),
                "size": size_str,
                "seeds": seeds,
                "seed_badge": _make_seed_badge(seeds),
                "magnet": build_magnet(info_hash, name),
                "hash": info_hash,
                "has_requested_lang": has_requested_lang,
                "source": f"Torrentio ({source_tag})",
                "_raw_haystack": combined,
            })

        if results:
            break

    return results


def _fetch_apibay(queries: list[str], requested_lang: str | None = None) -> list[dict]:
    results = []
    seen = set()
    for q in queries:
        resp = requests.get(APIBAY_API_URL, params={"q": q, "cat": "200"}, headers=HTTP_HEADERS, timeout=6)
        if resp.status_code != 200:
            continue
        items = resp.json()
        if not isinstance(items, list):
            continue
        for item in items:
            info_hash = (item.get("info_hash") or "").upper()
            name = item.get("name", "Unknown Release")
            if not info_hash or info_hash in seen or name == "No results returned":
                continue
            seen.add(info_hash)
            try:
                seeds = int(item.get("seeders", 0))
            except (ValueError, TypeError):
                seeds = 0
            try:
                size_str = format_size(int(item.get("size", 0)))
            except (ValueError, TypeError):
                size_str = "N/A"
            has_lang = (requested_lang in detect_audio_languages_strict(name)) if requested_lang else False
            results.append({
                "title": name,
                "quality": detect_resolution(name),
                "languages": detect_audio_languages(name),
                "size": size_str,
                "seeds": seeds,
                "seed_badge": _make_seed_badge(seeds),
                "magnet": build_magnet(info_hash, name),
                "hash": info_hash,
                "has_requested_lang": has_lang,
                "source": "Apibay",
                "_raw_haystack": name,
            })
    return results


def _fetch_bitsearch(queries: list[str], requested_lang: str | None = None) -> list[dict]:
    results = []
    seen = set()
    for q in queries:
        resp = requests.get(BITSEARCH_API_URL, params={"q": q, "page": 1}, headers=HTTP_HEADERS, timeout=5)
        if resp.status_code != 200:
            continue
        items = resp.json().get("results", [])
        for item in items:
            info_hash = (item.get("infohash") or "").upper()
            if not info_hash or info_hash in seen:
                continue
            seen.add(info_hash)
            try:
                seeds = int(item.get("seeders", 0))
            except (ValueError, TypeError):
                seeds = 0
            name = item.get("title", "Unknown Release")
            try:
                size_str = format_size(int(item.get("size", 0)))
            except (ValueError, TypeError):
                size_str = "N/A"
            has_lang = (requested_lang in detect_audio_languages_strict(name)) if requested_lang else False
            results.append({
                "title": name,
                "quality": detect_resolution(name),
                "languages": detect_audio_languages(name),
                "size": size_str,
                "seeds": seeds,
                "seed_badge": _make_seed_badge(seeds),
                "magnet": build_magnet(info_hash, name),
                "hash": info_hash,
                "has_requested_lang": has_lang,
                "source": "BitSearch",
                "_raw_haystack": name,
            })
    return results


def _fetch_yts(title: str, year: int | None = None, requested_lang: str | None = None) -> list[dict]:
    # YTS indexes English/Hollywood movies only
    if requested_lang and requested_lang != "english":
        return []
    term = f"{title} {year}".strip() if year else title
    resp = requests.get(YTS_API_URL, params={"query_term": term, "limit": 20, "sort_by": "seeds"}, headers=HTTP_HEADERS, timeout=4)
    if resp.status_code != 200:
        return []
    results = []
    seen = set()
    movies = resp.json().get("data", {}).get("movies", []) or []
    for movie in movies:
        m_title = movie.get("title") or ""
        m_year = movie.get("year")
        for torrent in movie.get("torrents", []):
            thash = (torrent.get("hash") or "").upper()
            if not thash or thash in seen:
                continue
            seen.add(thash)
            quality = torrent.get("quality", "720p")
            seeds = int(torrent.get("seeds", 0) or 0)
            full_title = f"{m_title} ({m_year}) [{quality}] [YTS.MX]"
            results.append({
                "title": full_title,
                "quality": quality,
                "languages": "English",
                "size": torrent.get("size", "N/A"),
                "seeds": seeds,
                "seed_badge": _make_seed_badge(seeds),
                "magnet": build_magnet(thash, full_title),
                "hash": thash,
                "has_requested_lang": (requested_lang == "english"),
                "source": "YTS",
                "_raw_haystack": full_title,
            })
    return results


def filter_and_rank_torrents(
    raw_items: list[dict],
    target_title: str,
    target_year: int | None = None,
    requested_lang: str | None = None,
    extra_title_keys: list[str] | None = None,
    limit: int = 35,
) -> tuple[list[dict], dict]:
    """
    Deduplicates, filters out unrelated movies/packs, scores by title/year/language/seeds,
    and returns (ranked_results, stats_dict).
    """
    seen_hashes = set()
    scored: list[dict] = []
    dropped = 0

    for raw in raw_items:
        h = (raw.get("hash") or "").upper()
        if not h or h in seen_hashes:
            continue
        seen_hashes.add(h)
        s = score_torrent_candidate(
            raw,
            target_title=target_title,
            target_year=target_year,
            requested_lang=requested_lang,
            extra_title_keys=extra_title_keys,
        )
        if s["title_score"] <= 0:
            dropped += 1
            continue
        scored.append(s)

    # If exact/tight matches exist, drop loose partial matches so unrelated titles don't pollute results
    strong = [x for x in scored if x["title_score"] >= 2]
    if strong:
        dropped += len(scored) - len(strong)
        final_pool = strong
    else:
        final_pool = scored

    # Sort: title closeness, exact language match, year accuracy, alive seeds, seed count, quality
    def _sort_key(x: dict) -> tuple:
        return (
            1 if x["title_score"] >= 2 else 0,
            x["lang_rank"],
            x["year_match"],
            1 if x.get("seeds", 0) > 0 else 0,
            x["title_score"],
            x.get("seeds", 0),
            _quality_rank(x.get("quality", "")),
        )

    final_pool.sort(key=_sort_key, reverse=True)
    final_results = final_pool[:limit]

    notes = []
    if final_results:
        if not strong:
            notes.append("No exact title match found — showing closest matches.")
        if target_year and not any(x["year_match"] >= 1 for x in final_results):
            notes.append(f"No {target_year} release found — showing other years.")
        if requested_lang and not any(x["has_requested_lang"] for x in final_results):
            notes.append(f"No {requested_lang.title()} release found — showing other languages.")

    return final_results, {
        "dropped_unrelated": dropped,
        "note": " ".join(notes),
    }


def search_torrents_detailed(
    query: str,
    limit: int = 35,
    imdb_id: str | None = None,
    target_title: str | None = None,
    target_year: int | None = None,
    requested_lang: str | None = None,
    media_type: str = "movie",
    extra_title_keys: list[str] | None = None,
) -> dict:
    """
    Concurrent multi-engine torrent search with smart parsing, strict relevance filtering,
    short TTL caching, and per-source health status.
    """
    t0 = time.time()
    reading = parse_torrent_query(query)
    episode = extract_episode_hint(query)
    if episode and media_type == "movie":
        media_type = "series"

    title = (target_title or reading.title or query).strip()
    year = None if target_year == 0 else (target_year if target_year is not None else reading.year)
    lang = None if requested_lang == "" else (requested_lang if requested_lang is not None else reading.language)

    cache_key = (
        title_key(title),
        year,
        lang,
        imdb_id or "",
        media_type,
        episode,
        limit,
    )
    cached = _SEARCH_TTL_CACHE.get(cache_key)
    if cached and (time.time() - cached[0]) < _SEARCH_TTL_SECONDS:
        return cached[1]

    # Resolve IMDb ID if not explicitly passed (pass imdb_id="" to skip lookup)
    resolved_meta = None
    if imdb_id is None:
        candidates = resolve_movies(title, year, lang, media_type=media_type, limit=1)
        if candidates:
            resolved_meta = candidates[0]
            imdb_id = resolved_meta["id"]
            if not extra_title_keys and resolved_meta.get("original_title"):
                extra_title_keys = [title_key(resolved_meta["original_title"])]

    # Build targeted query variants so regional releases are actually returned by text indexers
    text_queries: list[str] = []
    if lang and year:
        text_queries.append(f"{title} {year} {lang}")
        text_queries.append(f"{title} {lang}")
    elif lang:
        text_queries.append(f"{title} {lang}")
    elif year:
        text_queries.append(f"{title} {year}")
    else:
        text_queries.append(title)

    raw_items: list[dict] = []
    sources: dict[str, str] = {}

    jobs = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        if imdb_id:
            jobs[pool.submit(search_torrentio, imdb_id, lang, media_type, episode)] = "Torrentio"
        jobs[pool.submit(_fetch_apibay, text_queries, lang)] = "Apibay"
        jobs[pool.submit(_fetch_bitsearch, text_queries, lang)] = "BitSearch"
        if not (lang and lang != "english"):
            jobs[pool.submit(_fetch_yts, title, year, lang)] = "YTS"

        for fut in as_completed(jobs):
            src_name = jobs[fut]
            try:
                items = fut.result() or []
                raw_items.extend(items)
                sources[src_name] = f"ok ({len(items)})"
            except requests.Timeout:
                sources[src_name] = "timeout"
            except Exception as e:
                sources[src_name] = f"error ({type(e).__name__})"

    final_results, stats = filter_and_rank_torrents(
        raw_items=raw_items,
        target_title=title,
        target_year=year,
        requested_lang=lang,
        extra_title_keys=extra_title_keys,
        limit=limit,
    )

    for item in final_results:
        TORRENT_CACHE[item["hash"]] = item

    payload = {
        "results": final_results,
        "query": query,
        "title": title,
        "year": year,
        "language": lang,
        "imdb_id": imdb_id,
        "media_type": media_type,
        "note": stats["note"],
        "dropped_unrelated": stats["dropped_unrelated"],
        "sources": sources,
        "elapsed_s": round(time.time() - t0, 1),
    }

    if len(_SEARCH_TTL_CACHE) >= _SEARCH_CACHE_LIMIT:
        _SEARCH_TTL_CACHE.pop(next(iter(_SEARCH_TTL_CACHE)))
    _SEARCH_TTL_CACHE[cache_key] = (time.time(), payload)

    return payload


def search_torrents(query: str, limit: int = 35) -> list[dict]:
    """Backwards-compatible wrapper returning the ranked list of torrent dicts."""
    return search_torrents_detailed(query, limit=limit)["results"]


def format_sources_footer(sources: dict[str, str], elapsed_s: float | None = None, dropped: int = 0) -> str:
    """Formats a compact one-line source health & filtering summary."""
    parts = []
    for name, status in (sources or {}).items():
        if status.startswith("ok"):
            parts.append(f"{name} {status.replace('ok ', '')}")
        elif status == "timeout":
            parts.append(f"{name} ⏱")
        else:
            parts.append(f"{name} ⚠")
    summary = " • ".join(parts) if parts else "None"
    extras = []
    if dropped:
        extras.append(f"{dropped} unrelated hidden")
    if elapsed_s is not None:
        extras.append(f"{elapsed_s:.1f}s")
    tail = f" ({', '.join(extras)})" if extras else ""
    return f"📡 *Sources:* {summary}{tail}"


def download_torrent_file(torrent_source: str, download_dir: str = "downloads") -> str:
    os.makedirs(download_dir, exist_ok=True)
    aria2_path = shutil.which("aria2c")
    if not aria2_path:
        raise RuntimeError("aria2c executable is not installed or not in system PATH.")

    cmd = [
        "aria2c",
        "--seed-time=0",
        "--bt-stop-timeout=120",
        "--max-connection-per-server=8",
        "--split=8",
        "--min-split-size=1M",
        "--dir", download_dir,
        torrent_source
    ]

    print(f"[+] Starting aria2c download for: {torrent_source[:60]}...")
    process = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if process.returncode != 0:
        raise RuntimeError(f"aria2c download failed: {process.stderr.decode()[:200]}")

    largest_file = None
    max_size = 0
    for root, _, files in os.walk(download_dir):
        for f in files:
            full_path = os.path.join(root, f)
            size = os.path.getsize(full_path)
            if f.lower().endswith((".mp4", ".mkv", ".avi", ".webm", ".ts", ".m4v")) and size > max_size:
                max_size = size
                largest_file = full_path

    if not largest_file:
        raise FileNotFoundError("Download completed but no valid video file found.")

    return largest_file
