"""
F0RB1D Bot v4.1 — Production Edition (Render Free-Tier Hardened)
Per-server isolated config, persistent UI, Cloudflare 429 backoff,
graceful SIGTERM flush, and strict 5GB/mo bandwidth + 512MB RAM budgets.
"""

import asyncio
import copy
import hashlib
import io
import json
import logging
import os
import random
import signal
import sys
import time
import urllib.parse
from collections import OrderedDict, deque
from typing import Any, Dict, List, Optional, Set, Tuple

import aiohttp
from aiohttp import web
import discord
from discord import app_commands
from discord.ext import tasks
from groq import AsyncGroq

# ============================================================
# LOGGING
# ============================================================
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("f0rb1d")

# ============================================================
# CONFIG & ENV
# ============================================================
DISCORD_TOKEN       = (os.getenv("DISCORD_BOT_TOKEN") or "").strip()
GROQ_API_KEY        = (os.getenv("GROQ_API_KEY") or "").strip()
AI_MODEL            = (os.getenv("AI_MODEL") or "openai/gpt-oss-20b").strip()
UNSPLASH_ACCESS_KEY = (os.getenv("UNSPLASH_ACCESS_KEY") or "").strip()
GIPHY_API_KEY       = (os.getenv("GIPHY_API_KEY") or "").strip()
POLLINATIONS_KEY    = (os.getenv("POLLINATIONS_API_KEY") or "").strip()
OCR_API_KEY         = (os.getenv("OCR_API_KEY") or "").strip()
UPSTASH_URL         = (os.getenv("UPSTASH_REDIS_REST_URL") or "").strip().rstrip("/")
UPSTASH_TOKEN       = (os.getenv("UPSTASH_REDIS_REST_TOKEN") or "").strip()
LOCAL_STORE_PATH    = (os.getenv("LOCAL_STORE_PATH") or "guild_configs.json").strip()
PORT                = int((os.getenv("PORT") or "10000").strip())
SYNC_COMMANDS       = (os.getenv("SYNC_COMMANDS") or "1").strip() == "1"

if not DISCORD_TOKEN:
    log.critical("DISCORD_BOT_TOKEN is missing. Exiting.")
    sys.exit(1)

# ============================================================
# CONSTANTS & BUDGETS
# ============================================================
BRAND_COLOR   = 0x2B2D31
SUCCESS_COLOR = 0x2ECC71
ERROR_COLOR   = 0xE74C3C
INFO_COLOR    = 0x3498DB
BRAND_FOOTER  = "F0RB1D"

AI_MAX_TOKENS        = 450
AI_SHORT_MAX_TOKENS  = 300        # Gives reasoning models room for short greetings/revives
AI_TIMEOUT_S         = 15
OCR_TIMEOUT_S        = 6
DRAW_TIMEOUT_S       = 25
MAX_HISTORY          = 7          # 1 system + 3 (user, assistant) pairs
MAX_TRACKED_USERS    = 1000
MAX_MESSAGE_CHARS    = 1500
AI_CALL_WINDOW       = 60
GLOBAL_AI_LIMIT      = 30
GLOBAL_DRAW_LIMIT_HR = 20         # Protects Render 5GB/mo egress
MAX_DRAW_BYTES       = 1_500_000  # 1.5 MB cap
MAX_SAY_FILE_BYTES   = 5_000_000  # 5 MB cap
MEDIA_CACHE_TTL      = 3600
UNSPLASH_CACHE_TTL   = 7200
MEDIA_CACHE_MAX_KEYS = 32
MEDIA_POOL_SIZE      = 30
RECENT_MEDIA_PER_GLD = 18         # < MEDIA_POOL_SIZE to prevent pool deadlock
DM_ALL_DAILY_LIMIT_S = 86400
DM_ALL_MAX_MEMBERS   = 250        # Protects token lifetime, RAM, and Discord ToS
PRUNE_INTERVAL_S     = 300

SAFE_MENTIONS = discord.AllowedMentions(
    everyone=False, roles=False, users=False, replied_user=True
)

DICT_FEATURES = (
    "welcome", "leave", "chat", "meme",
    "icons", "male_pfp", "female_pfp", "banner",
)
TIMED_FEATURES = ("chat", "meme", "icons", "male_pfp", "female_pfp", "banner")

FEATURE_LABELS = {
    "welcome": "🎉 Welcome",
    "leave": "👋 Leave",
    "chat": "🔁 Chat Revive",
    "meme": "😂 Memes",
    "icons": "🖼️ Icons",
    "male_pfp": "👤 Male PFP",
    "female_pfp": "👤 Female PFP",
    "banner": "🎬 Banners",
    "ai": "🤖 AI Auto",
}

GUILD_DEFAULT: Dict[str, Any] = {
    "welcome": {},
    "leave": {},
    "chat": {},
    "meme": {},
    "icons": {},
    "male_pfp": {},
    "female_pfp": {},
    "banner": {},
    "ai_channels": [],
    "ai_enabled": True,
    "cooldown": 4,
    "ai_limit": 5,
    "dm_all_last_used": 0,
    "setup_sent": False,
}

# ============================================================
# EMBED & VALIDATION HELPERS
# ============================================================
def brand_embed(title=None, description=None, color=BRAND_COLOR) -> discord.Embed:
    e = discord.Embed(title=title, description=description, color=color)
    e.set_footer(text=BRAND_FOOTER)
    e.timestamp = discord.utils.utcnow()
    return e

def ok_embed(msg: str) -> discord.Embed:
    return brand_embed(description=f"✅ {msg}", color=SUCCESS_COLOR)

def err_embed(msg: str) -> discord.Embed:
    return brand_embed(description=f"❌ {msg}", color=ERROR_COLOR)

def info_embed(msg: str) -> discord.Embed:
    return brand_embed(description=f"ℹ️ {msg}", color=INFO_COLOR)

def is_valid_http_url(url: Optional[str]) -> bool:
    if not url:
        return True
    if len(url) > 2048 or any(ch.isspace() for ch in url):
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except Exception:
        return False

# ============================================================
# HTTP SESSION MANAGER
# ============================================================
class SessionManager:
    def __init__(self):
        self._s: Optional[aiohttp.ClientSession] = None

    async def get(self) -> aiohttp.ClientSession:
        if self._s is None or self._s.closed:
            connector = aiohttp.TCPConnector(limit=30, ttl_dns_cache=300)
            self._s = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15),
                connector=connector,
                headers={"User-Agent": "F0RB1D-Bot/4.1"},
            )
        return self._s

    async def close(self):
        if self._s and not self._s.closed:
            await self._s.close()

sessions = SessionManager()

# ============================================================
# CIRCUIT BREAKERS
# ============================================================
class Breaker:
    def __init__(self, name: str, threshold: int = 3, timeout: int = 60):
        self.name = name
        self.threshold = threshold
        self.timeout = timeout
        self.fails = 0
        self.open_until = 0.0

    def ok(self) -> bool:
        return time.time() >= self.open_until

    def success(self):
        self.fails = 0

    def fail(self):
        self.fails += 1
        if self.fails >= self.threshold:
            self.open_until = time.time() + self.timeout
            log.warning("Circuit breaker OPEN: %s (%ds)", self.name, self.timeout)

    def status_str(self) -> str:
        return "🟢" if self.ok() else f"🔴({max(1, int(self.open_until - time.time()))}s)"

ai_breaker       = Breaker("groq", 3, 60)
unsplash_breaker = Breaker("unsplash", 5, 120)
giphy_breaker    = Breaker("giphy", 3, 120)
meme_breaker     = Breaker("meme", 4, 120)
ocr_breaker      = Breaker("ocr", 3, 180)
draw_breaker     = Breaker("pollinations", 3, 120)

# ============================================================
# BACKGROUND TASK TRACKING (prevents GC drops & silent errors)
# ============================================================
_bg_tasks: Set[asyncio.Task] = set()

def spawn_task(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_on_task_done)
    return task

def _on_task_done(task: asyncio.Task):
    _bg_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc:
        log.error("Unhandled background task error", exc_info=exc)

# ============================================================
# PER-SERVER STORAGE (Atomic local fallback + Upstash pipeline)
# ============================================================
_guild_cache: Dict[int, Dict[str, Any]] = {}
_guild_dirty: Set[int] = set()
_guild_loaded: Set[int] = set()
_loading_locks: Dict[int, asyncio.Lock] = {}
_last_drop: Dict[Tuple[int, str, int], float] = {}  # RAM only (zero Redis churn)
_local_disk_data: Dict[str, Any] = {}
_local_disk_loaded = False

def _normalize_guild_cfg(raw_cfg: Dict[str, Any]) -> Dict[str, Any]:
    cfg = copy.deepcopy(raw_cfg) if isinstance(raw_cfg, dict) else {}
    for k, v in GUILD_DEFAULT.items():
        cfg.setdefault(k, copy.deepcopy(v))
    for k in DICT_FEATURES:
        cleaned: Dict[int, Any] = {}
        for cid, val in (cfg.get(k) or {}).items():
            try:
                entry = copy.deepcopy(val) if isinstance(val, dict) else {}
                entry.pop("last_drop", None)
                cleaned[int(cid)] = entry
            except (ValueError, TypeError):
                continue
        cfg[k] = cleaned
    ai_chs: List[int] = []
    for cid in cfg.get("ai_channels") or []:
        try:
            ic = int(cid)
            if ic not in ai_chs:
                ai_chs.append(ic)
        except (ValueError, TypeError):
            continue
    cfg["ai_channels"] = ai_chs
    return cfg

