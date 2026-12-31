#!/usr/bin/env python3
"""
Cloud Leech Runner
Executed in GitHub Actions (Microsoft Azure Cloud) or Google Colab.
Downloads torrent via aria2c, splits videos if >1.95 GB, uploads to Telegram Vault
using parallel MTProto media sessions, indexes into MongoDB Atlas, and notifies
user with direct stream & download links.
Uses 0 MB of user mobile hotspot data!
"""

import os
import sys
import re
import math
import time
import html
import shutil
import argparse
import asyncio
import logging
import mimetypes
import datetime
import subprocess
import traceback
import certifi
import requests
from motor.motor_asyncio import AsyncIOMotorClient

# Allow importing repository utilities when run from scripts/
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

# Setup logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - [%(levelname)s] - %(message)s")
logger = logging.getLogger("CloudLeech")

# Safe Telegram Free Upload limit (1.95 GB)
TELEGRAM_MAX_BYTES = 1950 * 1024 * 1024
VIDEO_EXTS = (".mp4", ".mkv", ".avi", ".webm", ".ts", ".m4v", ".mov")

_PCT_PATTERN = re.compile(r'\((\d{1,3})%\)')
_BYTES_PATTERN = re.compile(r'([0-9.]+(?:B|KiB|MiB|GiB|TiB|KB|MB|GB))/([0-9.]+(?:B|KiB|MiB|GiB|TiB|KB|MB|GB))')
_DL_PATTERN = re.compile(r'DL:([^\s\]]+)')
_ETA_PATTERN = re.compile(r'ETA:([^\s\]]+)')
_CN_PATTERN = re.compile(r'CN:(\d+)')
_SD_PATTERN = re.compile(r'SEED:(\d+)')


def format_size(bytes_size: int) -> str:
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if bytes_size < 1024.0:
            return f"{bytes_size:.2f} {unit}"
        bytes_size /= 1024.0
    return f"{bytes_size:.2f} PB"


def format_elapsed(seconds: float) -> str:
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def apply_crypto_patch():
    try:
        import cryptg
        import hydrogram.crypto.aes as aes
        aes.ige256_encrypt = cryptg.encrypt_ige
        aes.ige256_decrypt = cryptg.decrypt_ige
        logger.info("cryptg MTProto AES acceleration enabled!")
    except Exception as e:
        logger.warning(f"Could not load cryptg: {e}")


def make_progress_bar(pct: int, length: int = 14) -> str:
    pct = max(0, min(100, int(pct)))
    filled = int(round(length * pct / 100))
    return "█" * filled + "░" * (length - filled)


def parse_aria2c_line(line_str: str, default_size: str = "Detecting...", default_seeds: str = "0", last_pct: int = 0) -> dict | None:
    if not line_str:
        return None
    is_metadata = "[METADATA]" in line_str.upper() or ("METADATA" in line_str.upper() and "B/" in line_str.upper())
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
    downloaded: str = "",
    peers: str = "",
    elapsed: str = ""
):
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

    ts = time.strftime("%H:%M:%S")
    el_txt = f" • Elapsed: <code>{html.escape(elapsed)}</code>" if elapsed else ""

    html_text = (
        f"☁️ <b>GitHub Actions Cloud Leech</b>\n\n"
        f"🎬 <b>Title:</b> <code>{html.escape(title)}</code>\n"
        f"📦 <b>Size:</b> <code>{html.escape(str(size))}</code> • 🌱 <b>Seeds:</b> <code>{html.escape(str(seeds))}</code>\n\n"
        f"🚀 <b>Live Leech Status:</b>\n"
        f"{status_line}\n"
        f"🌐 <b>Server:</b> Azure Cloud Runner\n"
        f"📱 <b>Mobile Hotspot Data Used:</b> <b>0 MB</b>\n"
        f"🕒 <i>Updated: {ts} UTC</i>{el_txt}"
    )

    hash_m = re.search(r"urn:btih:([a-zA-Z0-9]+)", magnet, re.IGNORECASE)
    info_hash = hash_m.group(1).upper() if hash_m else ""

    url = f"https://api.telegram.org/bot{bot_token}/editMessageText"
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": html_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    if info_hash:
        payload["reply_markup"] = {
            "inline_keyboard": [
                [{"text": "📋 Copy Magnet Link", "callback_data": f"copy_mag_{info_hash}"}]
            ]
        }
    try:
        res = requests.post(url, json=payload, timeout=5)
        if res.status_code == 429:
            retry_after = res.json().get("parameters", {}).get("retry_after", 1.5)
            time.sleep(retry_after)
            requests.post(url, json=payload, timeout=5)
    except Exception as e:
        # Never log raw requests exceptions because they embed the Bot API URL containing BOT_TOKEN
        logger.warning(f"Telegram progress edit failed: {type(e).__name__}")


