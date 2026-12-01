"""The owner's Telegram for JARVIS Code events (owner, 1.12.2026: «Включи оперативные уведомления JARVIS Code в
существующий Telegram владельца. Начало задачи, исполнитель, результат, ошибки, квоты, воркеры, прогресс. Обычный
Python, без расходования токенов на отчёты»).

Events go to an outbox in the profile and leave in batches, at most one message a minute, through the channel of
autopilot.json "notify": {"ssh": "<host>", "env": "<path>"}: the owner's JARVIS server sends the message with its own
bot — the bot key stays on that server (its env file), it never comes here. No channel — nothing is sent, the outbox
keeps the last lines. A failed send keeps them for the next try.
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time

from . import conf

GAP = 60                          # seconds between two messages
KEEP = 200                        # lines the outbox keeps when nothing can be sent
IMPORTANT = re.compile(r"попытка \d+, исполнитель|принято|не принято|не отработал|квот|free-limit|ошибка|упал|сбой|"
                       r"слот|воркер|режим «сама»|откат|пауз|ждёт владельца|итог:", re.I)
# runs on the server: the env file is read there, the text comes base64-encoded; on error only its type is printed
# (the bot key is in the address of the request)
SEND = '''
import base64, sys, urllib.parse, urllib.request
env = {}
for line in open(sys.argv[1], encoding="utf-8"):
    if "=" in line and not line.lstrip().startswith("#"):
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip("\\"'")
text = base64.b64decode(sys.argv[2]).decode("utf-8")[:3900]
data = urllib.parse.urlencode({"chat_id": env["JARVIS_OWNER_ID"], "text": text,
                               "disable_notification": "true"}).encode()
try:
    urllib.request.urlopen("https://api.telegram.org/bot%s/sendMessage" % env["JARVIS_TELEGRAM_TOKEN"], data=data,
                           timeout=20).close()
except Exception as ex:
    print("telegram: " + type(ex).__name__)
    sys.exit(1)
'''


def _path(name: str) -> str:
    return os.path.join(conf.PROFILE, name)


def channel() -> dict:
    try:
        with open(_path("autopilot.json"), encoding="utf-8") as f:
            return json.load(f).get("notify") or {}
    except (OSError, ValueError):
        return {}


def post(text: str) -> None:
    os.makedirs(conf.PROFILE, exist_ok=True)
    with open(_path("notify-outbox.txt"), "a", encoding="utf-8") as f:
        f.write(f"{conf.now()[11:16]} {' '.join(str(text).split())[:400]}\n")


def ssh_sender(ch: dict):
    def send(text: str) -> bool:
        b64 = lambda s: base64.b64encode(s.encode("utf-8")).decode("ascii")     # noqa: E731 — quoting-safe
        # the script comes on stdin (`python3 -`), the text as base64: nothing to quote on the way through ssh
        cmd = ["ssh", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes", ch["ssh"], "sudo", "-n", "python3", "-",
               ch.get("env") or "/etc/jarvis/env", b64(text)]
        try:
            return subprocess.run(cmd, input=SEND.encode("utf-8"), capture_output=True, timeout=60,
                                  creationflags=conf.NO_WINDOW).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False
    return send


def flush(force: bool = False, sender=None, now: float | None = None) -> bool:
    """Send what the outbox holds as one message, if a minute has passed since the last one (or `force`)."""
    now = time.time() if now is None else now
    box, mark, lk = _path("notify-outbox.txt"), _path("notify-last.txt"), _path("notify.lock")
    try:
        if not os.path.getsize(box):
            return False
    except OSError:
        return False
    try:
        last = float(open(mark, encoding="utf-8").read().strip() or 0)
    except (OSError, ValueError):
        last = 0.0
    if not force and now - last < GAP:
        return False
    try:                                                    # one sender at a time across the runs and slots
        fd = os.open(lk, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        try:
            if now - os.path.getmtime(lk) < 120:
                return False
            os.remove(lk)
        except OSError:
            return False
        return flush(force, sender, now)
    try:
        with open(box, encoding="utf-8") as f:
            lines = [ln.rstrip("\n") for ln in f if ln.strip()]
        if not lines:
            return False
        if sender is None:
            ch = channel()
            if not ch.get("ssh"):
                with open(box, "w", encoding="utf-8") as f:            # nowhere to send: keep the tail only
                    f.write("\n".join(lines[-KEEP:]) + "\n")
                return False
            sender = ssh_sender(ch)
        shown = lines[-40:]
        text = "JARVIS Code\n" + ("\n".join(shown))[-3500:]
        if len(lines) > len(shown):
            text += f"\n(и ещё {len(lines) - len(shown)} событий раньше — журнал logs/)"
        if not sender(text):
            with open(box, "w", encoding="utf-8") as f:
                f.write("\n".join(lines[-KEEP:]) + "\n")
            return False
        with open(box, "w", encoding="utf-8"):
            pass
        with open(mark, "w", encoding="utf-8") as f:
            f.write(str(now))
        return True
    finally:
        try:
            os.remove(lk)
        except OSError:
            pass


def tee(log, project: str):
    """The run's log, and its important lines to the owner's Telegram."""
    def write(message):
        out = log(message)
        text = str(message)
        if IMPORTANT.search(text):
            try:
                post(f"{project}: {text.strip()}")
                flush()
            except OSError:
                pass
        return out
    for attr in ("_jc_stamped",):
        if hasattr(log, attr):
            setattr(write, attr, getattr(log, attr))
    return write
