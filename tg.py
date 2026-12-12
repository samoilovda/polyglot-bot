"""Вызов Bot API без утечки токена: URL с токеном не попадает ни в исключения, ни в журнал."""
import requests

API = "https://api.telegram.org"


class TelegramError(RuntimeError):
    pass


class TelegramUnknown(TelegramError):
    """Исход неизвестен: запрос мог дойти до Telegram (таймаут, обрыв связи). HTTP-ответы 4xx/5xx — это TelegramError."""


def call(token, method, timeout=60, **kwargs):
    """-> result. Ошибка — TelegramError с методом, HTTP-кодом и описанием Telegram, без URL."""
    try:
        r = requests.post(f"{API}/bot{token}/{method}", timeout=timeout, **kwargs)
    except requests.RequestException as e:
        # сообщения requests содержат URL (а в нём токен): оставляем только тип ошибки
        if not_sent(e):
            raise TelegramError(f"{method}: {type(e).__name__} (not sent)") from None
        raise TelegramUnknown(f"{method}: {type(e).__name__}") from None
    try:
        body = r.json()
    except ValueError:
        body = {}
    status = getattr(r, "status_code", 200)
    if status >= 400 or not isinstance(body, dict) or not body.get("ok"):
        description = body.get("description", "") if isinstance(body, dict) else ""
        raise TelegramError(f"{method}: HTTP {status} {description}".strip())
    return body["result"]


def not_sent(e):
    """Соединение не установлено: запрос точно не дошёл до Telegram, можно повторить в следующий запуск."""
    if isinstance(e, requests.ConnectTimeout):
        return True
    if isinstance(e, requests.ConnectionError):
        text = str(e)
        return any(m in text for m in ("NewConnectionError", "NameResolutionError", "Failed to resolve", "Failed to establish"))
    return False
