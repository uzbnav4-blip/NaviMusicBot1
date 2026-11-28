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
