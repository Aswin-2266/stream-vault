import asyncio
import logging
import shutil

from hydrogram import Client, filters
from hydrogram.types import Message

from bot.handlers.start import is_authorized
from bot.utils import library, tmdb
from bot.utils.media_folder import scan_media_folder

logger = logging.getLogger("LibraryHandler")

# asyncio keeps only weak references to tasks, so hold them until they finish.
_background_tasks: set[asyncio.Task] = set()


def refresh_in_background(file_info: dict) -> None:
    """Looks up film details for a newly saved file without delaying the reply."""
    async def run() -> None:
        try:
            await library.refresh_file(file_info)
        except Exception as e:
            logger.warning(f"Could not look up {file_info.get('unique_id')}: {type(e).__name__}: {e}")

    task = asyncio.create_task(run())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


@Client.on_message(filters.command("refresh") & filters.private)
async def refresh_library_handler(client: Client, message: Message):
    """Scans the media folder, then finds details for every vault file that lacks them."""
    if not is_authorized(message.from_user.id):
        await message.reply_text("⛔ Unauthorized.")
        return
    if library.refresh_running():
        await message.reply_text("⏳ A library refresh is already running.")
        return

    status = await message.reply_text("🔄 Refreshing library details...")

    async def show_progress(counts: dict, total: int) -> None:
        try:
            await status.edit_text(f"🔄 Refreshing library: `{counts['checked']}` of `{total}` files")
        except Exception:
            pass

    changes = await scan_media_folder()
    counts = await library.refresh_library(show_progress)
    lines = [
        "✅ **Library refreshed**\n",
        f"• Files checked: `{counts['checked']}`",
        f"• Films identified: `{counts['identified']}`",
    ]
    if any(changes.values()):
        lines.append(f"• Media folder: `{changes['added']}` added, `{changes['removed']}` removed")
    if counts["failed"]:
        lines.append(f"• Failed: `{counts['failed']}` (see /logs)")
    if not tmdb.is_configured():
        lines.append("\n💡 Set `TMDB_API_KEY` to identify films by title and year.")
    if not shutil.which("ffprobe"):
        lines.append("\n💡 Install `ffmpeg` on the server to read audio languages.")
    await status.edit_text("\n".join(lines))
