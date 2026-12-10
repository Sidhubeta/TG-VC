"""YouTube via yt-dlp: search, playlists, stream resolving, audio cache, range proxy, lyrics."""
import asyncio
import base64
import logging
import os
import re
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlparse

from starlette.requests import Request
from starlette.responses import FileResponse, Response, StreamingResponse

from . import config, warp
from .http import httpx

log = logging.getLogger("music")

try:
    import yt_dlp
except ImportError:  # pragma: no cover
    yt_dlp = None

# yt-dlp loads its plugins (the PO-token provider YouTube needs) the first time a YoutubeDL is created, and that
# check isn't thread-safe. Two songs resolved at once in two threads loaded the plugin twice ("BgUtilHTTP already
# registered"), and that lookup went without a PO token: YouTube answered 403 to its stream links. Load them once,
# here, before any thread runs.
POT_PLUGIN = False
if yt_dlp is not None:
    try:
        from yt_dlp.plugins import all_plugins_loaded, load_all_plugins
        if not all_plugins_loaded.value:
            load_all_plugins()
        import importlib.util
        POT_PLUGIN = importlib.util.find_spec("yt_dlp_plugins.extractor.getpot_bgutil_http") is not None
    except Exception as e:  # pragma: no cover
        log.warning("yt-dlp plugins failed to load: %s", e)

CACHE_DIR = os.path.join(config.DATA_DIR, "audio")
os.makedirs(CACHE_DIR, exist_ok=True)
COOKIE_FILE = os.path.join(config.DATA_DIR, "cookies.txt")
COOKIES: dict = {"source": "", "count": 0, "at": 0.0, "error": ""}  # for the Health page


def normalize_cookies(text: str) -> tuple[str, int]:
    """A cookies.txt as yt-dlp needs it, and how many YouTube cookies it has. Pastes (batbin, chats) often turn the
    tabs between the fields into spaces, and yt-dlp then reads no cookies at all: each line is put back together
    from its 7 fields."""
    out, n = ["# Netscape HTTP Cookie File"], 0
    for line in text.replace("\ufeff", "").replace("\r", "").split("\n"):
        line = line.strip()
        if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        fields = line.split("\t")
        if len(fields) != 7:
            fields = line.split(None, 6)
        if len(fields) != 7 or not fields[4].lstrip("-").isdigit():
            continue
        out.append("\t".join(fields))
        if "youtube.com" in fields[0] or "google.com" in fields[0]:
            n += 1
    return "\n".join(out) + "\n", n


def _save_cookies(text: str, source: str) -> bool:
    clean, n = normalize_cookies(text)
    if not n:
        COOKIES.update(error=f"{source}: no YouTube cookies found in it (is it a cookies.txt?)")
        log.error(COOKIES["error"])
        return False
    tmp = COOKIE_FILE + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(clean)
    os.replace(tmp, COOKIE_FILE)
    COOKIES.update(source=source, count=n, at=time.time(), error="")
    return True


try:
    if config.YT_COOKIES_B64 and not config.COOKIES_URL:
        _save_cookies(base64.b64decode(config.YT_COOKIES_B64.strip().strip('"\'')).decode("utf-8", "replace"), "YT_COOKIES_B64")
    elif config.YT_COOKIES and not config.COOKIES_URL:
        _save_cookies(config.YT_COOKIES.replace("\\n", "\n"), "YT_COOKIES")
except Exception as _e:  # a broken value: say so and go on without cookies (it used to stop the server starting)
    COOKIES["error"] = f"YT_COOKIES_B64 / YT_COOKIES couldn't be read: {_e}"
    log.error("%s — going on without cookies", COOKIES["error"])


def _raw_url(url: str) -> str:
    """The plain-text address of a paste: batbin.me/abc -> batbin.me/raw/abc, pastebin.com/abc -> pastebin.com/raw/abc."""
    m = re.match(r"(https?://(?:www\.)?(batbin\.me|pastebin\.com|katb\.in|nekobin\.com))/(?:raw/)?([\w-]+)/?$", url.strip())
    if m:
        return f"{m.group(1)}/raw/{m.group(3)}"
    return url.strip()


async def cookies_loop():
    """COOKIES_URL: fetch the cookies at start and every 6 hours (a new paste needs no redeploy)."""
    if not config.COOKIES_URL:
        return
    while True:
        try:
            r = await http().get(_raw_url(config.COOKIES_URL), timeout=20, headers={"User-Agent": "Mozilla/5.0"})
            if r.status_code != 200:
                raise RuntimeError(f"the link answered {r.status_code}")
            if _save_cookies(r.text, "COOKIES_URL"):
                _level["n"], _level["until"] = 0, 0.0  # (fresh cookies: use them again at once)
                log.info("cookies loaded from COOKIES_URL: %d YouTube cookies", COOKIES["count"])
        except Exception as e:
            COOKIES["error"] = f"COOKIES_URL: {str(e) or type(e).__name__}"[:200]
            log.warning(COOKIES["error"])
        await asyncio.sleep(6 * 3600)

_info_cache: dict[str, tuple[float, dict]] = {}
STATS: dict = {"yt_ok_at": 0.0, "yt_err_at": 0.0, "yt_err": "", "dl_ok_at": 0.0, "dl_err_at": 0.0, "dl_err": ""}  # Health page
REFUSED: "deque[float]" = deque(maxlen=500)  # when YouTube refused a song link (403/410)


def youtube_blocking() -> bool:
    """YouTube is refusing the server in general right now (not just one song): its last answer was an error, or
    many song links were refused in the last few minutes."""
    cut = time.time() - 300
    return STATS["yt_err_at"] > STATS["yt_ok_at"] or sum(1 for t in REFUSED if t > cut) >= 8


def refused_last_hour() -> int:
    cut = time.time() - 3600
    return sum(1 for t in REFUSED if t > cut)


async def download_test() -> dict:
    """For the Health page's Test button: look a tiny public video up AND download its sound, the way songs are
    cached. The lookup alone passed while YouTube refused every song file."""
    vid, t = "jNQXAC9IVRw", time.time()
    try:
        info = await resolve(vid, force=True)
    except Exception as e:
        return {"ok": False, "detail": f"YouTube lookup failed: {str(e)[:200]}"}
    f = pick_audio(info, "aac", "medium") or pick_audio(info, "opus", "medium")
    if not f:
        return {"ok": False, "detail": "YouTube gave no audio formats" + _warn_tail()}
    before = STATS["dl_ok_at"]
    path = _fmt_path(vid, f)
    if os.path.exists(path):
        os.remove(path)
    await _download(vid, f)
    if os.path.exists(path) and STATS["dl_ok_at"] > before:
        return {"ok": True, "detail": f"YouTube works: lookup + download ({STATS['dl_via']}), {time.time() - t:.1f} s in all"}
    return {"ok": False, "detail": f"Lookup works, but the download failed: {STATS['dl_err'][:150]}" + _warn_tail()}


def _warn_tail() -> str:
    recent = [w for ts, w in WARNINGS if time.time() - ts < 3600]
    return (" · yt-dlp says: " + recent[-1][:200]) if recent else ""


async def pot_check() -> dict:
    """For the Health page: does the PO-token provider answer?"""
    if not config.POT_PROVIDER_URL:
        return {"ok": False, "detail": "POT_PROVIDER_URL not set — YouTube blocks the server more often"}
    try:
        r = await http().get(config.POT_PROVIDER_URL.rstrip("/") + "/ping", timeout=4)
        if r.status_code == 200:
            v = (r.json() or {}).get("version", "")
            return {"ok": True, "detail": f"Answers ({config.POT_PROVIDER_URL})" + (f" · version {v}" if v else "")}
        return {"ok": False, "detail": f"Answered {r.status_code} — check the provider service and the port (4416)"}
    except Exception as e:
        return {"ok": False, "detail": f"Can't reach {config.POT_PROVIDER_URL}: {str(e)[:100]} — check the address "
                                       "(http://<service>.railway.internal:4416) and that the service is running"}
_downloads: dict[str, asyncio.Task] = {}
_resolve_locks: dict[str, asyncio.Lock] = {}
_http: httpx.AsyncClient | None = None
CHUNK = 8 * 1024 * 1024  # googlevideo throttles big open ranges; serve in 8MB pieces
VID_RE = re.compile(r"[\w-]{11}")


def valid_id(vid: str) -> bool:
    return bool(vid) and bool(VID_RE.fullmatch(vid))


def http() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(timeout=httpx.Timeout(30, connect=10), follow_redirects=True)
    return _http


_sthttp: httpx.AsyncClient | None = None


_sthttp_proxy: str | None = None


