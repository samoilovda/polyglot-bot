"""Надёжная публикация: частичная отправка, неизвестный исход, валидация состояния, тревоги, слова по таймеру."""
import json
from datetime import datetime, timedelta, timezone

import pytest
import requests

import llm
import main
import run_scheduled
import slot
import tg
import words_post as wp

NOW_SLOT = "2026-10-10T10"


class Sender:
    """Подмена tg.call: пишет вызовы; fail = {номер вызова: исключение}."""

    def __init__(self, fail=None):
        self.calls, self.fail = [], fail or {}

    def __call__(self, token, method, **kw):
        n = len(self.calls)
        self.calls.append((method, kw))
        if n in self.fail:
            raise self.fail[n]
        return {"message_id": 100 + n}

    @property
    def methods(self):
        return [m for m, _ in self.calls]


def unknown():
    return tg.TelegramUnknown("sendMessage: ReadTimeout")


@pytest.fixture
def files(tmp_path):
    out = {}
    for name in ("v.mp4", "c.png", "a.mp3"):
        (tmp_path / name).write_bytes(b"x")
        out[name] = str(tmp_path / name)
    return out


@pytest.fixture
def cfg(monkeypatch):
    monkeypatch.setattr(main, "TG_BOT_TOKEN", "tok")
    monkeypatch.setattr(main, "TG_CHAT_ID", "-1")
    monkeypatch.setattr(main, "SEND_AS_VOICE", True)
    monkeypatch.setattr(main, "ALERT_CHAT_ID", None)


@pytest.fixture
def alerts(monkeypatch):
    got = []
    monkeypatch.setattr(main, "alert", lambda text: got.append(text))
    return got


# ---- 1. частичная отправка ----
LONG = "long " * 400


def test_pending_saved_after_each_part_and_only_missing_resent(cfg, files, monkeypatch):
    sender = Sender(fail={1: tg.TelegramError("sendMessage: HTTP 500 boom")})
    monkeypatch.setattr(tg, "call", sender)
    saves = []
    pending = {"slot": NOW_SLOT, "quote_id": "q1", "culture_index": 0, "message": LONG, "plan": None, "parts": {}}
    assert main.send_telegram(LONG, video_path=files["v.mp4"], pending=pending, save=lambda: saves.append(json.dumps(pending))) is False
    assert sender.methods == ["sendVideo", "sendMessage"]
    assert json.loads(saves[-1])["parts"] == {"video": 100}  # видео доставлено и записано до сбоя текста
    sender2 = Sender()
    monkeypatch.setattr(tg, "call", sender2)
    assert main.send_telegram(LONG, pending=pending, save=lambda: None) is True
    assert sender2.methods == ["sendMessage"]  # видео не повторяется
    assert sender2.calls[0][1]["json"]["reply_to_message_id"] == 100


def _state_file(monkeypatch, tmp_path, state):
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state))
    monkeypatch.setattr(main, "STATE_PATH", str(path))
    real_load, real_save = main.load_state, main.save_state
    monkeypatch.setattr(main, "load_state", lambda p=str(path): real_load(p))
    monkeypatch.setattr(main, "save_state", lambda s, p=str(path): real_save(s, p))
    return path


def _prep_main(monkeypatch, files):
    monkeypatch.setattr(main, "DRY_RUN", False)
    monkeypatch.setattr(main, "GENERATE_CARD", False)
    monkeypatch.setattr(main, "translate_quote", lambda q, c: {"meaning_en": "m", "languages": {
        k: {"word": "w", "ipa": "/w/", "text": "t {{w}}"} for k in main.CULTURE_ORDER}})
    monkeypatch.setattr(main, "generate_audio", lambda *a, **k: files["a.mp3"])
    monkeypatch.setattr(main, "generate_video_card", lambda *a, **k: files["v.mp4"])
    monkeypatch.setattr(main, "format_message", lambda *a: LONG)


