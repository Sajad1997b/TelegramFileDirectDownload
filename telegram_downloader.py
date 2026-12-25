"""Telegram file downloader: GUI, resume, selectable number of parts.

pip install telethon cryptg
"""
import asyncio
import json
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

from telethon import TelegramClient, types

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(BASE, "config.json")
SESSION = os.path.join(BASE, "my_session")
DOWNLOADS = os.path.join(BASE, "downloads")
BLOCK = 512 * 1024  # request size; part boundaries are multiples of this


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


class App:
    def __init__(self, root):
        self.root = root
        self.ui = queue.Queue()
        self.client = None
        self.task = None
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

        root.title("دانلودر تلگرام")
        root.resizable(False, False)
        cfg = load_json(CONFIG)
        os.makedirs(DOWNLOADS, exist_ok=True)
        self.api_id = tk.StringVar(value=cfg.get("api_id", ""))
        self.api_hash = tk.StringVar(value=cfg.get("api_hash", ""))
        self.link = tk.StringVar()
        self.folder = tk.StringVar(value=cfg.get("folder", DOWNLOADS))
        self.parts = tk.IntVar(value=cfg.get("parts", 1))
        self.status = tk.StringVar(value="آماده")

        frame = ttk.Frame(root, padding=12)
        frame.grid()

        def row(r, text, widget):
            ttk.Label(frame, text=text).grid(row=r, column=2, sticky="e", padx=6, pady=4)
            widget.grid(row=r, column=1, sticky="we", pady=4)

        row(0, "API ID", ttk.Entry(frame, textvariable=self.api_id, width=55))
        row(1, "API Hash", ttk.Entry(frame, textvariable=self.api_hash, show="*"))
        row(2, "لینک پیام", ttk.Entry(frame, textvariable=self.link))
        ttk.Label(frame, text="خالی = آخرین فایل Saved Messages").grid(row=3, column=1, sticky="e")
        row(4, "پوشه ذخیره", ttk.Entry(frame, textvariable=self.folder))
        ttk.Button(frame, text="انتخاب", command=self.choose).grid(row=4, column=0, padx=4)
        row(5, "تعداد بخش (۱ تا ۸)", ttk.Spinbox(frame, from_=1, to=8, textvariable=self.parts, width=5))

        self.bar = ttk.Progressbar(frame, maximum=100)
        self.bar.grid(row=6, column=0, columnspan=3, sticky="we", pady=8)
        ttk.Label(frame, textvariable=self.status).grid(row=7, column=0, columnspan=3)

        buttons = ttk.Frame(frame)
        buttons.grid(row=8, column=0, columnspan=3, pady=(8, 0))
        self.start_btn = ttk.Button(buttons, text="شروع / ادامه", command=self.start)
        self.start_btn.pack(side="right", padx=4)
        self.pause_btn = ttk.Button(buttons, text="توقف", command=self.pause, state="disabled")
        self.pause_btn.pack(side="right", padx=4)

        root.protocol("WM_DELETE_WINDOW", self.close)
        self.poll()

    # ---------- GUI thread ----------
    def poll(self):
        while not self.ui.empty():
            self.ui.get()()
        self.root.after(100, self.poll)

    def choose(self):
        path = filedialog.askdirectory(initialdir=self.folder.get())
        if path:
            self.folder.set(path)

    def start(self):
        try:
            api_id = int(self.api_id.get().strip())
            parts = max(1, min(8, self.parts.get()))
        except (ValueError, tk.TclError):
            messagebox.showerror("خطا", "API ID و تعداد بخش باید عدد باشند.")
            return
        api_hash = self.api_hash.get().strip()
        folder = self.folder.get().strip()
        if not api_hash or not os.path.isdir(folder):
            messagebox.showerror("خطا", "API Hash یا پوشه ذخیره درست نیست.")
            return
        save_json(CONFIG, {"api_id": str(api_id), "api_hash": api_hash,
                           "folder": folder, "parts": parts})
        self.start_btn.config(state="disabled")
        self.pause_btn.config(state="normal")
        self.status.set("در حال اتصال...")
        coro = self.run(api_id, api_hash, self.link.get().strip(), folder, parts)
        self.task = asyncio.run_coroutine_threadsafe(coro, self.loop)

    def pause(self):
        if self.task:
            self.task.cancel()

    def close(self):
        self.pause()

        async def shutdown():
            await asyncio.sleep(0.3)
            if self.client:
                await self.client.disconnect()

        try:
            asyncio.run_coroutine_threadsafe(shutdown(), self.loop).result(timeout=5)
        except Exception:
            pass
        self.root.destroy()

    # ---------- asyncio thread ----------
    async def ask(self, prompt, hidden=False):
        future = self.loop.create_future()

        def dialog():
            value = simpledialog.askstring("ورود", prompt, show="*" if hidden else "",
                                           parent=self.root)
            self.loop.call_soon_threadsafe(
                lambda: future.done() or future.set_result(value))

        self.ui.put(dialog)
        value = await future
        if not value:
            raise RuntimeError("ورود لغو شد.")
        return value.strip()

    async def find_message(self, link):
        if not link:
            async for m in self.client.iter_messages("me", limit=100):
                if m.file:
                    return m
            return None
        parts = link.split("?")[0].rstrip("/").split("t.me/")[-1].split("/")
        if len(parts) < 2:
            raise RuntimeError("لینک پیام معتبر نیست.")
        if parts[0] == "c":
            await self.client.get_dialogs()
            chat = types.PeerChannel(int(parts[1]))
        else:
            chat = parts[0]
        return await self.client.get_messages(chat, ids=int(parts[-1]))

    async def run(self, api_id, api_hash, link, folder, count):
        final = "آماده"
        try:
            if not self.client:
                self.client = TelegramClient(SESSION, api_id, api_hash)
            await self.client.start(
                phone=lambda: self.ask("شماره موبایل با کد کشور (مثلا ‎+98...):"),
                code_callback=lambda: self.ask("کد تأیید تلگرام:"),
                password=lambda: self.ask("رمز دومرحله‌ای:", hidden=True),
            )
            msg = await self.find_message(link)
            if not msg or not msg.file or not msg.file.size:
                raise RuntimeError("فایلی پیدا نشد.")
            path = await self.download(msg, folder, count)
            final = "✅ ذخیره شد: " + os.path.basename(path)
        except asyncio.CancelledError:
            final = "متوقف شد. برای ادامه «شروع / ادامه» را بزنید."
        except Exception as e:
            final = "❌ خطا: " + str(e)
        finally:
            def finish():
                self.status.set(final)
                self.start_btn.config(state="normal")
                self.pause_btn.config(state="disabled")

            self.ui.put(finish)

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

            def show():
                self.bar["value"] = done * 100 / size
                self.status.set(text)

            self.ui.put(show)

        with open(temp, "r+b") as f:
            async def fetch(part):
                nonlocal last_update
                position = part["start"] + part["done"]
                if position >= part["end"]:
                    return
                async for chunk in self.client.iter_download(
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
    window = tk.Tk()
    App(window)
    window.mainloop()
