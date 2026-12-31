import os
import re
import time
import hashlib
import logging
import asyncio
import requests
from hydrogram import Client, filters
from hydrogram.types import (
    Message,
    CallbackQuery,
    ForceReply,
    InlineKeyboardMarkup,
    InlineKeyboardButton
)
import config
from bot.handlers.start import is_authorized
from bot.handlers.indexer import format_size
from bot.utils.torrent import (
    search_torrents,
    get_cached_torrent,
    cache_torrent,
    extract_magnets,
    parse_magnet,
    parse_torrent_file
)
from bot.utils.vm_leech import vm_leech_manager, send_telegram_progress, _format_elapsed

logger = logging.getLogger("LeechHandler")

# Users waiting to paste a magnet link or send a .torrent after running /leech
PENDING_LEECH_INPUT: set[int] = set()

# Pending engine choices (Oracle VM vs GitHub Actions) keyed by task_id
PENDING_DIRECT_SELECTIONS: dict[str, dict] = {}

def get_torrent_item(data_str: str) -> dict | None:
    """Helper to retrieve torrent metadata by hash or query index"""
    item = get_cached_torrent(data_str)
    if not item:
        parts = data_str.split("_", 2)
        if len(parts) >= 3:
            try:
                idx = int(parts[1])
                query = parts[2]
                torrents = search_torrents(query, limit=10)
                if torrents and idx < len(torrents):
                    item = torrents[idx]
            except Exception:
                pass
    return item

def _build_direct_leech_markup(task_id: str, info_hash: str = "", save_to_vault: bool = False) -> InlineKeyboardMarkup:
    toggle_label = "☁️ Vault: ON" if save_to_vault else "⏭️ Vault: OFF"
    rows = [
        [
            InlineKeyboardButton(toggle_label, callback_data=f"tog_vlt_{task_id}"),
            InlineKeyboardButton("🔄 Refresh", callback_data=f"ref_leech_{task_id}"),
            InlineKeyboardButton("🛑 Cancel", callback_data=f"can_leech_{task_id}")
        ]
    ]
    if info_hash:
        rows.append([InlineKeyboardButton("📋 Copy Magnet Link", callback_data=f"copy_mag_{info_hash}")])
    return InlineKeyboardMarkup(rows)

def _build_engine_choice_markup(task_id: str, info_hash: str = "", has_magnet: bool = True) -> InlineKeyboardMarkup:
    engine_row = [InlineKeyboardButton("⚡ Oracle VM", callback_data=f"dl_vm_{task_id}")]
    if has_magnet:
        engine_row.append(InlineKeyboardButton("☁️ GitHub Actions", callback_data=f"dl_gh_{task_id}"))
    rows = [engine_row]
    if info_hash and has_magnet:
        rows.append([InlineKeyboardButton("📋 Copy Magnet Link", callback_data=f"copy_mag_{info_hash}")])
    rows.append([InlineKeyboardButton("✖️ Cancel", callback_data=f"dl_dismiss_{task_id}")])
    return InlineKeyboardMarkup(rows)

def _format_engine_choice_text(selection: dict) -> str:
    title = selection.get("title", "Torrent")
    size = selection.get("size", "Detecting...")
    source_label = "Direct Magnet" if selection.get("source_type") == "magnet" else ".torrent File"
    languages = selection.get("languages", "Original Audio")
    quality = selection.get("quality", "HD")
    info_hash = selection.get("info_hash", "")
    has_magnet = bool(selection.get("magnet"))

    hash_line = f"🔑 **Hash:** `{info_hash[:16]}...`\n" if info_hash else ""
    gh_note = (
        "• **☁️ GitHub Actions:** Azure runner (~80–120 MB/s), fast Telegram Vault upload (~15–30s boot)."
        if (has_magnet and config.GH_TOKEN)
        else (
            "• **☁️ GitHub Actions:** Unavailable (`GH_TOKEN` not configured)."
            if has_magnet
            else "• **☁️ GitHub Actions:** Unavailable (could not decode magnet from `.torrent`)."
        )
    )

    return (
        f"🧭 **Choose Download Path**\n\n"
        f"🎬 **Title:** `{title}`\n"
        f"📦 **Size:** `{size}` • **Source:** `{source_label}`\n"
        f"🔊 **Audio:** `{languages}` • `{quality}`\n"
        f"{hash_line}\n"
        f"• **⚡ Oracle VM (Micro):** Instant direct link (port `7860`, ≤6 MB/s cap), Vault **OFF** by default.\n"
        f"{gh_note}\n\n"
        f"📱 *Mobile Hotspot Data Used:* **0 MB**"
    )

