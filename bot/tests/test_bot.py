"""The whole conversation: the real rt-server (in this process), the real bot, a fake Telegram."""
import asyncio
import json
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import GetFile
from aiogram.types import Chat, Document, File, Message, Update, User

from rt_bot import events, handlers, texts
from rt_bot.api import Api
from rt_bot.main import dispatcher
from rt_bot.texts import Words

KEY = "b" * 40
OWNER, ANNA, BOB = 1001, 2002, 3003


class FakeTelegram(BaseSession):
    """Keeps what each chat shows: {chat: {message_id: {"text", "buttons", "doc"}}}."""

    def __init__(self):
        super().__init__()
        self.n, self.chats, self.alerts, self.files, self.fail = 100, {}, [], {}, None

    async def close(self): ...

    async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
        yield self.files[url.rsplit("/", 1)[-1]]

    async def make_request(self, bot, method, timeout=None):
        if self.fail:
            raise self.fail(method=method, message="x")
        name, d = type(method).__name__, method
        if isinstance(method, GetFile):
            return File(file_id=d.file_id, file_unique_id="u", file_path=d.file_id)
        if name == "AnswerCallbackQuery":
            if d.text:
                self.alerts.append(d.text)
            return True
        chat = self.chats.setdefault(d.chat_id, {})
        if name == "DeleteMessage":
            return chat.pop(d.message_id, None) is not None
        buttons = {b.text: (b.callback_data or b.url or b.copy_text.text) for r in (d.reply_markup.inline_keyboard if d.reply_markup else []) for b in r}
        for v in buttons.values():
            assert len(v.encode()) <= 64 or v.startswith("https://")  # the limit is for callback data
        if name == "EditMessageText":
            mid = d.message_id
            assert mid in chat, "edits a message that is gone"
        else:
            self.n += 1
            mid = self.n
        m = {"text": getattr(d, "text", None) or getattr(d, "caption", None) or "", "buttons": buttons, "doc": None}
        doc = None
        if name == "SendDocument":
            f = d.document
            m["doc"] = (getattr(f, "filename", None), getattr(f, "data", b"") if not isinstance(f, str) else f)
            doc = Document(file_id="doc", file_unique_id="d")
        assert len(m["text"]) <= 4096
        chat[mid] = m
        return Message(message_id=mid, date=datetime.now(timezone.utc), chat=Chat(id=d.chat_id, type="private"), text=m["text"], document=doc).as_(bot)


