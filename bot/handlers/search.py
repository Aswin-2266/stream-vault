import re
import math
import html
import hashlib
import logging
import asyncio
from hydrogram import Client, filters
from hydrogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, InputMediaPhoto
import config
from bot.utils.database import MEDIA_FOLDER, db
from bot.utils.torrent import (
    detect_audio_languages_strict,
    format_sources_footer,
    get_cached_torrent,
    get_imdb_suggestion,
    parse_torrent_query,
    resolve_movies,
    search_torrents,
    search_torrents_detailed,
    extract_episode_hint,
    extract_language_and_title,
)
from bot.utils.titles import title_key
from bot.utils.library import LibraryResult, audio_label, films_to_choose_from, search_library
from bot.utils.player import watch_link
from bot.utils.tmdb import POSTER_URL
from bot.utils.userbot import userbot_harvester
from bot.handlers.start import is_authorized
from bot.handlers.indexer import format_size

logger = logging.getLogger("SearchHandler")

# In-memory search session cache: qid -> search metadata & results
SEARCH_CACHE: dict[str, dict] = {}

def get_query_id(query: str) -> str:
    """Generates a compact 8-character hash for Telegram callback buttons"""
    return hashlib.md5(query.lower().strip().encode()).hexdigest()[:8]

def render_vault_view(qid: str, page: int = 0) -> tuple[str, InlineKeyboardMarkup | None]:
    data = SEARCH_CACHE.get(qid)
    if not data:
        return "❌ Search session expired. Please type the movie title again.", None

    vault_list = data.get("vault_results", [])
    channel_list = data.get("channel_results", [])
    tor_list = data.get("torrent_results", [])
    title = data["clean_title"]
    suggested = data.get("suggested_title")

    total_items = len(vault_list)
    total_pages = max(1, math.ceil(total_items / 5))
    page = max(0, min(page, total_pages - 1))
    data["vault_page"] = page

    start_idx = page * 5
    page_items = vault_list[start_idx:start_idx + 5]

    lines = [
        f"📁 **Instant Vault Files for:** `{title}`",
        f"📄 *Page {page + 1} of {total_pages} • Total {total_items} available*\n"
    ]
    if data.get("note"):
        lines.insert(1, f"ℹ️ {data['note']}")

    buttons = []
    button_row = []

    for i, item in enumerate(page_items, start=1):
        file_name = item.get("file_name", "Unknown File")
        file_size = format_size(item.get("file_size", 0))
        unique_id = item.get("unique_id", item.get("file_id"))

        res = "HD"
        fn_low = file_name.lower()
        if "2160p" in fn_low or "4k" in fn_low:
            res = "4K"
        elif "1080p" in fn_low:
            res = "1080p"
        elif "720p" in fn_low:
            res = "720p"
        elif "480p" in fn_low:
            res = "480p"

        audio = audio_label(item)
        lines.append(
            f"{i}️⃣ **{file_name[:65]}**\n"
            + (f"   🔊 **Audio:** `{audio}`\n" if audio else "")
            + f"   📦 **Size:** `{file_size}` • `{res}` • ⚡ Instant Stream\n"
        )

        btn_label = f"📁 #{i} ({res})"
        button_row.append(InlineKeyboardButton(btn_label, callback_data=f"get_{unique_id}"))
        if len(button_row) == 2:
            buttons.append(button_row)
            button_row = []

    if button_row:
        buttons.append(button_row)

    # Navigation Row (if multiple pages)
    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton("◀️ Prev", callback_data=f"pv_{page - 1}_{qid}"))
        nav_row.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data=f"noop_{qid}"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton("Next ▶️", callback_data=f"pv_{page + 1}_{qid}"))
        buttons.append(nav_row)

    if data.get("films_qid"):
        buttons.append([InlineKeyboardButton("🎞 Other films with this title", callback_data=f"flb_{data['films_qid']}")])

    # Tab Switcher to Cloud Torrents
    tor_text = f"⚡ Cloud Torrents ({len(tor_list)})" if tor_list else "⚡ Search Torrents"
    buttons.append([InlineKeyboardButton(tor_text, callback_data=f"sw_tor_{qid}")])

    # Optional "Did you mean?" suggestion
    if suggested:
        lines.append(f"\n💡 *Did you mean:* **{suggested}**?")
        buttons.append([InlineKeyboardButton(f"💡 Search '{suggested[:22]}'", callback_data=f"sug_{qid}")])

    return "\n".join(lines), InlineKeyboardMarkup(buttons)

def cache_library_result(query: str, result: LibraryResult) -> str:
    """Stores vault results for paging, plus one entry per film when the title is shared."""
    def entry(title: str, files: list[dict], **extra) -> dict:
        return {
            "query": query, "clean_title": title, "suggested_title": None,
            "vault_results": files, "channel_results": [], "torrent_results": [],
            "vault_page": 0, "channel_page": 0, "torrent_page": 0, **extra
        }

    qid = get_query_id(query)
    films = films_to_choose_from(result)
    for film in films:
        film["qid"] = get_query_id(f"{query}|{film['year']}|{film['files'][0]['_id']}")
        SEARCH_CACHE[film["qid"]] = entry(f"{film['title']} ({film['year']})", film["files"], films_qid=qid)
    title = f"{result.title} ({result.year})" if result.year else result.title
    SEARCH_CACHE[qid] = entry(title, result.files, note=result.note, films=films)
    return qid

