"""Conversation: one menu message that is edited in place; text input only for an email or a title."""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from urllib.parse import quote

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import BufferedInputFile, CallbackQuery, ErrorEvent, FSInputFile, Message

from . import keys, texts
from .api import Api, ApiError
from .texts import Words

# a recording's short code as the bot shows it ("K7Q2MX"), or with "#" in any case ("#k7q2mx"):
# a plain word of six letters stays a word
CODE = re.compile(r"[A-Z0-9]{3}-?[A-Z0-9]{3}|#[A-Za-z0-9]{3}-?[A-Za-z0-9]{3}")

log = logging.getLogger("rt_bot")
MAX_FILE = 20 * 1024 * 1024
PASSWORD_S = 600


@dataclass
class Ask:
    """What the next text message of this person means (lost on a restart: they just press again)."""
    what: str            # email, title, share
    rid: str = ""
    screen: int = 0      # the message to edit afterwards


@dataclass
class App:
    api: Api
    words: Words
    server: str                                   # public address, shown in the instructions
    extension: Path                               # folder with rt-recorder-firefox-<version>.xpi (signed by Mozilla) or .zip
    asks: dict[int, Ask] = field(default_factory=dict)
    emails: dict[int, tuple[str, str]] = field(default_factory=dict)  # share to confirm: (recording, email)
    file_ids: dict[str, str] = field(default_factory=dict)

    def package(self, browser: str) -> tuple[Path, str] | None:
        # a signed .xpi installs for good; the .zip only until Firefox restarts
        found = sorted(self.extension.glob(f"rt-recorder-{browser}-*.xpi")) or sorted(self.extension.glob(f"rt-recorder-{browser}-*.zip"))
        return (found[-1], found[-1].stem.rsplit("-", 1)[-1]) if found else None


router = Router()
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")