class World:
    def __init__(self, tmp_path, monkeypatch):
        from rt_server import api
        from rt_server.config import settings
        from rt_server.housekeeping import Housekeeper
        from rt_server.jobs import JobStore, Worker
        from rt_server.recordings import RecordingStore
        from rt_server.users import UserStore
        for k, v in {"data_dir": tmp_path / "data", "bot_key": KEY, "bot_admins": (OWNER,), "quota_hours": 20.0}.items():
            monkeypatch.setattr(settings, k, v)
        self.jobs = JobStore(settings.db_path)
        self.recs = RecordingStore(settings.db_path, settings.recordings_dir)
        worker, self.users = Worker(self.jobs), UserStore(settings.users_db_path)
        self.hk = Housekeeper(self.jobs, worker, self.recs, self.users)
        for k, v in {"store": self.jobs, "recs": self.recs, "users": self.users, "worker": worker, "housekeeper": self.hk}.items():
            monkeypatch.setattr(api, k, v)
        server = httpx.ASGITransport(api.create_app(mount_mcp=False))
        ext = tmp_path / "ext"
        ext.mkdir()
        (ext / "rt-recorder-firefox-0.3.6.zip").write_bytes(b"zip")
        (ext / "rt-recorder-firefox-0.3.6.xpi").write_bytes(b"xpi")
        self.tg = FakeTelegram()
        self.bot = Bot("1:x", session=self.tg, default=DefaultBotProperties(parse_mode="HTML"))
        self.app = handlers.App(Api("http://127.0.0.1", KEY, server), Words("Europe/Kyiv"), "https://rt.example.com", ext)
        handlers.router._parent_router = None
        self.dp, self.u = dispatcher(self.app), 0

    def user(self, who):
        return User(id=who, is_bot=False, first_name=f"U{who}", username=f"u{who}")

    async def feed(self, **kw):
        self.u += 1
        await self.dp.feed_update(self.bot, Update(update_id=self.u, **kw))

    async def say(self, who, text=None, **kw):
        self.tg.n += 1
        self.tg.chats.setdefault(who, {})[self.tg.n] = {"text": text, "buttons": {}, "doc": None, "own": True}
        ent = [{"type": "bot_command", "offset": 0, "length": len(text)}] if text and text.startswith("/") else None
        await self.feed(message=Message(message_id=self.tg.n, date=datetime.now(timezone.utc), chat=Chat(id=who, type="private"),
                                        from_user=self.user(who), text=text, entities=ent, **kw))

    async def press(self, who, label, mid=None):
        """Press the newest button with this label."""
        chat = self.tg.chats[who]
        for m in sorted(chat, reverse=True):
            hit = next((v for k, v in chat[m]["buttons"].items() if label in k), None)
            if hit and (mid is None or m == mid):
                msg = Message(message_id=m, date=datetime.now(timezone.utc), chat=Chat(id=who, type="private"), text="x",
                              document=Document(file_id="d", file_unique_id="d") if chat[m]["doc"] else None)
                from aiogram.types import CallbackQuery
                return await self.feed(callback_query=CallbackQuery(id="1", from_user=self.user(who), chat_instance="1", data=hit, message=msg))
        raise AssertionError(f"no button {label!r} in {[list(m['buttons']) for m in chat.values()]}")

    async def deliver(self):
        for e in await self.app.api.call("GET", "/events", params={"wait": 0}):
            await events.handle(self.bot, self.app, e)
            await self.app.api.ack([e["id"]])

    def last(self, who):
        chat = self.tg.chats[who]
        return chat[max(chat)]

    def finish(self, status="done"):
        for r in self.recs.with_status("queued"):
            j = self.jobs.get(r["job_id"])
            if j["status"] == "queued":
                out = Path(j["out_dir"])
                (out / "transcript.txt").write_text("[00:00:00] Спікер 1: Привіт\n", encoding="utf-8")
                (out / "transcript.json").write_text(json.dumps({"speakers": 2, "utterances": [{"lang": "uk"}]}))
                self.jobs.update(j["id"], status=status, finished=time.time())
        self.hk.tick()

    async def join(self, who, email):
        await self.say(who, "/start")
        await self.say(who, email)
        if who != OWNER:
            await self.deliver()
            await self.press(OWNER, "Схвалити")
            await self.deliver()


@pytest.fixture
def w(tmp_path, monkeypatch):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg needed")
    return World(tmp_path, monkeypatch)


@pytest.fixture
def mp3(tmp_path):
    p = tmp_path / "a.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=125", "-b:a", "32k", str(p)], check=True)
    return p.read_bytes()


async def send_file(w, who, data, name="Планування <спринту>.mp3", size=None):
    w.tg.files["F1"] = data
    await w.say(who, document=Document(file_id="F1", file_unique_id="f", file_name=name, file_size=size or len(data)))


