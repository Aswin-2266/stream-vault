"""Adds videos kept in a folder on the server to the library, streamed whole from disk."""
import asyncio
import logging
import mimetypes
import os
import secrets

import config
from bot.utils.database import MEDIA_FOLDER, db
from bot.utils.titles import VIDEO_EXTENSIONS

logger = logging.getLogger("MediaFolder")
mimetypes.add_type("video/x-matroska", ".mkv")


async def scan_media_folder() -> dict:
    """Matches the library to what is in MEDIA_DIR now. Returns how many files came and went."""
    changes = {"added": 0, "removed": 0}
    if not config.MEDIA_DIR:
        return changes
    if not os.path.isdir(config.MEDIA_DIR):
        logger.warning("MEDIA_DIR does not exist, so it was not scanned")
        return changes

    found = await asyncio.to_thread(_list_videos, config.MEDIA_DIR)
    known = {doc["local_path"]: doc for doc in await db.media_folder_files()}

    for path, size in found.items():
        doc = known.get(path)
        if doc and doc.get("file_size") == size:
            continue
        name = os.path.basename(path)
        await db.save_file({
            "file_name": name,
            "file_size": size,
            "file_id": "",
            # Random, because anyone who has this ID can open the stream link.
            "unique_id": doc["unique_id"] if doc else secrets.token_urlsafe(16),
            "local_path": path,
            "mime_type": mimetypes.guess_type(name)[0] or "video/mp4",
            "caption": name,
            "source": MEDIA_FOLDER,
            "metadata_version": None,  # New or changed, so /refresh reads its details.
        })
        changes["added"] += doc is None

    # An empty folder more likely means an unmounted disk than a deleted library.
    gone = [doc["unique_id"] for path, doc in known.items() if path not in found] if found else []
    if gone:
        await db.remove_media_folder_files(gone)
        changes["removed"] = len(gone)
    return changes


def _list_videos(folder: str) -> dict[str, int]:
    videos = {}
    for root, folders, names in os.walk(os.path.abspath(folder)):
        folders[:] = [f for f in folders if not f.startswith(".")]
        for name in names:
            if name.startswith(".") or not name.lower().endswith(VIDEO_EXTENSIONS):
                continue
            path = os.path.join(root, name)
            try:
                videos[path] = os.path.getsize(path)
            except OSError:
                continue  # Removed or renamed while scanning.
    return videos