def stream_http() -> httpx.AsyncClient:
    """Song streams and downloads. Each listener's stream holds a connection for the whole song; on the shared
    client (100 connections) a big room used up the pool and thumbnails, lyrics and new streams timed out.
    Through the YouTube proxy when there is one (song links only work from the address that looked them up)."""
    global _sthttp, _sthttp_proxy
    proxy = warp.proxy_url()
    if _sthttp is None or proxy != _sthttp_proxy:
        old = _sthttp
        _sthttp_proxy = proxy
        _sthttp = httpx.AsyncClient(timeout=httpx.Timeout(30, connect=10, pool=20), follow_redirects=True,
                                    limits=httpx.Limits(max_connections=600, max_keepalive_connections=60),
                                    **({"proxy": proxy} if proxy else {}))
        if old is not None:  # (requests still running on the old one finish; it's closed a minute later)
            asyncio.get_running_loop().call_later(60, lambda: asyncio.ensure_future(old.aclose()))
    return _sthttp


def ffmpeg_proxy() -> list[str]:
    """ffmpeg arguments for reading a YouTube link through the proxy (ffmpeg takes HTTP proxies only)."""
    p = warp.proxy_url()
    return ["-http_proxy", p] if p and p.startswith("http") else []


# yt-dlp and ffmpeg work (seconds each) runs on its own threads, so it can't hold up anything else
_POOL = ThreadPoolExecutor(8, thread_name_prefix="yt")


def _bg(fn, *args, **kw):
    loop = asyncio.get_running_loop()
    return loop.run_in_executor(_POOL, lambda: fn(*args, **kw))


# yt-dlp's warnings say why YouTube refuses songs ("PO token required", "SABR", "n challenge failed"…). They were
# thrown away, so a server whose every song link got 403 showed nothing but the 403. Each different warning is logged
# (once an hour) and the latest ones are on the Health page.
WARNINGS: "deque[tuple[float, str]]" = deque(maxlen=12)
_warned: dict[str, float] = {}


class _QuietLog:
    def debug(self, msg): pass
    def info(self, msg): pass

    def warning(self, msg):
        if "429" in str(msg) or "Too Many Requests" in str(msg):
            mark_429()
        text = re.sub(r"\b[\w-]{11}\b", "…", str(msg))[:300]  # (one line per kind, not per song)
        now = time.time()
        if now - _warned.get(text, 0) > 3600:
            _warned[text] = now
            if len(_warned) > 200:
                _warned.clear()
            log.warning("yt-dlp warning: %s", text)
            WARNINGS.append((now, text))

    def error(self, msg):
        if "429" in str(msg) or "Too Many Requests" in str(msg):
            mark_429()
        log.info("yt-dlp: %s", str(msg)[:300])


def mark_429():
    STATS["yt_429_at"] = time.time()


def youtube_busy() -> bool:
    """YouTube said "Too Many Requests" in the last 10 minutes: only what's needed now (the song playing, the next
    one) is looked up; songs tapped in search and the ones further down the queue wait."""
    return time.time() - STATS.get("yt_429_at", 0) < 600


# When YouTube refuses the server, the settings are changed by themselves instead of someone changing Railway
# variables one by one. 0 = as set up; 1 = without the cookies, only when YouTube says they're stale ("The page needs
# to be reloaded"); 2 = with the cookies, but yt-dlp's own defaults (no YT_EXTRACTOR_ARGS, no forced PO tokens), for
# other refusals (403, no formats). "Sign in to confirm you're not a bot" never drops the cookies — it asks for them:
# dropping them for it left the server without cookies for hours with good ones loaded, and every song refused.
# The level that worked is kept for 30 minutes, then the full setup is tried again.
LEVELS = ["as set up", "without the YouTube cookies", "with yt-dlp's default settings (cookies kept)"]
_level = {"n": 0, "until": 0.0}


def _cur_level() -> int:
    if _level["n"] and time.time() > _level["until"]:
        _level["n"] = 0
    return _level["n"]


def _set_level(n: int):
    if n != _level["n"]:
        log.warning("YouTube: now %s", LEVELS[n])
    _level["n"], _level["until"] = n, time.time() + 1800


_STALE_RE = re.compile(r"page needs to be reloaded|cookies are no longer valid|cookies[^.]{0,40}(expired|invalid)", re.I)
_BOT_RE = re.compile(r"sign in to confirm|not a bot", re.I)


def _next_level(n: int, msg: str, tried: set) -> int | None:
    """What to try after level n was refused with msg (None: nothing else is worth a try)."""
    has_cookies = os.path.exists(COOKIE_FILE)
    extras = bool(config.YT_EXTRACTOR_ARGS or config.POT_PROVIDER_URL)  # (else level 2 is the same as 0)
    if _STALE_RE.search(msg) and has_cookies:
        order = [1]
    elif _BOT_RE.search(msg):
        order = [0, 2] if has_cookies else []  # (needs the cookies: back to them, never away from them)
    else:
        order = [2, 0]
    for o in order:
        if o in tried or (o == 2 and not extras):
            continue
        return o
    return None


_REFUSED_RE = re.compile(r"page needs to be reloaded|sign in to confirm|not a bot|403|forbidden|cookies|po token|"
                         r"requested format is not available|no video formats", re.I)


def _extractor_args(level: int = 0) -> dict:
    """YouTube settings for yt-dlp. With a PO token provider, a token is fetched for every request (also the song
    files, where YouTube answers 403 after the first part without one). YT_EXTRACTOR_ARGS adds or overrides settings
    the way yt-dlp's --extractor-args does, e.g. "youtube:player_client=tv,web_safari" (several: separated by spaces)."""
    args: dict = {}
    if config.POT_PROVIDER_URL:
        args["youtubepot-bgutilhttp"] = {"base_url": [config.POT_PROVIDER_URL]}
        if level < 2:
            args["youtube"] = {"fetch_pot": ["always"]}
    for part in (config.YT_EXTRACTOR_ARGS.split() if level < 2 else []):
        ie, _, kv = part.partition(":")
        for item in kv.split(";"):
            k, _, v = item.partition("=")
            if ie and k:
                args.setdefault(ie.lower(), {})[k.strip()] = [x.strip() for x in v.split(",") if x.strip()]
    return args


def _opts(level: int | None = None, **extra) -> dict:
    level = _cur_level() if level is None else level
    o = {"logger": _QuietLog(), "quiet": True, "no_warnings": False, "skip_download": True, "noplaylist": True,
         "socket_timeout": 15, "retries": 3, "extractor_retries": 2}
    if os.path.exists(COOKIE_FILE) and level != 1:
        o["cookiefile"] = COOKIE_FILE
    if proxy := warp.proxy_url():
        o["proxy"] = proxy
    ea = _extractor_args(level)
    if ea:
        o["extractor_args"] = ea
    o.update(extra)
    return o


def _thumb(vid: str) -> str:
    return f"/api/thumb/{vid}"


def _track(e: dict) -> dict | None:
    vid = e.get("id")
    if not vid or len(vid) != 11:
        return None
    if e.get("live_status") in ("is_live", "is_upcoming"):
        return None
    # playlists list removed and private uploads too ("[Private video]", "[Deleted video]"): they can't be played,
    # and with no length the room used to wait on them forever
    if e.get("availability") in ("private", "needs_auth", "premium_only", "subscriber_only"):
        return None
    if re.fullmatch(r"\[(private|deleted|unavailable) video\]", (e.get("title") or "").strip().lower()):
        return None
    artist = e.get("artist") or e.get("channel") or e.get("uploader") or ""
    artist = re.sub(r"\s*-\s*Topic$", "", artist)
    try:
        dur = float(e.get("duration") or 0)
    except (TypeError, ValueError):
        dur = 0.0
    return {"id": vid, "title": e.get("track") or e.get("title") or "Unknown", "artist": artist,
            "duration": dur if 0 < dur < 86400 else 0.0, "thumb": _thumb(vid)}


def looks_like_id(text: str) -> bool:
    """A bare 11-letter text is taken as a video id only if it looks random: "Cheerleader" or "Bohemianish" are
    words to search for. Real ids almost always have a digit, - or _, or capitals after the first letter."""
    return bool(VID_RE.fullmatch(text)) and bool(re.search(r"[\d_-]", text) or re.search(r"[A-Z]", text[1:]))