async def prompt_direct_magnet_choice(client: Client, message: Message, raw_magnet: str):
    """Parses magnet and asks user to pick Oracle VM or GitHub Actions before downloading."""
    parsed = parse_magnet(raw_magnet)
    if not parsed:
        await message.reply_text(
            "❌ **Invalid Magnet Link.**\n"
            "Make sure it starts with `magnet:?xt=urn:btih:...`"
        )
        return

    info_hash = parsed["hash"]
    task_id = info_hash

    dup_state = vm_leech_manager.is_duplicate(task_id)
    if dup_state:
        await message.reply_text(
            f"⚠️ **Already {dup_state.title()} on Oracle VM!**\n\n"
            f"🎬 **Title:** `{parsed['title']}`\n"
            f"🔑 **Hash:** `{info_hash[:16]}...`\n"
            f"This torrent is already running or queued on Oracle Cloud VM."
        )
        return

    cache_torrent(parsed)
    selection = {
        "task_id": task_id,
        "info_hash": info_hash,
        "title": parsed["title"],
        "magnet": parsed["magnet"],
        "torrent_file_path": "",
        "source_type": "magnet",
        "size": parsed.get("size", "Detecting..."),
        "seeds": parsed.get("seeds", 0),
        "languages": parsed.get("languages", "Original Audio"),
        "quality": parsed.get("quality", "HD"),
        "allow_any_type": True,
        "user_id": message.from_user.id
    }
    PENDING_DIRECT_SELECTIONS[task_id] = selection

    await message.reply_text(
        _format_engine_choice_text(selection),
        reply_markup=_build_engine_choice_markup(task_id=task_id, info_hash=info_hash, has_magnet=True),
        disable_web_page_preview=True
    )

async def start_vm_leech_from_selection(callback: CallbackQuery, selection: dict):
    task_id = selection["task_id"]
    title = selection["title"]
    magnet = selection.get("magnet", "")
    info_hash = selection.get("info_hash", "") if magnet else ""
    size = selection.get("size", "Detecting...")
    seeds = selection.get("seeds", 0)
    languages = selection.get("languages", "Original Audio")
    source_type = selection.get("source_type", "magnet")
    torrent_file_path = selection.get("torrent_file_path", "")

    dup_state = vm_leech_manager.is_duplicate(task_id)
    if dup_state:
        await callback.message.edit_text(
            f"⚠️ `{title}` is already **{dup_state}** on Oracle Cloud VM."
        )
        return

    save_to_vault = False
    task_data = {
        "task_id": task_id,
        "title": title,
        "magnet": magnet,
        "torrent_file_path": torrent_file_path,
        "source_type": source_type,
        "size": size,
        "seeds": seeds,
        "save_to_vault": save_to_vault,
        "allow_any_type": bool(selection.get("allow_any_type", True)),
        "user_id": callback.from_user.id,
        "chat_id": callback.message.chat.id,
        "message_id": callback.message.id
    }

    enqueue_info = vm_leech_manager.enqueue(task_data)
    status_label = enqueue_info["status"]
    header = "⚡ **Oracle Cloud Native Leech (.torrent)**" if source_type == "torrent_file" else "⚡ **Oracle Cloud Native Leech**"

    init_text = (
        f"{header}\n\n"
        f"🎬 **Title:** `{title}`\n"
        f"📦 **Size:** `{size}` • 🌱 **Seeds:** `{seeds}` • **Vault:** OFF\n"
        f"🔊 **Audio:** `{languages}`\n\n"
        f"🚀 **Live Leech Status:**\n"
        f"`[░░░░░░░░░░░░░░] 0%` • {status_label}...\n"
        f"🌐 **Server:** Oracle Cloud (`{config.SERVER_HOST_LABEL}`) • Micro (~50 Mbps cap)\n"
        f"📱 **Mobile Hotspot Data Used:** **0 MB**"
    )
    await callback.message.edit_text(
        init_text,
        reply_markup=_build_direct_leech_markup(task_id=task_id, info_hash=info_hash, save_to_vault=save_to_vault),
        disable_web_page_preview=True
    )

