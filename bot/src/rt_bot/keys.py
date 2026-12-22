"""Inline keyboards. Callback data is `verb:arg:arg`, at most 64 bytes, ids only."""

from __future__ import annotations

from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup


def b(text: str, data: str, style: str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data, **({"style": style} if style else {}))


def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in (list(r) for r in rows) if r])


HOME = b("← Меню", "home")


def home(me: dict) -> InlineKeyboardMarkup:
    c = me["counts"]
    return kb([b("📂 Мої записи", "list:all:0"), b(f"⏳ У процесі · {c['active']}" if c["active"] else "⏳ У процесі", "list:active:0")],
              [b(f"👥 Поширені зі мною · {c['shared']}", "list:shared:0")] if c["shared"] else [],
              [b("🧩 Розширення", "ext"), b("👤 Акаунт", "acc")],
              [b("🛠 Панель власника", "adm")] if me["admin"] else [])


def listing(what: str, data: dict) -> InlineKeyboardMarkup:
    page, size, total = data["page"], data["page_size"], data["total"]
    last = max(0, (total - 1) // size)
    nav = []
    if page > 0:
        nav.append(b("‹", f"list:{what}:{page - 1}"))
    nav.append(b("🔄 Оновити", f"list:{what}:{page}"))
    if page < last:
        nav.append(b("›", f"list:{what}:{page + 1}"))
    nums = [b(str(i), f"rec:{r['id']}:{what}:{page}") for i, r in enumerate(data["items"], 1)]
    return kb(nums, nav, [HOME])


def card(r: dict, back: str = "all:0") -> InlineKeyboardMarkup:
    rid, done = r["id"], r["status"] == "done"
    return kb([b("📄 Отримати TXT", f"txt:{rid}", "primary")] if done else [],
              [b("🔁 Повторити правку" if r["status"] == "edit_failed" else "🔁 Спробувати ще раз", f"retry:{rid}:{back}", "primary")] if r.get("retry") else [],
              [b("🔄 Оновити", f"rec:{rid}:{back}")] if not done and not r.get("retry") else [],
              [b("✏️ Назва", f"name:{rid}")] + ([b("🔗 Поширити", f"share:{rid}")] if r["status"] not in ("failed", "cancelled", "edit_failed") else []),
              [b("🗑 Видалити", f"del:{rid}:{back}", "danger"), b("← Назад", f"list:{back}")])


def ready(rid: str) -> InlineKeyboardMarkup:
    return kb([b("🔗 Поширити", f"share:{rid}:new"), b("📂 Відкрити запис", f"rec:{rid}:all:0:new")])


def progress(rid: str) -> InlineKeyboardMarkup:
    return kb([b("📂 Відкрити запис", f"rec:{rid}:all:0:new")])


def account(me: dict) -> InlineKeyboardMarkup:
    on = me["settings"].get("notify_expiry", True)
    return kb([b("🔑 Створити новий пароль", "pw")], [b("🤖 Підключені агенти", "ag")],
              [b("🔔 Нагадувати про видалення: так" if on else "🔕 Нагадувати про видалення: ні", f"exp:{0 if on else 1}")],
              [b("🗑 Видалити акаунт", "leave", "danger")], [HOME])


def credentials(login: str, password: str) -> InlineKeyboardMarkup:
    return kb([InlineKeyboardButton(text="📋 Пароль", copy_text=CopyTextButton(text=password)),
               InlineKeyboardButton(text="📋 Логін", copy_text=CopyTextButton(text=login))],
              [b("🧩 Встановити розширення", "ext:new")])


def panel(p: dict) -> InlineKeyboardMarkup:
    rows = [[b(f"✅ {s['email'][:28]}", f"ok:{s['tg']}", "success"), b("❌", f"no:{s['tg']}", "danger")] for s in p["signups"][:10]]
    return kb(*rows, [b("👥 Доступ людей", "ppl:0")], [b("🔄 Оновити", "adm"), HOME])


def people(p: dict, page: int) -> InlineKeyboardMarkup:
    # the name may be longer than callback data allows: people are addressed by Telegram id
    us = [u for u in p["users"] if u["tg"]]
    rows = [[b(f"{'🚫 ' if u['disabled'] else '✅ '}{u['name'][:40]}", f"sw:{u['tg']}:{0 if u['disabled'] else 1}:{page}")] for u in us[page * 8:page * 8 + 8]]
    nav = ([b("‹", f"ppl:{page - 1}")] if page else []) + ([b("›", f"ppl:{page + 1}")] if len(us) > page * 8 + 8 else [])
    return kb(*rows, nav, [b("← Панель", "adm")])


def request(tg: int) -> InlineKeyboardMarkup:
    return kb([b("✅ Схвалити", f"ok:{tg}:msg", "success"), b("❌ Відхилити", f"no:{tg}:msg", "danger")])


def browsers() -> InlineKeyboardMarkup:
    return kb([b("Chrome", "ext:chrome"), b("Firefox", "ext:firefox")], [HOME])


def chrome(store: str) -> InlineKeyboardMarkup:
    return kb([InlineKeyboardButton(text="🧩 Відкрити Chrome Web Store", url=store)], [b("🔑 Новий пароль", "pw"), HOME])


def confirm(yes: str, data: str, back: str, style: str = "danger") -> InlineKeyboardMarkup:
    return kb([b(yes, data, style), b("Скасувати", back)])


def agents(items: list[dict]) -> InlineKeyboardMarkup:
    rows = [[b(f"🔌 Відключити {i}", f"agd:{a['id']}", "danger")] for i, a in enumerate(items[:10], 1)]
    return kb(*rows, [b("🔌 Відключити всіх", "agd:*", "danger")] if len(items) > 1 else [],
              [b("🔄 Оновити", "ag"), b("← Акаунт", "acc")])
