# Kasa Telegram Bot

Control one Kasa smart plug from Telegram. Tap a duration to queue a timed activation, or request a photo from an optional local webcam. The bot uses [python-kasa](https://github.com/python-kasa/python-kasa) for local device control and [python-telegram-bot](https://python-telegram-bot.org/) for long polling.

**Before connecting a load:** the bot switches the selected plug off at startup. Anyone who can interact with the bot can operate the plug, see shared activity and, if enabled, request photos. Only use it where this is appropriate. A power or network failure can prevent switch-off; do not rely on a software timer for safety.

## Install or upgrade

Use Python 3.11 or newer on a machine that can reach both Telegram and the plug. Stop any older instance first. Keep your existing `config.ini` in the working directory; missing settings use the defaults below. Older Windows releases do not contain the queue changes.

From the project folder, run `python -m venv .venv`. Activate it with `.venv\Scripts\activate.bat` in Windows Command Prompt or `source .venv/bin/activate` on Linux/macOS. Then run:

```sh
python -m pip install -r requirements.txt
python kasa-telegram-bot.py
```

Click **Start** in the desktop window. The first start creates `config.ini` if missing and stops so you can edit it. Create a bot with `/newbot` in [@BotFather](https://t.me/botfather), put its token in `TELEGRAM.bot_token`, then click **Start** again. Do not share or commit `config.ini`.

For a server without a display, run `python kasa-telegram-bot.py --headless` instead. The desktop uses Tkinter (on some Linux distributions, install `python3-tk`). On Windows, run `build.bat` in the activated environment to build `dist\kasa-telegram-bot.exe`.

## Telegram controls

- `/start` opens the controls without interrupting an active timer.
- `/status` or **Refresh status** shows the bot's current operation, waiting count, completed on-time and recent activity.
- `/help` explains the controls. Existing duration and webcam buttons still work.

The bot answers each accepted press with its position, including any active request. One worker runs timers and photos in arrival order. **512 requests can wait by default**, in addition to the active request. A full queue returns an alert instead of dropping existing work. Queueing keeps Telegram responsive; it does not shorten timers. For example, 100 two-second requests take at least 200 seconds to finish.

Telegram status edits are combined during bursts. A delayed edit cannot extend a timer. If the plug does not acknowledge switch-off, the bot pauses the queue, rejects new work and retries switch-off. Check the plug manually if the problem persists.

**Stop**, closing the window or pressing Ctrl+C in headless mode interrupts the active timer and attempts to turn the plug off. Stopping clears the queue and session history. Each start also discards pending Telegram updates so an old press cannot switch the plug on after a restart. Wait for the bot to report that it is ready before sending commands.

## Configuration

```ini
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
queue_size = 512
```

Leave `ip` blank for automatic discovery if there is only one device. If discovery is ambiguous, select the plug by IP from the logged addresses or run `kasa discover` in the activated environment. An explicit IP takes priority. Provide both Kasa `username` and `password` only if your model requires authentication.

Button durations are positive whole seconds; `time_label` changes the displayed text only. Set `user_history = 0` to hide history. `queue_size` must be positive. Restart the bot after editing settings.

Webcam capture is off by default. Set `enabled = true` and choose the local camera index with `port`. Photos are encoded in memory. Older builds swapped the width and height settings; check your resolution when upgrading.

## Offline tests

Run `python -m unittest discover -s tests -v`. The suite simulates 201 Telegram button presses across multiple polling batches, with a slow switch and a delayed Telegram edit. No token, plug or webcam is needed.
