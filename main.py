import html
import json
import os
import random
import re
import subprocess
import sys
from datetime import datetime, timezone

import requests

import card
import llm
import slot
import tg

# --- КОНФИГУРАЦИЯ ---
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID")
ALERT_CHAT_ID = os.environ.get("ALERT_CHAT_ID")  # личный чат владельца для тревог; не задан — только печать
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
SEND_AS_VOICE = os.environ.get("SEND_AS_VOICE", "true").strip().lower() in ("1", "true", "yes")
GENERATE_CARD = os.environ.get("GENERATE_CARD", "true").strip().lower() in ("1", "true", "yes")
# Для отладки: принудительно выбрать культуру (ключ из CULTURE_ORDER)
FORCE_CULTURE = os.environ.get("FORCE_CULTURE", "").strip()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
QUOTES_DIR = os.path.join(BASE_DIR, "data", "quotes")
STATE_PATH = slot.STATE_PATH

MIN_WORDS = 5
CAPTION_LIMIT = 1024  # лимит подписи к аудио в Telegram
MESSAGE_LIMIT = 4096  # лимит обычного сообщения в Telegram
MAX_REFUSALS = 3  # столько отказов на досылке части — и неполный пост закрывается с тревогой
# Длины полей ответа модели: вместе с шапкой пост укладывается в MESSAGE_LIMIT
FIELD_LIMITS = {"meaning_en": 200, "context_en": 250, "bridge_en": 250, "text": 500, "word": 50, "ipa": 80}

# Порядок ротации культур (= ключи языков)
# "uz" снят с ротации 13.12 (решение владельца); цитаты и настройки оставлены
CULTURE_ORDER = ["en_gb", "es", "pt_br", "ar", "ru"]

CULTURES = {
    "en_gb": {"flag": "🇬🇧", "lang_name": "British English", "title": "British wisdom", "voice": "en-GB-RyanNeural"},
    "es": {"flag": "🇪🇸", "lang_name": "Spanish (Spain and Latin America)", "title": "Sabiduría hispana", "voice": "es-ES-AlvaroNeural"},
    "pt_br": {"flag": "🇧🇷", "lang_name": "Brazilian Portuguese", "title": "Sabedoria brasileira", "voice": "pt-BR-AntonioNeural"},
    "uz": {"flag": "🇺🇿", "lang_name": "Uzbek (Latin script, with o‘ and g‘)", "title": "O‘zbek donoligi", "voice": "uz-UZ-SardorNeural"},
    "ar": {"flag": "🇸🇦", "lang_name": "Modern Standard Arabic", "title": "حكمة عربية", "voice": "ar-SA-HamedNeural"},
    "ru": {"flag": "🇷🇺", "lang_name": "Russian", "title": "Русская мудрость", "voice": "ru-RU-DmitryNeural"},
}

# Голоса озвучки для отдельных стран (если нет — берётся голос культуры)
VOICE_BY_COUNTRY = {
    "IE": "en-IE-ConnorNeural",
    "MX": "es-MX-JorgeNeural",
    "AR": "es-AR-TomasNeural",
    "CO": "es-CO-GonzaloNeural",
    "CL": "es-CL-LorenzoNeural",
}


# --- УТИЛИТЫ ---
def country_flag(code):
    """Код страны -> эмодзи-флаг. 'ES' -> 🇪🇸, 'GB-SCT' -> 🏴 Шотландия, 'GB-WLS' -> 🏴 Уэльс."""
    code = (code or "").upper()
    if re.fullmatch(r"[A-Z]{2}", code):
        return "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in code)
    if re.fullmatch(r"[A-Z]{2}-[A-Z]{3}", code):
        tags = "".join(chr(0xE0000 + ord(c.lower())) for c in code.replace("-", ""))
        return "\U0001F3F4" + tags + chr(0xE007F)
    return ""


def count_words(text):
    return len(text.split())


def clean_json_response(content):
    """Очищает ответ от markdown-оберток"""
    content = re.sub(r"^```json\s*", "", content, flags=re.MULTILINE)
    content = re.sub(r"^```\s*", "", content, flags=re.MULTILINE)
    content = re.sub(r"\s*```$", "", content, flags=re.MULTILINE)
    return content.strip()


