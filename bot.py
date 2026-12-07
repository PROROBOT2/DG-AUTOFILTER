import asyncio
import difflib
import hashlib
import html
import logging
import os
import re
import secrets
import urllib.parse
from datetime import datetime, timezone

from aiohttp import ClientSession, ClientTimeout, web
from bson import ObjectId
from pymongo import ASCENDING, DESCENDING, MongoClient
from telegram import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Update,
)
from telegram.constants import ChatType
from telegram.error import BadRequest, RetryAfter
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    InlineQueryHandler,
    MessageHandler,
    filters,
)

# ───────────────────────── Configuration ─────────────────────────

TOKEN = os.getenv("BOT_TOKEN", "").strip()
MONGO_URI = os.getenv("MONGO_URI", "").strip()
DB_NAME = os.getenv("DB_NAME", "filex_autofilter")
PORT = int(os.getenv("PORT", "10000"))

BRAND_NAME = os.getenv("BRAND_NAME", "FILEX").strip() or "FILEX"
ENV_FORCE_JOIN_CHANNEL = os.getenv("FORCE_JOIN_CHANNEL", "").strip()
ENV_FORCE_JOIN_URL = os.getenv("FORCE_JOIN_URL", "").strip()
OFFICIAL_CHANNEL_URL = os.getenv("OFFICIAL_CHANNEL_URL", "").strip() or ENV_FORCE_JOIN_URL
MAINTENANCE_MODE = os.getenv("MAINTENANCE_MODE", "false").strip().lower() in ("1", "true", "yes", "on")
AUTO_DELETE_SECONDS = int(os.getenv("AUTO_DELETE_SECONDS", "600"))  # 10 min delivery cleanup
GROUP_RESULT_TTL = int(os.getenv("GROUP_RESULT_TTL", "180"))  # 3 min group message auto-clean
TMDB_API_KEY = os.getenv("TMDB_API_KEY", "").strip()
WELCOME_MEDIA_FILE_ID = os.getenv("WELCOME_MEDIA_FILE_ID", "").strip()
WELCOME_MEDIA_TYPE = os.getenv("WELCOME_MEDIA_TYPE", "animation").strip().lower()

ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
INDEX_RANGE_LIMIT = 200
PAGE_SIZE = 7
EP_PAGE_SIZE = 8
STARTED_AT = datetime.now(timezone.utc)