def run_aria2c(
    magnet: str,
    download_dir: str,
    bot_token: str = "",
    chat_id: int = 0,
    message_id: int = 0,
    title: str = "",
    size: str = "",
    seeds: str = "0"
):
    os.makedirs(download_dir, exist_ok=True)
    aria2 = shutil.which("aria2c")
    if not aria2:
        raise RuntimeError("aria2c not installed on system.")

    logger.info("Starting aria2c cloud torrent download with Tier-1 peer acceleration...")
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
        magnet
    ]

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1
    )

    start_time = time.time()
    last_update_time = 0.0
    last_pct = -1
    milestones_hit = set()

    for line in proc.stdout:
        line_str = line.strip()
        if not line_str:
            continue

        now = time.time()
        elapsed_str = format_elapsed(now - start_time)
        parsed = parse_aria2c_line(line_str, default_size=size or "Detecting...", default_seeds=str(seeds), last_pct=last_pct)

        if parsed:
            is_metadata = parsed["is_metadata"]
            pct = parsed["pct"]
            display_size = parsed["size"]
            if not is_metadata and display_size and display_size != size:
                size = display_size

            is_quarter = False
            if not is_metadata:
                for milestone in [25, 50, 75, 100]:
                    if pct >= milestone and milestone not in milestones_hit:
                        milestones_hit.add(milestone)
                        is_quarter = True
                        break

            time_elapsed = now - last_update_time
            progress_delta = pct - last_pct

            if (is_quarter and time_elapsed >= 2.0) or (not is_metadata and time_elapsed >= 4.0 and progress_delta >= 5) or (time_elapsed >= 10.0):
                last_update_time = now
                if not is_metadata:
                    last_pct = pct
                send_telegram_progress(
                    bot_token, chat_id, message_id,
                    title=title, size=display_size, seeds=parsed["seeds"], magnet=magnet,
                    pct=pct, speed=parsed["speed"], eta=parsed["eta"],
                    status_text=parsed["status_text"],
                    downloaded=parsed["downloaded"], peers=parsed["peers"], elapsed=elapsed_str
                )
        elif (now - last_update_time) >= 15.0:
            last_update_time = now
            send_telegram_progress(
                bot_token, chat_id, message_id,
                title=title, size=size or "Detecting...", seeds=str(seeds), magnet=magnet,
                pct=max(last_pct, 0),
                status_text="🔍 <b>Connecting to BitTorrent swarm &amp; discovering peer metadata...</b>",
                elapsed=elapsed_str
            )

    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError("Torrent download stalled or timed out (no active seeders available). Please choose a release with higher seeds.")

    send_telegram_progress(
        bot_token, chat_id, message_id,
        title=title, size=size or "N/A", seeds=str(seeds), magnet=magnet,
        pct=100,
        status_text="✅ <b>Download Complete!</b> Preparing files for fast parallel upload..."
    )


