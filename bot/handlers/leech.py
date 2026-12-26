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
    parse_magnet
)
from bot.utils.vm_leech import vm_leech_manager, send_telegram_progress, _format_elapsed

logger = logging.getLogger("LeechHandler")

# Users waiting to paste a magnet link or send a .torrent after running /leech
PENDING_LEECH_INPUT: set[int] = set()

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

async def start_direct_magnet_leech(client: Client, message: Message, raw_magnet: str):
    """Parses, enriches, deduplicates, and immediately queues a pasted magnet on Oracle VM."""
    parsed = parse_magnet(raw_magnet)
    if not parsed:
        await message.reply_text(
            "❌ **Invalid Magnet Link.**\n"
            "Make sure it starts with `magnet:?xt=urn:btih:...`"
        )
        return

    info_hash = parsed["hash"]
    title = parsed["title"]
    magnet = parsed["magnet"]
    languages = parsed.get("languages", "Original Audio")
    task_id = info_hash

    dup_state = vm_leech_manager.is_duplicate(task_id)
    if dup_state:
        await message.reply_text(
            f"⚠️ **Already {dup_state.title()}!**\n\n"
            f"🎬 **Title:** `{title}`\n"
            f"🔑 **Hash:** `{info_hash[:16]}...`\n"
            f"This torrent is already running or queued on Oracle Cloud VM."
        )
        return

    # Save into TORRENT_CACHE so [Copy Magnet Link] works seamlessly
    cache_torrent(parsed)

    # Default OFF for direct pasted magnets (user can toggle ON during download)
    save_to_vault = False
    status_msg = await message.reply_text("⏳ Starting download on Oracle Cloud VM...")

    task_data = {
        "task_id": task_id,
        "title": title,
        "magnet": magnet,
        "size": "Detecting...",
        "seeds": 0,
        "source_type": "magnet",
        "save_to_vault": save_to_vault,
        "allow_any_type": True,
        "user_id": message.from_user.id,
        "chat_id": status_msg.chat.id,
        "message_id": status_msg.id
    }

    enqueue_info = vm_leech_manager.enqueue(task_data)
    status_label = enqueue_info["status"]

    init_text = (
        f"⚡ **Oracle Cloud Native Leech**\n\n"
        f"🎬 **Title:** `{title}`\n"
        f"📦 **Size:** `Detecting...` • 🌱 **Seeds:** `0` • **Vault:** OFF\n"
        f"🔊 **Audio:** `{languages}`\n\n"
        f"🚀 **Live Leech Status:**\n"
        f"`[░░░░░░░░░░░░░░] 0%` • {status_label}...\n"
        f"🌐 **Server:** Oracle Cloud (`140.245.193.224`) • Unblocked P2P\n"
        f"📱 **Mobile Hotspot Data Used:** **0 MB**"
    )
    await status_msg.edit_text(
        init_text,
        reply_markup=_build_direct_leech_markup(task_id=task_id, info_hash=info_hash, save_to_vault=save_to_vault),
        disable_web_page_preview=True
    )