async def dispatch_github_leech(
    status_msg: Message,
    magnet: str,
    title: str,
    size: str,
    seeds: str,
    languages: str,
    info_hash: str,
    user_id: int,
    allow_any_type: bool = True
):
    """Shared GitHub Actions Azure runner dispatcher for direct and search leeches."""
    if not config.GH_TOKEN:
        await status_msg.edit_text(
            "⚠️ **GitHub Actions Token Not Configured:**\n"
            "Please add `GH_TOKEN` in your `.env` or choose the **Oracle VM** option."
        )
        return

    if not magnet:
        await status_msg.edit_text(
            "⚠️ **Cannot Dispatch to GitHub Actions:**\n"
            "No magnet URI available for this `.torrent` file. Please choose **Oracle VM**."
        )
        return

    buttons = [[InlineKeyboardButton("📋 Copy Magnet Link", callback_data=f"copy_mag_{info_hash}")]] if info_hash else []
    markup = InlineKeyboardMarkup(buttons) if buttons else None

    init_text = (
        f"☁️ **GitHub Actions Cloud Leech**\n\n"
        f"🎬 **Title:** `{title}`\n"
        f"📦 **Size:** `{size}` • 🌱 **Seeds:** `{seeds}`\n"
        f"🔊 **Audio:** `{languages}`\n\n"
        f"🚀 **Cloud Leech Status:**\n"
        f"`[░░░░░░░░░░░░░░] 0%` • Dispatching Azure Cloud Runner...\n"
        f"📱 **Mobile Hotspot Data Used:** **0 MB**"
    )
    await status_msg.edit_text(init_text, reply_markup=markup, disable_web_page_preview=True)

    try:
        gh_url = f"https://api.github.com/repos/{config.GITHUB_REPO}/dispatches"
        headers = {
            "Authorization": f"Bearer {config.GH_TOKEN}",
            "Accept": "application/vnd.github.v3+json"
        }
        payload = {
            "event_type": "leech_torrent",
            "client_payload": {
                "magnet": magnet,
                "title": title,
                "size": str(size),
                "seeds": str(seeds),
                "user_id": user_id,
                "chat_id": status_msg.chat.id,
                "message_id": status_msg.id,
                "allow_any_type": "true" if allow_any_type else "false"
            }
        }
        res = await asyncio.to_thread(requests.post, gh_url, json=payload, headers=headers, timeout=10)
        if res.status_code in [200, 204]:
            confirm_text = (
                f"☁️ **GitHub Actions Cloud Leech**\n\n"
                f"🎬 **Title:** `{title}`\n"
                f"📦 **Size:** `{size}` • 🌱 **Seeds:** `{seeds}`\n"
                f"🔊 **Audio:** `{languages}`\n\n"
                f"🚀 **Cloud Leech Dispatched to GitHub Actions!**\n"
                f"⚡ **Speed:** ~80-120 MB/s (Azure Cloud Runner)\n"
                f"📱 **Mobile Hotspot Data Used:** **0 MB**\n\n"
                f"⏳ Booting runner (~15–30s). Live progress updates will appear here:"
            )
            await status_msg.edit_text(confirm_text, reply_markup=markup, disable_web_page_preview=True)
        else:
            await status_msg.edit_text(
                f"⚠️ GitHub Dispatch failed (Status `{res.status_code}`). Please try **Oracle VM**."
            )
    except Exception as e:
        await status_msg.edit_text(
            f"⚠️ Cloud dispatch error: `{e}`. Please try **Oracle VM**."
        )

