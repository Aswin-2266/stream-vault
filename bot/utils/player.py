"""Web player that remembers where each person stopped watching."""
import asyncio
import html
import json
import logging
import math
from urllib.parse import quote

from aiohttp import web

import config
from bot.utils import subtitles
from bot.utils.database import db

logger = logging.getLogger("Player")
routes = web.RouteTableDef()

# Credits usually start here, so the film counts as watched.
FINISHED_AT = 0.95

PAGE_HEADERS = {
    # The address is the key to the video, so do not pass it to other sites or caches.
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex",
}


async def watch_link(user_id: int, unique_id: str) -> str | None:
    """The address of one person's player for one file, or None without a database."""
    token = await db.start_watch(user_id, unique_id)
    return f"{config.STREAM_URL}/watch/{token}" if token else None


async def find_subtitles(file_doc: dict) -> list[dict]:
    return subtitles.beside_video(file_doc.get("local_path")) + await db.get_subtitles(file_doc["unique_id"])


def display_title(file_doc: dict) -> str:
    title, year = file_doc.get("title"), file_doc.get("year")
    if not title:
        return file_doc.get("file_name") or "Video"
    return f"{title} ({year})" if year else title


def clock(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


async def _load(request) -> tuple[dict, dict]:
    watch = await db.get_watch(request.match_info["token"])
    file_doc = await db.get_file_by_id(watch["unique_id"]) if watch else None
    if not file_doc:
        raise web.HTTPNotFound(text="This link is no longer valid. Search for the title again in the bot.")
    return watch, file_doc


@routes.get("/watch/{token}")
async def watch_page(request):
    watch, file_doc = await _load(request)
    tracks = "".join(
        f'<track kind="subtitles" src="/watch/{quote(watch["token"])}/subtitles/{number}.vtt" '
        f'srclang="{html.escape(item["code"])}" label="{html.escape(item["label"])}"{" default" if number == 0 else ""}>'
        for number, item in enumerate(await find_subtitles(file_doc))
    )
    stream_path = f"/stream/{quote(file_doc['unique_id'])}"
    page = (
        PAGE.replace("{{title}}", html.escape(display_title(file_doc)))
        .replace("{{position}}", str(0 if watch.get("finished") else watch.get("position", 0)))
        .replace("{{stream_path}}", html.escape(stream_path))
        .replace("{{stream_url}}", html.escape(config.STREAM_URL + stream_path))
        .replace("{{tracks}}", tracks)
    )
    return web.Response(text=page, content_type="text/html", headers=PAGE_HEADERS)


@routes.post("/watch/{token}/progress")
async def save_progress(request):
    watch, _ = await _load(request)
    try:
        body = json.loads(await request.text())
        position, duration = float(body["position"]), float(body["duration"])
    except (ValueError, KeyError, TypeError):
        raise web.HTTPBadRequest(text="Expected a position and a duration in seconds.")
    if not (math.isfinite(position) and math.isfinite(duration) and 0 <= position <= duration + 1 and duration > 0):
        raise web.HTTPBadRequest(text="Position is outside the video.")
    await db.save_progress(watch["token"], position, duration, position >= duration * FINISHED_AT)
    return web.Response(status=204)


@routes.get(r"/watch/{token}/subtitles/{number:\d+}.vtt")
async def subtitle_track(request):
    _, file_doc = await _load(request)
    tracks = await find_subtitles(file_doc)
    number = int(request.match_info["number"])
    if number >= len(tracks):
        raise web.HTTPNotFound()
    try:
        text = await asyncio.to_thread(subtitles.read_track, tracks[number])
    except (OSError, ValueError) as e:
        logger.warning(f"Could not read subtitles: {type(e).__name__}: {e}")
        raise web.HTTPNotFound()
    return web.Response(text=text, content_type="text/vtt", charset="utf-8", headers=PAGE_HEADERS)


PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{title}}</title>
<style>
  :root { color-scheme: dark; }
  body { margin: 0; min-height: 100vh; background: #0b0f17; color: #e8edf5; font: 16px/1.5 system-ui, sans-serif; }
  main { max-width: 1200px; margin: 0 auto; padding: 16px; }
  h1 { font-size: 1.25rem; font-weight: 600; margin: 0 0 12px; overflow-wrap: anywhere; }
  video { display: block; width: 100%; max-height: 78vh; background: #000; border-radius: 8px; }
  p { margin: 12px 0 0; color: #a9b4c4; }
  #problem { color: #ffc9a3; }
  button { font: inherit; color: inherit; background: #1c2636; border: 1px solid #33425a; border-radius: 6px; padding: 6px 12px; margin-left: 8px; cursor: pointer; }
  button:hover { background: #26344a; }
  button:focus-visible, a:focus-visible { outline: 2px solid #7cc4ff; outline-offset: 2px; }
  a { color: #7cc4ff; overflow-wrap: anywhere; }
  [hidden] { display: none; }
</style>
</head>
<body data-position="{{position}}">
<main>
  <h1>{{title}}</h1>
  <video controls playsinline preload="metadata" src="{{stream_path}}">{{tracks}}</video>
  <p id="resumed" role="status" hidden><span></span><button type="button">Start from the beginning</button></p>
  <p id="problem" role="alert" hidden>This browser can't play this video's format. Open the link below in VLC instead.</p>
  <p>No picture or sound? Open this link in VLC: <a href="{{stream_url}}">{{stream_url}}</a></p>
</main>
<script>
  const video = document.querySelector("video");
  const resumed = document.getElementById("resumed");
  const resumeAt = Number(document.body.dataset.position);
  let playing = false, savedAt = 0;

  function clock(s) {
    const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, sec = String(Math.floor(s % 60)).padStart(2, "0");
    return h ? h + ":" + String(m).padStart(2, "0") + ":" + sec : m + ":" + sec;
  }
  function save(leaving) {
    // Nothing is saved until playback starts, so opening the page never loses the old position.
    if (!playing || !Number.isFinite(video.duration)) return;
    savedAt = Date.now();
    const url = location.pathname + "/progress";
    const body = JSON.stringify({ position: video.currentTime, duration: video.duration });
    if (leaving && navigator.sendBeacon) navigator.sendBeacon(url, body);
    else fetch(url, { method: "POST", body, keepalive: true }).catch(() => {});
  }
  video.addEventListener("loadedmetadata", () => {
    if (resumeAt < 5 || resumeAt > video.duration - 5) return;
    video.currentTime = resumeAt;
    resumed.firstElementChild.textContent = "Resuming at " + clock(resumeAt) + ".";
    resumed.hidden = false;
  }, { once: true });
  resumed.querySelector("button").addEventListener("click", () => {
    video.currentTime = 0;
    resumed.hidden = true;
    video.play();
  });
  video.addEventListener("playing", () => { playing = true; });
  video.addEventListener("timeupdate", () => { if (Date.now() - savedAt > 10000) save(); });
  video.addEventListener("pause", () => save());
  video.addEventListener("ended", () => save());
  video.addEventListener("error", () => { document.getElementById("problem").hidden = false; });
  addEventListener("pagehide", () => save(true));
</script>
</body>
</html>
"""
