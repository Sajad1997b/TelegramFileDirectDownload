"""Telegram downloader / uploader with resume (pywebview UI in ui.html)."""
import asyncio
import json
import os
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit

import webview
from share import share
from telethon import TelegramClient, connection, functions, helpers, types, utils

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(BASE, "config.json")
SESSION = os.path.join(BASE, "my_session")
DOWNLOADS = os.path.join(BASE, "downloads")
UPLOADS = os.path.join(BASE, "upload_state")
BLOCK = 512 * 1024


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def split_parts(size, count):
    blocks = (size + BLOCK - 1) // BLOCK
    count = max(1, min(count, blocks))
    edges = [min(size, blocks * i // count * BLOCK) for i in range(count + 1)]
    return [{"start": a, "end": b, "done": 0} for a, b in zip(edges, edges[1:])]


def proxy_options(text):
    """Turn the proxy field into TelegramClient keyword arguments."""
    if not text:
        return {}
    url = urlsplit(text)
    query = parse_qs(url.query)
    if url.scheme == "tg" or url.netloc in ("t.me", "telegram.me"):
        try:
            server, port = query["server"][0], int(query["port"][0])
            secret = query["secret"][0]
        except (KeyError, ValueError):
            raise RuntimeError("لینک پروکسی MTProto کامل نیست.")
        if secret.lower().startswith("ee") or (secret.startswith("7") and not all(c in "0123456789abcdefABCDEF" for c in secret)):
            try:
                from fake_tls import FakeTLS
            except ImportError:
                raise RuntimeError("برای سکرت ee کتابخانه‌ها را دوباره نصب کنید (پایتون 3.10+).")
            key = secret[2:] if secret.lower().startswith("ee") else secret[1:]
            return {"connection": FakeTLS, "proxy": (server, port, key)}
        return {"connection": connection.ConnectionTcpMTProxyRandomizedIntermediate,
                "proxy": (server, port, secret)}
    if url.scheme in ("socks5", "socks4", "http") and url.hostname and url.port:
        return {"proxy": {"proxy_type": url.scheme, "addr": url.hostname, "port": url.port,
                          "rdns": True,
                          "username": unquote(url.username) if url.username else None,
                          "password": unquote(url.password) if url.password else None}}
    raise RuntimeError("پروکسی معتبر نیست. نمونه: socks5://127.0.0.1:10808")


class Api:
    """Public methods are callable from JavaScript."""

    def __init__(self):
        self._window = self._client = self._key = self._task = self._answer = None
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()

    def config(self):
        return {"folder": DOWNLOADS, "parts": 1, **load_json(CONFIG)}

    def pick_folder(self):
        result = self._window.create_file_dialog(webview.FOLDER_DIALOG)
        return result[0] if result else None

    def pick_file(self):
        result = self._window.create_file_dialog(webview.OPEN_DIALOG)
        return result[0] if result else None

    def start(self, kind, data):
        if self._task and not self._task.done():
            return
        self._task = asyncio.run_coroutine_threadsafe(self._run(kind, data), self._loop)

    def pause(self):
        if self._task:
            self._task.cancel()

    def answer(self, value):
        future = self._answer
        if future:
            self._loop.call_soon_threadsafe(lambda: future.done() or future.set_result(value))

    def _emit(self, name, *args):
        try:
            self._window.evaluate_js(f"{name}(...{json.dumps(args)})")
        except Exception:
            pass  # window already closed

    async def _ask(self, prompt, hidden=False):
        self._answer = self._loop.create_future()
        self._emit("ask", prompt, hidden)
        value = await self._answer
        if not value:
            raise RuntimeError("ورود لغو شد.")
        return value.strip()

    async def _connect(self, d):
        key = (int(d["api_id"]), d["api_hash"].strip(), d["proxy"].strip())
        if self._client and key != self._key:
            await self._client.disconnect()
            self._client = None
        if not self._client:
            self._client = TelegramClient(SESSION, key[0], key[1], **proxy_options(key[2]))
            self._key = key
        await self._client.start(
            phone=lambda: self._ask("شماره موبایل با کد کشور (+98...)"),
            code_callback=lambda: self._ask("کد تأیید تلگرام"),
            password=lambda: self._ask("رمز دومرحله‌ای", True),
        )

    async def _run(self, kind, d):
        final = "آماده"
        try:
            save_json(CONFIG, {k: d[k] for k in ("api_id", "api_hash", "proxy", "folder", "parts")})
            count = max(1, min(8, int(d["parts"])))
            self._emit("progress", 0, "در حال اتصال...")
            await self._connect(d)
            if kind in ("download", "link"):
                msg = await self.find_message(d["link"].strip())
                if not msg or not msg.file or not msg.file.size:
                    raise RuntimeError("فایلی پیدا نشد.")
                if kind == "link":
                    self._emit("progress", 0, "در حال ساخت لینک...")
                    await share(self._client, msg, BASE, lambda url: self._emit("linked", url))
                else:
                    os.makedirs(d["folder"], exist_ok=True)
                    path = await self.download(msg, d["folder"], count)
                    final = "✅ ذخیره شد: " + os.path.basename(path)
            else:
                await self._upload(d["file"], d["dest"].strip(), d["caption"],
                                   d["mode"] == "file", count)
                final = "✅ ارسال شد."
        except asyncio.CancelledError:
            final = "متوقف شد. برای ادامه دوباره شروع را بزنید."
        except Exception as e:
            final = "❌ خطا: " + str(e)
        finally:
            self._emit("finished", final)

    async def _entity(self, dest):
        if not dest:
            return "me"
        if "t.me/c/" in dest:
            await self._client.get_dialogs()
            return types.PeerChannel(int(dest.split("t.me/c/")[1].split("/")[0]))
        return dest

    async def _upload(self, path, dest, caption, as_file, count):
        if not os.path.isfile(path):
            raise RuntimeError("اول یک فایل انتخاب کنید.")
        info = os.stat(path)
        size, name = info.st_size, os.path.basename(path)
        me = await self._client.get_me()
        total = (size + BLOCK - 1) // BLOCK
        if not size or total > (8000 if me.premium else 4000):
            raise RuntimeError("فایل خالی است یا از سقف حجم تلگرام بزرگ‌تر است.")
        ext = os.path.splitext(name)[1].lower()
        photo = not as_file and ext in (".jpg", ".jpeg", ".png")
        if photo and size > 10 * 1024 * 1024:
            raise RuntimeError("عکس بالای ۱۰ مگابایت را به صورت «فایل» بفرستید.")
        entity = await self._entity(dest)

        os.makedirs(UPLOADS, exist_ok=True)
        state_file = os.path.join(UPLOADS, f"{me.id}_{size}_{int(info.st_mtime)}_{name}.json")
        state = load_json(state_file)
        # Telegram keeps uploaded parts only temporarily
        if not state or time.time() - state["time"] > 3600:
            state = {"id": helpers.generate_random_long(), "done": [], "time": time.time()}
        done = set(state["done"])
        todo = iter([i for i in range(total) if i not in done])
        big = size > 10 * 1024 * 1024
        began, initial = time.monotonic(), len(done)

        with open(path, "rb") as f:
            async def worker():
                for i in todo:
                    f.seek(i * BLOCK)
                    chunk = f.read(BLOCK)
                    if big:
                        request = functions.upload.SaveBigFilePartRequest(state["id"], i, total, chunk)
                    else:
                        request = functions.upload.SaveFilePartRequest(state["id"], i, chunk)
                    if not await self._client(request):
                        raise RuntimeError("آپلود یک بخش ناموفق بود.")
                    done.add(i)
                    state.update(done=sorted(done), time=time.time())
                    save_json(state_file, state)
                    sent = min(size, len(done) * BLOCK)
                    speed = (len(done) - initial) * BLOCK / max(time.monotonic() - began, 0.1)
                    self._emit("progress", sent * 100 / size,
                               f"{sent / size:.1%}  |  {sent / 1048576:.1f} / {size / 1048576:.1f} MB"
                               f"  |  {speed / 1048576:.2f} MB/s")

            tasks = [asyncio.ensure_future(worker()) for _ in range(count)]
            try:
                await asyncio.gather(*tasks)
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        if big:
            handle = types.InputFileBig(state["id"], total, name)
        else:
            handle = types.InputFile(state["id"], total, name, "")
        options = {"caption": caption, "force_document": as_file}
        if as_file:
            options["attributes"] = [types.DocumentAttributeFilename(name)]
        elif not photo:
            attributes, mime = utils.get_attributes(path, supports_streaming=True)
            options.update(attributes=attributes, mime_type=mime, supports_streaming=True)
        self._emit("progress", 100, "در حال ارسال پیام...")
        try:
            await self._client.send_file(entity, handle, **options)
        except Exception as e:
            if "FilePart" in type(e).__name__:
                os.remove(state_file)  # expired on server: start over next time
            raise
        os.remove(state_file)

    async def find_message(self, link):
        if not link:
            async for m in self._client.iter_messages("me", limit=100):
                if m.file:
                    return m
            return None
        parts = link.split("?")[0].rstrip("/").split("t.me/")[-1].split("/")
        if len(parts) < 2:
            raise RuntimeError("لینک پیام معتبر نیست.")
        if parts[0] == "c":
            await self._client.get_dialogs()
            chat = types.PeerChannel(int(parts[1]))
        else:
            chat = parts[0]
        return await self._client.get_messages(chat, ids=int(parts[-1]))

    async def download(self, msg, folder, count):
        size = msg.file.size
        media = msg.photo or msg.document
        name = os.path.basename(msg.file.name or f"file_{msg.id}{msg.file.ext or ''}")
        stem, ext = os.path.splitext(name)
        path = os.path.join(folder, f"{stem}_{media.id}{ext}")
        temp, state_file = path + ".part", path + ".state"

        if os.path.exists(path) and os.path.getsize(path) == size:
            return path

        state = load_json(state_file)
        if state.get("size") != size or not os.path.exists(temp):
            state = {"size": size, "parts": split_parts(size, count)}
            with open(temp, "wb") as f:
                f.truncate(size)
            save_json(state_file, state)

        parts = state["parts"]
        began = time.monotonic()
        initial = sum(p["done"] for p in parts)
        last_update = 0.0

        def report():
            done = sum(p["done"] for p in parts)
            speed = (done - initial) / max(time.monotonic() - began, 0.1)
            text = (f"{done / size:.1%}  |  {done / 1048576:.1f} / {size / 1048576:.1f} MB"
                    f"  |  {speed / 1048576:.2f} MB/s  |  بخش‌ها: {len(parts)}")

            self._emit("progress", done * 100 / size, text)

        with open(temp, "r+b") as f:
            async def fetch(part):
                nonlocal last_update
                position = part["start"] + part["done"]
                if position >= part["end"]:
                    return
                async for chunk in self._client.iter_download(
                        msg.media, offset=position, request_size=BLOCK, file_size=size):
                    data = chunk[:part["end"] - position]
                    f.seek(position)
                    f.write(data)
                    f.flush()
                    position += len(data)
                    part["done"] += len(data)
                    save_json(state_file, state)
                    if time.monotonic() - last_update > 0.3:
                        last_update = time.monotonic()
                        report()
                    if position >= part["end"]:
                        break

            tasks = [asyncio.ensure_future(fetch(p)) for p in parts]
            try:
                await asyncio.gather(*tasks)
            finally:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        if sum(p["done"] for p in parts) != size:
            raise RuntimeError("دانلود ناقص ماند؛ دوباره «ادامه» را بزنید.")
        report()
        os.replace(temp, path)
        os.remove(state_file)
        return path


if __name__ == "__main__":
    api = Api()
    with open(os.path.join(BASE, "ui.html"), encoding="utf-8") as page:
        api._window = webview.create_window("انتقال فایل تلگرام", html=page.read(), js_api=api,
                                            width=620, height=820, background_color="#e6ebf2")
    webview.start()
    api.pause()
    if api._client:
        try:
            asyncio.run_coroutine_threadsafe(api._client.disconnect(), api._loop).result(5)
        except Exception:
            pass
