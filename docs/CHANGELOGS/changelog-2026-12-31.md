# Changelog: 31 December 2026

Three updates to library search, streaming and playback. They cover everything after `dc14a52`.

| Commit | Update |
| :--- | :--- |
| `a8e1d69` | Find vault files by title, year and language |
| `5715b7c` | Fix seeking and `HEAD` requests, and reduce buffering |
| `c1ab963` | Web player with resume, media folder and safe splitting |

Torrent search is unchanged.

## Upgrading

1. Pull `main` and restart the bot. There are no new Python packages. The database indexes, and titles for files already in the vault, are added at startup.
2. Optionally add the new settings below to `.env`, then restart again.
3. Send `/refresh` once. It checks files one at a time, so a large vault takes a while.

### New settings

All three are optional.

| Setting | Default | What it does |
| :--- | :--- | :--- |
| `TMDB_API_KEY` | empty | TMDB key or access token, used to identify films. Free for non-commercial use. |
| `STREAM_READ_AHEAD` | `3` | Chunks of 1 MB fetched from Telegram at once per stream, from 1 to 8. Each stream uses about this many MB of memory. |
| `MEDIA_DIR` | empty | Folder on the server with your own videos, streamed whole at any size. |

### New commands

| Command | What it does |
| :--- | :--- |
| `/refresh` | Scans the media folder, then reads audio languages and TMDB details for files that lack them. |
| `/continue` | Lists videos you started in the web player and have not finished. |
| `/history` | Lists what you have played in the web player, most recent first. |

## Library search

### Added
- Search by title with a year, a language or both, in either order: `Title 2023 tamil`.
- Results are ordered by title match, then year, language, resolution and size.
- Audio languages are read from the file's own audio tracks with `ffprobe`. The file name, then the film's original language, are used when that is not possible.
- TMDB identifies films, so a search by an alternative title can find them.
- When several films in the vault share a title, the bot asks which one you mean, with posters when TMDB has them.
- Misspelt titles find the closest match.
- A note explains when the year or language you asked for is not in the vault.
- Files forwarded to the bot are identified automatically.

### Fixed
- Language words inside a title are kept. `The English Patient` was searched as `The Patient`, and `Hindi Medium` as `Medium`.
- Languages are matched as whole words. `Grand Hotel` was tagged Telugu, and `The Thing` Hindi.

## Streaming

### Added
- The next chunks are downloaded from Telegram while the current one is being sent.
- A failed chunk is tried again. If it still fails, the player gets an error or a disconnect instead of waiting forever.

### Fixed
- Requests for the end of a file (`bytes=-500`) work. Some players need them to open or seek.
- A range past the end of a file returns `416` instead of a broken response.
- `HEAD` requests no longer download video from Telegram.
- Paused players no longer block other viewers. Each stream used to hold one of four download slots until it ended.
- Looking up a file no longer scans the whole collection.

### Measured
Measured with a simulated Telegram that takes 150 ms per 1 MB chunk, so real speeds will differ.

| | Before | After |
| :--- | :--- | :--- |
| Download speed | 6 MB/s | 17 MB/s |
| Fifth viewer while four are paused | No data after 8 seconds | Starts in 0.17 seconds |

## Playback and reliability

### Added
- **Web player.** Files opened from vault search or forwarded to the bot come with a *Watch in browser* link that remembers where you stopped. Each person gets their own link.
- **Subtitles.** Send the bot a `.srt` or `.vtt` file named like the video, or keep one next to a video in the media folder. A language before the extension sets its label: `Film.2010.ta.srt`.
- **Media folder.** Videos in `MEDIA_DIR` join the library and stream from disk as one file. The storage cleaner never deletes them. Jellyfin can use the same folder.

### Fixed
- Every split part is checked against Telegram's limit, and cut again if it is too big. Parts were cut by time alone, so one could be far over the limit.
- The Cloudflare tunnel's log is read continuously. Once unread output filled up, the tunnel could stall.
- `test_cleaner_retention` no longer fails on computers whose disk is over 75% full.

### Changed
- `bot/utils/splitter.py` is now the only splitter the bot uses. `vm_leech.py` had its own copy.

## Database

- **New fields in `files`:** `title`, `title_keys`, `year`, `languages`, `audio_languages`, `tmdb_id`, `original_language`, `poster_path`, `metadata_version`, `metadata_at` and `source`.
- **New collections:** `watches` for each person's progress, and `subtitles`.
- **New indexes:** `unique_id`, `file_id`, `title_keys` and `tmdb_id` in `files`, plus lookup indexes for the two new collections.

## New files

| File | Purpose |
| :--- | :--- |
| [`bot/utils/titles.py`](../../bot/utils/titles.py) | Reads titles, years and languages from searches and file names |
| [`bot/utils/tmdb.py`](../../bot/utils/tmdb.py) | TMDB client |
| [`bot/utils/library.py`](../../bot/utils/library.py) | Library search, ranking and film details |
| [`bot/utils/media_folder.py`](../../bot/utils/media_folder.py) | Media folder scan |
| [`bot/utils/player.py`](../../bot/utils/player.py) | Web player and saved progress |
| [`bot/utils/subtitles.py`](../../bot/utils/subtitles.py) | Subtitle conversion and matching |
| [`bot/handlers/library.py`](../../bot/handlers/library.py) | `/refresh` |
| [`bot/handlers/watch.py`](../../bot/handlers/watch.py) | `/continue`, `/history` and subtitle files |

## Testing

- 84 tests pass. The 3 `tgcrypto` tests were skipped because that package was not installed on the test computer.
- New test files: `test_library_search.py`, `test_streamer.py`, `test_player.py`, `test_media_folder.py` and `test_splitter.py`.
- `ffmpeg` seeks through the server matched the original MKV and MP4 files exactly.
- Resume, Tamil subtitles and the phone layout were checked in a real browser.
- Not yet tested with real Telegram, MongoDB or TMDB accounts.

## Known limits

- Stream and watch links do not expire. Anyone who has a link can open it.
- Browsers cannot play every format. HEVC video and AC3 or DTS audio often fail. VLC plays them, but does not save your place.
- The web player does not show subtitles built into the video file. VLC does.
- `scripts/cloud_leech.py` still has its own older splitter, which does not check part sizes.
- TMDB asks apps to show its logo. The required text is in `/start` and the README, but the logo is not.