@Client.on_message(filters.command("leech") & filters.private, group=-1)
async def leech_command_handler(client: Client, message: Message):
    """
    /leech — Prompts with ForceReply to wait for a pasted magnet link or .torrent file.
    /leech <magnet> — Prompts to choose Oracle VM or GitHub Actions immediately.
    """
    if not is_authorized(message.from_user.id):
        await message.reply_text("⛔ Unauthorized.")
        message.stop_propagation()
        return

    text = message.text or ""
    magnets = extract_magnets(text)
    if magnets:
        PENDING_LEECH_INPUT.discard(message.from_user.id)
        for mag in magnets[:3]:
            await prompt_direct_magnet_choice(client, message, mag)
        message.stop_propagation()
        return

    PENDING_LEECH_INPUT.add(message.from_user.id)
    await message.reply_text(
        "🧲 **Send Magnet Link or `.torrent` File**\n\n"
        "Paste your `magnet:?xt=urn:btih:...` link below (or upload a `.torrent` file).\n"
        "You'll be asked whether to download via **⚡ Oracle VM** or **☁️ GitHub Actions**.\n\n"
        "• Send `/cancel` to exit waiting mode.",
        reply_markup=ForceReply(selective=True, placeholder="magnet:?xt=urn:btih:...")
    )
    message.stop_propagation()

@Client.on_message(filters.command("cancel") & filters.private, group=-1)
async def cancel_wait_handler(client: Client, message: Message):
    if not is_authorized(message.from_user.id):
        message.stop_propagation()
        return
    if message.from_user.id in PENDING_LEECH_INPUT:
        PENDING_LEECH_INPUT.discard(message.from_user.id)
        await message.reply_text("✅ Cancelled waiting for magnet link.")
        message.stop_propagation()

@Client.on_message(filters.text & filters.private, group=-1)
async def direct_magnet_interceptor(client: Client, message: Message):
    """
    High-priority interceptor: catches any pasted magnet:? link in DM before
    search_handler runs, and handles pending /leech replies.
    """
    if not message.from_user or not is_authorized(message.from_user.id):
        return

    text = (message.text or "").strip()
    if text.startswith("/"):
        PENDING_LEECH_INPUT.discard(message.from_user.id)
        return

    magnets = extract_magnets(text)
    if magnets:
        PENDING_LEECH_INPUT.discard(message.from_user.id)
        for mag in magnets[:3]:
            await prompt_direct_magnet_choice(client, message, mag)
        if len(magnets) > 3:
            await message.reply_text(f"ℹ️ Prepared the first 3 of {len(magnets)} magnet links.")
        message.stop_propagation()
        return

    if message.from_user.id in PENDING_LEECH_INPUT:
        PENDING_LEECH_INPUT.discard(message.from_user.id)
        await message.reply_text(
            "⚠️ No valid `magnet:?` link detected in that message.\n"
            "Use `/leech` again or paste a `magnet:?xt=urn:btih:...` link / upload a `.torrent` file directly."
        )
        message.stop_propagation()

async def _is_torrent_document(_, __, message: Message) -> bool:
    doc = message.document
    if not doc:
        return False
    file_name = (doc.file_name or "").strip().lower()
    mime_type = (doc.mime_type or "").lower()
    return file_name.endswith(".torrent") or mime_type == "application/x-bittorrent"