# --- СОСТОЯНИЕ И КОРПУС ---
def default_state():
    return {"next_culture_index": 0, "posted_ids": []}


def load_state(path=STATE_PATH):
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        return default_state()
    if not isinstance(state, dict):
        raise ValueError("state is not a JSON object")
    state.setdefault("next_culture_index", 0)
    state.setdefault("posted_ids", [])
    return state


SLOT_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}")


def _valid_slot(value):
    if not (isinstance(value, str) and SLOT_RE.fullmatch(value)):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%dT%H")
    except ValueError:
        return False
    return True


def parse_iso(value):
    """ISO-время из состояния -> aware datetime или None."""
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def validate_state(state):
    """Бросает ValueError, если состояние повреждено: тогда ничего не отправляем."""
    if not isinstance(state, dict):
        raise ValueError("state is not a JSON object")
    ids = state.get("posted_ids", [])
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        raise ValueError("posted_ids must be a list of strings")
    for key in ("last_slot", "last_words_slot"):
        if state.get(key) is not None and not _valid_slot(state[key]):
            raise ValueError(f"{key} has a bad format: {state[key]!r}")
    idx = state.get("next_culture_index", 0)
    if isinstance(idx, bool) or not isinstance(idx, int) or not 0 <= idx < len(CULTURE_ORDER):
        raise ValueError(f"next_culture_index out of range: {idx!r}")
    for key in ("last_success_at", "last_alert_at"):
        if state.get(key) is not None and parse_iso(state[key]) is None:
            raise ValueError(f"{key} is not an ISO time: {state[key]!r}")
    mark = state.get("words_sending")
    if mark is not None and not (isinstance(mark, dict) and _valid_slot(mark.get("slot"))
                                 and type(mark.get("next_lang_index")) is int):
        raise ValueError("words_sending record is malformed")
    pending = state.get("pending")
    if pending is not None:
        pidx = pending.get("culture_index") if isinstance(pending, dict) else None
        if (not isinstance(pending, dict) or not isinstance(pending.get("quote_id"), str) or not _valid_slot(pending.get("slot"))
                or isinstance(pidx, bool) or not isinstance(pidx, int) or not 0 <= pidx < len(CULTURE_ORDER)
                or not isinstance(pending.get("parts"), dict) or not isinstance(pending.get("message"), str)
                or not isinstance(pending.get("plan"), list) or type(pending.get("attempts", 0)) is not int
                or pending.get("sending") not in (None, "video", "photo", "text", "audio")):
            raise ValueError("pending record is malformed")


def load_valid_state():
    state = load_state()
    validate_state(state)
    return state


def alert(text):
    """Сообщение владельцу (ALERT_CHAT_ID). Не бросает: нет чата или сбой отправки — только печать."""
    print(f"ALERT: {text}")
    if DRY_RUN or not ALERT_CHAT_ID or not TG_BOT_TOKEN:
        return
    try:
        tg.call(TG_BOT_TOKEN, "sendMessage", timeout=30, data={"chat_id": ALERT_CHAT_ID, "text": text[:MESSAGE_LIMIT]})
    except Exception as e:
        print(f"Alert not delivered: {e}")


def state_error(e):
    print(f"ERROR: corrupt state, nothing sent: {e}")
    alert(f"polyglot-bot: state is corrupt, nothing sent. {e}")
    return 1


def state_write_error(e):
    print(f"ERROR: cannot write state: {e}")
    alert(f"polyglot-bot: cannot write state, posting stopped until it is fixed. {e}")
    return 1


def save_state(state, path=STATE_PATH):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())  # отметка «отправляю» должна пережить перезагрузку
    os.replace(tmp, path)


def load_quotes(culture, quotes_dir=QUOTES_DIR):
    with open(os.path.join(quotes_dir, f"{culture}.json"), encoding="utf-8") as f:
        return json.load(f)


