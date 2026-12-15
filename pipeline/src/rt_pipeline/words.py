"""Is a text Ukrainian or Russian, judged by the language most of its words belong to.

Used for surzhyk, where an acoustic language-ID is confidently wrong. Only words that exist in one
of the two languages count: words with a letter the other alphabet lacks (і ї є ґ ' / ы э ъ ё), a
few endings, and common words listed below. Everything else (words of both languages, names) and
Latin words (English terms) are ignored.
"""

from __future__ import annotations

import re

from .config import UK_MARGIN

_TOKEN = re.compile(r"[а-яёіїєґ]+(?:['’ʼ][а-яёіїєґ]+)*")
_UK = re.compile(r"[іїєґ'’ʼ]|ння$")
_RU = re.compile(r"[ыэъё]|(?:тся|ние|ешь|ишь)$")

# Only words without distinctive letters are listed; none may exist in the other language.
UK_WORDS = frozenset("""
    та що цей ця це цього цьому цим цю щоб щось якщо як який яка яке якого якому якою яких або чи де
    з й зараз треба буде будуть будемо теж також дуже добре дякую ласка мабуть можливо мене
    його йому вона воно вони хто хтось коли завжди була було були мають маю можна може можу
    можеш можемо можуть хоче хочеш хочемо хочуть кажу каже кажуть сказав казав казали
    робити роблю робимо роблять зробити зробив зробили зробимо лише ось
    чому куди сюди туди нема гаразд людина наприклад разом краще менше власне
    працювати подивитися подивимось дивись бачу бачиш взяти додати наступний наступна вчора тиждень
    година вже майже проте отже цими свого саме щодо забув
""".split())
RU_WORDS = frozenset("""
    и что чтоб если или когда где здесь сейчас щас какой какая какое какие какого какую как нужно
    надо будет будут потом потому тоже очень хорошо спасибо пожалуйста конечно наверное меня тебя
    себя его ему она оно они есть нет кто тогда всегда никогда делать делаю делаем делает делают
    сделать сделал сделали говорит говорил хочет хотим хотят может можем могут можно
    знаем знает даже только вот сколько почему зачем куда откуда оттуда сюда туда ладно человек
    дело вопрос например вместе лучше хуже больше меньше вообще работает работаем работать
    посмотреть посмотрим смотри смотрю вижу видим добавить следующий сегодня неделя год с со из к
    почти ведь понятно понял поняла между после сразу теперь мне
""".split())


def word_lang(word: str) -> str | None:
    """uk / ru for a word that belongs to one of them only, else None (lower-case input)."""
    uk = bool(_UK.search(word)) or word in UK_WORDS
    ru = bool(_RU.search(word)) or word in RU_WORDS
    return None if uk == ru else ("uk" if uk else "ru")


def mostly_ukrainian(text: str) -> bool:
    """At least UK_MARGIN times more Ukrainian than Russian words. A bare majority is not enough:
    the text is a draft of a Ukrainian model, which writes some Russian words in Ukrainian."""
    langs = [word_lang(w) for w in _TOKEN.findall(text.lower())]
    uk, ru = langs.count("uk"), langs.count("ru")
    return uk > 0 and uk >= UK_MARGIN * ru
