# -*- coding: utf-8 -*-
"""NaviMusicBot: Telegram video/link downloader + Shazam song recognition.

Requires: aiogram 3, python-dotenv, shazamio, yt-dlp[default], FFmpeg.
For YouTube on recent yt-dlp, install Deno >=2.3 or Node.js >=22.

Put BOT_TOKEN=... in .env in the same folder. NEVER paste the token into code.
"""

import asyncio
from difflib import SequenceMatcher
import unicodedata
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

import yt_dlp
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from dotenv import load_dotenv
from shazamio import Shazam
from aiohttp import web


BASE_DIR = Path(__file__).resolve().parent
BOT_VERSION = "RENDER_2026_11_28_V6_FUZZY_MULTILINGUAL"
load_dotenv(BASE_DIR / ".env")
TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not TOKEN:
    raise SystemExit("Нет BOT_TOKEN. Укажите его в Render Environment или локальном файле .env")

LOG_FILE = BASE_DIR / "navibot_debug.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.StreamHandler()],
)
log = logging.getLogger("navimusic")
try:
    from logging.handlers import RotatingFileHandler

    fh = RotatingFileHandler(LOG_FILE, maxBytes=800_000, backupCount=2, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
    logging.getLogger().addHandler(fh)
except OSError:
    log.warning("Не могу открыть log-файл; сообщения будут в консоли")

bot = Bot(token=TOKEN)
dp = Dispatcher()
WORKERS = asyncio.Semaphore(3)
MAX_UPLOAD_BYTES = 49 * 1024 * 1024  # public Telegram Bot API send-video upload limit ~50 MB
MAX_TG_DOWNLOAD_BYTES = 20 * 1024 * 1024  # public Telegram Bot API getFile limit
CACHE_TTL = 3600
CACHE = {}
ALLOWED_DOMAINS = (
    "youtube.com", "youtu.be", "instagram.com", "tiktok.com",
    "facebook.com", "fb.watch", "twitter.com", "x.com", "vimeo.com",
    "pinterest.com", "pin.it", "threads.net", "reddit.com", "redd.it",
)
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


@lru_cache(maxsize=1)
def ffmpeg_executable():
    """Return a REAL ffmpeg executable, never the containing directory."""
    custom = os.getenv("FFMPEG_PATH", "").strip().strip('"')
    candidates = [custom] if custom else []
    candidates += [
        shutil.which("ffmpeg"),
        r"D:\IT\ffmpeg\ffmpeg-9.0.2-essentials_build\bin\ffmpeg.exe",
        BASE_DIR / "ffmpeg.exe",
        BASE_DIR / "ffmpeg" / "bin" / "ffmpeg.exe",
    ]
    for candidate in candidates:
        if not candidate:
            continue
        p = Path(candidate)
        if p.is_dir():
            p = p / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if p.is_file():
            return str(p)
    return None


@lru_cache(maxsize=1)
def instagram_cookiefile():
    """Optional local Instagram cookies, provided by the owner (never mandatory)."""
    custom = os.getenv("INSTAGRAM_COOKIES_FILE", "").strip().strip('"')
    path = Path(custom) if custom else BASE_DIR / "instagram_cookies.txt"
    return str(path) if path.is_file() else None


def temp_workspace():
    """OS-managed writable temporary folder; unique for each message."""
    return tempfile.TemporaryDirectory(prefix="navimusic_")


def url_from_text(text):
    m = URL_RE.search(text or "")
    if not m:
        return None
    url = m.group(0).rstrip(".,;!)]}")
    try:
        split = urlsplit(url)
        host = (split.hostname or "").lower()
        if split.scheme not in ("http", "https"):
            return None
        if any(host == x or host.endswith("." + x) for x in ALLOWED_DOMAINS):
            return url
    except ValueError:
        pass
    return None


def is_instagram_url(url):
    """Return True only for Instagram hosts (including subdomains)."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host == "instagram.com" or host.endswith(".instagram.com")


def normalize_download_url(url):
    """Remove Instagram share/tracking parameters without changing the post ID.

    Example: /reel/ABC/?exln=... -> /reel/ABC/
    Other URLs, including all YouTube links, are kept unchanged.
    """
    if not is_instagram_url(url):
        return url
    parts = urlsplit(url)
    m = re.fullmatch(r"/(reel|p|tv)/([A-Za-z0-9_-]+)/?", parts.path)
    if not m:
        return url
    return f"https://www.instagram.com/{m.group(1)}/{m.group(2)}/"


def is_full_youtube_video(url):
    """A normal YouTube watch/live link contains the audio we can export directly.

    Shorts are deliberately excluded: their audio is often only a song snippet,
    so those should still use Shazam to identify the full recording.
    """
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        path = parts.path.rstrip("/")
        if host == "youtu.be":
            return bool(path and path != "/")
        if host == "youtube.com" or host.endswith(".youtube.com"):
            return path == "/watch" or path.startswith("/live/")
    except ValueError:
        pass
    return False


def cache_put(value):
    now = time.time()
    for key, item in list(CACHE.items()):
        if now - item["created"] > CACHE_TTL:
            del CACHE[key]
    if len(CACHE) > 300:
        CACHE.clear()
    key = uuid.uuid4().hex[:10]
    CACHE[key] = {"created": now, **value}
    return key


def cache_get(key):
    item = CACHE.get(key)
    if item and time.time() - item["created"] < CACHE_TTL:
        return item
    CACHE.pop(key, None)
    return None


class DownloadLog:
    def debug(self, msg):
        pass

    def warning(self, msg):
        log.warning("yt-dlp: %s", msg)

    def error(self, msg):
        log.error("yt-dlp: %s", msg)


def ytdlp_opts(folder, audio=False):
    ffmpeg = ffmpeg_executable()
    options = {
        "outtmpl": str(Path(folder) / "source.%(ext)s"),
        "format": (
            "bestaudio/best" if audio else
            ("bv*[height<=720][ext=mp4]+ba[ext=m4a]/"
             "b[height<=720][ext=mp4]/"
             "bv*[height<=720]+ba/b[height<=720]/best")
        ),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "logger": DownloadLog(),
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 25,
        "windowsfilenames": True,
        # Deno enabled by default in yt-dlp, Node enabled if installed.
        "js_runtimes": {"deno": {}, "node": {}},
        "max_filesize": 150 * 1024 * 1024,
    }
    if ffmpeg:
        options["ffmpeg_location"] = ffmpeg
        if not audio:
            options["merge_output_format"] = "mp4"
    if audio:
        if not ffmpeg:
            raise RuntimeError("Для MP3 нужен FFmpeg (ffmpeg.exe).")
        options["postprocessors"] = [{
            "key": "FFmpegExtractAudio", "preferredcodec": "mp3",
            "preferredquality": "160",
        }]
    return options


def _find_media_file(folder, audio):
    desired = (".mp3",) if audio else (".mp4", ".webm", ".mkv", ".mov", ".m4v")
    candidates = [
        p for p in Path(folder).glob("source.*")
        if p.is_file() and p.suffix.lower() in desired
    ]
    if not candidates:
        # Fallback if yt-dlp returned a different audio container
        candidates = [
            p for p in Path(folder).glob("source.*")
            if p.is_file() and p.suffix.lower() in (".m4a", ".aac", ".opus", ".ogg", ".mp3")
        ]
    if not candidates:
        raise RuntimeError("yt-dlp завершил загрузку, но медиафайл не найден")
    return max(candidates, key=lambda p: p.stat().st_mtime)


def download_from_url(url, folder, audio=False):
    """Blocking: run only in asyncio.to_thread()."""
    safe_url = normalize_download_url(url)
    options = ytdlp_opts(folder, audio=audio)
    if is_instagram_url(safe_url):
        # Reels usually carry video + audio in one MP4. Prefer that instead of
        # downloading separate tracks and asking FFmpeg to merge them.
        if not audio:
            options["format"] = "best[ext=mp4]/best"
        cookiefile = instagram_cookiefile()
        if cookiefile:
            options["cookiefile"] = cookiefile
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(safe_url, download=True)
    if not info:
        raise RuntimeError("Нет данных о видео; возможно, оно закрыто")
    if info.get("_type") == "playlist":
        raise RuntimeError("Ссылки на плейлисты не поддерживаются")
    path = _find_media_file(folder, audio)
    return path, str(info.get("title") or "Видео")


def cut_audio_sample(source, folder):
    """Create 12-second mono WAV for music fingerprinting."""
    ffmpeg = ffmpeg_executable()
    if not ffmpeg:
        raise RuntimeError(
            "FFmpeg не найден. Установите FFmpeg или укажите FFMPEG_PATH в .env"
        )
    target = Path(folder) / "sample.wav"
    process = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
         "-t", "12", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(target)],
        capture_output=True, text=True, timeout=100,
    )
    if process.returncode != 0 or not target.exists():
        detail = (process.stderr or process.stdout or "нет аудиодорожки")[-500:]
        raise RuntimeError("Не получилось извлечь звук: " + detail)
    return target


def extract_mp3_from_video(source, folder):
    """Save the complete audio track of an ALREADY DOWNLOADED video as MP3."""
    ffmpeg = ffmpeg_executable()
    if not ffmpeg:
        raise RuntimeError("FFmpeg не найден — MP3 из видео создать нельзя")
    target = Path(folder) / "youtube_audio.mp3"
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
         "-vn", "-map", "0:a:0", "-c:a", "libmp3lame", "-b:a", "160k", str(target)],
        capture_output=True, text=True, timeout=240,
    )
    if proc.returncode or not target.is_file() or target.stat().st_size == 0:
        raise RuntimeError("Не получилось извлечь MP3: " + (proc.stderr or "нет аудио")[-350:])
    return target


async def recognize_track(sample):
    # Current ShazamIO implements async context manager for correct HTTP cleanup.
    async with Shazam() as shazam:
        result = await shazam.recognize(str(sample))
    track = result.get("track") if isinstance(result, dict) else None
    if not track:
        return None
    return {"artist": str(track.get("subtitle") or "Неизвестный"),
            "title": str(track.get("title") or "Без названия")}


# Words that strongly indicate non-music content. Filtering is deliberately
# conservative: a song can be called "Serial", "Film", etc.
NON_MUSIC_PATTERNS = [
    r"\b(?:serial|series|episode|season|epizod|qism|qismi|qismlar|mavsum)\b",
    r"\b(?:сериал|серия|серии|сезон|эпизод|қисм|кисм)\b",
    r"\b(?:audiobook|audio book|kitob|darslik|lesson|lecture|podcast|interview)\b",
    r"\b(?:аудиокнига|аудио\s*китоб|китоб|урок|лекция|интервью)\b",
    r"\b(?:sinf|adabiyot|литература|classroom|tutorial|review|обзор)\b",
    r"\b(?:birthday|happy birthday|tug.ilgan kun|с дн.м рождения)\b",
]
MUSIC_WORDS = (
    "official music video", "official audio", "music video",
    "official video", "official lyric", "lyrics", "audio",
    "music", "qo'shiq", "qoshiq", "клип", "песня", "трек",
)
NON_MUSIC_RE = [re.compile(p, re.IGNORECASE) for p in NON_MUSIC_PATTERNS]


# Transliterate Cyrillic to Latin so both "сантиз" and "Santiz" match.
# This is for search only: artist and track titles are kept unchanged in results.
CYR_TO_LAT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    # A few common non-Russian Cyrillic letters used for Uzbek queries.
    "ў": "o", "қ": "q", "ғ": "g", "ҳ": "h", "і": "i", "ї": "yi", "є": "ye",
}

COMMON_SEARCH_TYPOS = {
    # One example; other spelling errors are found by approximate matching.
    "воробская": "воровская",
    "дарога": "дорога",
    "дароге": "дороге",
    "дарогу": "дорогу",
}


def _latinize(value):
    value = unicodedata.normalize("NFKD", (value or "").casefold().replace("ё", "е"))
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    return "".join(CYR_TO_LAT.get(char, char) for char in value)


def _search_words(value):
    """Compare Russian and Latin spelling using one phonetic alphabet."""
    return re.findall(r"[^\W_]+", _latinize(value), flags=re.UNICODE)


def _correct_query_spelling(query):
    parts = re.split(r"(\W+)", query or "", flags=re.UNICODE)
    return "".join(COMMON_SEARCH_TYPOS.get(part.casefold().replace("ё", "е"), part)
                   for part in parts)


def _word_similarity(requested, actual):
    """Exact matches first; forgive small typos in words with 5+ characters."""
    if requested == actual:
        return 1.0
    length = min(len(requested), len(actual))
    if length < 5 or abs(len(requested) - len(actual)) > 2:
        return 0.0
    ratio = SequenceMatcher(None, requested, actual).ratio()
    threshold = 0.82 if length < 8 else 0.78
    return ratio if ratio >= threshold else 0.0


def _music_score(title, query, artist=""):
    title_lower = (title or "").casefold()
    query_words = _search_words(_correct_query_spelling(query))
    title_words = _search_words(" ".join([title or "", artist or ""]))
    if not query_words or not title_words:
        return None
    if any(pattern.search(title_lower) for pattern in NON_MUSIC_RE):
        return None

    # Every important query word must match an artist/title word, either
    # precisely, through transliteration or by a minor misspelling.
    matches = []
    for requested in query_words:
        quality = max((_word_similarity(requested, word) for word in title_words), default=0)
        if quality == 0:
            return None
        matches.append(quality)

    score = 110 - round(sum((1.0 - q) * 100 for q in matches))
    if any(marker in title_lower for marker in MUSIC_WORDS):
        score += 25
    if "official music video" in title_lower or "official audio" in title_lower:
        score += 15
    title_text = " ".join(_search_words(title))
    search_text = " ".join(query_words)
    if search_text in title_text:
        score += 25
    score -= max(0, len(title_words) - len(query_words)) * 2
    if "remix" in title_lower and "remix" not in query.casefold():
        score -= 15
    if "cover" in title_lower and "cover" not in query.casefold():
        score -= 15
    return score


SEARCH_CACHE = {}
SEARCH_CACHE_TTL = 600


def _query_variants(query):
    """Search original, transliteration, corrected text, then broader phrases."""
    corrected = _correct_query_spelling(query)
    latin = _latinize(corrected)
    original_latin = _latinize(query)
    words = corrected.split()
    variants = [corrected, query, latin, original_latin]
    if len(words) > 1:
        # A single mistyped word can prevent a search engine from returning
        # the correct song. Broad searches recover candidate titles for scoring.
        variants += [" ".join(words[:-1]), " ".join(words[1:])]
        variants += [_latinize(" ".join(words[:-1]))]
    variants += [corrected + " песня", latin + " music"]
    unique, seen = [], set()
    for candidate in variants:
        candidate = " ".join(candidate.split()).strip()
        if candidate and candidate.casefold() not in seen:
            seen.add(candidate.casefold())
            unique.append(candidate)
    return unique[:8]


def _candidate_score(title, query, artist=""):
    """Score title+artist matches, including minor typos and transliteration.

    Require at least one strong matching term, and for multiword requests
    require most terms. This avoids returning completely unrelated music.
    """
    title_lower = (title or "").casefold()
    if any(pattern.search(title_lower) for pattern in NON_MUSIC_RE):
        return None
    wanted = _search_words(_correct_query_spelling(query))
    available = _search_words(f"{title} {artist}")
    if not wanted or not available:
        return None
    qualities = []
    for w in wanted:
        best = max((_word_similarity(w, a) for a in available), default=0.0)
        # For very short words allow exact only; fuzzy short-word matching
        # causes many unrelated matches.
        qualities.append(best)
    matched = [q for q in qualities if q >= 0.78]
    if not matched:
        return None
    if len(wanted) >= 2 and len(matched) < max(1, len(wanted) - 1):
        return None
    if len(wanted) >= 3 and len(matched) / len(wanted) < 0.67:
        return None
    coverage = sum(qualities) / len(wanted)
    if len(wanted) >= 2 and coverage < 0.46:
        return None
    score = round(coverage * 110 + len(matched) * 10)
    if len(matched) == len(wanted):
        score += 35
    if any(marker in title_lower for marker in MUSIC_WORDS):
        score += 12
    if "official audio" in title_lower or "official music video" in title_lower:
        score += 12
    if "remix" in title_lower and "remix" not in query.casefold():
        score -= 12
    if "cover" in title_lower and "cover" not in query.casefold():
        score -= 12
    if len(wanted) > 1 and len(matched) < len(wanted):
        score -= 30
    return score


def youtube_search(query, count=5):
    """Search multiple scripts and typo-tolerant candidates, then rank locally."""
    query = " ".join((query or "").split())[:120]
    if not query:
        return []
    key = query.casefold()
    now = time.monotonic()
    cached = SEARCH_CACHE.get(key)
    if cached and now - cached[0] < SEARCH_CACHE_TTL:
        return cached[1][:count]

    opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
            "extract_flat": True, "skip_download": True,
            "logger": DownloadLog(), "socket_timeout": 12,
            "js_runtimes": {"deno": {}, "node": {}}}
    ranked = {}
    any_search_succeeded = False
    last_error = None
    variants = _query_variants(query)
    for ix, search_query in enumerate(variants):
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"ytsearch12:{search_query}", download=False)
            any_search_succeeded = True
        except Exception as exc:
            last_error = exc
            log.warning("YouTube search '%s' failed: %s", search_query, exc)
            continue
        for item in (info or {}).get("entries") or []:
            if not item:
                continue
            title = str(item.get("title") or "")
            uploader = str(item.get("uploader") or item.get("channel") or item.get("artist") or "")
            score = _candidate_score(title, query, uploader)
            if score is None:
                continue
            url = item.get("webpage_url") or item.get("url")
            video_id = item.get("id")
            if not url or not str(url).startswith("https://"):
                url = f"https://www.youtube.com/watch?v={video_id}" if video_id else None
            if not url:
                continue
            duration = item.get("duration")
            if isinstance(duration, (int, float)) and duration > 1200:
                score -= 45
            if "music" in str(item.get("categories") or "").casefold():
                score += 10
            if url not in ranked or score > ranked[url][0]:
                ranked[url] = (score, {"url": url, "title": title})
        # If strong results exist, skip expensive broad fallbacks.
        strong = sum(1 for score, _ in ranked.values() if score >= 145)
        if strong >= count or (ix >= 2 and strong >= 3):
            break

    if not any_search_succeeded and last_error is not None:
        raise RuntimeError("Не удалось подключиться к поиску YouTube") from last_error
    results = [row for _, row in sorted(ranked.values(), key=lambda x: x[0], reverse=True)[:10]]
    if len(SEARCH_CACHE) >= 150:
        SEARCH_CACHE.clear()
    if results:
        SEARCH_CACHE[key] = (now, results)
    return results[:count]


def songs_keyboard(cache_id, count, include_clip=False):
    rows = []
    if count:
        rows.append([InlineKeyboardButton(text=f"🎵 Скачать трек {i + 1}",
                                         callback_data=f"song:{cache_id}:{i}")
                     for i in range(min(count, 2))])
        if count > 2:
            rows.append([InlineKeyboardButton(text=f"🎵 Трек {i + 1}",
                                             callback_data=f"song:{cache_id}:{i}")
                         for i in range(2, min(count, 5))])
    if include_clip:
        rows.append([InlineKeyboardButton(text="🎧 MP3 из самого видео",
                                         callback_data=f"clip:{cache_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


def simple_error(error):
    err = str(error)
    low = err.lower()
    if "requested format is not available" in low:
        return "YouTube не отдал нужный формат. Обновите yt-dlp и установите Deno."
    if "javascript runtime" in low or "no supported javascript" in low or "challenge" in low:
        return "YouTube требует JavaScript runtime: установите Deno 2.3+ и yt-dlp[default]."
    if "sign in" in low or "login" in low or "cookies" in low or "private" in low:
        return "Сайт требует вход или видео приватное. Попробуйте другое публичное видео."
    if "403" in low:
        return "Сайт отказал в скачивании (403). Попробуйте другую публичную ссылку."
    if "429" in low or "rate limit" in low:
        return "Сайт ограничил частоту запросов (429). Попробуйте позже."
    if "ffmpeg" in low:
        return "Не найден или не работает FFmpeg. Проверьте путь к ffmpeg.exe."
    if "no space" in low:
        return "Не хватает места на диске."
    if "permission" in low or "winerror 5" in low or "access is denied" in low:
        return "Отказано в доступе к файлу или исполняемому файлу (WinError 5). Проверьте FFmpeg и антивирус."
    if "too large" in low or "exceeds" in low:
        return "Видео слишком большое для обработки."
    # Do not echo full untrusted downloader errors/URLs to chat.
    return "Подробности ошибки записаны в navibot_debug.log."


async def announce_recognition(message, sample, source=None):
    try:
        track = await recognize_track(sample)
    except Exception as exc:
        log.exception("Shazam recognition failed")
        await message.answer("⚠️ Ошибка распознавания через Shazam. " + simple_error(exc))
        return
    if not track:
        await message.answer("🎵 Shazam не распознал музыку в этом фрагменте. Видео при этом можно скачать.")
        return

    artist, song_title = track["artist"], track["title"]
    search_text = f"{artist} - {song_title}"
    results = []
    try:
        results = await asyncio.to_thread(youtube_search, search_text, 5)
    except Exception:
        log.exception("YouTube search failed")

    cid = cache_put({"tracks": results, "source": source})
    lines = [f"🎵 Найдена музыка: {artist} — {song_title}"]
    if results:
        lines.append("\n🔎 Варианты на YouTube (могут отличаться от оригинала):")
        for i, row in enumerate(results, 1):
            lines.append(f"{i}. {row['title'][:85]}")
        lines.append("\nВыберите трек для скачивания MP3:")
    else:
        lines.append("\n⚠️ Не удалось получить список треков из YouTube.")
    await message.answer("\n".join(lines), reply_markup=songs_keyboard(cid, len(results), bool(source)))


async def process_link(message, url):
    # Fast path: normal YouTube links only need the audio stream.
    # Downloading AND uploading a 720p video first made an MP3 request slow.
    if is_full_youtube_video(url):
        status = await message.answer("🎵 Скачиваю аудио с YouTube...")
        async with WORKERS:
            try:
                with temp_workspace() as folder:
                    started = time.monotonic()
                    mp3_path, title = await asyncio.to_thread(download_from_url, url, folder, True)
                    log.info("YouTube MP3 prepared in %.1f seconds", time.monotonic() - started)
                    if mp3_path.stat().st_size > MAX_UPLOAD_BYTES:
                        await status.edit_text("⚠️ MP3 больше 49 МБ и не может быть отправлен.")
                        return
                    await status.edit_text("📤 Отправляю MP3 в Telegram...")
                    cid = cache_put({"video_url": url})
                    video_button = InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="🎬 Скачать видео отдельно", callback_data=f"video:{cid}")
                    ]])
                    await message.answer_audio(
                        audio=FSInputFile(mp3_path),
                        title=title[:64],
                        caption="🎧 MP3 из этого YouTube-видео",
                        reply_markup=video_button,
                    )
                    log.info("YouTube MP3 delivered in %.1f seconds", time.monotonic() - started)
                    await status.delete()
            except Exception:
                log.exception("Fast YouTube MP3 failed")
                await status.edit_text("❌ Не удалось скачать")
        return

    status = await message.answer("⏳ Скачиваю видео по ссылке...")
    async with WORKERS:
        try:
            with temp_workspace() as folder:
                try:
                    video_path, title = await asyncio.to_thread(download_from_url, url, folder, False)
                except Exception as exc:
                    log.exception("Video download failed")
                    await status.edit_text("❌ Не удалось скачать")
                    return

                await status.edit_text("✅ Видео скачано. Отправляю в Telegram...")
                if video_path.stat().st_size > MAX_UPLOAD_BYTES:
                    await message.answer("⚠️ Видео больше 49 МБ, бот не может отправить его через обычный Telegram Bot API.")
                else:
                    try:
                        if video_path.suffix.lower() == ".mp4":
                            await message.answer_video(
                                video=FSInputFile(video_path), caption=("🎬 " + title)[:900],
                                supports_streaming=True,
                            )
                        else:
                            await message.answer_document(
                                document=FSInputFile(video_path), caption=("🎬 " + title)[:900]
                            )
                    except Exception:
                        log.exception("Cannot send video to Telegram")
                        await message.answer("❌ Не удалось скачать")

                await status.edit_text("🔍 Определяю музыку из видео через Shazam...")
                try:
                    sample = await asyncio.to_thread(cut_audio_sample, video_path, folder)
                except Exception as exc:
                    log.exception("FFmpeg sample conversion failed")
                    await status.edit_text("❌ Не удалось скачать")
                    return
                await announce_recognition(message, sample, {"kind": "url", "value": url})
                await status.delete()
        except Exception:
            log.exception("Unexpected link handler error")
            try:
                await status.edit_text("❌ Не удалось скачать")
            except Exception:
                pass


def get_tg_media(message):
    if message.video:
        return message.video, "video"
    if message.video_note:
        return message.video_note, "video_note"
    if message.audio:
        return message.audio, "audio"
    if message.voice:
        return message.voice, "voice"
    if message.document:
        mime = (message.document.mime_type or "").lower()
        filename = (message.document.file_name or "").lower()
        if mime.startswith("audio/") or filename.endswith((".mp3", ".m4a", ".wav", ".ogg", ".flac")):
            return message.document, "audio"
        if mime.startswith("video/") or filename.endswith((".mp4", ".mov", ".mkv", ".webm")):
            return message.document, "video"
    return None, None


@dp.message(Command("version"))
async def version(message: types.Message):
    await message.answer(f"🎵 NaviMusicBot {BOT_VERSION}")


@dp.message(Command("start"))
async def start(message: types.Message):
    await message.answer(
        "👋 NaviMusicBot работает!\n\n"
        "📎 Отправьте видео, аудио или голосовое из Telegram,\n"
        "🔗 либо ссылку Instagram Reels, TikTok или YouTube Shorts.\n\n"
        "Для обычной ссылки YouTube сразу отправлю MP3 из видео.\n"
        "Для Reels и Shorts попробую распознать песню через Shazam.\n"
        "Также можно просто написать название песни."
    )


@dp.message(F.video | F.video_note | F.audio | F.voice | F.document)
async def telegram_media(message: types.Message):
    media, kind = get_tg_media(message)
    if media is None:
        await message.answer("Отправьте видео или аудиофайл (MP4, MP3 и т. д.).")
        return
    size = media.file_size or 0
    if size > MAX_TG_DOWNLOAD_BYTES:
        await message.answer(
            "⚠️ Этот файл больше 20 МБ — обычный Telegram Bot API не позволит боту "
            "скачать его для Shazam. Пришлите более короткое видео или ссылку."
        )
        return
    status = await message.answer("🔍 Скачиваю файл и ищу музыку...")
    async with WORKERS:
        try:
            with temp_workspace() as folder:
                suffix = ".mp4" if kind in ("video", "video_note") else ".mp3"
                local_file = Path(folder) / ("telegram" + suffix)
                await bot.download(media.file_id, destination=str(local_file), timeout=120)
                if kind == "video":
                    # Reuse Telegram's own file_id, no redundant upload needed.
                    try:
                        await message.answer_video(video=media.file_id, caption="🎬 Ваше видео")
                    except Exception:
                        log.exception("Cannot resend Telegram video")
                sample = await asyncio.to_thread(cut_audio_sample, local_file, folder)
                await announce_recognition(
                    message, sample,
                    {"kind": "tg", "value": media.file_id} if kind in ("video", "video_note") else None,
                )
                await status.delete()
        except Exception as exc:
            log.exception("Telegram file processing failed")
            await status.edit_text("❌ Не удалось обработать файл. " + simple_error(exc))


@dp.message(F.text)
async def text_message(message: types.Message):
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return
    url = url_from_text(text)
    if url:
        await process_link(message, url)
        return
    if URL_RE.search(text):
        await message.answer("🔗 Поддерживаются ссылки YouTube, Instagram, TikTok, Facebook, X, Vimeo и некоторых других площадок.")
        return
    status = await message.answer("🔎 Ищу музыку по названию...")
    try:
        results = await asyncio.to_thread(youtube_search, text[:120], 5)
        if not results:
            await status.edit_text("🔎 Не нашёл достаточно похожих песен. Попробуйте написать исполнителя, часть названия или отправить аудио.")
            return
        cid = cache_put({"tracks": results, "source": None})
        corrected = _correct_query_spelling(text[:120])
        suggestion = (f"✍️ Возможно, вы имели в виду: {corrected}\n\n"
                      if corrected != text[:120] else "")
        response = suggestion + "🎵 Результаты поиска:\n" + "\n".join(
            f"{i}. {r['title'][:85]}" for i, r in enumerate(results, 1)
        )
        await status.edit_text(response, reply_markup=songs_keyboard(cid, len(results)))
    except Exception:
        log.exception("Text search failed")
        await status.edit_text("⚠️ Ошибка поиска YouTube. Проверьте интернет, обновите yt-dlp и посмотрите navibot_debug.log.")


@dp.callback_query(F.data.startswith("video:"))
async def youtube_video_callback(callback: types.CallbackQuery):
    await callback.answer()
    cid = callback.data.split(":", 1)[1]
    saved = cache_get(cid)
    url = saved.get("video_url") if saved else None
    if not url:
        await callback.message.answer("⌛ Кнопка устарела. Отправьте ссылку YouTube ещё раз.")
        return
    status = await callback.message.answer("⏳ Скачиваю видео с YouTube...")
    async with WORKERS:
        try:
            with temp_workspace() as folder:
                video_path, title = await asyncio.to_thread(download_from_url, url, folder, False)
                if video_path.stat().st_size > MAX_UPLOAD_BYTES:
                    await status.edit_text("⚠️ Видео больше 49 МБ и не может быть отправлено.")
                    return
                await status.edit_text("📤 Отправляю видео в Telegram...")
                if video_path.suffix.lower() == ".mp4":
                    await callback.message.answer_video(
                        video=FSInputFile(video_path), caption=("🎬 " + title)[:900],
                        supports_streaming=True,
                    )
                else:
                    await callback.message.answer_document(
                        document=FSInputFile(video_path), caption=("🎬 " + title)[:900]
                    )
                await status.delete()
        except Exception:
            log.exception("YouTube video button failed")
            await status.edit_text("❌ Не удалось скачать")


@dp.callback_query(F.data.startswith("song:"))
async def song_callback(callback: types.CallbackQuery):
    await callback.answer()
    try:
        _, cid, pos = callback.data.split(":", 2)
        data = cache_get(cid)
        index = int(pos)
        if not data or index < 0 or index >= len(data.get("tracks", [])):
            await callback.message.answer("⌛ Кнопка устарела. Отправьте запрос снова.")
            return
        selected = data["tracks"][index]
        if not selected.get("url"):
            await callback.message.answer("🎵 Музыка не найдена")
            return
        url = selected["url"]
    except (ValueError, KeyError, IndexError):
        await callback.message.answer("Неверная кнопка.")
        return
    status = await callback.message.answer("⏳ Скачиваю выбранный MP3...")
    async with WORKERS:
        try:
            with temp_workspace() as folder:
                audio_path, title = await asyncio.to_thread(download_from_url, url, folder, True)
                if audio_path.stat().st_size > MAX_UPLOAD_BYTES:
                    await status.edit_text("❌ MP3 слишком большой для Telegram Bot API.")
                    return
                await callback.message.answer_audio(audio=FSInputFile(audio_path),
                                                    title=title[:64])
                await status.delete()
        except Exception as exc:
            log.exception("MP3 song download failed")
            await status.edit_text("❌ Не удалось скачать")


@dp.callback_query(F.data.startswith("clip:"))
async def clip_callback(callback: types.CallbackQuery):
    await callback.answer()
    cid = callback.data.split(":", 1)[1]
    item = cache_get(cid)
    source = item.get("source") if item else None
    if not source:
        await callback.message.answer("⌛ Ссылка устарела. Отправьте исходное видео снова.")
        return
    status = await callback.message.answer("⏳ Извлекаю MP3 из исходного видео...")
    async with WORKERS:
        try:
            with temp_workspace() as folder:
                if source["kind"] == "url":
                    path, title = await asyncio.to_thread(download_from_url, source["value"], folder, True)
                else:
                    src = Path(folder) / "original.mp4"
                    await bot.download(source["value"], destination=str(src), timeout=120)
                    path = Path(folder) / "original.mp3"
                    ffmpeg = ffmpeg_executable()
                    if not ffmpeg:
                        raise RuntimeError("FFmpeg не найден")
                    def _convert():
                        p = subprocess.run(
                            [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
                             "-vn", "-q:a", "4", str(path)], capture_output=True,
                            text=True, timeout=180,
                        )
                        if p.returncode:
                            raise RuntimeError(p.stderr[-300:])
                    await asyncio.to_thread(_convert)
                    title = "Звук из видео"
                if path.stat().st_size > MAX_UPLOAD_BYTES:
                    await status.edit_text("❌ Аудио слишком большое для Telegram Bot API.")
                    return
                await callback.message.answer_audio(audio=FSInputFile(path), title=title[:64])
                await status.delete()
        except Exception as exc:
            log.exception("Clip audio download failed")
            await status.edit_text("❌ Не удалось скачать")


async def health_check(request):
    return web.Response(text="NaviMusicBot web server is running")


async def start_web_server():
    port = int(os.getenv("PORT", "10000"))
    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "0.0.0.0", port)
        await site.start()
    except BaseException:
        await runner.cleanup()
        raise
    log.info("Web server started on 0.0.0.0:%s", port)
    return runner


async def main():
    log.info("BOT VERSION: %s | SCRIPT: %s", BOT_VERSION, Path(__file__).resolve())
    log.info("NaviMusicBot starting. ffmpeg=%s, deno=%s, node=%s",
             ffmpeg_executable() or "not found", shutil.which("deno"), shutil.which("node"))
    runner = None
    try:
        runner = await start_web_server()
        await bot.delete_webhook(drop_pending_updates=False)
        log.info("Old Telegram webhook removed; starting polling.")
        await dp.start_polling(bot, close_bot_session=False)
    finally:
        try:
            if runner is not None:
                await runner.cleanup()
        finally:
            await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
