import os
import math
import time
import logging
import asyncio
import threading
import mimetypes
from pathlib import Path
from typing import Callable

from hydrogram import Client, raw
from hydrogram.session import Session
from hydrogram.errors import FloodWait

logger = logging.getLogger("FastUpload")

PART_SIZE = 512 * 1024  # 512 KiB (Telegram max MTProto upload chunk size)
BIG_FILE_THRESHOLD = 10 * 1024 * 1024  # 10 MiB (SaveBigFilePart threshold)


class NonBlockingProgressReporter:
    """
    Runs progress edit functions on a background daemon thread with an in-flight
    guard so HTTP calls to Telegram Bot API never stall MTProto chunk loops.
    """
    def __init__(self, min_interval: float = 4.0):
        self.min_interval = min_interval
        self._last_sent = 0.0
        self._in_flight = False
        self._lock = threading.Lock()

    def dispatch(self, fn: Callable, *args, force: bool = False, **kwargs) -> bool:
        now = time.time()
        with self._lock:
            if not force:
                if self._in_flight or (now - self._last_sent) < self.min_interval:
                    return False
            elif self._in_flight:
                return False
            self._last_sent = now
            self._in_flight = True

        def _runner():
            try:
                fn(*args, **kwargs)
            except Exception as e:
                logger.warning(f"Background progress dispatch failed: {e}")
            finally:
                with self._lock:
                    self._in_flight = False

        t = threading.Thread(target=_runner, daemon=True)
        t.start()
        return True


def _extract_sent_message_id(result) -> int | None:
    """Extracts the Telegram message ID from a messages.SendMedia RPC result."""
    if hasattr(result, "updates") and result.updates:
        for upd in result.updates:
            if isinstance(upd, raw.types.UpdateMessageID):
                return upd.id
            if isinstance(upd, (raw.types.UpdateNewMessage, raw.types.UpdateNewChannelMessage)):
                msg = getattr(upd, "message", None)
                if msg is not None and hasattr(msg, "id"):
                    return msg.id
    if hasattr(result, "id") and isinstance(result.id, int):
        return result.id
    return None


async def fast_save_file(
    client: Client,
    file_path: str,
    num_sessions: int = 4,
    workers_per_session: int = 2,
    progress: Callable[[int, int], None] | None = None
) -> raw.types.InputFileBig:
    """
    Uploads a large file (>10 MiB) using multiple parallel MTProto media sessions.
    Keeps RAM usage tightly bounded (queue maxsize = total_workers * 2 * 512 KiB),
    making it safe for 1 GB RAM Oracle Always Free Micro VMs while saturating uplink.
    """
    file_size = os.path.getsize(file_path)
    if file_size <= BIG_FILE_THRESHOLD:
        raise ValueError("fast_save_file is only for files larger than 10 MiB")

    num_sessions = max(1, min(8, int(num_sessions)))
    workers_per_session = max(1, min(4, int(workers_per_session)))
    total_workers = num_sessions * workers_per_session
    file_total_parts = int(math.ceil(file_size / PART_SIZE))
    file_id = client.rnd_id()
    file_name = os.path.basename(file_path)

    dc_id = await client.storage.dc_id()
    auth_key = await client.storage.auth_key()
    test_mode = await client.storage.test_mode()

    sessions: list[Session] = []
    workers: list[asyncio.Task] = []
    queue: asyncio.Queue = asyncio.Queue(maxsize=max(4, total_workers * 2))
    uploaded_bytes = 0
    progress_lock = asyncio.Lock()
    first_error: BaseException | None = None
    abort_event = asyncio.Event()

    async def start_session() -> Session:
        sess = Session(client, dc_id, auth_key, test_mode, is_media=True)
        await sess.start()
        return sess

    async def worker(sess: Session):
        nonlocal uploaded_bytes, first_error
        while True:
            item = await queue.get()
            if item is None:
                queue.task_done()
                return

            part_idx, chunk = item
            if abort_event.is_set():
                queue.task_done()
                continue

            rpc = raw.functions.upload.SaveBigFilePart(
                file_id=file_id,
                file_part=part_idx,
                file_total_parts=file_total_parts,
                bytes=chunk
            )

            attempt = 0
            while True:
                attempt += 1
                try:
                    await sess.invoke(rpc)
                    break
                except FloodWait as fw:
                    if attempt >= 4:
                        first_error = first_error or fw
                        abort_event.set()
                        break
                    await asyncio.sleep(float(getattr(fw, "value", 2)) + 0.5)
                except Exception as exc:
                    if attempt >= 4:
                        first_error = first_error or exc
                        abort_event.set()
                        break
                    await asyncio.sleep(min(4.0, 0.5 * attempt))

            if not abort_event.is_set():
                async with progress_lock:
                    uploaded_bytes = min(file_size, uploaded_bytes + len(chunk))
                    current_bytes = uploaded_bytes
                if progress:
                    try:
                        progress(current_bytes, file_size)
                    except Exception:
                        pass

            queue.task_done()

    try:
        # Start independent TCP media sessions in parallel
        start_results = await asyncio.gather(
            *[start_session() for _ in range(num_sessions)],
            return_exceptions=True
        )
        for res in start_results:
            if isinstance(res, Session):
                sessions.append(res)
            else:
                logger.warning(f"Media session failed to start: {res}")

        if not sessions:
            raise RuntimeError("Could not establish any parallel MTProto media session.")

        for sess in sessions:
            for _ in range(workers_per_session):
                workers.append(asyncio.create_task(worker(sess)))

        # Stream chunks from disk into bounded queue
        with open(file_path, "rb") as fp:
            part_idx = 0
            while not abort_event.is_set():
                chunk = fp.read(PART_SIZE)
                if not chunk:
                    break
                await queue.put((part_idx, chunk))
                part_idx += 1

        # Signal all workers to exit cleanly
        for _ in workers:
            await queue.put(None)
        await asyncio.gather(*workers, return_exceptions=True)

        if first_error is not None:
            raise first_error

        return raw.types.InputFileBig(
            id=file_id,
            parts=file_total_parts,
            name=file_name
        )
    finally:
        abort_event.set()
        for w in workers:
            if not w.done():
                w.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        for sess in sessions:
            try:
                await sess.stop()
            except Exception:
                pass