SUPPORT_URL = os.getenv("SUPPORT_URL", "https://t.me/dghelps_bot").strip()
PUBLIC_BASE_URL = (
    os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    or os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger(__name__)

if not TOKEN or not MONGO_URI:
    raise RuntimeError("BOT_TOKEN and MONGO_URI environment variables are required.")

if not ADMINS:
    log.warning("ADMIN_IDS is empty; admin indexing and owner controls will be locked.")

# ───────────────────────── Database Setup ─────────────────────────

client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
db = client[DB_NAME]
media = db.media
channels = db.channels
batches = db.batches
users = db.users
bans = db.bans
settings = db.settings
searches = db.searches
requests_col = db.requests
tmdb_cache = db.tmdb_cache

media.create_index("file_unique_id", unique=True)
media.create_index([("media_type", ASCENDING), ("title_key", ASCENDING), ("season", ASCENDING), ("episode", ASCENDING)])
media.create_index([("created_at", DESCENDING)])
channels.create_index("chat_id", unique=True)
batches.create_index("token", unique=True)
users.create_index("user_id", unique=True)
bans.create_index("user_id", unique=True)
searches.create_index("query_key", unique=True)
searches.create_index([("count", DESCENDING)])
tmdb_cache.create_index("cache_key", unique=True)

DIVIDER = "━━━━━━━━━━━━━━━━━━━━━━"

CATEGORY_META = {
    "all": ("🌐", "All"),
    "movie": ("🎬", "Movies"),
    "series": ("📺", "Web Series"),
    "tvshow": ("📡", "TV Shows"),
}

TV_SHOW_KEYWORDS = (
    "tv show", "tvshow", "serial", "reality", "bigg boss", "kapil sharma",
    "tmkoc", "taarak mehta", "indian idol", "kbc", "roadies", "splitsvilla",
    "masterchef", "khatron ke khiladi", "colors", "star plus", "starplus",
    "sony tv", "sonyliv", "zee tv", "zeetv", "sab tv", "sabtv", "mtv",
    "anupamaa", "yeh rishta", "kumkum bhagya", "kundali bhagya",
)

QUALITY_PATTERNS = [
    ("4K", re.compile(r"\b(2160p|4k|uhd)\b", re.I)),
    ("1080p", re.compile(r"\b(1080p|fhd)\b", re.I)),
    ("720p", re.compile(r"\b(720p|hd)\b", re.I)),
    ("480p", re.compile(r"\b(480p|sd)\b", re.I)),
    ("360p", re.compile(r"\b360p\b", re.I)),
]

LANGUAGE_MAP = [
    ("Hindi", re.compile(r"\b(hindi|hin)\b", re.I)),
    ("English", re.compile(r"\b(english|eng)\b", re.I)),
    ("Tamil", re.compile(r"\b(tamil|tam)\b", re.I)),
    ("Telugu", re.compile(r"\b(telugu|tel)\b", re.I)),
    ("Malayalam", re.compile(r"\b(malayalam|mal)\b", re.I)),
    ("Kannada", re.compile(r"\b(kannada|kan)\b", re.I)),
    ("Punjabi", re.compile(r"\b(punjabi|pun)\b", re.I)),
    ("Dual Audio", re.compile(r"\b(dual[\s._-]*audio|dual)\b", re.I)),
    ("Multi Audio", re.compile(r"\b(multi[\s._-]*audio|multi)\b", re.I)),
]

NOISE_TOKENS = re.compile(
    r"\b(2160p|4k|uhd|1080p|fhd|720p|480p|360p|hdrip|web[\s._-]*dl|webrip|bluray|brrip|"
    r"hdcam|camrip|dvdrip|x264|x265|hevc|h264|h265|aac|ddp?5\.1|10bit|esub|esubs|msub|"
    r"hindi|english|tamil|telugu|malayalam|kannada|punjabi|dual[\s._-]*audio|multi[\s._-]*audio|"
    r"amzn|nf|netflix|hotstar|dsnp|jiocinema|sonyliv|zee5|mxplayer|voot|mkv|mp4|avi|zip|"
    r"complete|full|pack|uncut|extended|remastered|repack|proper)\b",
    re.I,
)


# ───────────────────────── General Utilities ─────────────────────────


def now():
    return datetime.now(timezone.utc)


def object_id(value):
    try:
        return ObjectId(value)
    except Exception:
        return None


def normalize_chat_id(chat_ref):
    val = str(chat_ref or "").strip()
    if val.lstrip("-").isdigit():
        return int(val)
    return val


def is_admin(user_id):
    return user_id in ADMINS


def format_bytes(value):
    if not value:
        return ""
    value = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return ""


def format_duration(seconds):
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        return f"{days}d {hours}h {mins}m"
    if hours:
        return f"{hours}h {mins}m"
    return f"{mins}m"


async def tg_call(fn, *args, retries=2, **kwargs):
    for attempt in range(retries + 1):
        try:
            return await fn(*args, **kwargs)
        except RetryAfter as exc:
            if attempt >= retries:
                raise
            wait_for = float(getattr(exc, "retry_after", 1)) + 0.5
            log.warning("Telegram FloodWait: sleeping %.1fs", wait_for)
            await asyncio.sleep(wait_for)


async def safe_edit_message(target, text, **kwargs):
    try:
        if hasattr(target, "edit_message_text"):
            return await target.edit_message_text(text, **kwargs)
        return await target.edit_text(text, **kwargs)
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return None
        raise


def clear_pending_states(context):
    for key in (
        "admin_waiting_force_join",
        "admin_waiting_welcome_media",
        "admin_waiting_channel_cat",
    ):
        context.user_data.pop(key, None)


def parse_post_link(url):
    m_priv = re.match(
        r"^https?://(?:www\.)?(?:t\.me|telegram\.me)/c/(\d+)/(?:\d+/)?(\d+)(?:\?.*)?$",
        url.strip(),
    )
    if m_priv:
        return int("-100" + m_priv.group(1)), int(m_priv.group(2))
    m_pub = re.match(
        r"^https?://(?:www\.)?(?:t\.me|telegram\.me)/(?:s/)?([^/?#]+)/(?:\d+/)?(\d+)(?:\?.*)?$",
        url.strip(),
    )
    if not m_pub:
        return None
    channel, message_id = m_pub.group(1), int(m_pub.group(2))
    if channel == "c":
        return None
    if channel.isdigit():
        return int("-100" + channel), message_id
    return "@" + channel, message_id


def bot_deep_link(bot_username, payload):
    if bot_username:
        return f"https://t.me/{bot_username}?start={payload}"
    return f"https://t.me/?start={payload}"


def bot_share_intent_url(bot_username):
    bot_url = f"https://t.me/{bot_username}" if bot_username else "https://t.me"
    promo = f"Search & download Movies, Web Series & TV Shows instantly on {BRAND_NAME}!"
    return (
        f"https://t.me/share/url?url={urllib.parse.quote(bot_url, safe='')}"
        f"&text={urllib.parse.quote(promo, safe='')}"
    )


async def resolve_bot_username(context):
    username = context.application.bot_data.get("username")
    if not username:
        username = (await context.bot.get_me()).username
        context.application.bot_data["username"] = username
    return username


# ───────────────────────── Smart Media Parser ─────────────────────────


def clean_title_key(text):
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def parse_media_metadata(file_name, caption="", forced_category="auto"):
    """Extract Movie / Web Series / TV Show metadata from filename + caption."""
    raw = f"{file_name or ''} {caption or ''}".strip()
    base = re.sub(r"\.[a-z0-9]{2,4}$", "", file_name or "", flags=re.I)
    clean_base = re.sub(r"@[A-Za-z0-9_]+|\[[^\]]*\]|\((?!\d{4}\))[^)]*\)", " ", base)
    clean_base = re.sub(r"[._+|]+", " ", clean_base)

    # Season / Episode detection
    season = None
    episode = None
    ep_label = None

    m_sxe = re.search(r"\bS(\d{1,2})\s*E(\d{1,3})\b", raw, re.I)
    if m_sxe:
        season = int(m_sxe.group(1))
        episode = int(m_sxe.group(2))
        ep_label = f"S{season:02d}E{episode:02d}"
    else:
        m_s = re.search(r"\b(?:Season|S)\s*0*(\d{1,2})\b", raw, re.I)
        if m_s:
            season = int(m_s.group(1))
        m_e = re.search(r"\b(?:Episode|Ep\.?|E)\s*0*(\d{1,4})\b", raw, re.I)
        if m_e:
            episode = int(m_e.group(1))
        if season is not None and episode is not None:
            ep_label = f"S{season:02d}E{episode:02d}"
        elif episode is not None:
            ep_label = f"EP {episode:02d}"
        elif season is not None:
            ep_label = f"S{season:02d} Pack"

    # Quality & Language
    quality = None
    for qlabel, qpat in QUALITY_PATTERNS:
        if qpat.search(raw):
            quality = qlabel
            break

    languages = [lang for lang, lpat in LANGUAGE_MAP if lpat.search(raw)]

    # Year
    year = None
    m_yr = re.search(r"\b(19[6-9]\d|20[0-3]\d)\b", raw)
    if m_yr:
        year = int(m_yr.group(1))

    # Category Classification
    raw_low = raw.lower()
    if forced_category in ("movie", "series", "tvshow"):
        media_type = forced_category
    else:
        is_tv_kw = any(kw in raw_low for kw in TV_SHOW_KEYWORDS)
        has_date_ep = bool(re.search(r"\b\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*\s+20\d{2}\b", raw_low))
        if is_tv_kw or has_date_ep or (episode is not None and (season is None or episode >= 25 or season >= 10)):
            media_type = "tvshow"
        elif season is not None or episode is not None or re.search(r"\b(web[\s._-]*series|miniseries)\b", raw_low):
            media_type = "series"
        else:
            media_type = "movie"

    # Extract clean human-readable title
    title_src = clean_base
    # Cut off right before season/episode/year/quality noise
    cut_match = re.search(
        r"\b(?:S\d{1,2}\s*E?\d*|Season\s*\d+|Episode\s*\d+|Ep\.?\s*\d+|"
        r"19[6-9]\d|20[0-3]\d|2160p|4k|1080p|720p|480p|360p|hdrip|web[\s._-]*dl|webrip|bluray)\b",
        title_src,
        re.I,
    )
    if cut_match and cut_match.start() >= 2:
        title_src = title_src[: cut_match.start()]
    title_src = NOISE_TOKENS.sub(" ", title_src)
    title_src = re.sub(r"[-:]+$", "", title_src).strip()
    title_src = re.sub(r"\s{2,}", " ", title_src).strip()

    if len(title_src) < 2:
        title_src = re.sub(r"\s{2,}", " ", clean_base).strip()[:60] or "Untitled File"

    title = " ".join(w if w.isupper() and len(w) <= 4 else w.capitalize() for w in title_src.split())
    title_key = clean_title_key(title)

    search_blob = " ".join([
        title.lower(),
        (file_name or "").lower(),
        (caption or "").lower(),
        (quality or "").lower(),
        " ".join(languages).lower(),
        ep_label.lower() if ep_label else "",
        str(year) if year else "",
    ]).strip()

    return {
        "media_type": media_type,
        "title": title,
        "title_key": title_key or clean_title_key(file_name),
        "year": year,
        "season": season,
        "episode": episode,
        "ep_label": ep_label,
        "quality": quality,
        "languages": languages,
        "search_text": search_blob,
    }


def extract_media_doc(message, forced_category="auto", indexed_by=None):
    obj, kind, name = None, None, None
    if message.document:
        obj, kind, name = message.document, "document", message.document.file_name or "document"
    elif message.video:
        obj, kind, name = message.video, "video", message.video.file_name or (message.caption or "video").splitlines()[0][:60] + ".mp4"
    elif message.audio:
        obj, kind, name = message.audio, "audio", message.audio.file_name or message.audio.title or "audio.mp3"
    if not obj:
        return None

    parsed = parse_media_metadata(name, message.caption or "", forced_category=forced_category)
    return {
        "file_id": obj.file_id,
        "file_unique_id": obj.file_unique_id,
        "file_type": kind,
        "file_name": name,
        "file_size": getattr(obj, "file_size", None),
        "mime_type": getattr(obj, "mime_type", None),
        "caption": message.caption or None,
        "source_chat_id": message.chat.id if message.chat else None,
        "source_message_id": message.message_id,
        "indexed_by": indexed_by,
        "download_count": 0,
        "created_at": now(),
        **parsed,
    }


def upsert_indexed_file(doc):
    """Insert or update indexed file by file_unique_id. Returns (doc_id, is_new)."""
    existing = media.find_one({"file_unique_id": doc["file_unique_id"]})
    if existing:
        media.update_one(
            {"_id": existing["_id"]},
            {
                "$set": {
                    "file_id": doc["file_id"],
                    "file_name": doc["file_name"],
                    "caption": doc["caption"],
                    "media_type": doc["media_type"],
                    "title": doc["title"],
                    "title_key": doc["title_key"],
                    "year": doc["year"],
                    "season": doc["season"],
                    "episode": doc["episode"],
                    "ep_label": doc["ep_label"],
                    "quality": doc["quality"],
                    "languages": doc["languages"],
                    "search_text": doc["search_text"],
                }
            },
        )
        return existing["_id"], False
    res = media.insert_one(doc)
    return res.inserted_id, True


# ───────────────────────── Optional TMDB Info Lookup ─────────────────────────


async def fetch_tmdb_info(title, media_type):
    if not TMDB_API_KEY or not title:
        return None
    cache_key = f"{media_type}:{clean_title_key(title)}"
    cached = tmdb_cache.find_one({"cache_key": cache_key})
    if cached and cached.get("cached_at") and (now() - cached["cached_at"]).days < 7:
        return cached.get("data")

    endpoint = "movie" if media_type == "movie" else "tv"
    url = (
        f"https://api.themoviedb.org/3/search/{endpoint}"
        f"?api_key={urllib.parse.quote(TMDB_API_KEY)}&query={urllib.parse.quote(title)}"
    )
    try:
        async with ClientSession(timeout=ClientTimeout(total=3)) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return None
                payload = await resp.json()
                results = payload.get("results") or []
                if not results:
                    return None
                top = results[0]
                info = {
                    "name": top.get("title") or top.get("name") or title,
                    "rating": round(float(top.get("vote_average") or 0), 1),
                    "year": (top.get("release_date") or top.get("first_air_date") or "")[:4],
                    "overview": (top.get("overview") or "")[:200],
                }
                tmdb_cache.update_one(
                    {"cache_key": cache_key},
                    {"$set": {"data": info, "cached_at": now()}},
                    upsert=True,
                )
                return info
    except Exception:
        return None


# ───────────────────────── Runtime Settings & Auth ─────────────────────────


def get_force_join_config():
    saved = settings.find_one({"_id": "force_join"}) or {}
    return {
        "enabled": bool(saved.get("enabled", bool(ENV_FORCE_JOIN_CHANNEL))),
        "channel": str(saved.get("channel", ENV_FORCE_JOIN_CHANNEL)).strip(),
        "url": str(saved.get("url", ENV_FORCE_JOIN_URL)).strip(),
    }


def get_channel_promo_url():
    cfg = get_force_join_config()
    url = cfg["url"] or OFFICIAL_CHANNEL_URL
    return url if url.startswith(("https://", "http://")) else ""


def is_maintenance_enabled():
    if MAINTENANCE_MODE:
        return True
    doc = settings.find_one({"_id": "maintenance"}) or {}
    return bool(doc.get("enabled", False))


def get_auto_delete_delay():
    doc = settings.find_one({"_id": "auto_delete"})
    if doc is not None and "enabled" in doc:
        return int(doc.get("delay", AUTO_DELETE_SECONDS)) if doc["enabled"] else 0
    return AUTO_DELETE_SECONDS


def get_welcome_media():
    doc = settings.find_one({"_id": "welcome_media"})
    if doc:
        if not doc.get("file_id"):
            return None
        return {"file_id": doc["file_id"], "media_type": doc.get("media_type", "animation")}
    if WELCOME_MEDIA_FILE_ID:
        return {"file_id": WELCOME_MEDIA_FILE_ID, "media_type": WELCOME_MEDIA_TYPE}
    return None


def force_join_keyboard():
    cfg = get_force_join_config()
    buttons = []
    if cfg["url"]:
        buttons.append([InlineKeyboardButton("📢 Join Official Channel", url=cfg["url"])])
    buttons.append([InlineKeyboardButton("✅ Verify Membership", callback_data="menu_check_join")])
    return InlineKeyboardMarkup(buttons)


async def has_joined(bot, user_id):
    cfg = get_force_join_config()
    if not cfg["enabled"] or not cfg["channel"] or is_admin(user_id):
        return True
    try:
        member = await bot.get_chat_member(normalize_chat_id(cfg["channel"]), user_id)
        if member.status in ("left", "kicked"):
            return False
        if member.status == "restricted" and not getattr(member, "is_member", True):
            return False
        return True
    except Exception:
        log.exception("Force-join check failed")
        return False


def error_keyboard():
    rows = [[InlineKeyboardButton("📩 Contact Owner", url=SUPPORT_URL)]]
    ch_url = get_channel_promo_url()
    if ch_url:
        rows[0].append(InlineKeyboardButton("📢 Join Channel", url=ch_url))
    return InlineKeyboardMarkup(rows)


async def allowed(update, reply=True, check_force_join=True):
    user = update.effective_user
    if not user:
        return False
    if bans.find_one({"user_id": user.id}):
        if reply and update.effective_message:
            await update.effective_message.reply_text(
                f"<b>🚫 Access Suspended</b>\n{DIVIDER}\n\nYour access has been restricted.",
                parse_mode="HTML",
                reply_markup=error_keyboard(),
            )
        return False

    users.update_one(
        {"user_id": user.id},
        {
            "$set": {"username": user.username, "first_name": user.first_name, "last_seen": now()},
            "$setOnInsert": {"created_at": now()},
        },
        upsert=True,
    )

    if is_maintenance_enabled() and not is_admin(user.id):
        if reply and update.effective_message:
            await update.effective_message.reply_text(
                f"<b>🛠 Scheduled Maintenance</b>\n{DIVIDER}\n\n{html.escape(BRAND_NAME)} is being upgraded. Try again shortly.",
                parse_mode="HTML",
                reply_markup=error_keyboard(),
            )
        return False

    if check_force_join and not await has_joined(update.get_bot(), user.id):
        if reply and update.effective_message:
            await update.effective_message.reply_text(
                f"<b>📢 Channel Membership Required</b>\n{DIVIDER}\n\n"
                "Files download karne ke liye pehle hamara channel join karo, phir <b>✅ Verify Membership</b> dabao.",
                parse_mode="HTML",
                reply_markup=force_join_keyboard(),
            )
        return False
    return True


async def admin_only(update):
    if update.effective_user.id not in ADMINS:
        await update.effective_message.reply_text(
            f"<b>🔒 Owner Only Command</b>\n{DIVIDER}\n\nYe feature sirf bot owner ke liye hai.",
            parse_mode="HTML",
            reply_markup=error_keyboard(),
        )
        return False
    return True


# ───────────────────────── Search Engine & Grouping ─────────────────────────


def get_search_sessions(context):
    store = context.application.bot_data.setdefault("search_sessions", {})
    if len(store) > 1500:
        for old_key in list(store.keys())[:500]:
            store.pop(old_key, None)
    return store


def create_search_session(context, query, cat="all", qual="all", page=0):
    sid = secrets.token_urlsafe(6)
    get_search_sessions(context)[sid] = {
        "query": query,
        "cat": cat,
        "qual": qual,
        "page": page,
        "groups": [],
    }
    return sid


def build_query_filter(query_text, cat="all", qual="all"):
    tokens = [re.escape(t) for t in re.split(r"[\s._-]+", query_text.strip()) if len(t) >= 1]
    clauses = [{"search_text": {"$regex": tok, "$options": "i"}} for tok in tokens] if tokens else []
    if cat in ("movie", "series", "tvshow"):
        clauses.append({"media_type": cat})
    if qual and qual != "all":
        clauses.append({"quality": qual})
    if not clauses:
        return {}
    return {"$and": clauses} if len(clauses) > 1 else clauses[0]


def suggest_close_titles(query_text, limit=3):
    qkey = query_text.strip().lower()
    if not qkey:
        return []
    distinct_titles = list(media.distinct("title"))
    if not distinct_titles:
        return []
    lower_map = {t.lower(): t for t in distinct_titles if t}
    matches = difflib.get_close_matches(qkey, list(lower_map.keys()), n=limit, cutoff=0.48)
    return [lower_map[m] for m in matches]


def group_search_results(docs):
    """Group Movies individually, while grouping Web Series & TV Shows by title_key."""
    movies_items = []
    series_map = {}
    tvshow_map = {}

    for d in docs:
        mtype = d.get("media_type", "movie")
        if mtype == "series":
            key = d.get("title_key") or str(d["_id"])
            grp = series_map.setdefault(
                key,
                {"kind": "series", "title": d["title"], "title_key": key, "docs": []},
            )
            grp["docs"].append(d)
        elif mtype == "tvshow":
            key = d.get("title_key") or str(d["_id"])
            grp = tvshow_map.setdefault(
                key,
                {"kind": "tvshow", "title": d["title"], "title_key": key, "docs": []},
            )
            grp["docs"].append(d)
        else:
            movies_items.append({"kind": "movie", "title": d["title"], "doc": d})

    grouped = []
    # Series & TV Show packs first when matched, or sorted cleanly
    for grp in series_map.values():
        seasons = sorted({x.get("season") or 1 for x in grp["docs"]})
        grp["seasons"] = seasons
        grouped.append(grp)
    for grp in tvshow_map.values():
        grp["docs"].sort(
            key=lambda x: (x.get("season") or 0, x.get("episode") or 0, x.get("created_at") or now()),
            reverse=True,
        )
        grouped.append(grp)
    grouped.extend(movies_items)
    return grouped


def create_batch_token(file_ids, title):
    key_raw = title + ":" + ",".join(str(x) for x in file_ids)
    token = hashlib.sha256(key_raw.encode("utf-8")).hexdigest()[:16]
    batches.update_one(
        {"token": token},
        {
            "$set": {"file_ids": file_ids, "title": title},
            "$setOnInsert": {"created_at": now(), "download_count": 0},
        },
        upsert=True,
    )
    return token


async def render_search_view(context, sid):
    """Build (text, reply_markup) for a search session ID."""
    sess = get_search_sessions(context).get(sid)
    if not sess:
        return "⏳ Search session expired. Please type the name again.", None

    query = sess["query"]
    cat = sess["cat"]
    qual = sess["qual"]
    page = sess["page"]

    # Fetch counts across categories for smart tabs
    all_docs = list(media.find(build_query_filter(query, "all", "all")).sort("created_at", -1).limit(200))
    if not all_docs:
        suggestions = suggest_close_titles(query)
        rows = []
        if suggestions:
            sess["suggestions"] = suggestions
            for idx, sug in enumerate(suggestions):
                rows.append([InlineKeyboardButton(f"💡 Did you mean: {sug}?", callback_data=f"af_dym_{sid}_{idx}")])
        rows.append([InlineKeyboardButton("🙋 Request This Title", callback_data=f"af_req_{sid}")])
        text = (
            f"<b>🔎 No Results Found</b>\n{DIVIDER}\n\n"
            f"Query: <code>{html.escape(query)}</code>\n\n"
            "• Check spelling or try shorter keywords (e.g. just the title).\n"
            "• Or tap <b>🙋 Request This Title</b> to notify the owner!"
        )
        return text, InlineKeyboardMarkup(rows)

    counts = {
        "all": len(all_docs),
        "movie": sum(1 for d in all_docs if d.get("media_type") == "movie"),
        "series": sum(1 for d in all_docs if d.get("media_type") == "series"),
        "tvshow": sum(1 for d in all_docs if d.get("media_type") == "tvshow"),
    }

    filtered = [
        d for d in all_docs
        if (cat == "all" or d.get("media_type") == cat)
        and (qual == "all" or d.get("quality") == qual)
    ]

    grouped = group_search_results(filtered)
    sess["groups"] = grouped

    total_items = len(grouped)
    total_pages = max(1, (total_items + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    sess["page"] = page

    start_i = page * PAGE_SIZE
    page_items = grouped[start_i : start_i + PAGE_SIZE]
    bot_username = await resolve_bot_username(context)

    rows = []

    # Category filter tabs (only show categories that have items)
    cat_row = []
    for key in ("all", "movie", "series", "tvshow"):
        if counts[key] > 0:
            emoji, label = CATEGORY_META[key]
            active = "· " if cat == key else ""
            cat_row.append(
                InlineKeyboardButton(
                    f"{active}{emoji} {label} ({counts[key]})",
                    callback_data=f"af_cat_{sid}_{key}",
                )
            )
    if len(cat_row) > 1:
        rows.append(cat_row[:2])
        if len(cat_row) > 2:
            rows.append(cat_row[2:])

    # Quality filter pills (for Movies or All)
    avail_quals = [q for q, _ in QUALITY_PATTERNS if any(d.get("quality") == q for d in all_docs)]
    if avail_quals and cat in ("all", "movie"):
        q_row = [InlineKeyboardButton(("✓ " if qual == "all" else "") + "All Q", callback_data=f"af_q_{sid}_all")]
        for q in avail_quals[:4]:
            q_row.append(InlineKeyboardButton(("✓ " if qual == q else "") + q, callback_data=f"af_q_{sid}_{q}"))
        rows.append(q_row)

    # Result buttons
    for offset, item in enumerate(page_items):
        g_idx = start_i + offset
        if item["kind"] == "series":
            scount = len(item["seasons"])
            fcount = len(item["docs"])
            label = f"📺 {item['title'][:32]} · {scount} Season{'s' if scount != 1 else ''} ({fcount})"
            rows.append([InlineKeyboardButton(label, callback_data=f"af_ser_{sid}_{g_idx}")])
        elif item["kind"] == "tvshow":
            fcount = len(item["docs"])
            latest_ep = item["docs"][0].get("ep_label") or "Latest"
            label = f"📡 {item['title'][:30]} · {latest_ep} ({fcount} Eps)"
            rows.append([InlineKeyboardButton(label, callback_data=f"af_tv_{sid}_{g_idx}")])
        else:
            d = item["doc"]
            sz = format_bytes(d.get("file_size"))
            parts = [p for p in (d.get("quality"), d["languages"][0] if d.get("languages") else None, sz) if p]
            meta_str = " · ".join(parts)
            title_part = d["title"][:28]
            label = f"🎬 {title_part}" + (f" [{meta_str}]" if meta_str else "")
            url = bot_deep_link(bot_username, f"f_{d['_id']}")
            rows.append([InlineKeyboardButton(label[:60], url=url)])

    if not page_items:
        rows.append([InlineKeyboardButton("🔄 Reset Filters", callback_data=f"af_cat_{sid}_all")])

    # Pagination
    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"af_pg_{sid}_{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data="af_noop"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"af_pg_{sid}_{page + 1}"))
        rows.append(nav)

    cat_emoji, cat_label = CATEGORY_META.get(cat, ("🌐", "All"))
    tmdb_block = ""
    if TMDB_API_KEY and grouped:
        first_kind = grouped[0]["kind"]
        t_info = await fetch_tmdb_info(grouped[0]["title"], "movie" if first_kind == "movie" else "tv")
        if t_info:
            tmdb_block = (
                f"\n⭐ <b>TMDB:</b> {t_info['rating']}/10"
                + (f" ({t_info['year']})" if t_info.get("year") else "")
                + "\n"
            )

    text = (
        f"<b>✦ {html.escape(BRAND_NAME)} · SMART RESULTS</b>\n"
        f"{DIVIDER}\n\n"
        f"🔎 <b>Query:</b> <code>{html.escape(query)}</code>\n"
        f"{cat_emoji} <b>Filter:</b> {cat_label}"
        + (f" · {qual}" if qual != "all" else "")
        + f"  |  📦 <b>Matches:</b> {len(filtered)}\n"
        f"{tmdb_block}\n"
        "👇 Tap a Movie, Web Series, or TV Show below:"
    )
    return text, InlineKeyboardMarkup(rows)


async def render_series_seasons_view(context, sid, g_idx):
    sess = get_search_sessions(context).get(sid)
    if not sess or g_idx >= len(sess.get("groups", [])):
        return "⏳ Session expired. Please search again.", None
    grp = sess["groups"][g_idx]
    docs = grp["docs"]
    seasons = sorted({d.get("season") or 1 for d in docs})

    rows = []
    season_row = []
    for snum in seasons:
        cnt = sum(1 for d in docs if (d.get("season") or 1) == snum)
        season_row.append(InlineKeyboardButton(f"📺 Season {snum} ({cnt})", callback_data=f"af_szn_{sid}_{g_idx}_{snum}"))
        if len(season_row) == 2:
            rows.append(season_row)
            season_row = []
    if season_row:
        rows.append(season_row)

    rows.append([InlineKeyboardButton("⬅️ Back to Results", callback_data=f"af_back_{sid}")])

    tmdb_line = ""
    if TMDB_API_KEY:
        t_info = await fetch_tmdb_info(grp["title"], "tv")
        if t_info:
            tmdb_line = f"\n⭐ <b>Rating:</b> {t_info['rating']}/10\n<i>{html.escape(t_info['overview'])}</i>\n"

    text = (
        f"<b>📺 {html.escape(grp['title'])} · WEB SERIES</b>\n"
        f"{DIVIDER}\n"
        f"{tmdb_line}\n"
        f"🎬 <b>Total Seasons:</b> {len(seasons)}  |  📦 <b>Files:</b> {len(docs)}\n\n"
        "Select a Season to browse episodes or download the full season pack:"
    )
    return text, InlineKeyboardMarkup(rows)


async def render_series_episodes_view(context, sid, g_idx, season_num, page=0):
    sess = get_search_sessions(context).get(sid)
    if not sess or g_idx >= len(sess.get("groups", [])):
        return "⏳ Session expired. Please search again.", None
    grp = sess["groups"][g_idx]
    ep_docs = [d for d in grp["docs"] if (d.get("season") or 1) == season_num]
    ep_docs.sort(key=lambda d: (d.get("episode") or 0, d.get("quality") or "", d.get("file_name") or ""))

    total_pages = max(1, (len(ep_docs) + EP_PAGE_SIZE - 1) // EP_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = ep_docs[page * EP_PAGE_SIZE : (page + 1) * EP_PAGE_SIZE]

    bot_username = await resolve_bot_username(context)
    rows = []

    # One-tap Full Season button
    if len(ep_docs) >= 2:
        season_ids = [d["_id"] for d in ep_docs[:50]]
        btoken = create_batch_token(season_ids, f"{grp['title']} · Season {season_num}")
        rows.append([
            InlineKeyboardButton(
                f"📦 Get Full Season {season_num} ({len(season_ids)} Files)",
                url=bot_deep_link(bot_username, f"b_{btoken}"),
            )
        ])

    for d in chunk:
        ep_tag = d.get("ep_label") or f"S{season_num:02d}"
        sz = format_bytes(d.get("file_size"))
        q = d.get("quality") or ""
        info = " · ".join(x for x in (ep_tag, q, sz) if x)
        rows.append([InlineKeyboardButton(f"▶️ {info}", url=bot_deep_link(bot_username, f"f_{d['_id']}"))])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"af_sep_{sid}_{g_idx}_{season_num}_{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data="af_noop"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"af_sep_{sid}_{g_idx}_{season_num}_{page + 1}"))
        rows.append(nav)

    rows.append([
        InlineKeyboardButton("📺 All Seasons", callback_data=f"af_ser_{sid}_{g_idx}"),
        InlineKeyboardButton("🔎 Results", callback_data=f"af_back_{sid}"),
    ])

    text = (
        f"<b>📺 {html.escape(grp['title'])} — SEASON {season_num}</b>\n"
        f"{DIVIDER}\n\n"
        f"📦 <b>Available Episodes:</b> {len(ep_docs)}\n"
        "Tap any episode below, or grab the entire season in one click:"
    )
    return text, InlineKeyboardMarkup(rows)


async def render_tvshow_view(context, sid, g_idx, page=0):
    """Dedicated TV Shows experience: Latest Episode + Last 5 Binge + Newest-First list."""
    sess = get_search_sessions(context).get(sid)
    if not sess or g_idx >= len(sess.get("groups", [])):
        return "⏳ Session expired. Please search again.", None
    grp = sess["groups"][g_idx]
    ep_docs = grp["docs"]  # Already sorted newest-first

    total_pages = max(1, (len(ep_docs) + EP_PAGE_SIZE - 1) // EP_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = ep_docs[page * EP_PAGE_SIZE : (page + 1) * EP_PAGE_SIZE]

    bot_username = await resolve_bot_username(context)
    rows = []

    if ep_docs:
        latest = ep_docs[0]
        latest_tag = latest.get("ep_label") or "Latest Episode"
        rows.append([
            InlineKeyboardButton(
                f"🆕 Watch Latest ({latest_tag})",
                url=bot_deep_link(bot_username, f"f_{latest['_id']}"),
            )
        ])
    if len(ep_docs) >= 2:
        last5_ids = [d["_id"] for d in ep_docs[:5]]
        btoken = create_batch_token(last5_ids, f"{grp['title']} · Latest {len(last5_ids)} Episodes")
        rows.append([
            InlineKeyboardButton(
                f"🔥 Get Latest {len(last5_ids)} Episodes",
                url=bot_deep_link(bot_username, f"b_{btoken}"),
            )
        ])

    for d in chunk:
        ep_tag = d.get("ep_label") or d["file_name"][:24]
        sz = format_bytes(d.get("file_size"))
        q = d.get("quality") or ""
        info = " · ".join(x for x in (ep_tag, q, sz) if x)
        rows.append([InlineKeyboardButton(f"📡 {info}", url=bot_deep_link(bot_username, f"f_{d['_id']}"))])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Newer", callback_data=f"af_tvp_{sid}_{g_idx}_{page - 1}"))
        nav.append(InlineKeyboardButton(f"📄 {page + 1}/{total_pages}", callback_data="af_noop"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("Older ➡️", callback_data=f"af_tvp_{sid}_{g_idx}_{page + 1}"))
        rows.append(nav)

    rows.append([InlineKeyboardButton("⬅️ Back to Results", callback_data=f"af_back_{sid}")])

    text = (
        f"<b>📡 {html.escape(grp['title'])} · TV SHOW HUB</b>\n"
        f"{DIVIDER}\n\n"
        f"📺 <b>Total Episodes:</b> {len(ep_docs)} (Sorted Newest First)\n"
        "⚡ Grab the latest episode in 1 tap or browse older episodes below:"
    )
    return text, InlineKeyboardMarkup(rows)


# ───────────────────────── Delivery Flow (Welcome -> Loader -> Card -> File) ─────────────────────────


async def send_file_doc(bot, chat_id, doc):
    fid, cap, kind = doc["file_id"], doc.get("caption") or None, doc.get("file_type", "document")
    if kind == "video":
        return await tg_call(bot.send_video, chat_id, fid, caption=cap)
    if kind == "audio":
        return await tg_call(bot.send_audio, chat_id, fid, caption=cap)
    return await tg_call(bot.send_document, chat_id, fid, caption=cap)


async def send_welcome_media(bot, chat_id):
    media_cfg = get_welcome_media()
    if not media_cfg:
        return
    fid, mtype = media_cfg["file_id"], media_cfg["media_type"]
    cap = f"✦ {BRAND_NAME} · Smart Auto-Filter Vault"
    try:
        if mtype == "video":
            await bot.send_video(chat_id, fid, caption=cap)
        elif mtype == "photo":
            await bot.send_photo(chat_id, fid, caption=cap)
        else:
            await bot.send_animation(chat_id, fid, caption=cap)
    except Exception:
        pass


async def play_loading_animation(msg, label="file"):
    stages = [
        f"⚡ <b>Preparing your {label}</b>  <code>▰▱▱▱</code>",
        f"🔐 <b>Verifying secure vault</b>  <code>▰▰▱▱</code>",
        f"📦 <b>Packaging delivery</b>  <code>▰▰▰▱</code>",
        f"✅ <b>Ready</b>  <code>▰▰▰▰</code>",
    ]
    loader = await msg.reply_text(stages[0], parse_mode="HTML")
    for stage in stages[1:]:
        await asyncio.sleep(0.32)
        try:
            await loader.edit_text(stage, parse_mode="HTML")
        except BadRequest:
            pass
        except RetryAfter as exc:
            await asyncio.sleep(float(getattr(exc, "retry_after", 1)) + 0.3)
    await asyncio.sleep(0.15)
    return loader


def file_card_text(doc):
    emoji, cat_name = CATEGORY_META.get(doc.get("media_type", "movie"), ("📄", "File"))
    sz = format_bytes(doc.get("file_size")) or "Standard"
    lang = ", ".join(doc.get("languages") or []) or "Original"
    qual = doc.get("quality") or "HD"
    ep_line = f"🎞 <b>Episode:</b> {html.escape(doc['ep_label'])}\n" if doc.get("ep_label") else ""
    return (
        f"<b>✦ {html.escape(BRAND_NAME)} · SECURE DELIVERY</b>\n"
        f"{DIVIDER}\n\n"
        "✨ <b>Your File is Ready</b>\n\n"
        f"{emoji} <b>{html.escape(doc['title'])}</b>\n"
        f"📄 <code>{html.escape(doc['file_name'])}</code>\n"
        f"{ep_line}"
        f"📦 <b>Size:</b> {sz}  ·  <b>Quality:</b> {html.escape(qual)}\n"
        f"🌐 <b>Audio:</b> {html.escape(lang)}  ·  <b>Category:</b> {cat_name}\n"
        "🔒 <b>Verified Secure Delivery</b>\n"
        f"{DIVIDER}"
    )


def batch_card_text(batch_doc, total_size):
    count = len(batch_doc.get("file_ids") or [])
    return (
        f"<b>✦ {html.escape(BRAND_NAME)} · BUNDLE DELIVERY</b>\n"
        f"{DIVIDER}\n\n"
        "✨ <b>Your Collection is Ready</b>\n\n"
        f"📦 <b>{html.escape(batch_doc.get('title') or 'Collection')}</b>\n"
        f"🎞 <b>Files:</b> {count} items  ·  <b>Total Size:</b> {format_bytes(total_size) or 'N/A'}\n"
        "🔒 <b>Verified Secure Delivery</b>\n"
        f"{DIVIDER}"
    )


def thank_you_text(delay, is_batch=False):
    noun = "Files" if is_batch else "File"
    timer_line = ""
    if delay > 0:
        mins = max(1, delay // 60)
        timer_line = (
            f"\n⏳ <b>Ye {noun.lower()} {mins} min me delete {'hongi' if is_batch else 'hogi'}</b> — "
            "Saved Messages me forward karke save kar lo!"
        )
    return (
        f"<b>Delivered successfully ✅</b>\n{DIVIDER}\n\n"
        f"📌 Thank you for using <b>{html.escape(BRAND_NAME)}</b>.{timer_line}"
    )


def thank_you_keyboard(resend_cb, bot_username):
    rows = [[
        InlineKeyboardButton("🔁 Dobara Bhejo", callback_data=resend_cb),
        InlineKeyboardButton("⭐ Share Bot", url=bot_share_intent_url(bot_username)),
    ]]
    ch_url = get_channel_promo_url()
    if ch_url:
        rows.append([InlineKeyboardButton("📢 Channel Join", url=ch_url)])
    return InlineKeyboardMarkup(rows)


async def delete_messages_later(bot, chat_id, msg_ids, notice_id, resend_cb, bot_username, delay):
    await asyncio.sleep(delay)
    for mid in msg_ids:
        try:
            await bot.delete_message(chat_id, mid)
        except Exception:
            pass
    if notice_id:
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=notice_id,
                text=(
                    f"<b>⏳ Files Removed Automatically</b>\n{DIVIDER}\n\n"
                    "Delivered files chat se remove ho chuki hain.\n"
                    "Dobara chahiye toh <b>🔁 Dobara Bhejo</b> dabao."
                ),
                parse_mode="HTML",
                reply_markup=thank_you_keyboard(resend_cb, bot_username),
            )
        except Exception:
            pass


async def auto_clean_group_message(bot, chat_id, message_ids, delay):
    if delay <= 0:
        return
    await asyncio.sleep(delay)
    for mid in message_ids:
        try:
            await bot.delete_message(chat_id, mid)
        except Exception:
            pass


# ───────────────────────── Handlers: Start & Callbacks ─────────────────────────


def home_keyboard(is_owner=False):
    if not is_owner:
        rows = [
            [
                InlineKeyboardButton("🔥 Trending", callback_data="menu_trending"),
                InlineKeyboardButton("ℹ️ About", callback_data="menu_about"),
            ],
            [InlineKeyboardButton("📩 Contact Owner", url=SUPPORT_URL)],
        ]
        ch_url = get_channel_promo_url()
        if ch_url:
            rows.append([InlineKeyboardButton("📢 Join Official Channel", url=ch_url)])
        return InlineKeyboardMarkup(rows)

    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔥 Trending", callback_data="menu_trending"),
            InlineKeyboardButton("📡 Channels", callback_data="admin_channels"),
        ],
        [
            InlineKeyboardButton("📋 Requests", callback_data="admin_requests"),
            InlineKeyboardButton("🛠 Owner Panel", callback_data="menu_admin"),
        ],
        [InlineKeyboardButton("📚 Admin Guide", callback_data="menu_help")],
    ])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await allowed(update):
        return
    msg = update.effective_message
    user_id = update.effective_user.id

    if context.args:
        payload = context.args[0]
        if payload.startswith("f_"):
            oid = object_id(payload[2:])
            doc = media.find_one({"_id": oid}) if oid else None
            if not doc:
                await msg.reply_text(
                    f"<b>⚠️ File Not Found</b>\n{DIVIDER}\n\nYe file database se remove ho chuki hai.",
                    parse_mode="HTML",
                    reply_markup=error_keyboard(),
                )
                return
            await send_welcome_media(context.bot, user_id)
            loader = await play_loading_animation(msg, label="file")
            ctext = file_card_text(doc)
            cmarkup = InlineKeyboardMarkup([[
                InlineKeyboardButton("⬇️ Get File", callback_data=f"dl_get_{doc['_id']}"),
                InlineKeyboardButton("ℹ️ Details", callback_data=f"dl_info_{doc['_id']}"),
            ]])
            try:
                await safe_edit_message(loader, ctext, parse_mode="HTML", reply_markup=cmarkup)
            except Exception:
                await msg.reply_text(ctext, parse_mode="HTML", reply_markup=cmarkup)
            return

        if payload.startswith("b_"):
            btoken = payload[2:]
            bdoc = batches.find_one({"token": btoken})
            if not bdoc or not bdoc.get("file_ids"):
                await msg.reply_text(
                    f"<b>⚠️ Bundle Expired or Unavailable</b>\n{DIVIDER}\n\nPlease search again to get a fresh bundle.",
                    parse_mode="HTML",
                    reply_markup=error_keyboard(),
                )
                return
            docs = list(media.find({"_id": {"$in": bdoc["file_ids"]}}))
            total_sz = sum((d.get("file_size") or 0) for d in docs)
            await send_welcome_media(context.bot, user_id)
            loader = await play_loading_animation(msg, label="bundle")
            ctext = batch_card_text(bdoc, total_sz)
            cmarkup = InlineKeyboardMarkup([[
                InlineKeyboardButton(f"⬇️ Get All ({len(docs)})", callback_data=f"dl_bget_{btoken}"),
                InlineKeyboardButton("ℹ️ Details", callback_data=f"dl_binfo_{btoken}"),
            ]])
            try:
                await safe_edit_message(loader, ctext, parse_mode="HTML", reply_markup=cmarkup)
            except Exception:
                await msg.reply_text(ctext, parse_mode="HTML", reply_markup=cmarkup)
            return

    clear_pending_states(context)
    name = html.escape(update.effective_user.first_name or "there")
    if is_admin(user_id):
        await msg.reply_text(
            f"<b>✦ {html.escape(BRAND_NAME)} · AUTO-FILTER STUDIO</b>\n{DIVIDER}\n\n"
            f"Welcome back, <b>{name}</b> 👋\n\n"
            "• <b>Type any Movie / Web Series / TV Show name</b> right here to test search\n"
            "• <b>Add me to a Group</b> (make admin) for automatic group filtering\n"
            "• <b>Link Channels</b> with <code>/addchannel</code> for instant auto-indexing\n"
            "• <b>Forward files directly</b> to me anytime to index them!",
            parse_mode="HTML",
            reply_markup=home_keyboard(True),
        )
    else:
        await msg.reply_text(
            f"<b>✦ {html.escape(BRAND_NAME)} · SMART SEARCH BOT</b>\n{DIVIDER}\n\n"
            f"Hello, <b>{name}</b> 👋\n\n"
            "🎬 <b>Movies</b> · Quality &amp; Language Filters\n"
            "📺 <b>Web Series</b> · Season &amp; Episode Browser\n"
            "📡 <b>TV Shows</b> · Latest Episode &amp; Daily Feed\n\n"
            "🔎 <b>Simply type any name</b> right here to search!",
            parse_mode="HTML",
            reply_markup=home_keyboard(False),
        )


def admin_panel_text():
    maint = "🟡 ON" if is_maintenance_enabled() else "🟢 OFF"
    autodel = f"🟢 {max(1, get_auto_delete_delay() // 60)}m" if get_auto_delete_delay() > 0 else "🔴 OFF"
    fj = "🟢 ON" if get_force_join_config()["enabled"] else "🔴 OFF"
    welcome_s = "🟢 Set" if get_welcome_media() else "⚪ Not set"
    return (
        f"<b>🛠 {html.escape(BRAND_NAME)} · OWNER PANEL</b>\n{DIVIDER}\n\n"
        f"👥 <b>Users:</b> {users.count_documents({})}\n"
        f"🎬 <b>Movies:</b> {media.count_documents({'media_type': 'movie'})}\n"
        f"📺 <b>Web Series Files:</b> {media.count_documents({'media_type': 'series'})}\n"
        f"📡 <b>TV Show Files:</b> {media.count_documents({'media_type': 'tvshow'})}\n"
        f"📡 <b>Linked Channels:</b> {channels.count_documents({})}\n"
        f"🙋 <b>Pending Requests:</b> {requests_col.count_documents({'status': 'pending'})}\n"
        f"⏱ <b>Uptime:</b> {format_duration((now() - STARTED_AT).total_seconds())}\n\n"
        f"• Welcome Media: <b>{welcome_s}</b> | Auto-Delete: <b>{autodel}</b>\n"
        f"• Force Join: <b>{fj}</b> | Maintenance: <b>{maint}</b>"
    )


def admin_panel_keyboard():
    maint_lbl = "🛠 Maintenance: ON" if is_maintenance_enabled() else "🛠 Maintenance: OFF"
    ad_lbl = f"⏳ Auto-Delete: {max(1, get_auto_delete_delay() // 60)}m" if get_auto_delete_delay() > 0 else "⏳ Auto-Delete: OFF"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🎬 Welcome Media", callback_data="admin_welcome_media"),
            InlineKeyboardButton("📢 Force Join", callback_data="admin_force_join"),
        ],
        [
            InlineKeyboardButton(maint_lbl, callback_data="admin_maint_toggle"),
            InlineKeyboardButton(ad_lbl, callback_data="admin_autodel_toggle"),
        ],
        [
            InlineKeyboardButton("📡 Linked Channels", callback_data="admin_channels"),
            InlineKeyboardButton("📋 User Requests", callback_data="admin_requests"),
        ],
        [InlineKeyboardButton("📊 Refresh", callback_data="menu_admin"),
         InlineKeyboardButton("🏠 Home", callback_data="menu_home")],
    ])