def parse_youtube(text: str) -> tuple[str | None, str | None]:
    """Returns (video_id, playlist_id) from any YouTube / YT Music URL."""
    text = text.strip()
    if re.fullmatch(r"[\w-]{11}", text):
        return (text, None) if looks_like_id(text) else (None, None)
    try:
        u = urlparse(text if "://" in text else "https://" + text)
    except Exception:
        return None, None
    host = (u.hostname or "").lower()
    if not any(h in host for h in ("youtube.com", "youtu.be")):
        return None, None
    qs = parse_qs(u.query)
    vid = None
    if "youtu.be" in host:
        vid = u.path.strip("/")[:11]
    elif "v" in qs:
        vid = qs["v"][0][:11]
    elif m := re.match(r"/(shorts|live|embed)/([\w-]{11})", u.path):
        vid = m.group(2)
    if vid and not valid_id(vid):
        vid = None
    pl = qs.get("list", [None])[0]
    if pl and not re.fullmatch(r"[\w-]{10,64}", pl):
        pl = None
    if pl and pl.startswith("RD"):  # auto mixes: treat as single video
        pl = None
    return vid, pl


# ---- Spotify links: read the song names, find each song on YouTube ------------------------------------------
SPOTIFY_RE = re.compile(r"(?:open\.spotify\.com/(?:intl-[\w-]+/)?|spotify:)(playlist|album|track)[/:]([A-Za-z0-9]{22})")
_sp_token: tuple[float, str] = (0.0, "")


def parse_spotify(text: str) -> tuple[str, str] | None:
    m = SPOTIFY_RE.search(text or "")
    return (m.group(1), m.group(2)) if m else None


async def _spotify_api(kind: str, sid: str, limit: int) -> tuple[str, list[dict]]:
    global _sp_token
    if time.time() > _sp_token[0]:
        r = await http().post("https://accounts.spotify.com/api/token", data={"grant_type": "client_credentials"},
                              auth=(config.SPOTIFY_CLIENT_ID, config.SPOTIFY_CLIENT_SECRET))
        r.raise_for_status()
        j = r.json()
        _sp_token = (time.time() + j.get("expires_in", 3600) - 60, j["access_token"])
    h = {"Authorization": f"Bearer {_sp_token[1]}"}
    api = "https://api.spotify.com/v1"
    one = lambda t: {"title": t.get("name") or "", "artist": ", ".join(a["name"] for a in t.get("artists") or []),  # noqa: E731
                     "duration": round((t.get("duration_ms") or 0) / 1000)}
    if kind == "track":
        t = (await http().get(f"{api}/tracks/{sid}", headers=h)).raise_for_status().json()
        return t.get("name") or "Song", [one(t)]
    meta = (await http().get(f"{api}/{kind}s/{sid}", headers=h, params={"fields": "name"} if kind == "playlist" else None)).raise_for_status().json()
    out, url = [], f"{api}/{kind}s/{sid}/tracks?limit={50 if kind == 'album' else 100}"
    while url and len(out) < limit:
        j = (await http().get(url, headers=h)).raise_for_status().json()
        for it in j.get("items") or []:
            t = it.get("track") if kind == "playlist" else it
            if t and t.get("name") and t.get("type", "track") == "track":
                out.append(one(t))
        url = j.get("next")
    return meta.get("name") or "Spotify", out[:limit]


def _find(obj, key):
    """First value stored under `key` anywhere in a JSON tree."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        obj = list(obj.values())
    if isinstance(obj, list):
        for v in obj:
            if isinstance(v, (dict, list)) and (r := _find(v, key)) is not None:
                return r
    return None


def parse_spotify_embed(html: str) -> tuple[str, list[dict]]:
    import json as _json
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
    if not m:
        raise ValueError("Spotify page not understood")
    data = _json.loads(m.group(1))
    entity = _find(data, "entity") or {}
    title = entity.get("name") or entity.get("title") or "Spotify"
    tl = entity.get("trackList") or _find(data, "trackList")
    if tl:
        return title, [{"title": t.get("title") or "", "artist": t.get("subtitle") or "",
                        "duration": round((t.get("duration") or 0) / 1000)} for t in tl if t.get("title")]
    # a single song
    artists = ", ".join(a.get("name", "") for a in entity.get("artists") or [])
    return title, [{"title": title, "artist": artists, "duration": round((entity.get("duration") or 0) / 1000)}]


async def spotify(kind: str, sid: str, limit: int = 200) -> tuple[str, list[dict]]:
    """(name, [{title, artist, duration}]) for a Spotify playlist / album / song."""
    if config.SPOTIFY_CLIENT_ID and config.SPOTIFY_CLIENT_SECRET:
        try:
            return await _spotify_api(kind, sid, limit)
        except Exception as e:
            log.info("spotify api failed (%s), using the embed page", e)
    r = await http().get(f"https://open.spotify.com/embed/{kind}/{sid}",
                         headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"})
    if r.status_code != 200:
        raise ValueError("Spotify didn't answer — is the link right and public?")
    name, tracks = parse_spotify_embed(r.text)
    return name, tracks[:limit]


# ---- SoundCloud links: same idea as Spotify (song names from SoundCloud, the songs themselves from YouTube) ----
SC_RE = re.compile(r"https?://(?:on\.|m\.|www\.)?soundcloud\.com/[^\s]+", re.I)


def parse_soundcloud(text: str) -> str | None:
    m = SC_RE.search(text or "")
    return m.group(0).split("?")[0] if m else None


def _sc_song(e: dict) -> dict:
    title = (e.get("title") or "").strip()
    artist = (e.get("artist") or e.get("uploader") or "").strip()
    if " - " in title and not e.get("artist"):  # "Artist - Song" is the usual SoundCloud way of naming uploads
        artist, title = [x.strip() for x in title.split(" - ", 1)]
    return {"title": title, "artist": artist, "duration": round(e.get("duration") or 0)}


async def soundcloud(url: str, limit: int = 100) -> tuple[str, list[dict]]:
    """(name, [{title, artist, duration}]) for a SoundCloud song, playlist / album or profile."""
    if "on.soundcloud.com" in url:  # short share link: find where it points
        r = await http().get(url, headers={"User-Agent": "Mozilla/5.0"})
        url = str(r.url).split("?")[0]
        if "soundcloud.com" not in url:
            raise ValueError("SoundCloud link not understood")
    info = await _bg(_extract, url, extract_flat="in_playlist", noplaylist=False, playlistend=limit)
    if info.get("_type") != "playlist" and not info.get("entries"):
        return info.get("title") or "SoundCloud", [_sc_song(info)]
    entries = [e for e in info.get("entries") or [] if e][:limit]
    sem = asyncio.Semaphore(4)

    async def full(e):  # a playlist may list only links: look those songs up one by one
        if e.get("title"):
            return _sc_song(e)
        async with sem:
            try:
                return _sc_song(await _bg(_extract, e.get("url") or e.get("webpage_url")))
            except Exception:
                return None
    songs = [x for x in await asyncio.gather(*(full(e) for e in entries)) if x and x["title"]]
    return info.get("title") or "SoundCloud", songs


async def match(song: dict) -> dict | None:
    """The YouTube upload that best fits a song name (+ artist), preferring the same length."""
    q = f"{song['title']} {song['artist']}".strip()
    try:
        res = await search(q, limit=4)
    except Exception as e:
        log.info("match failed %r: %s", q, e)
        return None
    if not res:
        return None
    d = song.get("duration") or 0
    if d:
        close = [t for t in res if t.get("duration") and abs(t["duration"] - d) <= max(8, d * 0.06)]
        if close:
            return close[0]
    return res[0]


_LOOKUPS = threading.BoundedSemaphore(2)


def _extract(url: str, **extra) -> dict:
    if yt_dlp is None:
        raise RuntimeError("yt-dlp is not installed")
    with _LOOKUPS:  # (at most two at once: bursts of lookups were answered with 429 Too Many Requests)
        return _extract_now(url, **extra)


def _extract_now(url: str, **extra) -> dict:
    start = n = _cur_level()
    tried: set = set()
    while True:
        tried.add(n)
        try:
            with yt_dlp.YoutubeDL(_opts(level=n, **extra)) as y:
                info = y.extract_info(url, download=False)
            if n != start:
                _set_level(n)
            return info
        except Exception as e:
            if unplayable(e) or not _REFUSED_RE.search(str(e)):
                raise  # (the video itself, or the network: other settings won't help)
            nxt = _next_level(n, str(e), tried)
            log.info("YouTube refused (%s)%s: %s", LEVELS[n], f", trying {LEVELS[nxt]}" if nxt is not None else "", str(e)[:160])
            if nxt is None:
                if n != start:
                    _set_level(0)  # (nothing helped: back to the full setup, not stuck on a worse one)
                raise
            n = nxt


_searches: "OrderedDict[tuple, tuple[float, list[dict]]]" = OrderedDict()


async def search(query: str, limit: int = 15) -> list[dict]:
    """YouTube search. Results are kept 10 minutes: people type a word a letter at a time and search the same
    things again, and every search sent to YouTube adds to the chance it starts blocking the server."""
    key = (" ".join(query.lower().split()), limit)
    hit = _searches.get(key)
    if hit and time.time() - hit[0] < 600:
        _searches.move_to_end(key)
        return hit[1]
    info = await _bg(_extract, f"ytsearch{limit}:{query}", extract_flat="in_playlist")
    res = [t for e in info.get("entries") or [] if (t := _track(e))]
    _searches[key] = (time.time(), res)
    while len(_searches) > 500:
        _searches.popitem(last=False)
    return res


async def playlist(pid: str, limit: int = 200) -> tuple[str, list[dict]]:
    info = await _bg(_extract, f"https://www.youtube.com/playlist?list={pid}",
                                   extract_flat="in_playlist", noplaylist=False, playlistend=limit)
    return info.get("title") or "Playlist", [t for e in info.get("entries") or [] if (t := _track(e))]


async def related(vid: str, limit: int = 25) -> list[dict]:
    info = await _bg(_extract, f"https://www.youtube.com/watch?v={vid}&list=RD{vid}",
                                   extract_flat="in_playlist", noplaylist=False, playlistend=limit)
    return [t for e in info.get("entries") or [] if (t := _track(e)) and t["id"] != vid]


_DEAD = re.compile(r"private video|video unavailable|has been removed|no longer available|is not available|"
                   r"not available in your country|members[- ]only|join this channel|confirm your age|age[- ]restricted|"
                   r"copyright|terminated|does not exist|premieres in|live event will begin", re.I)


def unplayable(err) -> bool:
    """The song itself can't be played (private, removed, blocked, age-restricted) — as opposed to YouTube
    blocking the server for a while ("confirm you're not a bot", 403s, timeouts), where skipping would empty the
    whole queue in a few seconds."""
    return bool(_DEAD.search(str(err))) and "not a bot" not in str(err)


def is_cached(vid: str) -> bool:
    """The song's usual file is on our disk already (it can be played from the first second, by everyone)."""
    hit = _info_cache.get(vid)
    if not hit:
        return False
    for codec in ("aac", "opus"):
        f = pick_audio(hit[1], codec, "medium")
        if f and os.path.exists(_cache_path(vid, f["id"])):
            return True
    return False