def pick_quote(culture, state, quotes_dir=QUOTES_DIR):
    """Случайная неопубликованная цитата культуры. Когда все использованы — круг начинается заново."""
    quotes = [q for q in load_quotes(culture, quotes_dir) if count_words(q["text"]) >= MIN_WORDS]
    if not quotes:
        raise RuntimeError(f"No valid quotes for culture {culture}")
    posted = set(state["posted_ids"])
    fresh = [q for q in quotes if q["id"] not in posted]
    if not fresh:
        print(f"WARNING: all quotes of '{culture}' were used, starting a new cycle.")
        ids = {q["id"] for q in quotes}
        state["posted_ids"] = [i for i in state["posted_ids"] if i not in ids]
        fresh = quotes
    return random.choice(fresh)


# --- ПЕРЕВОД ---
def build_prompt(quote, culture):
    all_langs = "\n".join(f'- "{k}": {CULTURES[k]["lang_name"]}' for k in CULTURE_ORDER)
    source = f', from "{quote["source"]}"' if quote.get("source") else ""
    return f"""You are a literary translator of famous quotations and a language teacher.

Original ({CULTURES[culture]["lang_name"]}), by {quote["author_en"]}{source}:
\"\"\"{quote["text"]}\"\"\"

Step 1. Pick ONE of the most difficult / sophisticated words of the ORIGINAL quotation (a content word, not a function word).
Step 2. Explain its meaning in simple English (max 12 words).
Step 3. Context: In 1 concise sentence in simple English (max 15 words), explain the historical, cultural, or literary context of this quotation or author.
Step 4. Language bridge: In 1 concise sentence in simple English (max 20 words), highlight an interesting linguistic connection, etymology, cognate, or comparison between the picked word/concept and another language in the set (e.g. shared Latin roots between en/es/pt, Arabic-Uzbek ties, or false friends).
Step 5. Translate the quotation into every language except the original one, and choose in each translation the word that corresponds to the picked word.

Languages:
{all_langs}

Rules:
- Keep the meaning, tone and rhythm; translate literarily, not word by word.
- If a well-known published translation exists, prefer it.
- British English: British spelling (colour, realise).
- Brazilian Portuguese: Brazilian norm and vocabulary.
- Uzbek: Latin script, with o‘ and g‘.
- Arabic: Modern Standard Arabic, no diacritics.
- Translate only the quotation itself, without the author or quotation marks.
- In EVERY text, wrap the picked word (or its equivalent) in {{{{double curly braces}}}}. This is required for every language, including Arabic.
- For the original language, "text" is the original quotation copied EXACTLY, only with the word wrapped in braces.
- For each language give "word" (the word in its dictionary/inflected form as used in the text) and "ipa" (its IPA transcription in slashes, e.g. /ˈkɒntəmpleɪt/).

Answer with strictly valid JSON:
{{"meaning_en": "...", "context_en": "...", "bridge_en": "...", "languages": {{"<lang key>": {{"word": "...", "ipa": "/.../", "text": "... {{{{word}}}} ..."}}, ...}}}}
The "languages" object must contain exactly these keys: {json.dumps(CULTURE_ORDER)}."""


def _plain(value):
    """Строка без фигурных скобок: выделение нужно только в текстах цитаты."""
    return re.sub(r"[{}]+", "", str(value or "")).strip()


def _text_field(value, name, required=True):
    """Строка из ответа модели; не-строки (null, числа, списки) отвергаем."""
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value


def _bounded(value, name, limit_key):
    if len(value) > FIELD_LIMITS[limit_key]:
        raise ValueError(f"{name} is longer than {FIELD_LIMITS[limit_key]} characters")
    return value


# Переводы, которые обязаны быть в своей письменности: (первая, последняя) буквы блока Unicode
SCRIPTS = {"ar": ("\u0600", "\u06ff"), "ru": ("\u0400", "\u04ff")}


def _check_translations(languages, original):
    """Модель не должна класть один и тот же (английский) текст под все флаги."""
    seen = {}
    for key, item in languages.items():
        plain = re.sub(r"[{}]+", "", item["text"]).strip().casefold()
        if plain in seen:
            raise ValueError(f"same text for {seen[plain]} and {key}")
        seen[plain] = key
        if key == original or key not in SCRIPTS:
            continue
        first, last = SCRIPTS[key]
        letters = [c for c in plain if c.isalpha()]
        if not letters or sum(first <= c <= last for c in letters) < len(letters) / 2:
            raise ValueError(f"text for {key} is not in its script")