def test_conversation(w, mp3):
    async def go():
        tg = w.tg
        await w.join(OWNER, "owner@example.com")
        assert "Панель власника" in str(w.last(OWNER)["buttons"])
        # sign-up of Anna
        await w.say(ANNA, "/start")
        assert "пошту" in w.last(ANNA)["text"]
        await w.say(ANNA, "no mail")
        assert "не схоже" in w.last(ANNA)["text"]
        await w.say(ANNA, "Anna@Example.com")
        assert "anna@example.com" in w.last(ANNA)["text"]
        await w.say(ANNA, "/records")
        assert "/start" in w.last(ANNA)["text"]
        await w.deliver()
        assert "anna@example.com" in w.last(OWNER)["text"] and "@u2002" in w.last(OWNER)["text"]
        await w.press(OWNER, "Схвалити")
        assert "Доступ надано" in w.last(OWNER)["text"]
        await w.deliver()
        cred = next(m for m in tg.chats[ANNA].values() if "Пароль:" in m["text"])
        pw = cred["buttons"]["📋 Пароль"]
        assert w.users.login("anna@example.com", pw, "1.1.1.1") and "Записів" in w.last(ANNA)["text"]
        # the password message goes away by itself
        with w.recs._conn() as c:
            c.execute("update events set due=0")
        await w.deliver()
        assert not any("Пароль:" in (m["text"] or "") for m in tg.chats[ANNA].values())

        # a file
        await send_file(w, ANNA, mp3)
        note = w.last(ANNA)
        assert "обробляю" in note["text"] and "Планування &lt;спринту&gt;" in note["text"] and "2 хв" in note["text"]
        await w.press(ANNA, "Відкрити запис")
        assert "у черзі" in w.last(ANNA)["text"] and "Отримати TXT" not in str(w.last(ANNA)["buttons"])
        await w.say(ANNA, "/records")
        assert "1–1 з 1" in w.last(ANNA)["text"]
        w.finish()
        await w.deliver()
        res = w.last(ANNA)
        assert res["doc"][0].endswith("Планування спринту.txt") and res["doc"][1].decode("utf-8-sig").startswith("[00:00:00]")
        assert "готово" in res["text"] and note not in tg.chats[ANNA].values()  # the progress message is gone
        docs = [m for m in tg.chats[ANNA].values() if m["doc"]]
        assert len(docs) == 1

        # the short code: in the message and on the card; sent to the bot, it opens the card
        [rec] = w.recs.list("anna@example.com")
        assert f"<code>{rec['code']}</code>" in res["text"]
        await w.say(ANNA, "#" + rec["code"].lower())
        assert "Код: <code>" + rec["code"] in w.last(ANNA)["text"] and "Отримати TXT" in str(w.last(ANNA)["buttons"])
        await w.say(ANNA, "ZZZ-ZZZ")
        assert "Запису з кодом" in w.last(ANNA)["text"]
        await w.say(ANNA, "thanks")  # a word, not a code: the menu
        assert "Записів" in w.last(ANNA)["text"]

        # rename on the card
        await w.press(ANNA, "Відкрити запис")
        await w.press(ANNA, "Назва")
        await w.say(ANNA, "  Мій   запис ")
        assert "Мій запис" in w.last(ANNA)["text"] and "2 спікери" in w.last(ANNA)["text"]
        assert "Мій   запис" not in str([m["text"] for m in tg.chats[ANNA].values()])

        # share with Bob who has no account yet
        await w.press(ANNA, "🔗 Поширити")
        await w.say(ANNA, "bob@example.com")
        assert "Забрати її назад буде неможливо" in w.last(ANNA)["text"]
        await w.press(ANNA, "Поширити")
        assert "bob@example.com" in w.last(ANNA)["text"]
        await w.join(BOB, "bob@example.com")
        assert any("Поширені зі мною · 1" in b for b in w.last(BOB)["buttons"])
        await w.press(BOB, "Поширені зі мною")
        await w.press(BOB, "1")
        assert "Від: anna@example.com" in w.last(BOB)["text"] and "Мій запис" in w.last(BOB)["text"]
        await w.press(BOB, "Отримати TXT")
        assert w.last(BOB)["doc"]
        # Anna deletes hers, Bob's stays
        await w.press(ANNA, "До запису")
        await w.press(ANNA, "Видалити")
        await w.press(ANNA, "Видалити")
        assert "Поки порожньо" in w.last(ANNA)["text"]
        assert w.recs.page("bob@example.com", "all", 0, 5)[1] == 1

        # extension and account
        await w.say(ANNA, "/extension")
        await w.press(ANNA, "Chrome")
        assert "Chrome Web Store" in w.last(ANNA)["text"] and "https://rt.example.com" in w.last(ANNA)["text"]
        assert "chromewebstore.google.com/detail/ihmnclfennamdpbgpmagieikclpfgikc" in str(w.last(ANNA)["buttons"])
        assert not w.last(ANNA)["doc"]  # a link, no file
        await w.say(ANNA, "/extension")
        await w.press(ANNA, "Firefox")
        assert "Файл → Відкрити файл" in w.last(ANNA)["text"] and "https://rt.example.com" in w.last(ANNA)["text"]
        assert w.app.package("firefox")[0].suffix == ".xpi"
        await w.say(ANNA, "/account")
        await w.press(ANNA, "Нагадувати")
        assert "ні" in str(w.last(ANNA)["buttons"])
        await w.press(ANNA, "Підключені агенти")
        assert "Жодного агента не підключено" in w.last(ANNA)["text"]
        with w.users._tx() as c:  # an agent logged in (oauth.py does this)
            w.users._new_session(c, "anna@example.com", "fam0000000000001", "mcp", "client-1")
        await w.press(ANNA, "Оновити")
        assert "MCP client" in w.last(ANNA)["text"]
        await w.press(ANNA, "Відключити 1")  # asks first: a stray tap must not log the agent out
        assert "Відключити цього агента?" in w.last(ANNA)["text"] and len(w.users.agents("anna@example.com")) == 1
        await w.press(ANNA, "Відключити")
        assert w.users.agents("anna@example.com") == [] and "Жодного агента" in w.last(ANNA)["text"]
        await w.press(ANNA, "Акаунт")
        await w.press(ANNA, "Видалити акаунт")
        await w.press(ANNA, "Видалити назавжди")
        assert w.users.by_telegram(ANNA) is None
    asyncio.run(go())