def force_join_admin_text():
    cfg = get_force_join_config()
    status = "ENABLED 🟢" if cfg["enabled"] else "DISABLED 🔴"
    return (
        f"<b>📢 FORCE JOIN SETTINGS</b>\n{DIVIDER}\n\n"
        f"• Status: <b>{status}</b>\n"
        f"• Channel: <code>{html.escape(cfg['channel'] or 'Not set')}</code>\n"
        f"• URL: {html.escape(cfg['url'] or 'Not set')}"
    )


def force_join_admin_keyboard():
    cfg = get_force_join_config()
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"Force Join: {'🟢 ON' if cfg['enabled'] else '🔴 OFF'}", callback_data="admin_fj_toggle")],
        [
            InlineKeyboardButton("✏️ Set Channel", callback_data="admin_fj_set_channel"),
            InlineKeyboardButton("🔗 Set Join URL", callback_data="admin_fj_set_url"),
        ],
        [InlineKeyboardButton("⬅️ Owner Panel", callback_data="menu_admin")],
    ])


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = update.effective_user.id
    data = query.data

    if data == "af_noop":
        await query.answer()
        return

    # ── Auto-Filter Search Navigation (Works in Groups & DM) ──
    if data.startswith("af_"):
        if not await allowed(update, reply=False, check_force_join=False):
            await query.answer("Access unavailable.", show_alert=True)
            return

        parts = data.split("_")
        action = parts[1]

        if action == "cat" and len(parts) >= 4:
            sid, cat = parts[2], parts[3]
            sess = get_search_sessions(context).get(sid)
            if not sess:
                await query.answer("Search expired. Type query again.", show_alert=True)
                return
            sess["cat"] = cat
            sess["qual"] = "all"
            sess["page"] = 0
            text, markup = await render_search_view(context, sid)
            await query.answer()
            await safe_edit_message(query, text, parse_mode="HTML", reply_markup=markup)
            return

        if action == "q" and len(parts) >= 4:
            sid, qual = parts[2], parts[3]
            sess = get_search_sessions(context).get(sid)
            if not sess:
                await query.answer("Search expired. Type query again.", show_alert=True)
                return
            sess["qual"] = qual
            sess["page"] = 0
            text, markup = await render_search_view(context, sid)
            await query.answer()
            await safe_edit_message(query, text, parse_mode="HTML", reply_markup=markup)
            return

        if action == "pg" and len(parts) >= 4:
            sid, page = parts[2], int(parts[3])
            sess = get_search_sessions(context).get(sid)
            if not sess:
                await query.answer("Search expired.", show_alert=True)
                return
            sess["page"] = page
            text, markup = await render_search_view(context, sid)
            await query.answer()
            await safe_edit_message(query, text, parse_mode="HTML", reply_markup=markup)
            return

        if action == "back" and len(parts) >= 3:
            sid = parts[2]
            text, markup = await render_search_view(context, sid)
            await query.answer()
            await safe_edit_message(query, text, parse_mode="HTML", reply_markup=markup)
            return

        if action == "ser" and len(parts) >= 4:
            sid, g_idx = parts[2], int(parts[3])
            text, markup = await render_series_seasons_view(context, sid, g_idx)
            await query.answer()
            await safe_edit_message(query, text, parse_mode="HTML", reply_markup=markup)
            return

        if action == "szn" and len(parts) >= 5:
            sid, g_idx, snum = parts[2], int(parts[3]), int(parts[4])
            text, markup = await render_series_episodes_view(context, sid, g_idx, snum, page=0)
            await query.answer()
            await safe_edit_message(query, text, parse_mode="HTML", reply_markup=markup)
            return

        if action == "sep" and len(parts) >= 6:
            sid, g_idx, snum, pg = parts[2], int(parts[3]), int(parts[4]), int(parts[5])
            text, markup = await render_series_episodes_view(context, sid, g_idx, snum, page=pg)
            await query.answer()
            await safe_edit_message(query, text, parse_mode="HTML", reply_markup=markup)
            return

        if action == "tv" and len(parts) >= 4:
            sid, g_idx = parts[2], int(parts[3])
            text, markup = await render_tvshow_view(context, sid, g_idx, page=0)
            await query.answer()
            await safe_edit_message(query, text, parse_mode="HTML", reply_markup=markup)
            return

        if action == "tvp" and len(parts) >= 5:
            sid, g_idx, pg = parts[2], int(parts[3]), int(parts[4])
            text, markup = await render_tvshow_view(context, sid, g_idx, page=pg)
            await query.answer()
            await safe_edit_message(query, text, parse_mode="HTML", reply_markup=markup)
            return

        if action == "dym" and len(parts) >= 4:
            sid, s_idx = parts[2], int(parts[3])
            sess = get_search_sessions(context).get(sid)
            if not sess or s_idx >= len(sess.get("suggestions", [])):
                await query.answer("Suggestion expired.", show_alert=True)
                return
            suggested = sess["suggestions"][s_idx]
            new_sid = create_search_session(context, suggested)
            text, markup = await render_search_view(context, new_sid)
            await query.answer()
            await safe_edit_message(query, text, parse_mode="HTML", reply_markup=markup)
            return

        if action == "req" and len(parts) >= 3:
            sid = parts[2]
            sess = get_search_sessions(context).get(sid)
            req_title = sess["query"] if sess else "Unknown"
            requests_col.insert_one({
                "user_id": user_id,
                "username": update.effective_user.username,
                "query": req_title,
                "status": "pending",
                "created_at": now(),
            })
            await query.answer("✅ Request sent to owner!", show_alert=True)
            await safe_edit_message(
                query,
                f"<b>🙋 Request Submitted!</b>\n{DIVIDER}\n\n"
                f"Title: <code>{html.escape(req_title)}</code>\n"
                "Owner ko notify kar diya gaya hai. Upload hote hi aap dubara search kar sakte ho!",
                parse_mode="HTML",
            )
            for admin_id in ADMINS:
                try:
                    await context.bot.send_message(
                        chat_id=admin_id,
                        text=(
                            f"<b>🙋 NEW CONTENT REQUEST</b>\n{DIVIDER}\n\n"
                            f"📌 <b>Title:</b> <code>{html.escape(req_title)}</code>\n"
                            f"👤 <b>User:</b> <code>{user_id}</code>"
                        ),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            return

        if action == "tr" and len(parts) >= 3:
            # Trending button click -> runs search
            idx = int(parts[2])
            top_rows = list(searches.find({}).sort("count", -1).limit(10))
            if idx >= len(top_rows):
                await query.answer("Trending item expired.", show_alert=True)
                return
            q = top_rows[idx]["display"]
            new_sid = create_search_session(context, q)
            text, markup = await render_search_view(context, new_sid)
            await query.answer()
            await safe_edit_message(query, text, parse_mode="HTML", reply_markup=markup)
            return

    # ── End-User Download Delivery Callbacks ──
    if data.startswith(("dl_get_", "dl_info_", "dl_resend_", "dl_bget_", "dl_binfo_", "dl_bresend_")):
        if not await allowed(update, reply=False):
            if not await has_joined(context.bot, user_id):
                await query.answer("Pehle required channel join karo!", show_alert=True)
                await query.message.reply_text(
                    f"<b>📢 Channel Membership Required</b>\n{DIVIDER}\n\nJoin our channel first, then tap Verify.",
                    parse_mode="HTML",
                    reply_markup=force_join_keyboard(),
                )
            else:
                await query.answer("Access unavailable.", show_alert=True)
            return

        # Single File Info
        if data.startswith("dl_info_"):
            oid = object_id(data[len("dl_info_"):])
            doc = media.find_one({"_id": oid}) if oid else None
            if not doc:
                await query.answer("File not found.", show_alert=True)
                return
            delay = get_auto_delete_delay()
            tstr = f"{max(1, delay // 60)} min" if delay > 0 else "Disabled"
            popup = (
                f"📄 {doc['title'][:42]}\n"
                f"📦 {format_bytes(doc.get('file_size')) or 'N/A'} · {doc.get('quality') or 'HD'}\n"
                f"📥 Downloads: {doc.get('download_count', 0)}\n"
                f"⏳ Auto-Delete: {tstr}\n"
                f"🔒 {BRAND_NAME} Vault"
            )[:198]
            await query.answer(popup, show_alert=True)
            return

        # Bundle Info
        if data.startswith("dl_binfo_"):
            btoken = data[len("dl_binfo_"):]
            bdoc = batches.find_one({"token": btoken})
            if not bdoc:
                await query.answer("Bundle expired.", show_alert=True)
                return
            delay = get_auto_delete_delay()
            tstr = f"{max(1, delay // 60)} min" if delay > 0 else "Disabled"
            popup = (
                f"📦 {bdoc.get('title', 'Bundle')[:45]}\n"
                f"🎞 Files: {len(bdoc.get('file_ids') or [])}\n"
                f"📥 Opens: {bdoc.get('download_count', 0)}\n"
                f"⏳ Auto-Delete: {tstr}\n"
                f"🔒 {BRAND_NAME} Vault"
            )[:198]
            await query.answer(popup, show_alert=True)
            return

        # Single File Delivery / Resend
        if data.startswith(("dl_get_", "dl_resend_")):
            is_resend = data.startswith("dl_resend_")
            fid_str = data[len("dl_resend_") if is_resend else len("dl_get_"):]
            oid = object_id(fid_str)
            doc = media.find_one({"_id": oid}) if oid else None
            if not doc:
                await query.answer("File unavailable.", show_alert=True)
                return
            await query.answer("📤 Sending file…" if not is_resend else "🔁 Resending file…")
            if not is_resend:
                try:
                    await query.edit_message_reply_markup(
                        reply_markup=InlineKeyboardMarkup([[
                            InlineKeyboardButton("✅ Sent (Tap to Resend)", callback_data=f"dl_resend_{fid_str}"),
                            InlineKeyboardButton("ℹ️ Details", callback_data=f"dl_info_{fid_str}"),
                        ]])
                    )
                except Exception:
                    pass
            sent_msg = await send_file_doc(context.bot, user_id, doc)
            media.update_one({"_id": doc["_id"]}, {"$inc": {"download_count": 1}})
            delay = get_auto_delete_delay()
            bot_username = await resolve_bot_username(context)
            resend_cb = f"dl_resend_{fid_str}"
            notice = await context.bot.send_message(
                chat_id=user_id,
                text=thank_you_text(delay, is_batch=False),
                parse_mode="HTML",
                reply_markup=thank_you_keyboard(resend_cb, bot_username),
            )
            if delay > 0:
                context.application.create_task(
                    delete_messages_later(
                        context.bot, user_id, [sent_msg.message_id], notice.message_id, resend_cb, bot_username, delay
                    )
                )
            return

        # Bundle Delivery / Resend
        is_resend = data.startswith("dl_bresend_")
        btoken = data[len("dl_bresend_") if is_resend else len("dl_bget_"):]
        bdoc = batches.find_one({"token": btoken})
        if not bdoc or not bdoc.get("file_ids"):
            await query.answer("Bundle expired.", show_alert=True)
            return
        docs = list(media.find({"_id": {"$in": bdoc["file_ids"]}}))
        by_id = {str(d["_id"]): d for d in docs}
        ordered = [by_id[str(fid)] for fid in bdoc["file_ids"] if str(fid) in by_id]
        if not ordered:
            await query.answer("Files unavailable.", show_alert=True)
            return
        await query.answer(f"📤 Sending {len(ordered)} files…")
        if not is_resend:
            try:
                await query.edit_message_reply_markup(
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("✅ Sent (Tap to Resend)", callback_data=f"dl_bresend_{btoken}"),
                        InlineKeyboardButton("ℹ️ Details", callback_data=f"dl_binfo_{btoken}"),
                    ]])
                )
            except Exception:
                pass
        sent_ids = []
        for idx, d in enumerate(ordered):
            m = await send_file_doc(context.bot, user_id, d)
            sent_ids.append(m.message_id)
            if idx + 1 < len(ordered):
                await asyncio.sleep(0.15)
        batches.update_one({"_id": bdoc["_id"]}, {"$inc": {"download_count": 1}})
        delay = get_auto_delete_delay()
        bot_username = await resolve_bot_username(context)
        resend_cb = f"dl_bresend_{btoken}"
        notice = await context.bot.send_message(
            chat_id=user_id,
            text=thank_you_text(delay, is_batch=True),
            parse_mode="HTML",
            reply_markup=thank_you_keyboard(resend_cb, bot_username),
        )
        if delay > 0:
            context.application.create_task(
                delete_messages_later(context.bot, user_id, sent_ids, notice.message_id, resend_cb, bot_username, delay)
            )
        return

    # ── Join Check ──
    if data == "menu_check_join":
        if await has_joined(context.bot, user_id):
            await query.answer("Membership verified!")
            await safe_edit_message(
                query,
                f"<b>✅ Verified!</b>\n{DIVIDER}\n\nAb apni file ya search dobara open karo.",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Home", callback_data="menu_home")]]),
            )
        else:
            await query.answer("Channel join karke phir try karo.", show_alert=True)
        return

    # ── Force Join Admin Settings ──
    if data.startswith("admin_fj_") or data == "admin_force_join":
        if not is_admin(user_id):
            await query.answer("Owner only.", show_alert=True)
            return
        if data == "admin_fj_toggle":
            cfg = get_force_join_config()
            if not cfg["enabled"] and (not cfg["channel"] or not cfg["url"]):
                await query.answer("Set both Channel and Join URL first.", show_alert=True)
                await safe_edit_message(query, force_join_admin_text(), parse_mode="HTML", reply_markup=force_join_admin_keyboard())
                return
            settings.update_one({"_id": "force_join"}, {"$set": {"enabled": not cfg["enabled"]}}, upsert=True)
            await query.answer("Force Join updated.")
            await safe_edit_message(query, force_join_admin_text(), parse_mode="HTML", reply_markup=force_join_admin_keyboard())
            return
        if data == "admin_fj_set_channel":
            clear_pending_states(context)
            context.user_data["admin_waiting_force_join"] = "channel"
            await query.answer()
            await safe_edit_message(
                query,
                "<b>✏️ SET FORCE JOIN CHANNEL</b>\n\nSend <code>@username</code> or numeric ID (<code>-100...</code>).\nCancel: /cancel",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="admin_force_join")]]),
            )
            return
        if data == "admin_fj_set_url":
            clear_pending_states(context)
            context.user_data["admin_waiting_force_join"] = "url"
            await query.answer()
            await safe_edit_message(
                query,
                "<b>🔗 SET JOIN URL</b>\n\nSend <code>https://t.me/...</code> link.\nCancel: /cancel",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="admin_force_join")]]),
            )
            return
        await query.answer()
        await safe_edit_message(query, force_join_admin_text(), parse_mode="HTML", reply_markup=force_join_admin_keyboard())
        return

    # ── Welcome Media Settings ──
    if data in ("admin_welcome_media", "admin_welcome_clear"):
        if not is_admin(user_id):
            await query.answer("Owner only.", show_alert=True)
            return
        if data == "admin_welcome_clear":
            settings.delete_one({"_id": "welcome_media"})
            clear_pending_states(context)
            await query.answer("Welcome media removed.")
            await safe_edit_message(query, admin_panel_text(), parse_mode="HTML", reply_markup=admin_panel_keyboard())
            return
        clear_pending_states(context)
        context.user_data["admin_waiting_welcome_media"] = True
        await query.answer()
        await safe_edit_message(
            query,
            f"<b>🎬 SET WELCOME MEDIA</b>\n{DIVIDER}\n\nSend a short <b>GIF, Video, or Photo</b> now.\nCancel: /cancel",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🗑 Remove", callback_data="admin_welcome_clear")],
                [InlineKeyboardButton("⬅️ Owner Panel", callback_data="menu_admin")],
            ]),
        )
        return

    if data in ("admin_maint_toggle", "admin_autodel_toggle", "admin_channels", "admin_requests", "admin_req_clear"):
        if not is_admin(user_id):
            await query.answer("Owner only.", show_alert=True)
            return
        if data == "admin_maint_toggle":
            new_s = not is_maintenance_enabled()
            settings.update_one({"_id": "maintenance"}, {"$set": {"enabled": new_s, "updated_at": now()}}, upsert=True)
            await query.answer(f"Maintenance {'ON' if new_s else 'OFF'}.")
            await safe_edit_message(query, admin_panel_text(), parse_mode="HTML", reply_markup=admin_panel_keyboard())
            return
        if data == "admin_autodel_toggle":
            new_e = get_auto_delete_delay() <= 0
            settings.update_one({"_id": "auto_delete"}, {"$set": {"enabled": new_e, "delay": AUTO_DELETE_SECONDS}}, upsert=True)
            await query.answer(f"Auto-Delete {'ON' if new_e else 'OFF'}.")
            await safe_edit_message(query, admin_panel_text(), parse_mode="HTML", reply_markup=admin_panel_keyboard())
            return
        if data == "admin_channels":
            rows = list(channels.find({}).sort("created_at", -1))
            if not rows:
                body = f"<b>📡 LINKED CHANNELS</b>\n{DIVIDER}\n\nNo channels linked yet.\nUse <code>/addchannel movie|series|tvshow|auto</code>."
            else:
                lines = [f"<b>📡 LINKED INDEXING CHANNELS</b>\n{DIVIDER}"]
                for c in rows:
                    em, lbl = CATEGORY_META.get(c.get("category", "auto"), ("🤖", "Auto"))
                    lines.append(f"\n• <b>{html.escape(c.get('title') or str(c['chat_id']))}</b>\n  Category: {em} {lbl} | ID: <code>{c['chat_id']}</code>")
                body = "\n".join(lines)
            await query.answer()
            await safe_edit_message(
                query,
                body,
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Owner Panel", callback_data="menu_admin")]]),
            )
            return
        if data == "admin_req_clear":
            requests_col.update_many({"status": "pending"}, {"$set": {"status": "done"}})
            await query.answer("All requests marked done.")
        else:
            await query.answer()
        reqs = list(requests_col.find({"status": "pending"}).sort("created_at", -1).limit(10))
        if not reqs:
            body = f"<b>📋 USER REQUESTS</b>\n{DIVIDER}\n\nNo pending requests."
        else:
            lines = [f"<b>📋 PENDING USER REQUESTS</b>\n{DIVIDER}"]
            for i, r in enumerate(reqs, 1):
                lines.append(f"\n{i}. <code>{html.escape(r['query'])}</code> (User: <code>{r['user_id']}</code>)")
            body = "\n".join(lines)
        await safe_edit_message(
            query,
            body,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Clear All", callback_data="admin_req_clear")],
                [InlineKeyboardButton("⬅️ Owner Panel", callback_data="menu_admin")],
            ]),
        )
        return

    # ── General Menu Callbacks ──
    await query.answer()

    if data == "menu_trending":
        top = list(searches.find({}).sort("count", -1).limit(8))
        if not top:
            await safe_edit_message(
                query,
                f"<b>🔥 TRENDING SEARCHES</b>\n{DIVIDER}\n\nAbhi koi trending search nahi hai. Search shuru karo!",
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Home", callback_data="menu_home")]]),
            )
            return
        rows = [[InlineKeyboardButton(f"🔥 {r['display']} ({r['count']})", callback_data=f"af_tr_{i}")] for i, r in enumerate(top)]
        rows.append([InlineKeyboardButton("🏠 Home", callback_data="menu_home")])
        await safe_edit_message(
            query,
            f"<b>🔥 TOP TRENDING SEARCHES</b>\n{DIVIDER}\n\nTap any title to browse instantly:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(rows),
        )
    elif data == "menu_about":
        await safe_edit_message(
            query,
            f"<b>ℹ️ ABOUT {html.escape(BRAND_NAME)}</b>\n{DIVIDER}\n\n"
            "🎬 <b>Movies:</b> Smart quality &amp; language filters\n"
            "📺 <b>Web Series:</b> Clean Season → Episode navigator\n"
            "📡 <b>TV Shows:</b> Latest Episode &amp; Daily Binge hub\n"
            "💡 <b>Smart Search:</b> Typo suggestions + Request system",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📩 Contact Owner", url=SUPPORT_URL)],
                [InlineKeyboardButton("🔙 Back", callback_data="menu_home")],
            ]),
        )
    elif data == "menu_help":
        if not is_admin(user_id):
            return
        await safe_edit_message(
            query,
            f"<b>📚 OWNER GUIDE</b>\n{DIVIDER}\n\n"
            "• <b>Auto-Index Channel:</b> Add bot as admin in channel → <code>/addchannel movie|series|tvshow|auto</code> → forward any post from it\n"
            "• <b>Index Old Posts:</b> <code>/indexlinks FIRST_LINK LAST_LINK</code>\n"
            "• <b>Direct Upload:</b> Forward/send files directly in DM\n"
            "• <b>Delete by Title:</b> <code>/deltitle Title</code> • <code>/stats</code> • <code>/broadcast</code>",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Home", callback_data="menu_home")]]),
        )
    elif data == "menu_admin":
        if not is_admin(user_id):
            return
        await safe_edit_message(query, admin_panel_text(), parse_mode="HTML", reply_markup=admin_panel_keyboard())
    elif data == "menu_home":
        clear_pending_states(context)
        name = html.escape(update.effective_user.first_name or "there")
        if is_admin(user_id):
            await safe_edit_message(
                query,
                f"<b>✦ {html.escape(BRAND_NAME)} · AUTO-FILTER STUDIO</b>\n{DIVIDER}\n\nWelcome, <b>{name}</b> 👋\nType any title to search or manage the vault below:",
                parse_mode="HTML",
                reply_markup=home_keyboard(True),
            )
        else:
            await safe_edit_message(
                query,
                f"<b>✦ {html.escape(BRAND_NAME)} · SMART SEARCH BOT</b>\n{DIVIDER}\n\nHello, <b>{name}</b> 👋\nSimply type any Movie, Web Series, or TV Show name to search!",
                parse_mode="HTML",
                reply_markup=home_keyboard(False),
            )