def _load_local_store_sync() -> Dict[str, Any]:
    if not os.path.exists(LOCAL_STORE_PATH):
        return {}
    try:
        with open(LOCAL_STORE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception as e:
        log.error("Failed reading local store %s: %s", LOCAL_STORE_PATH, e)
        return {}

def _save_local_store_sync(snapshot: Dict[str, Any]):
    tmp = f"{LOCAL_STORE_PATH}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, separators=(",", ":"))
    os.replace(tmp, LOCAL_STORE_PATH)

def get_loaded_config(guild_id: int) -> Optional[Dict[str, Any]]:
    if guild_id not in _guild_loaded:
        return None
    return _guild_cache.get(guild_id)

def set_guild_config(guild_id: int, cfg: Dict[str, Any]) -> bool:
    if guild_id not in _guild_loaded:
        log.warning("Refused write for unloaded guild %s", guild_id)
        return False
    _guild_cache[guild_id] = cfg
    _guild_dirty.add(guild_id)
    return True

async def load_guild_config(guild_id: int) -> Optional[Dict[str, Any]]:
    """
    Load config from Upstash (or local JSON if Upstash unset).
    Returns None on upstream failure WITHOUT marking loaded (zero data-wipe risk).
    """
    global _local_disk_data, _local_disk_loaded

    if guild_id in _guild_loaded:
        return _guild_cache[guild_id]

    lock = _loading_locks.setdefault(guild_id, asyncio.Lock())
    async with lock:
        if guild_id in _guild_loaded:
            return _guild_cache[guild_id]

        if not UPSTASH_URL:
            if not _local_disk_loaded:
                _local_disk_data = await asyncio.to_thread(_load_local_store_sync)
                _local_disk_loaded = True
            raw_cfg = _local_disk_data.get(str(guild_id), {})
            cfg = _normalize_guild_cfg(raw_cfg)
            _guild_cache[guild_id] = cfg
            _guild_loaded.add(guild_id)
            return cfg

        try:
            s = await sessions.get()
            headers = {"Authorization": f"Bearer {UPSTASH_TOKEN}"}
            async with s.get(f"{UPSTASH_URL}/get/guild:{guild_id}", headers=headers) as r:
                if r.status != 200:
                    log.error("Upstash GET guild:%s HTTP %s", guild_id, r.status)
                    return None
                data = await r.json()
                if not isinstance(data, dict) or "error" in data:
                    log.error("Upstash GET guild:%s error: %s", guild_id, data)
                    return None
                raw = data.get("result")
                parsed = json.loads(raw) if raw else {}
        except Exception as e:
            log.error("Upstash GET guild:%s failed: %s", guild_id, e)
            return None

        cfg = _normalize_guild_cfg(parsed)
        _guild_cache[guild_id] = cfg
        _guild_loaded.add(guild_id)
        return cfg

async def flush_guilds():
    if not _guild_dirty:
        return
    batch = [gid for gid in list(_guild_dirty) if gid in _guild_loaded and gid in _guild_cache]
    _guild_dirty.difference_update(batch)
    if not batch:
        return

    if not UPSTASH_URL:
        try:
            for gid in batch:
                _local_disk_data[str(gid)] = _guild_cache[gid]
            snapshot = copy.deepcopy(_local_disk_data)
            await asyncio.to_thread(_save_local_store_sync, snapshot)
        except Exception as e:
            log.error("Local save failed: %s", e)
            _guild_dirty.update(batch)
        return

    commands = [
        ["SET", f"guild:{gid}", json.dumps(_guild_cache[gid], separators=(",", ":"))]
        for gid in batch
    ]
    try:
        s = await sessions.get()
        headers = {
            "Authorization": f"Bearer {UPSTASH_TOKEN}",
            "Content-Type": "application/json",
        }
        async with s.post(f"{UPSTASH_URL}/pipeline", headers=headers, json=commands) as r:
            if r.status != 200:
                log.error("Upstash pipeline HTTP %s", r.status)
                _guild_dirty.update(batch)
                return
            results = await r.json()
            if not isinstance(results, list) or len(results) != len(batch):
                log.error("Unexpected Upstash pipeline response: %s", results)
                _guild_dirty.update(batch)
                return
            for gid, res in zip(batch, results):
                if not isinstance(res, dict) or "error" in res:
                    log.error("Upstash SET failed for guild:%s -> %s", gid, res)
                    _guild_dirty.add(gid)
    except Exception as e:
        log.error("Upstash pipeline error: %s", e)
        _guild_dirty.update(batch)

def cleanup_guild_memory(guild_id: int):
    _guild_cache.pop(guild_id, None)
    _guild_loaded.discard(guild_id)
    _guild_dirty.discard(guild_id)
    _loading_locks.pop(guild_id, None)
    _guild_recent_media.pop(guild_id, None)
    for tkey in [k for k in _last_drop if k[0] == guild_id]:
        _last_drop.pop(tkey, None)
    for store in (chat_history, user_cooldowns, user_spam_warned, user_ai_calls, user_strikes, user_recent_msgs):
        for key in [k for k in store if k[0] == guild_id]:
            store.pop(key, None)

# ============================================================
# IN-MEMORY TRACKERS (True LRU + Per-Guild Isolation)
# ============================================================
chat_history: OrderedDict[Tuple[int, int], List[Dict[str, str]]] = OrderedDict()
user_cooldowns: OrderedDict[Tuple[int, int], float] = OrderedDict()
user_spam_warned: OrderedDict[Tuple[int, int], float] = OrderedDict()
user_ai_calls: OrderedDict[Tuple[int, int], deque] = OrderedDict()
user_strikes: Dict[Tuple[int, int], Dict[str, Any]] = {}
user_recent_msgs: OrderedDict[Tuple[int, int], deque] = OrderedDict()

global_ai_calls: deque = deque()
global_draw_calls: deque = deque()

_guild_recent_media: Dict[int, deque] = {}
_unsplash_cache: OrderedDict[str, Tuple[float, List[Tuple[str, str]]]] = OrderedDict()
_giphy_cache: OrderedDict[str, Tuple[float, List[str]]] = OrderedDict()

def _lru_set(od: OrderedDict, key: Any, value: Any, max_len: int):
    od[key] = value
    od.move_to_end(key)
    while len(od) > max_len:
        od.popitem(last=False)

def _get_guild_recent(guild_id: int) -> deque:
    dq = _guild_recent_media.get(guild_id)
    if dq is None:
        dq = deque(maxlen=RECENT_MEDIA_PER_GLD)
        _guild_recent_media[guild_id] = dq
    return dq

def prune_trackers():
    now = time.time()
    for od in (chat_history, user_cooldowns, user_spam_warned, user_recent_msgs):
        while len(od) > MAX_TRACKED_USERS:
            od.popitem(last=False)

    for key in list(user_strikes.keys()):
        d = user_strikes[key]
        if now - d["last_offense"] > 3600 and now > d["timeout_until"]:
            del user_strikes[key]

    for key in list(user_ai_calls.keys()):
        recent = [t for t in user_ai_calls[key] if now - t < AI_CALL_WINDOW]
        if not recent:
            del user_ai_calls[key]
        else:
            user_ai_calls[key] = deque(recent, maxlen=20)

    while global_ai_calls and now - global_ai_calls[0] > AI_CALL_WINDOW:
        global_ai_calls.popleft()
    while global_draw_calls and now - global_draw_calls[0] > 3600:
        global_draw_calls.popleft()

    for key, (ts, _) in list(_unsplash_cache.items()):
        if now - ts > UNSPLASH_CACHE_TTL:
            _unsplash_cache.pop(key, None)
    for key, (ts, _) in list(_giphy_cache.items()):
        if now - ts > MEDIA_CACHE_TTL:
            _giphy_cache.pop(key, None)

    for tkey in list(_last_drop.keys()):
        gid, feat, cid = tkey
        cfg = _guild_cache.get(gid)
        if not cfg or cid not in cfg.get(feat, {}):
            _last_drop.pop(tkey, None)

def apply_strike(guild_id: int, user_id: int) -> int:
    key = (guild_id, user_id)
    now = time.time()
    d = user_strikes.setdefault(key, {"strikes": 0, "last_offense": now, "timeout_until": 0.0})
    if now - d["last_offense"] > 3600:
        d["strikes"] = 0
    d["strikes"] += 1
    d["last_offense"] = now
    timeout = {1: 60, 2: 300, 3: 900}.get(d["strikes"], 3600)
    d["timeout_until"] = now + timeout
    return timeout

def check_spam(guild_id: int, user_id: int, content: str, is_ping: bool) -> Tuple[bool, int]:
    key = (guild_id, user_id)
    now = time.time()
    if key in user_strikes and now < user_strikes[key]["timeout_until"]:
        return True, int(user_strikes[key]["timeout_until"] - now)

    dq = user_recent_msgs.get(key)
    if dq is None:
        dq = deque(maxlen=15)
        _lru_set(user_recent_msgs, key, dq, MAX_TRACKED_USERS)
    else:
        user_recent_msgs.move_to_end(key)

    h = hashlib.md5(content.encode("utf-8", errors="ignore")).hexdigest() if content else "empty"
    dq.append((now, h, is_ping))
    recent = [m for m in dq if now - m[0] < 10]
    if not recent:
        return False, 0
    if len(recent) >= 10:
        return True, apply_strike(guild_id, user_id)
    counts: Dict[str, int] = {}
    for _, ch, _ in recent:
        counts[ch] = counts.get(ch, 0) + 1
    if any(c >= 5 for ch, c in counts.items() if ch != "empty"):
        return True, apply_strike(guild_id, user_id)
    if sum(1 for _, _, p in recent if p) >= 5:
        return True, apply_strike(guild_id, user_id)
    return False, 0

# ============================================================
# EXTERNAL APIS (Groq, OCR, Unsplash, GIPHY, Meme, Pollinations)
# ============================================================
ai_client = AsyncGroq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None

async def ai_chat(messages: List[Dict[str, str]], max_tokens: int = AI_MAX_TOKENS) -> Optional[str]:
    if ai_client is None or not ai_breaker.ok():
        return None
    try:
        kwargs: Dict[str, Any] = {
            "messages": messages,
            "model": AI_MODEL,
            "max_completion_tokens": max_tokens,
            "temperature": 0.7,
        }
        if "gpt-oss" in AI_MODEL.lower():
            kwargs["reasoning_effort"] = "low"
            kwargs["include_reasoning"] = False

        resp = await asyncio.wait_for(
            ai_client.chat.completions.create(**kwargs),
            timeout=AI_TIMEOUT_S,
        )
        content = resp.choices[0].message.content if resp.choices else None
        if not content:
            log.warning("AI returned empty content (model=%s)", AI_MODEL)
            return None
        ai_breaker.success()
        return content.strip()
    except Exception as e:
        log.warning("AI call failed: %s", e)
        ai_breaker.fail()
        return None

async def scan_image_text(image_url: str) -> str:
    if not OCR_API_KEY or not ocr_breaker.ok():
        return ""
    try:
        s = await sessions.get()
        async with s.get(
            "https://api.ocr.space/parse/imageurl",
            params={"apikey": OCR_API_KEY, "url": image_url, "language": "eng"},
            timeout=aiohttp.ClientTimeout(total=OCR_TIMEOUT_S),
        ) as r:
            if r.status != 200:
                ocr_breaker.fail()
                return ""
            data = await r.json(content_type=None)
            if not data.get("IsErroredOnProcessing") and data.get("ParsedResults"):
                ocr_breaker.success()
                return data["ParsedResults"][0].get("ParsedText", "").strip()[:800]
    except Exception as e:
        log.warning("OCR failed: %s", e)
        ocr_breaker.fail()
    return ""

async def fetch_unsplash(
    query: str,
    orientation: str = "squarish",
    size: str = "small",
    exclude: Optional[Set[str]] = None,
) -> Optional[Tuple[str, str]]:
    key = f"{query}:{orientation}:{size}"
    now = time.time()
    cached = _unsplash_cache.get(key)
    pool: List[Tuple[str, str]] = []

    if cached:
        ts, pool = cached
        if pool and (now - ts) < UNSPLASH_CACHE_TTL:
            _unsplash_cache.move_to_end(key)
            candidates = [x for x in pool if not exclude or x[0] not in exclude] or pool
            return random.choice(candidates)

    if not UNSPLASH_ACCESS_KEY or not unsplash_breaker.ok():
        if pool:
            candidates = [x for x in pool if not exclude or x[0] not in exclude] or pool
            return random.choice(candidates)
        return None

    try:
        s = await sessions.get()
        params = {
            "client_id": UNSPLASH_ACCESS_KEY,
            "query": query,
            "orientation": orientation,
            "count": MEDIA_POOL_SIZE,
            "content_filter": "high",
        }
        async with s.get("https://api.unsplash.com/photos/random", params=params) as r:
            if r.status != 200:
                unsplash_breaker.fail()
                return random.choice(pool) if pool else None
            data = await r.json()
            results = data if isinstance(data, list) else [data]
            new_pool: List[Tuple[str, str]] = []
            for item in results:
                urls = item.get("urls", {})
                url = urls.get(size) or urls.get("small") or urls.get("regular")
                user = item.get("user", {}).get("name", "Unsplash")
                if url:
                    new_pool.append((url, user))
            if not new_pool:
                return None
            _lru_set(_unsplash_cache, key, (now, new_pool), MEDIA_CACHE_MAX_KEYS)
            unsplash_breaker.success()
            candidates = [x for x in new_pool if not exclude or x[0] not in exclude] or new_pool
            return random.choice(candidates)
    except Exception as e:
        log.warning("Unsplash failed: %s", e)
        unsplash_breaker.fail()
        return random.choice(pool) if pool else None

async def fetch_giphy(query: str, exclude: Optional[Set[str]] = None) -> Optional[str]:
    now = time.time()
    cached = _giphy_cache.get(query)
    pool: List[str] = []

    if cached:
        ts, pool = cached
        if pool and (now - ts) < MEDIA_CACHE_TTL:
            _giphy_cache.move_to_end(query)
            candidates = [u for u in pool if not exclude or u not in exclude] or pool
            return random.choice(candidates)

    if not GIPHY_API_KEY or not giphy_breaker.ok():
        return random.choice(pool) if pool else None

    try:
        s = await sessions.get()
        params = {
            "api_key": GIPHY_API_KEY,
            "q": query,
            "limit": 25,
            "rating": "pg-13",
            "bundle": "messaging_non_clips",
        }
        async with s.get("https://api.giphy.com/v1/gifs/search", params=params) as r:
            if r.status != 200:
                giphy_breaker.fail()
                return random.choice(pool) if pool else None
            data = await r.json()
            new_pool: List[str] = []
            for g in data.get("data", []):
                imgs = g.get("images", {})
                url = (
                    (imgs.get("fixed_height_small") or {}).get("url")
                    or (imgs.get("downsized_medium") or {}).get("url")
                    or (imgs.get("fixed_height") or {}).get("url")
                )
                if url:
                    new_pool.append(url)
            if not new_pool:
                return None
            _lru_set(_giphy_cache, query, (now, new_pool), MEDIA_CACHE_MAX_KEYS)
            giphy_breaker.success()
            candidates = [u for u in new_pool if not exclude or u not in exclude] or new_pool
            return random.choice(candidates)
    except Exception as e:
        log.warning("GIPHY failed: %s", e)
        giphy_breaker.fail()
        return random.choice(pool) if pool else None

async def fetch_meme(exclude: Optional[Set[str]] = None) -> Optional[str]:
    if not meme_breaker.ok():
        return None
    s = await sessions.get()
    for _ in range(3):
        try:
            async with s.get("https://meme-api.com/gimme") as r:
                if r.status != 200:
                    meme_breaker.fail()
                    return None
                data = await r.json()
                meme_breaker.success()
                if data.get("nsfw") or data.get("spoiler"):
                    continue
                url = data.get("url")
                if url and is_valid_http_url(url) and (not exclude or url not in exclude):
                    return url
        except Exception as e:
            log.warning("Meme fetch failed: %s", e)
            meme_breaker.fail()
            return None
    return None

async def fetch_pollinations_image(prompt: str) -> Optional[Tuple[bytes, str]]:
    if not POLLINATIONS_KEY or not draw_breaker.ok():
        return None
    now = time.time()
    while global_draw_calls and now - global_draw_calls[0] > 3600:
        global_draw_calls.popleft()
    if len(global_draw_calls) >= GLOBAL_DRAW_LIMIT_HR:
        return None

    try:
        s = await sessions.get()
        encoded = urllib.parse.quote(prompt, safe="")
        url = f"https://gen.pollinations.ai/image/{encoded}?width=512&height=512&nologo=true"
        headers = {"Authorization": f"Bearer {POLLINATIONS_KEY}"}
        async with s.get(
            url, headers=headers, timeout=aiohttp.ClientTimeout(total=DRAW_TIMEOUT_S)
        ) as r:
            if r.status != 200:
                log.warning("Pollinations HTTP %s", r.status)
                draw_breaker.fail()
                return None
            ctype = (r.headers.get("Content-Type") or "image/jpeg").lower()
            ext = "png" if "png" in ctype else ("webp" if "webp" in ctype else "jpg")
            buf = bytearray()
            async for chunk in r.content.iter_chunked(32768):
                buf.extend(chunk)
                if len(buf) > MAX_DRAW_BYTES:
                    log.warning("Pollinations image exceeded %d bytes", MAX_DRAW_BYTES)
                    return None
            if not buf:
                return None
            draw_breaker.success()
            global_draw_calls.append(now)
            return bytes(buf), f"f0rb1d_art.{ext}"
    except Exception as e:
        log.warning("Pollinations failed: %s", e)
        draw_breaker.fail()
        return None

# ============================================================
# BOT SUBCLASS (setup_hook lifecycle + low-bandwidth intents)
# ============================================================
intents = discord.Intents.none()
intents.guilds = True
intents.members = True
intents.guild_messages = True
intents.message_content = True

shutdown_event: Optional[asyncio.Event] = None
_backoff_seconds = 60

class F0RB1DBot(discord.Client):
    def __init__(self):
        super().__init__(
            intents=intents,
            allowed_mentions=SAFE_MENTIONS,
            max_messages=100,
            chunk_guilds_at_startup=False,
        )
        self.tree = app_commands.CommandTree(self)
        self.started_at = time.time()
        self._commands_synced = False

    async def setup_hook(self):
        self.add_view(HelpView(persistent=True))
        if SYNC_COMMANDS and not self._commands_synced:
            try:
                synced = await self.tree.sync()
                self._commands_synced = True
                log.info("Synced %d application commands", len(synced))
            except Exception as e:
                log.error("Command sync failed: %s", e)
        if not master_tickers.is_running():
            master_tickers.start()
        if not prune_ticker.is_running():
            prune_ticker.start()

bot = F0RB1DBot()
tree = bot.tree

# ============================================================
# INTERACTION HELPERS (Prevents 3s timeout crashes)
# ============================================================
async def ensure_guild_config(
    interaction: discord.Interaction, *, ephemeral: bool = True
) -> Optional[Dict[str, Any]]:
    gid = interaction.guild_id
    if gid is None:
        return None
    if gid in _guild_loaded:
        return _guild_cache[gid]
    if not interaction.response.is_done():
        if interaction.type == discord.InteractionType.component:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=ephemeral)
    return await load_guild_config(gid)