def test_main_partial_send_then_resume_does_not_repost_video(cfg, files, monkeypatch, tmp_path):
    path = _state_file(monkeypatch, tmp_path, {"next_culture_index": 4, "posted_ids": []})
    _prep_main(monkeypatch, files)
    sender = Sender(fail={1: tg.TelegramError("sendMessage: HTTP 500 boom")})
    monkeypatch.setattr(tg, "call", sender)
    assert main.main() == 1
    st = json.loads(path.read_text())
    assert st["pending"]["parts"] == {"video": 100} and st["pending"]["culture_index"] == 4 and st["posted_ids"] == []
    quote_id = st["pending"]["quote_id"]
    sender2 = Sender()
    monkeypatch.setattr(tg, "call", sender2)
    assert main.main() == 0
    assert sender2.methods == ["sendMessage"]
    st = json.loads(path.read_text())
    assert "pending" not in st and st["posted_ids"] == [quote_id] and st["next_culture_index"] == 0
    assert st["last_slot"] and st["last_success_at"]


def test_resume_after_crash_before_commit_commits_without_sending(cfg, monkeypatch, tmp_path):
    pending = {"slot": NOW_SLOT, "quote_id": "ru-x-1", "culture_index": 4, "message": "m", "plan": ["video"], "parts": {"video": 5}}
    path = _state_file(monkeypatch, tmp_path, {"next_culture_index": 4, "posted_ids": [], "pending": pending})
    monkeypatch.setattr(main, "DRY_RUN", False)
    sender = Sender()
    monkeypatch.setattr(tg, "call", sender)
    assert main.main() == 0 and not sender.calls
    st = json.loads(path.read_text())
    assert "pending" not in st and st["posted_ids"] == ["ru-x-1"] and st["last_slot"] == NOW_SLOT


def test_unknown_result_marks_slot_done_and_alerts(cfg, files, alerts, monkeypatch, tmp_path):
    path = _state_file(monkeypatch, tmp_path, {"next_culture_index": 4, "posted_ids": []})
    _prep_main(monkeypatch, files)
    monkeypatch.setattr(tg, "call", Sender(fail={0: unknown()}))
    assert main.main() == 0
    st = json.loads(path.read_text())
    assert "pending" not in st and len(st["posted_ids"]) == 1 and st["last_slot"] and st["next_culture_index"] == 0
    assert len(alerts) == 1 and "unknown" in alerts[0]


def test_unknown_result_after_first_part_also_closes_slot(cfg, files, alerts, monkeypatch, tmp_path):
    path = _state_file(monkeypatch, tmp_path, {"next_culture_index": 4, "posted_ids": []})
    _prep_main(monkeypatch, files)
    monkeypatch.setattr(tg, "call", Sender(fail={1: unknown()}))
    assert main.main() == 0
    st = json.loads(path.read_text())
    assert "pending" not in st and len(st["posted_ids"]) == 1 and alerts


def test_requests_exception_becomes_unknown_but_http_error_does_not(monkeypatch):
    def boom(url, **k):
        raise requests.ReadTimeout("t")

    monkeypatch.setattr(tg.requests, "post", boom)
    with pytest.raises(tg.TelegramUnknown):
        tg.call("T", "sendMessage")

    class R:
        status_code = 400

        def json(self):
            return {"ok": False}

    monkeypatch.setattr(tg.requests, "post", lambda url, **k: R())
    with pytest.raises(tg.TelegramError) as e:
        tg.call("T", "sendMessage")
    assert not isinstance(e.value, tg.TelegramUnknown)


# ---- 3. валидация состояния ----
@pytest.mark.parametrize("bad", [
    {"posted_ids": "x"}, {"posted_ids": [1]}, {"last_slot": "yesterday"}, {"last_slot": 5},
    {"last_words_slot": "2026-13-40T99"}, {"next_culture_index": 6}, {"next_culture_index": -1},
    {"next_culture_index": "2"}, {"next_culture_index": True}, {"pending": "x"}, {"last_success_at": "soon"},
])
def test_corrupt_state_sends_nothing_and_alerts(bad, cfg, alerts, monkeypatch, tmp_path, capsys):
    _state_file(monkeypatch, tmp_path, {"next_culture_index": 0, "posted_ids": [], **bad})
    sender = Sender()
    monkeypatch.setattr(tg, "call", sender)
    monkeypatch.setattr(main, "pick_quote", lambda *a: 1 / 0)
    assert main.main() == 1
    assert not sender.calls and len(alerts) == 1 and "corrupt state" in capsys.readouterr().out


