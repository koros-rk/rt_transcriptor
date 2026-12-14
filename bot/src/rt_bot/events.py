"""Events of the server -> messages. An event is confirmed only after Telegram took the message, so a
crash may repeat one but never loses a transcript."""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramNotFound,
                                TelegramRetryAfter, TelegramServerError)

from . import keys, texts
from .api import ApiError
from .handlers import App, credentials, drop, send_transcript, start

log = logging.getLogger("rt_bot.events")


class Later(Exception):
    """Not delivered, but it may work in a moment."""


async def deliver(bot: Bot, app: App, e: dict, tg: int) -> None:
    ev, d = e["event"], e["data"]
    if ev == "delete_message":
        return await drop(bot, tg, d.get("message"))
    if ev == "account_approved":
        app.asks.pop(tg, None)
        await bot.send_message(tg, "🎉 <b>Доступ відкрито!</b>")
        await credentials(bot, tg, app)
        return await start(bot, tg, app)
    if ev == "account_rejected":
        app.asks.pop(tg, None)
        await bot.send_message(tg, texts.error("rejected"))
        return None
    if ev == "access_request":
        from html import escape
        await bot.send_message(tg, f"🙋 <b>Запит на доступ</b>\n\n{escape(d.get('name') or '—')}\nПошта: <code>{escape(d['email'])}</code>\n"
                                   f"Telegram ID: <code>{d['tg']}</code>\n\nСхвалюй, лише якщо знаєш, що це пошта цієї людини: "
                                   "на неї можуть поширювати записи.", reply_markup=keys.request(d["tg"]))
        return None
    if ev == "expiring":
        n = texts.plural(d["count"], "запис", "записи", "записів")
        await bot.send_message(tg, f"🗑 Протягом доби із сервера видалиться {n}. Потрібні тексти збережи зараз.",
                               reply_markup=keys.kb([keys.b("📂 Мої записи", "list:all:0")]))
        return None
    if ev == "editor_problem":
        await bot.send_message(tg, texts.editor_problem(d["reason"]))
        return None
    rid = d.get("recording_id")
    if not rid:
        return None
    r = await app.api.recording(tg, rid)
    if ev == "transcript_ready":
        await send_transcript(bot, app, tg, r)
        await drop(bot, tg, r["message_id"])
    elif ev == "failed":
        text = f"⚠️ <b>Не вдалося обробити запис</b>\n{texts.escape(app.words.title(r))}"
        await bot.send_message(tg, text, reply_markup=keys.card(r))
        await drop(bot, tg, r["message_id"])
    elif ev == "edit_failed":
        if r["status"] != "edit_failed":
            return None  # repeated meanwhile
        await bot.send_message(tg, texts.EDIT_FAILED.format(texts.escape(app.words.title(r))), reply_markup=keys.card(r))
        await drop(bot, tg, r["message_id"])
    elif ev in ("recording_started", "recording_ready"):
        if r["status"] in ("done", "failed", "cancelled", "edit_failed"):
            return None  # an old event after a pause of the bot: the result follows
        text, markup = app.words.progress(r), keys.progress(rid)
        if r["message_id"]:
            try:
                await bot.edit_message_text(text, chat_id=tg, message_id=r["message_id"], reply_markup=markup)
                return None
            except TelegramBadRequest as x:
                if "not modified" in str(x):
                    return None
        m = await bot.send_message(tg, text, reply_markup=markup, disable_notification=True)
        await app.api.call("POST", f"/recordings/{rid}/message", tg, json={"message_id": m.message_id})
    return None


async def handle(bot: Bot, app: App, e: dict) -> None:
    for tg in e["to"]:
        try:
            await deliver(bot, app, e, tg)
        except TelegramRetryAfter as x:
            await asyncio.sleep(x.retry_after)
            raise Later from x
        except (TelegramNetworkError, TelegramServerError) as x:
            raise Later from x
        except (TelegramForbiddenError, TelegramNotFound):
            log.info("event %s: the person blocked the bot", e["id"])
        except ApiError as x:
            if x.code == "offline":
                raise Later from x
            log.info("event %s dropped: %s", e["id"], x.code)  # e.g. deleted meanwhile
        except Exception as x:  # noqa: BLE001  (one broken event must not block the others)
            log.error("event %s (%s) dropped: %s", e["id"], e["event"], type(x).__name__, exc_info=x)


async def run(bot: Bot, app: App) -> None:
    pause = 1.0
    while True:
        try:
            for e in await app.api.events():
                await handle(bot, app, e)
                await app.api.ack([e["id"]])
            pause = 1.0
        except (ApiError, Later) as x:
            log.warning("events: %s, trying again in %.0f s", getattr(x, "code", "Telegram is not reachable"), pause)
            await asyncio.sleep(pause)
            pause = min(pause * 2, 60)
