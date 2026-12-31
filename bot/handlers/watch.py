import html
import logging
import secrets

from hydrogram import Client, filters
from hydrogram.enums import ParseMode
from hydrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
from bot.handlers.start import is_authorized
from bot.utils import subtitles
from bot.utils.database import db
from bot.utils.library import search_library
from bot.utils.player import clock, display_title
from bot.utils.titles import parse_file_name

logger = logging.getLogger("WatchHandler")

LIST_LENGTH = 10
_MAX_PENDING = 50
# Subtitles waiting for the user to say which video they belong to.
_pending_subtitles: dict[str, dict] = {}


async def _send_list(message: Message, finished: bool | None, heading: str, empty: str) -> None:
    if not is_authorized(message.from_user.id):
        await message.reply_text("⛔ Unauthorized.")
        return
    lines = []
    for watch, file_doc in await db.list_watches(message.from_user.id, finished, LIST_LENGTH):
        if watch["finished"]:
            state = "watched"
        else:
            state = f"{clock(watch['duration'] - watch['position'])} left"
        url = html.escape(f"{config.STREAM_URL}/watch/{watch['token']}")
        lines.append(f"▶️ <a href=\"{url}\">{html.escape(display_title(file_doc))}</a> · {state}")
    text = f"<b>{heading}</b>\n\n" + "\n".join(lines) if lines else empty
    await message.reply_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


@Client.on_message(filters.command("continue") & filters.private)
async def continue_watching_handler(client: Client, message: Message):
    """Lists videos this person started in the web player and has not finished."""
    await _send_list(message, False, "Continue watching", "Nothing to continue. Open a video with its “Watch” link first.")


@Client.on_message(filters.command("history") & filters.private)
async def history_handler(client: Client, message: Message):
    """Lists everything this person played in the web player, most recent first."""
    await _send_list(message, None, "Watch history", "You have not played anything in the web player yet.")


async def _is_subtitle_document(_, __, message: Message) -> bool:
    doc = message.document
    if not doc:
        return False
    return (doc.file_name or "").lower().endswith(subtitles.SUBTITLE_EXTENSIONS)

subtitle_doc_filter = filters.create(_is_subtitle_document)

@Client.on_message(filters.document & filters.private & subtitle_doc_filter, group=-1)
async def subtitle_file_handler(client: Client, message: Message):
    """Attaches a .srt or .vtt file to the video it belongs to."""
    file_name = message.document.file_name or ""
    if not is_authorized(message.from_user.id):
        await message.reply_text("⛔ Unauthorized.")
        message.stop_propagation()
        return
    if (message.document.file_size or 0) > subtitles.MAX_BYTES:
        await message.reply_text("❌ That subtitle file is over 5 MB, so it was not added.")
        message.stop_propagation()
        return
    try:
        data = await client.download_media(message, in_memory=True)
        vtt = subtitles.to_vtt(bytes(data.getbuffer()))
    except Exception as e:
        logger.warning(f"Could not read subtitle file: {type(e).__name__}: {e}")
        await message.reply_text("❌ That file could not be read as subtitles.")
        message.stop_propagation()
        return

    base, language = subtitles.split_name(file_name)
    item = subtitles.track(language, vtt=vtt)
    parsed = parse_file_name(base + ".srt")
    query = f"{parsed['title']} {parsed['year'] or ''}".strip()
    videos = (await search_library(query)).files if query else []
    same_name = [v for v in videos if v["file_name"].rpartition(".")[0].lower() == base.lower()]
    videos = same_name or videos

    if not videos:
        await message.reply_text(
            f"❌ No video in your vault matches `{file_name}`.\n"
            "Name the subtitle file like the video, then send it again."
        )
    elif len(videos) == 1:
        await db.add_subtitle(videos[0]["unique_id"], item)
        await message.reply_text(f"✅ {item['label']} added to **{display_title(videos[0])}**.")
    else:
        if len(_pending_subtitles) >= _MAX_PENDING:
            _pending_subtitles.pop(next(iter(_pending_subtitles)))
        key = secrets.token_hex(4)
        videos = videos[:8]
        _pending_subtitles[key] = {"user_id": message.from_user.id, "item": item, "videos": videos}
        buttons = [
            [InlineKeyboardButton(v["file_name"][:60], callback_data=f"subs_{key}_{i}")] for i, v in enumerate(videos)
        ]
        await message.reply_text("Which video are these subtitles for?", reply_markup=InlineKeyboardMarkup(buttons))
    message.stop_propagation()


@Client.on_callback_query(filters.regex(r"^subs_"))
async def choose_subtitle_video_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return
    _, key, index = callback.data.split("_")
    pending = _pending_subtitles.get(key)
    if not pending or pending["user_id"] != callback.from_user.id:
        await callback.answer("Please send the subtitle file again.", show_alert=True)
        return
    del _pending_subtitles[key]
    video = pending["videos"][int(index)]
    await db.add_subtitle(video["unique_id"], pending["item"])
    await callback.answer()
    await callback.message.edit_text(f"✅ {pending['item']['label']} added to **{video['file_name']}**.")
