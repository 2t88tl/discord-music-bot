# -*- coding: utf-8 -*-
"""
Discord Music Bot - prefix "4!" - single-file edition (Wispbyte friendly).

Sections (mirrors the suggested project structure):
  config / logger / errors / utils / Track / sources (yt-dlp + Spotify) /
  MusicPlayer / MusicManager / embeds / Music cog / MusicBot / main
"""
from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional
from urllib.parse import parse_qs, urlparse

import aiohttp
import discord
import yt_dlp
from discord.ext import commands

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


# =============================================================================
# CONFIG
# =============================================================================
def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


class Config:
    TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
    PREFIX = "4!"
    DEFAULT_VOLUME = 50
    SPOTIFY_ID = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
    SPOTIFY_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
    COOKIES_FILE = os.getenv("YTDLP_COOKIES_FILE", "").strip()
    IDLE_TIMEOUT = _env_int("IDLE_TIMEOUT", 120)      # seconds idle before leaving
    ALONE_TIMEOUT = _env_int("ALONE_TIMEOUT", 60)     # seconds alone before leaving
    MAX_QUEUE = _env_int("MAX_QUEUE", 500)
    MAX_PLAYLIST = _env_int("MAX_PLAYLIST", 100)
    EXTRACT_TIMEOUT = 60
    QUEUE_PAGE_SIZE = 10
    COLOR = 0x5865F2
    COLOR_OK = 0x57F287
    COLOR_WARN = 0xFEE75C
    COLOR_ERR = 0xED4245


FFMPEG_PATH: Optional[str] = None
OPUS_OK = False
FFMPEG_BEFORE = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -nostdin"