async def fast_send_document(
    client: Client,
    chat_id: int | str,
    file_path: str,
    caption: str = "",
    mime_type: str = "",
    file_name: str = "",
    num_sessions: int = 4,
    workers_per_session: int = 2,
    progress: Callable[[int, int], None] | None = None
):
    """
    Sends a document using parallel MTProto media sessions for files > 10 MiB.
    Automatically falls back to client.send_document() for small files or if the
    parallel upload fails before sending the message.
    """
    file_size = os.path.getsize(file_path)
    actual_name = file_name or os.path.basename(file_path)
    actual_mime = mime_type or mimetypes.guess_type(actual_name)[0] or "application/octet-stream"

    if file_size <= BIG_FILE_THRESHOLD or num_sessions <= 1:
        return await client.send_document(
            chat_id=chat_id,
            document=file_path,
            caption=caption,
            file_name=actual_name,
            progress=progress
        )

    t0 = time.time()
    try:
        logger.info(
            f"Starting parallel MTProto upload ({num_sessions} sessions x {workers_per_session} workers): "
            f"{actual_name} ({file_size / (1024 * 1024):.1f} MiB)"
        )
        input_file = await fast_save_file(
            client=client,
            file_path=file_path,
            num_sessions=num_sessions,
            workers_per_session=workers_per_session,
            progress=progress
        )
        elapsed = max(0.01, time.time() - t0)
        logger.info(
            f"Parallel upload finished in {elapsed:.1f}s "
            f"({(file_size / (1024 * 1024)) / elapsed:.2f} MB/s): {actual_name}"
        )

        peer = await client.resolve_peer(chat_id)
        media = raw.types.InputMediaUploadedDocument(
            mime_type=actual_mime,
            file=input_file,
            attributes=[raw.types.DocumentAttributeFilename(file_name=actual_name)]
        )
        result = await client.invoke(
            raw.functions.messages.SendMedia(
                peer=peer,
                media=media,
                message=caption or "",
                random_id=client.rnd_id()
            )
        )
        msg_id = _extract_sent_message_id(result)
        if msg_id:
            return await client.get_messages(chat_id=chat_id, message_ids=msg_id)
        raise RuntimeError("SendMedia succeeded but could not extract message ID from response.")
    except Exception as e:
        logger.warning(f"Parallel upload failed before message send ({e}); falling back to client.send_document.")
        return await client.send_document(
            chat_id=chat_id,
            document=file_path,
            caption=caption,
            file_name=actual_name,
            progress=progress
        )
