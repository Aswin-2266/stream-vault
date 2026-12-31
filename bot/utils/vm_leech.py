import os
import re
import math
import time
import html
import shutil
import asyncio
import hashlib
import secrets
import logging
import mimetypes
import subprocess
import requests
from hydrogram import Client
import config
from bot.utils.database import db
from bot.utils.cleaner import clean_storage
from bot.utils.fast_upload import fast_send_document, NonBlockingProgressReporter
from bot.handlers.indexer import format_size

logger = logging.getLogger("VMLeech")

# Safe Telegram Free Upload limit (1.95 GB)
TELEGRAM_MAX_BYTES = 1950 * 1024 * 1024
VIDEO_EXTS = (".mp4", ".mkv", ".avi", ".webm", ".ts", ".m4v", ".mov")
IGNORED_META_EXTS = (".aria2",)

def make_progress_bar(pct: int, length: int = 14) -> str:
    pct = max(0, min(100, int(pct)))
    filled = int(round(length * pct / 100))
    return "█" * filled + "░" * (length - filled)

def guess_mime_type(file_path: str) -> str:
    mime, _ = mimetypes.guess_type(file_path)
    return mime or "application/octet-stream"

_PCT_PATTERN = re.compile(r'\((\d{1,3})%\)')
_BYTES_PATTERN = re.compile(r'([0-9.]+(?:B|KiB|MiB|GiB|TiB|KB|MB|GB))/([0-9.]+(?:B|KiB|MiB|GiB|TiB|KB|MB|GB))')
_DL_PATTERN = re.compile(r'DL:([^\s\]]+)')
_ETA_PATTERN = re.compile(r'ETA:([^\s\]]+)')
_CN_PATTERN = re.compile(r'CN:(\d+)')
_SD_PATTERN = re.compile(r'SEED:(\d+)')

def parse_aria2c_progress_line(line_str: str, default_size: str = "Detecting...", default_seeds: str = "0", last_pct: int = 0) -> dict | None:
    """
    Parses a single aria2c stdout status line.
    Properly treats [METADATA] lines as 0% so tiny metadata reaching (100%)
    never makes the Telegram progress bar appear stuck at 100% or overwrite real file size.
    """
    if not line_str:
        return None

    is_metadata = "[METADATA]" in line_str.upper() or "METADATA" in line_str.upper() and "B/" in line_str.upper()
    pct_match = _PCT_PATTERN.search(line_str)
    bytes_match = _BYTES_PATTERN.search(line_str)
    dl_match = _DL_PATTERN.search(line_str)
    eta_match = _ETA_PATTERN.search(line_str)
    cn_match = _CN_PATTERN.search(line_str)
    sd_match = _SD_PATTERN.search(line_str)

    if not (is_metadata or pct_match or dl_match or cn_match or sd_match):
        return None

    speed = dl_match.group(1) if dl_match else ""
    eta = eta_match.group(1) if eta_match else ""
    peers = cn_match.group(1) if cn_match else ""
    active_seeds = sd_match.group(1) if sd_match else str(default_seeds)

    if is_metadata:
        return {
            "is_metadata": True,
            "pct": 0,
            "speed": speed,
            "eta": "",
            "peers": peers,
            "seeds": active_seeds,
            "downloaded": "",
            "size": default_size,
            "status_text": "🔍 <b>Fetching torrent metadata from DHT / peers...</b>"
        }

    pct = int(pct_match.group(1)) if pct_match else max(last_pct, 0)
    downloaded_str = ""
    display_size = default_size

    if bytes_match:
        downloaded_str = f"{bytes_match.group(1)} / {bytes_match.group(2)}"
        total_part = bytes_match.group(2)
        if total_part and (default_size in ("Detecting...", "N/A", "") or "B" in total_part):
            display_size = total_part

    if pct == 0 and (not speed or speed in ("0B", "0KiB")):
        if peers in ("0", ""):
            status_text = "🔍 <b>Discovering peers &amp; seeders via DHT / trackers...</b>"
        else:
            status_text = f"⏳ <b>Connected to {peers} peer(s) ({active_seeds} seed(s)) — waiting for data...</b>"
    else:
        status_text = ""

    return {
        "is_metadata": False,
        "pct": pct,
        "speed": speed,
        "eta": eta,
        "peers": peers,
        "seeds": active_seeds,
        "downloaded": downloaded_str,
        "size": display_size,
        "status_text": status_text
    }

def _build_inline_keyboard(
    task_id: str = "",
    info_hash: str = "",
    phase: str = "downloading",
    save_to_vault: bool = False,
    vault_uploaded: bool = False,
    has_local_files: bool = False
) -> list[list[dict]]:
    keyboard: list[list[dict]] = []

    if phase in ("queued", "downloading") and task_id:
        toggle_label = "☁️ Vault: ON" if save_to_vault else "⏭️ Vault: OFF"
        keyboard.append([
            {"text": toggle_label, "callback_data": f"tog_vlt_{task_id}"},
            {"text": "🔄 Refresh", "callback_data": f"ref_leech_{task_id}"},
            {"text": "🛑 Cancel", "callback_data": f"can_leech_{task_id}"}
        ])
    elif phase == "uploading" and task_id:
        keyboard.append([
            {"text": "🔄 Refresh", "callback_data": f"ref_leech_{task_id}"}
        ])
    elif phase == "done" and task_id:
        action_row = []
        if not vault_uploaded and has_local_files:
            action_row.append({"text": "☁️ Save to Vault", "callback_data": f"up_vlt_{task_id}"})
        if has_local_files:
            action_row.append({"text": "🗑️ Delete Local", "callback_data": f"del_loc_{task_id}"})
        if action_row:
            keyboard.append(action_row)

    if info_hash:
        keyboard.append([{"text": "📋 Copy Magnet Link", "callback_data": f"copy_mag_{info_hash}"}])

    return keyboard