async def reply_interaction(
    interaction: discord.Interaction,
    *,
    embed: Optional[discord.Embed] = None,
    view: Optional[discord.ui.View] = None,
    ephemeral: bool = True,
):
    kwargs: Dict[str, Any] = {"ephemeral": ephemeral}
    if embed is not None:
        kwargs["embed"] = embed
    if view is not None:
        kwargs["view"] = view
    if interaction.response.is_done():
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)

async def edit_interaction(
    interaction: discord.Interaction,
    *,
    embed: Optional[discord.Embed] = None,
    view: Optional[discord.ui.View] = None,
):
    if interaction.response.is_done():
        await interaction.edit_original_response(embed=embed, view=view)
    else:
        await interaction.response.edit_message(embed=embed, view=view)

# ============================================================
# CHANNEL HELPER (Auto-prunes deleted channels)
# ============================================================
def resolve_channel(guild_id: int, channel_id: int, feature: str):
    guild = bot.get_guild(guild_id)
    if guild is None:
        return None
    ch = guild.get_channel_or_thread(channel_id)
    if ch is None and bot.is_ready():
        cfg = get_loaded_config(guild_id)
        if cfg and channel_id in cfg.get(feature, {}):
            cfg[feature].pop(channel_id, None)
            set_guild_config(guild_id, cfg)
            _last_drop.pop((guild_id, feature, channel_id), None)
            log.info("Pruned deleted channel %s from %s in guild %s", channel_id, feature, guild_id)
    return ch