def render_film_picker(qid: str) -> tuple[str, InlineKeyboardMarkup | None]:
    data = SEARCH_CACHE.get(qid)
    if not data:
        return "❌ Search session expired. Please type the movie title again.", None

    buttons = []
    for film in data["films"]:
        count = len(film["files"])
        parts = [f"{film['title'][:30]} ({film['year']})"]
        if film["language"]:
            parts.append(film["language"].title())
        parts.append(f"{count} file{'s' if count != 1 else ''}")
        buttons.append([InlineKeyboardButton(" • ".join(parts), callback_data=f"flm_{film['qid']}")])
    buttons.append([InlineKeyboardButton("📁 Show all files", callback_data=f"sw_vlt_{qid}")])
    return f"🎞 **Your vault has {len(data['films'])} films called** `{data['clean_title']}`. Which one?", InlineKeyboardMarkup(buttons)

async def send_posters(message: Message, films: list[dict]) -> None:
    """Shows a poster per film above the picker. The picker works without them."""
    posters = [
        InputMediaPhoto(f"{POSTER_URL}{f['poster_path']}", caption=f"{f['title']} ({f['year']})")
        for f in films if f.get("poster_path")
    ]
    if len(posters) < 2:
        return
    try:
        await message.reply_media_group(posters[:10])
    except Exception as e:
        logger.warning(f"Could not send posters: {type(e).__name__}: {e}")

@Client.on_callback_query(filters.regex(r"^(flm|flb)_"))
async def choose_film_callback(client: Client, callback: CallbackQuery):
    """Opens one film's files, or returns to the list of films sharing a title."""
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return
    action, qid = callback.data.split("_", 1)
    await callback.answer()
    text, markup = render_vault_view(qid) if action == "flm" else render_film_picker(qid)
    await callback.message.edit_text(text, reply_markup=markup)

def render_channel_view(qid: str, page: int = 0) -> tuple[str, InlineKeyboardMarkup | None]:
    data = SEARCH_CACHE.get(qid)
    if not data:
        return "❌ Search session expired. Please type the movie title again.", None

    channel_list = data.get("channel_results", [])
    vault_list = data.get("vault_results", [])
    tor_list = data.get("torrent_results", [])
    title = data["clean_title"]
    suggested = data.get("suggested_title")

    total_items = len(channel_list)
    total_pages = max(1, math.ceil(total_items / 5))
    page = max(0, min(page, total_pages - 1))
    data["channel_page"] = page

    start_idx = page * 5
    page_items = channel_list[start_idx:start_idx + 5]

    lines = [
        f"📡 **Telegram Movie Channels for:** `{title}`",
        f"📄 *Page {page + 1} of {total_pages} • {total_items} releases • ⚡ Instant 2s Cloud Copy*\n"
    ]

    buttons = []
    button_row = []

    for i, item in enumerate(page_items, start=1):
        file_name = item.get("file_name", "Unknown Release")
        quality = item.get("quality", "HD")
        languages = item.get("languages", "Original Audio")
        size = item.get("size", "N/A")
        chat_title = item.get("source_chat_title", "Movie Channel")
        hid = item.get("harvest_id")

        lines.append(
            f"{i}️⃣ **{file_name[:65]}**\n"
            f"   📺 **Source:** `{chat_title[:30]}`\n"
            f"   🔊 **Audio:** `{languages}`\n"
            f"   📦 **Specs:** `{quality}` • `{size}` • ⚡ 0 MB Hotspot Data\n"
        )

        btn_label = f"🎬 #{i} ({quality})"
        button_row.append(InlineKeyboardButton(btn_label, callback_data=f"sel_chn_{hid}_{qid}_{page}"))
        if len(button_row) == 2:
            buttons.append(button_row)
            button_row = []

    if button_row:
        buttons.append(button_row)

    # Navigation Row (if multiple pages)
    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton("◀️ Prev", callback_data=f"pc_{page - 1}_{qid}"))
        nav_row.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data=f"noop_{qid}"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton("Next ▶️", callback_data=f"pc_{page + 1}_{qid}"))
        buttons.append(nav_row)

    # Tab Switcher Row (Vault & Torrents)
    tab_row = []
    vlt_text = f"📁 Vault ({len(vault_list)})" if vault_list else "📁 Vault (0)"
    tab_row.append(InlineKeyboardButton(vlt_text, callback_data=f"sw_vlt_{qid}" if vault_list else f"noop_{qid}"))
    tor_text = f"⚡ Torrents ({len(tor_list)})" if tor_list else "⚡ Search Torrents"
    tab_row.append(InlineKeyboardButton(tor_text, callback_data=f"sw_tor_{qid}"))
    buttons.append(tab_row)

    # Optional suggestion
    if suggested:
        lines.append(f"\n💡 *Did you mean:* **{suggested}**?")
        buttons.append([InlineKeyboardButton(f"💡 Search '{suggested[:22]}'", callback_data=f"sug_{qid}")])

    return "\n".join(lines), InlineKeyboardMarkup(buttons)

