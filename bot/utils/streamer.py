import os
import asyncio
import logging
from collections import deque
from contextlib import aclosing
from aiohttp import web
import config
from bot.utils import player
from bot.utils.database import db

logger = logging.getLogger("Streamer")

CHUNK_SIZE = 1024 * 1024  # Hydrogram serves files in 1 MiB chunks
FETCH_ATTEMPTS = 2

routes = web.RouteTableDef()
bot_instance = None

# Matches Hydrogram's own limit, so chunks nobody wants any more can be dropped while they queue.
_download_slots = asyncio.Semaphore(4)
# asyncio keeps only weak references to tasks, so hold them until they finish.
_fetches: set[asyncio.Task] = set()

def set_bot_instance(bot):
    global bot_instance, _download_slots
    bot_instance = bot
    _download_slots = asyncio.Semaphore(bot.max_concurrent_transmissions)

def get_bot_instance():
    return bot_instance

@routes.get("/")
async def root_handler(request):
    total = await db.count_files()
    html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <title>StreamVault Gateway</title>
        <style>
            body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #0f172a; color: #f8fafc; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }}
            .card {{ background: #1e293b; padding: 2rem 3rem; border-radius: 12px; box-shadow: 0 10px 25px rgba(0,0,0,0.5); text-align: center; border: 1px solid #334155; }}
            h1 {{ margin-bottom: 0.5rem; color: #38bdf8; }}
            p {{ color: #94a3b8; font-size: 1.1rem; }}
            .badge {{ display: inline-block; padding: 0.25rem 0.75rem; border-radius: 9999px; background: #0284c7; color: white; font-weight: 600; font-size: 0.875rem; }}
        </style>
    </head>
    <body>
        <div class="card">
            <h1>⚡ StreamVault Gateway</h1>
            <p>Cloud Media Relay & Range-Request Streamer</p>
            <div class="badge">Status: Online | Indexed Files: {total}</div>
        </div>
    </body>
    </html>
    """
    return web.Response(text=html, content_type="text/html")

def _build_content_disposition(file_name: str, force_download: bool = False) -> str:
    safe_name = (file_name or "file").replace('"', "").replace("\r", "").replace("\n", "")
    mode = "attachment" if force_download else "inline"
    return f'{mode}; filename="{safe_name}"'

@routes.get("/download/{file_id}")
async def download_handler(request):
    """Serves the file as an attachment download with full Range-Request support."""
    return await _serve_file(request, force_download=True)

@routes.get("/stream/{file_id}")
async def stream_handler(request):
    """
    Streams video/file directly from local cache or Telegram using HTTP Range Requests.
    Pass ?dl=1 to force attachment download instead of inline playback.
    """
    force_download = request.query.get("dl", "").lower() in ("1", "true", "yes")
    return await _serve_file(request, force_download=force_download)

async def _serve_file(request, force_download: bool = False):
    """Serves a file from the local cache when it is there, and from Telegram otherwise."""
    file_id = request.match_info.get("file_id")
    file_doc = await db.get_file_by_id(file_id)

    if not file_doc:
        return web.Response(text="File not found in database.", status=404)

    headers = {
        "Content-Type": file_doc.get("mime_type") or "application/octet-stream",
        "Content-Disposition": _build_content_disposition(
            file_doc.get("file_name", "video.mp4"), force_download=force_download
        ),
        "Accept-Ranges": "bytes",
    }

    # Zero network lag if cached on the VM. FileResponse handles ranges and HEAD itself.
    local_path = file_doc.get("local_path")
    if local_path and os.path.isfile(local_path):
        return web.FileResponse(local_path, chunk_size=CHUNK_SIZE, headers=headers)

    tg_file_id = file_doc.get("file_id", file_id)
    if not tg_file_id:
        return web.Response(text="File is no longer available locally or in Telegram Vault.", status=404)
    return await _serve_from_telegram(request, tg_file_id, file_doc.get("file_size") or 0, headers)

async def _serve_from_telegram(request, tg_file_id: str, file_size: int, headers: dict):
    if request.method == "HEAD":
        return web.Response(headers={**headers, "Content-Length": str(file_size)})

    try:
        start, stop, _ = request.http_range.indices(file_size)
    except ValueError:
        start = stop = file_size
    is_partial = "Range" in request.headers
    if is_partial and start >= stop:
        return web.Response(status=416, headers={"Content-Range": f"bytes */{file_size}"})

    remaining = stop - start
    headers["Content-Length"] = str(remaining)
    if is_partial:
        headers["Content-Range"] = f"bytes {start}-{stop - 1}/{file_size}"
    response = web.StreamResponse(status=206 if is_partial else 200, headers=headers)
    if not remaining:
        await response.prepare(request)
        return response

    first_index, skip = divmod(start, CHUNK_SIZE)
    async with aclosing(_read_ahead(tg_file_id, first_index, (stop - 1) // CHUNK_SIZE)) as chunks:
        # Wait for real data before replying, so a failure can still be reported as one.
        try:
            chunk = await anext(chunks)
        except Exception as e:
            logger.warning(f"Could not start stream: {type(e).__name__}: {e}")
            return web.Response(text="Telegram did not return this file. Please try again.", status=502)

        try:
            await response.prepare(request)
            while chunk is not None:
                part = chunk[skip:skip + remaining]
                await response.write(part)
                remaining -= len(part)
                skip = 0
                # Only the last chunk of a file is short, so there is nothing after it.
                chunk = await anext(chunks, None) if len(chunk) == CHUNK_SIZE else None
        except ConnectionError:
            return response  # The player closed the connection, usually to seek.
        except Exception as e:
            logger.warning(f"Stream stopped early: {type(e).__name__}: {e}")

    if remaining and request.transport:
        # Fewer bytes than promised: disconnect so the player retries instead of waiting forever.
        request.transport.abort()
    return response

async def _read_ahead(tg_file_id: str, first: int, last: int):
    """Yields chunks first..last in order, downloading the next few while one is being sent."""
    abandoned = asyncio.Event()
    pending: deque[asyncio.Task] = deque()
    try:
        # On its own, because the first request may have to connect to the file's data centre.
        yield await _fetch_chunk(tg_file_id, first, abandoned)
        for index in range(first + 1, last + 1):
            task = asyncio.create_task(_fetch_chunk(tg_file_id, index, abandoned))
            _fetches.add(task)
            task.add_done_callback(_forget_fetch)
            pending.append(task)
            if len(pending) >= config.STREAM_READ_AHEAD:
                yield await pending.popleft()
        while pending:
            yield await pending.popleft()
    finally:
        # Queued chunks are skipped. Ones already downloading are left to finish, because
        # Hydrogram keeps a cancelled request's reply in memory for good.
        abandoned.set()

async def _fetch_chunk(tg_file_id: str, index: int, abandoned: asyncio.Event) -> bytes:
    for attempt in range(FETCH_ATTEMPTS):
        if attempt:
            await asyncio.sleep(1)
        async with _download_slots:
            if abandoned.is_set():
                return b""
            chunks = [c async for c in bot_instance.stream_media(tg_file_id, offset=index, limit=1)]
        if chunks and chunks[0]:
            return chunks[0]
        # Hydrogram logs download errors and returns nothing instead of raising them.
    raise RuntimeError(f"Telegram returned no data for chunk {index}")

def _forget_fetch(task: asyncio.Task) -> None:
    _fetches.discard(task)
    if not task.cancelled():
        task.exception()  # Marks it as seen when the stream has already ended.

async def start_web_server():
    """Initializes and runs the streaming HTTP web server"""
    app = web.Application()
    app.add_routes(routes)
    app.add_routes(player.routes)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, config.HOST, config.PORT)
    await site.start()
    print(f"[+] Web Streamer: Online on {config.STREAM_URL} (Port {config.PORT})")
    return runner