torrent_doc_filter = filters.create(_is_torrent_document)

@Client.on_message(filters.document & filters.private & torrent_doc_filter, group=-1)
async def torrent_file_handler(client: Client, message: Message):
    """Saves uploaded .torrent, decodes metadata/magnet if possible, and prompts engine choice."""
    doc = message.document
    file_name = (doc.file_name or "").strip()

    if not is_authorized(message.from_user.id):
        await message.reply_text("⛔ Unauthorized.")
        message.stop_propagation()
        return

    PENDING_LEECH_INPUT.discard(message.from_user.id)
    fallback_title = file_name[:-8] if file_name.lower().endswith(".torrent") else (file_name or "Torrent File")
    task_id = hashlib.md5(f"{doc.file_unique_id}_{file_name}".encode()).hexdigest()[:16].upper()

    dup_state = vm_leech_manager.is_duplicate(task_id)
    if dup_state:
        await message.reply_text(f"⚠️ This `.torrent` (`{fallback_title}`) is already **{dup_state}** on Oracle Cloud VM.")
        message.stop_propagation()
        return

    status_msg = await message.reply_text("⏳ Reading `.torrent` metadata...")
    torrents_dir = os.path.join(config.DOWNLOAD_DIR, "torrents")
    os.makedirs(torrents_dir, exist_ok=True)
    local_torrent_path = os.path.join(torrents_dir, f"{task_id}.torrent")

    try:
        downloaded_path = await client.download_media(message, file_name=local_torrent_path)
        if not downloaded_path or not os.path.isfile(downloaded_path):
            raise RuntimeError("Failed to save uploaded .torrent file.")
    except Exception as e:
        await status_msg.edit_text(f"❌ Could not read `.torrent` file: `{e}`")
        message.stop_propagation()
        return

    parsed = parse_torrent_file(downloaded_path)
    if parsed:
        info_hash = parsed["hash"]
        magnet = parsed["magnet"]
        title = parsed["title"] or fallback_title
        size = parsed.get("size", "Detecting...")
        languages = parsed.get("languages", "Original Audio")
        quality = parsed.get("quality", "HD")
        cache_torrent(parsed)
    else:
        info_hash = ""
        magnet = ""
        title = fallback_title
        size = "Detecting..."
        languages = "Original Audio"
        quality = "HD"

    selection = {
        "task_id": task_id,
        "info_hash": info_hash,
        "title": title,
        "magnet": magnet,
        "torrent_file_path": downloaded_path,
        "source_type": "torrent_file",
        "size": size,
        "seeds": 0,
        "languages": languages,
        "quality": quality,
        "allow_any_type": True,
        "user_id": message.from_user.id
    }
    PENDING_DIRECT_SELECTIONS[task_id] = selection

    await status_msg.edit_text(
        _format_engine_choice_text(selection),
        reply_markup=_build_engine_choice_markup(
            task_id=task_id,
            info_hash=info_hash,
            has_magnet=bool(magnet)
        ),
        disable_web_page_preview=True
    )
    message.stop_propagation()

@Client.on_callback_query(filters.regex(r"^dl_vm_"))
async def direct_choose_vm_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return

    task_id = callback.data.replace("dl_vm_", "", 1)
    selection = PENDING_DIRECT_SELECTIONS.pop(task_id, None)
    if not selection:
        await callback.answer("Selection expired. Please paste the magnet link again.", show_alert=True)
        return

    await callback.answer("Starting on Oracle VM...")
    await start_vm_leech_from_selection(callback, selection)