def _format_elapsed(seconds: float) -> str:
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"

def send_telegram_progress(
    bot_token: str,
    chat_id: int,
    message_id: int,
    title: str,
    size: str,
    seeds: str,
    magnet: str,
    pct: int,
    speed: str = "",
    eta: str = "",
    status_text: str = "",
    is_failed: bool = False,
    stream_url: str = "",
    download_url: str = "",
    task_id: str = "",
    phase: str = "",
    save_to_vault: bool = False,
    vault_uploaded: bool = False,
    has_local_files: bool = False,
    downloaded: str = "",
    peers: str = "",
    elapsed: str = ""
):
    """Sends a fast, non-blocking HTTP REST call to edit the Telegram message with live progress."""
    if not (bot_token and chat_id and message_id):
        return

    bar = make_progress_bar(pct)
    meta_parts = []
    if downloaded:
        meta_parts.append(f"📥 <code>{html.escape(downloaded)}</code>")
    if speed:
        meta_parts.append(f"🚀 <code>{html.escape(speed)}/s</code>")
    if eta:
        meta_parts.append(f"⏳ ETA: <code>{html.escape(eta)}</code>")
    if peers:
        meta_parts.append(f"👥 Peers: <code>{html.escape(peers)}</code>")
    extra_metrics = ("\n" + " • ".join(meta_parts)) if meta_parts else ""

    if not status_text:
        status_line = f"<code>[{bar}] {pct}%</code>{extra_metrics}"
    else:
        status_line = f"<code>[{bar}] {pct}%</code>{extra_metrics}\n{status_text}"

    stream_section = ""
    if stream_url:
        stream_section += f"\n🔗 <b>Direct Stream Link:</b>\n<code>{html.escape(stream_url)}</code>\n"
    if download_url and download_url != stream_url:
        stream_section += f"⬇️ <b>Direct Download Link:</b>\n<code>{html.escape(download_url)}</code>\n"

    vault_badge = ""
    if phase in ("queued", "downloading"):
        vault_badge = f" • <b>Vault:</b> {'ON' if save_to_vault else 'OFF'}"

    footer_time = ""
    if phase in ("queued", "downloading", "uploading"):
        ts = time.strftime("%H:%M:%S")
        el_txt = f" • Elapsed: <code>{html.escape(elapsed)}</code>" if elapsed else ""
        footer_time = f"\n🕒 <i>Updated: {ts} UTC</i>{el_txt}"

    html_text = (
        f"⚡ <b>Oracle Cloud Native Leech</b>\n\n"
        f"🎬 <b>Title:</b> <code>{html.escape(title)}</code>\n"
        f"📦 <b>Size:</b> <code>{html.escape(str(size))}</code> • 🌱 <b>Seeds:</b> <code>{html.escape(str(seeds))}</code>{vault_badge}\n\n"
        f"🚀 <b>Live Leech Status:</b>\n"
        f"{status_line}\n"
        f"{stream_section}"
        f"🌐 <b>Server:</b> Oracle Cloud (<code>{html.escape(config.SERVER_HOST_LABEL)}</code>)\n"
        f"📱 <b>Mobile Hotspot Data Used:</b> <b>0 MB</b>{footer_time}"
    )

    # Extract hash for the Copy Magnet button
    info_hash = ""
    if magnet:
        hash_m = re.search(r"urn:btih:([a-zA-Z0-9]+)", magnet, re.IGNORECASE)
        info_hash = hash_m.group(1).upper() if hash_m else ""

    effective_phase = phase
    if not effective_phase:
        if is_failed:
            effective_phase = "failed"
        elif pct >= 100 and stream_url:
            effective_phase = "done"
        else:
            effective_phase = "downloading"

    keyboard = _build_inline_keyboard(
        task_id=task_id,
        info_hash=info_hash,
        phase=effective_phase,
        save_to_vault=save_to_vault,
        vault_uploaded=vault_uploaded,
        has_local_files=has_local_files
    )

    url = f"https://api.telegram.org/bot{bot_token}/editMessageText"
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    if keyboard:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    try:
        res = requests.post(url, json=payload, timeout=5)
        if res.status_code == 429:
            retry_after = res.json().get("parameters", {}).get("retry_after", 1.5)
            time.sleep(retry_after)
            res = requests.post(url, json=payload, timeout=5)
        if res.status_code != 200 and "message is not modified" not in res.text:
            safe_body = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot[REDACTED]", res.text[:200])
            logger.warning(f"Telegram progress edit returned {res.status_code}: {safe_body}")
    except Exception as e:
        # Never log raw requests exceptions because they embed the Bot API URL containing BOT_TOKEN
        logger.warning(f"Telegram progress edit failed: {type(e).__name__}")

def find_all_video_files(download_dir: str) -> list[str]:
    video_files = []
    for root, _, files in os.walk(download_dir):
        for f in files:
            p = os.path.join(root, f)
            if f.lower().endswith(VIDEO_EXTS):
                size = os.path.getsize(p)
                video_files.append((p, size))

    if not video_files:
        raise FileNotFoundError("Download completed but no valid video files found.")

    # Filter out sample/trailer clips (< 25 MB) if larger main files exist
    main_files = [p for p, size in video_files if size >= 25 * 1024 * 1024]
    if not main_files:
        main_files = [p for p, size in video_files]

    main_files.sort(key=lambda x: os.path.basename(x).lower())
    return main_files