def render_torrent_picker(qid: str) -> tuple[str, InlineKeyboardMarkup | None]:
    data = SEARCH_CACHE.get(qid)
    if not data:
        return "❌ Search session expired. Please type the movie title again.", None

    candidates = data.get("candidates", [])
    query_label = data.get("clean_title") or data.get("query", "")
    lines = [
        f"🎬 **Found {len(candidates)} movies matching** `{query_label}`",
        "Pick the exact one to search torrents:\n"
    ]
    buttons = []
    for cand in candidates:
        yr = f" ({cand['year']})" if cand.get("year") else ""
        lang = f" • {cand['language'].title()}" if cand.get("language") else ""
        mtype = " • Series" if cand.get("type") == "series" else ""
        label = f"{cand['title'][:32]}{yr}{lang}{mtype}"
        lines.append(f"• **{cand['title']}**{yr}{lang}{mtype} (`{cand.get('source', 'IMDb')}`)")
        buttons.append([InlineKeyboardButton(label, callback_data=f"tpk_{cand['pick_qid']}")])

    buttons.append([InlineKeyboardButton("🔎 Search raw text instead", callback_data=f"traw_{qid}")])
    if data.get("vault_results"):
        buttons.append([InlineKeyboardButton(f"📁 Instant Vault ({len(data['vault_results'])})", callback_data=f"sw_vlt_{qid}")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)

def _build_no_results_card(data: dict, qid: str, total_vault: int | None = None) -> tuple[str, InlineKeyboardMarkup | None]:
    title = data.get("clean_title") or data.get("query", "")
    year = data.get("target_year")
    lang = data.get("requested_lang")
    tags = []
    if year:
        tags.append(str(year))
    if lang:
        tags.append(lang.title())
    label = f"{title} ({' • '.join(tags)})" if tags else title

    lines = [f"❌ No matching torrent releases found for **{label}**."]
    if data.get("note"):
        lines.append(f"ℹ️ {data['note']}")
    if data.get("sources"):
        lines.append(
            "\n" + format_sources_footer(
                data["sources"],
                elapsed_s=data.get("elapsed_s"),
                dropped=data.get("dropped_unrelated", 0),
            )
        )
    if total_vault is not None:
        lines.append(f"\n📊 **Vault Status:** `{total_vault}` files currently indexed.")
    lines.append("💡 Tip: Try dropping the year/language, check spelling, or paste a magnet link directly.")

    buttons = []
    broad_row = []
    if year:
        broad_row.append(InlineKeyboardButton("🔎 Try without year", callback_data=f"tbroad_yr_{qid}"))
    if lang:
        broad_row.append(InlineKeyboardButton("🌐 Try any language", callback_data=f"tbroad_lg_{qid}"))
    if broad_row:
        buttons.append(broad_row)
    if data.get("picker_qid"):
        buttons.append([InlineKeyboardButton("◀️ Other movies", callback_data=f"tback_{data['picker_qid']}")])
    if data.get("suggested_title"):
        sug = data["suggested_title"]
        buttons.append([InlineKeyboardButton(f"💡 Search '{sug[:22]}'", callback_data=f"sug_{qid}")])
    if data.get("vault_results"):
        buttons.append([InlineKeyboardButton(f"📁 Instant Vault ({len(data['vault_results'])})", callback_data=f"sw_vlt_{qid}")])
    return "\n".join(lines), (InlineKeyboardMarkup(buttons) if buttons else None)

def _store_torrent_search(
    qid: str,
    query: str,
    search_result: dict,
    vault_results: list | None = None,
    suggested: str | None = None,
    picker_qid: str | None = None,
) -> dict:
    year = search_result.get("year")
    lang = search_result.get("language")
    title = search_result.get("title") or query
    entry = {
        "query": query,
        "clean_title": f"{title} ({year})" if year else title,
        "base_title": title,
        "target_year": year,
        "requested_lang": lang,
        "imdb_id": search_result.get("imdb_id"),
        "media_type": search_result.get("media_type", "movie"),
        "suggested_title": suggested,
        "vault_results": vault_results or [],
        "channel_results": [],
        "torrent_results": search_result.get("results", []),
        "note": search_result.get("note", ""),
        "sources": search_result.get("sources", {}),
        "elapsed_s": search_result.get("elapsed_s"),
        "dropped_unrelated": search_result.get("dropped_unrelated", 0),
        "picker_qid": picker_qid,
        "tor_quality_filter": None,
        "tor_lang_filter": None,
        "tor_show_dead": False,
        "vault_page": 0,
        "channel_page": 0,
        "torrent_page": 0,
    }
    SEARCH_CACHE[qid] = entry
    return entry

def _quality_bucket(quality: str) -> str:
    q = (quality or "").lower()
    if "2160p" in q or "4k" in q or "uhd" in q:
        return "4k"
    if "1080p" in q:
        return "1080"
    if "720p" in q:
        return "720"
    return "other"

def _item_matches_lang(item: dict, lang: str) -> bool:
    if not lang:
        return True
    haystack = f"{item.get('title', '')} {item.get('languages', '')}"
    return lang in detect_audio_languages_strict(haystack)

def _get_filtered_torrents(data: dict) -> tuple[list[dict], int, bool]:
    """Applies quality/language filters and hides 0-seed torrents unless toggled or all are dead."""
    raw_list = data.get("torrent_results", [])
    q_filter = data.get("tor_quality_filter")
    l_filter = data.get("tor_lang_filter")
    show_dead = bool(data.get("tor_show_dead", False))

    matched = []
    for item in raw_list:
        if q_filter and _quality_bucket(item.get("quality", "")) != q_filter:
            continue
        if l_filter and not _item_matches_lang(item, l_filter):
            continue
        matched.append(item)

    alive = [x for x in matched if (x.get("seeds", 0) or 0) > 0]
    dead = [x for x in matched if (x.get("seeds", 0) or 0) <= 0]

    if show_dead:
        return matched, len(dead), False
    if alive:
        return alive, len(dead), False
    # If every matching release has 0 seeds, show them with an honest note rather than an empty screen
    return matched, len(dead), bool(dead)

def render_torrent_view(qid: str, page: int = 0) -> tuple[str, InlineKeyboardMarkup | None]:
    data = SEARCH_CACHE.get(qid)
    if not data:
        return "❌ Search session expired. Please type the movie title again.", None

    raw_tor_list = data.get("torrent_results", [])
    vault_list = data.get("vault_results", [])
    title = data["clean_title"]
    suggested = data.get("suggested_title")

    if not raw_tor_list:
        return _build_no_results_card(data, qid)

    tor_list, dead_count, all_dead_shown = _get_filtered_torrents(data)
    q_filter = data.get("tor_quality_filter")
    l_filter = data.get("tor_lang_filter")
    show_dead = bool(data.get("tor_show_dead", False))

    total_items = len(tor_list)
    total_pages = max(1, math.ceil(total_items / 5))
    page = max(0, min(page, total_pages - 1))
    data["torrent_page"] = page

    start_idx = page * 5
    page_items = tor_list[start_idx:start_idx + 5]

    lines = [
        f"⚡ **Cloud Torrents for:** `{title}`",
        f"📄 *Page {page + 1} of {total_pages} • {total_items} releases shown • 0 MB Hotspot Data*\n"
    ]
    if data.get("note"):
        lines.insert(1, f"ℹ️ *{data['note']}*")
    if all_dead_shown:
        lines.insert(1, "⚠️ *All matching releases currently show 0 seeds.*")
    elif dead_count > 0 and not show_dead:
        lines.insert(1, f"🧹 *Hiding {dead_count} dead (0-seed) release{'s' if dead_count != 1 else ''}.*")

    buttons = []
    button_row = []

    if not page_items:
        lines.append("ℹ️ *No releases match your active filter. Tap **All** below to reset.*")

    for i, item in enumerate(page_items, start=1):
        name = item.get("title", "Unknown Release")
        quality = item.get("quality", "HD")
        languages = item.get("languages", "Original Audio")
        size = item.get("size", "N/A")
        seed_badge = item.get("seed_badge", f"{item.get('seeds', 0)} Seeds")
        match_badge = item.get("match_badge", "")
        badge_str = f" • {match_badge}" if match_badge else ""
        info_hash = item.get("hash")

        lines.append(
            f"{i}️⃣ **{name[:65]}**\n"
            f"   🔊 **Audio:** `{languages}`{badge_str}\n"
            f"   📦 **Specs:** `{quality}` • `{size}` • {seed_badge}\n"
        )

        btn_label = f"🎬 #{i} ({quality})"
        button_row.append(InlineKeyboardButton(btn_label, callback_data=f"sel_tor_{info_hash}_{qid}_{page}"))
        if len(button_row) == 2:
            buttons.append(button_row)
            button_row = []

    if button_row:
        buttons.append(button_row)

    # Navigation Row (if multiple pages)
    if total_pages > 1:
        nav_row = []
        if page > 0:
            nav_row.append(InlineKeyboardButton("◀️ Prev", callback_data=f"pt_{page - 1}_{qid}"))
        nav_row.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data=f"noop_{qid}"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton("Next ▶️", callback_data=f"pt_{page + 1}_{qid}"))
        buttons.append(nav_row)

    # Quality filter chips (show when 2+ resolution buckets exist or a filter is active)
    present_buckets = {_quality_bucket(x.get("quality", "")) for x in raw_tor_list}
    q_chips = []
    if len(present_buckets - {"other"}) >= 2 or q_filter:
        all_lbl = "• All" if not q_filter else "All"
        q_chips.append(InlineKeyboardButton(all_lbl, callback_data=f"tfq_all_{qid}"))
        for bkey, blabel in (("1080", "1080p"), ("720", "720p"), ("4k", "4K")):
            if bkey in present_buckets or q_filter == bkey:
                lbl = f"• {blabel}" if q_filter == bkey else blabel
                q_chips.append(InlineKeyboardButton(lbl, callback_data=f"tfq_{bkey}_{qid}"))
    if q_chips:
        buttons.append(q_chips)

    # Language-only chip + dead-torrent toggle
    toggle_row = []
    req_lang = data.get("requested_lang")
    lang_candidate = req_lang
    if not lang_candidate:
        present_langs = set()
        for x in raw_tor_list:
            present_langs.update(detect_audio_languages_strict(f"{x.get('title', '')} {x.get('languages', '')}"))
        for preferred in ("tamil", "hindi", "telugu", "malayalam", "kannada"):
            if preferred in present_langs and len(present_langs) > 1:
                lang_candidate = preferred
                break
    if lang_candidate:
        has_lang_items = any(_item_matches_lang(x, lang_candidate) for x in raw_tor_list)
        has_non_lang_items = any(not _item_matches_lang(x, lang_candidate) for x in raw_tor_list)
        if l_filter or (has_lang_items and has_non_lang_items):
            if l_filter == lang_candidate:
                toggle_row.append(InlineKeyboardButton(f"• {lang_candidate.title()} only", callback_data=f"tfl_all_{qid}"))
            else:
                toggle_row.append(InlineKeyboardButton(f"{lang_candidate.title()} only", callback_data=f"tfl_{lang_candidate}_{qid}"))

    if dead_count > 0 and not all_dead_shown:
        dead_lbl = f"Hide dead ({dead_count})" if show_dead else f"Show dead ({dead_count})"
        toggle_row.append(InlineKeyboardButton(dead_lbl, callback_data=f"tfd_{qid}"))
    if toggle_row:
        buttons.append(toggle_row)

    if data.get("sources"):
        lines.append(
            format_sources_footer(
                data["sources"],
                elapsed_s=data.get("elapsed_s"),
                dropped=data.get("dropped_unrelated", 0),
            )
        )

    if data.get("picker_qid"):
        buttons.append([InlineKeyboardButton("◀️ Other movies", callback_data=f"tback_{data['picker_qid']}")])

    # Tab Switcher to Instant Vault
    vlt_text = f"📁 Instant Vault ({len(vault_list)})" if vault_list else "📁 Search Vault"
    buttons.append([InlineKeyboardButton(vlt_text, callback_data=f"sw_vlt_{qid}" if vault_list else f"noop_{qid}")])

    # Optional "Did you mean?" suggestion
    if suggested:
        lines.append(f"\n💡 *Did you mean:* **{suggested}**?")
        buttons.append([InlineKeyboardButton(f"💡 Search '{suggested[:22]}'", callback_data=f"sug_{qid}")])

    return "\n".join(lines), InlineKeyboardMarkup(buttons)