def _braces_balanced(text):
    return not re.search(r"[{}]", re.sub(r"\{\{[^{}]*\}\}", "", text))


def parse_lesson(data, quote, culture):
    """Проверяет ответ модели. Возвращает {"meaning_en": str, "context_en": str, "bridge_en": str, "languages": {key: {word, ipa, text}}}."""
    if not isinstance(data, dict):
        raise ValueError("lesson is not an object")
    meaning = _plain(_text_field(data.get("meaning_en"), "meaning_en"))
    if not meaning:
        raise ValueError("missing meaning_en")
    context_en = _plain(_text_field(data.get("context_en") or data.get("context"), "context_en", required=False))
    bridge_en = _plain(_text_field(data.get("bridge_en") or data.get("bridge"), "bridge_en", required=False))
    for name, value in (("meaning_en", meaning), ("context_en", context_en), ("bridge_en", bridge_en)):
        _bounded(value, name, name)
    languages = data.get("languages") or {}
    if not isinstance(languages, dict):
        raise ValueError("languages must be an object")
    result = {}
    for key in CULTURE_ORDER:
        item = languages.get(key) or {}
        if not isinstance(item, dict):
            raise ValueError(f"bad entry for {key}")
        text = _text_field(item.get("text"), f"text for {key}").strip()
        if not text:
            raise ValueError(f"missing text for {key}")
        if not _braces_balanced(text):
            raise ValueError(f"unbalanced braces in text for {key}")
        ipa = _text_field(item.get("ipa", ""), f"ipa for {key}").strip()
        if re.search(r"[{}\[\]]", ipa):
            raise ValueError(f"braces or brackets in ipa for {key}")
        word = _text_field(item.get("word", ""), f"word for {key}")
        if key == culture and re.sub(r"\{+|\}+", "", text).strip() != quote["text"].strip():
            text = quote["text"]  # модель исказила оригинал — берём как есть, без выделения
        if key != culture:  # оригинал берётся из корпуса, его длину проверяют тесты корпуса
            _bounded(text, f"text for {key}", "text")
        result[key] = {"word": _bounded(_plain(word), f"word for {key}", "word"),
                       "ipa": _bounded(ipa, f"ipa for {key}", "ipa"), "text": text}
    if not result[culture]["word"]:
        raise ValueError("missing word for original language")
    _check_translations(result, culture)
    return {
        "meaning_en": meaning,
        "context_en": context_en,
        "bridge_en": bridge_en,
        "languages": result,
    }


def translate_quote(quote, culture, retries=2):
    """Переводит цитату, выбирает сложное слово и его эквиваленты. См. parse_lesson."""
    prompt = build_prompt(quote, culture)
    last_error = None
    for attempt in range(retries + 1):
        try:
            data = llm.complete_json_chain(prompt, temperature=0.3,
                                           validate=lambda d: parse_lesson(d, quote, culture))
            return parse_lesson(data, quote, culture)
        except llm.LlmError as e:
            last_error = e
            print(f"Translation attempt {attempt + 1} failed: {e}")
            break  # цепочка уже исчерпала провайдеров и повторы
        except Exception as e:
            last_error = e
            print(f"Translation attempt {attempt + 1} failed: {e}")
    raise RuntimeError(f"Translation failed: {last_error}")