# =============================================================================
# LOGGER (secrets are redacted)
# =============================================================================
class _Redact(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        for secret in (Config.TOKEN, Config.SPOTIFY_SECRET):
            if secret and secret in msg:
                msg = msg.replace(secret, "***")
        record.msg = msg
        record.args = ()
        return True


def setup_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    handler.addFilter(_Redact())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    logging.getLogger("discord.http").setLevel(logging.WARNING)


log = logging.getLogger("musicbot")


# =============================================================================
# ERRORS
# =============================================================================
class BotError(commands.CommandError):
    """User-facing error: the message is shown to the user as-is."""


class SourceError(BotError):
    """A music source failed (unavailable, rate limited, unsupported...)."""


# =============================================================================
# ENVIRONMENT CHECKS
# =============================================================================
def find_ffmpeg() -> Optional[str]:
    candidates = [shutil.which("ffmpeg")]
    try:
        import imageio_ffmpeg

        candidates.append(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        pass
    for path in candidates:
        if not path:
            continue
        try:
            res = subprocess.run([path, "-version"], capture_output=True, timeout=15)
            if res.returncode == 0:
                return path
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def ensure_opus() -> bool:
    if discord.opus.is_loaded():
        return True
    try:
        if discord.opus._load_default():  # type: ignore[attr-defined]
            return True
    except Exception:
        pass
    for name in ("opus", "libopus.so.0", "libopus.so", "libopus-0.x64.dll", "libopus.0.dylib"):
        try:
            discord.opus.load_opus(name)
            if discord.opus.is_loaded():
                return True
        except Exception:
            continue
    return False


# =============================================================================
# UTILS
# =============================================================================
def clean(text, limit: int = 100) -> str:
    """Sanitize metadata for display: no mentions, no markdown, no newlines."""
    text = str(text or "Unknown")
    text = re.sub(r"[\r\n\t]+", " ", text).strip() or "Unknown"
    text = discord.utils.escape_mentions(text)
    text = discord.utils.escape_markdown(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def link(title, url: Optional[str]) -> str:
    text = clean(title, 70).replace("[", "(").replace("]", ")")
    if url and url.startswith("http"):
        return f"[{text}]({url.replace(')', '%29')})"
    return text


def fmt_dur(seconds) -> str:
    if seconds is None:
        return "??:??"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def progress_bar(elapsed: float, total: int, width: int = 14) -> str:
    if not total:
        return ""
    ratio = min(max(elapsed / total, 0.0), 1.0)
    pos = min(int(ratio * width), width - 1)
    return "▬" * pos + "🔘" + "▬" * (width - pos - 1)


def norm_title(title: str) -> str:
    t = re.sub(r"[\(\[].*?[\)\]]", "", str(title).lower())
    return re.sub(r"[\W_]+", "", t)


YT_HOSTS = ("youtube.com", "youtu.be", "youtube-nocookie.com")
SC_HOSTS = ("soundcloud.com",)
SP_HOSTS = ("open.spotify.com",)


def host_matches(url: str, hosts) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in hosts)


def detect_source(url: Optional[str]) -> Optional[str]:
    if not url or not url.lower().startswith(("http://", "https://")):
        return None
    if host_matches(url, YT_HOSTS):
        return "youtube"
    if host_matches(url, SC_HOSTS):
        return "soundcloud"
    return None


# =============================================================================
# TRACK
# =============================================================================
@dataclass(eq=False)
class Track:
    title: str
    source: str
    requester: Optional[discord.abc.User] = None
    url: Optional[str] = None
    uploader: str = "Unknown"
    duration: Optional[int] = None
    thumbnail: Optional[str] = None
    uid: str = ""
    search_query: Optional[str] = None
    stream_url: Optional[str] = None
    resolved_at: float = 0.0
    abr: Optional[float] = None
    codec: str = ""
    is_live: bool = False
    origin: str = ""
    retries: int = 0

    @property
    def label(self) -> str:
        return self.origin or self.source.title()

    def apply(self, fresh: "Track") -> None:
        """Copy freshly resolved playback data into this (possibly lazy) track."""
        if self.source == "spotify":
            self.origin = f"Spotify (via {fresh.source.title()})"
        self.source = fresh.source
        self.stream_url = fresh.stream_url
        self.resolved_at = fresh.resolved_at
        self.url = fresh.url or self.url
        self.uid = fresh.uid or self.uid
        if not self.uploader or self.uploader == "Unknown":
            self.uploader = fresh.uploader
        self.duration = self.duration or fresh.duration
        self.thumbnail = self.thumbnail or fresh.thumbnail
        self.abr = fresh.abr
        self.codec = fresh.codec
        self.is_live = fresh.is_live


def make_track(info: dict, requester, *, flat: bool = False) -> Track:
    key = str(info.get("extractor_key") or info.get("ie_key") or "").lower()
    vid = info.get("id")
    url = info.get("webpage_url") or info.get("url")
    source = "youtube" if "youtube" in key else "soundcloud" if "soundcloud" in key else None
    if source == "youtube" and vid and not (isinstance(url, str) and url.startswith("http")):
        url = f"https://www.youtube.com/watch?v={vid}"
    if not (isinstance(url, str) and url.startswith("http")):
        raise SourceError("The source returned an invalid track.")
    source = detect_source(url) or source
    if source is None:
        raise SourceError("Unsupported source.")

    thumb = info.get("thumbnail")
    if not thumb:
        thumbs = info.get("thumbnails") or []
        if thumbs and isinstance(thumbs[-1], dict):
            thumb = thumbs[-1].get("url")
    if not thumb and source == "youtube" and vid:
        thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"

    dur = info.get("duration")
    duration = int(dur) if isinstance(dur, (int, float)) and dur > 0 else None
    live = bool(info.get("is_live")) or info.get("live_status") == "is_live"

    stream = None
    if not flat:
        cand = info.get("url")
        if isinstance(cand, str) and cand.startswith("http") and cand != info.get("webpage_url"):
            stream = cand

    abr = info.get("abr")
    abr = float(abr) if isinstance(abr, (int, float)) and abr > 0 else None
    codec = str(info.get("acodec") or "")
    codec = "" if codec == "none" else codec

    return Track(
        title=str(info.get("title") or "Unknown title"),
        source=source,
        requester=requester,
        url=url,
        uploader=str(info.get("uploader") or info.get("channel") or info.get("artist") or "Unknown"),
        duration=duration,
        thumbnail=thumb if isinstance(thumb, str) and thumb.startswith("http") else None,
        uid=f"{source}:{vid}" if vid else f"{source}:{url}",
        stream_url=stream,
        resolved_at=time.monotonic() if stream else 0.0,
        abr=abr,
        codec=codec,
        is_live=live,
    )


# =============================================================================
# SOURCES: yt-dlp engine + resolvers
# =============================================================================
class Extractor:
    """Runs yt-dlp in worker threads (never blocks the event loop)."""

    def __init__(self) -> None:
        self._sem = asyncio.Semaphore(3)

    @staticmethod
    def _opts(flat: bool, limit: Optional[int], noplaylist: bool) -> dict:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "ignoreconfig": True,
            "format": "bestaudio/best",
            "format_sort": ["abr", "asr"],  # highest real bitrate, prefer 48 kHz
            "noplaylist": noplaylist,
            "socket_timeout": 15,
            "retries": 3,
            "extractor_retries": 2,
            "cachedir": False,
        }
        if flat:
            opts["extract_flat"] = "in_playlist"
        if limit:
            opts["playlistend"] = limit
        if Config.COOKIES_FILE and os.path.isfile(Config.COOKIES_FILE):
            opts["cookiefile"] = Config.COOKIES_FILE
        return opts

    @staticmethod
    def _run(target: str, opts: dict):
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(target, download=False)

    @staticmethod
    def _explain(msg: str) -> str:
        m = re.sub(r"\x1b\[[0-9;]*m", "", msg).lower()
        if "age" in m and ("restrict" in m or "confirm your age" in m):
            return "That video is age-restricted and can't be played."
        if "not a bot" in m or "cookies" in m:
            return ("YouTube asked this server to sign in (bot check). "
                    "The owner can fix this with a cookies file (see README).")
        if "private video" in m:
            return "That video is private."
        if "429" in m or "too many requests" in m or "rate" in m and "limit" in m:
            return "The music source is rate-limiting me. Please try again in a minute."
        if "geo" in m or "not available in your country" in m or "blocked it in your country" in m:
            return "That track isn't available in this server's region."
        if any(k in m for k in ("unavailable", "removed", "terminated", "deleted", "does not exist", "not available")):
            return "That track is unavailable."
        if "unsupported url" in m:
            return "Unsupported URL."
        return "I couldn't load that track (source error)."

    async def extract(self, target: str, *, flat: bool = False, limit: Optional[int] = None,
                      noplaylist: bool = True) -> dict:
        opts = self._opts(flat, limit, noplaylist)
        async with self._sem:
            try:
                info = await asyncio.wait_for(asyncio.to_thread(self._run, target, opts),
                                              timeout=Config.EXTRACT_TIMEOUT)
            except asyncio.TimeoutError:
                raise SourceError("The music source took too long to respond. Try again.")
            except yt_dlp.utils.DownloadError as e:
                log.warning("yt-dlp error: %s", str(e)[:300])
                raise SourceError(self._explain(str(e))) from e
            except Exception as e:
                log.exception("Unexpected extractor failure")
                raise SourceError("Failed to extract audio from that source.") from e
        if not info:
            raise SourceError("No results found.")
        return info


class SpotifyResolver:
    """Spotify metadata only. Audio is matched on YouTube/SoundCloud (no DRM bypass)."""

    URL_RE = re.compile(r"open\.spotify\.com/(?:intl-[a-z]{2,5}/)?(track|album|playlist)/([A-Za-z0-9]{10,30})")
    API = "https://api.spotify.com/v1"

    def __init__(self) -> None:
        self._session: Optional[aiohttp.ClientSession] = None
        self._token: Optional[str] = None
        self._expires = 0.0
        self._lock = asyncio.Lock()

    @property
    def configured(self) -> bool:
        return bool(Config.SPOTIFY_ID and Config.SPOTIFY_SECRET)

    def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _get_token(self) -> str:
        async with self._lock:
            if self._token and time.monotonic() < self._expires - 30:
                return self._token
            auth = aiohttp.BasicAuth(Config.SPOTIFY_ID, Config.SPOTIFY_SECRET)
            try:
                async with self.session().post("https://accounts.spotify.com/api/token",
                                               data={"grant_type": "client_credentials"}, auth=auth) as r:
                    if r.status != 200:
                        log.warning("Spotify token request failed: HTTP %s", r.status)
                        raise SourceError("Spotify rejected the configured credentials.")
                    data = await r.json()
            except (aiohttp.ClientError, asyncio.TimeoutError):
                raise SourceError("Couldn't reach Spotify.")
            self._token = data["access_token"]
            self._expires = time.monotonic() + int(data.get("expires_in", 3600))
            return self._token

    async def _api(self, path_or_url: str, params: Optional[dict] = None) -> dict:
        token = await self._get_token()
        if path_or_url.startswith("http"):
            if not host_matches(path_or_url, ("api.spotify.com",)):
                raise SourceError("Unexpected Spotify response.")
            url = path_or_url
        else:
            url = self.API + path_or_url
        try:
            async with self.session().get(url, params=params,
                                          headers={"Authorization": f"Bearer {token}"}) as r:
                if r.status == 429:
                    raise SourceError(f"Spotify rate limit hit. Retry in {r.headers.get('Retry-After', 'a few')}s.")
                if r.status == 404:
                    raise SourceError("That Spotify item wasn't found (or it's private).")
                if r.status in (401, 403):
                    raise SourceError("Spotify denied access to that item (private or restricted).")
                if r.status != 200:
                    raise SourceError(f"Spotify request failed (HTTP {r.status}).")
                return await r.json()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise SourceError("Couldn't reach Spotify.")

    @staticmethod
    def _from_item(item: dict, requester, thumb: Optional[str] = None) -> Optional[Track]:
        if not item or item.get("is_local") or item.get("type", "track") != "track":
            return None
        name = str(item.get("name") or "").strip()
        if not name:
            return None
        artists = ", ".join(a.get("name", "") for a in item.get("artists", []) if a.get("name"))
        if not thumb:
            images = (item.get("album") or {}).get("images") or []
            thumb = images[0].get("url") if images else None
        ms = item.get("duration_ms")
        return Track(
            title=f"{artists} - {name}" if artists else name,
            source="spotify",
            requester=requester,
            uploader=artists or "Unknown",
            duration=int(ms // 1000) if isinstance(ms, int) and ms > 0 else None,
            thumbnail=thumb,
            uid=f"spotify:{item.get('id') or name}",
            search_query=f"{artists} {name}".strip(),
            origin="Spotify",
        )

    async def _oembed(self, sid: str, requester) -> Track:
        url = f"https://open.spotify.com/oembed?url=https://open.spotify.com/track/{sid}"
        try:
            async with self.session().get(url) as r:
                if r.status != 200:
                    raise SourceError("Couldn't read that Spotify link. Configure Spotify credentials for full support.")
                data = await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise SourceError("Couldn't reach Spotify.")
        title = str(data.get("title") or "").strip()
        if not title:
            raise SourceError("Couldn't read the Spotify track title.")
        return Track(title=title, source="spotify", requester=requester, uid=f"spotify:{sid}",
                     search_query=title, thumbnail=data.get("thumbnail_url"), origin="Spotify")

    async def resolve(self, url: str, requester) -> list[Track]:
        m = self.URL_RE.search(url)
        if not m:
            raise SourceError("Unsupported Spotify link. Use a track, album or playlist link.")
        kind, sid = m.groups()
        if not self.configured:
            if kind != "track":
                raise SourceError("Spotify albums/playlists need API credentials "
                                  "(SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET). See README.")
            return [await self._oembed(sid, requester)]

        tracks: list[Track] = []
        if kind == "track":
            t = self._from_item(await self._api(f"/tracks/{sid}"), requester)
            if t:
                tracks.append(t)
        elif kind == "album":
            data = await self._api(f"/albums/{sid}")
            images = data.get("images") or []
            thumb = images[0].get("url") if images else None
            page = data.get("tracks") or {}
            while page and len(tracks) < Config.MAX_PLAYLIST:
                for it in page.get("items", []):
                    t = self._from_item(it, requester, thumb)
                    if t:
                        tracks.append(t)
                nxt = page.get("next")
                page = await self._api(nxt) if nxt else None
        else:
            page = await self._api(f"/playlists/{sid}/tracks", params={"limit": 100})
            while page and len(tracks) < Config.MAX_PLAYLIST:
                for it in page.get("items", []):
                    t = self._from_item((it or {}).get("track") or {}, requester)
                    if t:
                        tracks.append(t)
                nxt = page.get("next")
                page = await self._api(nxt) if nxt else None
        if not tracks:
            raise SourceError("I couldn't find any playable tracks in that Spotify link.")
        return tracks[: Config.MAX_PLAYLIST]


class MusicSources:
    """YouTube + SoundCloud (via yt-dlp) + Spotify metadata."""

    def __init__(self) -> None:
        self.extractor = Extractor()
        self.spotify = SpotifyResolver()

    async def close(self) -> None:
        await self.spotify.close()

    @staticmethod
    def _entries(info: dict) -> list[dict]:
        return [e for e in (info.get("entries") or []) if e]

    @staticmethod
    def _is_playlist(url: str, src: str) -> bool:
        p = urlparse(url)
        if src == "youtube":
            return p.path.rstrip("/") == "/playlist"
        return "/sets/" in p.path

    # ---- public API ---------------------------------------------------------
    async def resolve(self, query: str, requester) -> list[Track]:
        query = query.strip().strip("<>")
        if re.match(r"(?i)^https?://", query):
            query = query.split()[0]
            if not urlparse(query).hostname:
                raise SourceError("That doesn't look like a valid URL.")
            if host_matches(query, SP_HOSTS):
                return await self.spotify.resolve(query, requester)
            src = detect_source(query)
            if not src:
                raise SourceError("Unsupported URL. I support YouTube, SoundCloud and Spotify links.")
            return await self._resolve_url(query, src, requester)
        return [await self._resolve_text(query, requester)]

    async def _resolve_url(self, url: str, src: str, requester) -> list[Track]:
        if self._is_playlist(url, src):
            info = await self.extractor.extract(url, flat=True, limit=Config.MAX_PLAYLIST, noplaylist=False)
            tracks = []
            for e in self._entries(info)[: Config.MAX_PLAYLIST]:
                if str(e.get("title") or "") in ("[Private video]", "[Deleted video]"):
                    continue
                try:
                    tracks.append(make_track(e, requester, flat=True))
                except SourceError:
                    continue
            if not tracks:
                raise SourceError("That playlist is empty or unavailable.")
            return tracks
        info = await self.extractor.extract(url)
        if info.get("entries"):
            entries = self._entries(info)
            if not entries:
                raise SourceError("No playable track found at that link.")
            info = entries[0]
        return [make_track(info, requester)]

    async def _resolve_text(self, query: str, requester) -> Track:
        q = re.sub(r"[\r\n]+", " ", query).strip()
        order = [("ytsearch1", "youtube"), ("scsearch1", "soundcloud")]
        if q.lower().startswith(("sc:", "soundcloud:")):
            q = q.split(":", 1)[1].strip()
            order = [("scsearch1", "soundcloud")]
        if not q:
            raise SourceError("Please give me something to search for.")
        last: Optional[SourceError] = None
        for prefix, _ in order:
            try:
                info = await self.extractor.extract(f"{prefix}:{q}")
            except SourceError as e:
                last = e
                continue
            entries = self._entries(info)
            if entries:
                try:
                    return make_track(entries[0], requester)
                except SourceError as e:
                    last = e
                    continue
            last = SourceError("No results found for that search.")
        raise last or SourceError("No results found for that search.")

    async def search(self, query: str, requester, n: int = 5) -> list[Track]:
        q = re.sub(r"[\r\n]+", " ", query).strip()
        last: Optional[SourceError] = None
        for prefix in (f"ytsearch{n}", f"scsearch{n}"):
            try:
                info = await self.extractor.extract(f"{prefix}:{q}", flat=True, limit=n)
            except SourceError as e:
                last = e
                continue
            tracks = []
            for e in self._entries(info):
                try:
                    tracks.append(make_track(e, requester, flat=True))
                except SourceError:
                    continue
            if tracks:
                return tracks[:n]
        raise last or SourceError("No results found for that search.")

    async def prepare(self, track: Track) -> None:
        """Make sure the track has a fresh, playable stream URL."""
        if track.stream_url and time.monotonic() - track.resolved_at < 7200:
            return
        if track.url:
            if not detect_source(track.url):
                raise SourceError("Blocked an unsupported URL.")
            info = await self.extractor.extract(track.url)
            if info.get("entries"):
                entries = self._entries(info)
                if not entries:
                    raise SourceError("That track is unavailable.")
                info = entries[0]
        else:
            info = await self._match_search(track)
        fresh = make_track(info, track.requester)
        if not fresh.stream_url:
            raise SourceError("No playable audio stream was found for that track.")
        track.apply(fresh)

    async def _match_search(self, track: Track) -> dict:
        q = track.search_query or track.title
        for prefix in ("ytsearch5", "scsearch5"):
            try:
                info = await self.extractor.extract(f"{prefix}:{q}", flat=True, limit=5)
            except SourceError:
                continue
            cands = []
            for e in self._entries(info):
                try:
                    cands.append(make_track(e, None, flat=True))
                except SourceError:
                    continue
            if not cands:
                continue
            best = cands[0]
            if track.duration:
                close = [c for c in cands if c.duration and abs(c.duration - track.duration) <= 10]
                if close:
                    best = close[0]
            return await self.extractor.extract(best.url)
        raise SourceError(f"Couldn't find a playable match for “{clean(q, 60)}”.")

    async def related(self, seed: Track, n: int = 15) -> list[Track]:
        results: list[Track] = []
        if seed.source == "youtube" and seed.uid.startswith("youtube:"):
            vid = seed.uid.split(":", 1)[1]
            if re.fullmatch(r"[A-Za-z0-9_-]{6,20}", vid):
                try:
                    info = await self.extractor.extract(
                        f"https://www.youtube.com/watch?v={vid}&list=RD{vid}",
                        flat=True, limit=n + 1, noplaylist=False)
                    for e in self._entries(info):
                        try:
                            results.append(make_track(e, None, flat=True))
                        except SourceError:
                            continue
                except SourceError:
                    pass
        if not results:
            prefix = "scsearch" if seed.source == "soundcloud" else "ytsearch"
            try:
                info = await self.extractor.extract(f"{prefix}{n}:{seed.title}", flat=True, limit=n)
                for e in self._entries(info):
                    try:
                        results.append(make_track(e, None, flat=True))
                    except SourceError:
                        continue
            except SourceError:
                pass
        return results


# =============================================================================
# EMBEDS
# =============================================================================
def who(t: Track) -> str:
    return clean(t.requester.display_name, 25) if t.requester else "Autoplay 🔁"


class Embeds:
    @staticmethod
    def info(text: str) -> discord.Embed:
        return discord.Embed(description=text, color=Config.COLOR)

    @staticmethod
    def ok(text: str) -> discord.Embed:
        return discord.Embed(description=text, color=Config.COLOR_OK)

    @staticmethod
    def warn(text: str) -> discord.Embed:
        return discord.Embed(description=text, color=Config.COLOR_WARN)

    @staticmethod
    def error(text: str) -> discord.Embed:
        return discord.Embed(description=f"❌ {text}", color=Config.COLOR_ERR)

    @staticmethod
    def now_playing(player: "MusicPlayer") -> discord.Embed:
        t = player.current
        if t is None:
            return Embeds.info("Nothing is playing right now.")
        e = discord.Embed(title="🎶 Now Playing", description=f"**{link(t.title, t.url)}**", color=Config.COLOR)
        if t.thumbnail:
            e.set_thumbnail(url=t.thumbnail)
        e.add_field(name="Artist", value=clean(t.uploader, 60), inline=True)
        e.add_field(name="Duration", value="🔴 LIVE" if t.is_live else fmt_dur(t.duration), inline=True)
        e.add_field(name="Requested by", value=who(t), inline=True)
        e.add_field(name="Source", value=clean(t.label, 40), inline=True)
        e.add_field(name="Volume", value=f"{player.volume}%", inline=True)
        e.add_field(name="Autoplay", value="ON 🔁" if player.autoplay else "OFF", inline=True)
        if t.abr:
            q = f"~{int(t.abr)} kbps" + (f" ({clean(t.codec, 20)})" if t.codec else "")
            e.add_field(name="Source quality", value=q, inline=True)
        if t.duration and not t.is_live:
            e.add_field(name="Progress",
                        value=f"`{fmt_dur(player.elapsed)}` {progress_bar(player.elapsed, t.duration)} `{fmt_dur(t.duration)}`",
                        inline=False)
        return e

    @staticmethod
    def added(t: Track, position: int) -> discord.Embed:
        e = discord.Embed(title="➕ Added to queue", description=f"**{link(t.title, t.url)}**", color=Config.COLOR_OK)
        if t.thumbnail:
            e.set_thumbnail(url=t.thumbnail)
        e.add_field(name="Duration", value=fmt_dur(t.duration), inline=True)
        e.add_field(name="Position", value=f"#{position}", inline=True)
        e.add_field(name="Requested by", value=who(t), inline=True)
        return e

    @staticmethod
    def added_many(tracks: list[Track]) -> discord.Embed:
        known = sum(t.duration or 0 for t in tracks)
        e = discord.Embed(title="📃 Playlist added", color=Config.COLOR_OK,
                          description=f"Added **{len(tracks)}** tracks to the queue.")
        e.add_field(name="Total duration", value=fmt_dur(known) if known else "Unknown", inline=True)
        e.add_field(name="First track", value=link(tracks[0].title, tracks[0].url), inline=False)
        return e

    @staticmethod
    def page_count(player: "MusicPlayer") -> int:
        return max(1, math.ceil(len(player.queue) / Config.QUEUE_PAGE_SIZE))

    @staticmethod
    def queue(player: "MusicPlayer", page: int = 0) -> discord.Embed:
        per = Config.QUEUE_PAGE_SIZE
        items = list(player.queue)
        pages = max(1, math.ceil(len(items) / per))
        page = min(max(page, 0), pages - 1)
        lines = []
        cur = player.current
        if cur:
            lines.append(f"**Now playing**\n▶️ {link(cur.title, cur.url)} `{fmt_dur(cur.duration)}` • {who(cur)}")
        else:
            lines.append("Nothing is playing right now.")
        chunk = items[page * per:(page + 1) * per]
        if chunk:
            lines.append("\n**Up next**")
            for i, t in enumerate(chunk, start=page * per + 1):
                lines.append(f"`{i}.` {link(t.title, t.url)} `{fmt_dur(t.duration)}` • {who(t)}")
        else:
            lines.append("\n*The queue is empty.*")
        known = sum(t.duration or 0 for t in items)
        unknown = any(t.duration is None for t in items)
        total = (fmt_dur(known) + ("+" if unknown else "")) if items else "0:00"
        e = discord.Embed(title="📜 Queue", description="\n".join(lines), color=Config.COLOR)
        e.set_footer(text=f"Page {page + 1}/{pages} • {len(items)} queued • Total {total} • "
                          f"Volume {player.volume}% • Autoplay {'ON' if player.autoplay else 'OFF'}")
        return e

    @staticmethod
    def help() -> discord.Embed:
        p = Config.PREFIX
        e = discord.Embed(title="🎧 Music Bot", color=Config.COLOR,
                          description="Each server has its own queue, volume and autoplay.")
        e.add_field(name="Commands", inline=False, value="\n".join([
            f"`{p}play <name or URL>` – play/queue (YouTube, SoundCloud, Spotify)",
            f"`{p}search <name>` – pick from search results",
            f"`{p}skip` – skip the current track",
            f"`{p}stop` – stop, clear queue, disable autoplay, leave",
            f"`{p}volume <0-100>` – set volume (default 50)",
            f"`{p}queue [page]` – show the queue",
            f"`{p}autoplay` – toggle autoplay",
            f"`{p}nowplaying` – current track + progress",
            f"`{p}pause` / `{p}resume`",
        ]))
        return e


class QueueView(discord.ui.View):
    def __init__(self, player: "MusicPlayer", page: int) -> None:
        super().__init__(timeout=90)
        self.player = player
        self.page = page
        self.message: Optional[discord.Message] = None

    async def _move(self, interaction: discord.Interaction, delta: int) -> None:
        pages = Embeds.page_count(self.player)
        self.page = min(max(self.page + delta, 0), pages - 1)
        await interaction.response.edit_message(embed=Embeds.queue(self.player, self.page), view=self)

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._move(interaction, -1)

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._move(interaction, 1)

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


# =============================================================================
# PLAYER (one per guild)
# =============================================================================
class MusicPlayer:
    def __init__(self, manager: "MusicManager", guild: discord.Guild, text_channel) -> None:
        self.manager = manager
        self.bot = manager.bot
        self.guild = guild
        self.text_channel = text_channel
        self.queue: deque[Track] = deque()
        self.current: Optional[Track] = None
        self.previous: Optional[Track] = None
        self.history_ids: deque[str] = deque(maxlen=30)
        self.history_titles: deque[str] = deque(maxlen=30)
        self.closed = False
        self._added = asyncio.Event()
        self._finished = asyncio.Event()
        self._gen = 0
        self._task: Optional[asyncio.Task] = None
        self._alone_task: Optional[asyncio.Task] = None
        self._skipped = False
        self._loading = False
        self._autoplay_failed = False
        self._last_error: Optional[BaseException] = None
        self._started_at = 0.0
        self._paused_at: Optional[float] = None
        self._paused_total = 0.0

    # ---- state --------------------------------------------------------------
    @property
    def volume(self) -> int:
        return self.manager.volumes.get(self.guild.id, Config.DEFAULT_VOLUME)

    @property
    def autoplay(self) -> bool:
        return self.manager.autoplay.get(self.guild.id, False)

    @property
    def vc(self) -> Optional[discord.VoiceClient]:
        return self.guild.voice_client  # type: ignore[return-value]

    @property
    def is_busy(self) -> bool:
        return bool(self.queue or self.current or self._loading)

    @property
    def elapsed(self) -> float:
        if not self._started_at:
            return 0.0
        end = self._paused_at if self._paused_at is not None else time.monotonic()
        return max(0.0, end - self._started_at - self._paused_total)

    # ---- controls -----------------------------------------------------------
    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"player-{self.guild.id}")

    def add(self, tracks: list[Track]) -> None:
        self.queue.extend(tracks)
        self.wake()

    def wake(self) -> None:
        self._autoplay_failed = False
        self._added.set()

    def skip(self) -> bool:
        vc = self.vc
        if vc and (vc.is_playing() or vc.is_paused()):
            self._skipped = True
            vc.stop()
            return True
        if self._loading:
            self._skipped = True
            return True
        return False

    def pause(self) -> bool:
        vc = self.vc
        if vc and vc.is_playing():
            vc.pause()
            self._paused_at = time.monotonic()
            return True
        return False

    def resume(self) -> bool:
        vc = self.vc
        if vc and vc.is_paused():
            vc.resume()
            if self._paused_at is not None:
                self._paused_total += time.monotonic() - self._paused_at
                self._paused_at = None
            return True
        return False

    def set_volume(self, value: int) -> None:
        self.manager.volumes[self.guild.id] = value
        vc = self.vc
        if vc and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = value / 100

    async def destroy(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.queue.clear()
        self.manager.autoplay.pop(self.guild.id, None)
        if self.manager.players.get(self.guild.id) is self:
            self.manager.players.pop(self.guild.id, None)
        self._gen += 1  # invalidates pending "after" callbacks
        vc = self.vc
        if vc:
            try:
                vc.stop()
                await vc.disconnect(force=True)
            except Exception:
                log.debug("Error while disconnecting", exc_info=True)
        self._finished.set()
        self._added.set()
        current = asyncio.current_task()
        for task in (self._task, self._alone_task):
            if task and task is not current and not task.done():
                task.cancel()

    def schedule_alone_check(self) -> None:
        if self._alone_task and not self._alone_task.done():
            return
        self._alone_task = asyncio.create_task(self._alone_check())

    async def _alone_check(self) -> None:
        await asyncio.sleep(Config.ALONE_TIMEOUT)
        vc = self.vc
        if self.closed or not vc or not vc.channel:
            return
        if any(not m.bot for m in vc.channel.members):
            return
        await self.notify(Embeds.info("👋 Everyone left the voice channel — disconnecting."))
        await self.destroy()

    async def notify(self, embed: discord.Embed) -> None:
        ch = self.text_channel
        if not ch:
            return
        try:
            await ch.send(embed=embed)
        except discord.HTTPException:
            log.debug("Couldn't send message to text channel", exc_info=True)

    # ---- main loop ----------------------------------------------------------
    async def _run(self) -> None:
        try:
            while not self.closed:
                try:
                    track = await self._next_track()
                    if track is None:
                        break
                    if not await self._start(track):
                        continue
                    await self._finished.wait()
                    elapsed, skipped = self.elapsed, self._skipped
                    self.previous, self.current, self._started_at = track, None, 0.0
                    if self._last_error and not skipped and not self.closed:
                        await self.notify(Embeds.error(f"Playback error on **{clean(track.title, 60)}**; moving on."))
                    if (not self.closed and not skipped and elapsed < 3 and (track.duration or 0) > 10
                            and not track.is_live and track.retries < 1):
                        track.retries += 1
                        track.stream_url = None
                        self.queue.appendleft(track)
                        log.warning("Track ended too early, retrying once: %s", track.uid)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("Player loop error (guild %s)", self.guild.id)
                    await self.notify(Embeds.error("Something went wrong while playing. Moving on."))
                    await asyncio.sleep(1)
        finally:
            await self.destroy()

    async def _next_track(self) -> Optional[Track]:
        while not self.closed:
            if self.queue:
                return self.queue.popleft()
            if self.autoplay and self.previous and not self._autoplay_failed:
                self._loading = True
                try:
                    track = await self._autoplay_pick()
                finally:
                    self._loading = False
                if track:
                    return track
                self._autoplay_failed = True
                await self.notify(Embeds.warn("🔁 Autoplay couldn't find a new related track. "
                                              "I'll wait for you to add something."))
            self._added.clear()
            if self.queue:
                continue
            try:
                await asyncio.wait_for(self._added.wait(), timeout=Config.IDLE_TIMEOUT)
            except asyncio.TimeoutError:
                await self.notify(Embeds.info("💤 Nothing to play — leaving the voice channel."))
                return None
        return None

    async def _autoplay_pick(self) -> Optional[Track]:
        seed = self.previous
        if not seed:
            return None
        try:
            cands = await self.manager.sources.related(seed, 15)
        except SourceError as e:
            log.info("Autoplay lookup failed: %s", e)
            return None
        queued = {t.uid for t in self.queue}
        for c in cands:
            if c.uid in self.history_ids or c.uid in queued:
                continue
            if norm_title(c.title) in self.history_titles:
                continue
            if c.is_live or (c.duration is not None and not 45 <= c.duration <= 900):
                continue
            c.requester = None
            c.origin = f"Autoplay ({c.source.title()})"
            return c
        return None

    def _after(self, error: Optional[BaseException], gen: int) -> None:
        # Runs in the voice thread -> hop back onto the event loop.
        try:
            self.bot.loop.call_soon_threadsafe(self._after_main, error, gen)
        except RuntimeError:
            pass

    def _after_main(self, error: Optional[BaseException], gen: int) -> None:
        if gen != self._gen:
            return  # stale / duplicate callback
        if error:
            log.error("Playback error: %s", error)
            self._last_error = error
        self._finished.set()

    def _target_kbps(self, vc: discord.VoiceClient) -> int:
        try:
            return max(64, min(320, (vc.channel.bitrate or 64000) // 1000))
        except Exception:
            return 128

    def _make_source(self, track: Track, vc: discord.VoiceClient):
        if OPUS_OK:
            raw = discord.FFmpegPCMAudio(track.stream_url, executable=FFMPEG_PATH,
                                         before_options=FFMPEG_BEFORE, options="-vn")
            return discord.PCMVolumeTransformer(raw, volume=self.volume / 100)
        return discord.FFmpegOpusAudio(track.stream_url, executable=FFMPEG_PATH,
                                       bitrate=self._target_kbps(vc), codec="libopus",
                                       before_options=FFMPEG_BEFORE,
                                       options=f"-vn -af volume={self.volume / 100:.2f}")

    async def _start(self, track: Track) -> bool:
        self._skipped = False
        self._last_error = None
        self._loading = True
        try:
            await self.manager.sources.prepare(track)
        except SourceError as e:
            await self.notify(Embeds.error(f"Skipped **{clean(track.title, 60)}**: {e}"))
            return False
        finally:
            self._loading = False
        if self.closed:
            return False
        if self._skipped:
            self._skipped = False
            return False
        vc = self.vc
        if not vc or not vc.is_connected():
            await self.notify(Embeds.error("I lost the voice connection."))
            await self.destroy()
            return False
        try:
            source = self._make_source(track, vc)
        except Exception:
            log.exception("FFmpeg failed to start")
            await self.notify(Embeds.error("FFmpeg failed to start for this track. Skipping."))
            return False
        self._gen += 1
        gen = self._gen
        self._finished.clear()
        self.current = track
        try:
            vc.play(source, after=lambda err, g=gen: self._after(err, g))
        except (discord.ClientException, OSError) as e:
            self.current = None
            log.error("vc.play failed: %s", e)
            await self.notify(Embeds.error("I couldn't start playback. Skipping."))
            return False
        self._started_at = time.monotonic()
        self._paused_at = None
        self._paused_total = 0.0
        enc = getattr(vc, "encoder", None)
        if enc is not None:
            try:
                enc.set_bitrate(self._target_kbps(vc))
            except Exception:
                log.debug("Couldn't tune encoder", exc_info=True)
        self.history_ids.append(track.uid)
        self.history_titles.append(norm_title(track.title))
        await self.notify(Embeds.now_playing(self))
        return True


# =============================================================================
# MANAGER
# =============================================================================
class MusicManager:
    def __init__(self, bot: commands.Bot, sources: MusicSources) -> None:
        self.bot = bot
        self.sources = sources
        self.players: dict[int, MusicPlayer] = {}
        self.volumes: dict[int, int] = {}
        self.autoplay: dict[int, bool] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    def get(self, guild_id: int) -> Optional[MusicPlayer]:
        p = self.players.get(guild_id)
        return p if p and not p.closed else None

    async def connect(self, guild: discord.Guild, channel: discord.VoiceChannel, text_channel) -> MusicPlayer:
        lock = self._locks.setdefault(guild.id, asyncio.Lock())
        async with lock:
            player = self.get(guild.id)
            vc = guild.voice_client
            if vc is not None and not vc.is_connected():
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
                vc = None
            if vc is None:
                if player:
                    await player.destroy()
                    player = None
                try:
                    vc = await channel.connect(timeout=20.0, reconnect=True, self_deaf=True)
                except asyncio.TimeoutError:
                    raise BotError("Timed out while connecting to the voice channel. Please try again.")
                except discord.ClientException as e:
                    raise BotError(f"I couldn't join the voice channel: {e}")
                except Exception:
                    log.exception("Voice connect failed")
                    raise BotError("I couldn't connect to the voice channel. Check my permissions and try again.")
            elif vc.channel.id != channel.id:
                if player and player.is_busy:
                    raise BotError("I'm already playing in another voice channel on this server.")
                await vc.move_to(channel)
            if player is None:
                player = MusicPlayer(self, guild, text_channel)
                self.players[guild.id] = player
                player.start()
            else:
                player.text_channel = text_channel
            return player

    async def shutdown(self) -> None:
        for p in list(self.players.values()):
            await p.destroy()


# =============================================================================
# COG
# =============================================================================
class SearchSelect(discord.ui.Select):
    def __init__(self, tracks: list[Track]) -> None:
        options = [
            discord.SelectOption(label=(t.title or "Unknown")[:100] or "Unknown",
                                 description=f"{t.uploader} • {fmt_dur(t.duration)}"[:100],
                                 value=str(i))
            for i, t in enumerate(tracks)
        ]
        super().__init__(placeholder="Pick a track to add…", options=options)
        self.tracks = tracks

    async def callback(self, interaction: discord.Interaction) -> None:
        view: SearchView = self.view  # type: ignore[assignment]
        track = self.tracks[int(self.values[0])]
        await interaction.response.defer()
        view.stop()
        for child in view.children:
            child.disabled = True
        try:
            await interaction.edit_original_response(view=view)
        except discord.HTTPException:
            pass
        try:
            channel = view.cog._user_channel(interaction.user, interaction.guild)
            player = await view.cog.manager.connect(interaction.guild, channel, view.ctx.channel)
            await view.cog._enqueue(view.ctx, player, [track])
        except BotError as e:
            await view.ctx.send(embed=Embeds.error(str(e)))


class SearchView(discord.ui.View):
    def __init__(self, cog: "Music", ctx: commands.Context, tracks: list[Track]) -> None:
        super().__init__(timeout=45)
        self.cog = cog
        self.ctx = ctx
        self.message: Optional[discord.Message] = None
        self.add_item(SearchSelect(tracks))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("Only the person who searched can choose.", ephemeral=True)
            return False
        return True

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class Music(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.sources = MusicSources()
        self.manager = MusicManager(bot, self.sources)

    async def shutdown(self) -> None:
        await self.manager.shutdown()
        await self.sources.close()

    async def cog_check(self, ctx: commands.Context) -> bool:
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        return True

    # ---- helpers ------------------------------------------------------------
    def _user_channel(self, member, guild: discord.Guild) -> discord.VoiceChannel:
        voice = getattr(member, "voice", None)
        channel = voice.channel if voice else None
        if channel is None:
            raise BotError("You need to join a voice channel first.")
        if not isinstance(channel, discord.VoiceChannel):
            raise BotError("Stage channels aren't supported. Please use a normal voice channel.")
        perms = channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.connect):
            raise BotError("I don't have permission to **connect** to your voice channel.")
        if not perms.speak:
            raise BotError("I don't have permission to **speak** in your voice channel.")
        if (channel.user_limit and len(channel.members) >= channel.user_limit
                and guild.me not in channel.members and not perms.move_members):
            raise BotError("Your voice channel is full.")
        return channel

    def _control(self, ctx: commands.Context) -> MusicPlayer:
        player = self.manager.get(ctx.guild.id)
        vc = ctx.guild.voice_client
        if not player or not vc:
            raise BotError("I'm not playing anything on this server.")
        voice = getattr(ctx.author, "voice", None)
        if not voice or voice.channel != vc.channel:
            raise BotError("You need to be in my voice channel to do that.")
        return player

    async def _enqueue(self, ctx: commands.Context, player: MusicPlayer, tracks: list[Track]) -> None:
        room = Config.MAX_QUEUE - len(player.queue)
        if room <= 0:
            raise BotError(f"The queue is full ({Config.MAX_QUEUE} tracks).")
        tracks = tracks[:room]
        was_busy = player.is_busy
        position = len(player.queue) + 1
        player.add(tracks)
        if len(tracks) > 1:
            await ctx.send(embed=Embeds.added_many(tracks))
        elif was_busy:
            await ctx.send(embed=Embeds.added(tracks[0], position))
        # else: the player announces "Now Playing" itself

    # ---- commands -----------------------------------------------------------
    @commands.command(name="play", aliases=["p"])
    @commands.cooldown(1, 2, commands.BucketType.user)
    async def play(self, ctx: commands.Context, *, query: str):
        """Play a song by name or URL."""
        if not FFMPEG_PATH:
            raise BotError("FFmpeg isn't available on this host, so I can't play audio. See the README.")
        query = query.strip()
        if not query or len(query) > 300:
            raise BotError("Give me a song name or a link (max 300 characters).")
        channel = self._user_channel(ctx.author, ctx.guild)
        async with ctx.typing():
            tracks = await self.sources.resolve(query, ctx.author)
        player = await self.manager.connect(ctx.guild, channel, ctx.channel)
        await self._enqueue(ctx, player, tracks)

    @commands.command(name="search", aliases=["find"])
    @commands.cooldown(1, 3, commands.BucketType.user)
    async def search(self, ctx: commands.Context, *, query: str):
        """Search and pick a result."""
        if not FFMPEG_PATH:
            raise BotError("FFmpeg isn't available on this host. See the README.")
        self._user_channel(ctx.author, ctx.guild)
        query = query.strip()
        if not query or len(query) > 200:
            raise BotError("Give me something to search for (max 200 characters).")
        async with ctx.typing():
            tracks = await self.sources.search(query, ctx.author, 5)
        lines = [f"`{i}.` {link(t.title, t.url)} `{fmt_dur(t.duration)}` • {clean(t.uploader, 30)}"
                 for i, t in enumerate(tracks, 1)]
        embed = discord.Embed(title="🔎 Search results", description="\n".join(lines), color=Config.COLOR)
        view = SearchView(self, ctx, tracks)
        view.message = await ctx.send(embed=embed, view=view)

    @commands.command(name="skip", aliases=["s", "next"])
    async def skip(self, ctx: commands.Context):
        """Skip the current track."""
        player = self._control(ctx)
        cur = player.current
        had_next = bool(player.queue)
        if not player.skip():
            raise BotError("Nothing is playing right now.")
        title = clean(cur.title, 60) if cur else "the current track"
        if had_next or player.autoplay:
            await ctx.send(embed=Embeds.ok(f"⏭️ Skipped **{title}**."))
        else:
            await ctx.send(embed=Embeds.ok(f"⏭️ Skipped **{title}**. The queue is now empty."))

    @commands.command(name="stop", aliases=["leave", "disconnect", "dc"])
    async def stop(self, ctx: commands.Context):
        """Stop, clear the queue, disable autoplay and leave."""
        player = self.manager.get(ctx.guild.id)
        vc = ctx.guild.voice_client
        if not player and not vc:
            raise BotError("I'm not connected to a voice channel.")
        voice = getattr(ctx.author, "voice", None)
        if vc and (not voice or voice.channel != vc.channel):
            raise BotError("You need to be in my voice channel to stop the music.")
        if player:
            await player.destroy()
        elif vc:
            await vc.disconnect(force=True)
        self.manager.autoplay.pop(ctx.guild.id, None)
        await ctx.send(embed=Embeds.ok("⏹️ Stopped, cleared the queue, disabled autoplay and left the voice channel."))

    @commands.command(name="volume", aliases=["vol", "v"])
    async def volume(self, ctx: commands.Context, level: Optional[int] = None):
        """Set the volume (0-100)."""
        gid = ctx.guild.id
        if level is None:
            cur = self.manager.volumes.get(gid, Config.DEFAULT_VOLUME)
            return await ctx.send(embed=Embeds.info(f"🔊 Current volume: **{cur}%**"))
        if not 0 <= level <= 100:
            raise BotError("Volume must be a whole number between **0** and **100**.")
        player = self.manager.get(gid)
        if player:
            player.set_volume(level)
        else:
            self.manager.volumes[gid] = level
        note = "" if OPUS_OK else "\n*(libopus not found: volume applies from the next track.)*"
        await ctx.send(embed=Embeds.ok(f"🔊 Volume set to **{level}%**{note}"))

    @commands.command(name="queue", aliases=["q"])
    async def queue_cmd(self, ctx: commands.Context, page: int = 1):
        """Show the queue."""
        player = self.manager.get(ctx.guild.id)
        if not player or (not player.current and not player.queue):
            raise BotError(f"The queue is empty. Add something with `{Config.PREFIX}play`.")
        pages = Embeds.page_count(player)
        idx = min(max(page, 1), pages) - 1
        view = QueueView(player, idx) if pages > 1 else None
        msg = await ctx.send(embed=Embeds.queue(player, idx), view=view)
        if view:
            view.message = msg

    @commands.command(name="autoplay", aliases=["ap"])
    async def autoplay(self, ctx: commands.Context):
        """Toggle autoplay."""
        gid = ctx.guild.id
        new = not self.manager.autoplay.get(gid, False)
        self.manager.autoplay[gid] = new
        player = self.manager.get(gid)
        if player:
            player.wake()
        await ctx.send(embed=Embeds.ok(f"🔁 Autoplay is now **{'ON' if new else 'OFF'}**."))

    @commands.command(name="nowplaying", aliases=["np"])
    async def nowplaying(self, ctx: commands.Context):
        """Show the current track."""
        player = self.manager.get(ctx.guild.id)
        if not player or not player.current:
            raise BotError("Nothing is playing right now.")
        await ctx.send(embed=Embeds.now_playing(player))

    @commands.command(name="pause")
    async def pause(self, ctx: commands.Context):
        """Pause playback."""
        player = self._control(ctx)
        if not player.pause():
            raise BotError("Nothing is playing (or it's already paused).")
        await ctx.send(embed=Embeds.ok("⏸️ Paused."))

    @commands.command(name="resume", aliases=["unpause"])
    async def resume(self, ctx: commands.Context):
        """Resume playback."""
        player = self._control(ctx)
        if not player.resume():
            raise BotError("Playback isn't paused.")
        await ctx.send(embed=Embeds.ok("▶️ Resumed."))

    @commands.command(name="help", aliases=["h"])
    async def help_cmd(self, ctx: commands.Context):
        """Show help."""
        await ctx.send(embed=Embeds.help())

    # ---- voice state --------------------------------------------------------
    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState,
                                    after: discord.VoiceState):
        guild = member.guild
        player = self.manager.get(guild.id)
        if not player:
            return
        if self.bot.user and member.id == self.bot.user.id:
            if after.channel is None:
                log.info("Bot was disconnected from voice in guild %s; cleaning up", guild.id)
                await player.destroy()
            return
        vc = guild.voice_client
        if vc and vc.channel and before.channel == vc.channel and after.channel != vc.channel:
            if not any(not m.bot for m in vc.channel.members):
                player.schedule_alone_check()


# =============================================================================
# BOT
# =============================================================================
class MusicBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.voice_states = True
        super().__init__(
            command_prefix=commands.when_mentioned_or(Config.PREFIX),
            intents=intents,
            help_command=None,
            case_insensitive=True,
            allowed_mentions=discord.AllowedMentions.none(),
            activity=discord.Activity(type=discord.ActivityType.listening, name=f"{Config.PREFIX}help"),
        )

    async def setup_hook(self) -> None:
        await self.add_cog(Music(self))

    async def on_ready(self) -> None:
        log.info("Logged in as %s (id %s) in %d server(s)", self.user, self.user.id if self.user else "?",
                 len(self.guilds))

    async def close(self) -> None:
        cog = self.get_cog("Music")
        if isinstance(cog, Music):
            await cog.shutdown()
        await super().close()

    async def _reply_error(self, ctx: commands.Context, text: str) -> None:
        try:
            await ctx.send(embed=Embeds.error(text))
        except discord.HTTPException:
            log.debug("Couldn't send error message", exc_info=True)

    async def on_command_error(self, ctx: commands.Context, error: Exception) -> None:
        error = getattr(error, "original", error)
        p = Config.PREFIX
        if isinstance(error, commands.CommandNotFound):
            await self._reply_error(ctx, f"Unknown command. Use `{p}help` to see what I can do.")
        elif isinstance(error, BotError):
            await self._reply_error(ctx, str(error))
        elif isinstance(error, commands.MissingRequiredArgument):
            cmd = ctx.command
            await self._reply_error(ctx, f"Missing argument `{error.param.name}`. "
                                         f"Usage: `{p}{cmd.qualified_name} {cmd.signature}`")
        elif isinstance(error, (commands.BadArgument, commands.BadUnionArgument)):
            await self._reply_error(ctx, "Invalid argument. For volume use a whole number from 0 to 100.")
        elif isinstance(error, commands.NoPrivateMessage):
            await self._reply_error(ctx, "This command only works in a server.")
        elif isinstance(error, commands.CommandOnCooldown):
            await self._reply_error(ctx, f"Slow down! Try again in {error.retry_after:.1f}s.")
        elif isinstance(error, (commands.MissingPermissions, commands.BotMissingPermissions)):
            await self._reply_error(ctx, "A required permission is missing.")
        elif isinstance(error, commands.CheckFailure):
            await self._reply_error(ctx, "You can't use that command here.")
        elif isinstance(error, discord.Forbidden):
            log.warning("Missing Discord permissions in guild %s", getattr(ctx.guild, "id", "?"))
            await self._reply_error(ctx, "I'm missing permissions (Send Messages / Embed Links / Connect / Speak).")
        elif isinstance(error, discord.HTTPException) and error.status == 429:
            await self._reply_error(ctx, "Discord is rate-limiting me. Try again in a moment.")
        else:
            log.error("Unhandled error in command %s", getattr(ctx.command, "name", "?"),
                      exc_info=(type(error), error, error.__traceback__))
            await self._reply_error(ctx, "Unexpected error. It has been logged.")


# =============================================================================
# MAIN
# =============================================================================
def main() -> None:
    global FFMPEG_PATH, OPUS_OK
    setup_logging()
    if not Config.TOKEN:
        log.critical("DISCORD_TOKEN is not set. Add it as an environment variable (or in a .env file).")
        sys.exit(1)

    FFMPEG_PATH = find_ffmpeg()
    if FFMPEG_PATH:
        log.info("FFmpeg OK: %s", FFMPEG_PATH)
    else:
        log.critical("FFmpeg NOT found. Install it or add 'imageio-ffmpeg' to requirements.txt. "
                     "The bot will start but cannot play audio.")
    OPUS_OK = ensure_opus()
    if OPUS_OK:
        log.info("libopus loaded (live volume control enabled).")
    else:
        log.warning("libopus not found: using FFmpeg Opus encoding (volume applies from the next track).")
    log.info("Spotify credentials: %s", "configured" if Config.SPOTIFY_ID and Config.SPOTIFY_SECRET else "not set (track links only)")

    bot = MusicBot()
    try:
        bot.run(Config.TOKEN, log_handler=None)
    except discord.LoginFailure:
        log.critical("Login failed: DISCORD_TOKEN is invalid.")
        sys.exit(1)
    except discord.PrivilegedIntentsRequired:
        log.critical("Enable 'Message Content Intent' in the Discord Developer Portal (Bot tab).")
        sys.exit(1)


if __name__ == "__main__":
    main()
