import asyncio
import base64
import os
import shutil
import tempfile
import zlib
from aiohttp import web

async def health(request: web.Request):
    return web.Response(text="OK", status=200)

async def mux_stream(request: web.Request):
    video_url = request.query.get("video", "").strip()
    sub_b64 = request.query.get("sub_b64", "").strip()
    sub_url = request.query.get("sub", "").strip()

    if not video_url:
        return web.Response(text="Missing ?video= parameter", status=400)
    if not shutil.which("ffmpeg"):
        raise web.HTTPFound(video_url)

    sub_input = None
    temp_file = None

    if sub_b64:
        try:
            # فك تشفير Base64 الآمن للروابط وفك ضغط deflate
            padded = sub_b64 + "=" * (-len(sub_b64) % 4)
            raw = base64.urlsafe_b64decode(padded)
            try:
                srt_bytes = zlib.decompress(raw, -zlib.MAX_WBITS)
            except Exception:
                srt_bytes = raw
            fd, temp_file = tempfile.mkstemp(suffix=".srt")
            with os.fdopen(fd, "wb") as f:
                f.write(srt_bytes)
            sub_input = temp_file
        except Exception:
            sub_input = None
    elif sub_url:
        sub_input = sub_url

    if not sub_input:
        raise web.HTTPFound(video_url)

    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-user_agent", "Mozilla/5.0",
        "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
        "-i", video_url,
        "-sub_charenc", "UTF-8", "-i", sub_input,
        "-map", "0:v:0", "-map", "0:a?", "-map", "1:0",
        "-c:v", "copy", "-c:a", "copy", "-c:s", "srt",
        "-metadata:s:s:0", "language=ara",
        "-metadata:s:s:0", "title=Arabic (Velo Synced)",
        "-disposition:s:0", "default",
        "-f", "matroska", "pipe:1"
    ]

    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    resp = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "video/x-matroska",
            "Cache-Control": "no-cache",
            "Access-Control-Allow-Origin": "*"
        }
    )
    await resp.prepare(request)

    try:
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            await resp.write(chunk)
    except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
        pass
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
        if temp_file and os.path.exists(temp_file):
            try:
                os.remove(temp_file)
            except Exception:
                pass
    return resp

app = web.Application()
app.router.add_get("/", health)
app.router.add_get("/mux", mux_stream)

if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