def find_download_files(download_dir: str, allow_any_type: bool = False) -> list[str]:
    """
    Finds downloaded payload files.
    When allow_any_type=False, behaves identically to find_all_video_files().
    When allow_any_type=True, accepts any file type (skipping .aria2 control files)
    while still ignoring tiny (<25 MB) sample video clips if larger video files exist.
    """
    if not allow_any_type:
        return find_all_video_files(download_dir)

    all_files = []
    for root, _, files in os.walk(download_dir):
        for f in files:
            if f.lower().endswith(IGNORED_META_EXTS):
                continue
            p = os.path.join(root, f)
            if not os.path.isfile(p):
                continue
            all_files.append((p, os.path.getsize(p)))

    if not all_files:
        raise FileNotFoundError("Download completed but no files were found.")

    # Exclude leftover .torrent metadata files if actual payload files exist
    non_torrent = [(p, sz) for p, sz in all_files if not p.lower().endswith(".torrent")]
    if non_torrent:
        all_files = non_torrent

    # If larger video files exist (>=25 MB), skip tiny sample/trailer video clips (<25 MB)
    has_main_video = any(p.lower().endswith(VIDEO_EXTS) and sz >= 25 * 1024 * 1024 for p, sz in all_files)
    if has_main_video:
        filtered = []
        for p, sz in all_files:
            if p.lower().endswith(VIDEO_EXTS) and sz < 25 * 1024 * 1024:
                continue
            filtered.append(p)
        result = filtered
    else:
        result = [p for p, _ in all_files]

    result.sort(key=lambda x: os.path.basename(x).lower())
    return result