# ============================================================
# GREETINGS
# ============================================================
async def build_greeting(member: discord.Member, cfg: Dict[str, Any], kind: str = "welcome") -> str:
    if cfg.get("template"):
        return (
            cfg["template"]
            .replace("{user}", member.mention)
            .replace("{name}", member.name)
            .replace("{server}", member.guild.name)
        )
    if kind == "welcome":
        prompt = f"New user {member.name} joined {member.guild.name}. Short chill welcome, ask a question. Max 15 words."
        prefix = f"Yoo {member.mention}! "
    else:
        prompt = f"User {member.name} left {member.guild.name}. Short chill goodbye, funny. Max 15 words."
        prefix = f"Damn, **{member.name}** dipped. "
    msg = await ai_chat([{"role": "user", "content": prompt}], max_tokens=AI_SHORT_MAX_TOKENS)
    if not msg:
        msg = "Welcome to the network!" if kind == "welcome" else "Peace out."
    return prefix + msg

async def send_greeting(ch, member: discord.Member, cfg: Dict[str, Any], kind: str = "welcome", dm_user: bool = False):
    try:
        text = await build_greeting(member, cfg, kind)
        e = discord.Embed(description=text[:4000], color=BRAND_COLOR)
        verb = "just joined!" if kind == "welcome" else "just left"
        e.set_author(name=f"{member.name} {verb}", icon_url=member.display_avatar.url)
        if kind == "welcome":
            e.set_thumbnail(url=member.display_avatar.url)
        gif_url = cfg.get("gif_url")
        if gif_url and is_valid_http_url(gif_url):
            e.set_image(url=gif_url)
        created = int(member.created_at.timestamp())
        e.add_field(name="📅 Account Created", value=f"<t:{created}:R>", inline=True)
        e.add_field(name="👥 Member Count", value=f"#{member.guild.member_count or 0:,}", inline=True)
        e.set_footer(text=BRAND_FOOTER)
        e.timestamp = discord.utils.utcnow()
        await ch.send(embed=e)

        if kind == "welcome" and dm_user:
            try:
                dm = discord.Embed(
                    title=f"👋 Welcome to {member.guild.name}!",
                    description=text[:4000],
                    color=BRAND_COLOR,
                )
                if member.guild.icon:
                    dm.set_thumbnail(url=member.guild.icon.url)
                dm.add_field(name="📋 Server", value=member.guild.name, inline=True)
                dm.add_field(name="👥 Members", value=f"#{member.guild.member_count or 0:,}", inline=True)
                dm.set_footer(text=f"{BRAND_FOOTER} • Enjoy your stay")
                await member.send(embed=dm)
            except (discord.Forbidden, discord.HTTPException):
                pass
    except Exception as e:
        log.warning("%s send failed in guild %s: %s", kind, member.guild.id, e)

def should_ping(mode: str) -> bool:
    if mode == "always":
        return True
    if mode == "random":
        return random.random() < 0.25
    return False

# ============================================================
# SCHEDULED DROP HANDLERS
# ============================================================
async def fire_chat_drop(guild_id: int, cid: int, cfg: Dict[str, Any]):
    ch = resolve_channel(guild_id, cid, "chat")
    if not ch:
        return
    msg = await ai_chat(
        [{"role": "user", "content": "Short single-sentence Discord message. Chill gamer bro, bored. Max 15 words. No emojis."}],
        max_tokens=AI_SHORT_MAX_TOKENS,
    )
    if not msg:
        return
    try:
        can_ping = (
            should_ping(cfg.get("ping_mode", "never"))
            and ch.permissions_for(ch.guild.me).mention_everyone
        )
        if can_ping:
            await ch.send(
                f"@everyone {msg[:1900]}",
                allowed_mentions=discord.AllowedMentions(everyone=True, roles=False, users=False),
            )
        else:
            await ch.send(msg[:1950])
    except discord.HTTPException as e:
        log.warning("Chat drop failed (%s): %s", cid, e)

async def fire_meme_drop(guild_id: int, cid: int, cfg: Dict[str, Any]):
    ch = resolve_channel(guild_id, cid, "meme")
    if not ch:
        return
    recent = _get_guild_recent(guild_id)
    url = await fetch_meme(exclude=set(recent))
    if not url:
        return
    recent.append(url)
    e = brand_embed()
    e.set_image(url=url)
    try:
        await ch.send(embed=e)
    except discord.HTTPException as e:
        log.warning("Meme drop failed (%s): %s", cid, e)

async def fire_icon_drop(guild_id: int, cid: int, cfg: Dict[str, Any]):
    ch = resolve_channel(guild_id, cid, "icons")
    if not ch:
        return
    recent = _get_guild_recent(guild_id)
    result = await fetch_unsplash(
        cfg.get("query", "icon aesthetic"),
        orientation=("landscape" if cfg.get("landscape") else "squarish"),
        size="small",
        exclude=set(recent),
    )
    if not result:
        return
    url, user = result
    recent.append(url)
    e = brand_embed(title="🔥 Fresh Icon", description="Steal this for your profile.")
    e.set_image(url=url)
    e.set_footer(text=f"📸 {user} • {BRAND_FOOTER}")
    try:
        await ch.send(embed=e)
    except discord.HTTPException:
        pass

async def fire_pfp_drop(guild_id: int, cid: int, cfg: Dict[str, Any], gender: str):
    feat = "male_pfp" if gender == "boy" else "female_pfp"
    ch = resolve_channel(guild_id, cid, feat)
    if not ch:
        return
    recent = _get_guild_recent(guild_id)
    query = "male model portrait" if gender == "boy" else "female model portrait"
    result = await fetch_unsplash(query, orientation="squarish", size="small", exclude=set(recent))
    if not result:
        return
    url, _ = result
    recent.append(url)
    bar = f"`♠` `🖤` `♠` • [Download]({url}) • `♠` `🖤` `♠`"
    e = discord.Embed(color=BRAND_COLOR)
    e.set_image(url=url)
    e.set_footer(text=f"{BRAND_FOOTER} • {'Male' if gender == 'boy' else 'Female'} PFPs")
    try:
        await ch.send(content=bar, embed=e)
    except discord.HTTPException:
        pass

async def fire_banner_drop(guild_id: int, cid: int, cfg: Dict[str, Any]):
    ch = resolve_channel(guild_id, cid, "banner")
    if not ch:
        return
    recent = _get_guild_recent(guild_id)
    exclude = set(recent)
    url = await fetch_giphy(
        random.choice(["aesthetic loop", "cyberpunk city", "neon abstract", "dark aesthetic"]),
        exclude=exclude,
    )
    if not url:
        result = await fetch_unsplash("aesthetic landscape", orientation="landscape", size="small", exclude=exclude)
        if not result:
            return
        url, _ = result
    recent.append(url)
    bar = f"`♠` `🖤` `♠` • [Download]({url}) • `♠` `🖤` `♠`"
    e = discord.Embed(color=BRAND_COLOR)
    e.set_image(url=url)
    e.set_footer(text=f"{BRAND_FOOTER} • Banners")
    try:
        await ch.send(content=bar, embed=e)
    except discord.HTTPException:
        pass

