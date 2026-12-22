"""Запуск по таймеру на сервере: одна публикация за запуск — цитата (приоритет) или «Words in context»."""
import sys
from datetime import datetime, timedelta, timezone

import main
import slot
import words_post

STALE_AFTER = timedelta(hours=26)  # дольше без успешной цитаты — тревога
ALERT_EVERY = timedelta(hours=24)


def check_stale(state, now=None):
    """Тревога, если последняя успешная цитата старше STALE_AFTER; не чаще раза в ALERT_EVERY."""
    now = now or datetime.now(timezone.utc)
    last = main.parse_iso(state.get("last_success_at"))
    if last is None or now - last <= STALE_AFTER:
        return
    prev = main.parse_iso(state.get("last_alert_at"))
    if prev is not None and now - prev < ALERT_EVERY:
        return
    main.alert(f"polyglot-bot: no successful quote post since {last.isoformat(timespec='minutes')} (over 26 h).")
    state["last_alert_at"] = now.isoformat(timespec="seconds")
    main.save_state(state)


def run():
    try:
        state = main.load_valid_state()
    except ValueError as e:
        return main.state_error(e)
    check_stale(state)
    quotes_due, words_due = slot.decide(state, "schedule")
    pending = state.get("pending")
    if quotes_due or (pending and (pending["parts"] or pending.get("sending"))):
        print(f"quotes due, last={state.get('last_slot')}")
        return main.main()
    if words_due and words_post.WORDS_TG_CHAT_ID:
        print(f"words due, last={state.get('last_words_slot')}")
        return words_post.run(state)
    print(f"nothing due, last={state.get('last_slot')}")
    return 0


if __name__ == "__main__":
    sys.exit(run())
