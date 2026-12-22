"""Everything the bot says (Ukrainian, HTML), and how a recording is described."""

from __future__ import annotations

import re
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

MONTHS = "січня лютого березня квітня травня червня липня серпня вересня жовтня листопада грудня".split()
PLATFORM = {"meet": "Google Meet", "zoom": "Zoom", "other": "Зустріч"}
ICON = {"receiving": "🔴", "assembling": "🧩", "uploading": "🧩", "queued": "🕓", "transcribing": "⏳", "editing": "✍️", "done": "✅",
        "failed": "⚠️", "cancelled": "⚠️", "edit_failed": "⚠️"}
ACTIVE = ("receiving", "assembling", "uploading", "queued", "transcribing", "editing")
STAGE = {"upload": "готую звук", "waiting_gpu": "чекаю на відеокарту", "extract": "готую звук", "preprocess": "готую звук",
         "diarize": "визначаю, хто говорить", "asr": "розпізнаю мовлення", "outputs": "зберігаю текст", "download": "зберігаю текст"}
LANG = {"uk": "українська", "ru": "російська", "en": "англійська"}

ERRORS = {
    "offline": "🔌 Сервер зараз не відповідає. Спробуй за хвилину.",
    "no_account": "Спершу потрібен акаунт: натисни /start",
    "disabled": "🚫 Твій доступ вимкнено. Звернися до власника бота.",
    "not_found": "Цього запису вже немає.",
    "bad_email": "Це не схоже на адресу пошти. Приклад: <code>name@example.com</code>",
    "email_taken": "Ця пошта вже зайнята. Введи іншу або звернися до власника бота.",
    "rejected": "Запит відхилено. Спробувати ще раз можна за добу.",
    "has_account": "Акаунт уже є: натисни /start",
    "own_email": "Це твоя власна пошта. Введи адресу іншої людини.",
    "not_ready": "Транскрипт ще не готовий.",
    "cannot_retry": "Цей запис не можна обробити повторно.",
    "too_many": "Забагато запитів. Спробуй пізніше.",
    "quota": "⏱ Місячний ліміт годин вичерпано. Він оновиться першого числа.",
    "queue_full": "🕓 У черзі вже 3 твої файли. Надішли цей, коли один із них буде готовий.",
    "too_big": "Файл завеликий: Telegram віддає ботам до 20 МБ.",
    "bad_file": "Не вдалося прочитати файл. Підійде звичайне аудіо чи відео: mp3, m4a, wav, ogg, mp4, mov, webm, mkv.",
    "no_audio": "У цьому файлі немає звуку.",
    "too_long": "Запис довший за 4 години. Розділи його на частини.",
    "no_space": "На сервері закінчилося місце. Власник бота має це виправити.",
    "yourself": "Себе вимкнути не можна.",
}
WARNINGS = {"no_remote_audio": "Не чути інших учасників: записано лише твій мікрофон",
            "silent_recording": "Запис майже без звуку", "missing_packets": "Частина запису загубилася дорогою",
            "cut_at_limit": "Запис обрізано на межі 2 годин",
            "not_finished_by_client": "Розширення не завершило запис, його закрив сервер"}


def error(code: str) -> str:
    return ERRORS.get(code, "Щось пішло не так. Спробуй ще раз.")


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} {one}"
    return f"{n} {few}" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else f"{n} {many}"