def test_recording_of_the_extension_and_failure(w):
    async def go():
        await w.join(OWNER, "owner@example.com")
        rec = w.recs.create("owner@example.com", "meet", None, {}, {})
        w.recs.emit("recording_started", "owner@example.com", recording_id=rec["id"])
        await w.deliver()
        started = max(w.tg.chats[OWNER])
        assert "Запис почався" in w.last(OWNER)["text"]
        job = w.jobs.create(Path("/x/a.webm"), "a.webm", {}, user="owner@example.com")
        w.recs.transition(rec["id"], "receiving", "queued", job_id=job["id"], duration=3700, warnings=["no_remote_audio"])
        w.recs.emit("recording_ready", "owner@example.com", recording_id=rec["id"])
        await w.deliver()
        assert max(w.tg.chats[OWNER]) == started  # the same message changed
        assert "обробляю" in w.last(OWNER)["text"] and "1 год 01 хв" in w.last(OWNER)["text"] and "лише твій мікрофон" in w.last(OWNER)["text"]
        w.finish("failed")
        await w.deliver()
        assert "Не вдалося" in w.last(OWNER)["text"]
        await w.press(OWNER, "Спробувати ще раз")
        assert "у черзі" in w.last(OWNER)["text"]
        w.finish()
        await w.deliver()
        assert w.last(OWNER)["doc"][0].startswith("20") and "Google Meet" in w.last(OWNER)["text"]
    asyncio.run(go())


def test_editing(w, mp3, monkeypatch):
    """With a model that edits the text: what people and the owner see meanwhile and after a failure."""
    from rt_server.config import settings
    from rt_server.editor.model import Answer, Trouble
    from rt_server.editor.service import Editor

    class Model:
        name, fail = "m", True

        def edit(self, part, dropped):
            if self.fail:
                raise Trouble("billing")
            return Answer("ok", [], {}, 0.02)

    async def go():
        await w.join(OWNER, "owner@example.com")
        assert "Anthropic" not in next(m for m in w.tg.chats[OWNER].values() if "Вітаю" in m["text"])["text"]
        model = Model()
        w.hk.editor = ed = Editor(w.jobs, w.recs, [model], lambda: None)
        w.recs.editing = True
        monkeypatch.setattr(settings, "editor_monthly_usd", 5.0)
        await w.say(ANNA, "/start")
        assert "Modal" in w.last(ANNA)["text"] and "Anthropic" in w.last(ANNA)["text"]
        await w.say(ANNA, "anna@example.com")
        await w.deliver()
        await w.press(OWNER, "Схвалити")
        await w.deliver()
        await w.say(ANNA, "/help")
        assert "Anthropic" in w.last(ANNA)["text"]
        await w.say(ANNA, "/account")
        assert "Anthropic" in w.last(ANNA)["text"]

        await send_file(w, ANNA, mp3)
        note = w.last(ANNA)
        w.finish()
        job = w.jobs.list(1)[0]
        out = Path(job["out_dir"])
        (out / "transcript.json").write_text(json.dumps({"speakers": 1, "utterances": [{"speaker": "С", "lang": "uk", "text": "Привіт"}]}))
        (out / "edit_rules.md").write_text("R")
        await w.deliver()
        assert w.last(ANNA) is note  # recognised, but nothing is sent yet
        await w.press(ANNA, "Відкрити запис")
        assert "правлю текст" in w.last(ANNA)["text"] and "TXT" not in str(w.last(ANNA)["buttons"])
        assert ed.step()
        w.hk.tick()
        await w.deliver()
        assert "правка тексту не вдалася" in w.last(ANNA)["text"] and "Поширити" not in str(w.last(ANNA)["buttons"])
        assert note not in w.tg.chats[ANNA].values()
        assert "кошти" in w.last(OWNER)["text"] and "anna" not in w.last(OWNER)["text"]
        model.fail = False
        await w.press(ANNA, "Повторити правку")
        assert "правлю текст" in w.last(ANNA)["text"]
        await w.say(OWNER, "/start")
        await w.press(OWNER, "Панель власника")
        assert "Правка тексту: у черзі 1 · $0.00 цього місяця з $5" in w.last(OWNER)["text"]
        assert ed.step()
        w.hk.tick()
        await w.deliver()
        assert w.last(ANNA)["doc"] and "готово" in w.last(ANNA)["text"]
    asyncio.run(go())
    for reason in ("auth", "refused", "internal"):
        assert "{" not in texts.editor_problem(reason)


