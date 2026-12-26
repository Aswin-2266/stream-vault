from hydrogram import Client, filters
from hydrogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from bot.handlers.start import is_authorized
from bot.utils.system_stats import collect_system_stats, format_status_message

STATUS_MARKUP = InlineKeyboardMarkup([
    [InlineKeyboardButton("🔄 Refresh", callback_data="refresh_status")]
])

@Client.on_message(filters.command("status") & filters.private)
async def status_command_handler(client: Client, message: Message):
    """Displays live Oracle Cloud VM CPU, RAM, Disk, GPU, Network, and leech queue stats."""
    if not is_authorized(message.from_user.id):
        await message.reply_text("⛔ Unauthorized.")
        return

    stats = collect_system_stats()
    text = format_status_message(stats)
    await message.reply_text(text, reply_markup=STATUS_MARKUP, disable_web_page_preview=True)

@Client.on_callback_query(filters.regex(r"^refresh_status$"))
async def refresh_status_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return

    await callback.answer("Refreshing VM stats...")
    stats = collect_system_stats()
    text = format_status_message(stats)
    try:
        await callback.message.edit_text(text, reply_markup=STATUS_MARKUP, disable_web_page_preview=True)
    except Exception:
        pass