def test_unparsable_state_file_is_corrupt_too(cfg, alerts, monkeypatch, tmp_path):
    path = _state_file(monkeypatch, tmp_path, {})
    path.write_text("{oops")
    monkeypatch.setattr(tg, "call", Sender())
    assert run_scheduled.run() == 1 and len(alerts) == 1


def test_valid_state_passes():
    main.validate_state({"next_culture_index": 3, "posted_ids": ["a"], "last_slot": NOW_SLOT, "last_words_slot": None})
    main.validate_state(main.default_state())


# ---- 4. тревоги ----
def test_alert_sends_plain_message_to_alert_chat(monkeypatch):
    sender = Sender()
    monkeypatch.setattr(tg, "call", sender)
    monkeypatch.setattr(main, "TG_BOT_TOKEN", "tok")
    monkeypatch.setattr(main, "ALERT_CHAT_ID", "-42")
    monkeypatch.setattr(main, "DRY_RUN", False)
    main.alert("hi")
    assert sender.calls[0][0] == "sendMessage" and sender.calls[0][1]["data"] == {"chat_id": "-42", "text": "hi"}


def test_alert_never_raises_and_needs_chat(monkeypatch, capsys):
    monkeypatch.setattr(main, "TG_BOT_TOKEN", "tok")
    monkeypatch.setattr(main, "DRY_RUN", False)
    sender = Sender()
    monkeypatch.setattr(tg, "call", sender)
    monkeypatch.setattr(main, "ALERT_CHAT_ID", None)
    main.alert("quiet")
    assert not sender.calls and "quiet" in capsys.readouterr().out
    monkeypatch.setattr(main, "ALERT_CHAT_ID", "-42")
    monkeypatch.setattr(tg, "call", Sender(fail={0: RuntimeError("down")}))
    main.alert("loud")  # не бросает


def _stale_state(hours, alert_hours=None):
    now = datetime(2026, 10, 10, 12, tzinfo=timezone.utc)
    st = {"last_success_at": (now - timedelta(hours=hours)).isoformat()}
    if alert_hours is not None:
        st["last_alert_at"] = (now - timedelta(hours=alert_hours)).isoformat()
    return st, now


def test_staleness_alerts_once_per_24h(alerts, monkeypatch):
    saved = []
    monkeypatch.setattr(main, "save_state", lambda s, *a: saved.append(dict(s)))
    st, now = _stale_state(27)
    run_scheduled.check_stale(st, now)
    assert len(alerts) == 1 and st["last_alert_at"] and saved
    run_scheduled.check_stale(st, now + timedelta(hours=1))
    assert len(alerts) == 1
    run_scheduled.check_stale(st, now + timedelta(hours=25))
    assert len(alerts) == 2


def test_fresh_or_unknown_success_does_not_alert(alerts, monkeypatch):
    monkeypatch.setattr(main, "save_state", lambda *a: None)
    st, now = _stale_state(25)
    run_scheduled.check_stale(st, now)
    run_scheduled.check_stale({}, now)
    assert not alerts


def test_words_technical_failures_alert_but_not_enough_words_does_not(alerts, monkeypatch):
    monkeypatch.setattr(wp, "WORDBANK_URL", "https://wb")
    monkeypatch.setattr(wp, "WORDBANK_TOKEN", "t")
    monkeypatch.setattr(wp, "WORDS_TG_CHAT_ID", "-1")
    monkeypatch.setattr(wp, "DRY_RUN", False)
    monkeypatch.setattr(wp, "FORCE_WORDS_LANG", "")
    monkeypatch.setattr(main, "save_state", lambda *a, **k: None)

    def down(*a, **k):
        raise requests.ConnectionError("x")

    monkeypatch.setattr(wp.requests, "get", down)
    state = {}
    assert [wp.run(state), wp.run(state), wp.run(state)] == [0, 0, 0] and len(alerts) == 1  # Wordbank недоступен
    alerts.clear()
    monkeypatch.setattr(wp, "choose_language", lambda state: (None, None))
    assert wp.run({}) == 0 and not alerts  # мало слов — тихий пропуск