@Client.on_callback_query(filters.regex(r"^dl_gh_"))
async def direct_choose_gh_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return

    task_id = callback.data.replace("dl_gh_", "", 1)
    selection = PENDING_DIRECT_SELECTIONS.pop(task_id, None)
    if not selection:
        await callback.answer("Selection expired. Please paste the magnet link again.", show_alert=True)
        return

    # Clean up local .torrent file since GitHub Actions will use the decoded magnet
    torrent_path = selection.get("torrent_file_path", "")
    if torrent_path and os.path.isfile(torrent_path):
        try:
            os.remove(torrent_path)
        except Exception:
            pass

    await callback.answer("Dispatching to GitHub Actions...")
    await dispatch_github_leech(
        status_msg=callback.message,
        magnet=selection.get("magnet", ""),
        title=selection.get("title", "Torrent"),
        size=selection.get("size", "Detecting..."),
        seeds=str(selection.get("seeds", 0)),
        languages=selection.get("languages", "Original Audio"),
        info_hash=selection.get("info_hash", ""),
        user_id=callback.from_user.id,
        allow_any_type=bool(selection.get("allow_any_type", True))
    )

@Client.on_callback_query(filters.regex(r"^dl_dismiss_"))
async def direct_dismiss_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return

    task_id = callback.data.replace("dl_dismiss_", "", 1)
    selection = PENDING_DIRECT_SELECTIONS.pop(task_id, None)
    if selection:
        torrent_path = selection.get("torrent_file_path", "")
        if torrent_path and os.path.isfile(torrent_path):
            try:
                os.remove(torrent_path)
            except Exception:
                pass
    await callback.answer("Cancelled.")
    await callback.message.edit_text("✖️ Download cancelled.")

@Client.on_callback_query(filters.regex(r"^tog_vlt_"))
async def toggle_vault_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return

    task_id = callback.data.replace("tog_vlt_", "", 1)
    new_state = vm_leech_manager.toggle_save_to_vault(task_id)
    if new_state is None:
        await callback.answer("Task is no longer downloading.", show_alert=True)
        return

    task = vm_leech_manager.get_task(task_id) or {}
    magnet = task.get("magnet", "")
    hash_m = re.search(r"urn:btih:([a-zA-Z0-9]+)", magnet, re.IGNORECASE) if magnet else None
    info_hash = hash_m.group(1).upper() if hash_m else ""
    label = "ON (will upload to Vault after download)" if new_state else "OFF (direct link only)"
    await callback.answer(f"Save to Vault: {label}")

    try:
        await callback.message.edit_reply_markup(
            reply_markup=_build_direct_leech_markup(task_id=task_id, info_hash=info_hash, save_to_vault=new_state)
        )
    except Exception:
        pass

@Client.on_callback_query(filters.regex(r"^ref_leech_"))
async def refresh_leech_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return

    task_id = callback.data.replace("ref_leech_", "", 1)
    task = vm_leech_manager.get_task(task_id)
    if not task:
        await callback.answer("Task session expired or no longer active.", show_alert=True)
        return

    if task_id in vm_leech_manager.completed_tasks and task_id not in vm_leech_manager.active_tasks and (task.get("progress") or {}).get("phase") != "uploading":
        await callback.answer("Download already complete!")
        await asyncio.to_thread(
            send_telegram_progress,
            config.BOT_TOKEN,
            callback.message.chat.id,
            callback.message.id,
            title=task.get("title", "Torrent"),
            size=task.get("size", "N/A"),
            seeds=str(task.get("seeds", 0)),
            magnet=task.get("magnet", ""),
            pct=100,
            stream_url=task.get("primary_stream_url", ""),
            download_url=task.get("primary_download_url", ""),
            task_id=task_id,
            phase="done",
            vault_uploaded=bool(task.get("vault_uploaded")),
            has_local_files=bool(task.get("has_local_files")),
            status_text="✅ <b>Download Complete!</b>"
        )
        return

    prog = task.get("progress") or {}
    is_queued = task_id in vm_leech_manager.pending_tasks and task_id not in vm_leech_manager.active_tasks
    phase = "queued" if is_queued else prog.get("phase", "downloading")
    started_at = task.get("started_at")
    elapsed = _format_elapsed(time.time() - started_at) if started_at else prog.get("elapsed", "")

    status_text = prog.get("status_text", "")
    if is_queued:
        status_text = "⏳ <b>Queued on Oracle Cloud VM — waiting for free download slot...</b>"
    elif not status_text and prog.get("pct", 0) == 0:
        status_text = "🔍 <b>Discovering peers &amp; seeders via DHT / trackers...</b>"

    await callback.answer("Refreshed live status!")
    await asyncio.to_thread(
        send_telegram_progress,
        config.BOT_TOKEN,
        callback.message.chat.id,
        callback.message.id,
        title=task.get("title", "Torrent"),
        size=prog.get("size", task.get("size", "N/A")),
        seeds=str(prog.get("seeds", task.get("seeds", 0))),
        magnet=task.get("magnet", ""),
        pct=int(prog.get("pct", 0)),
        speed=prog.get("speed", ""),
        eta=prog.get("eta", ""),
        status_text=status_text,
        task_id=task_id,
        phase=phase,
        save_to_vault=bool(task.get("save_to_vault", False)),
        downloaded=prog.get("downloaded", ""),
        peers=prog.get("peers", ""),
        elapsed=elapsed
    )