def is_ready(vid: str) -> bool:
    """The stream address is already known, so the song can start right away."""
    hit = _info_cache.get(vid)
    return bool(hit) and time.time() - hit[0] < 3 * 3600


async def resolve(vid: str, force: bool = False) -> dict:
    hit = _info_cache.get(vid)
    if hit and not force and time.time() - hit[0] < 3 * 3600:
        return hit[1]
    if len(_resolve_locks) > 1000:  # forget idle locks so the dict doesn't grow forever
        for k in [k for k, lk in _resolve_locks.items() if not lk.locked()]:
            _resolve_locks.pop(k, None)
    lock = _resolve_locks.setdefault(vid, asyncio.Lock())
    asked = time.time()
    async with lock:
        hit = _info_cache.get(vid)
        if hit and not force and time.time() - hit[0] < 3 * 3600:
            return hit[1]
        # A forced refresh (a link was refused) that someone else already did while we waited is good enough:
        # 20 listeners refused at once used to run 20 YouTube lookups one after another.
        if hit and force and hit[0] >= asked:
            return hit[1]
        try:
            info = await _bg(_extract, f"https://www.youtube.com/watch?v={vid}")
        except Exception as e:
            STATS["yt_err"], STATS["yt_err_at"] = str(e)[:300], time.time()
            raise
        STATS["yt_ok_at"] = time.time()
        fmts = []
        for f in info.get("formats") or []:
            if not f.get("url") or f.get("protocol") not in ("https", "http"):
                continue
            fmts.append({"id": f.get("format_id"), "url": f["url"], "ext": f.get("ext"),
                         "acodec": f.get("acodec") or "none", "vcodec": f.get("vcodec") or "none",
                         "height": f.get("height") or 0, "abr": f.get("abr") or 0, "tbr": f.get("tbr") or 0,
                         "headers": f.get("http_headers") or {}})
        out = {"track": _track(info), "formats": fmts}
        _info_cache[vid] = (time.time(), out)
        if len(_info_cache) > 500:
            for k, _ in sorted(_info_cache.items(), key=lambda kv: kv[1][0])[:100]:
                _info_cache.pop(k, None)
        return out


def pick_audio(info: dict, codec: str = "aac", quality: str = "medium") -> dict | None:
    auds = [f for f in info["formats"] if f["vcodec"] == "none" and f["acodec"] != "none"]
    if codec == "aac":
        pref = [f for f in auds if f["ext"] == "m4a" or f["acodec"].startswith("mp4a")]
    else:
        pref = [f for f in auds if f["ext"] == "webm" or "opus" in f["acodec"]]
    auds = sorted(pref or auds, key=lambda f: f["abr"] or f["tbr"])
    if not auds:
        return None
    if quality == "low":
        return auds[0]
    if quality == "high":
        return auds[-1]
    # Standard: the full-quality sound YouTube has for most songs (Opus ~130-160 kbps, AAC 128 kbps). It used to stop
    # at 135 kbps, which on Android (Opus) meant the 70 kbps file: the music sounded dull and muddy.
    mid = [f for f in auds if (f["abr"] or f["tbr"]) <= 180]
    return mid[-1] if mid else auds[0]


def pick_video(info: dict, height: int = 480) -> dict | None:
    vids = [f for f in info["formats"] if f["vcodec"] != "none" and f["acodec"] == "none" and f["height"]]
    avc = [f for f in vids if f["vcodec"].startswith("avc1") and f["ext"] == "mp4"]
    vids = avc or vids
    if not vids:  # muxed fallback (itag 18)
        vids = [f for f in info["formats"] if f["vcodec"] != "none" and f["height"]]
    under = sorted([f for f in vids if f["height"] <= height], key=lambda f: (f["height"], f["tbr"]))
    if under:
        return under[-1]
    return min(vids, key=lambda f: f["height"]) if vids else None


def video_heights(info: dict) -> list[int]:
    hs = {f["height"] for f in info["formats"] if f["vcodec"] != "none" and f["height"]}
    return sorted(h for h in hs if h in (144, 240, 360, 480, 720, 1080))


# ---- audio cache ---------------------------------------------------------------------------
def _cache_path(vid: str, fid: str, video: bool = False) -> str:
    safe = re.sub(r"[^\w-]", "", str(fid))
    return os.path.join(CACHE_DIR, f"{vid}_{safe}.{'vbin' if video else 'bin'}")


def _fmt_path(vid: str, fmt: dict) -> str:
    return _cache_path(vid, fmt["id"], fmt["vcodec"] != "none")


# Limits, so nobody can fill the disk (a 10-hour upload, or video asked for at 1080p): files bigger than this aren't
# kept (they're streamed from YouTube as before), and nothing is cached while the disk is nearly full. When /data
# fills up, the database stops too (logs, chat, playlists).
MAX_AUDIO_FILE = 120 * 1024 * 1024
MAX_VIDEO_FILE = 300 * 1024 * 1024
MIN_FREE = 600 * 1024 * 1024


def _disk_free() -> int:
    try:
        import shutil
        return shutil.disk_usage(CACHE_DIR).free
    except OSError:
        return 1 << 40


def _caps() -> tuple[int, int, int]:
    """(song cache, video cache, keep free) in bytes, fitted to the disk: on a small volume the old fixed numbers
    (800 MB + 600 MB, 600 MB free) could never be met, so every download wiped the cache again."""
    try:
        import shutil
        total = shutil.disk_usage(CACHE_DIR).total
    except OSError:
        total = 1 << 40
    mb = 1024 * 1024
    return (min(config.AUDIO_CACHE_MB * mb, int(total * 0.45)), min(config.VIDEO_CACHE_MB * mb, int(total * 0.25)),
            min(MIN_FREE, int(total * 0.1)))


def cacheable(info: dict, fmt: dict) -> bool:
    video = fmt["vcodec"] != "none"
    dur = ((info.get("track") or {}).get("duration")) or 0
    if video and (fmt.get("height") or 0) > 720:
        return False
    if dur and dur > (20 * 60 if video else 60 * 60):
        return False
    keep = _caps()[2]
    if _disk_free() < keep:
        _trim_cache(squeeze=True)
        return _disk_free() >= keep
    return True