# ---- 2. слова по таймеру ----
def test_scheduled_runs_words_when_due_and_chat_set(monkeypatch):
    monkeypatch.setattr(main, "load_state", lambda: {"last_slot": NOW_SLOT})
    monkeypatch.setattr(main, "main", lambda: 1 / 0)
    monkeypatch.setattr(slot, "decide", lambda state, event, now=None, force_words=False: (False, True))
    monkeypatch.setattr(wp, "WORDS_TG_CHAT_ID", "-1")
    monkeypatch.setattr(wp, "run", lambda state: 7)
    assert run_scheduled.run() == 7


def test_scheduled_skips_words_without_chat(monkeypatch):
    monkeypatch.setattr(main, "load_state", lambda: {"last_slot": NOW_SLOT})
    monkeypatch.setattr(slot, "decide", lambda state, event, now=None, force_words=False: (False, True))
    monkeypatch.setattr(wp, "WORDS_TG_CHAT_ID", None)
    monkeypatch.setattr(wp, "run", lambda state: 1 / 0)
    assert run_scheduled.run() == 0


def test_scheduled_quotes_have_priority_over_words(monkeypatch):
    monkeypatch.setattr(main, "load_state", lambda: {})
    monkeypatch.setattr(slot, "decide", lambda state, event, now=None, force_words=False: (True, False))
    monkeypatch.setattr(main, "main", lambda: 3)
    monkeypatch.setattr(wp, "run", lambda state: 1 / 0)
    assert run_scheduled.run() == 3


# ---- 5. валидатор урока ----
QUOTE = {"id": "ru-1", "text": "раз два три четыре пять", "author_en": "A"}


TEXTS = {"ar": "نص {{w}}", "ru": "текст {{w}}"}


def lesson(**over):
    data = {"meaning_en": "m", "languages": {
        k: {"word": "w", "ipa": "/w/", "text": TEXTS.get(k, f"{k} {{{{w}}}}")} for k in main.CULTURE_ORDER}}
    for key, val in over.items():
        lang, field = key.split("__")
        data["languages"][lang][field] = val
    return data


@pytest.mark.parametrize("over", [
    {"en_gb__text": None}, {"en_gb__text": ["a"]}, {"en_gb__text": 5}, {"en_gb__word": ["w"]}, {"en_gb__ipa": None},
    {"en_gb__ipa": ["x"]}, {"en_gb__text": "t {{w} u"}, {"en_gb__text": "t {{w}} {{x"}, {"en_gb__text": "t }} w"},
    {"es__ipa": "/{{w}}/"}, {"es__ipa": "[w]"}, {"es__ipa": "/w}/"},
])
def test_lesson_validator_rejects(over):
    with pytest.raises(ValueError):
        main.parse_lesson(lesson(**over), QUOTE, "ru")


@pytest.mark.parametrize("data", [{"meaning_en": ["x"], "languages": {}}, {"meaning_en": 5}, {"meaning_en": "m", "context_en": ["c"], "languages": {}}])
def test_lesson_validator_rejects_bad_meta(data):
    with pytest.raises(ValueError):
        main.parse_lesson(data, QUOTE, "ru")


def test_bad_lesson_goes_through_retry_path(monkeypatch):
    answers = iter([lesson(en_gb__text=None), lesson(es__ipa="[x]"), lesson(ru__text="раз два три четыре пять {{два}}", ru__word="два")])
    monkeypatch.setattr(llm, "complete_json_chain", lambda *a, **k: next(answers))
    out = main.translate_quote(QUOTE, "ru")
    assert out["languages"]["ru"]["word"] == "два"


def test_words_validator_rejects_null_and_bad_braces():
    from test_words_post import CANDS, good
    for mutate in (lambda d: d.update(text=None), lambda d: d.update(text=d["text"].replace("}}", "}", 1)),
                   lambda d: d.update(text=d["text"] + " {{"), lambda d: d["words"][0].update(form=None),
                   lambda d: d["words"][0].update(gloss=["g"]), lambda d: d["words"][0].update(gloss="{{g}}")):
        data = good()
        mutate(data)
        with pytest.raises(ValueError):
            wp.validate(data, CANDS)


# ---- 6. вечный отказ на второй части не останавливает канал ----
def refused():
    return tg.TelegramError("sendMessage: HTTP 400 Bad Request", 400)