@Client.on_callback_query(filters.regex(r"^can_leech_"))
async def cancel_leech_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return

    task_id = callback.data.replace("can_leech_", "", 1)
    task = vm_leech_manager.get_task(task_id) or {}
    cancelled = vm_leech_manager.cancel_task(task_id)
    if not cancelled:
        await callback.answer("Task already finished or cancelled.", show_alert=True)
        return

    await callback.answer("Cancelling download...")
    await asyncio.to_thread(
        send_telegram_progress,
        config.BOT_TOKEN,
        callback.message.chat.id,
        callback.message.id,
        title=task.get("title", "Torrent"),
        size=task.get("size", "N/A"),
        seeds=str(task.get("seeds", 0)),
        magnet=task.get("magnet", ""),
        pct=0,
        task_id=task_id,
        phase="cancelled",
        status_text="🛑 <b>Download Cancelled.</b> Partial files removed from Oracle VM."
    )

@Client.on_callback_query(filters.regex(r"^up_vlt_"))
async def upload_vault_later_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return

    task_id = callback.data.replace("up_vlt_", "", 1)
    await callback.answer("Starting upload to Telegram Vault...")
    res = await vm_leech_manager.upload_completed_to_vault(task_id, client)
    if not res.get("ok"):
        await callback.message.reply_text(f"⚠️ Could not save to Vault: `{res.get('error', 'Unknown error')}`")

@Client.on_callback_query(filters.regex(r"^del_loc_"))
async def delete_local_callback(client: Client, callback: CallbackQuery):
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return

    task_id = callback.data.replace("del_loc_", "", 1)
    record = vm_leech_manager.completed_tasks.get(task_id)
    res = await vm_leech_manager.delete_local_files(task_id)
    if res.get("error"):
        await callback.answer(res["error"], show_alert=True)
        return

    freed = format_size(res.get("freed_bytes", 0))
    await callback.answer(f"Deleted local cache ({freed} freed)!", show_alert=True)

    if record:
        vault_note = (
            "Permanent copy remains safe in Telegram Vault."
            if record.get("vault_uploaded")
            else "Note: Not backed up to Telegram Vault — direct link is now offline."
        )
        await asyncio.to_thread(
            send_telegram_progress,
            config.BOT_TOKEN,
            callback.message.chat.id,
            callback.message.id,
            title=record.get("title", "Torrent"),
            size=record.get("size", "N/A"),
            seeds=str(record.get("seeds", 0)),
            magnet=record.get("magnet", ""),
            pct=100,
            task_id=task_id,
            phase="done",
            vault_uploaded=bool(record.get("vault_uploaded")),
            has_local_files=False,
            status_text=f"🗑️ <b>Local Copy Deleted</b> (Freed {freed})\n{vault_note}"
        )