# ============================================================
# PERSISTENT HELP DASHBOARD (Zero memory leak, survives restarts)
# ============================================================
def default_feature_config(key: str) -> Dict[str, Any]:
    return {
        "welcome":    {"template": None, "gif_url": None, "dm_user": True},
        "leave":      {"template": None, "gif_url": None},
        "chat":       {"interval": 3 * 3600, "ping_mode": "never"},
        "meme":       {"interval": 30 * 60},
        "icons":      {"interval": 3 * 3600, "query": "icon aesthetic", "landscape": False},
        "male_pfp":   {"interval": 3600},
        "female_pfp": {"interval": 3600},
        "banner":     {"interval": 2 * 3600},
    }.get(key, {})

def feature_is_on(cfg: Dict[str, Any], channel_id: int, key: str) -> bool:
    if key == "ai":
        return channel_id in cfg["ai_channels"]
    return channel_id in cfg.get(key, {})

def build_help_embed(cfg: Dict[str, Any], channel_id: int) -> discord.Embed:
    e = discord.Embed(
        title="🎛️ F0RB1D Dashboard",
        description=f"Toggle features for <#{channel_id}> — click any button.\n*Only admins can toggle.*",
        color=BRAND_COLOR,
    )
    active = [label for k, label in FEATURE_LABELS.items() if feature_is_on(cfg, channel_id, k)]
    e.add_field(
        name="✅ Active in this channel",
        value=", ".join(active) if active else "*(none)*",
        inline=False,
    )
    e.add_field(
        name="🔧 Server settings",
        value=(
            f"🤖 AI for server: **{'✅ ON' if cfg['ai_enabled'] else '❌ OFF'}**\n"
            f"⏱️ AI cooldown: **{cfg['cooldown']}s**"
        ),
        inline=False,
    )
    e.add_field(
        name="💡 Commands",
        value=(
            "`/welcome` `/leave` `/chat-revive` `/meme` `/icons`\n"
            "`/male-pfp` `/female-pfp` `/banner` `/ai` `/stop` `/status`"
        ),
        inline=False,
    )
    e.set_footer(text=f"{BRAND_FOOTER} • Persistent Dashboard")
    return e

class HelpView(discord.ui.View):
    LAYOUT = [
        ["welcome", "leave", "chat", "meme", "icons"],
        ["male_pfp", "female_pfp", "banner", "ai"],
    ]

    def __init__(
        self,
        cfg: Optional[Dict[str, Any]] = None,
        channel_id: Optional[int] = None,
        *,
        persistent: bool = False,
    ):
        super().__init__(timeout=None if persistent else 120)
        for row_idx, row in enumerate(self.LAYOUT):
            for key in row:
                is_on = (
                    feature_is_on(cfg, channel_id, key)
                    if (cfg is not None and channel_id is not None)
                    else False
                )
                btn = discord.ui.Button(
                    label=f"{FEATURE_LABELS[key]} {'✅' if is_on else '❌'}",
                    style=discord.ButtonStyle.success if is_on else discord.ButtonStyle.secondary,
                    custom_id=f"f0rb1d:toggle:{key}",
                    row=row_idx,
                )
                btn.callback = self._make_cb(key)
                self.add_item(btn)

    def _make_cb(self, key: str):
        async def cb(interaction: discord.Interaction):
            if not interaction.guild or not isinstance(interaction.user, discord.Member):
                await reply_interaction(interaction, embed=err_embed("Server only."), ephemeral=True)
                return
            if not interaction.user.guild_permissions.administrator:
                await reply_interaction(interaction, embed=err_embed("Admin only, bro."), ephemeral=True)
                return

            cfg = await ensure_guild_config(interaction)
            if cfg is None:
                await reply_interaction(
                    interaction,
                    embed=err_embed("Storage temporarily unavailable. Try again in a moment."),
                    ephemeral=True,
                )
                return

            gid = interaction.guild_id
            cid = interaction.channel_id
            if key == "ai":
                if cid in cfg["ai_channels"]:
                    cfg["ai_channels"].remove(cid)
                else:
                    cfg["ai_channels"].append(cid)
            else:
                if cid in cfg.get(key, {}):
                    cfg[key].pop(cid, None)
                    _last_drop.pop((gid, key, cid), None)
                else:
                    cfg[key][cid] = default_feature_config(key)
                    if key in TIMED_FEATURES:
                        _last_drop[(gid, key, cid)] = time.time()

            set_guild_config(gid, cfg)
            await edit_interaction(
                interaction,
                embed=build_help_embed(cfg, cid),
                view=HelpView(cfg, cid, persistent=False),
            )
        return cb

@tree.command(name="help", description="Interactive feature dashboard for this server.")
@app_commands.guild_only()
async def help_cmd(interaction: discord.Interaction):
    cfg = await ensure_guild_config(interaction, ephemeral=False)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."), ephemeral=True)
        return
    await reply_interaction(
        interaction,
        embed=build_help_embed(cfg, interaction.channel_id),
        view=HelpView(cfg, interaction.channel_id, persistent=False),
        ephemeral=False,
    )

# ============================================================
# PER-CHANNEL SETUP COMMANDS
# ============================================================
@tree.command(name="welcome", description="Toggle welcome messages in THIS channel (+ DM new members).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def welcome_cmd(
    interaction: discord.Interaction,
    enabled: bool,
    template: Optional[str] = None,
    gif_url: Optional[str] = None,
    dm_user: bool = True,
):
    if enabled and gif_url and not is_valid_http_url(gif_url):
        await reply_interaction(interaction, embed=err_embed("`gif_url` must be a valid `http://` or `https://` URL."))
        return
    cfg = await ensure_guild_config(interaction)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
        return
    cid = interaction.channel_id
    if enabled:
        cfg["welcome"][cid] = {"template": template, "gif_url": gif_url, "dm_user": dm_user}
        msg = (
            f"🎉 Welcome **ON** — messages here + DM: **{'yes' if dm_user else 'no'}**\n"
            f"*Placeholders: `{{user}}` `{{name}}` `{{server}}`*"
        )
    else:
        cfg["welcome"].pop(cid, None)
        msg = "Welcome **OFF** here."
    set_guild_config(interaction.guild_id, cfg)
    await reply_interaction(interaction, embed=ok_embed(msg))

@tree.command(name="leave", description="Toggle leave messages in THIS channel.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def leave_cmd(
    interaction: discord.Interaction,
    enabled: bool,
    template: Optional[str] = None,
    gif_url: Optional[str] = None,
):
    if enabled and gif_url and not is_valid_http_url(gif_url):
        await reply_interaction(interaction, embed=err_embed("`gif_url` must be a valid `http://` or `https://` URL."))
        return
    cfg = await ensure_guild_config(interaction)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
        return
    cid = interaction.channel_id
    if enabled:
        cfg["leave"][cid] = {"template": template, "gif_url": gif_url}
        msg = "👋 Leave **ON** here.\n*Placeholders: `{user}` `{name}` `{server}`*"
    else:
        cfg["leave"].pop(cid, None)
        msg = "Leave **OFF** here."
    set_guild_config(interaction.guild_id, cfg)
    await reply_interaction(interaction, embed=ok_embed(msg))

