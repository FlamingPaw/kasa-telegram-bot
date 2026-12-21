import asyncio
import json
import threading
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch

from kasa import Device, DeviceType, Discover, KasaException
from telegram import Bot, Update
from telegram.ext import CallbackContext
from telegram.request import HTTPXRequest

from kasa_bot import PlugBot, Request, Settings, connected_plug, serve


def update(number, data):
    sender = {"id": number, "first_name": f"User {number}", "is_bot": False}
    message = {"message_id": 7, "date": 1, "chat": {"id": 42, "type": "private"}}
    if data.startswith("/"):
        message["from"] = sender
        message["text"] = data
        message["entities"] = [
            {"type": "bot_command", "offset": 0, "length": len(data)}
        ]
        return {"update_id": number, "message": message}
    return {
        "update_id": number,
        "callback_query": {
            "id": str(number),
            "from": sender,
            "message": message,
            "chat_instance": "test",
            "data": data,
        },
    }


class OfflineTelegram:
    """Run the real Telegram polling, dispatch and serialization without a network."""

    def __init__(self):
        self.batches: asyncio.Queue[list[dict]] = asyncio.Queue()
        self.answers: asyncio.Queue[dict] = asyncio.Queue()
        self.replies: asyncio.Queue[dict] = asyncio.Queue()
        self.edits: asyncio.Queue[str] = asyncio.Queue()
        self.allow_edits = asyncio.Event()
        self.drop_pending = False

    async def request(self, url, method, request_data=None, **kwargs):
        params = request_data.parameters if request_data else {}
        endpoint = url.rsplit("/", 1)[-1]
        result: object = True
        if endpoint == "getMe":
            result = {
                "id": 1,
                "is_bot": True,
                "first_name": "Bot",
                "username": "test_bot",
            }
        elif endpoint == "getUpdates":
            result = await self.batches.get() if params["timeout"] else []
        elif endpoint == "answerCallbackQuery":
            self.answers.put_nowait(params)
        elif endpoint == "sendMessage":
            self.replies.put_nowait(params)
            result = update(1, "/start")["message"]
        elif endpoint == "editMessageText":
            self.edits.put_nowait(params["text"])
            await self.allow_edits.wait()
        elif endpoint == "deleteWebhook":
            self.drop_pending = params.get("drop_pending_updates")
        elif endpoint != "setMyCommands":
            raise AssertionError(f"Unexpected Telegram call: {endpoint}")
        return 200, json.dumps({"ok": True, "result": result}).encode()


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / "config.ini"
        self.path.write_text(
            "[KASA]\nip = 192.168.xxx.xxx\n[TELEGRAM]\nbot_token = 1:test\n"
        )
        self.settings = Settings(self.path)
        self.plug = AsyncMock(spec=Device)
        self.plug.host = "192.0.2.1"
        self.plug.device_type = DeviceType.Plug
        self.bot = AsyncMock(spec=Bot)
        self.context = Mock(spec=CallbackContext)
        self.stop = threading.Event()

    @asynccontextmanager
    async def running(self, controller):
        task = asyncio.create_task(controller.run(self.bot))
        try:
            yield
        finally:
            self.stop.set()
            await asyncio.wait_for(task, 2)

    async def test_burst_during_slow_switch_and_stalled_telegram_edit(self):
        api = OfflineTelegram()
        self.enterContext(patch.object(HTTPXRequest, "do_request", api.request))
        self.enterContext(
            patch.object(Discover, "discover", return_value={self.plug.host: self.plug})
        )
        self.enterContext(patch("kasa_bot.Settings", return_value=self.settings))

        count = 201
        buttons = [f"button_{i % 3 + 1}" for i in range(count)]
        durations = [self.settings.buttons[key] for key in buttons]
        calls = []
        started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        real_sleep = asyncio.sleep

        async def turn_on():
            calls.append("on")
            started.set()
            await release.wait()

        async def turn_off():
            calls.append("off")
            if self.plug.turn_off.await_count == count + 1:  # Includes startup.
                finished.set()

        async def fast_timer(seconds):
            calls.append(seconds)
            await real_sleep(0)

        self.plug.turn_on.side_effect = turn_on
        self.plug.turn_off.side_effect = turn_off
        async with asyncio.timeout(10):
            task = asyncio.create_task(serve(self.stop))
            try:
                api.batches.put_nowait([update(1, buttons[0])])
                await started.wait()
                self.assertTrue(api.drop_pending)
                for start in (1, 101):
                    api.batches.put_nowait(
                        [update(i + 1, buttons[i]) for i in range(start, start + 100)]
                    )
                api.batches.put_nowait([update(202, "/start"), update(203, "/status")])
                for position in range(1, count + 1):
                    answer = await api.answers.get()
                    self.assertEqual(answer["callback_query_id"], str(position))
                    self.assertIn(f"position {position}.", answer["text"])
                for _ in range(2):
                    reply = await api.replies.get()
                    self.assertIn("200/512 waiting", reply["text"])
                self.assertEqual(calls, ["off", "on"])

                with patch("kasa_bot.asyncio.sleep", fast_timer):
                    release.set()
                    await finished.wait()
                self.assertEqual(
                    calls, ["off"] + [op for t in durations for op in ("on", t, "off")]
                )
                self.assertIn("On for", await api.edits.get())
                api.allow_edits.set()
                final = await api.edits.get()
                self.assertIn("Plug: Off", final)
                self.assertIn("0/512 waiting", final)
                self.assertIn(f"On this session: {sum(durations)} Seconds", final)
                self.assertIn("User 201:", final)
                self.assertNotIn("User 198:", final)
            finally:
                self.stop.set()
                await task
        self.plug.disconnect.assert_awaited_once()

    async def test_full_queue_and_stale_buttons_are_answered_without_extra_work(self):
        self.settings.queue_size = 1
        controller = PlugBot(self.settings, self.plug, self.stop)
        for i, data in enumerate(
            ["button_1", "button_2", "webcam-photo", "invalid", "status"], 1
        ):
            await controller.button(
                Update.de_json(update(i, data), self.bot), self.context
            )
        answers = self.bot.answer_callback_query.await_args_list
        self.assertEqual(len(answers), 5)
        self.assertIn("Queue full", answers[1].kwargs["text"])
        self.assertTrue(all(answer.kwargs["show_alert"] for answer in answers[1:4]))
        self.assertEqual(controller.requests.qsize(), 1)
        self.assertEqual(controller.requests.get_nowait().seconds, 2)
        self.plug.turn_on.assert_not_awaited()

    async def test_failed_request_retries_off_before_the_next_activation(self):
        self.settings.history_size = 0
        controller = PlugBot(self.settings, self.plug, self.stop)

        async def turn_on():
            if self.plug.turn_on.await_count == 1:
                await asyncio.Event().wait()

        self.plug.turn_on.side_effect = turn_on
        self.plug.turn_off.side_effect = [KasaException("busy"), None, None]
        for user in ["first", "second"]:
            controller.requests.put_nowait(Request(1, 2, user, 1))
        with (
            self.assertLogs("kasa_bot", "ERROR"),
            patch("kasa_bot.DEVICE_TIMEOUT", 0.05),
        ):
            async with self.running(controller):
                await asyncio.wait_for(controller.requests.join(), 2)
        self.assertEqual(
            [call[0] for call in self.plug.mock_calls],
            ["turn_on", "turn_off", "turn_off", "turn_on", "turn_off"],
        )
        self.assertEqual(controller.total_seconds, 1)
        self.assertNotIn("Recent activity", controller.status())

    async def test_stop_before_worker_starts_prevents_activation(self):
        controller = PlugBot(self.settings, self.plug, self.stop)
        controller.requests.put_nowait(Request(1, 2, "User", 60))
        self.stop.set()
        await asyncio.wait_for(controller.run(self.bot), 1)
        await asyncio.wait_for(controller.requests.join(), 1)
        self.plug.turn_on.assert_not_awaited()

    async def test_stop_cancels_long_timer_and_discards_pending_work(self):
        controller = PlugBot(self.settings, self.plug, self.stop)
        for _ in range(3):
            controller.requests.put_nowait(Request(1, 2, "User", 60))
        active = asyncio.Event()
        self.bot.edit_message_text.side_effect = lambda **kwargs: active.set()
        with self.assertLogs("kasa_bot", "WARNING"):
            async with self.running(controller):
                await asyncio.wait_for(active.wait(), 2)
        await asyncio.wait_for(controller.requests.join(), 1)
        self.plug.turn_on.assert_awaited_once()
        self.plug.turn_off.assert_awaited_once()
        self.assertEqual(controller.total_seconds, 0)

    async def test_photo_uses_a_thread_and_no_plug_timer(self):
        self.settings.camera = (0, 640, 480)
        controller = PlugBot(self.settings, self.plug, self.stop)
        threads = []

        def capture(*args):
            threads.append(threading.get_ident())
            return b"photo"

        with patch("kasa_bot.capture_photo", capture):
            await controller.button(
                Update.de_json(update(1, "webcam-photo"), self.bot), self.context
            )
            async with self.running(controller):
                await asyncio.wait_for(controller.requests.join(), 2)
        self.assertNotIn(threading.get_ident(), threads)
        self.bot.send_photo.assert_awaited_once_with(
            42, b"photo", filename="webcam.jpg"
        )
        self.plug.turn_on.assert_not_awaited()

    async def test_refuses_to_switch_a_non_plug_and_disconnects(self):
        self.settings.ip = self.plug.host
        self.plug.device_type = DeviceType.Bulb
        with (
            patch.object(Discover, "discover_single", return_value=self.plug),
            self.assertRaisesRegex(KasaException, "not a single plug"),
        ):
            async with connected_plug(self.settings):
                self.fail("A bulb was selected for plug control.")
        self.plug.turn_off.assert_not_awaited()
        self.plug.disconnect.assert_awaited_once()

    def test_rejects_an_unbounded_queue(self):
        self.path.write_text("[TELEGRAM]\nbot_token = 1:test\n[BOT]\nqueue_size = 0\n")
        with self.assertRaisesRegex(ValueError, "queue_size"):
            Settings(self.path)