@Client.on_callback_query(filters.regex(r"^leech_vm_"))
async def leech_vm_callback_handler(client: Client, callback: CallbackQuery):
    """
    Native Oracle VM Cloud Leech (from search results):
    Downloads torrent on the Oracle Always Free VM with unblocked P2P ports.
    """
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return

    await callback.answer("Starting Oracle VM Leech...")
    status_msg = await callback.message.edit_text("⏳ Queuing download on Oracle Cloud VM...")

    info_hash = callback.data.replace("leech_vm_", "")
    item = await asyncio.to_thread(get_torrent_item, info_hash)

    if not item:
        await status_msg.edit_text("❌ Selected torrent session has expired or is no longer available. Please search again.")
        return

    dup_state = vm_leech_manager.is_duplicate(info_hash)
    if dup_state:
        await status_msg.edit_text(f"⚠️ `{item['title']}` is already **{dup_state}** on Oracle Cloud VM.")
        return

    title = item["title"]
    magnet = item["magnet"]
    size = item.get("size", "N/A")
    seeds = item.get("seeds", 0)
    languages = item.get("languages", "Original Audio")

    task_data = {
        "task_id": info_hash,
        "title": title,
        "magnet": magnet,
        "size": size,
        "seeds": seeds,
        "source_type": "magnet",
        "save_to_vault": True,
        "allow_any_type": False,
        "user_id": callback.from_user.id,
        "chat_id": callback.message.chat.id,
        "message_id": callback.message.id
    }

    enqueue_info = vm_leech_manager.enqueue(task_data)
    status_label = enqueue_info["status"]

    init_text = (
        f"⚡ **Oracle Cloud Native Leech**\n\n"
        f"🎬 **Title:** `{title}`\n"
        f"📦 **Size:** `{size}` • 🌱 **Seeds:** `{seeds}` • **Vault:** ON\n"
        f"🔊 **Audio:** `{languages}`\n\n"
        f"🚀 **Live Leech Status:**\n"
        f"`[░░░░░░░░░░░░░░] 0%` • {status_label}...\n"
        f"🌐 **Server:** Oracle Cloud (`{config.SERVER_HOST_LABEL}`) • Micro (~50 Mbps cap)\n"
        f"📱 **Mobile Hotspot Data Used:** **0 MB**"
    )
    markup = _build_direct_leech_markup(task_id=info_hash, info_hash=info_hash, save_to_vault=True)
    await status_msg.edit_text(init_text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^leech_gh_"))
async def leech_gh_callback_handler(client: Client, callback: CallbackQuery):
    """
    GitHub Actions Cloud Leech (from search results):
    Dispatches a dedicated cloud runner in Microsoft Azure datacenter.
    """
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return

    await callback.answer("Preparing GitHub Cloud Leech...")
    status_msg = await callback.message.edit_text("⏳ Contacting GitHub Actions runner...")

    info_hash = callback.data.replace("leech_gh_", "")
    item = await asyncio.to_thread(get_torrent_item, info_hash)

    if not item:
        await status_msg.edit_text("❌ Selected torrent session has expired or is no longer available. Please search again.")
        return

    await dispatch_github_leech(
        status_msg=status_msg,
        magnet=item["magnet"],
        title=item["title"],
        size=item.get("size", "N/A"),
        seeds=str(item.get("seeds", 0)),
        languages=item.get("languages", "Original Audio"),
        info_hash=info_hash,
        user_id=callback.from_user.id,
        allow_any_type=False
    )

@Client.on_callback_query(filters.regex(r"^leech_([a-fA-F0-9]+)$"))
async def legacy_leech_callback_handler(client: Client, callback: CallbackQuery):
    """Backwards compatibility fallback: routes legacy leech_ callbacks to Oracle VM"""
    callback.data = callback.data.replace("leech_", "leech_vm_")
    await leech_vm_callback_handler(client, callback)