def test_files_that_do_not_work(w, mp3):
    async def go():
        await w.join(OWNER, "owner@example.com")
        await send_file(w, OWNER, b"", size=30 * 1024 * 1024)
        assert "завеликий" in w.last(OWNER)["text"]
        await send_file(w, OWNER, b"hello", "notes.pdf")
        assert "Не вдалося прочитати" in w.last(OWNER)["text"]
        await w.say(BOB, document=Document(file_id="F1", file_unique_id="f", file_size=5))
        assert "/start" in w.last(BOB)["text"]
    asyncio.run(go())


def test_events_are_not_lost(w, mp3):
    async def go():
        await w.join(OWNER, "owner@example.com")
        await send_file(w, OWNER, mp3)
        w.finish()
        (e,) = await w.app.api.call("GET", "/events", params={"wait": 0})
        w.tg.fail = TelegramNetworkError
        with pytest.raises(events.Later):
            await events.handle(w.bot, w.app, e)
        w.tg.fail = TelegramForbiddenError  # blocked the bot: confirmed, not repeated for ever
        await events.handle(w.bot, w.app, e)
        w.tg.fail = None
        assert len(await w.app.api.call("GET", "/events", params={"wait": 0})) == 1
        await w.deliver()
        assert w.last(OWNER)["doc"] and await w.app.api.call("GET", "/events", params={"wait": 0}) == []
    asyncio.run(go())


def test_owner_panel(w):
    async def go():
        await w.join(OWNER, "owner@example.com")
        await w.join(ANNA, "anna@example.com")
        await w.say(BOB, "/start")
        await w.say(BOB, "bob@example.com")
        await w.say(OWNER, "/start")
        await w.press(OWNER, "Панель власника")
        assert "Чекають на доступ: 1" in w.last(OWNER)["text"]
        await w.press(OWNER, "❌")
        assert "Чекають" not in w.last(OWNER)["text"]
        await w.press(OWNER, "Доступ людей")
        await w.press(OWNER, "anna@")
        await w.say(ANNA, "/records")
        assert "вимкнено" in w.last(ANNA)["text"]
        with pytest.raises(AssertionError):
            await w.press(ANNA, "Панель")
    asyncio.run(go())


def test_words():
    t = Words("Europe/Kyiv")
    assert [texts.plural(n, "запис", "записи", "записів") for n in (1, 3, 5, 11, 21, 112)] == ["1 запис", "3 записи", "5 записів", "11 записів", "21 запис", "112 записів"]
    r = {"title": 'a/b: "c"?', "platform": "meet", "created": 1765550000.0}
    assert t.file_name(r).endswith(" a b c.txt") and "/" not in t.file_name(r)
