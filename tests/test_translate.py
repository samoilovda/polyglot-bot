import json

import pytest

import main

QUOTE = {"text": "raz dva tri chetyre pyat", "author_en": "X", "source": "S"}


class FakeResponse:
    def __init__(self, content):
        self._content = content

    def raise_for_status(self):
        pass

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}


def _lesson_json(culture="ru", original=None):
    samples = {"ar": "نص {{كلمة}} هنا", "ru": "это {{слово}} здесь"}
    langs = {k: {"word": f"w-{k}", "ipa": f"/i-{k}/", "text": samples.get(k, f"t {{{{w-{k}}}}} x")}
             for k in main.CULTURE_ORDER}
    langs[culture]["text"] = original or "raz dva {{tri}} chetyre pyat"
    return {"meaning_en": "three", "languages": langs}


def test_valid_response(monkeypatch):
    data = _lesson_json()
    data["context_en"] = "A short historical note."
    data["bridge_en"] = "A linguistic bridge."
    payload = json.dumps(data)
    monkeypatch.setattr(main.requests, "post", lambda *a, **k: FakeResponse(payload))
    lesson = main.translate_quote(QUOTE, "ru")
    assert lesson["meaning_en"] == "three"
    assert lesson["context_en"] == "A short historical note."
    assert lesson["bridge_en"] == "A linguistic bridge."
    assert set(lesson["languages"]) == set(main.CULTURE_ORDER)
    assert lesson["languages"]["es"]["ipa"] == "/i-es/"


def test_braces_stay_only_in_quotation_texts():
    data = _lesson_json()
    data.update(
        meaning_en="The deep {{delight}} of it.", context_en="On {{delight}}.", bridge_en="{{delícia}} and {{delicia}}."
    )
    data["languages"]["es"]["word"] = "{{delicia}}"
    lesson = main.parse_lesson(data, QUOTE, "ru")
    assert lesson["meaning_en"] == "The deep delight of it."
    assert lesson["context_en"] == "On delight."
    assert lesson["bridge_en"] == "delícia and delicia."
    assert lesson["languages"]["es"]["word"] == "delicia"
    assert "{{" in lesson["languages"]["es"]["text"]


def test_markdown_wrapped_json(monkeypatch):
    payload = "```json\n" + json.dumps(_lesson_json()) + "\n```"
    monkeypatch.setattr(main.requests, "post", lambda *a, **k: FakeResponse(payload))
    assert set(main.translate_quote(QUOTE, "ru")["languages"]) == set(main.CULTURE_ORDER)


def test_altered_original_falls_back_to_plain_text(monkeypatch):
    payload = json.dumps(_lesson_json(original="something {{else}} entirely"))
    monkeypatch.setattr(main.requests, "post", lambda *a, **k: FakeResponse(payload))
    assert main.translate_quote(QUOTE, "ru")["languages"]["ru"]["text"] == QUOTE["text"]


def test_missing_language_retries_then_raises(monkeypatch):
    calls = []
    bad = json.dumps({"meaning_en": "x", "languages": {"en_gb": {"word": "a", "ipa": "/a/", "text": "a"}}})

    def fake_post(*a, **k):
        calls.append(1)
        return FakeResponse(bad)

    monkeypatch.setattr(main.requests, "post", fake_post)
    with pytest.raises(RuntimeError):
        main.translate_quote(QUOTE, "ru")
    assert len(calls) == 3  # 1 попытка + 2 повтора
