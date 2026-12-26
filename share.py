"""Serve one Telegram file over a Cloudflare quick tunnel, with Range support."""
import asyncio
import mimetypes
import os
import re
import secrets
import shutil
from urllib.parse import quote

from aiohttp import web

BLOCK = 512 * 1024


def make_app(client, msg, name, token):
    size = msg.file.size

    async def handle(request):
        if request.match_info["token"] != token:
            raise web.HTTPNotFound()
        try:
            wanted = request.http_range
        except ValueError:
            raise web.HTTPRequestRangeNotSatisfiable()
        start, end = wanted.start, wanted.stop
        partial = start is not None or end is not None
        start = 0 if start is None else start
        if start < 0:  # "last N bytes"
            start = max(0, size + start)
        end = size if end is None else min(end, size)
        if start >= end:
            raise web.HTTPRequestRangeNotSatisfiable(headers={"Content-Range": f"bytes */{size}"})
        response = web.StreamResponse(status=206 if partial else 200)
        response.content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        response.content_length = end - start
        response.headers["Accept-Ranges"] = "bytes"
        response.headers["Content-Disposition"] = f"inline; filename*=UTF-8''{quote(name)}"
        if partial:
            response.headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
        await response.prepare(request)
        if request.method == "HEAD":
            return response
        position = start - start % BLOCK
        async for chunk in client.iter_download(msg.media, offset=position,
                                                request_size=BLOCK, file_size=size):
            data = chunk[max(0, start - position):end - position]
            position += len(chunk)
            await response.write(bytes(data))
            if position >= end:
                break
        return response

    app = web.Application()
    app.router.add_get("/{token}/{name}", handle)
    return app


async def share(client, msg, base, on_link):
    """Run until cancelled or until cloudflared exits."""
    local = os.path.join(base, "cloudflared.exe" if os.name == "nt" else "cloudflared")
    exe = local if os.path.isfile(local) else shutil.which("cloudflared")
    if not exe:
        raise RuntimeError("cloudflared پیدا نشد. آن را کنار برنامه بگذارید.")
    name = os.path.basename(msg.file.name or f"file_{msg.id}{msg.file.ext or ''}")
    token = secrets.token_urlsafe(16)
    runner = web.AppRunner(make_app(client, msg, name, token), shutdown_timeout=1)
    await runner.setup()
    process = None
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        process = await asyncio.create_subprocess_exec(
            exe, "tunnel", "--url", f"http://127.0.0.1:{port}",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        found = False
        while True:
            line = await asyncio.wait_for(process.stderr.readline(), None if found else 60)
            if not line:
                raise RuntimeError("cloudflared متوقف شد.")
            match = re.search(rb"https://(?!api\.)[-a-z0-9]+\.trycloudflare\.com", line)
            if match and not found:
                found = True
                on_link(f"{match.group().decode()}/{token}/{quote(name)}")
    finally:
        if process and process.returncode is None:
            process.kill()
        await runner.cleanup()