def test_permanent_refusal_of_second_part_closes_post_after_three_tries(cfg, files, alerts, monkeypatch, tmp_path):
    pending = {"slot": NOW_SLOT, "quote_id": "ru-x-1", "culture_index": 4, "message": LONG,
               "plan": ["video", "text"], "parts": {"video": 100}}
    path = _state_file(monkeypatch, tmp_path, {"next_culture_index": 4, "posted_ids": [], "pending": pending})
    monkeypatch.setattr(main, "DRY_RUN", False)
    monkeypatch.setattr(tg, "call", Sender(fail={0: refused(), 1: refused(), 2: refused()}))
    assert [main.main(), main.main()] == [1, 1]
    assert json.loads(path.read_text())["pending"]["attempts"] == 2 and not alerts
    assert main.main() == 1
    st = json.loads(path.read_text())
    assert "pending" not in st and st["posted_ids"] == ["ru-x-1"] and st["last_slot"] == NOW_SLOT
    assert st["next_culture_index"] == 0 and "last_success_at" not in st and len(alerts) == 1


@pytest.mark.parametrize("error", [
    tg.TelegramError("sendMessage: ConnectTimeout (not sent)"), tg.TelegramError("sendMessage: HTTP 429", 429),
])
def test_temporary_refusals_do_not_count(cfg, monkeypatch, tmp_path, error):
    pending = {"slot": NOW_SLOT, "quote_id": "ru-x-1", "culture_index": 4, "message": "m",
               "plan": ["video", "text"], "parts": {"video": 100}}
    path = _state_file(monkeypatch, tmp_path, {"next_culture_index": 4, "posted_ids": [], "pending": pending})
    monkeypatch.setattr(main, "DRY_RUN", False)
    monkeypatch.setattr(tg, "call", Sender(fail={n: error for n in range(5)}))
    for _ in range(5):
        assert main.main() == 1
    assert json.loads(path.read_text())["pending"]["parts"] == {"video": 100}


@pytest.mark.parametrize("message", [
    "<blockquote>" + "a" * 100 + "</blockquote>\n<i>" + "b" * 5000 + "</i>",
    "<b>" + "x &amp; " * 2000 + "</b>",
])
def test_long_text_is_never_cut_inside_a_tag(cfg, monkeypatch, message):
    sender = Sender()
    monkeypatch.setattr(tg, "call", sender)
    assert main.send_telegram(message) is True
    body = sender.calls[0][1]["json"]
    assert main.visible_length(body["text"]) <= main.MESSAGE_LIMIT
    if body.get("parse_mode"):
        assert body["text"].count("<") == body["text"].count(">") and body["text"].count("<i>") == body["text"].count("</i>")
    else:
        assert "<" not in body["text"]


def test_reply_survives_a_deleted_root(cfg, files, monkeypatch):
    sender = Sender()
    monkeypatch.setattr(tg, "call", sender)
    assert main.send_telegram(LONG, video_path=files["v.mp4"]) is True
    assert sender.calls[1][1]["json"]["allow_sending_without_reply"] is True


@pytest.mark.parametrize("over", [{"ru__text": "щ" * 501}, {"es__word": "w" * 51}, {"es__ipa": "i" * 81}])
def test_lesson_field_lengths_are_limited(over):
    with pytest.raises(ValueError):
        main.parse_lesson(lesson(**over), QUOTE, "en_gb")


@pytest.mark.parametrize("field", ["meaning_en", "context_en", "bridge_en"])
def test_lesson_meta_lengths_are_limited(field):
    with pytest.raises(ValueError):
        main.parse_lesson({**lesson(), field: "c" * 251}, QUOTE, "ru")


def test_longest_allowed_lesson_fits_one_message():
    quotes = [(c, q) for c in main.CULTURE_ORDER for q in main.load_quotes(c)]
    culture, quote = max(quotes, key=lambda cq: sum(len(str(cq[1].get(k, ""))) for k in ("text", "author", "author_en", "source")))
    lim = main.FIELD_LIMITS
    full = {k: {"word": "w" * lim["word"], "ipa": "i" * lim["ipa"], "text": "t" * lim["text"]} for k in main.CULTURE_ORDER}
    full[culture]["text"] = quote["text"]
    message = main.format_message(quote, culture, {"meaning_en": "m" * lim["meaning_en"], "context_en": "c" * lim["context_en"],
                                                   "bridge_en": "b" * lim["bridge_en"], "languages": full})
    assert main.visible_length(message) <= main.MESSAGE_LIMIT