def find_download_files(download_dir: str, allow_any_type: bool = False) -> list[str]:
    """Finds downloaded payload files (any type when allow_any_type=True), filtering tiny video samples."""
    if not allow_any_type:
        video_files = []
        for root, _, files in os.walk(download_dir):
            for f in files:
                p = os.path.join(root, f)
                if f.lower().endswith(VIDEO_EXTS):
                    video_files.append((p, os.path.getsize(p)))
        if not video_files:
            raise FileNotFoundError("Download completed but no valid video files found.")
        main_files = [p for p, sz in video_files if sz >= 25 * 1024 * 1024] or [p for p, _ in video_files]
        main_files.sort(key=lambda x: os.path.basename(x).lower())
        logger.info(f"Detected {len(main_files)} video file(s) to process.")
        return main_files

    all_files = []
    for root, _, files in os.walk(download_dir):
        for f in files:
            if f.lower().endswith(".aria2"):
                continue
            p = os.path.join(root, f)
            if os.path.isfile(p):
                all_files.append((p, os.path.getsize(p)))

    if not all_files:
        raise FileNotFoundError("Download completed but no files were found.")

    non_torrent = [(p, sz) for p, sz in all_files if not p.lower().endswith(".torrent")]
    if non_torrent:
        all_files = non_torrent

    has_main_video = any(p.lower().endswith(VIDEO_EXTS) and sz >= 25 * 1024 * 1024 for p, sz in all_files)
    if has_main_video:
        result = [p for p, sz in all_files if not (p.lower().endswith(VIDEO_EXTS) and sz < 25 * 1024 * 1024)]
    else:
        result = [p for p, _ in all_files]

    result.sort(key=lambda x: os.path.basename(x).lower())
    logger.info(f"Detected {len(result)} file(s) to process.")
    return result


def split_video(file_path: str) -> list[str]:
    file_size = os.path.getsize(file_path)
    if file_size <= TELEGRAM_MAX_BYTES or not file_path.lower().endswith(VIDEO_EXTS):
        return [file_path]

    logger.info(f"File exceeds 1.95 GB ({format_size(file_size)}). Performing lossless ffmpeg split...")
    try:
        cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", file_path]
        duration = float(subprocess.check_output(cmd).decode().strip())
    except Exception:
        duration = 0.0

    num_parts = math.ceil(file_size / TELEGRAM_MAX_BYTES)
    if num_parts < 2 or duration <= 0:
        return [file_path]

    segment_time = duration / num_parts
    base_name, ext = os.path.splitext(file_path)
    out_pattern = f"{base_name}.part%02d{ext}"

    split_cmd = [
        "ffmpeg", "-i", file_path,
        "-c", "copy", "-map", "0",
        "-f", "segment", "-segment_time", str(segment_time),
        "-reset_timestamps", "1",
        out_pattern
    ]
    directory = os.path.dirname(file_path) or "."
    base_fn = os.path.basename(base_name)

    try:
        subprocess.run(split_cmd, check=True)
    except Exception as e:
        for f in os.listdir(directory):
            if f.startswith(base_fn + ".part") and f.endswith(ext):
                try:
                    os.remove(os.path.join(directory, f))
                except Exception:
                    pass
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