# ───────────────────────── Message & Indexing Handlers ─────────────────────────


async def handle_channel_post(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Automatically index any media posted to linked channels."""
    post = update.channel_post
    if not post or not post.chat:
        return
    ch = channels.find_one({"chat_id": post.chat.id})
    if not ch:
        return
    doc = extract_media_doc(post, forced_category=ch.get("category", "auto"))
    if not doc:
        return
    _, is_new = upsert_indexed_file(doc)
    log.info("%s channel file: %s (%s)", "Indexed" if is_new else "Updated", doc["title"], doc["media_type"])


async def handle_search_query(update: Update, context: ContextTypes.DEFAULT_TYPE, query_text: str):
    msg = update.effective_message
    q_clean = re.sub(r"\s+", " ", query_text.strip())
    if len(q_clean) < 2 or len(q_clean) > 80:
        return

    # Track trending searches
    qkey = q_clean.lower()
    searches.update_one(
        {"query_key": qkey},
        {"$set": {"display": q_clean, "last_searched_at": now()}, "$inc": {"count": 1}},
        upsert=True,
    )

    sid = create_search_session(context, q_clean)
    text, markup = await render_search_view(context, sid)
    sent = await msg.reply_text(text, parse_mode="HTML", reply_markup=markup)

    # Auto-clean group messages so groups remain clutter-free
    if msg.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP) and GROUP_RESULT_TTL > 0:
        context.application.create_task(
            auto_clean_group_message(context.bot, msg.chat.id, [sent.message_id], GROUP_RESULT_TTL)
        )


async def handle_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await allowed(update, check_force_join=False):
        return
    msg = update.effective_message
    uid = update.effective_user.id
    if not msg:
        return

    # ── Admin Interactive Flows ──
    if is_admin(uid):
        if context.user_data.get("admin_waiting_welcome_media"):
            if msg.animation:
                fid, mtype = msg.animation.file_id, "animation"
            elif msg.video:
                fid, mtype = msg.video.file_id, "video"
            elif msg.photo:
                fid, mtype = msg.photo[-1].file_id, "photo"
            else:
                await msg.reply_text("⚠️ Send a GIF, Video, or Photo (or /cancel).")
                return
            settings.update_one({"_id": "welcome_media"}, {"$set": {"file_id": fid, "media_type": mtype}}, upsert=True)
            context.user_data.pop("admin_waiting_welcome_media", None)
            await msg.reply_text(f"✅ Welcome <b>{mtype.upper()}</b> saved!", parse_mode="HTML", reply_markup=admin_panel_keyboard())
            return

        waiting_fj = context.user_data.get("admin_waiting_force_join")
        if waiting_fj:
            val = (msg.text or "").strip()
            if waiting_fj == "channel":
                if not (val.startswith("@") or val.lstrip("-").isdigit()):
                    await msg.reply_text("Send @username or numeric ID (-100...).")
                    return
                settings.update_one({"_id": "force_join"}, {"$set": {"channel": val}}, upsert=True)
            else:
                if not val.startswith(("https://t.me/", "http://t.me/")):
                    await msg.reply_text("Send valid https://t.me/... link.")
                    return
                settings.update_one({"_id": "force_join"}, {"$set": {"url": val}}, upsert=True)
            context.user_data.pop("admin_waiting_force_join", None)
            await msg.reply_text("✅ Updated!\n\n" + force_join_admin_text(), parse_mode="HTML", reply_markup=force_join_admin_keyboard())
            return

        waiting_cat = context.user_data.get("admin_waiting_channel_cat")
        if waiting_cat:
            origin = getattr(msg, "forward_origin", None)
            if not origin or not getattr(origin, "chat", None):
                await msg.reply_text("⚠️ Forward any post from your target channel (with forward tag), or /cancel.")
                return
            chat = origin.chat
            channels.update_one(
                {"chat_id": chat.id},
                {
                    "$set": {
                        "title": chat.title or str(chat.id),
                        "username": getattr(chat, "username", None),
                        "category": waiting_cat,
                        "added_by": uid,
                    },
                    "$setOnInsert": {"created_at": now()},
                },
                upsert=True,
            )
            context.user_data.pop("admin_waiting_channel_cat", None)
            em, lbl = CATEGORY_META.get(waiting_cat, ("🤖", "Auto"))
            await msg.reply_text(
                f"✅ Channel <b>{html.escape(chat.title or str(chat.id))}</b> linked as <b>{em} {lbl}</b>!\n"
                "Make sure bot is admin in that channel. Every new file posted there will auto-index.",
                parse_mode="HTML",
            )
            return

        # Direct Media Upload / Forward -> Auto-Index into Vault
        doc = extract_media_doc(msg, forced_category="auto", indexed_by=uid)
        if doc:
            doc_id, is_new = upsert_indexed_file(doc)
            em, lbl = CATEGORY_META.get(doc["media_type"], ("📄", "File"))
            ep_info = f" · {doc['ep_label']}" if doc.get("ep_label") else ""
            q_info = f" · {doc['quality']}" if doc.get("quality") else ""
            await msg.reply_text(
                f"<b>{'✅ Indexed' if is_new else '♻️ Updated'}</b>\n"
                f"{em} <b>{html.escape(doc['title'])}</b>{ep_info}{q_info}\n"
                f"Category: <b>{lbl}</b> | ID: <code>{doc_id}</code>",
                parse_mode="HTML",
            )
            return

    if msg.text and not msg.text.startswith("/"):
        await handle_search_query(update, context, msg.text)


async def handle_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await allowed(update, reply=False, check_force_join=False):
        return
    msg = update.effective_message
    if not msg or not msg.text or msg.text.startswith("/"):
        return
    # Ignore very noisy chat sentences (> 6 words) unless using /find
    words = msg.text.strip().split()
    if len(words) > 6:
        return
    await handle_search_query(update, context, msg.text)


# ───────────────────────── Inline Search (@botname query) ─────────────────────────


async def inline_query_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    iq = update.inline_query
    if not iq:
        return
    q = (iq.query or "").strip()
    if len(q) < 2:
        return
    docs = list(media.find(build_query_filter(q, "all", "all")).sort("created_at", -1).limit(20))
    bot_username = await resolve_bot_username(context)
    results = []
    for d in docs:
        em, lbl = CATEGORY_META.get(d.get("media_type", "movie"), ("📄", "File"))
        sz = format_bytes(d.get("file_size"))
        desc = " · ".join(x for x in (lbl, d.get("ep_label"), d.get("quality"), sz) if x)
        link = bot_deep_link(bot_username, f"f_{d['_id']}")
        results.append(
            InlineQueryResultArticle(
                id=str(d["_id"]),
                title=f"{em} {d['title']}",
                description=desc,
                input_message_content=InputTextMessageContent(
                    f"<b>{em} {html.escape(d['title'])}</b>\n📦 {html.escape(desc)}",
                    parse_mode="HTML",
                ),
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬇️ Get File", url=link)]]),
            )
        )
    await iq.answer(results, cache_time=15, is_personal=False)


# ───────────────────────── Admin & Utility Commands ─────────────────────────


async def find_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await allowed(update, check_force_join=False):
        return
    q = " ".join(context.args).strip()
    if not q:
        await update.effective_message.reply_text("Usage: <code>/find Movie or Show Name</code>", parse_mode="HTML")
        return
    await handle_search_query(update, context, q)


async def trending_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await allowed(update, check_force_join=False):
        return
    top = list(searches.find({}).sort("count", -1).limit(10))
    if not top:
        await update.effective_message.reply_text("No trending searches yet.")
        return
    rows = [[InlineKeyboardButton(f"🔥 {r['display']} ({r['count']})", callback_data=f"af_tr_{i}")] for i, r in enumerate(top)]
    await update.effective_message.reply_text(
        f"<b>🔥 TOP TRENDING SEARCHES</b>\n{DIVIDER}",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def addchannel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await allowed(update) or not await admin_only(update):
        return
    cat = context.args[0].lower() if context.args else "auto"
    if cat not in ("auto", "movie", "series", "tvshow"):
        await update.effective_message.reply_text(
            "Usage: <code>/addchannel auto|movie|series|tvshow</code>",
            parse_mode="HTML",
        )
        return
    clear_pending_states(context)
    context.user_data["admin_waiting_channel_cat"] = cat
    em, lbl = CATEGORY_META.get(cat, ("🤖", "Auto-Detect"))
    await update.effective_message.reply_text(
        f"<b>📡 LINK CHANNEL ({em} {lbl})</b>\n\n"
        "Forward any post from your channel right here (with forward tag visible).\nCancel: /cancel",
        parse_mode="HTML",
    )


async def indexlinks_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Pure Bot API historical indexer: /indexlinks FIRST_POST_LINK LAST_POST_LINK [category]."""
    if not await allowed(update) or not await admin_only(update):
        return
    msg = update.effective_message
    if len(context.args) < 2:
        await msg.reply_text(
            "Usage:\n<code>/indexlinks FIRST_LINK LAST_LINK [auto|movie|series|tvshow]</code>\n\n"
            "Example:\n<code>/indexlinks https://t.me/mychannel/10 https://t.me/mychannel/150 series</code>",
            parse_mode="HTML",
        )
        return

    first = parse_post_link(context.args[0])
    last = parse_post_link(context.args[1])
    cat = context.args[2].lower() if len(context.args) >= 3 else "auto"
    if cat not in ("auto", "movie", "series", "tvshow"):
        await msg.reply_text("Category must be: auto, movie, series, or tvshow.")
        return
    if not first or not last or str(first[0]) != str(last[0]) or last[1] < first[1]:
        await msg.reply_text("❌ Provide valid start & end links from the same channel.")
        return

    total = last[1] - first[1] + 1
    if total > INDEX_RANGE_LIMIT:
        await msg.reply_text(f"❌ Maximum {INDEX_RANGE_LIMIT} posts per batch. Run in chunks of {INDEX_RANGE_LIMIT}.")
        return

    status = await msg.reply_text(f"⏳ Indexing {total} posts… (0% done)")
    indexed = updated = skipped = 0
    uid = update.effective_user.id

    for idx, mid in enumerate(range(first[1], last[1] + 1), 1):
        try:
            fwd = await tg_call(
                context.bot.forward_message,
                chat_id=uid,
                from_chat_id=normalize_chat_id(first[0]),
                message_id=mid,
                disable_notification=True,
            )
            doc = extract_media_doc(fwd, forced_category=cat, indexed_by=uid)
            try:
                await context.bot.delete_message(uid, fwd.message_id)
            except Exception:
                pass
            if doc:
                doc["source_chat_id"] = first[0]
                doc["source_message_id"] = mid
                _, is_new = upsert_indexed_file(doc)
                if is_new:
                    indexed += 1
                else:
                    updated += 1
            else:
                skipped += 1
        except Exception:
            skipped += 1

        if idx % 20 == 0 or idx == total:
            try:
                pct = int((idx / total) * 100)
                await status.edit_text(f"⏳ Indexing posts… {pct}% ({idx}/{total})")
            except Exception:
                pass
        await asyncio.sleep(0.15)

    await status.edit_text(
        f"<b>✅ INDEXING COMPLETE</b>\n{DIVIDER}\n\n"
        f"🆕 <b>Newly Indexed:</b> {indexed}\n"
        f"♻️ <b>Updated:</b> {updated}\n"
        f"⏭ <b>Skipped (no media/deleted):</b> {skipped}",
        parse_mode="HTML",
    )


async def deltitle_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await allowed(update) or not await admin_only(update):
        return
    q = " ".join(context.args).strip()
    if not q:
        await update.effective_message.reply_text("Usage: <code>/deltitle Exact or Partial Title</code>", parse_mode="HTML")
        return
    res = media.delete_many({"title": {"$regex": re.escape(q), "$options": "i"}})
    await update.effective_message.reply_text(f"🗑 Deleted <b>{res.deleted_count}</b> indexed files matching <code>{html.escape(q)}</code>.", parse_mode="HTML")


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await allowed(update) or not await admin_only(update):
        return
    clear_pending_states(context)
    await update.effective_message.reply_text("✅ Cancelled.")


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await allowed(update) or not await admin_only(update):
        return
    await update.effective_message.reply_text(admin_panel_text(), parse_mode="HTML", reply_markup=admin_panel_keyboard())


async def ban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await allowed(update) or not await admin_only(update):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: <code>/ban USER_ID</code>", parse_mode="HTML")
        return
    uid = int(context.args[0])
    bans.update_one({"user_id": uid}, {"$set": {"user_id": uid, "created_at": now()}}, upsert=True)
    await update.effective_message.reply_text(f"🚫 User <code>{uid}</code> banned.", parse_mode="HTML")


async def unban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await allowed(update) or not await admin_only(update):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: <code>/unban USER_ID</code>", parse_mode="HTML")
        return
    bans.delete_one({"user_id": int(context.args[0])})
    await update.effective_message.reply_text(f"✅ User <code>{context.args[0]}</code> unbanned.", parse_mode="HTML")


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await allowed(update) or not await admin_only(update):
        return
    msg = update.effective_message
    text = " ".join(context.args).strip()
    if not msg.reply_to_message and not text:
        await msg.reply_text("Usage: <code>/broadcast Message</code> or reply to a post.", parse_mode="HTML")
        return
    targets = [r["user_id"] for r in users.find({}, {"user_id": 1})]
    sent = failed = 0
    status = await msg.reply_text(f"📣 Broadcasting to {len(targets)} users…")
    for uid in targets:
        try:
            if msg.reply_to_message:
                await tg_call(context.bot.copy_message, chat_id=uid, from_chat_id=msg.chat_id, message_id=msg.reply_to_message.message_id)
            else:
                await tg_call(context.bot.send_message, chat_id=uid, text=text)
            sent += 1
        except Exception:
            failed += 1
        if (sent + failed) % 25 == 0:
            await asyncio.sleep(1)
    await status.edit_text(f"✅ Broadcast complete · Sent: {sent} · Failed: {failed}")


async def health(request):
    return web.json_response({"status": "ok", "service": f"{BRAND_NAME.lower()}-autofilter"})


# ───────────────────────── Application Entrypoint ─────────────────────────


async def main():
    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("find", find_cmd))
    app.add_handler(CommandHandler("trending", trending_cmd))
    app.add_handler(CommandHandler("addchannel", addchannel_cmd))
    app.add_handler(CommandHandler("indexlinks", indexlinks_cmd))
    app.add_handler(CommandHandler("deltitle", deltitle_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("ban", ban_cmd))
    app.add_handler(CommandHandler("unban", unban_cmd))
    app.add_handler(CommandHandler("broadcast", broadcast_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))

    app.add_handler(CallbackQueryHandler(callback_router))
    app.add_handler(InlineQueryHandler(inline_query_handler))
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST, handle_channel_post))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, handle_private_message))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & ~filters.COMMAND, handle_group_message))

    await app.initialize()
    me = await app.bot.get_me()
    app.bot_data["username"] = me.username

    await app.bot.set_my_commands(
        [
            BotCommand("start", f"Open {BRAND_NAME}"),
            BotCommand("find", "Search Movies, Series & TV Shows"),
            BotCommand("trending", "Top trending searches"),
        ],
        scope=BotCommandScopeDefault(),
    )
    admin_cmds = [
        BotCommand("start", "Open Studio"),
        BotCommand("find", "Search vault"),
        BotCommand("trending", "Trending searches"),
        BotCommand("addchannel", "Link indexing channel"),
        BotCommand("indexlinks", "Batch index old channel posts"),
        BotCommand("deltitle", "Delete files by title"),
        BotCommand("stats", "Owner control panel"),
        BotCommand("broadcast", "Broadcast to users"),
        BotCommand("cancel", "Cancel active step"),
    ]
    for admin_id in ADMINS:
        try:
            await app.bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(chat_id=admin_id))
        except Exception:
            pass

    await app.start()
    await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)

    webapp = web.Application()
    webapp.router.add_get("/", health)
    webapp.router.add_get("/health", health)
    runner = web.AppRunner(webapp)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("%s Auto-Filter Bot (@%s) live on port %s", BRAND_NAME, me.username, PORT)

    try:
        await asyncio.Event().wait()
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