# ---- 7. состояние пишется до отправки ----
def _words_env(monkeypatch, tmp_path):
    from test_words_post import CANDS, good
    path = _state_file(monkeypatch, tmp_path, {"next_culture_index": 0, "posted_ids": []})
    for name, value in (("WORDBANK_URL", "https://wb"), ("WORDBANK_TOKEN", "t"), ("WORDS_TG_CHAT_ID", "-1"),
                        ("DRY_RUN", False), ("FORCE_WORDS_LANG", "")):
        monkeypatch.setattr(wp, name, value)
    monkeypatch.setattr(wp, "fetch_candidates", lambda lang, n=6: CANDS)
    monkeypatch.setattr(wp, "choose_language", lambda state: ("es", CANDS))
    monkeypatch.setattr(wp, "report", lambda *a: None)
    monkeypatch.setattr(llm, "complete_json_chain", lambda *a, **k: good())
    monkeypatch.setattr(main, "generate_audio", lambda *a, **k: None)
    return path


def _full_disk(*a, **k):
    raise OSError(28, "No space left on device")


def test_unwritable_state_means_nothing_is_sent(cfg, files, alerts, monkeypatch, tmp_path):
    _state_file(monkeypatch, tmp_path, {"next_culture_index": 0, "posted_ids": []})
    _prep_main(monkeypatch, files)
    monkeypatch.setattr(main, "save_state", _full_disk)
    sender = Sender()
    monkeypatch.setattr(tg, "call", sender)
    assert [main.main(), main.main(), main.main()] == [1, 1, 1]
    assert not sender.calls and alerts


def test_killed_during_send_is_not_resent(cfg, files, alerts, monkeypatch, tmp_path):
    path = _state_file(monkeypatch, tmp_path, {"next_culture_index": 4, "posted_ids": []})
    _prep_main(monkeypatch, files)
    monkeypatch.setattr(tg, "call", Sender(fail={0: SystemExit("killed")}))
    with pytest.raises(SystemExit):
        main.main()
    assert json.loads(path.read_text())["pending"]["sending"] == "video"
    sender = Sender()
    monkeypatch.setattr(tg, "call", sender)
    assert run_scheduled.main.main() == 0
    st = json.loads(path.read_text())
    assert not sender.calls and "pending" not in st and len(st["posted_ids"]) == 1 and st["last_slot"] and alerts


def test_state_lost_right_after_send_does_not_repeat_the_part(cfg, files, alerts, monkeypatch, tmp_path):
    _state_file(monkeypatch, tmp_path, {"next_culture_index": 4, "posted_ids": []})
    _prep_main(monkeypatch, files)
    sender = Sender()
    real_save = main.save_state

    def save_until_sent(state):
        if sender.calls:
            _full_disk()
        real_save(state)

    monkeypatch.setattr(main, "save_state", save_until_sent)
    monkeypatch.setattr(tg, "call", sender)
    assert [main.main(), main.main(), main.main()] == [1, 1, 1]
    assert sender.methods == ["sendVideo"]


def test_first_part_refused_leaves_no_pending(cfg, files, monkeypatch, tmp_path):
    path = _state_file(monkeypatch, tmp_path, {"next_culture_index": 4, "posted_ids": []})
    _prep_main(monkeypatch, files)
    monkeypatch.setattr(tg, "call", Sender(fail={0: refused()}))
    assert main.main() == 1
    st = json.loads(path.read_text())
    assert "pending" not in st and st["posted_ids"] == [] and "last_slot" not in st


def test_words_unwritable_state_means_nothing_is_sent(cfg, alerts, monkeypatch, tmp_path):
    _words_env(monkeypatch, tmp_path)
    monkeypatch.setattr(main, "save_state", _full_disk)
    sender = Sender()
    monkeypatch.setattr(tg, "call", sender)
    assert wp.run({}) == 1 and not sender.calls and alerts