def length(seconds: float | None) -> str:
    if seconds is None:
        return ""
    m = int(seconds // 60)
    if m < 1:
        return f"{int(seconds)} с"
    return f"{m} хв" if m < 60 else f"{m // 60} год {m % 60:02d} хв"


def code(r: dict) -> str:
    """ · <code>K7Q2MX</code>: the recording's short code, tap to copy."""
    return f" · <code>{r['code']}</code>" if r.get("code") else ""


NO_CODE = "🔖 Запису з кодом <code>{}</code> у тебе немає."


class Words:
    """Texts that need the time zone."""

    def __init__(self, tz: str):
        self.tz = ZoneInfo(tz)

    def at(self, t: float) -> datetime:
        return datetime.fromtimestamp(t, self.tz)

    def day(self, t: float) -> str:
        d = self.at(t)
        return f"{d.day} {MONTHS[d.month - 1]}"

    def when(self, t: float) -> str:
        return f"{self.day(t)}, {self.at(t):%H:%M}"

    def title(self, rec: dict) -> str:
        return rec["title"] or f"{PLATFORM.get(rec['platform'], 'Зустріч')} {self.at(rec['created']):%d.%m %H:%M}"

    def file_name(self, rec: dict) -> str:
        safe = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", self.title(rec)).strip(" .")
        return f"{self.at(rec['created']):%Y-%m-%d} {' '.join(safe.split())}"[:100] + ".txt"

    def state(self, rec: dict) -> str:
        s = rec["status"]
        if s == "queued":
            n = rec.get("queue_position")
            return f"у черзі, попереду: {n}" if n else "у черзі, наступний"
        if s == "transcribing":
            return STAGE.get(rec.get("stage"), "обробляю")
        return {"receiving": "запис триває", "assembling": "збираю запис", "uploading": "приймаю файл", "done": "готово",
                "editing": "правлю текст", "edit_failed": "розпізнано, але правка тексту не вдалася",
                "failed": "не вдалося обробити", "cancelled": "обробку зупинено"}.get(s, s)

    def source(self, rec: dict) -> str:
        return {"upload": "Файл", "shared": PLATFORM.get(rec["platform"], "Запис")}.get(rec["origin"]) or PLATFORM.get(rec["platform"], "")

    def listing(self, what: str, data: dict) -> str:
        head = {"all": "📂 <b>Мої записи</b>", "active": "⏳ <b>У процесі</b>", "shared": "👥 <b>Поширені зі мною</b>"}[what]
        items, total, first = data["items"], data["total"], data["page"] * data["page_size"]
        if not items:
            return head + "\n\n" + {"all": "Поки порожньо. Запиши зустріч розширенням або надішли сюди аудіо чи відео.",
                                    "active": "Зараз нічого не записується й не обробляється.",
                                    "shared": "Поки ніхто нічого не поширив."}[what]
        rows = []
        for i, r in enumerate(items, 1):
            if r["status"] == "done":
                extra = " · ".join(x for x in (self.when(r["created"]), length(r["duration"])) if x)
            else:
                extra = " · ".join(x for x in (self.state(r), length(r["duration"])) if x)
            if r["shared_by"]:
                extra += f"\n      від {escape(r['shared_by'])}"
            rows.append(f"<b>{i}.</b> {ICON.get(r['status'], '•')} <b>{escape(self.title(r))}</b>{code(r)}\n      {extra}")
        return f"{head} · {first + 1}–{first + len(items)} з {total}\n\n" + "\n\n".join(rows)

    def card(self, r: dict) -> str:
        line = " · ".join(x for x in (self.when(r["created"]), length(r["duration"])) if x)
        info = [f"🎙 {self.source(r)}"]
        if r.get("speakers"):
            info.append("👥 " + plural(r["speakers"], "спікер", "спікери", "спікерів"))
        if r.get("languages"):
            info.append("🌐 " + ", ".join(LANG.get(x, x) for x in r["languages"]))
        out = [f"{ICON.get(r['status'], '•')} <b>{escape(self.title(r))}</b>", "", f"📅 {line}", " · ".join(info)]
        if r.get("code"):
            out.append(f"🔖 Код: <code>{r['code']}</code> (за ним запис знайде агент або цей бот)")
        if r["shared_by"]:
            out.append(f"👤 Від: {escape(r['shared_by'])}")
        if r["status"] != "done":
            out += ["", f"<b>Стан:</b> {self.state(r)}"]
        out += self.warnings(r)
        if r["expires_at"]:
            out += ["", f"🗑 Видалиться {self.day(r['expires_at'])}"]
        return "\n".join(out)

    def warnings(self, r: dict) -> list[str]:
        w = [WARNINGS[k] for k in (x.split(":")[0] for x in r["warnings"]) if k in WARNINGS]
        return ["", *(f"❗ {x}" for x in w)] if w else []

    def ready(self, r: dict) -> str:
        line = " · ".join(x for x in (length(r["duration"]), r.get("speakers") and plural(r["speakers"], "спікер", "спікери", "спікерів")) if x)
        head = f"👥 <b>{escape(r['shared_by'])} ділиться записом</b>" if r["shared_by"] else "✅ <b>Транскрипцію готово</b>"
        return "\n".join([head, escape(self.title(r)) + code(r), line, *self.warnings(r)])[:1024]

    def progress(self, r: dict) -> str:
        head = {"receiving": "🔴 <b>Запис почався</b>"}.get(r["status"], "⏳ <b>Запис отримано, обробляю</b>")
        tail = "Текст надішлю після завершення й обробки." if r["status"] == "receiving" else "Надішлю текст, щойно буде готово."
        return "\n".join([head, escape(self.title(r)) + code(r) + (f" · {length(r['duration'])}" if r["status"] != "receiving" and r["duration"] else ""),
                          *self.warnings(r), "", tail])

    def home(self, me: dict) -> str:
        c, q = me["counts"], me["quota"]
        out = ["🎙 <b>Транскрипції зустрічей</b>", "", f"Записів: <b>{c['all']}</b> · у процесі: <b>{c['active']}</b>"]
        if c["shared"]:
            out.append(f"Поширено зі мною: <b>{c['shared']}</b>")
        if q["limit_hours"]:
            out.append(f"Цього місяця: {q['used_hours']:.1f} з {q['limit_hours']:g} год")
        return "\n".join(out + ["", "Щоб розшифрувати готовий запис, просто надішли сюди аудіо чи відео."])

    def account(self, me: dict) -> str:
        q = me["quota"]
        limit = f"{q['used_hours']:.1f} з {q['limit_hours']:g} год цього місяця" if q["limit_hours"] else f"{q['used_hours']:.1f} год, без ліміту"
        return (f"👤 <b>Акаунт</b>\n\nЛогін: <code>{escape(me['email'])}</code>\nВикористано: {limit}\n"
                f"Записи зберігаються {me['retention_days']:g} днів.\n" + (EDITED_BY + "\n" if me.get("editing") else "") + "\n"
                "Пароль потрібен для розширення і для входу агента (MCP). Показати старий неможливо, але можна створити новий: "
                "старий одразу перестане діяти, і розширення попросить увійти знову.")

    def agents(self, data: dict) -> str:
        out = ["🤖 <b>Підключені агенти</b>", "",
               ("Агент (Claude Code, claude.ai та інші) працює з твоїми записами від твого імені. "
                "Пароль ти вводиш лише на сторінці входу сервера, агент його не бачить.")]
        if data.get("mcp_url"):
            out += ["", f"Адреса MCP: <code>{escape(data['mcp_url'])}</code>",
                    f"Claude Code: <code>claude mcp add --transport http rt-transcriptor {escape(data['mcp_url'])}</code>"]
        else:
            out += ["", "На цьому сервері вхід агентів ще не ввімкнено."]
        items = data["agents"]
        out += [""] + ([f"{i}. <b>{escape(a['client'])}</b> · підключено {self.day(a['connected'])}"
                        + (f" · востаннє {self.when(a['used'])}" if a.get("used") else "") for i, a in enumerate(items[:10], 1)]
                       or ["Жодного агента не підключено."])
        return "\n".join(out)

    def editor(self, e: dict | None) -> list[str]:
        if not e:
            return []
        return [f"Правка тексту: у черзі {e['waiting']} · ${e['usd']:.2f} цього місяця" + (f" з ${e['limit_usd']:g}" if e["limit_usd"] else "")]

    def panel(self, p: dict) -> str:
        out = ["🛠 <b>Панель власника</b>", "", f"Черга: {p['queued']} · обробляється: {p['running']}",
               f"Диск: вільно {p['disk_free_gb']} з {p['disk_total_gb']} ГБ", *self.editor(p.get("editor")), "", "<b>Люди</b> (записи · години цього місяця)"]
        for u in p["users"][:40]:
            who = f" ({escape(u['tg_name'])})" if u["tg_name"] else ""
            out.append(f"{'🚫' if u['disabled'] else '•'} {escape(u['name'])}{who}: {u['recordings']} · {u['hours']:g}")
        if p["signups"]:
            out += ["", f"<b>Чекають на доступ: {len(p['signups'])}</b>"]
        return "\n".join(out)[:4000]


EDITED_BY = "Помилки розпізнавання в тексті виправляє модель Claude (Anthropic, США): вона отримує лише текст, без звуку."
EDIT_FAILED = "⚠️ <b>Розпізнано, але правка тексту не вдалася</b>\n{}\n\nЗапис збережено. Спробуй повторити правку трохи згодом."
# what stops the editor, for the owner
EDITOR = {"auth": "ключ Anthropic не приймають. Перевір <code>ANTHROPIC_API_KEY</code>",
          "billing": "на рахунку Anthropic закінчилися кошти",
          "budget": "вичерпано місячний ліміт <code>RT_EDITOR_MONTHLY_USD</code>",
          "unavailable": "API Anthropic не відповідає або обмежує запити",
          "refused": "модель відмовилася правити один із записів",
          "bad_answer": "модель дала непридатну відповідь на один із записів"}
EDITOR_STOPPED = ("🛠 <b>Правка тексту не працює</b>\n\nПричина: {}.\n\nЗаписи лишаються без тексту. Коли усунеш причину, "
                  "кожен із них треба повторити кнопкою «Повторити правку».")
EDITOR_ONE = "🛠 <b>Один запис лишився без тексту</b>\n\nПричина: {}. Людина може повторити правку кнопкою в записі."


def editor_problem(reason: str) -> str:
    text = EDITOR.get(reason, "внутрішня помилка, деталі в журналі rt-server")
    return (EDITOR_STOPPED if reason in ("auth", "billing", "budget", "unavailable") else EDITOR_ONE).format(text)


WELCOME = ("👋 <b>Вітаю!</b>\n\nЦей бот перетворює зустрічі на текст із поділом на спікерів: українською, російською та англійською.\n\n"
           "• записуй Google Meet і Zoom розширенням для браузера\n• або надсилай готові аудіо й відео сюди\n• отримуй текст файлом і ділися ним\n\n"
           "<b>Що варто знати</b>\nЗвук обробляє сторонній сервіс (Modal, США), після обробки там він видаляється. {}"
           "На сервері записи зберігаються 14 днів, а надіслані тексти лишаються в цьому чаті. "
           "<b>Попереджай учасників, що ведеш запис.</b>\n\n✉️ Щоб почати, надішли свою <b>пошту</b>: вона буде логіном.")
PENDING = "🕓 <b>Запит надіслано</b>\n\nПошта: <code>{}</code>\nЩойно власник схвалить доступ, я напишу."
CREDENTIALS = ("🔑 <b>Дані для входу в розширення</b>\n\nЛогін: <code>{}</code>\nПароль: <tg-spoiler><code>{}</code></tg-spoiler>\n\n"
               "Збережи пароль: я показую його один раз, а це повідомлення видалю за 10 хвилин.")
ASK_TITLE = "✏️ Надішли нову назву для «{}» (до 80 символів)."
ASK_SHARE = "🔗 Надішли <b>пошту</b> людини, якій даєш «{}»."
CONFIRM_SHARE = ("🔗 <b>Поширити запис?</b>\n\n{}\nКому: <code>{}</code>\n\nЛюдина отримає власну копію тексту. "
                 "<b>Забрати її назад буде неможливо.</b>")
SHARED = {True: "✅ Готово: <code>{}</code> має власну копію запису.",
          False: "✅ Готово: <code>{}</code> отримає копію, щойно запис буде оброблено."}
SHARED_NOTE = "\nЯкщо в людини ще немає акаунта, копія чекатиме на цю пошту."
CONFIRM_DELETE = "🗑 <b>Видалити «{}»?</b>\n\nЗвук і текст зникнуть із сервера назавжди. Копії інших людей і файли в чатах лишаться."
CONFIRM_LEAVE = ("🗑 <b>Видалити акаунт?</b>\n\nУсі твої записи й тексти зникнуть із сервера назавжди, розширення вийде з акаунта. "
                 "Копії, які ти поширив, лишаться в інших.")
EXTENSION = ("🧩 <b>Розширення для запису</b> · версія {}\n\nЗаписує звук Google Meet і Zoom у браузері: усіх учасників і твій мікрофон. "
             "Коли вимикаєш мікрофон у зустрічі, він вимикається і в записі.\n\nОбери свій браузер:")
CHROME_STORE = "https://chromewebstore.google.com/detail/ihmnclfennamdpbgpmagieikclpfgikc"
CHROME = ("<b>Встановлення в Chrome</b>\n\n1. Відкрий сторінку в Chrome Web Store кнопкою нижче.\n2. Натисни <b>Встановити</b> (Add to Chrome) і підтвердь.\n"
          "3. Відкрий налаштування розширення, впиши адресу сервера й увійди.\n\nОновлення встановлюються самі. "
          "Якщо раніше ти ставив розширення з архіву, спершу видали його на сторінці <code>chrome://extensions</code>, щоб не працювали дві копії.")
FIREFOX = ("<b>Встановлення у Firefox</b>\n\n1. Завантаж файл вище (розпаковувати не треба).\n2. Відкрий <code>about:debugging#/runtime/this-firefox</code>\n"
           "3. Натисни <b>Завантажити тимчасовий додаток</b> й вибери файл.\n4. Відкрий налаштування розширення та увійди.\n\n"
           "⚠️ Поки розширення не підписане Mozilla, Firefox прибирає його <b>після перезапуску</b>: кроки доведеться повторити.")
FIREFOX_SIGNED = ("<b>Встановлення у Firefox</b>\n\n1. Завантаж файл вище.\n2. Відкрий його у Firefox: перетягни у вікно Firefox "
                  "або <b>Файл → Відкрити файл</b>.\n3. Натисни <b>Додати</b>.\n4. Відкрий налаштування розширення, впиши адресу сервера й увійди.\n\n"
                  "Розширення підписане Mozilla й лишається після перезапуску. Нову версію відкривай так само, поверх старої.")
SERVER_HINT = "\n\nАдреса сервера: <code>{}</code>\nЛогін: <code>{}</code>"
LOGIN_HINT = "\n\nСервер уже вписано: <code>{}</code>\nЛогін: <code>{}</code>"
HELP = ("❓ <b>Довідка</b>\n\n/start — меню\n/records — мої записи\n/extension — розширення для браузера\n/account — логін і пароль\n/id — мій Telegram ID\n\n"
        "<b>Готовий файл:</b> надішли в чат аудіо, відео чи голосове до 20 МБ. Якщо відео більше, збережи з нього лише звук.\n\n"
        "<b>Час обробки:</b> зазвичай кілька хвилин на годину запису, плюс черга.{}")
TOO_BIG = ("📦 <b>Файл завеликий</b>\n\nTelegram дозволяє ботам отримувати файли до 20 МБ. Збережи з відео лише звук (наприклад, m4a чи mp3) "
           "і надішли його: у якості 64 кбіт/с туди вміщається близько 40 хвилин.")