def split_video_lossless(file_path: str) -> list[str]:
    file_size = os.path.getsize(file_path)
    if file_size <= TELEGRAM_MAX_BYTES:
        return [file_path]

    if not file_path.lower().endswith(VIDEO_EXTS):
        return [file_path]

    logger.info(f"File exceeds 1.95 GB ({format_size(file_size)}). Performing lossless ffmpeg split...")
    duration = 0.0
    try:
        cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", file_path]
        res = subprocess.check_output(cmd, stderr=subprocess.DEVNULL).decode().strip()
        duration = float(res)
    except Exception as e:
        logger.warning(f"ffprobe duration lookup failed: {e}")

    num_parts = math.ceil(file_size / TELEGRAM_MAX_BYTES)
    if num_parts < 2 or duration <= 0:
        return [file_path]

    segment_time = duration / num_parts
    base_name, ext = os.path.splitext(file_path)
    out_pattern = f"{base_name}.part%02d{ext}"

    split_cmd = [
        "ffmpeg", "-y", "-i", file_path,
        "-c", "copy", "-map", "0",
        "-f", "segment", "-segment_time", str(segment_time),
        "-reset_timestamps", "1",
        out_pattern
    ]
    directory = os.path.dirname(file_path) or "."
    base_fn = os.path.basename(base_name)

    def _cleanup_partial_parts():
        for f in os.listdir(directory):
            if f.startswith(base_fn + ".part") and f.endswith(ext):
                try:
                    os.remove(os.path.join(directory, f))
                except Exception:
                    pass

    try:
        subprocess.run(split_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
    except Exception as e:
        _cleanup_partial_parts()
        logger.error(f"ffmpeg split execution failed for {os.path.basename(file_path)}: {type(e).__name__}")
        raise RuntimeError(f"Video splitting failed for {os.path.basename(file_path)}; partial parts removed.") from e

    parts = []
    for f in sorted(os.listdir(directory)):
        if f.startswith(base_fn + ".part") and f.endswith(ext):
            part_p = os.path.join(directory, f)
            if os.path.getsize(part_p) > 0:
                parts.append(part_p)
            else:
                try:
                    os.remove(part_p)
                except Exception:
                    pass

    if not parts:
        raise RuntimeError(f"Video splitting produced no valid output parts for {os.path.basename(file_path)}.")

    return parts

class VMLeechManager:
    """
    Manages native asynchronous torrent downloads on the Oracle Cloud VM.
    Enforces maximum concurrent downloads (MAX_PARALLEL_DOWNLOADS) with queueing,
    live Vault-upload toggle, cancellation, post-download Vault backup, and local cleanup.
    """
    def __init__(self):
        self.semaphore = asyncio.Semaphore(config.MAX_PARALLEL_DOWNLOADS)
        self.active_tasks: dict[str, dict] = {}
        self.pending_tasks: dict[str, dict] = {}
        self.completed_tasks: dict[str, dict] = {}
        self.running_procs: dict[str, asyncio.subprocess.Process] = {}
        self.cancelled_tasks: set[str] = set()
        self.vault_upload_locks: set[str] = set()
        self.queue: asyncio.Queue = asyncio.Queue()
        self._worker_running = False
        self.bot_start_time: float = time.time()

    async def start_worker(self):
        if self._worker_running:
            return
        self._worker_running = True
        logger.info(f"VM Leech Worker initialized (Max Concurrent: {config.MAX_PARALLEL_DOWNLOADS}).")
        while True:
            task_data = await self.queue.get()
            asyncio.create_task(self._execute_task(task_data))

    def is_duplicate(self, task_id: str) -> str | None:
        if task_id in self.active_tasks:
            return "active"
        if task_id in self.pending_tasks:
            return "queued"
        return None

    def get_task(self, task_id: str) -> dict | None:
        return (
            self.active_tasks.get(task_id)
            or self.pending_tasks.get(task_id)
            or self.completed_tasks.get(task_id)
        )

    def toggle_save_to_vault(self, task_id: str) -> bool | None:
        task = self.active_tasks.get(task_id) or self.pending_tasks.get(task_id)
        if not task:
            return None
        new_val = not bool(task.get("save_to_vault", False))
        task["save_to_vault"] = new_val
        return new_val

    def cancel_task(self, task_id: str) -> bool:
        """Marks a queued or active task as cancelled and terminates its aria2c process."""
        found = False
        if task_id in self.pending_tasks:
            self.pending_tasks.pop(task_id, None)
            self.cancelled_tasks.add(task_id)
            found = True
        if task_id in self.active_tasks:
            self.cancelled_tasks.add(task_id)
            found = True

        proc = self.running_procs.get(task_id)
        if proc and proc.returncode is None:
            try:
                proc.terminate()
            except Exception as e:
                logger.warning(f"Failed to terminate aria2c for {task_id}: {e}")
            found = True

        return found

    def enqueue(self, task_data: dict) -> dict:
        """
        Adds a torrent task to the queue and returns slot/waiting position details.
        """
        task_id = task_data.get("task_id", str(time.time()))
        task_data.setdefault("save_to_vault", True)
        task_data.setdefault("allow_any_type", False)
        task_data.setdefault("source_type", "magnet")

        # Reset stale cancellation marker if re-enqueued
        self.cancelled_tasks.discard(task_id)

        active_count = len(self.active_tasks)
        max_slots = config.MAX_PARALLEL_DOWNLOADS
        if active_count < max_slots:
            slot_num = active_count + 1
            status_desc = f"Active Leech (Slot {slot_num}/{max_slots})"
            is_active = True
        else:
            q_pos = len(self.pending_tasks) + 1
            status_desc = f"Queued on Oracle VM (Position #{q_pos} in waiting line)"
            is_active = False

        self.pending_tasks[task_id] = task_data
        self.queue.put_nowait(task_data)
        return {
            "is_active": is_active,
            "status": status_desc,
            "active_count": active_count,
            "queue_size": self.queue.qsize()
        }

    def _cleanup_task_dir(self, task_dir: str, torrent_file_path: str = ""):
        if task_dir and os.path.isdir(task_dir):
            try:
                shutil.rmtree(task_dir, ignore_errors=True)
            except Exception as e:
                logger.warning(f"Could not remove task dir {task_dir}: {e}")
        if torrent_file_path and os.path.isfile(torrent_file_path):
            try:
                os.remove(torrent_file_path)
            except Exception as e:
                logger.warning(f"Could not remove torrent file {torrent_file_path}: {e}")

    async def delete_local_files(self, task_id: str) -> dict:
        """Deletes local VM files for a completed task and clears local_path in MongoDB."""
        record = self.completed_tasks.get(task_id)
        if not record:
            return {"deleted_files": 0, "freed_bytes": 0, "error": "Task not found or already cleaned."}

        task_dir = record.get("task_dir", "")
        freed_bytes = 0
        deleted_files = 0

        if task_dir and os.path.isdir(task_dir):
            for root, _, files in os.walk(task_dir):
                for f in files:
                    p = os.path.join(root, f)
                    try:
                        freed_bytes += os.path.getsize(p)
                        deleted_files += 1
                    except Exception:
                        pass
            shutil.rmtree(task_dir, ignore_errors=True)

        for uid in record.get("unique_ids", []):
            try:
                await db.clear_local_path(uid)
            except Exception as e:
                logger.warning(f"Could not clear local_path for {uid}: {e}")

        record["has_local_files"] = False
        return {"deleted_files": deleted_files, "freed_bytes": freed_bytes}

    async def upload_completed_to_vault(self, task_id: str, bot: Client) -> dict:
        """Uploads a completed task's local files to Telegram Vault."""
        if task_id in self.vault_upload_locks:
            return {"ok": False, "error": "Vault upload already in progress."}

        record = self.completed_tasks.get(task_id)
        if not record:
            return {"ok": False, "error": "Task session expired or not found."}
        if record.get("vault_uploaded"):
            return {"ok": False, "error": "Already backed up to Telegram Vault."}
        if not record.get("has_local_files"):
            return {"ok": False, "error": "Local files have already been deleted."}

        files = [f for f in record.get("files", []) if os.path.isfile(f)]
        if not files:
            record["has_local_files"] = False
            return {"ok": False, "error": "Local files are no longer present on disk."}

        self.vault_upload_locks.add(task_id)
        try:
            await self._upload_files_to_vault(
                bot=bot,
                task_id=task_id,
                files=files,
                pre_unique_map=record.get("pre_unique_map", {}),
                title=record["title"],
                size=record["size"],
                seeds=record["seeds"],
                magnet=record.get("magnet", ""),
                chat_id=record["chat_id"],
                message_id=record["message_id"],
                user_id=record.get("user_id"),
                primary_stream_url=record.get("primary_stream_url", ""),
                primary_download_url=record.get("primary_download_url", "")
            )
            record["vault_uploaded"] = True
            send_telegram_progress(
                config.BOT_TOKEN, record["chat_id"], record["message_id"],
                title=record["title"], size=record["size"], seeds=record["seeds"],
                magnet=record.get("magnet", ""),
                pct=100,
                stream_url=record.get("primary_stream_url", ""),
                download_url=record.get("primary_download_url", ""),
                task_id=task_id,
                phase="done",
                vault_uploaded=True,
                has_local_files=record.get("has_local_files", True),
                status_text="🎉 <b>Download &amp; Vault Backup Complete!</b>\nDirect link active &amp; permanent copy saved in Telegram Vault."
            )
            return {"ok": True}
        except Exception as e:
            logger.error(f"Vault upload failed for {task_id}: {e}")
            return {"ok": False, "error": str(e)}
        finally:
            self.vault_upload_locks.discard(task_id)

    async def _upload_files_to_vault(
        self,
        bot: Client,
        task_id: str,
        files: list[str],
        pre_unique_map: dict[str, str],
        title: str,
        size: str,
        seeds: str,
        magnet: str,
        chat_id: int,
        message_id: int,
        user_id: int | None,
        primary_stream_url: str,
        primary_download_url: str
    ):
        skipped_oversized = []
        for vid_idx, file_path in enumerate(files, start=1):
            file_label = f"[{vid_idx}/{len(files)}] " if len(files) > 1 else ""
            raw_size = os.path.getsize(file_path)
            is_video = file_path.lower().endswith(VIDEO_EXTS)

            if raw_size > TELEGRAM_MAX_BYTES and not is_video:
                skipped_oversized.append(os.path.basename(file_path))
                if user_id:
                    await bot.send_message(
                        chat_id=user_id,
                        text=(
                            f"⚠️ **Skipped Vault Backup (File > 1.95 GB):** `{os.path.basename(file_path)}`\n"
                            f"Non-video files over Telegram's 2 GB limit cannot be losslessly split. "
                            f"Your direct HTTP link remains active while cached on Oracle VM."
                        ),
                        disable_web_page_preview=True
                    )
                continue

            if raw_size > TELEGRAM_MAX_BYTES and is_video:
                send_telegram_progress(
                    config.BOT_TOKEN, chat_id, message_id,
                    title=title, size=size, seeds=seeds, magnet=magnet,
                    pct=100,
                    stream_url=primary_stream_url,
                    download_url=primary_download_url,
                    task_id=task_id,
                    phase="uploading",
                    status_text=f"✂️ <b>Lossless Video Splitting:</b> File ({format_size(raw_size)}) exceeds 1.95 GB. Splitting into parts..."
                )

            parts = await asyncio.to_thread(split_video_lossless, file_path)
            is_split = len(parts) > 1
            base_unique_id = pre_unique_map.get(file_path, "")

            for part_idx, part_path in enumerate(parts, start=1):
                part_name = os.path.basename(part_path)
                part_size = os.path.getsize(part_path)
                part_label = f" (Part {part_idx}/{len(parts)})" if is_split else ""
                actual_unique_id = base_unique_id if (not is_split and base_unique_id) else secrets.token_urlsafe(16)
                mime_type = guess_mime_type(part_path)

                logger.info(f"{file_label}Uploading {part_name}{part_label} to Telegram Vault...")
                reporter = NonBlockingProgressReporter(min_interval=4.0)
                upload_started_at = time.time()
                task_ref = self.active_tasks.get(task_id) or self.completed_tasks.get(task_id)

                if task_ref is not None:
                    task_ref["progress"] = {
                        "pct": 100,
                        "speed": "",
                        "eta": "",
                        "downloaded": "",
                        "peers": "",
                        "seeds": str(seeds),
                        "size": size,
                        "status_text": f"📤 <b>Uploading to Telegram Vault ({config.UPLOAD_SESSIONS}x parallel):</b>\n<code>{html.escape(part_name)}{html.escape(part_label)}</code> ({format_size(part_size)})...",
                        "phase": "uploading",
                        "elapsed": _format_elapsed(time.time() - upload_started_at),
                        "updated_at": time.time()
                    }

                reporter.dispatch(
                    send_telegram_progress,
                    config.BOT_TOKEN, chat_id, message_id,
                    title=title, size=size, seeds=seeds, magnet=magnet,
                    pct=100,
                    stream_url=primary_stream_url,
                    download_url=primary_download_url,
                    task_id=task_id,
                    phase="uploading",
                    status_text=f"📤 <b>Uploading to Telegram Vault ({config.UPLOAD_SESSIONS}x parallel):</b>\n<code>{html.escape(part_name)}{html.escape(part_label)}</code> ({format_size(part_size)})...",
                    force=True
                )

                def upload_progress(current, total):
                    now = time.time()
                    elapsed_s = max(0.05, now - upload_started_at)
                    speed_bps = current / elapsed_s
                    speed_str = format_size(int(speed_bps))
                    remaining = max(0, total - current)
                    eta_str = _format_elapsed(remaining / speed_bps) if speed_bps > 0 else "—"
                    pct_up = int(current * 100 / total) if total else 0
                    bar_up = make_progress_bar(pct_up)
                    status_html = (
                        f"📤 <b>Uploading to Telegram Vault ({config.UPLOAD_SESSIONS}x parallel):</b>\n"
                        f"<code>[{bar_up}] {pct_up}%</code> ({format_size(current)} / {format_size(total)})\n"
                        f"🚀 <code>{html.escape(speed_str)}/s</code> • ⏳ ETA: <code>{html.escape(eta_str)}</code>\n"
                        f"<code>{html.escape(part_name)}{html.escape(part_label)}</code>"
                    )
                    if task_ref is not None:
                        task_ref["progress"] = {
                            "pct": 100,
                            "speed": speed_str,
                            "eta": eta_str,
                            "downloaded": f"{format_size(current)} / {format_size(total)}",
                            "peers": "",
                            "seeds": str(seeds),
                            "size": size,
                            "status_text": status_html,
                            "phase": "uploading",
                            "elapsed": _format_elapsed(elapsed_s),
                            "updated_at": now
                        }
                    reporter.dispatch(
                        send_telegram_progress,
                        config.BOT_TOKEN, chat_id, message_id,
                        title=title, size=size, seeds=seeds, magnet=magnet,
                        pct=100,
                        stream_url=primary_stream_url,
                        download_url=primary_download_url,
                        task_id=task_id,
                        phase="uploading",
                        elapsed=_format_elapsed(elapsed_s),
                        status_text=status_html,
                        force=(current >= total)
                    )

                uploaded = await fast_send_document(
                    client=bot,
                    chat_id=config.LOG_CHANNEL_ID,
                    file_path=part_path,
                    caption=f"🎬 {part_name}{part_label}" if is_video else f"📦 {part_name}{part_label}",
                    mime_type=mime_type,
                    file_name=part_name,
                    num_sessions=config.UPLOAD_SESSIONS,
                    workers_per_session=2,
                    progress=upload_progress
                )
                media = uploaded.video or uploaded.document
                vault_file_id = media.file_id

                # Update MongoDB Atlas record with permanent Telegram file_id
                file_doc = {
                    "file_name": part_name,
                    "file_size": part_size,
                    "file_id": vault_file_id,
                    "unique_id": actual_unique_id,
                    "source_chat_id": config.LOG_CHANNEL_ID,
                    "local_path": part_path,
                    "mime_type": mime_type,
                    "caption": f"{'🎬' if is_video else '📦'} {part_name}"
                }
                await db.save_file(file_doc)

                # Deliver directly to user in Telegram
                if user_id:
                    stream_link = f"{config.STREAM_URL}/stream/{actual_unique_id}"
                    dl_link = f"{config.STREAM_URL}/download/{actual_unique_id}"
                    msg_caption = (
                        f"✅ **Vault Backup Complete:** `{part_name}`{part_label}\n\n"
                        f"📦 **Size:** `{format_size(part_size)}`\n"
                        f"🔗 **Stream Link:**\n`{stream_link}`\n"
                        f"⬇️ **Direct Download Link:**\n`{dl_link}`"
                    )
                    try:
                        await bot.send_cached_media(
                            chat_id=user_id,
                            file_id=vault_file_id,
                            caption=msg_caption
                        )
                    except Exception as e:
                        logger.warning(f"Could not send cached media to user: {e}")

        return {"skipped_oversized": skipped_oversized}

    async def _execute_task(self, task: dict):
        task_id = task.get("task_id", str(time.time()))
        if task_id in self.cancelled_tasks:
            self.pending_tasks.pop(task_id, None)
            self.cancelled_tasks.discard(task_id)
            self._cleanup_task_dir("", task.get("torrent_file_path", ""))
            self.queue.task_done()
            return

        async with self.semaphore:
            self.pending_tasks.pop(task_id, None)
            if task_id in self.cancelled_tasks:
                self.cancelled_tasks.discard(task_id)
                self._cleanup_task_dir("", task.get("torrent_file_path", ""))
                self.queue.task_done()
                return

            title = task.get("title", "Torrent")
            magnet = task.get("magnet", "")
            torrent_file_path = task.get("torrent_file_path", "")
            source_type = task.get("source_type", "magnet")
            size = task.get("size", "N/A")
            seeds = str(task.get("seeds", 0))
            chat_id = task.get("chat_id")
            message_id = task.get("message_id")
            user_id = task.get("user_id")
            allow_any_type = bool(task.get("allow_any_type", False))
            task.setdefault("save_to_vault", True)

            self.active_tasks[task_id] = task
            task_dir = os.path.join(config.DOWNLOAD_DIR, f"task_{task_id}")
            os.makedirs(task_dir, exist_ok=True)

            # Polite 1.0s pause to respect Telegram message edit rate limit
            await asyncio.sleep(1.0)

            logger.info(f"[Oracle VM Leech] Starting download: {title} (ID: {task_id})")
            send_telegram_progress(
                config.BOT_TOKEN, chat_id, message_id,
                title=title, size=size, seeds=seeds, magnet=magnet,
                pct=0,
                task_id=task_id,
                phase="downloading",
                save_to_vault=bool(task.get("save_to_vault")),
                status_text="🚀 <b>Starting aria2c with unblocked P2P ports on Oracle Cloud...</b>"
            )

            try:
                source_arg = torrent_file_path if (source_type == "torrent_file" and torrent_file_path) else magnet
                await self._run_aria2c_process(
                    task_id=task_id,
                    source=source_arg,
                    download_dir=task_dir,
                    chat_id=chat_id,
                    message_id=message_id,
                    title=title,
                    size=size,
                    seeds=seeds,
                    magnet=magnet,
                    task=task
                )

                # Clean up uploaded .torrent source file after download finishes
                if torrent_file_path and os.path.isfile(torrent_file_path):
                    try:
                        os.remove(torrent_file_path)
                    except Exception:
                        pass

                # Find downloaded files
                dl_files = find_download_files(task_dir, allow_any_type=allow_any_type)
                from bot.utils.streamer import get_bot_instance
                bot: Client = get_bot_instance()

                if not bot:
                    raise RuntimeError("Bot instance is not initialized.")

                # Phase 1: Deliver Instant Stream & Direct Download Links immediately (0s wait!)
                pre_unique_map: dict[str, str] = {}
                unique_ids: list[str] = []
                primary_stream_url = ""
                primary_download_url = ""
                total_size_bytes = 0

                for file_idx, file_path in enumerate(dl_files, start=1):
                    raw_fn = os.path.basename(file_path)
                    raw_sz = os.path.getsize(file_path)
                    total_size_bytes += raw_sz
                    unique_id = secrets.token_urlsafe(16)
                    pre_unique_map[file_path] = unique_id
                    unique_ids.append(unique_id)
                    stream_link = f"{config.STREAM_URL}/stream/{unique_id}"
                    dl_link = f"{config.STREAM_URL}/download/{unique_id}"
                    mime_type = guess_mime_type(file_path)

                    if not primary_stream_url:
                        primary_stream_url = stream_link
                        primary_download_url = dl_link

                    pre_doc = {
                        "file_name": raw_fn,
                        "file_size": raw_sz,
                        "file_id": "",
                        "unique_id": unique_id,
                        "source_chat_id": config.LOG_CHANNEL_ID,
                        "local_path": file_path,
                        "mime_type": mime_type,
                        "caption": f"{'🎬' if file_path.lower().endswith(VIDEO_EXTS) else '📦'} {raw_fn}"
                    }
                    await db.save_file(pre_doc)

                    if user_id:
                        will_upload = bool(task.get("save_to_vault"))
                        tail_note = (
                            "⏳ *Archiving to your Telegram Cloud Vault in background...*"
                            if will_upload
                            else f"💾 *Cached on Oracle VM for {config.STORAGE_RETENTION_DAYS} days. Tap \"Save to Vault\" on the status card to keep permanently.*"
                        )
                        instant_notice = (
                            f"⚡ **Direct Link Ready! (0s Wait)**\n\n"
                            f"📄 **File:** `{raw_fn}`\n"
                            f"📦 **Size:** `{format_size(raw_sz)}`\n"
                            f"🚀 **Stream Link (VLC / Browser):**\n`{stream_link}`\n"
                            f"⬇️ **Direct Download Link:**\n`{dl_link}`\n\n"
                            f"{tail_note}"
                        )
                        try:
                            await bot.send_message(chat_id=user_id, text=instant_notice, disable_web_page_preview=True)
                        except Exception as e:
                            logger.warning(f"Could not send instant stream message: {e}")

                display_size = format_size(total_size_bytes) if total_size_bytes > 0 else size
                save_to_vault = bool(task.get("save_to_vault"))

                # Store completed record for post-download Vault upload or Delete Local
                self.completed_tasks[task_id] = {
                    "task_id": task_id,
                    "task_dir": task_dir,
                    "files": dl_files,
                    "pre_unique_map": pre_unique_map,
                    "unique_ids": unique_ids,
                    "title": title,
                    "size": display_size,
                    "seeds": seeds,
                    "magnet": magnet,
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "user_id": user_id,
                    "primary_stream_url": primary_stream_url,
                    "primary_download_url": primary_download_url,
                    "vault_uploaded": False,
                    "has_local_files": True
                }

                # Phase 2: Optional Upload to Telegram Cloud Vault
                if save_to_vault:
                    send_telegram_progress(
                        config.BOT_TOKEN, chat_id, message_id,
                        title=title, size=display_size, seeds=seeds, magnet=magnet,
                        pct=100,
                        stream_url=primary_stream_url,
                        download_url=primary_download_url,
                        task_id=task_id,
                        phase="uploading",
                        status_text="⚡ <b>Download Complete! Direct Link Ready.</b>\n⏳ <i>Archiving to Telegram Vault in background...</i>"
                    )
                    await self._upload_files_to_vault(
                        bot=bot,
                        task_id=task_id,
                        files=dl_files,
                        pre_unique_map=pre_unique_map,
                        title=title,
                        size=display_size,
                        seeds=seeds,
                        magnet=magnet,
                        chat_id=chat_id,
                        message_id=message_id,
                        user_id=user_id,
                        primary_stream_url=primary_stream_url,
                        primary_download_url=primary_download_url
                    )
                    self.completed_tasks[task_id]["vault_uploaded"] = True
                    send_telegram_progress(
                        config.BOT_TOKEN, chat_id, message_id,
                        title=title, size=display_size, seeds=seeds, magnet=magnet,
                        pct=100,
                        stream_url=primary_stream_url,
                        download_url=primary_download_url,
                        task_id=task_id,
                        phase="done",
                        vault_uploaded=True,
                        has_local_files=True,
                        status_text="🎉 <b>Leech &amp; Vault Backup Complete!</b>\nFile delivered below. Direct link active!"
                    )
                else:
                    send_telegram_progress(
                        config.BOT_TOKEN, chat_id, message_id,
                        title=title, size=display_size, seeds=seeds, magnet=magnet,
                        pct=100,
                        stream_url=primary_stream_url,
                        download_url=primary_download_url,
                        task_id=task_id,
                        phase="done",
                        vault_uploaded=False,
                        has_local_files=True,
                        status_text="✅ <b>Download Complete! Direct Link Ready (Vault Upload Skipped)</b>\nUse buttons below to save to Telegram Vault or delete local VM copy."
                    )

                logger.info(f"[Oracle VM Leech] Finished successfully: {title}")
                await asyncio.to_thread(clean_storage)

            except asyncio.CancelledError:
                self._cleanup_task_dir(task_dir, torrent_file_path)
                send_telegram_progress(
                    config.BOT_TOKEN, chat_id, message_id,
                    title=title, size=size, seeds=seeds, magnet=magnet,
                    pct=0, task_id=task_id, phase="cancelled",
                    status_text="🛑 <b>Download Cancelled.</b> Partial files removed from Oracle VM."
                )
            except Exception as e:
                if task_id in self.cancelled_tasks:
                    self._cleanup_task_dir(task_dir, torrent_file_path)
                    send_telegram_progress(
                        config.BOT_TOKEN, chat_id, message_id,
                        title=title, size=size, seeds=seeds, magnet=magnet,
                        pct=0, task_id=task_id, phase="cancelled",
                        status_text="🛑 <b>Download Cancelled.</b> Partial files removed from Oracle VM."
                    )
                else:
                    logger.error(f"[Oracle VM Leech] Failed for {title}: {e}")
                    fail_text = f"❌ <b>Cloud Leech Failed:</b> {html.escape(str(e))}"
                    send_telegram_progress(
                        config.BOT_TOKEN, chat_id, message_id,
                        title=title, size=size, seeds=seeds, magnet=magnet,
                        pct=0, task_id=task_id, phase="failed",
                        status_text=fail_text,
                        is_failed=True
                    )
            finally:
                self.running_procs.pop(task_id, None)
                self.active_tasks.pop(task_id, None)
                self.cancelled_tasks.discard(task_id)
                self.queue.task_done()

    async def _run_aria2c_process(
        self,
        task_id: str,
        source: str,
        download_dir: str,
        chat_id: int,
        message_id: int,
        title: str,
        size: str,
        seeds: str,
        magnet: str = "",
        task: dict | None = None
    ):
        aria2 = shutil.which("aria2c") or "aria2c"
        cmd = [
            aria2,
            "--seed-time=0",
            "--bt-stop-timeout=600",
            "--bt-tracker-connect-timeout=30",
            "--bt-tracker-timeout=30",
            "--bt-max-peers=250",
            "--enable-dht=true",
            "--enable-dht6=false",
            "--dht-listen-port=50101-50109",
            "--listen-port=50101-50109",
            "--dht-entry-point=router.bittorrent.com:6881",
            "--enable-peer-exchange=true",
            "--bt-enable-lpd=true",
            "--file-allocation=none",
            "--max-connection-per-server=16",
            "--split=16",
            "--min-split-size=1M",
            "--summary-interval=2",
            "--dir", download_dir,
            source
        ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT
        )
        self.running_procs[task_id] = proc

        start_time = time.time()
        last_update_time = 0.0
        last_pct = -1
        milestones_hit = set()

        while True:
            line = await proc.stdout.readline()
            if not line:
                break

            if task_id in self.cancelled_tasks:
                try:
                    proc.terminate()
                except Exception:
                    pass
                break

            line_str = line.decode(errors="replace").strip()
            if not line_str:
                continue

            now = time.time()
            elapsed_str = _format_elapsed(now - start_time)

            parsed = parse_aria2c_progress_line(
                line_str,
                default_size=size,
                default_seeds=str(seeds),
                last_pct=last_pct
            )

            if parsed:
                is_metadata = parsed["is_metadata"]
                pct = parsed["pct"]
                speed = parsed["speed"]
                eta = parsed["eta"]
                peers = parsed["peers"]
                active_seeds = parsed["seeds"]
                downloaded_str = parsed["downloaded"]
                display_size = parsed["size"]
                status_text = parsed["status_text"]

                if not is_metadata and display_size and display_size != size:
                    size = display_size
                    if task is not None:
                        task["size"] = display_size

                # Persist live snapshot so manual [Refresh] always shows fresh data
                if task is not None:
                    if active_seeds:
                        task["seeds"] = active_seeds
                    task["started_at"] = start_time
                    task["progress"] = {
                        "pct": pct,
                        "speed": speed,
                        "eta": eta,
                        "downloaded": downloaded_str,
                        "peers": peers,
                        "seeds": active_seeds,
                        "size": display_size,
                        "status_text": status_text,
                        "phase": "downloading",
                        "elapsed": elapsed_str,
                        "updated_at": now
                    }

                is_quarter = False
                if not is_metadata:
                    for m in [25, 50, 75, 100]:
                        if pct >= m and m not in milestones_hit:
                            milestones_hit.add(m)
                            is_quarter = True
                            break

                time_elapsed = now - last_update_time
                progress_delta = pct - last_pct

                # Auto-refresh on real milestones, >=5% jumps (throttled 4s), OR every 10s even while at 0%
                should_update = (
                    (is_quarter and time_elapsed >= 2.0)
                    or (not is_metadata and time_elapsed >= 4.0 and progress_delta >= 5)
                    or (time_elapsed >= 10.0)
                )

                if should_update:
                    last_update_time = now
                    if not is_metadata:
                        last_pct = pct
                    await asyncio.to_thread(
                        send_telegram_progress,
                        config.BOT_TOKEN, chat_id, message_id,
                        title=title, size=display_size, seeds=active_seeds, magnet=magnet,
                        pct=pct, speed=speed, eta=eta,
                        status_text=status_text,
                        task_id=task_id,
                        phase="downloading",
                        save_to_vault=bool(task.get("save_to_vault")) if task else False,
                        downloaded=downloaded_str,
                        peers=peers,
                        elapsed=elapsed_str
                    )
            elif (now - last_update_time) >= 15.0:
                # Heartbeat while aria2c is still initializing without printing summary yet
                last_update_time = now
                status_text = "🔍 <b>Connecting to BitTorrent swarm &amp; discovering peer metadata...</b>"
                if task is not None:
                    task["started_at"] = start_time
                    task["progress"] = {
                        "pct": max(last_pct, 0),
                        "speed": "",
                        "eta": "",
                        "downloaded": "",
                        "peers": "",
                        "seeds": str(seeds),
                        "size": size,
                        "status_text": status_text,
                        "phase": "downloading",
                        "elapsed": elapsed_str,
                        "updated_at": now
                    }
                await asyncio.to_thread(
                    send_telegram_progress,
                    config.BOT_TOKEN, chat_id, message_id,
                    title=title, size=size, seeds=seeds, magnet=magnet,
                    pct=max(last_pct, 0),
                    status_text=status_text,
                    task_id=task_id,
                    phase="downloading",
                    save_to_vault=bool(task.get("save_to_vault")) if task else False,
                    elapsed=elapsed_str
                )

        await proc.wait()
        if task_id in self.cancelled_tasks:
            raise asyncio.CancelledError("Cancelled by user.")
        if proc.returncode != 0:
            raise RuntimeError("Torrent download stalled or timed out (no active seeders available). Please choose a release with higher seeds.")

vm_leech_manager = VMLeechManager()
