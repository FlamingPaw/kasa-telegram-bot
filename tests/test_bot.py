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

from kasa_bot import PlugBot, Settings, connected_plug, serve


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
        self.edits: asyncio.Queue[dict] = asyncio.Queue()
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
            self.edits.put_nowait(params)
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

    async def press(self, controller, data, number=1):
        await controller.button(
            Update.de_json(update(number, data), self.bot), self.context
        )
        return self.bot.answer_callback_query.await_args.kwargs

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
        clock = Mock(return_value=100.0)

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
            clock.return_value += seconds
            await asyncio.sleep(0)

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
                wait = 0
                for position in range(1, count + 1):
                    answer = await api.answers.get()
                    self.assertEqual(answer["callback_query_id"], str(position))
                    self.assertIn(f"position {position}.", answer["text"])
                    if wait < 60:
                        self.assertIn(f"~{wait}s.", answer["text"])
                    else:
                        self.assertIn(f"~{wait // 60}m {wait % 60}s.", answer["text"])
                    wait += durations[position - 1]
                for _ in range(2):
                    reply = await api.replies.get()
                    self.assertIn("200/512 waiting", reply["text"])
                    self.assertEqual(reply["parse_mode"], "HTML")
                    timers, actions = reply["reply_markup"]["inline_keyboard"]
                    self.assertEqual(
                        [button["callback_data"] for button in timers],
                        ["button_1", "button_2", "button_3"],
                    )
                    self.assertTrue(
                        all(button["style"] == "success" for button in timers)
                    )
                    self.assertEqual(actions[0]["style"], "primary")
                    self.assertEqual(actions[0]["callback_data"], "status")
                self.assertEqual(calls, ["off", "on"])

                with (
                    patch("kasa_bot.monotonic", clock),
                    patch("kasa_bot.sleep", fast_timer),
                ):
                    release.set()
                    await finished.wait()
                self.assertEqual(
                    calls, ["off"] + [op for t in durations for op in ("on", t, "off")]
                )
                active = await api.edits.get()
                self.assertEqual(active["parse_mode"], "HTML")
                self.assertIn("On for", active["text"])
                self.assertIn('format="r"', active["text"])
                api.allow_edits.set()
                final = (await api.edits.get())["text"]
                self.assertNotIn("<tg-time", final)
                self.assertIn("Plug: Off", final)
                self.assertIn("0/512 waiting", final)
                self.assertIn(f"On this session: {sum(durations)} Seconds", final)
                self.assertIn("User 201:", final)
                self.assertNotIn("User 198:", final)
            finally:
                self.stop.set()
                await task
        self.plug.disconnect.assert_awaited_once()

    def test_panel_formats_the_deadline_and_keeps_names_and_history_literal(self):
        self.settings.label = "A&B"
        controller = PlugBot(self.settings, self.plug, self.stop)
        controller.deadline = 105.0
        controller.activity = "On for <Sam>"
        controller.history.append("<Kim> & Lee")
        with (
            patch("kasa_bot.monotonic", return_value=100),
            patch("kasa_bot.time", return_value=1800000000),
        ):
            panel = controller.status(telegram=True)
            self.assertIn(
                '<tg-time unix="1800000005" format="r">in ~5s</tg-time>', panel
            )
            self.assertIn("&lt;Sam&gt;", panel)
            self.assertIn("&lt;Kim&gt; &amp; Lee", panel)
            self.assertIn("A&amp;B", panel)
            self.assertIn("On for <Sam>", controller.status())
            self.assertNotIn("<tg-time", controller.status())

    async def test_queue_wait_uses_remaining_time_and_excludes_rejected_work(self):
        self.settings.queue_size = 1
        controller = PlugBot(self.settings, self.plug, self.stop)
        active = asyncio.Event()
        self.bot.edit_message_text.side_effect = lambda **kwargs: active.set()
        with (
            patch("kasa_bot.monotonic", return_value=100.0) as clock,
            self.assertLogs("kasa_bot", "WARNING"),
        ):
            async with self.running(controller):
                await self.press(controller, "button_3")
                await asyncio.wait_for(active.wait(), 1)
                active.clear()
                clock.return_value += 3.25
                answer = await self.press(controller, "button_2")
                self.assertIn("~7s", answer["text"])
                await asyncio.wait_for(active.wait(), 1)
                panel = self.bot.edit_message_text.await_args.kwargs["text"]
                self.assertIn("1/1 waiting", panel)
                self.assertIn("~12s", panel)
                self.assertIn(
                    "Queue full", (await self.press(controller, "button_3"))["text"]
                )
                self.assertIn("~12s", controller.status())
        self.assertEqual(controller.wait_seconds(), 0)

    async def test_group_callback_uses_the_same_menu_and_keeps_the_chat_id(self):
        self.settings.camera = (0, 640, 480)
        controller = PlugBot(self.settings, self.plug, self.stop)
        data = update(7, "button_1")
        query = data["callback_query"]
        query["message"]["chat"] = {"id": -1234, "type": "supergroup"}
        query["from"]["username"] = "Alex"
        await controller.button(Update.de_json(data, self.bot), self.context)
        request = controller.requests.get_nowait()
        self.assertEqual((request.chat_id, request.user), (-1234, "@Alex"))
        self.assertEqual(
            controller.keyboard.inline_keyboard[1][1].callback_data, "webcam-photo"
        )

    async def test_reject_mode_covers_both_waiting_and_running_timers(self):
        self.settings.timer_mode = "reject"
        controller = PlugBot(self.settings, self.plug, self.stop)
        active = asyncio.Event()
        self.plug.turn_on.side_effect = active.set
        await self.press(controller, "button_1")
        self.assertTrue((await self.press(controller, "button_2"))["show_alert"])
        async with self.running(controller):
            await asyncio.wait_for(active.wait(), 1)
            answer = await self.press(controller, "button_3")
            self.assertIn("Busy", answer["text"])
            self.assertTrue(controller.requests.empty())
        self.plug.turn_on.assert_awaited_once()
        self.plug.turn_off.assert_awaited_once()

    async def test_extend_mode_keeps_one_activation_and_never_shortens_it(self):
        self.settings.timer_mode = "extend"
        controller = PlugBot(self.settings, self.plug, self.stop)
        await self.press(controller, "button_1")
        await self.press(controller, "button_2")
        self.assertEqual(controller.requests.qsize(), 1)
        clock = Mock(return_value=100.0)
        sleeps = []

        async def timer(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 1:
                clock.return_value = 103.0
                await self.press(controller, "button_3", 2)
                await self.press(controller, "button_1", 3)
                self.assertEqual(controller.wait_seconds(), 10)
                clock.return_value = 105.0
            else:
                clock.return_value += seconds

        with patch("kasa_bot.monotonic", clock), patch("kasa_bot.sleep", timer):
            async with self.running(controller):
                await asyncio.wait_for(controller.requests.join(), 1)
        self.assertEqual(sleeps, [5, 8])
        self.assertEqual(controller.total_seconds, 13)
        self.plug.turn_on.assert_awaited_once()
        self.plug.turn_off.assert_awaited_once()

    async def test_extend_during_slow_switch_on_uses_the_longest_press(self):
        self.settings.timer_mode = "extend"
        controller = PlugBot(self.settings, self.plug, self.stop)
        starting, release = asyncio.Event(), asyncio.Event()

        async def slow_on():
            starting.set()
            await release.wait()

        self.plug.turn_on.side_effect = slow_on
        await self.press(controller, "button_1")
        async with self.running(controller):
            await asyncio.wait_for(starting.wait(), 1)
            await self.press(controller, "button_3")
            answer = await self.press(controller, "button_2")
            self.assertIn("10s", answer["text"])
            self.assertTrue(controller.requests.empty())
            release.set()
            await asyncio.sleep(0)
            self.assertEqual(controller.wait_seconds(), 10)
        self.plug.turn_off.assert_awaited_once()

    async def test_full_queue_and_stale_buttons_are_answered_without_extra_work(self):
        self.settings.queue_size = 1
        controller = PlugBot(self.settings, self.plug, self.stop)
        for i, data in enumerate(
            ["button_1", "button_2", "webcam-photo", "invalid", "status"], 1
        ):
            await self.press(controller, data, i)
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
        self.settings.buttons["button_1"] = 1
        for number in (1, 2):
            await self.press(controller, "button_1", number)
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
        self.assertEqual(controller.wait_seconds(), 0)
        self.assertNotIn("Recent activity", controller.status())

    async def test_buttons_cannot_start_a_timer_while_off_is_unconfirmed(self):
        self.settings.timer_mode = "extend"
        controller = PlugBot(self.settings, self.plug, self.stop)
        retrying, release = asyncio.Event(), asyncio.Event()

        async def turn_off():
            if self.plug.turn_off.await_count == 1:
                raise KasaException("busy")
            retrying.set()
            await release.wait()

        self.plug.turn_on.side_effect = KasaException("timeout")
        self.plug.turn_off.side_effect = turn_off
        await self.press(controller, "button_1")
        with self.assertLogs("kasa_bot", "ERROR"):
            async with self.running(controller):
                await asyncio.wait_for(retrying.wait(), 1)
                answer = await self.press(controller, "button_3")
                self.assertIn("unavailable", answer["text"])
                self.assertEqual(controller.wait_seconds(), 0)
                self.assertTrue(controller.requests.empty())
                release.set()
                await asyncio.sleep(0)
        self.plug.turn_on.assert_awaited_once()
        self.assertFalse(controller.needs_off)

    async def test_stop_before_worker_starts_prevents_activation(self):
        controller = PlugBot(self.settings, self.plug, self.stop)
        await self.press(controller, "button_3")
        self.stop.set()
        with self.assertLogs("kasa_bot", "WARNING"):
            await asyncio.wait_for(controller.run(self.bot), 1)
        await asyncio.wait_for(controller.requests.join(), 1)
        self.plug.turn_on.assert_not_awaited()

    async def test_stop_cancels_long_timer_and_discards_pending_work(self):
        controller = PlugBot(self.settings, self.plug, self.stop)
        for number in range(3):
            await self.press(controller, "button_3", number)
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
            await self.press(controller, "webcam-photo")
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

    def test_timer_mode_defaults_to_queue_and_rejects_typos(self):
        self.assertEqual(self.settings.timer_mode, "queue")
        for mode in ["queue", "extend", "reject", "typo"]:
            self.path.write_text(
                f"[TELEGRAM]\nbot_token = 1:test\n[BOT]\ntimer_mode = {mode}\n"
            )
            if mode == "typo":
                with self.assertRaisesRegex(ValueError, "timer_mode"):
                    Settings(self.path)
            else:
                self.assertEqual(Settings(self.path).timer_mode, mode)

    def test_rejects_an_unbounded_queue(self):
        self.path.write_text("[TELEGRAM]\nbot_token = 1:test\n[BOT]\nqueue_size = 0\n")
        with self.assertRaisesRegex(ValueError, "queue_size"):
            Settings(self.path)