# Songs are downloaded into the cache from the start of the file, in one request (8 MB: a whole song), written to
# disk as it comes. YouTube lets this server have a song's file from its first byte, but refuses (403) requests that
# start further in: fetching it in parallel pieces (tried) got 403 for every piece after the first, and so did a
# phone asking the server for the middle of a song it didn't have yet (the song stopped at 0:22 or 1:05).
# ---- phones play a song while the server is still downloading it ----
# A song's file comes from YouTube once, from its first byte. Phones used to wait for the whole file (or be passed
# the start straight from YouTube, which it often refused). Now they read the file as it's being written: the first
# bytes reach every phone (iPhone and Android, the same file) the moment they arrive, and a phone asking for the
# middle gets it as soon as the download is there.
_live: dict[str, dict] = {}  # "vid_formatid" -> {tmp, path, size (bytes written), total, failed, cond}


async def _live_notify(lv: dict):
    async with lv["cond"]:
        lv["cond"].notify_all()


async def _live_for(vid: str, fmt: dict, info: dict, wait: float = 4.0) -> dict | None:
    """The download of this file in progress (started now if needed), once its size is known; None if it isn't
    there in time, or the file is on disk already."""
    k, path = f"{vid}_{fmt['id']}", _fmt_path(vid, fmt)
    if k not in _live and k not in _downloads and cacheable(info, fmt):
        _start_download(vid, fmt)
    t0 = time.time()
    while time.time() - t0 < wait:
        if os.path.exists(path):
            return None
        lv = _live.get(k)
        if lv and lv["failed"]:
            return None
        if lv and lv["total"]:
            return lv
        await asyncio.sleep(0.05)
    return None


def _live_response(request: Request, lv: dict, fmt: dict) -> Response:
    total = lv["total"]
    m = re.match(r"bytes=(\d*)-(\d*)", request.headers.get("range", "bytes=0-"))
    if m and not m.group(1) and m.group(2):  # the last N bytes
        start, end = max(0, total - int(m.group(2))), total - 1
    else:
        start = int(m.group(1) or 0) if m else 0
        end = int(m.group(2)) if m and m.group(2) else total - 1
    end = min(end, total - 1)
    if start > end:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{total}"})

    async def body():
        try:
            fh = open(lv["tmp"], "rb")  # (an open file keeps working when it's renamed to the cache's name)
        except FileNotFoundError:
            fh = open(lv["path"], "rb")
        pos, quiet = start, time.time()
        try:
            while pos <= end:
                have = lv["size"]
                if pos < have:
                    fh.seek(pos)
                    data = fh.read(min(have, end + 1, pos + 256 * 1024) - pos)
                    if not data:
                        break
                    pos += len(data)
                    quiet = time.time()
                    yield data
                    continue
                if lv["failed"] or time.time() - quiet > 20:
                    return  # (cut short: the phone asks again and gets the song another way)
                async with lv["cond"]:
                    try:
                        await asyncio.wait_for(lv["cond"].wait(), 1)
                    except asyncio.TimeoutError:
                        pass
        finally:
            fh.close()
    return StreamingResponse(body(), status_code=206, media_type=_mime(fmt), headers={
        "Content-Range": f"bytes {start}-{end}/{total}", "Content-Length": str(end - start + 1),
        "Accept-Ranges": "bytes", "Cache-Control": "no-store"})


async def _download(vid: str, fmt: dict, retry: bool = True):
    path = _fmt_path(vid, fmt)
    tmp = path + ".part"
    limit = MAX_VIDEO_FILE if fmt["vcodec"] != "none" else MAX_AUDIO_FILE
    client, headers = stream_http(), fmt["headers"]
    t0 = time.time()
    key = f"{vid}_{fmt['id']}"
    lv = _live[key] = {"tmp": tmp, "path": path, "size": 0, "total": 0, "failed": False, "cond": asyncio.Condition()}
    try:
        pos = 0
        with open(tmp, "wb") as fh:
            while True:
                req = client.build_request("GET", fmt["url"], headers={**headers, "Range": f"bytes={pos}-{pos + CHUNK - 1}"})
                r = await client.send(req, stream=True)
                try:
                    if r.status_code in (403, 410):
                        REFUSED.append(time.time())
                        raise _Expired()
                    if r.status_code not in (200, 206):
                        raise RuntimeError(f"status {r.status_code}")
                    tail = r.headers.get("content-range", "/0").split("/")[-1].strip()
                    total = int(tail) if tail.isdigit() else 0  # ("*": length unknown)
                    if r.status_code == 200:
                        total = int(r.headers.get("content-length") or 0)
                    if total > limit:
                        raise RuntimeError(f"too big to keep ({total // 2**20} MB)")
                    if total and not lv["total"]:
                        lv["total"] = total  # (phones can be sent the song from now on)
                    got = 0
                    async for chunk in r.aiter_bytes(64 * 1024):
                        fh.write(chunk)
                        fh.flush()  # (so a phone reading along sees it)
                        got += len(chunk)
                        lv["size"] = pos + got
                        await _live_notify(lv)
                        if pos + got > limit:
                            raise RuntimeError("too big to keep")
                finally:
                    await r.aclose()
                pos += got
                if r.status_code == 200 or not got or (total and pos >= total) or (not total and got < CHUNK):
                    break
        os.replace(tmp, path)
        lv["size"] = os.path.getsize(path)
        STATS["dl_ok_at"], STATS["dl_via"] = time.time(), f"{os.path.getsize(path) // 1024} KB in {time.time() - t0:.1f} s"
        await asyncio.to_thread(_trim_cache)  # (lists and sizes every file: a moment's stall for everyone on the loop)
        if fmt["vcodec"] == "none":
            spawn_analyze(vid, path)
    except _Expired:  # the link went stale (or came without a PO token): get a fresh one and try once more
        lv["failed"] = True
        await _live_notify(lv)
        if os.path.exists(tmp):
            os.remove(tmp)
        if not retry:
            STATS["dl_err"], STATS["dl_err_at"] = "YouTube refused the song file (403)", time.time()
            return
        try:
            info = await resolve(vid, force=True)
            same = [f for f in info["formats"] if f["id"] == fmt["id"]]
            if not same:  # (that format is gone: the closest one of the same kind is cached instead)
                kind_v = fmt["vcodec"] != "none"
                same = sorted([f for f in info["formats"] if (f["vcodec"] != "none") == kind_v and f["acodec"] == fmt["acodec"]],
                              key=lambda f: abs((f["abr"] or f["tbr"] or 0) - (fmt["abr"] or fmt["tbr"] or 0)))
            if same:
                return await _download(vid, same[0], retry=False)
        except Exception as e:
            log.info("cache download retry failed %s: %s", vid, e)
    except Exception as e:
        log.info("cache download failed %s: %s", vid, str(e) or type(e).__name__)
        STATS["dl_err"], STATS["dl_err_at"] = (str(e) or type(e).__name__)[:200], time.time()
        if os.path.exists(tmp):
            os.remove(tmp)
    finally:
        if not os.path.exists(path):
            lv["failed"] = True
        await _live_notify(lv)
        if _live.get(key) is lv:
            _live.pop(key, None)


class _Expired(Exception):
    pass


def _trim_cache(squeeze: bool = False, startup: bool = False):
    """Keep the cache in its limits. squeeze: the disk is nearly full, keep only half."""
    # downloads that died (a crash, a restart) leave .part files: they count for nothing and are removed
    for f in os.listdir(CACHE_DIR):
        if f.endswith((".part", ".dl")):
            fp = os.path.join(CACHE_DIR, f)
            try:
                if startup or time.time() - os.path.getmtime(fp) > 1800:  # (at start nothing is downloading)
                    os.remove(fp)
            except OSError:
                pass
    # songs and videos have their own room, so a few videos can't push every song out
    audio_cap, video_cap, _ = _caps()
    for ext, cap in ((".bin", audio_cap), (".vbin", video_cap)):
        files = [os.path.join(CACHE_DIR, f) for f in os.listdir(CACHE_DIR) if f.endswith(ext)]
        files.sort(key=os.path.getmtime)
        total = sum(os.path.getsize(f) for f in files)
        cap = cap // (2 if squeeze else 1)
        fresh = time.time() - 120  # (served or downloaded in the last 2 minutes: a phone may be reading it right now)
        while files and total > cap:
            f = files.pop(0)
            try:
                if os.path.getmtime(f) > fresh:
                    continue
            except OSError:
                continue
            try:
                total -= os.path.getsize(f)
                os.remove(f)
            except OSError:
                pass