@Client.on_message(filters.command("leech") & filters.private, group=-1)
async def leech_command_handler(client: Client, message: Message):
    """
    /leech — Prompts with ForceReply to wait for a pasted magnet link or .torrent file.
    /leech <magnet> — Starts leeching immediately on Oracle Cloud VM.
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
            await start_direct_magnet_leech(client, message, mag)
        message.stop_propagation()
        return

    PENDING_LEECH_INPUT.add(message.from_user.id)
    await message.reply_text(
        "🧲 **Send Magnet Link or `.torrent` File**\n\n"
        "Paste your `magnet:?xt=urn:btih:...` link below (or upload a `.torrent` file) "
        "to start downloading immediately on Oracle Cloud VM.\n\n"
        "• Default mode: **Direct Link Only** (toggle **Save to Vault** on the progress card if you want a Telegram backup).\n"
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
        # Clear pending wait if user runs another command (except /leech & /cancel handled above)
        PENDING_LEECH_INPUT.discard(message.from_user.id)
        return

    magnets = extract_magnets(text)
    if magnets:
        PENDING_LEECH_INPUT.discard(message.from_user.id)
        for mag in magnets[:3]:
            await start_direct_magnet_leech(client, message, mag)
        if len(magnets) > 3:
            await message.reply_text(f"ℹ️ Queued the first 3 of {len(magnets)} magnet links to protect VM resources.")
        message.stop_propagation()
        return

    if message.from_user.id in PENDING_LEECH_INPUT:
        PENDING_LEECH_INPUT.discard(message.from_user.id)
        await message.reply_text(
            "⚠️ No valid `magnet:?` link detected in that message.\n"
            "Use `/leech` again or paste a `magnet:?xt=urn:btih:...` link / upload a `.torrent` file directly."
        )
        message.stop_propagation()

@Client.on_message(filters.document & filters.private, group=-1)
async def torrent_file_handler(client: Client, message: Message):
    """Handles uploaded .torrent files and immediately starts leeching on Oracle Cloud VM."""
    doc = message.document
    if not doc:
        return
    file_name = (doc.file_name or "").strip()
    mime_type = (doc.mime_type or "").lower()
    is_torrent = file_name.lower().endswith(".torrent") or mime_type == "application/x-bittorrent"
    if not is_torrent:
        return

    if not is_authorized(message.from_user.id):
        await message.reply_text("⛔ Unauthorized.")
        message.stop_propagation()
        return

    PENDING_LEECH_INPUT.discard(message.from_user.id)
    title = file_name[:-8] if file_name.lower().endswith(".torrent") else (file_name or "Torrent File")
    task_id = hashlib.md5(f"{doc.file_unique_id}_{file_name}".encode()).hexdigest()[:16].upper()

    dup_state = vm_leech_manager.is_duplicate(task_id)
    if dup_state:
        await message.reply_text(f"⚠️ This `.torrent` (`{title}`) is already **{dup_state}** on Oracle Cloud VM.")
        message.stop_propagation()
        return

    status_msg = await message.reply_text("⏳ Downloading `.torrent` metadata and starting Oracle VM leech...")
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

    save_to_vault = False
    task_data = {
        "task_id": task_id,
        "title": title,
        "magnet": "",
        "torrent_file_path": downloaded_path,
        "source_type": "torrent_file",
        "size": "Detecting...",
        "seeds": 0,
        "save_to_vault": save_to_vault,
        "allow_any_type": True,
        "user_id": message.from_user.id,
        "chat_id": status_msg.chat.id,
        "message_id": status_msg.id
    }

    enqueue_info = vm_leech_manager.enqueue(task_data)
    status_label = enqueue_info["status"]

    init_text = (
        f"⚡ **Oracle Cloud Native Leech (.torrent)**\n\n"
        f"🎬 **Title:** `{title}`\n"
        f"📦 **Size:** `Detecting...` • 🌱 **Seeds:** `0` • **Vault:** OFF\n\n"
        f"🚀 **Live Leech Status:**\n"
        f"`[░░░░░░░░░░░░░░] 0%` • {status_label}...\n"
        f"🌐 **Server:** Oracle Cloud (`140.245.193.224`) • Unblocked P2P\n"
        f"📱 **Mobile Hotspot Data Used:** **0 MB**"
    )
    await status_msg.edit_text(
        init_text,
        reply_markup=_build_direct_leech_markup(task_id=task_id, info_hash="", save_to_vault=save_to_vault),
        disable_web_page_preview=True
    )
    message.stop_propagation()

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

    if task_id in vm_leech_manager.completed_tasks and task_id not in vm_leech_manager.active_tasks:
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
    send_telegram_progress(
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
        send_telegram_progress(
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
    Native Oracle VM Cloud Leech:
    Downloads torrent on the Oracle Always Free VM with unblocked P2P ports,
    providing direct connections to Indian home seeders (Jio/Airtel CGNAT).
    """
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return

    await callback.answer("Starting Oracle VM Leech...")
    status_msg = await callback.message.edit_text("⏳ Queuing download on Oracle Cloud VM...")

    info_hash = callback.data.replace("leech_vm_", "")
    item = get_torrent_item(info_hash)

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
        f"🌐 **Server:** Oracle Cloud (`140.245.193.224`) • Unblocked P2P\n"
        f"📱 **Mobile Hotspot Data Used:** **0 MB**"
    )
    markup = _build_direct_leech_markup(task_id=info_hash, info_hash=info_hash, save_to_vault=True)
    await status_msg.edit_text(init_text, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^leech_gh_"))
async def leech_gh_callback_handler(client: Client, callback: CallbackQuery):
    """
    GitHub Actions Cloud Leech:
    Dispatches a dedicated cloud runner in Microsoft Azure datacenter.
    """
    if not is_authorized(callback.from_user.id):
        await callback.answer("⛔ Unauthorized.", show_alert=True)
        return

    await callback.answer("Preparing GitHub Cloud Leech...")
    status_msg = await callback.message.edit_text("⏳ Contacting GitHub Actions runner...")

    info_hash = callback.data.replace("leech_gh_", "")
    item = get_torrent_item(info_hash)

    if not item:
        await status_msg.edit_text("❌ Selected torrent session has expired or is no longer available. Please search again.")
        return

    title = item["title"]
    magnet = item["magnet"]
    size = item.get("size", "N/A")
    seeds = item.get("seeds", 0)
    languages = item.get("languages", "Original Audio")

    if not config.GH_TOKEN:
        await status_msg.edit_text(
            "⚠️ **GitHub Actions Token Not Configured:**\n"
            "Please add `GH_TOKEN` in your `.env` or use the **Oracle VM Leech** option."
        )
        return

    init_text = (
        f"☁️ **GitHub Actions Cloud Leech**\n\n"
        f"🎬 **Title:** `{title}`\n"
        f"📦 **Size:** `{size}` • 🌱 **Seeds:** `{seeds}`\n"
        f"🔊 **Audio:** `{languages}`\n\n"
        f"🚀 **Cloud Leech Status:**\n"
        f"`[░░░░░░░░░░░░░░] 0%` • Dispatching Azure Cloud Runner...\n"
        f"📱 **Mobile Hotspot Data Used:** **0 MB**"
    )
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 Copy Magnet Link", callback_data=f"copy_mag_{info_hash}")]
    ])
    await status_msg.edit_text(init_text, reply_markup=markup)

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
                "user_id": callback.from_user.id,
                "chat_id": callback.message.chat.id,
                "message_id": callback.message.id
            }
        }
        res = requests.post(gh_url, json=payload, headers=headers, timeout=10)
        if res.status_code in [200, 204]:
            confirm_text = (
                f"☁️ **GitHub Actions Cloud Leech**\n\n"
                f"🎬 **Title:** `{title}`\n"
                f"📦 **Size:** `{size}` • 🌱 **Seeds:** `{seeds}`\n"
                f"🔊 **Audio:** `{languages}`\n\n"
                f"🚀 **Cloud Leech Dispatched to GitHub Actions!**\n"
                f"⚡ **Speed:** ~80-120 MB/s (Azure Cloud Runner)\n"
                f"📱 **Mobile Hotspot Data Used:** **0 MB**\n\n"
                f"⏳ Downloading in Microsoft Azure cloud. Live progress updates will appear below:"
            )
            await status_msg.edit_text(confirm_text, reply_markup=markup)
        else:
            await status_msg.edit_text(f"⚠️ GitHub Dispatch failed (Status `{res.status_code}`). Please try Oracle VM Leech.")
    except Exception as e:
        await status_msg.edit_text(f"⚠️ Cloud dispatch error: `{e}`. Please try Oracle VM Leech.")

@Client.on_callback_query(filters.regex(r"^leech_([a-fA-F0-9]+)$"))
async def legacy_leech_callback_handler(client: Client, callback: CallbackQuery):
    """Backwards compatibility fallback: routes legacy leech_ callbacks to Oracle VM"""
    callback.data = callback.data.replace("leech_", "leech_vm_")
    await leech_vm_callback_handler(client, callback)
