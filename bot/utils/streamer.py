import os
import re
import math
import aiohttp
from aiohttp import web
import config
from bot.utils.database import db

routes = web.RouteTableDef()
bot_instance = None

def set_bot_instance(bot):
    global bot_instance
    bot_instance = bot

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
    """
    Accurately maps requested byte ranges into local disk seeks or 1 MiB Telegram chunk offsets.
    """
    file_id = request.match_info.get("file_id")
    file_doc = await db.get_file_by_id(file_id)

    if not file_doc:
        return web.Response(text="File not found in database.", status=404)

    file_size = file_doc.get("file_size", 0)
    file_name = file_doc.get("file_name", "video.mp4")
    mime_type = file_doc.get("mime_type", "application/octet-stream")
    tg_file_id = file_doc.get("file_id", file_id)
    local_path = file_doc.get("local_path")
    content_disp = _build_content_disposition(file_name, force_download=force_download)

    # Local Disk Fast-Stream Acceleration (Zero network lag if cached on Oracle VM)
    if local_path and os.path.isfile(local_path):
        actual_size = os.path.getsize(local_path)
        range_header = request.headers.get("Range")
        CHUNK_SIZE = 1024 * 1024

        if not range_header:
            headers = {
                "Content-Type": mime_type,
                "Content-Length": str(actual_size),
                "Content-Disposition": content_disp,
                "Accept-Ranges": "bytes"
            }
            response = web.StreamResponse(status=200, headers=headers)
            await response.prepare(request)
            try:
                with open(local_path, "rb") as f:
                    while True:
                        chunk = f.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        await response.write(chunk)
            except (aiohttp.client_exceptions.ClientConnectionResetError, ConnectionResetError):
                pass
            return response

        range_match = re.match(r"bytes=(\d+)-(\d*)", range_header)
        if not range_match:
            return web.Response(status=416, text="Invalid Range header")

        start_byte = int(range_match.group(1))
        end_byte = int(range_match.group(2)) if range_match.group(2) else actual_size - 1
        if end_byte >= actual_size:
            end_byte = actual_size - 1

        content_length = (end_byte - start_byte) + 1
        headers = {
            "Content-Type": mime_type,
            "Content-Range": f"bytes {start_byte}-{end_byte}/{actual_size}",
            "Content-Length": str(content_length),
            "Content-Disposition": content_disp,
            "Accept-Ranges": "bytes"
        }
        response = web.StreamResponse(status=206, headers=headers)
        await response.prepare(request)
        try:
            with open(local_path, "rb") as f:
                f.seek(start_byte)
                bytes_left = content_length
                while bytes_left > 0:
                    read_len = min(CHUNK_SIZE, bytes_left)
                    chunk = f.read(read_len)
                    if not chunk:
                        break
                    await response.write(chunk)
                    bytes_left -= len(chunk)
        except (aiohttp.client_exceptions.ClientConnectionResetError, ConnectionResetError):
            pass
        return response

    if not tg_file_id:
        return web.Response(text="File is no longer available locally or in Telegram Vault.", status=404)

    range_header = request.headers.get("Range")
    CHUNK_SIZE = 1024 * 1024  # Hydrogram chunk size is 1 MiB

    if not range_header:
        headers = {
            "Content-Type": mime_type,
            "Content-Length": str(file_size),
            "Content-Disposition": content_disp,
            "Accept-Ranges": "bytes"
        }
        response = web.StreamResponse(status=200, headers=headers)
        await response.prepare(request)
        if bot_instance:
            try:
                async for chunk in bot_instance.stream_media(tg_file_id):
                    await response.write(chunk)
            except (aiohttp.client_exceptions.ClientConnectionResetError, ConnectionResetError):
                pass
        return response

    # Parse Range: bytes=start-end
    range_match = re.match(r"bytes=(\d+)-(\d*)", range_header)
    if not range_match:
        return web.Response(status=416, text="Invalid Range header")

    start_byte = int(range_match.group(1))
    end_byte = int(range_match.group(2)) if range_match.group(2) else file_size - 1
    if end_byte >= file_size:
        end_byte = file_size - 1

    content_length = (end_byte - start_byte) + 1

    headers = {
        "Content-Type": mime_type,
        "Content-Range": f"bytes {start_byte}-{end_byte}/{file_size}",
        "Content-Length": str(content_length),
        "Content-Disposition": content_disp,
        "Accept-Ranges": "bytes"
    }

    response = web.StreamResponse(status=206, headers=headers)
    await response.prepare(request)

    if bot_instance:
        # Hydrogram offset & limit are in 1 MiB chunk units, not raw bytes!
        offset_chunk = start_byte // CHUNK_SIZE
        skip_first_chunk_bytes = start_byte % CHUNK_SIZE
        limit_chunks = math.ceil((end_byte - (offset_chunk * CHUNK_SIZE) + 1) / CHUNK_SIZE)

        bytes_written = 0
        try:
            async for chunk in bot_instance.stream_media(tg_file_id, offset=offset_chunk, limit=limit_chunks):
                if skip_first_chunk_bytes > 0:
                    chunk = chunk[skip_first_chunk_bytes:]
                    skip_first_chunk_bytes = 0

                remaining = content_length - bytes_written
                if len(chunk) > remaining:
                    chunk = chunk[:remaining]

                await response.write(chunk)
                bytes_written += len(chunk)
                if bytes_written >= content_length:
                    break
        except (aiohttp.client_exceptions.ClientConnectionResetError, ConnectionResetError):
            pass

    return response

async def start_web_server():
    """Initializes and runs the streaming HTTP web server"""
    app = web.Application()
    app.add_routes(routes)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, config.HOST, config.PORT)
    await site.start()
    print(f"[+] Web Streamer: Online on {config.STREAM_URL} (Port {config.PORT})")
    return runner