async def prefetch(vid: str, extra: bool = False):
    """Resolve + cache the song's file in the background. extra: only nice to have (a tapped song, the queue further
    down): skipped while YouTube says "Too Many Requests"."""
    if extra and youtube_busy() and not is_ready(vid):
        return
    try:
        info = await resolve(vid)
    except Exception as e:
        log.info("prefetch resolve failed %s: %s", vid, e)
        return
    # the one file every phone plays (Standard), plus any other quality listeners picked lately (High / Data saver)
    wanted = {("aac", "medium")} | {k for k, t in _asked.items() if time.time() - t < 3600 and k[0] == "aac"}
    for codec, q in sorted(wanted):
        f = pick_audio(info, codec, q)
        if not f or not cacheable(info, f):
            continue
        key = f"{vid}_{f['id']}"
        if os.path.exists(_cache_path(vid, f["id"])):
            spawn_analyze(vid, _cache_path(vid, f["id"]))
            continue
        if key in _downloads:
            continue
        _start_download(vid, f)


_asked: dict[tuple[str, str], float] = {}  # (codec, quality) -> last asked for


async def wait_cached(vid: str, timeout: float) -> bool:
    """Wait (up to timeout) until the song's usual files are downloaded. True if they're on disk."""
    try:
        info = await resolve(vid)
    except Exception:
        return False
    fmts = [f for f in (pick_audio(info, "aac", "medium"),) if f and cacheable(info, f)]
    jobs = [_start_download(vid, f) for f in fmts if not os.path.exists(_cache_path(vid, f["id"]))]
    if jobs:
        try:
            await asyncio.wait_for(asyncio.gather(*(asyncio.shield(j) for j in jobs), return_exceptions=True), timeout)
        except asyncio.TimeoutError:
            pass
    return all(os.path.exists(_cache_path(vid, f["id"])) for f in fmts)


def _start_download(vid: str, f: dict) -> asyncio.Task:
    key = f"{vid}_{f['id']}"
    t = _downloads.get(key)
    if t is None:
        t = _downloads[key] = asyncio.get_running_loop().create_task(_download(vid, f))
        t.add_done_callback(lambda _t, k=key: _downloads.pop(k, None))
    return t


# (song, format asked for) -> [format whose file is served, last used]. Forgotten 30 minutes after the song's last
# piece (the next time it plays, "High" gets its own file if that's cached by then).
_served_as: dict[tuple[str, str], list] = {}


def _cached_alternative(info: dict, vid: str, fmt: dict) -> dict | None:
    """Another quality of the same kind of audio that's already on disk — never a bigger one (Data saver must
    not cost more data); a smaller one stands in for High until High is cached itself."""
    opus = "opus" in fmt["acodec"] or fmt["ext"] == "webm"
    want = fmt["abr"] or fmt["tbr"] or 0
    same = [f for f in info["formats"] if f["vcodec"] == "none" and f["acodec"] != "none"
            and ("opus" in f["acodec"] or f["ext"] == "webm") == opus and os.path.exists(_cache_path(vid, f["id"]))
            and (f["abr"] or f["tbr"] or 0) <= want * 1.1]
    return max(same, key=lambda f: f["abr"] or f["tbr"] or 0) if same else None


# ---- silence at the start / end of songs -----------------------------------------------------------------
# Many uploads open with a second or more of silence (or end with a long quiet tail). Once a song is in the cache,
# ffmpeg finds those parts; the room then starts the song where the sound starts and moves on where it ends.
_trims: dict[str, tuple[float, float | None]] = {}  # vid -> (start, end or None)
_analyzing: set[str] = set()


def trim(vid: str) -> tuple[float, float | None] | None:
    return _trims.get(vid)


def trim_pending(vid: str) -> bool:
    """The song is downloading or being checked right now (its silence info is coming soon)."""
    return vid in _analyzing or any(k.startswith(vid + "_") for k in _downloads)


def spawn_analyze(vid: str, path: str):
    if vid in _trims or vid in _analyzing:
        return
    _analyzing.add(vid)

    async def run():
        try:
            _trims[vid] = await _bg(_silence, path)
            if len(_trims) > 3000:
                for k in list(_trims)[:500]:
                    _trims.pop(k, None)
        except Exception as e:
            log.info("silence check failed %s: %s", vid, e)
        finally:
            _analyzing.discard(vid)
    asyncio.get_running_loop().create_task(run())


def _silence(path: str) -> tuple[float, float | None]:
    import subprocess
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", path, "-af", "silencedetect=noise=-50dB:d=0.4",
                       "-f", "null", "-"], capture_output=True, text=True, timeout=120)
    return parse_silence(p.stderr)


def parse_silence(log_text: str) -> tuple[float, float | None]:
    """(where the sound starts, where it ends or None) from ffmpeg silencedetect output."""
    dur = None
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", log_text)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    m = re.findall(r"time=(\d+):(\d+):([\d.]+)", log_text)  # what was really decoded (Duration can be missing)
    if m:
        h, mi, se = m[-1]
        dur = max(dur or 0, int(h) * 3600 + int(mi) * 60 + float(se))
    spans, open_at = [], None
    for kind, val in re.findall(r"silence_(start|end): (-?[\d.]+)", log_text):
        if kind == "start":
            open_at = float(val)
        elif open_at is not None:
            spans.append((open_at, float(val)))
            open_at = None
    if open_at is not None and dur:
        spans.append((open_at, dur))  # silent right to the end
    start, end = 0.0, None
    if spans and spans[0][0] <= 0.05:
        start = min(spans[0][1], 15.0)  # never skip more than 15 s (a quiet intro isn't silence)
    if dur and spans and spans[-1][1] >= dur - 0.3 and dur - spans[-1][0] < 40 and spans[-1][0] > start + 10:
        end = spans[-1][0] + 0.3  # keep a breath of the tail
    return round(max(0.0, start - 0.05), 2), round(end, 2) if end else None


def _mime(fmt: dict) -> str:
    if fmt["vcodec"] == "none":
        return "audio/mp4" if fmt["ext"] == "m4a" else "audio/webm"
    return "video/mp4" if fmt["ext"] == "mp4" else "video/webm"


async def stream(request: Request, vid: str, kind: str, codec: str, quality: str) -> Response:
    # Every phone gets the same AAC (m4a) file: iPhone can only play AAC, and Android plays it just as well. With an
    # Opus file for Android and an AAC one for iPhone, each song was downloaded two or three times, and the iPhone's
    # file could fail while Android's played (or be refused while Android's was already on disk). Older apps that
    # still ask for Opus get the AAC file too.
    codec = "aac"
    try:
        info = await resolve(vid)
    except Exception as e:
        log.warning("resolve failed %s: %s", vid, e)
        return Response("unavailable", status_code=502)
    if kind == "audio":
        fmt = pick_audio(info, codec, quality)
    else:
        fmt = pick_video(info, int(quality) if quality.isdigit() else 480)
    if not fmt:
        return Response("no format", status_code=404)
    path = _fmt_path(vid, fmt)
    key = (vid, fmt["id"])
    if kind == "audio":
        _asked[(codec if codec in ("aac", "opus") else "aac", quality if quality in ("low", "medium", "high") else "medium")] = time.time()
    if kind == "video" and not os.path.exists(path) and config.VIDEO_CACHE_MB > 0 and cacheable(info, fmt):
        # Videos are cached too (each viewer used to pull the whole video from YouTube). The download runs in the
        # background; until it's done this request goes to YouTube as before (same file, so pieces always match).
        _start_download(vid, fmt)
    if key in _served_as and time.time() - _served_as[key][1] > 1800:
        _served_as.pop(key, None)
    if kind == "audio" and key in _served_as:
        # Pieces of this song were served from that format before: keep to it. If its file has left the cache
        # meanwhile, the same format comes from YouTube (the same bytes) instead of another file.
        _served_as[key][1] = time.time()
        sub = [f for f in info["formats"] if f["id"] == _served_as[key][0]]
        if sub:
            fmt, path = sub[0], _cache_path(vid, sub[0]["id"])
    elif kind == "audio" and not os.path.exists(path):
        # Not on disk yet. Every listener used to pull the song from YouTube on their own until the whole file was
        # cached — many requests from one server address, the main reason for 403s and throttling. Use another
        # quality that's already cached, or wait a moment for the download that's running (one request for all).
        # The choice is remembered: a player asks for a file in pieces, and every piece must come from the same file.
        alt = _cached_alternative(info, vid, fmt)
        if alt:
            _served_as[key] = [alt["id"], time.time()]
            fmt, path = alt, _cache_path(vid, alt["id"])
        else:
            _served_as[key] = [fmt["id"], time.time()]
        while len(_served_as) > 3000:
            _served_as.pop(next(iter(_served_as)))
    if kind == "audio" and not os.path.exists(path):
        # Not on disk yet: read along with our download of it (started now if needed), from its first bytes.
        lv = await _live_for(vid, fmt, info)
        if lv:
            return _live_response(request, lv, fmt)
    if os.path.exists(path):
        try:
            os.utime(path)  # LRU: mark as recently used (atime is often not updated on volumes)
        except OSError:
            pass
        return FileResponse(path, media_type=_mime(fmt), headers={"Cache-Control": "private, max-age=3600"})
    try:
        resp = await _proxy(request, vid, fmt, retry=True)
    except Exception as e:
        log.warning("stream proxy failed %s: %s", vid, e)
        resp = Response("upstream error", status_code=502)
    if resp.status_code >= 400 and kind == "audio":
        # YouTube refused to pass the song on (403 / 429 / blocked) while our own download of it is under way (it
        # goes from the start of the file, which YouTube allows): wait for it and send our copy. Sending the error
        # made the phone report "Format error" and go silent for a few seconds until its retry — on everyone's phone
        # that opened the song before its file was on the server.
        job = _downloads.get(f"{vid}_{fmt['id']}")
        if job is None and cacheable(info, fmt):
            job = _start_download(vid, fmt)
        if job is not None:
            try:
                await asyncio.wait_for(asyncio.shield(job), 10)
            except Exception:
                pass
        if os.path.exists(path):
            log.info("stream %s: YouTube refused, sent our own copy instead", vid)
            return FileResponse(path, media_type=_mime(fmt), headers={"Cache-Control": "private, max-age=3600"})
    return resp