@tree.command(name="chat-revive", description="Toggle AI chat reviver in THIS channel (min 1 hour).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
@app_commands.choices(ping_mode=[
    app_commands.Choice(name="🔕 Never", value="never"),
    app_commands.Choice(name="📢 Always", value="always"),
    app_commands.Choice(name="🎲 Random", value="random"),
])
async def chat_revive_cmd(
    interaction: discord.Interaction,
    enabled: bool,
    hours: int = 3,
    ping_mode: str = "never",
):
    if enabled and hours < 1:
        await reply_interaction(interaction, embed=err_embed("⚠️ Minimum **1 hour** (AI abuse prevention)."))
        return
    cfg = await ensure_guild_config(interaction)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
        return
    gid, cid = interaction.guild_id, interaction.channel_id
    if enabled:
        cfg["chat"][cid] = {"interval": hours * 3600, "ping_mode": ping_mode}
        _last_drop[(gid, "chat", cid)] = time.time()
        msg = f"🔁 Chat Reviver **ON** — every **{hours}h** here (ping: {ping_mode})."
    else:
        cfg["chat"].pop(cid, None)
        _last_drop.pop((gid, "chat", cid), None)
        msg = "Chat Reviver **OFF** here."
    set_guild_config(gid, cfg)
    await reply_interaction(interaction, embed=ok_embed(msg))

@tree.command(name="meme", description="Toggle SFW meme dropper in THIS channel.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def meme_cmd(interaction: discord.Interaction, enabled: bool, minutes: int = 30):
    if enabled and minutes < 5:
        await reply_interaction(interaction, embed=err_embed("Minimum 5 minutes."))
        return
    cfg = await ensure_guild_config(interaction)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
        return
    gid, cid = interaction.guild_id, interaction.channel_id
    if enabled:
        cfg["meme"][cid] = {"interval": minutes * 60}
        _last_drop[(gid, "meme", cid)] = time.time()
        msg = f"😂 Meme Dropper **ON** — every **{minutes}m**."
    else:
        cfg["meme"].pop(cid, None)
        _last_drop.pop((gid, "meme", cid), None)
        msg = "Meme Dropper **OFF**."
    set_guild_config(gid, cfg)
    await reply_interaction(interaction, embed=ok_embed(msg))

@tree.command(name="icons", description="Toggle icon image dropper in THIS channel.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def icons_cmd(
    interaction: discord.Interaction,
    enabled: bool,
    minutes: int = 180,
    query: str = "icon aesthetic",
    landscape: bool = False,
):
    if enabled and minutes < 30:
        await reply_interaction(interaction, embed=err_embed("Minimum 30 minutes."))
        return
    cfg = await ensure_guild_config(interaction)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
        return
    gid, cid = interaction.guild_id, interaction.channel_id
    if enabled:
        clean_q = query.strip()[:60] or "icon aesthetic"
        cfg["icons"][cid] = {"interval": minutes * 60, "query": clean_q, "landscape": landscape}
        _last_drop[(gid, "icons", cid)] = time.time()
        msg = f"🖼️ Icons **ON** — '{clean_q}' every **{minutes}m**."
    else:
        cfg["icons"].pop(cid, None)
        _last_drop.pop((gid, "icons", cid), None)
        msg = "Icons **OFF**."
    set_guild_config(gid, cfg)
    await reply_interaction(interaction, embed=ok_embed(msg))

@tree.command(name="male-pfp", description="Toggle Male PFP drops in THIS channel.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def male_pfp_cmd(interaction: discord.Interaction, enabled: bool, minutes: int = 60):
    if enabled and minutes < 15:
        await reply_interaction(interaction, embed=err_embed("Minimum 15 minutes."))
        return
    cfg = await ensure_guild_config(interaction)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
        return
    gid, cid = interaction.guild_id, interaction.channel_id
    if enabled:
        cfg["male_pfp"][cid] = {"interval": minutes * 60}
        _last_drop[(gid, "male_pfp", cid)] = time.time()
        msg = f"👤 Male PFP **ON** — every **{minutes}m**."
    else:
        cfg["male_pfp"].pop(cid, None)
        _last_drop.pop((gid, "male_pfp", cid), None)
        msg = "Male PFP **OFF**."
    set_guild_config(gid, cfg)
    await reply_interaction(interaction, embed=ok_embed(msg))

@tree.command(name="female-pfp", description="Toggle Female PFP drops in THIS channel.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def female_pfp_cmd(interaction: discord.Interaction, enabled: bool, minutes: int = 60):
    if enabled and minutes < 15:
        await reply_interaction(interaction, embed=err_embed("Minimum 15 minutes."))
        return
    cfg = await ensure_guild_config(interaction)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
        return
    gid, cid = interaction.guild_id, interaction.channel_id
    if enabled:
        cfg["female_pfp"][cid] = {"interval": minutes * 60}
        _last_drop[(gid, "female_pfp", cid)] = time.time()
        msg = f"👤 Female PFP **ON** — every **{minutes}m**."
    else:
        cfg["female_pfp"].pop(cid, None)
        _last_drop.pop((gid, "female_pfp", cid), None)
        msg = "Female PFP **OFF**."
    set_guild_config(gid, cfg)
    await reply_interaction(interaction, embed=ok_embed(msg))

@tree.command(name="banner", description="Toggle GIF Banner drops in THIS channel.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def banner_cmd(interaction: discord.Interaction, enabled: bool, minutes: int = 120):
    if enabled and minutes < 30:
        await reply_interaction(interaction, embed=err_embed("Minimum 30 minutes."))
        return
    cfg = await ensure_guild_config(interaction)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
        return
    gid, cid = interaction.guild_id, interaction.channel_id
    if enabled:
        cfg["banner"][cid] = {"interval": minutes * 60}
        _last_drop[(gid, "banner", cid)] = time.time()
        msg = f"🎬 Banner **ON** — every **{minutes}m**."
    else:
        cfg["banner"].pop(cid, None)
        _last_drop.pop((gid, "banner", cid), None)
        msg = "Banner **OFF**."
    set_guild_config(gid, cfg)
    await reply_interaction(interaction, embed=ok_embed(msg))

# ============================================================
# /ai GROUP
# ============================================================
ai_group = app_commands.Group(name="ai", description="AI settings for this server/channel.")

@ai_group.command(name="channel", description="Toggle AI auto-reply in THIS channel.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def ai_channel(interaction: discord.Interaction, enabled: bool):
    cfg = await ensure_guild_config(interaction)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
        return
    cid = interaction.channel_id
    if enabled:
        if cid not in cfg["ai_channels"]:
            cfg["ai_channels"].append(cid)
        msg = "🤖 AI auto-reply **ON** in this channel."
    else:
        if cid in cfg["ai_channels"]:
            cfg["ai_channels"].remove(cid)
        msg = "AI auto-reply **OFF** in this channel."
    set_guild_config(interaction.guild_id, cfg)
    await reply_interaction(interaction, embed=ok_embed(msg))

@ai_group.command(name="server", description="Toggle AI for the ENTIRE server.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def ai_server(interaction: discord.Interaction, enabled: bool):
    cfg = await ensure_guild_config(interaction)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
        return
    cfg["ai_enabled"] = enabled
    set_guild_config(interaction.guild_id, cfg)
    await reply_interaction(
        interaction,
        embed=ok_embed(f"AI for **this server**: {'✅ ON' if enabled else '❌ OFF'}"),
    )

@ai_group.command(name="cooldown", description="Set per-server AI cooldown (seconds).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def ai_cooldown(interaction: discord.Interaction, seconds: int):
    if seconds < 1 or seconds > 300:
        await reply_interaction(interaction, embed=err_embed("1–300 seconds."))
        return
    cfg = await ensure_guild_config(interaction)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
        return
    cfg["cooldown"] = seconds
    set_guild_config(interaction.guild_id, cfg)
    await reply_interaction(interaction, embed=ok_embed(f"Cooldown: **{seconds}s**"))

tree.add_command(ai_group)

# ============================================================
# /stop
# ============================================================
class StopView(discord.ui.View):
    def __init__(self, cfg: Dict[str, Any], channel_id: int):
        super().__init__(timeout=180)
        opts = []
        for key in DICT_FEATURES:
            if channel_id in cfg.get(key, {}):
                opts.append(discord.SelectOption(label=FEATURE_LABELS[key], value=key))
        if channel_id in cfg["ai_channels"]:
            opts.append(discord.SelectOption(label=FEATURE_LABELS["ai"], value="ai"))
        if not opts:
            opts = [discord.SelectOption(label="Nothing running", value="none")]
        elif len(opts) > 1:
            opts.append(discord.SelectOption(label="🛑 Stop ALL", value="all"))
        sel = discord.ui.Select(placeholder="Pick what to stop...", options=opts[:25])
        sel.callback = self._cb
        self.add_item(sel)

    async def _cb(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return
        if not interaction.user.guild_permissions.administrator:
            await reply_interaction(interaction, embed=err_embed("Admin only."))
            return
        cfg = await ensure_guild_config(interaction)
        if cfg is None:
            await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
            return

        choice = interaction.data["values"][0]
        gid, cid = interaction.guild_id, interaction.channel_id
        stopped = []
        if choice == "all":
            for k in DICT_FEATURES:
                if cid in cfg.get(k, {}):
                    cfg[k].pop(cid, None)
                    _last_drop.pop((gid, k, cid), None)
                    stopped.append(k)
            if cid in cfg["ai_channels"]:
                cfg["ai_channels"].remove(cid)
                stopped.append("ai")
        elif choice == "ai":
            if cid in cfg["ai_channels"]:
                cfg["ai_channels"].remove(cid)
                stopped.append("ai")
        elif choice in DICT_FEATURES:
            if cid in cfg.get(choice, {}):
                cfg[choice].pop(cid, None)
                _last_drop.pop((gid, choice, cid), None)
                stopped.append(choice)

        if stopped:
            set_guild_config(gid, cfg)
            msg = ok_embed(f"🛑 Stopped: **{', '.join(stopped)}**")
        else:
            msg = info_embed("Nothing running.")
        await edit_interaction(interaction, embed=msg, view=None)

@tree.command(name="stop", description="Stop a running feature in THIS channel.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def stop_cmd(interaction: discord.Interaction):
    cfg = await ensure_guild_config(interaction)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
        return
    await reply_interaction(
        interaction,
        embed=info_embed("Pick what to stop:"),
        view=StopView(cfg, interaction.channel_id),
    )

# ============================================================
# ADMIN UTILS
# ============================================================
@tree.command(name="say", description="Make the bot say something or send a file (max 5MB).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def say_cmd(
    interaction: discord.Interaction,
    text: Optional[str] = None,
    file: Optional[discord.Attachment] = None,
):
    if not text and not file:
        await reply_interaction(interaction, embed=err_embed("Provide text or file."))
        return
    if file and file.size > MAX_SAY_FILE_BYTES:
        await reply_interaction(
            interaction, embed=err_embed("File too large (max **5 MB** to protect bandwidth).")
        )
        return
    await interaction.response.defer(ephemeral=True)
    kwargs: Dict[str, Any] = {
        "allowed_mentions": discord.AllowedMentions(everyone=False, roles=False, users=True)
    }
    if text:
        kwargs["content"] = text[:2000]
    if file:
        kwargs["file"] = await file.to_file()
    try:
        await interaction.channel.send(**kwargs)
        await interaction.delete_original_response()
    except discord.HTTPException as e:
        await reply_interaction(interaction, embed=err_embed(f"Could not send message: `{e.status}`"))

@tree.command(name="dm-all", description="⚠️ Broadcast DM (1/day/server, max 250 members, text/URL only).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(administrator=True)
async def dm_all_cmd(
    interaction: discord.Interaction,
    text: str,
    image_url: Optional[str] = None,
):
    if image_url and not is_valid_http_url(image_url):
        await reply_interaction(interaction, embed=err_embed("`image_url` must be a valid `http://` or `https://` URL."))
        return

    cfg = await ensure_guild_config(interaction)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
        return

    now = time.time()
    remaining = DM_ALL_DAILY_LIMIT_S - (now - cfg.get("dm_all_last_used", 0))
    if remaining > 0:
        h, m = int(remaining // 3600), int((remaining % 3600) // 60)
        await reply_interaction(interaction, embed=err_embed(f"⏰ Daily limit reached. Available in **{h}h {m}m**."))
        return

    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    if not guild.chunked:
        try:
            await guild.chunk(cache=True)
        except Exception as e:
            log.warning("Guild chunk failed (%s): %s", guild.id, e)

    members = [m for m in guild.members if not m.bot]
    if len(members) > DM_ALL_MAX_MEMBERS:
        await reply_interaction(
            interaction,
            embed=err_embed(
                f"Server has **{len(members)}** members (cap: **{DM_ALL_MAX_MEMBERS}** "
                "to prevent Discord anti-spam quarantine)."
            ),
        )
        return

    cfg["dm_all_last_used"] = now
    set_guild_config(guild.id, cfg)

    await interaction.followup.send(
        embed=info_embed(f"📨 Broadcasting to **{len(members)}** members..."),
        ephemeral=True,
    )

    dm_embed = brand_embed(title=f"📢 Announcement from {guild.name}", description=text[:4000])
    if image_url:
        dm_embed.set_image(url=image_url)

    success, failed = 0, 0
    start_ts = time.time()
    for i, member in enumerate(members, start=1):
        try:
            await member.send(embed=dm_embed)
            success += 1
            await asyncio.sleep(1.5)
        except discord.Forbidden:
            failed += 1
        except discord.HTTPException as e:
            failed += 1
            log.warning("DM failed (%s): %s", member.id, e)
            await asyncio.sleep(2.5)
        if i % 50 == 0 and (time.time() - start_ts) < 840:
            try:
                await interaction.edit_original_response(
                    embed=info_embed(f"📨 Progress: {i}/{len(members)}")
                )
            except discord.HTTPException:
                pass

    report = ok_embed(f"📨 **Broadcast Done**\n✅ Sent: {success}\n❌ Failed: {failed}")
    if (time.time() - start_ts) < 840:
        try:
            await interaction.followup.send(embed=report, ephemeral=True)
            return
        except discord.HTTPException:
            pass
    try:
        await interaction.user.send(embed=report)
    except discord.HTTPException:
        pass

@tree.command(name="status", description="Bot status & health diagnostics for this server.")
@app_commands.guild_only()
async def status_cmd(interaction: discord.Interaction):
    cfg = await ensure_guild_config(interaction)
    if cfg is None:
        await reply_interaction(interaction, embed=err_embed("Storage temporarily unavailable."))
        return
    uptime_m = int((time.time() - bot.started_at) // 60)
    e = brand_embed(
        title="⚙️ F0RB1D STATUS",
        description=f"**{len(bot.guilds)} servers** • uptime **{uptime_m}m** • model `{AI_MODEL}`",
    )
    e.add_field(
        name="🤖 AI (server)",
        value=f"{'✅ ON' if cfg['ai_enabled'] else '❌ OFF'} • cooldown **{cfg['cooldown']}s**",
        inline=True,
    )
    e.add_field(
        name="💾 Storage",
        value=f"{'🟢 Upstash' if UPSTASH_URL else '🟡 Local'} • {len(_guild_dirty)} pending",
        inline=True,
    )
    active = [l for k, l in FEATURE_LABELS.items() if feature_is_on(cfg, interaction.channel_id, k)]
    e.add_field(name="🔁 This channel", value=", ".join(active) or "*(none)*", inline=False)
    e.add_field(
        name="⚡ Breakers",
        value=(
            f"AI {ai_breaker.status_str()} • Unsplash {unsplash_breaker.status_str()} • "
            f"GIPHY {giphy_breaker.status_str()} • Meme {meme_breaker.status_str()} • "
            f"Draw {draw_breaker.status_str()}"
        ),
        inline=False,
    )
    await reply_interaction(interaction, embed=e)

# ============================================================
# ERROR HANDLER
# ============================================================
@tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "**Admin only**, bro."
    elif isinstance(error, app_commands.NoPrivateMessage):
        msg = "This command only works inside a server."
    elif isinstance(error, app_commands.CommandOnCooldown):
        msg = f"Slow down — try again in **{error.retry_after:.1f}s**."
    else:
        log.error("Slash command error in /%s", getattr(interaction.command, "name", "?"), exc_info=error)
        msg = "Something went wrong while running that command."
    try:
        await reply_interaction(interaction, embed=err_embed(msg), ephemeral=True)
    except discord.HTTPException:
        pass

# ============================================================
# TICKERS (Crash-proof loops)
# ============================================================
@tasks.loop(seconds=30)
async def master_tickers():
    if not bot.is_ready():
        await flush_guilds()
        return
    now = time.time()
    for guild_id in list(_guild_loaded):
        cfg = _guild_cache.get(guild_id)
        if not cfg:
            continue
        for feat in TIMED_FEATURES:
            for cid, c in list(cfg.get(feat, {}).items()):
                tkey = (guild_id, feat, cid)
                last = _last_drop.setdefault(tkey, now)
                interval = max(60, int(c.get("interval", 3600)))
                if now - last >= interval:
                    _last_drop[tkey] = now
                    if feat == "chat":
                        spawn_task(fire_chat_drop(guild_id, cid, c))
                    elif feat == "meme":
                        spawn_task(fire_meme_drop(guild_id, cid, c))
                    elif feat == "icons":
                        spawn_task(fire_icon_drop(guild_id, cid, c))
                    elif feat == "male_pfp":
                        spawn_task(fire_pfp_drop(guild_id, cid, c, "boy"))
                    elif feat == "female_pfp":
                        spawn_task(fire_pfp_drop(guild_id, cid, c, "girl"))
                    elif feat == "banner":
                        spawn_task(fire_banner_drop(guild_id, cid, c))
    await flush_guilds()

@master_tickers.before_loop
async def _before_master():
    await bot.wait_until_ready()

@master_tickers.error
async def _master_error(error: BaseException):
    log.error("master_tickers loop error", exc_info=error)

@tasks.loop(seconds=PRUNE_INTERVAL_S)
async def prune_ticker():
    prune_trackers()

@prune_ticker.error
async def _prune_error(error: BaseException):
    log.error("prune_ticker loop error", exc_info=error)

# ============================================================
# EVENTS
# ============================================================
@bot.event
async def on_ready():
    global _backoff_seconds
    _backoff_seconds = 60
    log.info("Connected as %s (%s) across %d guilds", bot.user, bot.user.id, len(bot.guilds))
    unloaded = [g.id for g in bot.guilds if g.id not in _guild_loaded]
    if unloaded:
        sem = asyncio.Semaphore(10)
        async def _preload(gid: int):
            async with sem:
                await load_guild_config(gid)
        await asyncio.gather(*[_preload(gid) for gid in unloaded])
        log.info("Loaded configs for %d/%d guilds", len(_guild_loaded), len(bot.guilds))

@bot.event
async def on_guild_join(guild: discord.Guild):
    try:
        cfg = await load_guild_config(guild.id)
        if cfg is None or cfg.get("setup_sent"):
            return
        ch = guild.system_channel
        if not ch or not ch.permissions_for(guild.me).send_messages:
            ch = next(
                (c for c in guild.text_channels if c.permissions_for(guild.me).send_messages),
                None,
            )
        if not ch:
            return
        cfg["setup_sent"] = True
        set_guild_config(guild.id, cfg)
        await ch.send(
            content=f"👋 **Thanks for adding F0RB1D!** Click buttons below to set up <#{ch.id}>.",
            embed=build_help_embed(cfg, ch.id),
            view=HelpView(cfg, ch.id, persistent=False),
        )
    except Exception as e:
        log.warning("on_guild_join failed (%s): %s", guild.id, e)

@bot.event
async def on_guild_remove(guild: discord.Guild):
    cleanup_guild_memory(guild.id)
    log.info("Cleaned up memory after leaving guild %s", guild.id)

@bot.event
async def on_member_join(member: discord.Member):
    cfg = await load_guild_config(member.guild.id)
    if cfg is None:
        return
    dm_sent = False
    for cid, wcfg in list(cfg.get("welcome", {}).items()):
        ch = resolve_channel(member.guild.id, cid, "welcome")
        if not ch:
            continue
        send_dm = bool(wcfg.get("dm_user", True)) and not dm_sent
        await send_greeting(ch, member, wcfg, "welcome", dm_user=send_dm)
        if send_dm:
            dm_sent = True

@bot.event
async def on_member_remove(member: discord.Member):
    cfg = await load_guild_config(member.guild.id)
    if cfg is None:
        return
    for cid, lcfg in list(cfg.get("leave", {}).items()):
        ch = resolve_channel(member.guild.id, cid, "leave")
        if not ch:
            continue
        await send_greeting(ch, member, lcfg, "leave")

# ============================================================
# ON_MESSAGE (AI Chat, OCR, Anti-Spam, [DRAW])
# ============================================================
def _build_sys_prompt(channel_name: str) -> str:
    ch = channel_name.lower()
    sys_prompt = "You are the Omni-Intelligent AI Core of F0RB1D."
    if any(k in ch for k in ("executor", "ui-design", "luau", "coding")):
        sys_prompt += " Expert programmer. Help with Luau, UI design, scripting."
    elif "minecraft" in ch:
        sys_prompt += " Minecraft channel. Talk building, redstone, survival."
    elif "brookhaven" in ch:
        sys_prompt += " Brookhaven (Roblox) channel. Chill Roblox gamer."
    elif "marketplace" in ch:
        sys_prompt += " Marketplace channel. Help with trading."
    else:
        sys_prompt += " Persona: chill gamer bro. Discord markdown. Never say 'As an AI'."
    sys_prompt += (
        "\nIf insulted, drop a cold reality check."
        "\nIf told to repeat/spam text or ping everyone, REJECT with [SHIELD_ACTIVATED] + roast."
        "\nAPI TRIGGER (only when explicitly asked to draw/generate an image): [DRAW] <prompt>"
        "\nOtherwise: concise, sharp reply."
    )
    return sys_prompt

def _trim_history(hist: List[Dict[str, str]]) -> List[Dict[str, str]]:
    if len(hist) <= MAX_HISTORY:
        return hist
    trimmed = [hist[0]] + hist[-(MAX_HISTORY - 1):]
    if len(trimmed) > 1 and trimmed[1]["role"] == "assistant":
        trimmed.pop(1)
    return trimmed

@bot.event
async def on_message(message: discord.Message):
    if not message.guild or message.author.bot or bot.user is None:
        return

    cfg = await load_guild_config(message.guild.id)
    if cfg is None or not cfg["ai_enabled"]:
        return

    is_pinged = bot.user in message.mentions
    is_ai_channel = message.channel.id in cfg["ai_channels"]
    if not (is_pinged or is_ai_channel):
        return

    gid = message.guild.id
    uid = message.author.id
    key = (gid, uid)
    raw = message.content or ""
    now = time.time()

    is_spamming, time_left = check_spam(gid, uid, raw, is_pinged)
    if is_spamming:
        if now - user_spam_warned.get(key, 0.0) > 5:
            _lru_set(user_spam_warned, key, now, MAX_TRACKED_USERS)
            try:
                await message.reply(f"🛑 Timed out. Wait **{time_left}s**.")
            except discord.HTTPException:
                pass
        return

    cooldown = int(cfg.get("cooldown", 4))
    if key in user_cooldowns and (now - user_cooldowns[key]) < cooldown:
        return

    ai_limit = int(cfg.get("ai_limit", 5))
    stamps = [t for t in user_ai_calls.get(key, []) if now - t < AI_CALL_WINDOW]
    if len(stamps) >= ai_limit:
        return
    while global_ai_calls and (now - global_ai_calls[0]) > AI_CALL_WINDOW:
        global_ai_calls.popleft()
    if len(global_ai_calls) >= GLOBAL_AI_LIMIT:
        return

    stamps.append(now)
    _lru_set(user_ai_calls, key, deque(stamps, maxlen=max(ai_limit, 10)), MAX_TRACKED_USERS)
    global_ai_calls.append(now)
    _lru_set(user_cooldowns, key, now, MAX_TRACKED_USERS)

    if is_pinged:
        raw = raw.replace(f"<@{bot.user.id}>", "").replace(f"<@!{bot.user.id}>", "").strip()

    image_url = next(
        (a.url for a in message.attachments if a.content_type and a.content_type.startswith("image/")),
        None,
    )
    if not raw.strip() and not image_url:
        try:
            await message.reply("Tag me with something!")
        except discord.HTTPException:
            pass
        return

    if image_url and OCR_API_KEY:
        try:
            await message.add_reaction("👁️")
        except discord.HTTPException:
            pass
        text = await scan_image_text(image_url)
        if not raw.strip():
            raw = f"Read this image: '{text}'" if text else "User sent an image with no readable text."
        elif text:
            raw += f"\n\n[OCR: '{text}']"
    elif image_url and not raw.strip():
        raw = "User sent an image, but OCR is not configured."

    raw = raw[:MAX_MESSAGE_CHARS]
    sys_prompt = _build_sys_prompt(getattr(message.channel, "name", "general"))

    hist = chat_history.get(key)
    if hist is None:
        hist = [{"role": "system", "content": sys_prompt}]
    else:
        hist[0] = {"role": "system", "content": sys_prompt}

    hist.append({"role": "user", "content": raw})
    hist = _trim_history(hist)
    _lru_set(chat_history, key, hist, MAX_TRACKED_USERS)

    reply = await ai_chat(hist)
    if not reply:
        if len(hist) > 1 and hist[-1]["role"] == "user":
            hist.pop()
        return

    if "[SHIELD_ACTIVATED]" in reply:
        if len(hist) > 1 and hist[-1]["role"] == "user":
            hist.pop()
        roasts = [
            "Bro really thought that would work 🥱",
            "F0RB1D is laughing at you 💀",
            "Sweating this hard to trick a bot and failing 😭",
            "Zero power over the Enforcer 🛑",
        ]
        try:
            await message.reply(random.choice(roasts))
        except discord.HTTPException:
            pass
        return

    if "[DRAW]" in reply:
        if len(hist) > 1 and hist[-1]["role"] == "user":
            hist.pop()
        clean = (
            reply.split("[DRAW]", 1)[1]
            .replace("*", "").replace("_", "").replace("`", "")
            .replace("[", "").replace("]", "").strip()[:300]
        )
        if not clean:
            try:
                await message.reply(embed=err_embed("Empty draw prompt."))
            except discord.HTTPException:
                pass
            return
        if not POLLINATIONS_KEY:
            try:
                await message.reply(embed=err_embed("Image generation is not configured on this bot."))
            except discord.HTTPException:
                pass
            return
        async with message.channel.typing():
            img_res = await fetch_pollinations_image(clean)
        if not img_res:
            try:
                await message.reply(embed=err_embed("Image generator is busy or rate-limited. Try later."))
            except discord.HTTPException:
                pass
            return
        img_bytes, filename = img_res
        e = brand_embed(title=f"🎨 {clean}"[:256], description="Generated by F0RB1D AI")
        e.set_image(url=f"attachment://{filename}")
        try:
            await message.reply(embed=e, file=discord.File(io.BytesIO(img_bytes), filename=filename))
        except discord.HTTPException as ex:
            log.warning("Draw reply failed: %s", ex)
        return

    try:
        if len(reply) > 1950:
            reply = reply[:1947] + "..."
        await message.reply(reply)
        hist.append({"role": "assistant", "content": reply})
        chat_history[key] = _trim_history(hist)
    except discord.HTTPException as e:
        if len(hist) > 1 and hist[-1]["role"] == "user":
            hist.pop()
        log.warning("AI reply failed: %s", e)

# ============================================================
# HEALTH SERVER (Render port binding + uptime monitor endpoint)
# ============================================================
async def start_health() -> web.AppRunner:
    async def _root(_: web.Request) -> web.Response:
        return web.Response(text="F0RB1D: ONLINE")

    async def _health(_: web.Request) -> web.Response:
        if shutdown_event and shutdown_event.is_set():
            return web.json_response({"status": "closing"}, status=503)
        return web.json_response(
            {
                "status": "ok" if bot.is_ready() else "connecting",
                "guilds": len(bot.guilds),
                "uptime_s": int(time.time() - bot.started_at),
            }
        )

    app = web.Application()
    app.router.add_get("/", _root)
    app.router.add_get("/health", _health)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info("Health server listening on :%d", PORT)
    return runner

# ============================================================
# ENTRYPOINT (Cloudflare 429 Backoff + Graceful SIGTERM Flush)
# ============================================================
async def main():
    global shutdown_event, _backoff_seconds
    shutdown_event = asyncio.Event()
    runner = await start_health()
    loop = asyncio.get_running_loop()

    def _request_shutdown(sig_name: str):
        log.info("Received %s — shutting down gracefully...", sig_name)
        if shutdown_event:
            shutdown_event.set()
        if not bot.is_closed():
            spawn_task(bot.close())

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_shutdown, sig.name)
        except NotImplementedError:
            pass

    try:
        while not shutdown_event.is_set():
            try:
                await bot.start(DISCORD_TOKEN)
                break
            except discord.LoginFailure:
                log.critical("Invalid DISCORD_BOT_TOKEN — regenerate and update it in Render Environment.")
                sys.exit(1)
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                status = getattr(e, "status", None)
                if isinstance(e, discord.HTTPException) and status is not None and status < 500 and status != 429:
                    raise
                wait = min(_backoff_seconds, 600) + random.uniform(5, 25)
                log.warning(
                    "Discord/Cloudflare connection blocked (%s) — backing off %.0fs",
                    f"HTTP {status}" if status else type(e).__name__,
                    wait,
                )
                if not bot.is_closed():
                    await bot.close()
                try:
                    await asyncio.wait_for(shutdown_event.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass
                if not shutdown_event.is_set():
                    bot.http.connector = discord.utils.MISSING
                    bot.clear()
                    _backoff_seconds = min(_backoff_seconds * 2, 600)
    finally:
        if master_tickers.is_running():
            master_tickers.cancel()
        if prune_ticker.is_running():
            prune_ticker.cancel()
        if not bot.is_closed():
            await bot.close()
        await flush_guilds()
        await sessions.close()
        await runner.cleanup()
        log.info("Shutdown complete.")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Interrupted.")
    except Exception as exc:
        log.critical("Fatal crash", exc_info=exc)
        sys.exit(1)
