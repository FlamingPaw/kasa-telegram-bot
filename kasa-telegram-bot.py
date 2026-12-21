#!/usr/bin/env python
"""Desktop and headless entry points for the Kasa Telegram bot."""

import argparse
import asyncio
import configparser
import logging
import signal
from collections import deque
from collections.abc import Callable
from threading import Event, Thread

from kasa import KasaException
from telegram.error import InvalidToken, TelegramError

from kasa_bot import serve

logger = logging.getLogger(__name__)


def run(stop: Event, report: Callable[[str], None] | None = None) -> int:
    try:
        asyncio.run(serve(stop, report))
    except KeyboardInterrupt:
        logger.info("Interrupted.")
    except InvalidToken:
        logger.error("Invalid Telegram token. Check TELEGRAM.bot_token in config.ini.")
        return 1
    except configparser.Error as exc:
        logger.error("Cannot parse config.ini: %s", type(exc).__name__)
        return 1
    except (ValueError, OSError, KasaException, TelegramError) as exc:
        logger.error("%s: %s", type(exc).__name__, exc)
        return 1
    return 0


def dashboard() -> None:
    import tkinter as tk
    from tkinter import ttk
    from tkinter.scrolledtext import ScrolledText

    root = tk.Tk()
    root.title("Kasa Telegram Bot")
    root.minsize(560, 420)
    frame = ttk.Frame(root, padding=16)
    frame.pack(fill="both", expand=True)
    controls = ttk.Frame(frame)
    controls.pack(fill="x")
    state = tk.StringVar(value="Stopped")
    ttk.Label(controls, textvariable=state, font=("TkDefaultFont", 14, "bold")).pack(
        side="left"
    )

    live = tk.StringVar(value="Start the bot to see plug and queue status.")
    panel = ttk.LabelFrame(frame, text="Live status", padding=12)
    panel.pack(fill="x", pady=12)
    ttk.Label(panel, textvariable=live, justify="left", wraplength=520).pack(anchor="w")
    ttk.Label(frame, text="Activity").pack(anchor="w")
    log = ScrolledText(frame, state="disabled", width=80, height=16, wrap="word")
    log.pack(fill="both", expand=True, pady=(4, 0))

    # Only the Tk main thread touches widgets; a burst replaces stale snapshots.
    snapshots: deque[str] = deque(maxlen=1)
    lines: deque[str] = deque(maxlen=500)

    class DashboardLog(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(self.format(record))

    handler = DashboardLog()
    handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
    logging.getLogger().addHandler(handler)
    stop = Event()
    thread: Thread | None = None
    closing = False

    def start() -> None:
        nonlocal thread
        stop.clear()
        state.set("Starting...")
        live.set("Connecting to Telegram and the plug...")
        start_button.configure(state="disabled")
        stop_button.configure(state="normal")
        thread = Thread(target=run, args=(stop, snapshots.append), name="telegram")
        thread.start()

    def stop_bot() -> None:
        state.set("Stopping...")
        stop_button.configure(state="disabled")
        stop.set()

    def close() -> None:
        nonlocal closing
        closing = True
        start_button.configure(state="disabled")
        stop_bot()

    def refresh() -> None:
        nonlocal thread
        if snapshots:
            live.set("\n".join(snapshots.pop().splitlines()[:10]))
            if not stop.is_set():
                state.set("Running")
        if lines:
            log.configure(state="normal")
            for _ in range(len(lines)):
                log.insert("end", lines.popleft() + "\n")
            log.delete("1.0", "end-501lines")
            log.see("end")
            log.configure(state="disabled")
        if thread and not thread.is_alive():
            thread = None
            state.set("Stopped")
            live.set("See activity for details.")
            start_button.configure(state="normal")
            stop_button.configure(state="disabled")
        if closing and not thread:
            root.destroy()
            return
        root.after(100, refresh)

    ttk.Button(controls, text="Exit", command=close).pack(side="right")
    stop_button = ttk.Button(controls, text="Stop", command=stop_bot, state="disabled")
    stop_button.pack(side="right", padx=6)
    start_button = ttk.Button(controls, text="Start", command=start)
    start_button.pack(side="right")
    root.protocol("WM_DELETE_WINDOW", close)
    refresh()
    try:
        root.mainloop()
    finally:
        stop.set()
        logging.getLogger().removeHandler(handler)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--headless", action="store_true", help="Run without the desktop window"
    )
    args = parser.parse_args()
    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.headless:
        stop = Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        return run(stop)
    dashboard()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