@Client.on_message(filters.text & filters.private)
async def search_handler(client: Client, message: Message):
    """
    Handles user movie searches with Multi-Tab Paginated Gateway:
    1. Instant Vault Search (0ms local/cloud library).
    2. Telegram Movie Channel Harvester (1-2s cloud-to-cloud copy).
    3. Multi-Engine Cloud Torrents (Oracle VM & GitHub Actions).
    """
    if not is_authorized(message.from_user.id):
        return

    text = (message.text or "").strip()
    if text.startswith("/") and not text.lower().startswith("/search"):
        return

    query = text.replace("/search", "", 1).strip()
    if len(query) < 2:
        if text.lower().startswith("/search"):
            await message.reply_text(
                "💡 **How to Search:**\n"
                "Just type any movie or series title directly in this chat (e.g. `Interstellar` or `Leo`), no `/search` command needed!"
            )
        return

    status_msg = await message.reply_text(f"🔍 Searching library for `{query}`...")
    result = await search_library(query)

    # Scenario 1: Vault has existing files (fastest, 0ms latency)
    if result.files:
        qid = cache_library_result(query, result)
        films = SEARCH_CACHE[qid]["films"]
        if films:
            await send_posters(message, films)
        text, markup = render_film_picker(qid) if films else render_vault_view(qid, page=0)
        await status_msg.edit_text(text, reply_markup=markup)

    # Scenario 2: Vault empty -> resolve movie candidates and search cloud torrents
    else:
        reading = parse_torrent_query(query)
        ep_hint = extract_episode_hint(query)
        media_type = "series" if ep_hint else "movie"
        display_label = f"{reading.title}" + (f" ({reading.year})" if reading.year else "") + (f" • {reading.language.title()}" if reading.language else "")
        await status_msg.edit_text(f"⚡ Looking up `{display_label}` across Cinemeta / TMDB / indexers...")

        candidates = await asyncio.to_thread(resolve_movies, reading.title, reading.year, reading.language, media_type, 6)
        qid = get_query_id(query)

        # If 2+ distinct movies match (e.g. Kiss 2025 vs Kiss of the Spider Woman 2025), let user pick!
        if len(candidates) > 1:
            picker_candidates = []
            for cand in candidates:
                pick_qid = get_query_id(f"pick|{query}|{cand['id']}")
                c_copy = dict(cand)
                c_copy["pick_qid"] = pick_qid
                picker_candidates.append(c_copy)
                SEARCH_CACHE[pick_qid] = {
                    "kind": "torrent_pick",
                    "picker_qid": qid,
                    "query": query,
                    "candidate": c_copy,
                    "requested_lang": reading.language,
                    "vault_results": [],
                }
            SEARCH_CACHE[qid] = {
                "kind": "torrent_picker",
                "query": query,
                "clean_title": display_label,
                "base_title": reading.title,
                "target_year": reading.year,
                "requested_lang": reading.language,
                "media_type": media_type,
                "candidates": picker_candidates,
                "vault_results": [],
                "torrent_results": [],
            }
            text, markup = render_torrent_picker(qid)
            await status_msg.edit_text(text, reply_markup=markup)
            return

        chosen = candidates[0] if candidates else None
        extra_keys = [title_key(chosen["original_title"])] if (chosen and chosen.get("original_title")) else None
        search_result = await asyncio.to_thread(
            search_torrents_detailed,
            query,
            35,
            chosen["id"] if chosen else None,
            chosen["title"] if chosen else reading.title,
            reading.year or (chosen.get("year") if chosen else None),
            reading.language,
            chosen.get("type", media_type) if chosen else media_type,
            extra_keys,
        )
        suggested = None
        if chosen and title_key(chosen["title"]) != title_key(reading.title):
            suggested = None  # already used resolved title
        elif not search_result["results"]:
            suggested = await asyncio.to_thread(get_imdb_suggestion, reading.title)

        data = _store_torrent_search(qid, query, search_result, vault_results=[], suggested=suggested)
        if search_result["results"]:
            text, markup = render_torrent_view(qid, page=0)
            await status_msg.edit_text(text, reply_markup=markup)
        else:
            total_vault = await db.count_files()
            text, markup = _build_no_results_card(data, qid, total_vault=total_vault)
            await status_msg.edit_text(text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^sug_"))
async def suggestion_search_callback(client: Client, callback: CallbackQuery):
    """Executes a fresh search for the suggested IMDb title when clicked by the user"""
    qid = callback.data.replace("sug_", "")
    data = SEARCH_CACHE.get(qid)
    if not data or not data.get("suggested_title"):
        await callback.answer("Suggestion is no longer available.", show_alert=True)
        return

    new_query = data["suggested_title"]
    await callback.answer(f"Searching for: {new_query}")
    new_qid = get_query_id(new_query)

    await callback.message.edit_text(f"🔍 Searching for suggested title `{new_query}`...")

    clean_title, _ = extract_language_and_title(new_query)
    search_term = clean_title if clean_title else new_query
    vault_results = (await search_library(new_query)).files

    channel_results = []
    if userbot_harvester.is_available():
        try:
            channel_results = await userbot_harvester.search_channels(search_term, limit=20)
        except Exception:
            pass

    search_result = await asyncio.to_thread(search_torrents_detailed, new_query, 35)
    torrent_results = search_result["results"]

    _store_torrent_search(new_qid, new_query, search_result, vault_results=vault_results, suggested=None)
    SEARCH_CACHE[new_qid]["channel_results"] = channel_results

    if vault_results:
        text, markup = render_vault_view(new_qid, page=0)
    elif channel_results:
        text, markup = render_channel_view(new_qid, page=0)
    elif torrent_results:
        text, markup = render_torrent_view(new_qid, page=0)
    else:
        text = f"❌ No releases found for **{search_term}**."
        markup = None

    await callback.message.edit_text(text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^pv_"))
async def paginate_vault_callback(client: Client, callback: CallbackQuery):
    parts = callback.data.split("_")
    page = int(parts[1])
    qid = parts[2]
    await callback.answer()
    text, markup = render_vault_view(qid, page=page)
    await callback.message.edit_text(text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^srch_chn_"))
async def search_channels_from_torrent_callback(client: Client, callback: CallbackQuery):
    await callback.answer("Channel search is disabled.", show_alert=True)

@Client.on_callback_query(filters.regex(r"^sw_chn_"))
async def switch_to_channels_callback(client: Client, callback: CallbackQuery):
    await callback.answer("Channel search is disabled.", show_alert=True)

@Client.on_callback_query(filters.regex(r"^pc_"))
async def paginate_channel_callback(client: Client, callback: CallbackQuery):
    await callback.answer("Channel search is disabled.", show_alert=True)

@Client.on_callback_query(filters.regex(r"^sel_chn_"))
async def select_channel_callback(client: Client, callback: CallbackQuery):
    await callback.answer("Channel search is disabled.", show_alert=True)

@Client.on_callback_query(filters.regex(r"^harv_"))
async def harvest_channel_file_callback(client: Client, callback: CallbackQuery):
    await callback.answer("Channel harvesting is disabled.", show_alert=True)

@Client.on_callback_query(filters.regex(r"^pt_"))
async def paginate_torrents_callback(client: Client, callback: CallbackQuery):
    parts = callback.data.split("_")
    page = int(parts[1])
    qid = parts[2]
    await callback.answer()
    text, markup = render_torrent_view(qid, page=page)
    await callback.message.edit_text(text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^sel_tor_"))
async def select_torrent_callback(client: Client, callback: CallbackQuery):
    """
    Renders In-Place Details & Gateway for Torrents.
    """
    parts = callback.data.split("_")
    if len(parts) >= 5:
        info_hash = parts[2]
        qid = parts[3]
        try:
            page = int(parts[4])
        except ValueError:
            page = 0
    elif len(parts) >= 3:
        info_hash = parts[2]
        qid = ""
        page = 0
    else:
        await callback.answer("Invalid selection.", show_alert=True)
        return

    item = get_cached_torrent(info_hash)
    if not item and qid and qid in SEARCH_CACHE:
        for t in SEARCH_CACHE[qid].get("torrent_results", []):
            if t.get("hash") == info_hash:
                item = t
                break

    if not item:
        await callback.answer("Release details expired. Please search again.", show_alert=True)
        return

    await callback.answer()

    title = item.get("title", "Unknown Release")
    quality = item.get("quality", "HD")
    languages = item.get("languages", "Original Audio")
    size = item.get("size", "N/A")
    seeds = item.get("seeds", 0)
    seed_badge = item.get("seed_badge", f"{seeds} Seeds")

    detail_lines = [
        f"🎬 **Release Details & Leech Gateway**\n",
        f"📽️ **Title:** `{title}`",
        f"📦 **Size:** `{size}` • 🌱 **Seeds:** {seed_badge}",
        f"🔊 **Audio:** `{languages}` • `{quality}`\n",
        f"⚡ **Choose Leech Engine (0 MB Mobile Hotspot Data):**",
        f"• **Oracle VM:** High-speed P2P, unblocked ports, direct Indian swarms.",
        f"• **GitHub Actions:** Microsoft Azure gigabit datacenter runner."
    ]

    action_buttons = [
        [
            InlineKeyboardButton("⚡ Leech (Oracle VM)", callback_data=f"leech_vm_{info_hash}"),
            InlineKeyboardButton("☁️ Leech (GitHub)", callback_data=f"leech_gh_{info_hash}")
        ],
        [
            InlineKeyboardButton("📋 Copy Magnet Link", callback_data=f"copy_mag_{info_hash}")
        ]
    ]

    if qid:
        action_buttons.append([
            InlineKeyboardButton("◀️ Back to Search Results", callback_data=f"pt_{page}_{qid}")
        ])

    await callback.message.edit_text(
        "\n".join(detail_lines),
        reply_markup=InlineKeyboardMarkup(action_buttons),
        disable_web_page_preview=True
    )

@Client.on_callback_query(filters.regex(r"^tpk_"))
async def pick_torrent_movie_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return
    pick_qid = callback.data.replace("tpk_", "", 1)
    pick_data = SEARCH_CACHE.get(pick_qid)
    if not pick_data or pick_data.get("kind") != "torrent_pick":
        await callback.answer("Selection expired. Please search again.", show_alert=True)
        return

    cand = pick_data["candidate"]
    lang = pick_data.get("requested_lang")
    label = f"{cand['title']}" + (f" ({cand['year']})" if cand.get("year") else "")
    await callback.answer(f"Searching torrents for {label}...")
    await callback.message.edit_text(f"⚡ Searching torrent indexers concurrently for `{label}`...")

    extra_keys = [title_key(cand["original_title"])] if cand.get("original_title") else None
    search_result = await asyncio.to_thread(
        search_torrents_detailed,
        pick_data["query"],
        35,
        cand["id"],
        cand["title"],
        cand.get("year"),
        lang,
        cand.get("type", "movie"),
        extra_keys,
    )
    _store_torrent_search(
        pick_qid,
        pick_data["query"],
        search_result,
        vault_results=pick_data.get("vault_results", []),
        picker_qid=pick_data.get("picker_qid"),
    )
    text, markup = render_torrent_view(pick_qid, page=0)
    await callback.message.edit_text(text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^tback_"))
async def back_to_torrent_picker_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return
    picker_qid = callback.data.replace("tback_", "", 1)
    if picker_qid not in SEARCH_CACHE or not SEARCH_CACHE[picker_qid].get("candidates"):
        await callback.answer("Movie list expired. Please search again.", show_alert=True)
        return
    await callback.answer()
    text, markup = render_torrent_picker(picker_qid)
    await callback.message.edit_text(text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^traw_"))
async def raw_torrent_search_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return
    qid = callback.data.replace("traw_", "", 1)
    data = SEARCH_CACHE.get(qid)
    if not data:
        await callback.answer("Session expired. Please search again.", show_alert=True)
        return
    await callback.answer("Searching raw text...")
    title = data.get("base_title") or data.get("query", "")
    year = data.get("target_year")
    lang = data.get("requested_lang")
    await callback.message.edit_text(f"⚡ Searching indexers directly for `{data.get('clean_title') or title}`...")
    search_result = await asyncio.to_thread(
        search_torrents_detailed,
        data["query"],
        35,
        "",  # Skip IMDb/Cinemeta ID lock for raw text search
        title,
        year,
        lang,
        data.get("media_type", "movie"),
    )
    out_qid = get_query_id(f"raw|{data['query']}")
    _store_torrent_search(out_qid, data["query"], search_result, vault_results=data.get("vault_results", []), picker_qid=qid)
    text, markup = render_torrent_view(out_qid, page=0)
    await callback.message.edit_text(text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^tbroad_(yr|lg)_"))
async def broaden_torrent_search_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return
    m = re.match(r"^tbroad_(yr|lg)_(.+)$", callback.data)
    if not m:
        await callback.answer("Invalid request.", show_alert=True)
        return
    mode, qid = m.group(1), m.group(2)
    data = SEARCH_CACHE.get(qid)
    if not data:
        await callback.answer("Session expired. Please search again.", show_alert=True)
        return

    base_title = data.get("base_title") or data.get("clean_title") or data.get("query", "")
    new_year = 0 if mode == "yr" else data.get("target_year")
    new_lang = "" if mode == "lg" else data.get("requested_lang")
    note_action = "without year filter" if mode == "yr" else "across all languages"
    await callback.answer(f"Retrying {note_action}...")
    await callback.message.edit_text(f"⚡ Searching `{base_title}` {note_action}...")

    search_result = await asyncio.to_thread(
        search_torrents_detailed,
        base_title if (not new_year and not new_lang) else data["query"],
        35,
        data.get("imdb_id"),
        base_title,
        new_year,
        new_lang if new_lang else None,
        data.get("media_type", "movie"),
    )
    new_qid = get_query_id(f"broad|{mode}|{qid}|{base_title}")
    _store_torrent_search(
        new_qid,
        data["query"],
        search_result,
        vault_results=data.get("vault_results", []),
        picker_qid=data.get("picker_qid"),
    )
    text, markup = render_torrent_view(new_qid, page=0)
    await callback.message.edit_text(text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^tfq_"))
async def filter_torrent_quality_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return
    parts = callback.data.split("_", 2)
    if len(parts) < 3:
        await callback.answer()
        return
    val, qid = parts[1], parts[2]
    data = SEARCH_CACHE.get(qid)
    if not data:
        await callback.answer("Session expired.", show_alert=True)
        return
    data["tor_quality_filter"] = None if val == "all" else val
    data["torrent_page"] = 0
    await callback.answer(f"Filter: {'All' if val == 'all' else val.upper()}")
    text, markup = render_torrent_view(qid, page=0)
    await callback.message.edit_text(text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^tfl_"))
async def filter_torrent_lang_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return
    parts = callback.data.split("_", 2)
    if len(parts) < 3:
        await callback.answer()
        return
    val, qid = parts[1], parts[2]
    data = SEARCH_CACHE.get(qid)
    if not data:
        await callback.answer("Session expired.", show_alert=True)
        return
    data["tor_lang_filter"] = None if val == "all" else val
    data["torrent_page"] = 0
    await callback.answer(f"Language: {'All' if val == 'all' else val.title() + ' only'}")
    text, markup = render_torrent_view(qid, page=0)
    await callback.message.edit_text(text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^tfd_"))
async def toggle_dead_torrents_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return
    qid = callback.data.replace("tfd_", "", 1)
    data = SEARCH_CACHE.get(qid)
    if not data:
        await callback.answer("Session expired.", show_alert=True)
        return
    data["tor_show_dead"] = not bool(data.get("tor_show_dead", False))
    data["torrent_page"] = 0
    await callback.answer("Showing dead releases" if data["tor_show_dead"] else "Hiding dead releases")
    text, markup = render_torrent_view(qid, page=0)
    await callback.message.edit_text(text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^sw_tor_"))
async def switch_to_torrents_callback(client: Client, callback: CallbackQuery):
    """Switches view to the Cloud Torrents Tab"""
    qid = callback.data.replace("sw_tor_", "")
    data = SEARCH_CACHE.get(qid)
    if not data:
        await callback.answer("Session expired.", show_alert=True)
        return

    await callback.answer("Opening Cloud Torrents...")
    if not data.get("torrent_results"):
        await callback.message.edit_text(f"⚡ Searching cloud torrent releases for `{data['clean_title']}`...")
        search_result = await asyncio.to_thread(search_torrents_detailed, data["query"], 35)
        data["torrent_results"] = search_result["results"]
        data["note"] = search_result["note"]
        data["sources"] = search_result["sources"]
        data["elapsed_s"] = search_result["elapsed_s"]
        data["dropped_unrelated"] = search_result["dropped_unrelated"]
        data["base_title"] = search_result["title"]
        data["target_year"] = search_result["year"]
        data["requested_lang"] = search_result["language"]

    text, markup = render_torrent_view(qid, page=data.get("torrent_page", 0))
    await callback.message.edit_text(text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^sw_vlt_"))
async def switch_to_vault_callback(client: Client, callback: CallbackQuery):
    """Switches view to the Vault Tab"""
    qid = callback.data.replace("sw_vlt_", "")
    await callback.answer("Opening Vault Files...")
    data = SEARCH_CACHE.get(qid)
    if not data:
        await callback.answer("Session expired.", show_alert=True)
        return
    text, markup = render_vault_view(qid, page=data.get("vault_page", 0))
    await callback.message.edit_text(text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^copy_mag_"))
async def copy_magnet_callback(client: Client, callback: CallbackQuery):
    """Sends the 1-tap copyable magnet link as a clean standalone message."""
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return
    info_hash = callback.data.replace("copy_mag_", "")
    item = get_cached_torrent(info_hash)
    if not item:
        await callback.answer("Magnet link expired. Please search again.", show_alert=True)
        return

    await callback.answer("Magnet link sent below!")
    magnet = item.get("magnet", "")

    msg_text = (
        f"📋 **Tap below to copy Magnet Link:**\n"
        f"`{magnet}`\n\n"
        f"💡 *Tap the code box above to copy instantly to clipboard for 1DM, Flud, or qBittorrent.*"
    )
    await callback.message.reply_text(msg_text, disable_web_page_preview=True)

@Client.on_callback_query(filters.regex(r"^noop_"))
async def noop_callback(client: Client, callback: CallbackQuery):
    """No-op handler for non-clickable page number buttons"""
    await callback.answer()

@Client.on_callback_query(filters.regex(r"^get_"))
async def deliver_file_callback(client: Client, callback: CallbackQuery):
    """Delivers the requested file from the vault along with Direct Stream Link."""
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return
    unique_id = callback.data.split("get_")[1]
    file_doc = await db.get_file_by_id(unique_id)

    if not file_doc:
        await callback.answer("File not found in database.", show_alert=True)
        return

    tg_file_id = file_doc.get("file_id")
    file_name = file_doc.get("file_name", "movie.mp4")
    file_size = format_size(file_doc.get("file_size", 0))
    stream_link = f"{config.STREAM_URL}/stream/{unique_id}"

    watch_url = await watch_link(callback.from_user.id, unique_id)
    watch_line = f"\n\n▶️ [Watch in browser]({watch_url}) (remembers where you stopped)" if watch_url else ""

    if file_doc.get("source") == MEDIA_FOLDER:
        await callback.answer()
        await callback.message.reply_text(
            f"🎬 **{file_name}**\n\n"
            f"📦 **Size:** `{file_size}`\n"
            f"🔗 **Direct Stream / Download (VLC/Browser):**\n`{stream_link}`{watch_line}",
            disable_web_page_preview=True
        )
        return

    if not tg_file_id:
        await callback.answer("Not uploaded to Telegram Vault yet.", show_alert=True)
        await callback.message.reply_text(
            f"ℹ️ **{file_name}** is not backed up to Telegram Vault yet.\n"
            f"🔗 **Direct Stream Link:**\n`{stream_link}`"
        )
        return

    await callback.answer("Delivering file...")

    caption = (
        f"🎬 **{file_name}**\n\n"
        f"📦 **Size:** `{file_size}`\n"
        f"🔗 **Direct Stream / Download (VLC/Browser):**\n`{stream_link}`{watch_line}"
    )

    try:
        await client.send_cached_media(
            chat_id=callback.message.chat.id,
            file_id=tg_file_id,
            caption=caption
        )
    except Exception as e:
        await callback.message.reply_text(f"❌ Failed to deliver file: `{e}`")
