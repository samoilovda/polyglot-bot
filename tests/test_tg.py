import pytest
import requests

import main
import tg

TOKEN = "123456:SECRET-token"


class Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def test_http_error_hides_token(monkeypatch):
    monkeypatch.setattr(tg.requests, "post", lambda url, **k: Resp(400, {"ok": False, "description": "Bad Request: chat not found"}))
    with pytest.raises(tg.TelegramError) as e:
        tg.call(TOKEN, "sendMessage", json={})
    assert TOKEN not in str(e.value) and "HTTP 400" in str(e.value) and "chat not found" in str(e.value)


def test_network_error_hides_token(monkeypatch):
    def boom(url, **k):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(tg.requests, "post", boom)
    with pytest.raises(tg.TelegramError) as e:
        tg.call(TOKEN, "sendMessage", json={})
    assert TOKEN not in str(e.value) and e.value.__cause__ is None and e.value.__suppress_context__


def test_send_telegram_failure_log_has_no_token(monkeypatch, capsys):
    monkeypatch.setattr(tg.requests, "post", lambda url, **k: Resp(401, {"ok": False, "description": "Unauthorized"}))
    monkeypatch.setattr(main, "TG_BOT_TOKEN", TOKEN)
    assert main.send_telegram("hello") is False
    out = capsys.readouterr().out
    assert TOKEN not in out and "HTTP 401" in out


def test_photo_caption_is_the_compacted_one(monkeypatch, tmp_path):
    sent = []

    def post(url, **k):
        sent.append((url.rsplit("/", 1)[-1], k))
        return Resp(200, {"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr(tg.requests, "post", post)
    monkeypatch.setattr(main, "TG_BOT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "compact_for_caption", lambda m, *a: "short")
    card = tmp_path / "c.png"
    card.write_bytes(b"png")
    assert main.send_telegram("long " * 300, card_path=str(card)) is True
    method, kwargs = sent[0]
    assert method == "sendPhoto" and kwargs["data"]["caption"] == "short"


@pytest.mark.parametrize("exc, unknown", [
    (requests.ConnectTimeout("connect timed out"), False),
    (requests.ConnectionError("NewConnectionError: Failed to establish a new connection"), False),
    (requests.ReadTimeout("read timed out"), True),
    (requests.ConnectionError("Connection aborted. RemoteDisconnected"), True),
])
def test_unknown_only_when_request_may_have_arrived(monkeypatch, exc, unknown):
    def boom(url, **k):
        raise exc

    monkeypatch.setattr(tg.requests, "post", boom)
    with pytest.raises(tg.TelegramError) as e:
        tg.call(TOKEN, "sendMessage", json={})
    assert isinstance(e.value, tg.TelegramUnknown) is unknown
