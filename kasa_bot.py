"""Telegram controls and the single owner of the Kasa plug."""

import asyncio
import logging
from asyncio import sleep
from collections import deque
from collections.abc import AsyncIterator, Callable
from configparser import ConfigParser
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from html import escape
from math import ceil
from pathlib import Path
from threading import Event
from time import monotonic, time

from kasa import Credentials, Device, DeviceConfig, DeviceType, Discover, KasaException
from kasa import TimeoutError as KasaTimeout
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatType, KeyboardButtonStyle, MessageLimit, ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import (
    AIORateLimiter,
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

logger = logging.getLogger(__name__)
DEVICE_TIMEOUT = 10
DEFAULT_CONFIG = """\
[KASA]
ip =
username =
password =

[TELEGRAM]
bot_token =
user_history = 3
button_1 = 2
button_2 = 5
button_3 = 10

[WEBCAM]
enabled = false
port = 0
resolution_width = 1920
resolution_height = 1080

[BOT]
time_label = Seconds
# queue, reject or extend
timer_mode = queue
queue_size = 512
"""


class Settings:
    def __init__(self, path: Path = Path("config.ini")):
        if not path.exists():
            path.touch(mode=0o600, exist_ok=False)
            path.write_text(DEFAULT_CONFIG, encoding="utf-8")
            raise ValueError(f"Created {path}. Set TELEGRAM.bot_token and start again.")

        config = ConfigParser(interpolation=None)
        config.read_string(DEFAULT_CONFIG)
        with path.open(encoding="utf-8-sig") as file:
            config.read_file(file)

        kasa = config["KASA"]
        self.ip = kasa["ip"]
        if self.ip == "192.168.xxx.xxx":
            self.ip = ""
        user, password = kasa["username"], kasa["password"]
        if bool(user) != bool(password):
            raise ValueError("Set both KASA.username and KASA.password, or neither.")
        self.credentials = Credentials(user, password) if user else None

        telegram = config["TELEGRAM"]
        self.token = telegram["bot_token"]
        if not self.token or not self.token.strip("x"):
            raise ValueError(f"Set TELEGRAM.bot_token in {path}.")
        self.history_size = config.getint("TELEGRAM", "user_history")
        self.buttons = {
            key: config.getint("TELEGRAM", key)
            for key in ("button_1", "button_2", "button_3")
        }
        self.label = config["BOT"]["time_label"]
        self.timer_mode = config["BOT"]["timer_mode"].lower()
        if self.timer_mode not in ("queue", "reject", "extend"):
            raise ValueError("BOT.timer_mode must be queue, reject or extend.")
        self.queue_size = config.getint("BOT", "queue_size")
        if self.history_size < 0:
            raise ValueError("TELEGRAM.user_history cannot be negative.")
        if min(self.buttons.values()) <= 0 or self.queue_size <= 0:
            raise ValueError("Button durations and BOT.queue_size must be positive.")

        self.camera = None
        if config.getboolean("WEBCAM", "enabled"):
            port = config.getint("WEBCAM", "port")
            width = config.getint("WEBCAM", "resolution_width")
            height = config.getint("WEBCAM", "resolution_height")
            if port < 0 or width <= 0 or height <= 0:
                raise ValueError("Invalid webcam port or resolution.")
            self.camera = (port, width, height)


@asynccontextmanager
async def connected_plug(settings: Settings) -> AsyncIterator[Device]:
    async with AsyncExitStack() as stack:
        if settings.ip:
            try:
                plug = await Discover.discover_single(
                    settings.ip, credentials=settings.credentials
                )
            except KasaTimeout:
                logger.warning(
                    "No discovery response. Trying a direct legacy connection."
                )
                async with asyncio.timeout(DEVICE_TIMEOUT):
                    plug = await Device.connect(
                        config=DeviceConfig(
                            settings.ip, credentials=settings.credentials
                        )
                    )
            if plug is None:
                raise KasaException(f"No supported device at {settings.ip}.")
            stack.push_async_callback(plug.disconnect)
        else:
            devices = await Discover.discover(credentials=settings.credentials)
            for device in devices.values():
                stack.push_async_callback(device.disconnect)
            if len(devices) != 1:
                found = ", ".join(devices) or "none"
                raise KasaException(
                    f"Set KASA.ip to select a plug. Discovered: {found}."
                )
            plug = next(iter(devices.values()))

        async with asyncio.timeout(DEVICE_TIMEOUT):
            await plug.update()
            if plug.device_type != DeviceType.Plug:
                raise KasaException(f"Device at {plug.host} is not a single plug.")
            await plug.turn_off()
        logger.info("Connected to plug at %s. Power is off.", plug.host)
        yield plug


def capture_photo(port: int, width: int, height: int) -> bytes:
    import cv2

    camera = cv2.VideoCapture()
    try:
        if not camera.open(port):
            raise OSError(f"Could not open webcam {port}.")
        camera.set(cv2.CAP_PROP_FRAME_WIDTH, width)
        camera.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
        ok, frame = camera.read()
        if not ok:
            raise OSError(f"Could not read webcam {port}.")
        ok, image = cv2.imencode(".jpg", frame)
        if not ok:
            raise OSError("Could not encode webcam photo.")
        return image.tobytes()
    except cv2.error as exc:
        raise OSError("Webcam capture failed.") from exc
    finally:
        camera.release()


@dataclass(frozen=True, slots=True)
class Request:
    chat_id: int
    message_id: int
    user: str
    seconds: int | None  # None is a photo request.


class PlugBot:
    def __init__(
        self,
        settings: Settings,
        plug: Device,
        stop: Event,
        report: Callable[[str], None] | None = None,
    ):
        self.settings = settings
        self.plug = plug
        self.report = report
        self.requests: asyncio.Queue[Request] = asyncio.Queue(settings.queue_size)
        self.edits: asyncio.Queue[tuple[int, int]] = asyncio.Queue(
            settings.queue_size + 1
        )
        self.pending_edits: set[tuple[int, int]] = set()
        self.history: deque[str] = deque(maxlen=settings.history_size)
        self.activity: str | None = None
        self.pending_seconds = 0  # Includes a timer waiting for turn_on to finish.
        self.deadline = 0.0
        self.total_seconds = 0
        self.needs_off = False
        self.stop = stop
        self.last_error = ""

        unit = "s" if settings.label == "Seconds" else f" {settings.label}"
        timers = [
            InlineKeyboardButton(
                f"⚡ {seconds}{unit}",
                callback_data=key,
                style=KeyboardButtonStyle.SUCCESS,
            )
            for key, seconds in settings.buttons.items()
        ]
        actions = [
            InlineKeyboardButton(
                "↻ Refresh status",
                callback_data="status",
                style=KeyboardButtonStyle.PRIMARY,
            )
        ]
        if settings.camera:
            actions.append(
                InlineKeyboardButton("📷 Webcam photo", callback_data="webcam-photo")
            )
        self.keyboard = InlineKeyboardMarkup([timers, actions])

    def wait_seconds(self) -> int:
        return self.pending_seconds + max(0, ceil(self.deadline - monotonic()))

    def status(self, *, telegram: bool = False) -> str:
        label = self.settings.label
        idle = "Off not confirmed. Queue paused; retrying." if self.needs_off else "Off"
        wait = self.wait_seconds()
        title = f"Plug: {self.activity or idle}"
        if telegram:
            icon = "⚪"
            if self.deadline:
                icon = "🟢"
            elif self.activity:
                icon = "🟠"
            elif self.needs_off:
                icon = "🔴"
            title = f"{icon} <b>{escape(title)}</b>"
        if self.deadline:
            when = f"in ~{wait - self.pending_seconds}s"
            if telegram:
                # Let Telegram show relative time without polling or per-second edits.
                end = round(time() + self.deadline - monotonic())
                when = f'<tg-time unix="{end}" format="r">{when}</tg-time>'
            title += f"\nScheduled switch-off {when}"
        waiting = f"{self.requests.qsize()}/{self.requests.maxsize}"
        lines = [
            f"Timer mode: {self.settings.timer_mode}  ·  {waiting} waiting",
            f"All timers: ~{wait}s remaining",
            f"On this session: {self.total_seconds:g} {label}",
        ]
        if self.last_error:
            lines.append(self.last_error)
        if self.history:
            lines.extend(("", "Recent activity", *self.history))
        details = "\n".join(lines)[: MessageLimit.MAX_TEXT_LENGTH - len(title) - 1]
        return title + "\n" + (escape(details) if telegram else details)

    async def menu(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if update.message:
            await update.message.reply_text(
                self.status(telegram=True),
                parse_mode=ParseMode.HTML,
                reply_markup=self.keyboard,
            )

    async def button(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query:
            return
        message = query.message
        if not isinstance(message, Message) or message.chat.type not in (
            ChatType.PRIVATE,
            ChatType.GROUP,
            ChatType.SUPERGROUP,
        ):
            await query.answer(
                "Open /start in a private or group chat.", show_alert=True
            )
            return
        if query.data == "status":
            self.refresh(message.chat_id, message.message_id)
            await query.answer()
            return

        seconds = self.settings.buttons.get(query.data or "")
        if seconds is None and not (
            query.data == "webcam-photo" and self.settings.camera
        ):
            await query.answer(
                "This button is unavailable. Open /start.", show_alert=True
            )
            return
        if self.stop.is_set() or (self.needs_off and not self.activity):
            await query.answer(
                "The plug is unavailable. Check /status.", show_alert=True
            )
            return

        sender = query.from_user
        user = (
            f"@{sender.username}"
            if sender.username
            else sender.full_name or "Unknown user"
        )
        # Admit in update order before awaiting any network or hardware I/O.
        mode = self.settings.timer_mode
        busy = self.activity is not None or not self.requests.empty()
        if seconds is not None and mode == "reject" and busy:
            await query.answer("Busy. No timer added. Check /status.", show_alert=True)
            return
        if (
            seconds is not None
            and mode == "extend"
            and (self.deadline or self.pending_seconds)
        ):
            if self.deadline:
                self.deadline = max(self.deadline, monotonic() + seconds)
                answer = f"One timer. ~{self.wait_seconds()}s remaining."
            else:
                # In extend mode there is at most one timer waiting to start.
                self.pending_seconds = max(self.pending_seconds, seconds)
                answer = f"One {self.pending_seconds}s timer will run when ready."
            entry = f"{user} requested {seconds}s on the current timer."
            self.history.append(entry)
            logger.info("%s", entry)
            self.refresh(message.chat_id, message.message_id)
            await query.answer(answer)
            return

        wait = self.wait_seconds()
        request = Request(message.chat_id, message.message_id, user, seconds)
        try:
            self.requests.put_nowait(request)
        except asyncio.QueueFull:
            await query.answer("Queue full. Try again later.", show_alert=True)
            return
        self.pending_seconds += seconds or 0
        position = self.requests.qsize() + int(self.activity is not None)
        logger.info("%s queued %s at position %d.", user, query.data, position)
        if self.deadline:
            self.refresh(message.chat_id, message.message_id)
        elif self.report:
            self.report(self.status())
        estimate = f"~{wait}s"
        if wait >= 60:
            minutes, seconds_left = divmod(wait, 60)
            estimate = f"~{minutes}m {seconds_left}s"
        if self.settings.camera and position > 1:
            estimate += " excluding photos"
        await query.answer(
            f"Queued at position {position}. Estimated wait: {estimate}."
        )

    def refresh(self, chat_id: int, message_id: int) -> None:
        if self.report:
            self.report(self.status())
        target = (chat_id, message_id)
        if target in self.pending_edits:
            return
        try:
            self.edits.put_nowait(target)
        except asyncio.QueueFull:
            logger.warning("Status updates are full. Use /status for the latest state.")
        else:
            self.pending_edits.add(target)

    async def edit_menus(self, bot: Bot) -> None:
        # Coalesce changes per menu. Telegram backoff must never extend a plug timer.
        while True:
            target = await self.edits.get()
            self.pending_edits.remove(target)
            try:
                await bot.edit_message_text(
                    chat_id=target[0],
                    message_id=target[1],
                    text=self.status(telegram=True),
                    parse_mode=ParseMode.HTML,
                    reply_markup=self.keyboard,
                )
            except RetryAfter as exc:
                delay = exc.retry_after
                await asyncio.sleep(
                    delay.total_seconds() if isinstance(delay, timedelta) else delay
                )
                self.refresh(*target)
            except BadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    logger.warning("Could not edit Telegram menu: %s", exc)
            except TelegramError as exc:
                logger.warning("Could not update Telegram status: %s", exc)
            finally:
                self.edits.task_done()

    async def turn_off(self) -> None:
        async with asyncio.timeout(DEVICE_TIMEOUT):
            await self.plug.turn_off()
        self.needs_off = False

    async def turn_on(self, seconds: int) -> int:
        self.needs_off = True  # Even a timed-out turn_on may have reached the plug.
        try:
            async with asyncio.timeout(DEVICE_TIMEOUT):
                await self.plug.turn_on()
        finally:
            if self.settings.timer_mode == "extend":
                seconds = self.pending_seconds
            self.pending_seconds -= seconds
        return seconds

    async def execute(self, request: Request, bot: Bot) -> None:
        if request.seconds is None:
            if not self.settings.camera:
                raise OSError("Webcam is disabled.")
            self.activity = f"Off. Taking a photo for {request.user}"
            self.refresh(request.chat_id, request.message_id)
            async with asyncio.timeout(DEVICE_TIMEOUT):
                photo = await asyncio.to_thread(capture_photo, *self.settings.camera)
            async with asyncio.timeout(30):
                await bot.send_photo(request.chat_id, photo, filename="webcam.jpg")
            self.history.append(f"{request.user} took a photo.")
            return

        self.activity = f"Turning on for {request.user}"
        try:
            seconds = await self.turn_on(request.seconds)
            started = monotonic()
            self.deadline = started + seconds
            self.activity = f"On for {request.user}"
            self.refresh(request.chat_id, request.message_id)
            # A press can move the deadline later while this worker sleeps.
            while (remaining := self.deadline - monotonic()) > 0:
                await sleep(remaining)
            elapsed = round(self.deadline - started, 3)
        finally:
            self.deadline = 0.0
            self.activity = "Turning off"
            await self.turn_off()
        self.total_seconds += elapsed
        self.history.append(f"{request.user}: {elapsed:g} {self.settings.label}")

    async def process_requests(self, bot: Bot) -> None:
        while not self.stop.is_set():
            request = await self.requests.get()
            try:
                if self.stop.is_set():
                    return
                await self.execute(request, bot)
                self.last_error = ""
                logger.info("Completed request from %s.", request.user)
            except (KasaException, OSError, TelegramError) as exc:
                self.last_error = f"Request from {request.user} failed."
                logger.error("%s %s: %s", self.last_error, type(exc).__name__, exc)
            finally:
                self.activity = None
                self.requests.task_done()
                self.refresh(request.chat_id, request.message_id)

            while self.needs_off and not self.stop.is_set():
                try:
                    await self.turn_off()
                except (KasaException, OSError) as exc:
                    logger.error(
                        "Could not turn off plug. Retrying in 5 seconds: %s", exc
                    )
                    await asyncio.sleep(5)
                else:
                    self.refresh(request.chat_id, request.message_id)

    async def run(self, bot: Bot) -> None:
        if self.report:
            self.report(self.status())
        try:
            async with asyncio.TaskGroup() as tasks:
                worker = tasks.create_task(self.process_requests(bot))
                editor = tasks.create_task(self.edit_menus(bot))
                try:
                    await asyncio.to_thread(self.stop.wait)
                finally:
                    self.stop.set()
                    worker.cancel()
                    editor.cancel()
        finally:
            self.pending_seconds = 0
            if not self.requests.empty():
                logger.warning(
                    "Discarding %d waiting requests on stop.", self.requests.qsize()
                )
                while not self.requests.empty():
                    self.requests.get_nowait()
                    self.requests.task_done()
            if self.needs_off:
                try:
                    await self.turn_off()
                except (KasaException, OSError):
                    logger.critical(
                        "Could not confirm power is off. Check the plug manually."
                    )
                    raise


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text(
            "Use /start to choose a duration. Check the timer mode in /status.\n"
            "Queue runs each tap in order. Reject skips taps while busy. "
            "Extend keeps the later switch-off time.\n"
            "Use /status to see the plug, queue and recent activity.\n\n"
            "Created by @FlamingPaw & @ReknarSven\n"
            "https://github.com/FlamingPaw/kasa-telegram-bot"
        )


async def log_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Telegram update failed: %s", context.error, exc_info=context.error)


async def serve(stop: Event, report: Callable[[str], None] | None = None) -> None:
    settings = Settings()
    app = (
        Application.builder()
        .token(settings.token)
        .concurrent_updates(24)
        .rate_limiter(AIORateLimiter())
        .build()
    )
    async with app, connected_plug(settings) as plug:
        if stop.is_set():
            return
        controller = PlugBot(settings, plug, stop, report)
        app.add_handler(CommandHandler(["start", "status"], controller.menu))
        app.add_handler(CommandHandler("help", help_command))
        app.add_handler(CallbackQueryHandler(controller.button))
        app.add_error_handler(log_error)
        try:
            await app.bot.set_my_commands(
                [
                    ("start", "Open plug controls"),
                    ("status", "Show plug and queue status"),
                    ("help", "How to use this bot"),
                ]
            )
        except TelegramError as exc:
            logger.warning("Could not update the Telegram command menu: %s", exc)
        if stop.is_set():
            return
        updater = app.updater
        assert updater is not None
        await app.start()
        try:
            await updater.start_polling(
                allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY],
                drop_pending_updates=True,
            )
            logger.info("Ready. Listening for Telegram requests.")
            await controller.run(app.bot)
        finally:
            try:
                if updater.running:
                    await updater.stop()
            finally:
                await app.stop()