async def process_cloud_leech(
    magnet: str,
    title: str,
    user_id: int,
    task_id: str = None,
    chat_id: int = 0,
    message_id: int = 0,
    size: str = "",
    seeds: str = "0",
    allow_any_type: bool = False
):
    api_id = int(os.getenv("API_ID", "0"))
    api_hash = os.getenv("API_HASH", "")
    bot_token = os.getenv("BOT_TOKEN", "")
    raw_log = os.getenv("LOG_CHANNEL_ID", "0").strip()
    if raw_log and not raw_log.startswith("-"):
        raw_log = f"-{raw_log}"
    try:
        log_channel_id = int(raw_log)
    except ValueError:
        log_channel_id = 0
    mongo_uri = os.getenv("MONGO_URI", "")
    stream_url = os.getenv("STREAM_URL", "").rstrip("/")

    if not all([api_id, api_hash, bot_token, log_channel_id, mongo_uri]):
        logger.error("Missing credentials in environment variables.")
        sys.exit(1)

    apply_crypto_patch()

    from hydrogram import Client
    try:
        from bot.utils.fast_upload import fast_send_document, NonBlockingProgressReporter
        use_fast_upload = True
    except Exception:
        use_fast_upload = False

    bot = Client(
        name="cloud_leech_runner",
        api_id=api_id,
        api_hash=api_hash,
        bot_token=bot_token,
        max_concurrent_transmissions=4,
        in_memory=True
    )

    mongo = AsyncIOMotorClient(mongo_uri, tlsCAFile=certifi.where())
    db = mongo["stream_vault"]
    files_col = db["files"]
    queue_col = db["leech_queue"]
    error_logs_col = db["error_logs"]
    system_logs_col = db["system_logs"]

    download_dir = "temp_cloud_leech"

    try:
        await system_logs_col.insert_one({
            "level": "INFO",
            "source": "github_actions",
            "module": "CloudLeech",
            "message": f"Cloud Leech Worker started for: {title}",
            "context": {"user_id": user_id, "task_id": task_id},
            "created_at": datetime.datetime.utcnow()
        })
    except Exception:
        pass

    if user_id:
        try:
            await bot.start()
            await bot.send_message(
                chat_id=user_id,
                text=f"☁️ **GitHub Actions Leech Started:** `{title}`\nDownloading at gigabit Azure speeds (0 MB hotspot data)..."
            )
            await bot.stop()
        except Exception as e:
            logger.warning(f"Could not send start notification: {e}")

    try:
        run_aria2c(
            magnet=magnet,
            download_dir=download_dir,
            bot_token=bot_token,
            chat_id=chat_id,
            message_id=message_id,
            title=title,
            size=size,
            seeds=seeds
        )

        payload_files = find_download_files(download_dir, allow_any_type=allow_any_type)
        await bot.start()

        uploaded_count = 0
        for file_idx, file_path in enumerate(payload_files, start=1):
            file_label = f"[{file_idx}/{len(payload_files)}] " if len(payload_files) > 1 else ""
            raw_size = os.path.getsize(file_path)
            is_video = file_path.lower().endswith(VIDEO_EXTS)

            if raw_size > TELEGRAM_MAX_BYTES and not is_video:
                if user_id:
                    await bot.send_message(
                        chat_id=user_id,
                        text=(
                            f"⚠️ **Skipped Upload (File > 1.95 GB):** `{os.path.basename(file_path)}`\n"
                            f"Non-video files over Telegram's 2 GB limit cannot be losslessly split. "
                            f"Use **⚡ Oracle VM** for a direct HTTP download link instead."
                        )
                    )
                continue

            parts = split_video(file_path)
            is_split = len(parts) > 1

            for part_idx, part_path in enumerate(parts, start=1):
                part_name = os.path.basename(part_path)
                part_size = os.path.getsize(part_path)
                part_label = f" (Part {part_idx}/{len(parts)})" if is_split else ""
                mime_type = mimetypes.guess_type(part_path)[0] or ("video/mp4" if is_video else "application/octet-stream")
                caption = f"🎬 {part_name}{part_label}" if is_video else f"📦 {part_name}{part_label}"

                logger.info(f"{file_label}Uploading {part_name}{part_label} to Telegram Vault...")
                upload_t0 = time.time()

                if use_fast_upload:
                    reporter = NonBlockingProgressReporter(min_interval=4.0)

                    def upload_progress(current, total):
                        now = time.time()
                        el = max(0.05, now - upload_t0)
                        spd = format_size(int(current / el))
                        pct_up = int(current * 100 / total) if total else 0
                        bar_up = make_progress_bar(pct_up)
                        reporter.dispatch(
                            send_telegram_progress,
                            bot_token, chat_id, message_id,
                            title=title, size=size or format_size(part_size), seeds=seeds, magnet=magnet,
                            pct=100,
                            elapsed=format_elapsed(el),
                            status_text=(
                                f"📤 <b>Uploading to Telegram Vault (4x parallel):</b>\n"
                                f"<code>[{bar_up}] {pct_up}%</code> ({format_size(current)} / {format_size(total)}) • 🚀 <code>{spd}/s</code>\n"
                                f"<code>{html.escape(part_name)}{html.escape(part_label)}</code>"
                            ),
                            force=(current >= total)
                        )

                    uploaded = await fast_send_document(
                        client=bot,
                        chat_id=log_channel_id,
                        file_path=part_path,
                        caption=caption,
                        mime_type=mime_type,
                        file_name=part_name,
                        num_sessions=4,
                        workers_per_session=2,
                        progress=upload_progress
                    )
                else:
                    uploaded = await bot.send_document(
                        chat_id=log_channel_id,
                        document=part_path,
                        caption=caption
                    )

                media = uploaded.video or uploaded.document
                vault_file_id = media.file_id
                unique_id = media.file_unique_id

                file_doc = {
                    "file_name": part_name,
                    "file_size": part_size,
                    "file_id": vault_file_id,
                    "unique_id": unique_id,
                    "source_chat_id": log_channel_id,
                    "mime_type": mime_type,
                    "caption": caption
                }
                await files_col.update_one({"unique_id": unique_id}, {"$set": file_doc}, upsert=True)
                uploaded_count += 1

                if user_id:
                    stream_link = f"{stream_url}/stream/{unique_id}" if stream_url else "Indexed in Vault"
                    dl_link = f"{stream_url}/download/{unique_id}" if stream_url else "Indexed in Vault"
                    msg_caption = (
                        f"✅ **Leech Complete:** `{part_name}`{part_label}\n\n"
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
                        logger.warning(f"Could not deliver cached media to user: {e}")

        if task_id:
            from bson import ObjectId
            try:
                await queue_col.update_one({"_id": ObjectId(task_id)}, {"$set": {"status": "completed"}})
            except Exception:
                pass

        logger.info("Cloud Leech completed successfully!")
        if bot_token and chat_id and message_id:
            send_telegram_progress(
                bot_token=bot_token,
                chat_id=chat_id,
                message_id=message_id,
                title=title,
                size=size,
                seeds=seeds,
                magnet=magnet,
                pct=100,
                status_text=f"🎉 <b>Leech &amp; Vault Ingestion Complete!</b>\nUploaded {uploaded_count} file(s) with streaming &amp; download links below!"
            )
        try:
            await system_logs_col.insert_one({
                "level": "INFO",
                "source": "github_actions",
                "module": "CloudLeech",
                "message": f"Cloud Leech completed successfully for: {title} ({uploaded_count} file(s))",
                "context": {"user_id": user_id, "task_id": task_id, "files_count": uploaded_count},
                "created_at": datetime.datetime.utcnow()
            })
        except Exception:
            pass

    except Exception as e:
        logger.error(f"Cloud Leech failed: {e}", exc_info=True)
        tb_str = traceback.format_exc()
        try:
            await error_logs_col.insert_one({
                "level": "ERROR",
                "source": "github_actions",
                "module": "CloudLeech",
                "message": str(e),
                "traceback": tb_str,
                "context": {"title": title, "user_id": user_id, "task_id": task_id},
                "created_at": datetime.datetime.utcnow()
            })
        except Exception:
            pass

        if user_id:
            try:
                if not bot.is_connected:
                    await bot.start()
                await bot.send_message(chat_id=user_id, text=f"❌ **Cloud Leech Failed:** `{e}`")
            except Exception:
                pass
        if task_id:
            from bson import ObjectId
            try:
                await queue_col.update_one({"_id": ObjectId(task_id)}, {"$set": {"status": "failed", "error": str(e)}})
            except Exception:
                pass
        sys.exit(1)

    finally:
        if bot.is_connected:
            await bot.stop()
        if os.path.exists(download_dir):
            shutil.rmtree(download_dir, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description="Cloud Leech Runner")
    parser.add_argument("--magnet", required=True, help="Magnet URI or Torrent URL")
    parser.add_argument("--title", default="Movie", help="Display title")
    parser.add_argument("--user_id", type=int, default=0, help="Telegram User ID to notify")
    parser.add_argument("--task_id", default=None, help="MongoDB queue task ID")
    parser.add_argument("--chat_id", type=int, default=0, help="Telegram Chat ID to edit progress")
    parser.add_argument("--message_id", type=int, default=0, help="Telegram Message ID to edit progress")
    parser.add_argument("--size", default="", help="Torrent file size")
    parser.add_argument("--seeds", default="0", help="Torrent seeders")
    parser.add_argument("--allow_any_type", default="false", help="Allow non-video file types (true/false)")
    args = parser.parse_args()

    allow_any = str(args.allow_any_type).strip().lower() in ("1", "true", "yes")
    asyncio.run(process_cloud_leech(
        magnet=args.magnet,
        title=args.title,
        user_id=args.user_id,
        task_id=args.task_id,
        chat_id=args.chat_id,
        message_id=args.message_id,
        size=args.size,
        seeds=args.seeds,
        allow_any_type=allow_any
    ))


if __name__ == "__main__":
    main()
