"""Вызов Bot API без утечки токена: URL с токеном не попадает ни в исключения, ни в журнал."""
import requests

API = "https://api.telegram.org"


class TelegramError(RuntimeError):
    pass


def call(token, method, timeout=60, **kwargs):
    """-> result. Ошибка — TelegramError с методом, HTTP-кодом и описанием Telegram, без URL."""
    try:
        r = requests.post(f"{API}/bot{token}/{method}", timeout=timeout, **kwargs)
    except requests.RequestException as e:
        # сообщения requests содержат URL (а в нём токен): оставляем только тип ошибки
        raise TelegramError(f"{method}: {type(e).__name__}") from None
    try:
        body = r.json()
    except ValueError:
        body = {}
    status = getattr(r, "status_code", 200)
    if status >= 400 or not isinstance(body, dict) or not body.get("ok"):
        description = body.get("description", "") if isinstance(body, dict) else ""
        raise TelegramError(f"{method}: HTTP {status} {description}".strip())
    return body["result"]