def test_words_killed_during_send_is_not_resent(cfg, alerts, monkeypatch, tmp_path):
    path = _words_env(monkeypatch, tmp_path)
    monkeypatch.setattr(tg, "call", Sender(fail={0: SystemExit("killed")}))
    with pytest.raises(SystemExit):
        wp.run(main.load_valid_state())
    sender = Sender()
    monkeypatch.setattr(tg, "call", sender)
    assert wp.run(main.load_valid_state()) == 0
    st = json.loads(path.read_text())
    assert not sender.calls and "words_sending" not in st and st["last_words_slot"] and alerts


# ---- 8. ответ не той структуры переводит на резервную модель ----
def _two_providers(monkeypatch, first, second):
    calls = []

    def provider(name, answer):
        class P:
            def complete_json(self, prompt, **kwargs):
                calls.append(self.name)
                return answer

        P.name = name
        return P()

    monkeypatch.setattr(llm, "get_chain", lambda: [provider("a", first), provider("b", second)])
    return calls


def test_wrong_structure_falls_back_to_second_provider(monkeypatch):
    calls = _two_providers(monkeypatch, {}, lesson())
    assert main.translate_quote(QUOTE, "ru")["meaning_en"] == "m"
    assert calls == ["a", "a", "a", "b"]


def test_wrong_structure_falls_back_for_words_too(monkeypatch):
    from test_words_post import CANDS, good
    calls = _two_providers(monkeypatch, {}, good())
    assert len(wp.generate_lesson("es", CANDS)["used"]) == 6
    assert calls == ["a", "a", "a", "b"]


# ---- 9. перевод на своём языке ----
def test_one_english_text_under_every_flag_is_rejected():
    data = lesson()
    for key, item in data["languages"].items():
        item["text"] = "Knowledge is {{power}}."
    with pytest.raises(ValueError):
        main.parse_lesson(data, QUOTE, "ru")


@pytest.mark.parametrize("over", [{"ar__text": "Knowledge is {{power}}."}, {"ru__text": "Knowledge is {{power}}."}])
def test_latin_text_for_arabic_or_russian_is_rejected(over):
    with pytest.raises(ValueError):
        main.parse_lesson(lesson(**over), QUOTE, "en_gb")


# ---- 10. технический сбой слов не стоит дня ----
def test_words_wordbank_blip_is_retried_next_run(alerts, monkeypatch, tmp_path):
    cands_path = _words_env(monkeypatch, tmp_path)
    from test_words_post import CANDS

    def down(state):
        raise wp.WordbankUnavailable("timeout")

    monkeypatch.setattr(wp, "choose_language", down)
    assert wp.run(main.load_valid_state()) == 0
    assert "last_words_slot" not in json.loads(cands_path.read_text()) and not alerts
    monkeypatch.setattr(wp, "choose_language", lambda state: ("es", CANDS))
    sender = Sender()
    monkeypatch.setattr(tg, "call", sender)
    assert wp.run(main.load_valid_state()) == 0 and sender.methods == ["sendMessage"]
    assert "words_failures" not in json.loads(cands_path.read_text())


def test_words_llm_outage_is_retried_then_alerts(alerts, monkeypatch, tmp_path):
    path = _words_env(monkeypatch, tmp_path)

    def outage(*a, **k):
        raise llm.LlmError("all providers unavailable")

    monkeypatch.setattr(llm, "complete_json_chain", outage)
    for _ in range(2):
        assert wp.run(main.load_valid_state()) == 0
    assert "last_words_slot" not in json.loads(path.read_text()) and not alerts
    assert wp.run(main.load_valid_state()) == 0
    assert json.loads(path.read_text())["last_words_slot"] and len(alerts) == 1


def test_partial_wordbank_failure_with_few_words_is_technical():
    def fetch(lang):
        if lang == "es":
            raise requests.ConnectionError("x")
        return []

    with pytest.raises(wp.WordbankUnavailable):
        wp.choose_language({}, fetch=fetch)


@pytest.mark.parametrize("mutate", [
    lambda d: d["words"][0].update(candidate=["casa"]), lambda d: d.update(translation="п" * 1801),
    lambda d: d["words"][0].update(gloss="g" * 121),
])
def test_words_bad_types_and_lengths_are_value_errors(mutate):
    from test_words_post import CANDS, good
    data = good()
    mutate(data)
    with pytest.raises(ValueError):
        wp.validate(data, CANDS)