# --- ОЗВУЧКА ---
def add_audio_metadata(filename, quote, culture):
    """Вшивает ID3-теги в аудиофайл (автор, название цитаты, альбом). Ошибка не фатальна."""
    try:
        from mutagen.id3 import ID3, TIT2, TPE1, TALB, COMM, ID3NoHeaderError
        try:
            tags = ID3(filename)
        except ID3NoHeaderError:
            tags = ID3()
        title = quote.get("source") or quote["text"][:60]
        artist = quote["author"]
        if quote.get("author_en") and quote["author_en"] != quote["author"]:
            artist += f" ({quote['author_en']})"
        info = CULTURES.get(culture, {})
        album = f"Polyglot Wisdom • {info.get('title', 'Quotes')}"

        tags["TIT2"] = TIT2(encoding=3, text=title)
        tags["TPE1"] = TPE1(encoding=3, text=artist)
        tags["TALB"] = TALB(encoding=3, text=album)
        tags["COMM"] = COMM(encoding=3, lang="eng", desc="Quote", text=quote["text"])
        tags.save(filename)
        print(f"Audio metadata added: {artist} — {title}")
    except Exception as e:
        print(f"Audio metadata error (skipped): {e}")


def generate_audio(quote_or_text, culture=None, voice=None, filename="quote.mp3"):
    """Генерирует аудиофайл с помощью бесплатного edge-tts и добавляет ID3-метаданные. Ошибка не фатальна."""
    if isinstance(quote_or_text, dict):
        text = quote_or_text["text"]
        quote = quote_or_text
    else:
        text = quote_or_text
        quote = None
        if voice is None and culture is not None and not isinstance(culture, dict):
            voice = culture
            culture = None

    clean_text = re.sub(r"\{+|\}+|\*+|<[^>]+>", "", text)
    command = ["edge-tts", "--voice", voice, "--text", clean_text, "--write-media", filename]
    try:
        subprocess.run(command, check=True, timeout=120)
        if quote and culture:
            add_audio_metadata(filename, quote, culture)
        return filename
    except Exception as e:
        print(f"Audio generation error: {e}")
        return None