async def _proxy(request: Request, vid: str, fmt: dict, retry: bool) -> Response:
    rng = request.headers.get("range", "bytes=0-")
    m = re.match(r"bytes=(\d*)-(\d*)", rng)
    if m and not m.group(1) and m.group(2):
        want = f"bytes=-{min(int(m.group(2)), CHUNK)}"  # the last N bytes (it was read as the first N)
    else:
        start = int(m.group(1) or 0) if m else 0
        end = int(m.group(2)) if m and m.group(2) else start + CHUNK - 1
        want = f"bytes={start}-{min(end, start + CHUNK - 1)}"
    req = stream_http().build_request("GET", fmt["url"], headers={**fmt["headers"], "Range": want})
    r = await stream_http().send(req, stream=True)
    if r.status_code in (403, 410):
        REFUSED.append(time.time())
    if r.status_code in (403, 410) and retry:
        await r.aclose()
        info = await resolve(vid, force=True)
        same = [f for f in info["formats"] if f["id"] == fmt["id"]]
        if not same:  # that format is gone: the closest one of the same kind
            kind = "video" if fmt["vcodec"] != "none" else "audio"
            same = [f for f in info["formats"] if (f["vcodec"] != "none") == (kind == "video") and f["acodec"] == fmt["acodec"]]
        if same:
            return await _proxy(request, vid, same[0], retry=False)
        return Response("expired", status_code=503, headers={"Retry-After": "1"})
    if r.status_code not in (200, 206):
        await r.aclose()
        log.info("stream %s: YouTube answered %s", vid, r.status_code)
        STATS["yt_err"], STATS["yt_err_at"] = f"stream answered {r.status_code}", time.time()
        return Response("upstream error", status_code=503, headers={"Retry-After": "1"})
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "private, max-age=3600"}
    for h in ("content-length", "content-range"):
        if h in r.headers:
            headers[h] = r.headers[h]

    async def body():
        try:
            async for chunk in r.aiter_bytes(64 * 1024):
                yield chunk
        finally:
            await r.aclose()

    return StreamingResponse(body(), status_code=r.status_code, media_type=_mime(fmt), headers=headers)


async def probe(vid: str) -> bool:
    """Can the server get this song's sound right now? (On disk, or the first bytes from YouTube.)"""
    try:
        info = await resolve(vid)
    except Exception:
        return False
    fmts = [f for f in (pick_audio(info, "aac", "medium"), pick_audio(info, "opus", "medium")) if f]
    if any(os.path.exists(_cache_path(vid, f["id"])) for f in fmts):
        return True
    for f in fmts[:1]:
        for attempt in range(2):
            try:
                r = await stream_http().get(f["url"], headers={**f["headers"], "Range": "bytes=0-65535"})
            except Exception:
                return False
            if r.status_code in (200, 206) and r.content:
                return True
            if r.status_code in (403, 410) and attempt == 0:
                try:
                    info = await resolve(vid, force=True)
                    f = next((x for x in info["formats"] if x["id"] == f["id"]), f)
                    continue
                except Exception:
                    return False
            return False
    return False


# ---- the song in short pieces, for Web Audio --------------------------------------------------------------------
# Telegram on Android won't let an <audio> element make a sound before the first tap, but Web Audio may play right
# away. Phones that are held back fetch the song as short Ogg Opus pieces, decode them and play them on the room's
# clock. Pieces sit on a fixed 10 s grid (and run a little past it, so the player can blend one into the next), so
# everyone held back shares them.
PIECE = 10.0
PIECE_OVERLAP = 0.3
PIECE_KBPS = {"low": 64, "medium": 128, "high": 160}
_pieces: "OrderedDict[tuple, bytes]" = OrderedDict()
_piece_jobs: dict[tuple, asyncio.Task] = {}
_piece_sem = asyncio.Semaphore(3)


def _piece_source(info: dict, vid: str) -> tuple[str, dict]:
    """The cached file if there is one (no YouTube request), else the stream link."""
    fmts = [pick_audio(info, c, q) for c in ("aac", "opus") for q in ("medium", "high", "low")]  # (the cached AAC first)
    for f in fmts:
        if f and os.path.exists(_cache_path(vid, f["id"])):
            return _cache_path(vid, f["id"]), {}
    f = next((f for f in fmts if f), None)
    if not f:
        raise LookupError("no audio")
    return f["url"], f["headers"]


async def _encode_piece(src: str, headers: dict, at: float, kbps: int) -> bytes:
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
    if headers:
        args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())] + ffmpeg_proxy()
    args += ["-ss", f"{at:.3f}", "-i", src, "-t", f"{PIECE + PIECE_OVERLAP:.3f}", "-vn", "-ac", "2", "-ar", "48000",
             "-c:a", "libopus", "-b:a", f"{kbps}k", "-f", "ogg", "pipe:1"]
    async with _piece_sem:
        p = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(p.communicate(), 25)
        except asyncio.TimeoutError:
            p.kill()
            raise RuntimeError("ffmpeg timed out")
    if p.returncode != 0:
        raise RuntimeError(err.decode(errors="replace")[-300:])
    return out


async def piece(vid: str, k: int, quality: str) -> Response:
    if not 0 <= k < 2000:
        return Response("bad piece", status_code=400)
    key = (vid, k, quality if quality in PIECE_KBPS else "medium")
    data = _pieces.get(key)
    if data is None:
        job = _piece_jobs.get(key)
        if not job:
            async def make():
                info = await resolve(vid)
                src, headers = _piece_source(info, vid)
                try:
                    return await _encode_piece(src, headers, k * PIECE, PIECE_KBPS[key[2]])
                except RuntimeError:
                    if not src.startswith("http"):
                        raise
                    info = await resolve(vid, force=True)  # the link may have gone stale: once more with a fresh one
                    src, headers = _piece_source(info, vid)
                    return await _encode_piece(src, headers, k * PIECE, PIECE_KBPS[key[2]])
            job = _piece_jobs[key] = asyncio.get_running_loop().create_task(make())
            job.add_done_callback(lambda _t: _piece_jobs.pop(key, None))
        try:
            data = await asyncio.shield(job)
        except Exception as e:
            log.info("piece %s/%s failed: %s", vid, k, str(e)[:200])
            return Response("unavailable", status_code=503, headers={"Retry-After": "1"})
        _pieces[key] = data
        while len(_pieces) > 60:  # ~10 MB of pieces at most
            _pieces.popitem(last=False)
    else:
        _pieces.move_to_end(key)
    # an empty piece means the song is over
    return Response(data, media_type="audio/ogg", headers={"Cache-Control": "private, max-age=3600"})


_thumbs: "OrderedDict[str, bytes | None]" = OrderedDict()  # small in-memory LRU so ytimg isn't hit on every view