async def show(q: CallbackQuery, text: str, markup=None, new: bool = False) -> None:
    """Put a screen into the message the button belongs to (or a new one: results stay in the chat)."""
    if new or q.message is None or getattr(q.message, "document", None):
        await q.bot.send_message(q.from_user.id, text, reply_markup=markup)
        return
    try:
        await q.bot.edit_message_text(text, chat_id=q.from_user.id, message_id=q.message.message_id, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" in str(e):
            return
        await q.bot.send_message(q.from_user.id, text, reply_markup=markup)  # too old to edit, or gone


async def drop(bot: Bot, chat: int, message: int | None) -> None:
    if message:
        try:
            await bot.delete_message(chat, message)
        except TelegramBadRequest:
            pass


@router.error()
async def on_error(e: ErrorEvent, app: App) -> bool:
    """Refusals of the server become a sentence; anything else is logged without its content."""
    x, upd = e.exception, e.update
    if isinstance(x, ApiError):
        text = texts.error(x.code)
    else:
        log.error("update %s: %s", upd.update_id, type(x).__name__, exc_info=x)
        text = texts.error("")
    if upd.callback_query:
        plain = text.replace("<code>", "").replace("</code>", "")
        try:
            await upd.callback_query.answer(plain[:200], show_alert=True)
        except TelegramBadRequest:  # answered already
            await upd.callback_query.bot.send_message(upd.callback_query.from_user.id, text)
    elif upd.message:
        await upd.message.answer(text)
    return True


# ------------------------------------------------------------------ start, account

async def start(bot: Bot, tg: int, app: App) -> None:
    me = await app.api.me(tg)
    if me["state"] == "active":
        app.asks.pop(tg, None)
        await bot.send_message(tg, app.words.home(me), reply_markup=keys.home(me))
    elif me["state"] == "new":
        app.asks[tg] = Ask("email")
        await bot.send_message(tg, texts.WELCOME.format(texts.EDITED_BY + " " if me.get("editing") else ""))
    elif me["state"] == "pending":
        app.asks[tg] = Ask("email")  # a typo can be corrected by sending the address again
        await bot.send_message(tg, texts.PENDING.format(escape(me["email"])) + "\n\nПомилка в адресі? Просто надішли правильну.")
    else:
        await bot.send_message(tg, texts.error(me["state"]))


async def credentials(bot: Bot, tg: int, app: App) -> None:
    c = await app.api.call("POST", "/password", tg)
    m = await bot.send_message(tg, texts.CREDENTIALS.format(escape(c["login"]), escape(c["password"])),
                               reply_markup=keys.credentials(c["login"], c["password"]), protect_content=True)
    # kept by the server, so a restart of the bot does not leave the password in the chat
    await app.api.call("POST", "/events", tg, json={"event": "delete_message", "after": PASSWORD_S, "data": {"message": m.message_id}})


@router.message(CommandStart())
async def cmd_start(m: Message, app: App):
    await start(m.bot, m.from_user.id, app)


@router.message(Command("help"))
async def cmd_help(m: Message, app: App):
    try:
        editing = (await app.api.me(m.from_user.id)).get("editing")
    except ApiError:  # the help must work without the server
        editing = False
    await m.answer(texts.HELP.format("\n\n<b>Правка:</b> " + texts.EDITED_BY if editing else ""))


@router.message(Command("id"))
async def cmd_id(m: Message):
    await m.answer(f"Твій Telegram ID: <code>{m.from_user.id}</code>")


@router.message(Command("records"))
async def cmd_records(m: Message, app: App):
    d = await app.api.recordings(m.from_user.id, "all", 0)
    await m.answer(app.words.listing("all", d), reply_markup=keys.listing("all", d))


@router.message(Command("account"))
async def cmd_account(m: Message, app: App):
    me = await active(app, m.from_user.id)
    await m.answer(app.words.account(me), reply_markup=keys.account(me))


@router.message(Command("extension"))
async def cmd_extension(m: Message, app: App):
    await active(app, m.from_user.id)
    await m.answer(extension_text(app), reply_markup=keys.browsers())


async def active(app: App, tg: int) -> dict:
    me = await app.api.me(tg)
    if me["state"] != "active":
        raise ApiError("disabled" if me["state"] == "disabled" else "no_account")
    return me


@router.callback_query(F.data == "home")
async def cb_home(q: CallbackQuery, app: App):
    me = await active(app, q.from_user.id)
    app.asks.pop(q.from_user.id, None)
    await show(q, app.words.home(me), keys.home(me))
    await q.answer()


@router.callback_query(F.data == "acc")
async def cb_account(q: CallbackQuery, app: App):
    me = await active(app, q.from_user.id)
    await show(q, app.words.account(me), keys.account(me))
    await q.answer()


@router.callback_query(F.data == "ag")
async def cb_agents(q: CallbackQuery, app: App):
    data = await app.api.call("GET", "/agents", q.from_user.id)
    await show(q, app.words.agents(data), keys.agents(data["agents"]))
    await q.answer()


@router.callback_query(F.data.startswith("agd:"))
async def cb_disconnect_ask(q: CallbackQuery, app: App):
    aid = q.data.split(":", 1)[1]
    what = "усіх агентів" if aid == "*" else "цього агента"
    await show(q, f"🔌 <b>Відключити {what}?</b>\n\nАгентові доведеться знову увійти логіном і паролем із бота.",
               keys.confirm("Відключити", f"agd!:{aid}", "ag"))
    await q.answer()


@router.callback_query(F.data.startswith("agd!:"))
async def cb_disconnect(q: CallbackQuery, app: App):
    aid = q.data.split(":", 1)[1]
    try:
        await app.api.call("DELETE", "/agents" if aid == "*" else f"/agents/{aid}", q.from_user.id)
    except ApiError as e:
        if e.code != "not_found":
            raise
    data = await app.api.call("GET", "/agents", q.from_user.id)
    await show(q, app.words.agents(data), keys.agents(data["agents"]))
    await q.answer("Відключено")


@router.callback_query(F.data.startswith("exp:"))
async def cb_expiry(q: CallbackQuery, app: App):
    await app.api.call("PATCH", "/me", q.from_user.id, json={"notify_expiry": q.data == "exp:1"})
    await cb_account(q, app)


@router.callback_query(F.data.in_({"pw", "pw!"}))
async def cb_password(q: CallbackQuery, app: App):
    if q.data == "pw":
        await show(q, "🔑 <b>Створити новий пароль?</b>\n\nСтарий перестане діяти, і розширення вийде з акаунта.",
                   keys.confirm("Створити", "pw!", "acc", "primary"))
    else:
        await credentials(q.bot, q.from_user.id, app)
        me = await active(app, q.from_user.id)
        await show(q, app.words.account(me), keys.account(me))
    await q.answer()


@router.callback_query(F.data.in_({"leave", "leave!"}))
async def cb_leave(q: CallbackQuery, app: App):
    if q.data == "leave":
        await show(q, texts.CONFIRM_LEAVE, keys.confirm("Видалити назавжди", "leave!", "acc"))
    else:
        await app.api.call("DELETE", "/me", q.from_user.id)
        await show(q, "Акаунт і записи видалено. Повернутися можна командою /start")
    await q.answer()


# ------------------------------------------------------------------ extension

def extension_text(app: App) -> str:
    p = app.package("firefox")  # Chrome's comes from the store, the same version
    if p is None:
        raise ApiError("")
    return texts.EXTENSION.format(escape(p[1]))


@router.callback_query(F.data.startswith("ext"))
async def cb_extension(q: CallbackQuery, app: App):
    me = await active(app, q.from_user.id)
    what = q.data.partition(":")[2]
    if what not in ("chrome", "firefox"):
        await show(q, extension_text(app), keys.browsers(), new=what == "new")
        return await q.answer()
    if what == "chrome":  # published: updates itself, but has no server address in it
        await q.bot.send_message(q.from_user.id, texts.CHROME + texts.SERVER_HINT.format(escape(app.server), escape(me["email"])),
                                 reply_markup=keys.chrome(texts.CHROME_STORE))
        return await q.answer()
    await q.answer("Надсилаю файл…")
    path, _ = app.package(what) or (None, None)
    if path is None:
        raise ApiError("")
    sent = await q.bot.send_document(q.from_user.id, app.file_ids.get(path.name) or FSInputFile(path))
    if sent.document:
        app.file_ids[path.name] = sent.document.file_id
    signed = path.suffix == ".xpi"  # built by Mozilla's signing, without our server address in it
    await q.bot.send_message(q.from_user.id, (texts.FIREFOX_SIGNED if signed else texts.FIREFOX)
                             + (texts.SERVER_HINT if signed else texts.LOGIN_HINT).format(escape(app.server), escape(me["email"])),
                             reply_markup=keys.kb([keys.b("🔑 Новий пароль", "pw"), keys.HOME]))


# ------------------------------------------------------------------ recordings

@router.callback_query(F.data.startswith("list:"))
async def cb_list(q: CallbackQuery, app: App):
    _, what, page = q.data.split(":")
    d = await app.api.recordings(q.from_user.id, what, int(page))
    if not d["items"] and int(page):  # the last one of this page was deleted
        d = await app.api.recordings(q.from_user.id, what, int(page) - 1)
    app.asks.pop(q.from_user.id, None)
    await show(q, app.words.listing(what, d), keys.listing(what, d))
    await q.answer()


@router.callback_query(F.data.startswith("rec:"))
async def cb_record(q: CallbackQuery, app: App):
    _, rid, what, page, *new = q.data.split(":")
    r = await app.api.recording(q.from_user.id, rid)
    app.asks.pop(q.from_user.id, None)
    await show(q, app.words.card(r), keys.card(r, f"{what}:{page}"), new=bool(new))
    await q.answer()


async def send_transcript(bot: Bot, app: App, tg: int, r: dict) -> None:
    text = await app.api.transcript(tg, r["id"])
    # the BOM makes Windows Notepad and phones read the Cyrillic text correctly
    doc = BufferedInputFile(text.encode("utf-8-sig"), filename=app.words.file_name(r))
    await bot.send_document(tg, doc, caption=app.words.ready(r), reply_markup=keys.ready(r["id"]))


@router.callback_query(F.data.startswith("txt:"))
async def cb_transcript(q: CallbackQuery, app: App):
    r = await app.api.recording(q.from_user.id, q.data.split(":")[1])
    await send_transcript(q.bot, app, q.from_user.id, r)
    await q.answer()


@router.callback_query(F.data.startswith("retry:"))
async def cb_retry(q: CallbackQuery, app: App):
    _, rid, what, page = q.data.split(":")
    await app.api.call("POST", f"/recordings/{rid}/retry", q.from_user.id)
    r = await app.api.recording(q.from_user.id, rid)
    await show(q, app.words.card(r), keys.card(r, f"{what}:{page}"))
    await q.answer("Поставив у чергу")


@router.callback_query(F.data.startswith("del"))
async def cb_delete(q: CallbackQuery, app: App):
    verb, rid, what, page = q.data.split(":")
    if verb == "del":
        r = await app.api.recording(q.from_user.id, rid)
        await show(q, texts.CONFIRM_DELETE.format(escape(app.words.title(r))),
                   keys.confirm("Видалити", f"del!:{rid}:{what}:{page}", f"rec:{rid}:{what}:{page}"))
        return await q.answer()
    await app.api.call("DELETE", f"/recordings/{rid}", q.from_user.id)
    d = await app.api.recordings(q.from_user.id, what, int(page))
    await show(q, app.words.listing(what, d), keys.listing(what, d))
    await q.answer("Видалено")


@router.callback_query(F.data.startswith("name:"))
async def cb_name(q: CallbackQuery, app: App):
    rid = q.data.split(":")[1]
    r = await app.api.recording(q.from_user.id, rid)
    app.asks[q.from_user.id] = Ask("title", rid, q.message.message_id if q.message else 0)
    await show(q, texts.ASK_TITLE.format(escape(app.words.title(r))), keys.kb([keys.b("Скасувати", f"rec:{rid}:all:0")]))
    await q.answer()


@router.callback_query(F.data.startswith("share:"))
async def cb_share(q: CallbackQuery, app: App):
    _, rid, *new = q.data.split(":")
    r = await app.api.recording(q.from_user.id, rid)
    text, markup = texts.ASK_SHARE.format(escape(app.words.title(r))), keys.kb([keys.b("Скасувати", f"rec:{rid}:all:0")])
    if new:
        screen = (await q.bot.send_message(q.from_user.id, text, reply_markup=markup)).message_id
    else:
        await show(q, text, markup)
        screen = q.message.message_id if q.message else 0
    app.asks[q.from_user.id] = Ask("share", rid, screen)
    await q.answer()


@router.callback_query(F.data.startswith("give:"))
async def cb_give(q: CallbackQuery, app: App):
    rid, (want, email) = q.data.split(":")[1], app.emails.pop(q.from_user.id, ("", ""))
    if want != rid:  # the bot was restarted in between
        app.asks[q.from_user.id] = Ask("share", rid, q.message.message_id if q.message else 0)
        await show(q, "Надішли, будь ласка, пошту ще раз.", keys.kb([keys.b("Скасувати", f"rec:{rid}:all:0")]))
        return await q.answer()
    res = await app.api.call("POST", f"/recordings/{rid}/share", q.from_user.id, json={"email": email})
    await show(q, texts.SHARED[res["ready"]].format(escape(res["email"])) + texts.SHARED_NOTE,
               keys.kb([keys.b("🔗 Поширити ще комусь", f"share:{rid}"), keys.b("📂 До запису", f"rec:{rid}:all:0")]))
    await q.answer()


# ------------------------------------------------------------------ the owner's panel

@router.callback_query(F.data == "adm")
async def cb_panel(q: CallbackQuery, app: App):
    p = await app.api.call("GET", "/admin", q.from_user.id)
    await show(q, app.words.panel(p), keys.panel(p))
    await q.answer()


@router.callback_query(F.data.startswith("ppl:"))
async def cb_people(q: CallbackQuery, app: App):
    p = await app.api.call("GET", "/admin", q.from_user.id)
    await show(q, "👥 <b>Доступ людей</b>\n\nНатисни на людину, щоб вимкнути або ввімкнути доступ.", keys.people(p, int(q.data[4:])))
    await q.answer()


@router.callback_query(F.data.startswith("sw:"))
async def cb_switch(q: CallbackQuery, app: App):
    _, tg, off, page = q.data.split(":")
    p = await app.api.call("GET", "/admin", q.from_user.id)
    name = next((u["name"] for u in p["users"] if str(u["tg"]) == tg), None)
    if name is None:
        raise ApiError("not_found")
    await app.api.call("POST", "/admin/users", q.from_user.id, json={"name": name, "disabled": off == "1"})
    p = await app.api.call("GET", "/admin", q.from_user.id)
    await show(q, "👥 <b>Доступ людей</b>\n\nНатисни на людину, щоб вимкнути або ввімкнути доступ.", keys.people(p, int(page)))
    await q.answer("Доступ вимкнено" if off == "1" else "Доступ увімкнено")


@router.callback_query(F.data.startswith(("ok:", "no:")))
async def cb_decide(q: CallbackQuery, app: App):
    verb, tg, *msg = q.data.split(":")
    try:
        res = await app.api.call("POST", f"/admin/signups/{tg}", q.from_user.id, json={"approve": verb == "ok"})
    except ApiError as e:
        if e.code != "not_found":
            raise
        await show(q, "Цей запит уже розглянуто.", keys.kb([keys.b("🛠 Панель власника", "adm")]))
        return await q.answer()
    if msg:
        await show(q, ("✅ Доступ надано: " if verb == "ok" else "❌ Відхилено: ") + f"<code>{escape(res['email'])}</code>")
        await q.answer()
    else:
        await cb_panel(q, app)


# ------------------------------------------------------------------ files and text

@router.message(F.audio | F.voice | F.video | F.video_note | F.document)
async def on_file(m: Message, app: App):
    await active(app, m.from_user.id)
    f = m.audio or m.voice or m.video or m.video_note or m.document
    if (f.file_size or 0) > MAX_FILE:
        await m.answer(texts.TOO_BIG)
        return
    name = getattr(f, "file_name", None) or f"{'Голосове' if m.voice else 'Відео' if m.video or m.video_note else 'Аудіо'} {app.words.at(m.date.timestamp()):%d.%m %H-%M}"
    note = await m.reply("📥 Отримую файл…")
    try:
        buf = io.BytesIO()
        await m.bot.download(f, buf)
        r = await app.api.upload(m.from_user.id, name, buf.getvalue())
    except TelegramBadRequest as e:
        if "too big" not in str(e):
            raise
        await note.edit_text(texts.TOO_BIG)
        return
    except ApiError as e:
        await note.edit_text(texts.error(e.code))
        return
    await app.api.call("POST", f"/recordings/{r['id']}/message", m.from_user.id, json={"message_id": note.message_id})
    await note.edit_text(app.words.progress(r), reply_markup=keys.progress(r["id"]))


@router.message(F.text)
async def on_text(m: Message, app: App):
    tg, text = m.from_user.id, m.text.strip()
    ask = app.asks.get(tg)
    if ask is None:
        if CODE.fullmatch(text):  # a recording's short code: open its card
            try:
                r = await app.api.call("GET", f"/recordings/by-code/{quote(text.lstrip('#'))}", tg)
            except ApiError as e:
                if e.code != "not_found":
                    raise
                await m.answer(texts.NO_CODE.format(escape(text[:12])))
                return
            await m.answer(app.words.card(r), reply_markup=keys.card(r))
            return
        await start(m.bot, tg, app)
        return
    if ask.what == "email":
        who = m.from_user.full_name + (f" @{m.from_user.username}" if m.from_user.username else "")
        res = await app.api.call("POST", "/signup", tg, json={"email": text[:200], "name": who[:200]})
        if res["state"] == "active":
            app.asks.pop(tg, None)
            await credentials(m.bot, tg, app)
            await start(m.bot, tg, app)
        else:
            await m.answer(texts.PENDING.format(escape(res["email"])))
        return
    if ask.what == "title":
        r = await app.api.call("PATCH", f"/recordings/{ask.rid}", tg, json={"title": text[:80]})
        app.asks.pop(tg, None)
        await replace(m, ask, app.words.card(r), keys.card(r))
        return
    if "@" not in text:
        raise ApiError("bad_email")
    r = await app.api.recording(tg, ask.rid)
    app.asks.pop(tg, None)
    app.emails[tg] = (ask.rid, text[:200])
    await replace(m, ask, texts.CONFIRM_SHARE.format(escape(app.words.title(r)), escape(text[:200])),
                  keys.confirm("Поширити", f"give:{ask.rid}", f"rec:{ask.rid}:all:0", "success"))


async def replace(m: Message, ask: Ask, text: str, markup) -> None:
    """The answer goes into the screen that asked; the person's message is removed to keep the chat tidy."""
    await drop(m.bot, m.chat.id, m.message_id)
    try:
        await m.bot.edit_message_text(text, chat_id=m.chat.id, message_id=ask.screen, reply_markup=markup)
    except TelegramBadRequest:
        await m.answer(text, reply_markup=markup)


@router.message()
async def on_other(m: Message):
    await m.answer("Надішли аудіо чи відео для розшифрування або натисни /start")
