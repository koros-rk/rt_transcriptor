import json

import pytest

from rt_pipeline.outputs import write_edit_request
from rt_pipeline.terms import TermFixer, apply_terms, read_terms, say

TERMS = {"TkPhone": [], "Asterisk": ["астеріск"], "Docker": [], "RabbitMQ": ["ребітемкю"], "софтфон": [],
         "борг": [], "systemd": [], "XTB": [], "Click to call": []}


@pytest.fixture(scope="module")
def fixer():
    return TermFixer(TERMS)


def test_read_terms(tmp_path):
    f = tmp_path / "t.txt"
    f.write_text("# names\n\nC#\nTkPhone = тікейфон, ті кей фон  # softphone\nDocker\nDocker = докер\n", encoding="utf-8")
    assert read_terms(f) == {"C#": [], "TkPhone": ["тікейфон", "ті кей фон"], "Docker": ["докер"]}


def test_said():
    assert say("TkPhone") == "тікейфон"
    assert say("SIP") == "есайпі"


@pytest.mark.parametrize("text, fixed", [
    ("Відкрий тікіфон, будь ласка.", "Відкрий TkPhone, будь ласка."),
    ("Запусти тікей фан зараз", "Запусти TkPhone зараз"),
    ("Подивись в астериску логи", "Подивись в Asterisk логи"),
    ("кнопка клік токол не працює", "кнопка Click to call не працює"),
    ("у нас ребітемкью стоїть", "у нас RabbitMQ стоїть"),
])
def test_replaced(fixer, text, fixed):
    assert fixer.fix(text)[0] == fixed


@pytest.mark.parametrize("text", [
    "The tower is taken, that there is no doctor.",   # close to Docker, but ordinary words
    "Я поговорив софтфоном і поклав трубку.",         # a right term with a case ending
    "Запусти TkPhone і Asterisk.",                    # right already
    "Клік. Токол підписали.",                         # not across a sentence end
    "Купив боргер, відкрив TCP порт.",                # Cyrillic terms and abbreviations need a "= ..."
    "Покажу, яка в нас системка.",                    # a diminutive of an ordinary word
    "",
])
def test_left_alone(fixer, text):
    assert fixer.fix(text) == (text, [])


def test_said_forms_match_exactly():
    f = TermFixer({"SQL": ["сікл", "сіквелка"], "systemd": []})
    assert f.fix("Пишемо на СіКЛ, а дані в сіквелку і сіквелкой")[0] == "Пишемо на SQL, а дані в SQL і SQL"
    assert f.fix("Сирена завила, а там системка і сірка")[1] == []


def test_confidence_words_follow_the_text():
    utts = [{"text": "Ну, тікей фан, добре.", "_words": [["Ну,", .9, "parakeet"], ["тікей", .5, "parakeet"],
                                                        ["фан,", .3, "parakeet"], ["добре.", .9, "parakeet"]]},
            {"text": "Добре."}]
    assert apply_terms(utts, TERMS) == [{"i": 0, "from": "тікей фан", "to": "TkPhone"}]
    assert utts[0]["text"] == "Ну, TkPhone, добре."
    assert [w[0] for w in utts[0]["_words"]] == ["Ну,", "TkPhone,", "добре."]
    assert utts[0]["_words"][1][1] == .3


def test_terms_reach_the_editor(tmp_path):
    (tmp_path / "transcript.json").write_text(json.dumps({"utterances": []}))
    write_edit_request(tmp_path, None, {"TkPhone": ["тікейфон"], "Docker": []})
    assert "terms" in json.loads((tmp_path / "edit_request.json").read_text())
    assert (tmp_path / "edit_terms.txt").read_text(encoding="utf-8") == "TkPhone = тікейфон\nDocker\n"
    write_edit_request(tmp_path, None)
    assert "terms" not in json.loads((tmp_path / "edit_request.json").read_text())