async def thumb(vid: str, small: bool = False) -> Response:
    """A song's cover. small: the 480 px picture, for rows and cards (the full one is 1280 px, ~10x the bytes)."""
    if not valid_id(vid):
        return Response(status_code=404)
    key = vid + ("/s" if small else "")
    if key in _thumbs:
        _thumbs.move_to_end(key)
        data = _thumbs[key]
    else:
        data, failed = None, False
        for q in (("hqdefault", "mqdefault") if small else ("maxresdefault", "hqdefault", "mqdefault")):
            try:
                r = await http().get(f"https://i.ytimg.com/vi/{vid}/{q}.jpg")
                if r.status_code == 200 and len(r.content) > 2000:
                    data = r.content
                    break
            except Exception:
                failed = True
        if data or not failed:  # don't remember network errors as "no thumbnail"
            _thumbs[key] = data
            # by size, not count: big covers are ~150 KB each, 300 of them took ~45 MB
            total = sum(len(v or b"") for v in _thumbs.values())
            while _thumbs and (total > 16 * 1024 * 1024 or len(_thumbs) > 600):
                _, old = _thumbs.popitem(last=False)
                total -= len(old or b"")
    if not data:
        return Response(status_code=404)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=604800"})


# ---- lyrics (LRCLIB, free) -----------------------------------------------------------------
_JUNK = re.compile(r"[\(\[][^\)\]]*(official|video|audio|lyric|lyrics|visualizer|hd|4k|remaster|full song|mv)[^\)\]]*[\)\]]", re.I)
_lyr_cache: "OrderedDict[str, dict]" = OrderedDict()


def _clean(title: str, artist: str) -> tuple[str, str]:
    t = _JUNK.sub("", title)
    t = re.sub(r"\s*\|.*$", "", t)
    t = re.sub(r"\s*(ft\.?|feat\.?)\s.*$", "", t, flags=re.I).strip(" -")
    if " - " in t:
        a, b = t.split(" - ", 1)
        return b.strip(), a.strip()
    return t.strip(), artist


async def lyrics(vid: str, title: str, artist: str, duration: float) -> dict:
    # Kept per song AND the name asked for: the name comes from the phone, so one person sending a wrong name
    # could otherwise have given everyone the wrong lyrics for that song.
    key = f"{vid}|{title.lower()}|{artist.lower()}"
    if key in _lyr_cache:
        _lyr_cache.move_to_end(key)
        return _lyr_cache[key]
    name, art = _clean(title, artist)
    res = {"synced": None, "plain": None}
    try:
        r = await http().get("https://lrclib.net/api/search", params={"track_name": name, "artist_name": art},
                             headers={"User-Agent": "VCMusicMiniApp/1.0"})
        items = r.json() if r.status_code == 200 else []
        if not items:
            r = await http().get("https://lrclib.net/api/search", params={"q": f"{art} {name}"},
                                 headers={"User-Agent": "VCMusicMiniApp/1.0"})
            items = r.json() if r.status_code == 200 else []
        if items:
            items.sort(key=lambda i: (not i.get("syncedLyrics"), abs((i.get("duration") or 0) - duration)))
            best = items[0]
            if not duration or abs((best.get("duration") or 0) - duration) < 15:
                res = {"synced": best.get("syncedLyrics"), "plain": best.get("plainLyrics")}
    except Exception as e:
        log.info("lyrics failed: %s", e)
        return res  # don't cache failures: try again next time
    _lyr_cache[key] = res
    while len(_lyr_cache) > 500:
        _lyr_cache.popitem(last=False)
    return res


# ---- browse: genres, trending, recommendations (cached so YouTube isn't hit every open) ----------
# "{year}" is filled in when a search runs (built once at start-up, a server running across New Year kept
# searching last year's hits)
GENRES = [
    {"id": "punjabi", "title": "Punjabi", "c": ["#ff7a18", "#af002d"], "q": ["latest punjabi songs {year}", "punjabi hit songs"]},
    {"id": "bollywood", "title": "Bollywood", "c": ["#f7971e", "#d4145a"], "q": ["latest bollywood songs {year}", "bollywood hits"]},
    {"id": "hiphop", "title": "Hip-Hop & Rap", "c": ["#232526", "#5b5b5b"], "q": ["desi hip hop songs", "hip hop hits"]},
    {"id": "romantic", "title": "Romantic", "c": ["#ee0979", "#ff6a88"], "q": ["romantic hindi songs", "romantic punjabi songs"]},
    {"id": "party", "title": "Party", "c": ["#8e2de2", "#4a00e0"], "q": ["party songs hindi punjabi", "dance party hits"]},
    {"id": "sad", "title": "Sad", "c": ["#2c3e50", "#4ca1af"], "q": ["sad hindi songs", "sad punjabi songs"]},
    {"id": "lofi", "title": "Lo-fi & Chill", "c": ["#614385", "#516395"], "q": ["hindi lofi songs", "lofi chill songs"]},
    {"id": "pop", "title": "Pop", "c": ["#fc466b", "#3f5efb"], "q": ["pop hits {year}", "english pop songs"]},
    {"id": "haryanvi", "title": "Haryanvi", "c": ["#11998e", "#38ef7d"], "q": ["latest haryanvi songs {year}", "haryanvi hit songs"]},
    {"id": "retro", "title": "90s & Retro", "c": ["#c79081", "#dfa579"], "q": ["90s hindi songs", "old hindi songs evergreen"]},
    {"id": "workout", "title": "Workout", "c": ["#f12711", "#f5af19"], "q": ["gym workout songs", "workout motivation songs"]},
    {"id": "edm", "title": "Dance & EDM", "c": ["#00c6ff", "#0072ff"], "q": ["edm hits", "bollywood remix songs"]},
    {"id": "indie", "title": "Indie", "c": ["#606c88", "#3f4c6b"], "q": ["hindi indie songs", "indie pop songs india"]},
    {"id": "devotional", "title": "Devotional", "c": ["#f6d365", "#fda085"], "q": ["shabad gurbani kirtan", "bhakti songs"]},
    {"id": "english", "title": "English Hits", "c": ["#1d2b64", "#f8cdda"], "q": ["top english songs {year}", "billboard hits"]},
    {"id": "sufi", "title": "Sufi & Ghazal", "c": ["#3a1c71", "#d76d77"], "q": ["sufi songs", "best ghazals"]},
]
SPECIAL = {
    "trending": ["trending songs india {year}", "top hits this week {year}"],
    "new": ["new songs this week {year}", "new punjabi songs {year}"],
}
_bcache: dict[str, tuple[float, list]] = {}
_blocks: dict[str, asyncio.Lock] = {}


async def _cached(key: str, ttl: float, fn):
    hit = _bcache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    lock = _blocks.setdefault(key, asyncio.Lock())
    async with lock:
        hit = _bcache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        try:
            val = await fn()
        except Exception as e:
            log.info("browse %s failed: %s", key, e)
            if hit:
                return hit[1]
            raise
        _bcache[key] = (time.time(), val)
        if len(_bcache) > 200:  # recommendation keys are per seed set; drop the oldest
            for k, _ in sorted(_bcache.items(), key=lambda kv: kv[1][0])[:50]:
                _bcache.pop(k, None)
                _blocks.pop(k, None)
        return val


def _interleave(lists: list[list[dict]], limit: int) -> list[dict]:
    out, seen = [], set()
    for i in range(max((len(x) for x in lists), default=0)):
        for lst in lists:
            if i < len(lst) and lst[i]["id"] not in seen and (not lst[i]["duration"] or 60 < lst[i]["duration"] < 900):
                seen.add(lst[i]["id"])
                out.append(lst[i])
    return out[:limit]


async def _multi(queries: list[str], limit: int) -> list[dict]:
    year = time.strftime("%Y")
    res = await asyncio.gather(*(search(q.format(year=year), 15) for q in queries), return_exceptions=True)
    return _interleave([r for r in res if isinstance(r, list)], limit)


def genre_list() -> list[dict]:
    return [{"id": g["id"], "title": g["title"], "c": g["c"]} for g in GENRES]


async def collection(cid: str) -> dict:
    g = next((x for x in GENRES if x["id"] == cid), None)
    if g:
        tracks = await _cached("g:" + cid, 6 * 3600, lambda: _multi(g["q"], 30))
        return {"title": g["title"], "c": g["c"], "tracks": tracks}
    if cid in SPECIAL:
        title = {"trending": "Trending Now", "new": "New Releases"}[cid]
        tracks = await _cached("s:" + cid, 3 * 3600, lambda: _multi(SPECIAL[cid], 30))
        return {"title": title, "c": ["#fa2d48", "#a8183a"] if cid == "trending" else ["#5e5ce6", "#bf5af2"], "tracks": tracks}
    raise KeyError(cid)


async def recommend(seed_ids: list[str], exclude: set[str]) -> list[dict]:
    seeds = seed_ids[:3]
    if not seeds:
        return []
    key = "r:" + ",".join(seeds)

    async def build():
        res = await asyncio.gather(*(related(s, 20) for s in seeds), return_exceptions=True)
        return _interleave([r for r in res if isinstance(r, list)], 40)

    tracks = await _cached(key, 1800, build)
    return [t for t in tracks if t["id"] not in exclude][:25]