def get_ffmpeg_exe():
    """Возвращает путь к ffmpeg (системный или из пакета imageio-ffmpeg)."""
    import shutil
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def generate_video_card(card_path, audio_path, output_path="quote_video.mp4"):
    """Склеивает статичную карточку и озвучку в MP4-ролик с помощью ffmpeg. Ошибка не фатальна."""
    if not (card_path and audio_path and os.path.exists(card_path) and os.path.exists(audio_path)):
        return None
    command = [
        get_ffmpeg_exe(), "-y",
        "-loop", "1",
        "-framerate", "2",
        "-i", card_path,
        "-i", audio_path,
        "-c:v", "libx264",
        "-tune", "stillimage",
        "-c:a", "aac",
        "-b:a", "128k",
        "-pix_fmt", "yuv420p",
        "-shortest",
        "-movflags", "+faststart",
        output_path,
    ]
    try:
        subprocess.run(command, check=True, timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        print(f"Video card generated: {output_path}")
        return output_path
    except Exception as e:
        print(f"Video generation error (skipped): {e}")
        return None



def visible_length(html_text):
    """Длина видимого текста в UTF-16 code units после снятия HTML-тегов (лимит Telegram)."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", html_text))
    return len(plain.encode("utf-16-le")) // 2


def compact_for_caption(message, limit=CAPTION_LIMIT):
    """Ужимает текст подписи до лимита Telegram (1024), чтобы медиа и текст уходили одним сообщением."""
    if visible_length(message) <= limit:
        return message
    for pattern in (
        r"\n\u200e?━+",
        r"\n\n<blockquote>.*?</blockquote>",
        r"\n<i>[^<]*?</i>",
        r"\n\u200e?📖 <i>.*?</i>",
        r"\n\u200e?🌉 <i>.*?</i>",
    ):
        message = re.sub(pattern, "", message, count=1)
        if visible_length(message) <= limit:
            return message
    return message


# --- ФОРМАТ СООБЩЕНИЯ ---
def rtl(text):
    """Оборачивает в RLM-маркеры, чтобы арабский не «ломал» соседние строки."""
    return f"\u200f{text}\u200f"


def make_bold(escaped_text):
    """{{слово}} -> <b>слово</b> (текст уже экранирован)."""
    return re.sub(r"\{+(.*?)\}+", r"<b>\1</b>", escaped_text)


def format_message(quote, culture, lesson):
    info = CULTURES[culture]
    country = country_flag(quote.get("country")) or info["flag"]
    is_ar = culture == "ar"
    langs = lesson["languages"]

    title = html.escape(info["title"])
    text = make_bold(html.escape(langs[culture]["text"]))
    author = html.escape(quote["author"])
    author_en = html.escape(quote.get("author_en", ""))
    source = html.escape(quote.get("source", ""))

    author_line = f"— <b>{author}</b>"
    if author_en and author_en != author:
        author_line += f" ({author_en})"

    head = f"{country} <b>{title}</b>"
    body = f"<blockquote>{text}</blockquote>"
    if is_ar:
        head, body, author_line = rtl(head), f"<blockquote>{rtl(text)}</blockquote>", rtl(author_line)

    lines = [head, "", body, author_line]
    if source:
        lines.append(f"<i>{source}</i>")

    context_en = html.escape(lesson.get("context_en") or lesson.get("context") or "").strip()
    if context_en:
        lines.append(f"📖 <i>{context_en}</i>")

    word = html.escape(langs[culture]["word"])
    ipa = html.escape(langs[culture]["ipa"])
    word_line = f"✨ <b>{word}</b>" + (f" {ipa}" if ipa else "")
    word_line = f"{word_line} — {html.escape(lesson['meaning_en'])}"
    separator = "━━━━━━━━━━━━━━━━━━"
    if is_ar:
        # арабское слово в начале строки делает абзац RTL и перемешивает IPA/перевод;
        # LRM в начале принудительно задаёт LTR-абзац
        word_line, separator = f"\u200e{word_line}", f"\u200e{separator}"
    lines += ["", word_line]

    bridge_en = html.escape(lesson.get("bridge_en") or lesson.get("bridge") or "").strip()
    if bridge_en:
        bridge_line = f"🌉 <i>{bridge_en}</i>"
        if is_ar:
            bridge_line = f"\u200e{bridge_line}"
        lines.append(bridge_line)

    lines.append(separator)

    for key in CULTURE_ORDER:
        if key == culture:
            continue
        item = langs[key]
        line = make_bold(html.escape(item["text"]))
        if key == "ar":
            line = rtl(line)
        ipa = html.escape(item["ipa"])
        prefix = f"{ipa} " if ipa else ""
        lines.append(f"{CULTURES[key]['flag']} {prefix}{line}")
    return "\n".join(lines)


# --- ОТПРАВКА ---
UNKNOWN = "unknown"  # исход отправки неизвестен: запрос мог дойти до Telegram


def _text_body(message):
    """Поля sendMessage в пределах MESSAGE_LIMIT. HTML по сырой строке не режем: разорванный тег Telegram отклоняет."""
    fitted = compact_for_caption(message, MESSAGE_LIMIT)
    if visible_length(fitted) <= MESSAGE_LIMIT:
        return {"text": fitted, "parse_mode": "HTML"}
    plain = html.unescape(re.sub(r"<[^>]+>", "", message))
    return {"text": plain.encode("utf-16-le")[: MESSAGE_LIMIT * 2].decode("utf-16-le", "ignore")}


def _plan(has_video, has_card, has_audio, fits_caption):
    """Части поста по порядку: video/photo/text/audio. По ним продолжаем после частичной отправки."""
    if has_video:
        return ["video"] if fits_caption else ["video", "text"]
    if has_card:
        return (["photo"] if fits_caption else ["photo", "text"]) + (["audio"] if has_audio else [])
    if has_audio and fits_caption:
        return ["audio"]
    return ["text"] + (["audio"] if has_audio else [])


def send_telegram(message, audio_path=None, card_path=None, video_path=None, quote=None, pending=None, save=None):
    """Отправляет пост по частям. True — доставлен, False — известный сбой, UNKNOWN — исход неизвестен.

    pending["parts"] — уже доставленные части {имя: message_id}; после каждой успешной вызывается save(),
    а повторный вызов с тем же pending досылает только недостающее (pending["plan"] фиксирует состав частей).
    До вызова Telegram save() записывает pending["sending"] = имя части; не записалось — вызова не будет.
    Отметка снимается, только когда исход известен.
    """
    if pending is None:
        pending = {}
    parts = pending.setdefault("parts", {})

    def call(method, **kwargs):
        return tg.call(TG_BOT_TOKEN, method, **kwargs)

    has_video = bool(video_path and os.path.exists(video_path))
    has_audio = bool(audio_path and os.path.exists(audio_path))
    has_card = bool(card_path and os.path.exists(card_path))
    caption_msg = compact_for_caption(message) if (has_video or has_card) else message
    fits_caption = visible_length(caption_msg) <= CAPTION_LIMIT
    if not pending.get("plan"):
        pending["plan"] = _plan(has_video, has_card, has_audio, fits_caption)
    plan = pending["plan"]
    caption_first = "text" not in plan  # подпись к видео/фото — если отдельного текстового сообщения нет

    title = quote.get("source") if quote else None
    performer = quote.get("author") if quote else None

    def send_part(name, root):
        if name == "video":
            data = {"chat_id": TG_CHAT_ID, "width": 1080, "height": 1350, "supports_streaming": "true"}
            if caption_first:
                data.update(caption=caption_msg, parse_mode="HTML")
            with open(video_path, "rb") as f:
                res = call("sendVideo", data=data, files={"video": f})
            print("Telegram video card sent" + (" with caption in a single message." if caption_first else "."))
        elif name == "photo":
            data = {"chat_id": TG_CHAT_ID}
            if caption_first:
                data.update(caption=caption_msg, parse_mode="HTML")
            with open(card_path, "rb") as f:
                res = call("sendPhoto", data=data, files={"photo": f})
            print("Telegram photo sent.")
        elif name == "text":
            body = {"chat_id": TG_CHAT_ID, **_text_body(message)}
            if root:
                # начало поста могли удалить из канала — тогда шлём без ответа, а не получаем отказ навсегда
                body.update(reply_to_message_id=root, allow_sending_without_reply=True)
            res = call("sendMessage", json=body)
            print("Telegram text message sent.")
        else:
            data = {"chat_id": TG_CHAT_ID}
            if plan[0] == "audio":
                data.update(caption=message, parse_mode="HTML")
            if not SEND_AS_VOICE:
                if title:
                    data["title"] = title
                if performer:
                    data["performer"] = performer
            if root:
                data.update(reply_to_message_id=root, allow_sending_without_reply="true")
            method, field = ("sendVoice", "voice") if SEND_AS_VOICE else ("sendAudio", "audio")
            with open(audio_path, "rb") as f:
                res = call(method, data=data, files={field: f})
            print("Telegram audio sent.")
        return res.get("message_id") if isinstance(res, dict) else None

    root = None
    for name in plan:
        if name in parts:
            if name != "audio":
                root = parts[name]
            continue
        if name == "audio" and not has_audio:
            continue  # при досылке звук не восстановился — он необязателен
        optional = name == "audio" and plan[0] != "audio"
        pending["sending"] = name
        if save:
            save()
        try:
            mid = send_part(name, root)
        except tg.TelegramUnknown as e:
            print(f"Telegram Error: {e}")
            if optional:
                pending.pop("sending")
                continue
            return UNKNOWN  # отметка "sending" остаётся: пока слот не закрыт, часть не повторяется
        except Exception as e:
            print(f"Telegram {'Audio ' if optional else ''}Error: {e}")
            pending.pop("sending")
            if optional:
                continue
            if parts and isinstance(e, tg.TelegramError) and e.status == 400:  # отклоняется само содержимое
                pending["attempts"] = pending.get("attempts", 0) + 1
            if save:
                save()
            return False
        pending.pop("sending")
        parts[name] = mid
        if save:
            save()
        if name != "audio":
            root = mid
    return True


def _commit(state, pending, delivered=True):
    """Слот закрыт: цитата учтена, ротация сдвинута, pending снят — одной атомарной записью."""
    state.setdefault("posted_ids", []).append(pending["quote_id"])
    state["last_slot"] = pending["slot"]
    state["next_culture_index"] = (pending["culture_index"] + 1) % len(CULTURE_ORDER)
    state.pop("pending", None)
    if delivered:
        state["last_success_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    save_state(state)


def _deliver(state, pending, message, quote, **files):
    def save():
        state["pending"] = pending
        save_state(state)

    try:
        result = send_telegram(message, quote=quote, pending=pending, save=save, **files)
        if result == UNKNOWN:
            _close_unknown(state, pending)
            return 0
        if not result and pending.get("attempts", 0) >= MAX_REFUSALS:
            alert(f"polyglot-bot: Telegram refused the rest of the post {pending['quote_id']} (slot {pending['slot']}) "
                  f"{MAX_REFUSALS} times; the post stays incomplete, slot closed.")
            _commit(state, pending, delivered=False)
            return 1
        if not result:
            if pending["parts"]:
                print("Failed to send to Telegram; delivered parts are saved, the rest is retried next run.")
            else:  # ничего не ушло: следующий запуск начнёт заново
                state.pop("pending", None)
                save_state(state)
                print("Failed to send to Telegram; nothing was posted.")
            return 1
        _commit(state, pending)
    except OSError as e:  # ошибки отправки перехвачены внутри send_telegram: здесь только запись состояния
        return state_write_error(e)
    print("Workflow completed successfully!")
    return 0


def _close_unknown(state, pending):
    alert(f"polyglot-bot: Telegram result unknown for quote {pending['quote_id']} (slot {pending['slot']}); "
          "slot marked done, not retried. Check the channel for a missing or duplicated post.")
    _commit(state, pending, delivered=False)


def _resume(state, pending):
    """Досылает недостающие части ранее начатого поста (тот же текст, та же цитата)."""
    sending = pending.get("sending")
    if sending and sending not in pending["parts"]:  # прошлый запуск оборвался посреди отправки
        try:
            _close_unknown(state, pending)
        except OSError as e:
            return state_write_error(e)
        return 0
    culture = CULTURE_ORDER[pending["culture_index"]]
    print(f"Resuming pending post {pending['quote_id']}, delivered: {sorted(pending['parts'])}")
    quote = next((q for q in load_quotes(culture) if q["id"] == pending["quote_id"]), None)
    audio_path = None
    if quote and "audio" in pending["plan"] and "audio" not in pending["parts"]:
        audio_path = generate_audio(quote, culture, VOICE_BY_COUNTRY.get(quote.get("country", ""), CULTURES[culture]["voice"]))
    return _deliver(state, pending, pending["message"], quote, audio_path=audio_path)


# --- ТОЧКА ВХОДА ---
def main():
    try:
        state = load_valid_state()
    except ValueError as e:
        return state_error(e)
    pending = state.get("pending")
    if pending and not DRY_RUN:
        if pending["parts"] or pending.get("sending"):
            return _resume(state, pending)
        state.pop("pending")  # запись осталась, но ни одна часть не отправлялась
    index = state["next_culture_index"] % len(CULTURE_ORDER)
    culture = (FORCE_CULTURE if DRY_RUN and FORCE_CULTURE else CULTURE_ORDER[index])
    if culture not in CULTURES:
        print(f"Unknown culture: {culture}")
        return 1
    print(f"Culture: {culture} (dry run: {DRY_RUN})")

    quote = pick_quote(culture, state)
    lesson = translate_quote(quote, culture)
    message = format_message(quote, culture, lesson)

    card_path = None
    if GENERATE_CARD:
        try:
            card_path = card.generate_card(quote, culture, lesson, output_path="quote_card.png")
        except Exception as e:
            print(f"Card generation error (skipped): {e}")

    if DRY_RUN:
        print(message)
        if card_path:
            print(f"Dry run: card generated at {card_path}")
        print("Dry run: nothing sent, state unchanged.")
        return 0

    voice = VOICE_BY_COUNTRY.get(quote.get("country", ""), CULTURES[culture]["voice"])
    audio_path = generate_audio(quote, culture, voice)
    video_path = generate_video_card(card_path, audio_path)

    pending = {"slot": slot.quote_slot(state.get("last_slot")) or slot.current_slot(), "quote_id": quote["id"],
               "culture_index": index, "message": message, "plan": None, "parts": {}}
    return _deliver(state, pending, message, quote, audio_path=audio_path, card_path=card_path, video_path=video_path)


if __name__ == "__main__":
    sys.exit(main())
