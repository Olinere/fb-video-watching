"""
Standalone, ultra-lightweight, stdlib-only 2-way YouTube watch progress sync.

Design constraints:
- 100% Python stdlib (zero GUI, VLC, yt-dlp, or third-party imports).
- Strict __slots__ / @dataclass(slots=True) memory discipline (< 8 KB RAM).
- Strictly read-only access to the user's Netscape cookies.txt file.
- Event-driven outbound sync (no background polling loop) with atomic crash
  checkpoints and fail-soft inbound resume lookup from YouTube FEhistory.
"""

from __future__ import annotations

import concurrent.futures
from dataclasses import dataclass
import gc
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import ssl
import string
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request

from main.constants import (
    FAKE_USER_AGENT,
    YOUTUBE_HISTORY_BROWSER_MAX_ITEMS,
    YOUTUBE_HISTORY_BROWSER_TIMEOUT_SECONDS,
    YOUTUBE_SYNC_CHECKPOINT_DELTA_SECONDS,
    YOUTUBE_SYNC_COMPLETION_RATIO,
    YOUTUBE_SYNC_COMPLETION_TAIL_SECONDS,
    YOUTUBE_SYNC_DIAGNOSTIC_TIMEOUT_SECONDS,
    YOUTUBE_SYNC_EXIT_TIMEOUT_SECONDS,
    YOUTUBE_SYNC_HTTP_TIMEOUT_SECONDS,
    YOUTUBE_SYNC_INBOUND_CACHE_MAX_ITEMS,
    YOUTUBE_SYNC_INBOUND_CACHE_TTL_SECONDS,
    YOUTUBE_SYNC_INBOUND_MIN_SECONDS,
    YOUTUBE_SYNC_INBOUND_TIMEOUT_SECONDS,
    YOUTUBE_SYNC_MAX_PENDING_ITEMS,
    YOUTUBE_SYNC_MIN_DELTA_SECONDS,
    YOUTUBE_SYNC_MIN_DURATION_SECONDS,
    YOUTUBE_SYNC_MIN_WATCH_SECONDS,
    YOUTUBE_SYNC_PENDING_TTL_SECONDS,
)

logger = logging.getLogger("FBVideoWatcher.YouTubeSync")

# --- Module Constants ---

_YT_ORIGIN = "https://www.youtube.com"
_YT_REFERER = "https://www.youtube.com/"
_YT_PLAYER_ENDPOINT = "https://www.youtube.com/youtubei/v1/player?prettyPrint=false"
_YT_BROWSE_ENDPOINT = "https://www.youtube.com/youtubei/v1/browse?prettyPrint=false"
_YT_WATCH_URL_TEMPLATE = "https://www.youtube.com/watch?v={video_id}&bpctr=9999999999&has_verified=1"
_YT_CLIENT_NAME = "WEB"
_YT_CLIENT_NAME_ID = "1"
_YT_CLIENT_VERSION = "2.20260708.00.00"
_YT_PLAYER_CLIENT_NAME = "MWEB"
_YT_PLAYER_CLIENT_NAME_ID = "2"
_YT_PLAYER_CLIENT_VERSION = "2.20260708.05.00"

_WATCH_PLAYBACK_URL_RE = re.compile(r'"videostatsPlaybackUrl"\s*:\s*\{"baseUrl"\s*:\s*"([^"]+)"')
_WATCH_WATCHTIME_URL_RE = re.compile(r'"videostatsWatchtimeUrl"\s*:\s*\{"baseUrl"\s*:\s*"([^"]+)"')
_WATCH_LENGTH_SECONDS_RE = re.compile(r'"lengthSeconds"\s*:\s*"(\d+)"')
_WATCH_LOGGED_OUT_RE = re.compile(r'"loggedOut"\s*:\s*(true|false)')

_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_PLAIN_SECONDS_RE = re.compile(r"^(\d+(?:\.\d+)?)s?$", re.IGNORECASE)
_COMPOUND_TIME_RE = re.compile(
    r"^(?:(?P<h>\d+(?:\.\d+)?)h)?(?:(?P<m>\d+(?:\.\d+)?)m)?(?:(?P<s>\d+(?:\.\d+)?)s?)?$",
    re.IGNORECASE,
)
_DURATION_COLON_RE = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})$")

_YOUTUBE_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
    "youtu.be",
    "www.youtu.be",
})
_YOUTU_BE_HOSTS = frozenset({"youtu.be", "www.youtu.be"})
_YT_PATH_PREFIXES = frozenset({"shorts", "live", "embed", "v"})

_SAPISID_PRIORITY = ("SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID")
_LOGIN_COOKIE_NAMES = ("LOGIN_INFO", "SID", "__Secure-3PSID", "__Secure-1PSID")
_ROTATING_COOKIE_NAMES = frozenset({
    "__Secure-1PSIDTS",
    "__Secure-3PSIDTS",
    "SIDCC",
    "__Secure-1PSIDCC",
    "__Secure-3PSIDCC",
    "YSC",
    "VISITOR_INFO1_LIVE",
    "__Secure-ROLLOUT_TOKEN",
    "SAPISID",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
})
_MAX_COOKIE_OVERLAY_ITEMS = 16
_SET_COOKIE_SINK = threading.local()

_CPN_ALPHABET = string.ascii_letters + string.digits + "-_"
_HISTORY_PAUSED_PHRASES = (
    "turn on watch history",
    "resume watch history",
    "watch history is paused",
    "bật lịch sử xem",
    "tiếp tục lịch sử xem",
    "lịch sử xem đã bị tạm dừng",
    "lịch sử xem đang tạm dừng",
    "watchhistorypaused",
)

_SSL_CONTEXT = ssl.create_default_context()
_MAX_JSON_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_ERROR_RESPONSE_BYTES = 65536
_MAX_PING_RESPONSE_BYTES = 4096
_DRAIN_WALL_CLOCK_BUDGET_SECONDS = 15.0
_DRAIN_MAX_CONSECUTIVE_FAILURES = 2


def _is_trusted_youtube_https_url(url: str) -> bool:
    """Validate that an auth-bearing YouTube URL uses HTTPS on youtube.com / *.youtube.com."""
    if not url or not isinstance(url, str):
        return False
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == "youtube.com" or host.endswith(".youtube.com"))


class _SafeYouTubeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Strip Cookie/Authorization if a redirect leaves trusted HTTPS youtube.com hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None and not _is_trusted_youtube_https_url(new_req.full_url):
            for hdr in ("Cookie", "Authorization", "cookie", "authorization"):
                new_req.remove_header(hdr)
                new_req.unredirected_hdrs.pop(hdr, None)
        return new_req


_YT_URL_OPENER = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=_SSL_CONTEXT),
    _SafeYouTubeRedirectHandler(),
)


# --- Pure URL & Timestamp Helpers ---

def _normalize_host(hostname: Optional[str]) -> str:
    if not hostname:
        return ""
    return hostname.strip().lower().rstrip(".")


def _is_youtube_host(hostname: Optional[str]) -> bool:
    return _normalize_host(hostname) in _YOUTUBE_HOSTS


def _generate_cpn() -> str:
    """Generate a 16-character base64url-safe YouTube client playback nonce."""
    return "".join(secrets.choice(_CPN_ALPHABET) for _ in range(16))


def _parse_youtube_time_seconds(raw: Optional[str]) -> Optional[float]:
    """
    Parse YouTube time parameter string into non-negative seconds.
    Supports '0', '45', '45s', '45.5', '1m30s', '1h2m3s', '2h', '15m'.
    Distinguishes explicit zero (returns 0.0) from missing/invalid (returns None).
    """
    if raw is None or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or text.startswith("-"):
        return None

    plain_match = _PLAIN_SECONDS_RE.match(text)
    if plain_match:
        try:
            val = float(plain_match.group(1))
            return val if val >= 0.0 else None
        except ValueError:
            return None

    comp_match = _COMPOUND_TIME_RE.match(text)
    if comp_match and (comp_match.group("h") is not None or comp_match.group("m") is not None):
        try:
            hours = float(comp_match.group("h")) if comp_match.group("h") is not None else 0.0
            minutes = float(comp_match.group("m")) if comp_match.group("m") is not None else 0.0
            seconds = float(comp_match.group("s")) if comp_match.group("s") is not None else 0.0
            total = hours * 3600.0 + minutes * 60.0 + seconds
            return total if total >= 0.0 else None
        except ValueError:
            return None

    return None


def _parse_duration_text_seconds(text: Optional[str]) -> Optional[float]:
    """Parse YouTube lengthText such as '12:34' or '1:02:03' into seconds."""
    if not text or not isinstance(text, str):
        return None
    m = _DURATION_COLON_RE.match(text.strip())
    if not m:
        return None
    hours = int(m.group(1)) if m.group(1) else 0
    minutes = int(m.group(2))
    seconds = int(m.group(3))
    return float(hours * 3600 + minutes * 60 + seconds)


def extract_youtube_video_id(url: str) -> Optional[str]:
    """
    Extract and validate an 11-character YouTube video ID from standard URLs.
    Supports youtube.com, www/m/music.youtube.com, youtube-nocookie.com, youtu.be,
    and /watch?v=, /shorts/, /live/, /embed/, /v/ paths.
    """
    if not url or not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned:
        return None

    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return None

    if parsed.scheme.lower() not in ("http", "https"):
        return None

    host = _normalize_host(parsed.hostname)
    if host not in _YOUTUBE_HOSTS:
        return None

    segments = [seg for seg in parsed.path.split("/") if seg]
    candidate: Optional[str] = None

    if host in _YOUTU_BE_HOSTS:
        if segments:
            if segments[0].lower() == "watch":
                qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
                v_list = qs.get("v")
                candidate = v_list[0] if v_list else None
            else:
                candidate = segments[0]
    else:
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        if not segments or segments[0].lower() == "watch":
            v_list = qs.get("v")
            if v_list:
                candidate = v_list[0]
            elif len(segments) >= 2 and segments[0].lower() == "watch":
                candidate = segments[1]
        elif segments[0].lower() in _YT_PATH_PREFIXES and len(segments) >= 2:
            candidate = segments[1]

    if candidate and _YOUTUBE_ID_RE.match(candidate):
        return candidate
    return None


def extract_youtube_url_timestamp_ms(url: str) -> Optional[int]:
    """
    Extract explicit start timestamp (in milliseconds) from a YouTube URL.
    Inspects query parameters 't' and 'start', as well as hash fragment '#t=...'.
    Returns 0 for explicit t=0/t=0s/start=0; returns None if missing, invalid, or non-YouTube.
    """
    if not url or not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned:
        return None

    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return None

    if parsed.scheme.lower() not in ("http", "https") or not _is_youtube_host(parsed.hostname):
        return None

    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    for key in ("t", "start"):
        values = qs.get(key)
        if values:
            sec = _parse_youtube_time_seconds(values[0])
            if sec is not None:
                return int(round(sec * 1000))
            return None

    if parsed.fragment:
        frag = parsed.fragment.strip()
        if "=" in frag:
            frag_qs = urllib.parse.parse_qs(frag, keep_blank_values=False)
            frag_lower = {k.lower(): v for k, v in frag_qs.items()}
            for key in ("t", "start"):
                values = frag_lower.get(key)
                if values:
                    sec = _parse_youtube_time_seconds(values[0])
                    if sec is not None:
                        return int(round(sec * 1000))
                    return None

    return None


def build_youtube_timestamp_url(
    url: str,
    position_ms: int,
    video_id: Optional[str] = None,
) -> Optional[str]:
    """
    Build a clean canonical YouTube watch URL at the requested millisecond offset.
    Preserves 'list=' from YouTube watch URLs while replacing any existing 't'/'start'.
    """
    vid: Optional[str] = None
    if video_id and isinstance(video_id, str) and _YOUTUBE_ID_RE.match(video_id.strip()):
        vid = video_id.strip()
    else:
        vid = extract_youtube_video_id(url)

    if not vid:
        return None

    sec = max(0, int(position_ms // 1000))

    list_id: Optional[str] = None
    if url and isinstance(url, str):
        try:
            parsed = urllib.parse.urlsplit(url.strip())
            if _is_youtube_host(parsed.hostname):
                qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
                list_vals = qs.get("list")
                if list_vals and list_vals[0].strip():
                    list_id = list_vals[0].strip()
        except ValueError:
            pass

    params = [("v", vid)]
    if list_id:
        params.append(("list", list_id))
    params.append(("t", f"{sec}s"))
    return f"https://www.youtube.com/watch?{urllib.parse.urlencode(params)}"


# --- Auth & Read-Only Netscape Cookie Parser ---

@dataclass(slots=True)
class YouTubeAuthContext:
    """Minimal in-memory auth credentials extracted read-only from cookies.txt."""

    cookie_header: str
    sapisid: str
    sapisid_source: str
    has_login_cookie: bool
    source_path: str
    mtime_ns: int
    size_bytes: int
    has_rotating_cookies: bool = False


def load_youtube_auth_context(cookie_file: Optional[str]) -> Optional[YouTubeAuthContext]:
    """
    Parse a Netscape cookies.txt file strictly READ-ONLY and extract YouTube auth cookies.

    Edge cases handled:
    - Strips UTF-8 BOM (\\ufeff).
    - Strips '#HttpOnly_' prefix (case-insensitive) BEFORE skipping '#' comments.
    - Keeps session cookies with expires == 0; skips expired cookies (0 < expires < now).
    - Prioritizes *youtube.com cookies over fallback *google.com cookies.
    - Extracts SAPISID in priority order: SAPISID -> __Secure-3PAPISID -> __Secure-1PAPISID.
    """
    if not cookie_file or not isinstance(cookie_file, str):
        return None
    path_str = cookie_file.strip()
    if not path_str:
        return None

    try:
        st = os.stat(path_str)
    except OSError:
        return None

    if not os.path.isfile(path_str):
        return None

    now = time.time()
    yt_cookies: Dict[str, str] = {}
    google_cookies: Dict[str, str] = {}

    try:
        with open(path_str, "r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.lstrip("\ufeff").strip()
                if not line:
                    continue

                # Strip #HttpOnly_ BEFORE comment check (critical Netscape edge case)
                if line[:10].lower() == "#httponly_":
                    line = line[10:].lstrip()
                elif line.startswith("#"):
                    continue

                parts = line.split("\t")
                if len(parts) < 7:
                    continue

                domain = parts[0].strip().lower()
                expires_raw = parts[4].strip()
                name = parts[5].strip()
                value = parts[6].strip()
                if not domain or not name:
                    continue

                try:
                    expires = float(expires_raw)
                except ValueError:
                    continue

                # Keep session cookies (expires == 0); drop expired cookies
                if expires > 0.0 and expires < now:
                    continue

                dom = domain.lstrip(".")
                if dom == "youtube.com" or dom.endswith(".youtube.com"):
                    yt_cookies[name] = value
                elif dom == "google.com":
                    google_cookies[name] = value
    except OSError:
        return None

    # Domain priority: *youtube.com ALWAYS overrides fallback *google.com
    cookies: Dict[str, str] = google_cookies
    cookies.update(yt_cookies)

    sapisid = ""
    sapisid_source = ""
    # Prefer any SAPISID candidate from youtube.com before falling back to google.com
    for scope in (yt_cookies, google_cookies):
        for candidate_key in _SAPISID_PRIORITY:
            val = scope.get(candidate_key)
            if val:
                sapisid = val
                sapisid_source = candidate_key
                break
        if sapisid:
            break

    if not sapisid:
        return None

    has_login_cookie = any(bool(cookies.get(k)) for k in _LOGIN_COOKIE_NAMES)
    has_rotating_cookies = any(
        bool(cookies.get(k)) for k in ("__Secure-1PSIDTS", "__Secure-3PSIDTS", "SIDCC")
    )
    cookie_header = "; ".join(f"{k}={v}" for k, v in cookies.items())

    return YouTubeAuthContext(
        cookie_header=cookie_header,
        sapisid=sapisid,
        sapisid_source=sapisid_source,
        has_login_cookie=has_login_cookie,
        source_path=path_str,
        mtime_ns=st.st_mtime_ns,
        size_bytes=st.st_size,
        has_rotating_cookies=has_rotating_cookies,
    )


def _merge_cookie_header(cookie_header: str, overrides: Dict[str, str]) -> str:
    """Merge runtime Set-Cookie overrides onto a serialized Cookie header."""
    if not overrides:
        return cookie_header
    merged: Dict[str, str] = {}
    for pair in cookie_header.split("; "):
        if "=" in pair:
            k, v = pair.split("=", 1)
            merged[k] = v
    merged.update(overrides)
    return "; ".join(f"{k}={v}" for k, v in merged.items())


def _parse_whitelisted_set_cookies(set_cookie_headers: Any) -> Dict[str, str]:
    """Extract non-empty whitelisted YouTube rotating cookies from Set-Cookie headers."""
    updates: Dict[str, str] = {}
    if not set_cookie_headers:
        return updates
    for raw in set_cookie_headers:
        if not isinstance(raw, str) or "=" not in raw:
            continue
        segments = [seg.strip() for seg in raw.split(";")]
        first = segments[0]
        if "=" not in first:
            continue
        name, val = first.split("=", 1)
        name = name.strip()
        val = val.strip()
        if name not in _ROTATING_COOKIE_NAMES or not val:
            continue
        # Skip explicit cookie deletions (Max-Age=0)
        is_delete = any(
            seg.lower().replace(" ", "") in ("max-age=0", "expires=thu,01jan197000:00:00gmt")
            for seg in segments[1:]
        )
        if is_delete:
            continue
        updates[name] = val
    return updates


class _CookieRotationOverlay:
    """
    Isolated runtime overlay for YouTube Set-Cookie rotations (< 2 KB RAM).
    Never modifies the user's original cookies.txt; auto-invalidates whenever
    cookies.txt changes mtime/size; purged cleanly on Privacy Mode.
    """

    __slots__ = ("_overlay_file", "_lock", "_source_path", "_mtime_ns", "_size_bytes", "_overrides", "_loaded")

    def __init__(self, overlay_file: Path) -> None:
        self._overlay_file = overlay_file
        self._lock = threading.Lock()
        self._source_path: str = ""
        self._mtime_ns: int = 0
        self._size_bytes: int = 0
        self._overrides: Dict[str, str] = {}
        self._loaded: bool = False

    def _matches_locked(self, auth: YouTubeAuthContext) -> bool:
        return (
            self._source_path == auth.source_path
            and self._mtime_ns == auth.mtime_ns
            and self._size_bytes == auth.size_bytes
        )

    def _load_from_disk_locked(self, auth: YouTubeAuthContext) -> None:
        self._loaded = True
        self._source_path = auth.source_path
        self._mtime_ns = auth.mtime_ns
        self._size_bytes = auth.size_bytes
        self._overrides.clear()
        if not self._overlay_file.is_file():
            return
        try:
            raw = json.loads(self._overlay_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(raw, dict):
            return
        if (
            raw.get("source_path") != auth.source_path
            or raw.get("mtime_ns") != auth.mtime_ns
            or raw.get("size_bytes") != auth.size_bytes
        ):
            # User exported a new cookies.txt -> discard stale overlay
            try:
                self._overlay_file.unlink(missing_ok=True)
            except OSError:
                pass
            return
        ov = raw.get("overrides")
        if isinstance(ov, dict):
            for k, v in ov.items():
                if k in _ROTATING_COOKIE_NAMES and isinstance(v, str) and v:
                    if len(self._overrides) < _MAX_COOKIE_OVERLAY_ITEMS:
                        self._overrides[k] = v

    def _save_to_disk_locked(self) -> None:
        if not self._overrides:
            try:
                self._overlay_file.unlink(missing_ok=True)
            except OSError:
                pass
            return
        tmp_path = self._overlay_file.with_name(f"{self._overlay_file.name}.tmp")
        payload = {
            "version": 1,
            "source_path": self._source_path,
            "mtime_ns": self._mtime_ns,
            "size_bytes": self._size_bytes,
            "overrides": self._overrides,
        }
        try:
            self._overlay_file.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, separators=(",", ":"), ensure_ascii=False)
                fh.flush()
            os.replace(tmp_path, self._overlay_file)
        except OSError:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def apply_to_auth(self, auth: YouTubeAuthContext) -> YouTubeAuthContext:
        with self._lock:
            if not self._loaded or not self._matches_locked(auth):
                self._load_from_disk_locked(auth)
            if not self._overrides:
                return auth
            overrides = dict(self._overrides)

        merged_header = _merge_cookie_header(auth.cookie_header, overrides)
        sapisid = overrides.get(auth.sapisid_source) or auth.sapisid
        return YouTubeAuthContext(
            cookie_header=merged_header,
            sapisid=sapisid,
            sapisid_source=auth.sapisid_source,
            has_login_cookie=auth.has_login_cookie,
            source_path=auth.source_path,
            mtime_ns=auth.mtime_ns,
            size_bytes=auth.size_bytes,
            has_rotating_cookies=auth.has_rotating_cookies,
        )

    def capture_set_cookies(
        self,
        auth: YouTubeAuthContext,
        set_cookie_headers: Any,
        allow_persist: bool = True,
    ) -> bool:
        updates = _parse_whitelisted_set_cookies(set_cookie_headers)
        if not updates:
            return False
        with self._lock:
            if not self._loaded or not self._matches_locked(auth):
                self._load_from_disk_locked(auth)
            changed = False
            for k, v in updates.items():
                if self._overrides.get(k) != v:
                    if k not in self._overrides and len(self._overrides) >= _MAX_COOKIE_OVERLAY_ITEMS:
                        continue
                    self._overrides[k] = v
                    changed = True
            if changed and allow_persist:
                self._save_to_disk_locked()
            return changed

    def purge(self, delete_disk: bool = True) -> None:
        with self._lock:
            self._overrides.clear()
            self._source_path = ""
            self._mtime_ns = 0
            self._size_bytes = 0
            self._loaded = False
            if delete_disk:
                try:
                    self._overlay_file.unlink(missing_ok=True)
                except OSError:
                    pass


def build_sapisidhash_header(
    sapisid: str,
    origin: str = _YT_ORIGIN,
    now_ts: Optional[int] = None,
) -> str:
    """Compute YouTube Authorization header value: 'SAPISIDHASH {ts}_{sha1}'."""
    ts = int(time.time()) if now_ts is None else int(now_ts)
    digest = hashlib.sha1(f"{ts} {sapisid} {origin}".encode("utf-8")).hexdigest()
    return f"SAPISIDHASH {ts}_{digest}"


# --- InnerTube & Videostats HTTP Helpers ---

def _build_yt_headers(
    auth: YouTubeAuthContext,
    content_type: Optional[str] = None,
    client_name_id: str = _YT_CLIENT_NAME_ID,
    client_version: str = _YT_CLIENT_VERSION,
) -> Dict[str, str]:
    headers = {
        "User-Agent": FAKE_USER_AGENT,
        "Cookie": auth.cookie_header,
        "Authorization": build_sapisidhash_header(auth.sapisid, _YT_ORIGIN),
        "Origin": _YT_ORIGIN,
        "Referer": _YT_REFERER,
        "X-Origin": _YT_ORIGIN,
        "X-Goog-AuthUser": "0",
        "X-Youtube-Client-Name": client_name_id,
        "X-Youtube-Client-Version": client_version,
    }
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _http_request(
    url: str,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: float = YOUTUBE_SYNC_HTTP_TIMEOUT_SECONDS,
    max_bytes: int = _MAX_JSON_RESPONSE_BYTES,
) -> Tuple[int, bytes]:
    """
    Minimal stdlib HTTP helper (cleanly mockable in unit tests).
    Uses bounded reads and strips auth headers on cross-domain redirects.
    Returns (status_code, response_bytes). Raises URLError/OSError on transport errors.
    """
    read_limit = _MAX_PING_RESPONSE_BYTES if "/api/stats/" in url else max_bytes
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with _YT_URL_OPENER.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            sink = getattr(_SET_COOKIE_SINK, "callback", None)
            if sink is not None and _is_trusted_youtube_https_url(url):
                try:
                    sc_headers = resp.headers.get_all("Set-Cookie") if hasattr(resp, "headers") and resp.headers else None
                    if sc_headers:
                        sink(sc_headers)
                except Exception:
                    pass
            return status, resp.read(read_limit)
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read(_MAX_ERROR_RESPONSE_BYTES) if exc.fp is not None else b""
        except Exception:
            err_body = b""
        finally:
            try:
                exc.close()
            except Exception:
                pass
        return int(exc.code), err_body


def _build_stats_url(base_url: str, params: Dict[str, Any]) -> str:
    """Merge query parameters cleanly onto a YouTube videostats baseUrl."""
    parts = urllib.parse.urlsplit(base_url)
    existing = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    merged: Dict[str, str] = {k: v for k, v in existing}
    for k, v in params.items():
        if v is not None:
            merged[str(k)] = str(v)
    encoded_query = urllib.parse.urlencode(merged)
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, encoded_query, parts.fragment)
    )


def _extract_logged_in_from_response_context(payload: Dict[str, Any]) -> Optional[bool]:
    """Check InnerTube responseContext for explicit logged_in / loggedOut signals."""
    resp_ctx = payload.get("responseContext")
    if not isinstance(resp_ctx, dict):
        return None

    main_web = resp_ctx.get("mainAppWebResponseContext")
    if isinstance(main_web, dict) and isinstance(main_web.get("loggedOut"), bool):
        return not main_web["loggedOut"]

    tracking_params = resp_ctx.get("serviceTrackingParams")
    if isinstance(tracking_params, list):
        for service in tracking_params:
            if not isinstance(service, dict):
                continue
            params = service.get("params")
            if not isinstance(params, list):
                continue
            for entry in params:
                if isinstance(entry, dict) and entry.get("key") == "logged_in":
                    val = str(entry.get("value", "")).strip()
                    if val == "1":
                        return True
                    if val == "0":
                        return False
    return None


def _unescape_yt_json_url(raw: str) -> str:
    return raw.replace("\\u0026", "&").replace("\\/", "/")


def _fetch_player_tracking_from_watch_page(
    video_id: str,
    auth: YouTubeAuthContext,
    timeout: float = YOUTUBE_SYNC_HTTP_TIMEOUT_SECONDS,
) -> Tuple[Optional[str], Optional[str], Optional[float], bool]:
    """
    Tier-2 fallback: extract videostats URLs via lightweight regex from /watch HTML
    without building a DOM or parsing full ytInitialPlayerResponse JSON.
    """
    watch_url = _YT_WATCH_URL_TEMPLATE.format(video_id=video_id)
    headers = {
        "User-Agent": FAKE_USER_AGENT,
        "Cookie": auth.cookie_header,
        "Accept-Language": "en-US,en;q=0.9",
    }
    status, raw_body = _http_request(
        watch_url,
        method="GET",
        headers=headers,
        timeout=timeout,
    )
    if not (200 <= status < 300) or not raw_body:
        del raw_body
        return None, None, None, False

    html_text = raw_body.decode("utf-8", errors="replace")
    del raw_body

    playback_url: Optional[str] = None
    watchtime_url: Optional[str] = None
    length_sec: Optional[float] = None

    m_pb = _WATCH_PLAYBACK_URL_RE.search(html_text)
    if m_pb:
        cand = _unescape_yt_json_url(m_pb.group(1))
        if _is_trusted_youtube_https_url(cand):
            playback_url = cand

    m_wt = _WATCH_WATCHTIME_URL_RE.search(html_text)
    if m_wt:
        cand = _unescape_yt_json_url(m_wt.group(1))
        if _is_trusted_youtube_https_url(cand):
            watchtime_url = cand

    m_len = _WATCH_LENGTH_SECONDS_RE.search(html_text)
    if m_len:
        try:
            parsed_len = float(m_len.group(1))
            if parsed_len > 0:
                length_sec = parsed_len
        except (ValueError, TypeError):
            pass

    m_logged_out = _WATCH_LOGGED_OUT_RE.search(html_text)
    if m_logged_out:
        is_authenticated = bool(m_logged_out.group(1) == "false" and auth.has_login_cookie)
    else:
        is_authenticated = bool(playback_url and watchtime_url and auth.has_login_cookie)

    del html_text
    return playback_url, watchtime_url, length_sec, is_authenticated


def _fetch_player_tracking(
    video_id: str,
    auth: YouTubeAuthContext,
    timeout: float = YOUTUBE_SYNC_HTTP_TIMEOUT_SECONDS,
) -> Tuple[Optional[str], Optional[str], Optional[float], bool]:
    """
    Extract minimal videostats URLs & duration using a 2-tier strategy:
    - Tier 1 (Primary): InnerTube /youtubei/v1/player via MWEB (~130 KB JSON, ~200ms).
    - Tier 2 (Fallback): GET /watch HTML regex if Tier 1 omits playbackTracking.
    Immediately discards large responses before returning.
    """
    request_body = json.dumps(
        {
            "context": {
                "client": {
                    "clientName": _YT_PLAYER_CLIENT_NAME,
                    "clientVersion": _YT_PLAYER_CLIENT_VERSION,
                    "hl": "en",
                    "gl": "US",
                }
            },
            "videoId": video_id,
        }
    ).encode("utf-8")

    status, raw_body = _http_request(
        _YT_PLAYER_ENDPOINT,
        method="POST",
        headers=_build_yt_headers(
            auth,
            content_type="application/json",
            client_name_id=_YT_PLAYER_CLIENT_NAME_ID,
            client_version=_YT_PLAYER_CLIENT_VERSION,
        ),
        body=request_body,
        timeout=timeout,
    )

    playback_url: Optional[str] = None
    watchtime_url: Optional[str] = None
    length_sec: Optional[float] = None
    is_authenticated = False

    if (200 <= status < 300) and raw_body:
        payload = None
        try:
            payload = json.loads(raw_body.decode("utf-8", errors="replace"))
        except (ValueError, TypeError):
            payload = None
        finally:
            del raw_body

        if isinstance(payload, dict):
            tracking = payload.get("playbackTracking")
            if isinstance(tracking, dict):
                pb = tracking.get("videostatsPlaybackUrl")
                if isinstance(pb, dict) and isinstance(pb.get("baseUrl"), str) and _is_trusted_youtube_https_url(pb["baseUrl"]):
                    playback_url = pb["baseUrl"]
                wt = tracking.get("videostatsWatchtimeUrl")
                if isinstance(wt, dict) and isinstance(wt.get("baseUrl"), str) and _is_trusted_youtube_https_url(wt["baseUrl"]):
                    watchtime_url = wt["baseUrl"]

            video_details = payload.get("videoDetails")
            if isinstance(video_details, dict):
                raw_len = video_details.get("lengthSeconds")
                if raw_len is not None:
                    try:
                        parsed_len = float(raw_len)
                        if parsed_len > 0:
                            length_sec = parsed_len
                    except (ValueError, TypeError):
                        pass

            explicit_logged_in = _extract_logged_in_from_response_context(payload)
            if explicit_logged_in is not None:
                is_authenticated = bool(explicit_logged_in and auth.has_login_cookie)
            else:
                is_authenticated = bool(playback_url and watchtime_url and auth.has_login_cookie)
        del payload
    else:
        del raw_body

    if playback_url and watchtime_url:
        return playback_url, watchtime_url, length_sec, is_authenticated

    # Tier-2 fallback when InnerTube omits playbackTracking (e.g., UNPLAYABLE reload prompt)
    # Only run fallback when the cookie session itself was not explicitly rejected as logged-out
    if is_authenticated or (playback_url is None and watchtime_url is None):
        try:
            fb_pb, fb_wt, fb_len, fb_auth = _fetch_player_tracking_from_watch_page(
                video_id,
                auth,
                timeout=timeout,
            )
            if fb_pb and fb_wt:
                return fb_pb, fb_wt, (fb_len or length_sec), (fb_auth or is_authenticated)
        except Exception:
            logger.debug("YouTube Tier-2 watch page tracking fallback failed for %s", video_id, exc_info=True)

    return playback_url, watchtime_url, length_sec, is_authenticated


def _send_playback_ping(
    playback_url: str,
    cpn: str,
    docid: str,
    length_sec: float,
    auth: YouTubeAuthContext,
    timeout: float = YOUTUBE_SYNC_HTTP_TIMEOUT_SECONDS,
) -> bool:
    """Send initial videostatsPlaybackUrl ping to register the playback session."""
    params = {
        "cpn": cpn,
        "ver": "2",
        "el": "detailpage",
        "docid": docid,
        "len": f"{max(0.0, float(length_sec)):.3f}",
        "cmt": "0.000",
        "ns": "yt",
    }
    url = _build_stats_url(playback_url, params)
    status, raw_body = _http_request(
        url,
        method="GET",
        headers=_build_yt_headers(auth),
        timeout=timeout,
    )
    del raw_body
    return 200 <= status < 300


def _compute_safe_segment(segment_start_sec: float, et_sec: float) -> Tuple[float, float]:
    """Enforce YouTube watchtime invariant: 0.0 <= st <= et with a positive watched span."""
    et = max(0.0, float(et_sec))
    st = max(0.0, float(segment_start_sec))
    if st > et or (et >= 5.0 and (et - st) < 5.0):
        st = max(0.0, et - 10.0)
    return st, et


def _send_watchtime_ping(
    watchtime_url: str,
    cpn: str,
    docid: str,
    st: float,
    et: float,
    cmt: float,
    length_sec: float,
    state: str,
    final: bool,
    auth: YouTubeAuthContext,
    timeout: float = YOUTUBE_SYNC_HTTP_TIMEOUT_SECONDS,
) -> bool:
    """Send videostatsWatchtimeUrl ping with defense-in-depth 0 <= st <= et guard."""
    safe_st, safe_et = _compute_safe_segment(st, et)
    safe_cmt = max(0.0, float(cmt))
    safe_len = max(0.0, float(length_sec))

    params: Dict[str, Any] = {
        "cpn": cpn,
        "ver": "2",
        "el": "detailpage",
        "docid": docid,
        "st": f"{safe_st:.3f}",
        "et": f"{safe_et:.3f}",
        "cmt": f"{safe_cmt:.3f}",
        "len": f"{safe_len:.3f}",
        "state": state,
        "ns": "yt",
        "rtn": str(int(safe_et)),
    }
    if final:
        params["final"] = "1"

    url = _build_stats_url(watchtime_url, params)
    status, raw_body = _http_request(
        url,
        method="GET",
        headers=_build_yt_headers(auth),
        timeout=timeout,
    )
    del raw_body
    return 200 <= status < 300


def _extract_text_value(obj: Any) -> Optional[str]:
    """Extract plain string from YouTube simpleText / runs / string nodes."""
    if isinstance(obj, str):
        return obj
    if not isinstance(obj, dict):
        return None
    simple = obj.get("simpleText")
    if isinstance(simple, str) and simple:
        return simple
    runs = obj.get("runs")
    if isinstance(runs, list):
        pieces = [r.get("text", "") for r in runs if isinstance(r, dict) and isinstance(r.get("text"), str)]
        if pieces:
            return "".join(pieces)
    content = obj.get("content")
    if isinstance(content, str) and content:
        return content
    return None


def _extract_video_renderer_resume_sec(node: Dict[str, Any]) -> Tuple[Optional[str], Optional[float]]:
    """
    Extract (video_id, resume_seconds) from a videoRenderer / compactVideoRenderer / lockupViewModel.
    Prefers navigationEndpoint.watchEndpoint.startTimeSeconds, falling back to
    thumbnailOverlayResumePlaybackRenderer.percentDurationWatched * lengthText.
    """
    vid = node.get("videoId") or node.get("contentId")
    if not isinstance(vid, str) or not _YOUTUBE_ID_RE.match(vid):
        return None, None

    # 1. Explicit startTimeSeconds in watchEndpoint
    nav = node.get("navigationEndpoint")
    if isinstance(nav, dict):
        watch_ep = nav.get("watchEndpoint")
        if isinstance(watch_ep, dict) and watch_ep.get("startTimeSeconds") is not None:
            try:
                sec = float(watch_ep["startTimeSeconds"])
                if sec >= 0.0:
                    return vid, sec
            except (ValueError, TypeError):
                pass

    # 1b. lockupViewModel nested watchEndpoint
    rc = node.get("rendererContext")
    if isinstance(rc, dict):
        cmd_ctx = rc.get("commandContext")
        if isinstance(cmd_ctx, dict):
            on_tap = cmd_ctx.get("onTap")
            if isinstance(on_tap, dict):
                innertube_cmd = on_tap.get("innertubeCommand")
                if isinstance(innertube_cmd, dict):
                    watch_ep = innertube_cmd.get("watchEndpoint")
                    if isinstance(watch_ep, dict) and watch_ep.get("startTimeSeconds") is not None:
                        try:
                            sec = float(watch_ep["startTimeSeconds"])
                            if sec >= 0.0:
                                return vid, sec
                        except (ValueError, TypeError):
                            pass

    # 2. Fallback: percentDurationWatched * duration
    percent_watched: Optional[float] = None
    duration_sec = _parse_duration_text_seconds(_extract_text_value(node.get("lengthText")))

    overlays = node.get("thumbnailOverlays")
    if isinstance(overlays, list):
        for ov in overlays:
            if not isinstance(ov, dict):
                continue
            resume_ov = ov.get("thumbnailOverlayResumePlaybackRenderer")
            if isinstance(resume_ov, dict) and resume_ov.get("percentDurationWatched") is not None:
                try:
                    pct = float(resume_ov["percentDurationWatched"])
                    if 0.0 <= pct <= 100.0:
                        percent_watched = pct
                except (ValueError, TypeError):
                    pass
            if duration_sec is None:
                time_ov = ov.get("thumbnailOverlayTimeStatusRenderer")
                if isinstance(time_ov, dict):
                    duration_sec = _parse_duration_text_seconds(_extract_text_value(time_ov.get("text")))

    if percent_watched is not None and duration_sec is not None and duration_sec > 0.0:
        return vid, round(duration_sec * (percent_watched / 100.0), 3)

    return vid, None


def _text_indicates_history_paused(text: Optional[str]) -> bool:
    if not text or not isinstance(text, str):
        return False
    lowered = text.strip().lower()
    if not lowered:
        return False
    return any(phrase in lowered for phrase in _HISTORY_PAUSED_PHRASES)


def _fetch_history_entries(
    auth: YouTubeAuthContext,
    timeout: float = YOUTUBE_SYNC_INBOUND_TIMEOUT_SECONDS,
) -> Tuple[Dict[str, float], bool, bool]:
    """
    Call InnerTube /youtubei/v1/browse (FEhistory) and iteratively extract up to
    YOUTUBE_SYNC_INBOUND_CACHE_MAX_ITEMS video resume timestamps.
    Immediately discards the full JSON response before returning.
    Returns (entries_dict, history_paused, logged_in).
    """
    request_body = json.dumps(
        {
            "context": {
                "client": {
                    "clientName": _YT_CLIENT_NAME,
                    "clientVersion": _YT_CLIENT_VERSION,
                    "hl": "en",
                    "gl": "US",
                }
            },
            "browseId": "FEhistory",
        }
    ).encode("utf-8")

    status, raw_body = _http_request(
        _YT_BROWSE_ENDPOINT,
        method="POST",
        headers=_build_yt_headers(auth, content_type="application/json"),
        body=request_body,
        timeout=timeout,
    )
    if not (200 <= status < 300) or not raw_body:
        del raw_body
        return {}, False, False

    try:
        payload = json.loads(raw_body.decode("utf-8", errors="replace"))
    except (ValueError, TypeError):
        return {}, False, False
    finally:
        del raw_body

    if not isinstance(payload, dict):
        del payload
        return {}, False, False

    explicit_logged_in = _extract_logged_in_from_response_context(payload)
    topbar_has_avatar = False
    topbar_has_signin = False

    topbar = payload.get("topbar")
    if isinstance(topbar, dict):
        tb_stack: list[Any] = [topbar]
        while tb_stack:
            cur = tb_stack.pop()
            if isinstance(cur, dict):
                if "topbarMenuButtonRenderer" in cur or "avatar" in cur:
                    topbar_has_avatar = True
                if "signInEndpoint" in cur:
                    topbar_has_signin = True
                for val in cur.values():
                    if isinstance(val, (dict, list)):
                        tb_stack.append(val)
            elif isinstance(cur, list):
                for item in cur:
                    if isinstance(item, (dict, list)):
                        tb_stack.append(item)
        del tb_stack

    if explicit_logged_in is not None:
        logged_in = explicit_logged_in
    elif topbar_has_avatar:
        logged_in = True
    elif topbar_has_signin:
        logged_in = False
    else:
        logged_in = bool(auth.has_login_cookie)

    entries: Dict[str, float] = {}
    seen_vids: set[str] = set()
    history_paused = False
    max_items = YOUTUBE_SYNC_INBOUND_CACHE_MAX_ITEMS

    # Non-recursive DFS stack walk (avoids recursion depth issues and minimizes memory)
    stack: list[Any] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            # Detect explicit paused flags / resume-history endpoints
            if node.get("watchHistoryPaused") is True or "resumeWatchHistoryEndpoint" in node:
                history_paused = True

            # Detect history paused via renderer text / action buttons / messages
            for text_key in ("simpleText", "text", "title", "label", "headline"):
                raw_val = node.get(text_key)
                if isinstance(raw_val, str):
                    if _text_indicates_history_paused(raw_val):
                        history_paused = True
                elif isinstance(raw_val, dict):
                    extracted = _extract_text_value(raw_val)
                    if _text_indicates_history_paused(extracted):
                        history_paused = True

            # Detect video items
            for renderer_key in ("videoRenderer", "compactVideoRenderer", "lockupViewModel"):
                renderer = node.get(renderer_key)
                if isinstance(renderer, dict) and len(entries) < max_items:
                    vid, pos_sec = _extract_video_renderer_resume_sec(renderer)
                    if vid and vid not in seen_vids:
                        seen_vids.add(vid)
                        if pos_sec is not None:
                            entries[vid] = pos_sec

            # Traverse children (push in reverse for list-order fidelity where relevant)
            for key, val in node.items():
                if key == "topbar":
                    continue
                if isinstance(val, (dict, list)):
                    stack.append(val)
        elif isinstance(node, list):
            for item in reversed(node):
                if isinstance(item, (dict, list)):
                    stack.append(item)

    del stack
    del seen_vids
    del payload
    return entries, history_paused, logged_in


# --- Rich YouTube Watch History Browser (Zero Shorts, < 20 KB RAM) ---

@dataclass(slots=True)
class YouTubeHistoryItem:
    """Bounded, text-only metadata for a non-Shorts video in YouTube watch history."""

    video_id: str
    title: str
    channel: str
    url: str
    duration_sec: Optional[float] = None
    resume_sec: Optional[float] = None
    percent_watched: Optional[int] = None
    is_exact_resume: bool = False
    is_completed: bool = False
    watched_group: str = ""


@dataclass(slots=True)
class YouTubeHistoryResult:
    """Structured result for interactive YouTube watch history browsing."""

    status: str  # "ok" | "no_cookie" | "auth_failed" | "auth_rotated" | "history_paused" | "network_error"
    items: Tuple[YouTubeHistoryItem, ...] = ()
    skipped_shorts_count: int = 0
    summary: str = ""
    detail: str = ""


def _count_shelf_shorts(shelf: Dict[str, Any]) -> int:
    """Count Shorts items inside a reelShelfRenderer without retaining references."""
    count = 0
    for list_key in ("items", "contents"):
        raw_list = shelf.get(list_key)
        if isinstance(raw_list, list):
            count += len(raw_list)
    return max(count, 1)


def _badge_vm_is_shorts(bvm: Dict[str, Any]) -> bool:
    """Check whether a thumbnailBadgeViewModel denotes a YouTube Short (text, style, or icon)."""
    if "SHORTS" in str(bvm.get("badgeStyle") or "").upper():
        return True
    if str(bvm.get("text") or "").strip().upper() == "SHORTS":
        return True
    icon = bvm.get("icon")
    if isinstance(icon, dict):
        for src in icon.get("sources") or ():
            if isinstance(src, dict):
                img_name = str(((src.get("clientResource") or {}).get("imageName")) or "").upper()
                if "SHORTS" in img_name:
                    return True
    return False


def _is_youtube_short_renderer(renderer: Dict[str, Any], renderer_key: str) -> bool:
    """5-layer defense-in-depth check to guarantee 100% exclusion of YouTube Shorts."""
    # Layer 1 & 2: Direct Shorts renderer types
    if renderer_key in ("shortsLockupViewModel", "reelItemRenderer"):
        return True

    # Layer 3: lockupViewModel contentType
    content_type = str(renderer.get("contentType") or "").upper()
    if content_type and "SHORT" in content_type:
        return True

    # Layer 4: Navigation / onTap endpoint, webPageType, or URL containing /shorts/
    for ep_container in (
        renderer.get("navigationEndpoint"),
        (((renderer.get("rendererContext") or {}).get("commandContext") or {}).get("onTap") or {}).get("innertubeCommand")
        if isinstance(renderer.get("rendererContext"), dict)
        else None,
    ):
        if not isinstance(ep_container, dict):
            continue
        if "reelWatchEndpoint" in ep_container:
            return True
        web_meta = (ep_container.get("commandMetadata") or {}).get("webCommandMetadata")
        if isinstance(web_meta, dict):
            web_url = web_meta.get("url")
            if isinstance(web_url, str) and "/shorts/" in web_url.lower():
                return True
            if str(web_meta.get("webPageType") or "").upper() == "WEB_PAGE_TYPE_SHORTS":
                return True

    # Layer 5: Thumbnail overlay badges / styles & legacy badges (both legacy & 2025/2026 lockupViewModel)
    legacy_overlays = renderer.get("thumbnailOverlays")
    if isinstance(legacy_overlays, list):
        for ov in legacy_overlays:
            if not isinstance(ov, dict):
                continue
            time_ov = ov.get("thumbnailOverlayTimeStatusRenderer")
            if isinstance(time_ov, dict):
                if str(time_ov.get("style") or "").upper() == "SHORTS":
                    return True
                txt = (_extract_text_value(time_ov.get("text")) or "").strip().upper()
                if txt == "SHORTS":
                    return True

    legacy_badges = renderer.get("badges")
    if isinstance(legacy_badges, list):
        for badge in legacy_badges:
            if not isinstance(badge, dict):
                continue
            mbr = badge.get("metadataBadgeRenderer")
            if isinstance(mbr, dict):
                if "SHORTS" in str(mbr.get("style") or "").upper():
                    return True
                if "SHORTS" in str(((mbr.get("icon") or {}).get("iconType")) or "").upper():
                    return True

    content_img = renderer.get("contentImage")
    if isinstance(content_img, dict):
        tv_overlays = (content_img.get("thumbnailViewModel") or {}).get("overlays")
        if isinstance(tv_overlays, list):
            for ov in tv_overlays:
                if not isinstance(ov, dict):
                    continue
                bot = ov.get("thumbnailBottomOverlayViewModel")
                if isinstance(bot, dict):
                    for badge in bot.get("badges") or ():
                        if isinstance(badge, dict):
                            bvm = badge.get("thumbnailBadgeViewModel")
                            if isinstance(bvm, dict) and _badge_vm_is_shorts(bvm):
                                return True
                badge_ov = ov.get("thumbnailOverlayBadgeViewModel")
                if isinstance(badge_ov, dict):
                    for badge in badge_ov.get("thumbnailBadges") or ():
                        if isinstance(badge, dict):
                            bvm = badge.get("thumbnailBadgeViewModel")
                            if isinstance(bvm, dict) and _badge_vm_is_shorts(bvm):
                                return True

    return False


def _extract_rich_history_item(
    renderer: Dict[str, Any],
    renderer_key: str,
    watched_group: str = "",
) -> Tuple[Optional[YouTubeHistoryItem], bool]:
    """
    Parse a single FEhistory renderer (2026 lockupViewModel or legacy videoRenderer)
    into a lightweight YouTubeHistoryItem.
    Returns (item_or_None, was_skipped_as_short).
    """
    if _is_youtube_short_renderer(renderer, renderer_key):
        return None, True

    # Reject non-video lockupViewModel cards (e.g. playlists, podcasts, channels)
    content_type = str(renderer.get("contentType") or "").upper()
    if content_type and content_type != "LOCKUP_CONTENT_TYPE_VIDEO":
        return None, False

    vid = renderer.get("videoId") or renderer.get("contentId")
    if not isinstance(vid, str) or not _YOUTUBE_ID_RE.match(vid):
        return None, False

    title = ""
    channel = ""
    duration_sec: Optional[float] = None
    exact_start_sec: Optional[float] = None
    percent_watched: Optional[int] = None

    if renderer_key == "lockupViewModel":
        lmv = (renderer.get("metadata") or {}).get("lockupMetadataViewModel")
        if isinstance(lmv, dict):
            title = (_extract_text_value(lmv.get("title")) or "").strip()
            meta_rows = (
                ((lmv.get("metadata") or {}).get("contentMetadataViewModel") or {})
                .get("metadataRows")
            )
            if isinstance(meta_rows, list) and meta_rows:
                first_row = meta_rows[0]
                if isinstance(first_row, dict):
                    parts = first_row.get("metadataParts")
                    if isinstance(parts, list) and parts and isinstance(parts[0], dict):
                        channel = (_extract_text_value(parts[0].get("text")) or "").strip()

        # Duration & progress bar from contentImage.thumbnailViewModel.overlays
        overlays = (
            ((renderer.get("contentImage") or {}).get("thumbnailViewModel") or {})
            .get("overlays")
        )
        if isinstance(overlays, list):
            for ov in overlays:
                if not isinstance(ov, dict):
                    continue
                # 2026 thumbnailBottomOverlayViewModel
                bot = ov.get("thumbnailBottomOverlayViewModel")
                if isinstance(bot, dict):
                    pb = (bot.get("progressBar") or {}).get("thumbnailOverlayProgressBarViewModel")
                    if isinstance(pb, dict) and pb.get("startPercent") is not None:
                        try:
                            pct_val = int(round(float(pb["startPercent"])))
                            if 0 <= pct_val <= 100:
                                percent_watched = pct_val
                        except (ValueError, TypeError):
                            pass
                    for badge in bot.get("badges") or ():
                        if not isinstance(badge, dict):
                            continue
                        bvm = badge.get("thumbnailBadgeViewModel")
                        if isinstance(bvm, dict) and duration_sec is None:
                            parsed_dur = _parse_duration_text_seconds(bvm.get("text"))
                            if parsed_dur is not None:
                                duration_sec = parsed_dur
                # 2025/2026 direct thumbnailOverlayProgressBarViewModel & thumbnailOverlayBadgeViewModel
                direct_pb = ov.get("thumbnailOverlayProgressBarViewModel")
                if percent_watched is None and isinstance(direct_pb, dict) and direct_pb.get("startPercent") is not None:
                    try:
                        pct_val = int(round(float(direct_pb["startPercent"])))
                        if 0 <= pct_val <= 100:
                            percent_watched = pct_val
                    except (ValueError, TypeError):
                        pass
                badge_ov = ov.get("thumbnailOverlayBadgeViewModel")
                if duration_sec is None and isinstance(badge_ov, dict):
                    for badge in badge_ov.get("thumbnailBadges") or ():
                        if not isinstance(badge, dict):
                            continue
                        bvm = badge.get("thumbnailBadgeViewModel")
                        if isinstance(bvm, dict):
                            parsed_dur = _parse_duration_text_seconds(bvm.get("text"))
                            if parsed_dur is not None:
                                duration_sec = parsed_dur
                                break

        # Exact startTimeSeconds from rendererContext.commandContext.onTap
        rc = renderer.get("rendererContext")
        if isinstance(rc, dict):
            watch_ep = (
                (((rc.get("commandContext") or {}).get("onTap") or {})
                 .get("innertubeCommand") or {})
                .get("watchEndpoint")
            )
            if isinstance(watch_ep, dict) and watch_ep.get("startTimeSeconds") is not None:
                try:
                    sec = float(watch_ep["startTimeSeconds"])
                    if sec >= 0.0:
                        exact_start_sec = sec
                except (ValueError, TypeError):
                    pass
    else:
        # Legacy videoRenderer / compactVideoRenderer
        title = (_extract_text_value(renderer.get("title")) or "").strip()
        channel = (
            _extract_text_value(renderer.get("ownerText"))
            or _extract_text_value(renderer.get("longBylineText"))
            or _extract_text_value(renderer.get("shortBylineText"))
            or ""
        ).strip()
        duration_sec = _parse_duration_text_seconds(_extract_text_value(renderer.get("lengthText")))

        nav = renderer.get("navigationEndpoint")
        if isinstance(nav, dict):
            watch_ep = nav.get("watchEndpoint")
            if isinstance(watch_ep, dict) and watch_ep.get("startTimeSeconds") is not None:
                try:
                    sec = float(watch_ep["startTimeSeconds"])
                    if sec >= 0.0:
                        exact_start_sec = sec
                except (ValueError, TypeError):
                    pass

        overlays = renderer.get("thumbnailOverlays")
        if isinstance(overlays, list):
            for ov in overlays:
                if not isinstance(ov, dict):
                    continue
                resume_ov = ov.get("thumbnailOverlayResumePlaybackRenderer")
                if isinstance(resume_ov, dict) and resume_ov.get("percentDurationWatched") is not None:
                    try:
                        pct_val = int(round(float(resume_ov["percentDurationWatched"])))
                        if 0 <= pct_val <= 100:
                            percent_watched = pct_val
                    except (ValueError, TypeError):
                        pass
                if duration_sec is None:
                    time_ov = ov.get("thumbnailOverlayTimeStatusRenderer")
                    if isinstance(time_ov, dict):
                        duration_sec = _parse_duration_text_seconds(
                            _extract_text_value(time_ov.get("text"))
                        )

    # Compute effective resume position and completion state safely:
    # - Always trust explicit watchEndpoint.startTimeSeconds (is_exact_resume=True).
    # - Guard against YouTube's startPercent=10 visual floor (e.g. 8s watched on a 53m video
    #   still reports startPercent=10): only estimate from percent when 10 < pct < 95.
    resume_sec: Optional[float] = None
    is_exact_resume = False
    is_completed = False

    if exact_start_sec is not None:
        resume_sec = exact_start_sec
        is_exact_resume = True
        if percent_watched is None and duration_sec and duration_sec > 0.0:
            percent_watched = min(100, max(0, int(round((exact_start_sec / duration_sec) * 100.0))))

    if percent_watched is not None and percent_watched >= int(round(YOUTUBE_SYNC_COMPLETION_RATIO * 100)):
        is_completed = True
    elif (
        duration_sec is not None
        and duration_sec > 0.0
        and resume_sec is not None
        and (
            (resume_sec / duration_sec) >= YOUTUBE_SYNC_COMPLETION_RATIO
            or (duration_sec - resume_sec) <= YOUTUBE_SYNC_COMPLETION_TAIL_SECONDS
        )
    ):
        is_completed = True

    if resume_sec is None and not is_completed and percent_watched is not None:
        if 10 < percent_watched < int(round(YOUTUBE_SYNC_COMPLETION_RATIO * 100)):
            if duration_sec is not None and duration_sec > 0.0:
                resume_sec = round(duration_sec * (percent_watched / 100.0), 1)
                is_exact_resume = False

    if not title:
        title = f"YouTube Video ({vid})"

    return YouTubeHistoryItem(
        video_id=vid,
        title=title,
        channel=channel,
        url=f"https://www.youtube.com/watch?v={vid}",
        duration_sec=duration_sec,
        resume_sec=resume_sec,
        percent_watched=percent_watched,
        is_exact_resume=is_exact_resume,
        is_completed=is_completed,
        watched_group=watched_group,
    ), False


def parse_youtube_history_payload(
    payload: Dict[str, Any],
    max_items: int = YOUTUBE_HISTORY_BROWSER_MAX_ITEMS,
) -> Tuple[Tuple[YouTubeHistoryItem, ...], int, bool, bool]:
    """
    Pure iterative parser for an InnerTube FEhistory JSON payload.
    Returns (items_tuple, skipped_shorts_count, history_paused, logged_in_signal).
    """
    explicit_logged_in = _extract_logged_in_from_response_context(payload)
    topbar_has_avatar = False
    topbar_has_signin = False

    topbar = payload.get("topbar")
    if isinstance(topbar, dict):
        tb_stack: list[Any] = [topbar]
        while tb_stack:
            cur = tb_stack.pop()
            if isinstance(cur, dict):
                if "topbarMenuButtonRenderer" in cur or "avatar" in cur:
                    topbar_has_avatar = True
                if "signInEndpoint" in cur:
                    topbar_has_signin = True
                for val in cur.values():
                    if isinstance(val, (dict, list)):
                        tb_stack.append(val)
            elif isinstance(cur, list):
                for elem in cur:
                    if isinstance(elem, (dict, list)):
                        tb_stack.append(elem)
        del tb_stack

    if explicit_logged_in is not None:
        logged_in = explicit_logged_in
    elif topbar_has_avatar:
        logged_in = True
    elif topbar_has_signin:
        logged_in = False
    else:
        logged_in = False

    cap = max(1, min(int(max_items), 100))
    items: list[YouTubeHistoryItem] = []
    seen_vids: set[str] = set()
    skipped_shorts = 0
    history_paused = False

    # Iterative DFS carrying current watched date section header ("Hôm nay", "Hôm qua", ...)
    stack: list[Tuple[Any, str]] = [(payload, "")]
    while stack:
        node, group_label = stack.pop()
        if isinstance(node, dict):
            if node.get("watchHistoryPaused") is True or "resumeWatchHistoryEndpoint" in node:
                history_paused = True

            for text_key in ("simpleText", "text", "title", "label", "headline"):
                raw_val = node.get(text_key)
                if isinstance(raw_val, str):
                    if _text_indicates_history_paused(raw_val):
                        history_paused = True
                elif isinstance(raw_val, dict):
                    if _text_indicates_history_paused(_extract_text_value(raw_val)):
                        history_paused = True

            # Cut entire Shorts shelves immediately (saves CPU and excludes 100% Shorts)
            if "reelShelfRenderer" in node and isinstance(node["reelShelfRenderer"], dict):
                skipped_shorts += _count_shelf_shorts(node["reelShelfRenderer"])

            # Direct Shorts cards outside shelves
            for short_key in ("shortsLockupViewModel", "reelItemRenderer"):
                if short_key in node and isinstance(node[short_key], dict):
                    skipped_shorts += 1

            # Section header grouping ("Hôm nay", "Hôm qua", "Thứ Năm", ...)
            next_group = group_label
            if "itemSectionRenderer" in node and isinstance(node["itemSectionRenderer"], dict):
                sec = node["itemSectionRenderer"]
                hdr = sec.get("header")
                if isinstance(hdr, dict):
                    ish = hdr.get("itemSectionHeaderRenderer")
                    if isinstance(ish, dict):
                        extracted_hdr = (_extract_text_value(ish.get("title")) or "").strip()
                        if extracted_hdr:
                            next_group = extracted_hdr
                sec_contents = sec.get("contents")
                if isinstance(sec_contents, list):
                    for child in reversed(sec_contents):
                        if isinstance(child, (dict, list)):
                            stack.append((child, next_group))
                # Continue with other keys except itemSectionRenderer (already queued with group)
                for key, val in node.items():
                    if key in ("topbar", "reelShelfRenderer", "itemSectionRenderer"):
                        continue
                    if isinstance(val, (dict, list)):
                        stack.append((val, group_label))
                continue

            # Extract video entries (2026 lockupViewModel + legacy videoRenderer)
            matched_video_card = False
            for renderer_key in ("lockupViewModel", "videoRenderer", "compactVideoRenderer"):
                renderer = node.get(renderer_key)
                if isinstance(renderer, dict):
                    matched_video_card = True
                    parsed_item, was_short = _extract_rich_history_item(
                        renderer,
                        renderer_key,
                        watched_group=group_label,
                    )
                    if was_short:
                        skipped_shorts += 1
                    elif parsed_item is not None and parsed_item.video_id not in seen_vids:
                        seen_vids.add(parsed_item.video_id)
                        if len(items) < cap:
                            items.append(parsed_item)

            if matched_video_card:
                continue

            # Push remaining children in reverse dict/list order to preserve chronological feed order
            child_pairs = [
                (k, v)
                for k, v in node.items()
                if k not in ("topbar", "reelShelfRenderer", "shortsLockupViewModel", "reelItemRenderer")
                and isinstance(v, (dict, list))
            ]
            for _k, val in reversed(child_pairs):
                stack.append((val, group_label))
        elif isinstance(node, list):
            for elem in reversed(node):
                if isinstance(elem, (dict, list)):
                    stack.append((elem, group_label))

    del stack
    del seen_vids
    return tuple(items), skipped_shorts, history_paused, logged_in


def fetch_youtube_watch_history(
    auth: YouTubeAuthContext,
    max_items: int = YOUTUBE_HISTORY_BROWSER_MAX_ITEMS,
    timeout: float = YOUTUBE_HISTORY_BROWSER_TIMEOUT_SECONDS,
    hl: str = "vi",
    gl: str = "VN",
) -> YouTubeHistoryResult:
    """
    Fetch recent non-Shorts videos from YouTube InnerTube FEhistory.
    Immediately releases the raw JSON response to preserve minimal RAM footprint.
    """
    request_body = json.dumps(
        {
            "context": {
                "client": {
                    "clientName": _YT_CLIENT_NAME,
                    "clientVersion": _YT_CLIENT_VERSION,
                    "hl": hl,
                    "gl": gl,
                }
            },
            "browseId": "FEhistory",
        }
    ).encode("utf-8")

    try:
        status, raw_body = _http_request(
            _YT_BROWSE_ENDPOINT,
            method="POST",
            headers=_build_yt_headers(auth, content_type="application/json"),
            body=request_body,
            timeout=timeout,
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return YouTubeHistoryResult(
            status="network_error",
            summary="Không thể kết nối tới YouTube",
            detail=f"Lỗi mạng khi tải lịch sử YouTube: {exc}",
        )
    except Exception as exc:
        return YouTubeHistoryResult(
            status="network_error",
            summary="Lỗi khi tải lịch sử YouTube",
            detail=f"Chi tiết: {exc}",
        )

    if status in (401, 403):
        del raw_body
        return YouTubeHistoryResult(
            status="auth_failed",
            summary=f"Xác thực YouTube bị từ chối (HTTP {status})",
            detail="Phiên đăng nhập trong cookies.txt đã hết hạn hoặc bị từ chối. Hãy xuất lại cookies.txt trong Cài đặt.",
        )

    if not (200 <= status < 300) or not raw_body:
        del raw_body
        return YouTubeHistoryResult(
            status="network_error",
            summary=f"YouTube phản hồi lỗi HTTP {status}",
            detail="Không thể đọc lịch sử YouTube lúc này. Vui lòng thử lại sau.",
        )

    try:
        payload = json.loads(raw_body.decode("utf-8", errors="replace"))
    except (ValueError, TypeError):
        return YouTubeHistoryResult(
            status="network_error",
            summary="Dữ liệu lịch sử YouTube không hợp lệ",
            detail="Không thể phân tích phản hồi từ YouTube. Vui lòng thử lại.",
        )
    finally:
        del raw_body

    if not isinstance(payload, dict):
        del payload
        return YouTubeHistoryResult(
            status="network_error",
            summary="Dữ liệu lịch sử YouTube trống",
            detail="YouTube không trả về danh sách lịch sử.",
        )

    try:
        items, skipped_shorts, history_paused, logged_in = parse_youtube_history_payload(
            payload,
            max_items=max_items,
        )
    except Exception as exc:
        logger.debug("Lỗi phân tích payload FEhistory: %s", exc, exc_info=True)
        return YouTubeHistoryResult(
            status="network_error",
            summary="Không thể phân tích dữ liệu lịch sử YouTube",
            detail=f"Cấu trúc phản hồi từ YouTube gặp lỗi bất ngờ: {exc}",
        )
    finally:
        del payload
        gc.collect()

    if not logged_in and not items:
        if auth.has_login_cookie and auth.has_rotating_cookies:
            return YouTubeHistoryResult(
                status="auth_rotated",
                skipped_shorts_count=skipped_shorts,
                summary="Phiên YouTube trong cookies.txt đã bị YouTube thu hồi (xoay vòng)",
                detail=(
                    "Cookie của bạn đã hết hiệu lực phiên do YouTube xoay vòng tự động.\n"
                    "Hãy xuất lại file cookies.txt theo hướng dẫn 4 bước trong cửa sổ Ẩn danh "
                    "(youtube.com/robots.txt) rồi đóng ngay cửa sổ Ẩn danh."
                ),
            )
        return YouTubeHistoryResult(
            status="auth_failed",
            skipped_shorts_count=skipped_shorts,
            summary="Xác thực YouTube thất bại (cookie hết hạn hoặc chưa đăng nhập)",
            detail="Hãy kiểm tra đăng nhập YouTube và xuất lại file cookies.txt trong Cài đặt.",
        )

    if history_paused and not items:
        return YouTubeHistoryResult(
            status="history_paused",
            skipped_shorts_count=skipped_shorts,
            summary="Lịch sử xem YouTube đang bị tạm dừng",
            detail=(
                "Tài khoản YouTube của bạn đang tạm dừng lưu Lịch sử xem. "
                "Hãy bật lại Lịch sử xem trong Google/YouTube."
            ),
        )

    summary = f"Đã tải {len(items)} video YouTube gần đây"
    if skipped_shorts > 0:
        summary += f" (đã bỏ qua {skipped_shorts} Shorts)"
    return YouTubeHistoryResult(
        status="ok",
        items=items,
        skipped_shorts_count=skipped_shorts,
        summary=summary,
        detail="",
    )


# --- Diagnostic Probe (Non-Mutating) ---

@dataclass(slots=True)
class SyncDiagnosticResult:
    """Structured result of non-mutating YouTube sync capability test."""

    mode: str
    outbound_ok: bool
    inbound_ok: bool
    history_paused: bool
    tracked_samples: int
    summary: str
    detail: str


def test_sync_capabilities(
    cookie_file: Optional[str],
    probe_video_id: str = "dQw4w9WgXcQ",
    timeout: float = YOUTUBE_SYNC_DIAGNOSTIC_TIMEOUT_SECONDS,
    privacy_enabled: bool = False,
) -> SyncDiagnosticResult:
    """
    Non-mutating diagnostic probe to verify YouTube sync readiness.
    NEVER sends stats/playback or stats/watchtime pings.
    """
    privacy_note = (
        " Lưu ý: Chế độ riêng tư (Privacy Mode) đang bật nên đồng bộ đang tạm tắt "
        "cho đến khi bạn tắt Chế độ riêng tư."
        if privacy_enabled
        else ""
    )
    brand_account_note = (
        " Nếu bạn dùng kênh phụ / Brand Account, hãy chuyển đúng sang kênh đang xem "
        "trên YouTube rồi xuất lại file cookies.txt."
    )

    if not cookie_file or not isinstance(cookie_file, str) or not cookie_file.strip():
        return SyncDiagnosticResult(
            mode="no_cookie",
            outbound_ok=False,
            inbound_ok=False,
            history_paused=False,
            tracked_samples=0,
            summary="Chưa chọn file cookies.txt",
            detail="Vui lòng chọn file cookies.txt đã xuất từ trình duyệt đang đăng nhập YouTube." + privacy_note,
        )

    path_str = cookie_file.strip()
    if not os.path.isfile(path_str):
        return SyncDiagnosticResult(
            mode="no_cookie",
            outbound_ok=False,
            inbound_ok=False,
            history_paused=False,
            tracked_samples=0,
            summary="Không tìm thấy file cookies.txt",
            detail=f"Đường dẫn không tồn tại: {path_str}" + privacy_note,
        )

    auth = load_youtube_auth_context(path_str)
    if auth is None:
        return SyncDiagnosticResult(
            mode="auth_failed",
            outbound_ok=False,
            inbound_ok=False,
            history_paused=False,
            tracked_samples=0,
            summary="File cookies thiếu khóa xác thực YouTube (SAPISID)",
            detail=(
                "Không tìm thấy cookie SAPISID/__Secure-3PAPISID hợp lệ hoặc cookie đã hết hạn. "
                "Hãy đăng nhập lại YouTube và xuất lại cookies.txt."
            )
            + privacy_note,
        )

    try:
        playback_url, watchtime_url, _length_sec, player_auth_ok = _fetch_player_tracking(
            probe_video_id,
            auth,
            timeout=timeout,
        )
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return SyncDiagnosticResult(
            mode="network_error",
            outbound_ok=False,
            inbound_ok=False,
            history_paused=False,
            tracked_samples=0,
            summary="Không thể kết nối tới YouTube",
            detail=f"Lỗi mạng khi kiểm tra đồng bộ YouTube: {exc}" + privacy_note,
        )
    except Exception as exc:
        return SyncDiagnosticResult(
            mode="network_error",
            outbound_ok=False,
            inbound_ok=False,
            history_paused=False,
            tracked_samples=0,
            summary="Lỗi không mong muốn khi kiểm tra YouTube",
            detail=f"Chi tiết: {exc}" + privacy_note,
        )

    outbound_ok = bool(playback_url and watchtime_url and auth.has_login_cookie and player_auth_ok)

    # Step 3: Fail-soft inbound history probe
    inbound_ok = False
    history_paused = False
    history_logged_in = False
    tracked_samples = 0
    inbound_error_text = ""

    try:
        entries, history_paused, history_logged_in = _fetch_history_entries(auth, timeout=timeout)
        tracked_samples = len(entries)
        inbound_ok = bool(history_logged_in and not history_paused)
    except Exception as exc:
        inbound_error_text = str(exc)

    if not outbound_ok and not history_logged_in:
        if auth.has_login_cookie and auth.has_rotating_cookies:
            return SyncDiagnosticResult(
                mode="auth_failed",
                outbound_ok=False,
                inbound_ok=False,
                history_paused=history_paused,
                tracked_samples=tracked_samples,
                summary="Phiên YouTube trong cookies.txt đã bị YouTube thu hồi (xoay vòng)",
                detail=(
                    "File cookies.txt vẫn còn hạn ngày nhưng phiên đăng nhập đã bị YouTube tự xoay vòng "
                    "(thường xảy ra sau 10-20 phút nếu xuất từ tab trình duyệt thường đang mở).\n\n"
                    "Để cookie sống bền lâu (nhiều tuần/tháng), hãy xuất theo 4 bước:\n"
                    "1. Mở cửa sổ Ẩn danh (Incognito / Private) và đăng nhập YouTube.\n"
                    "2. Truy cập https://www.youtube.com/robots.txt trên cùng tab đó.\n"
                    "3. Xuất file cookies.txt bằng tiện ích Get cookies.txt LOCALLY.\n"
                    "4. Đóng ngay cửa sổ Ẩn danh (KHÔNG bấm Đăng xuất) để trình duyệt không xoay vòng phiên này nữa."
                )
                + privacy_note,
            )
        return SyncDiagnosticResult(
            mode="auth_failed",
            outbound_ok=False,
            inbound_ok=False,
            history_paused=history_paused,
            tracked_samples=tracked_samples,
            summary="Xác thực YouTube thất bại (cookie hết hạn hoặc chưa đăng nhập)",
            detail=(
                "YouTube từ chối phiên đăng nhập từ cookies.txt. "
                "Hãy kiểm tra tài khoản đăng nhập trên trình duyệt và xuất lại cookies.txt "
                "(khuyến nghị xuất từ cửa sổ Ẩn danh tại youtube.com/robots.txt rồi đóng ngay cửa sổ Ẩn danh)."
            )
            + privacy_note,
        )

    if history_paused:
        return SyncDiagnosticResult(
            mode="history_paused",
            outbound_ok=outbound_ok,
            inbound_ok=False,
            history_paused=True,
            tracked_samples=tracked_samples,
            summary="Lịch sử xem YouTube đang bị tạm dừng",
            detail=(
                "Tài khoản của bạn đang tắt/tạm dừng Lịch sử xem trên YouTube. "
                "Hãy bật lại Lịch sử xem trong Google/YouTube để đồng bộ 2 chiều."
            )
            + privacy_note,
        )

    if outbound_ok and inbound_ok:
        extra = brand_account_note if tracked_samples == 0 else ""
        return SyncDiagnosticResult(
            mode="two_way",
            outbound_ok=True,
            inbound_ok=True,
            history_paused=False,
            tracked_samples=tracked_samples,
            summary=f"Sẵn sàng đồng bộ 2 chiều ({tracked_samples} video có mốc xem gần đây)",
            detail=(
                f"Đã xác thực thành công qua {auth.sapisid_source}. "
                f"Hỗ trợ gửi tiến trình lên YouTube và đọc mốc xem dở từ lịch sử YouTube."
            )
            + extra
            + privacy_note,
        )

    if outbound_ok:
        reason = f" (chi tiết đọc lịch sử: {inbound_error_text})" if inbound_error_text else ""
        return SyncDiagnosticResult(
            mode="one_way_outbound",
            outbound_ok=True,
            inbound_ok=False,
            history_paused=False,
            tracked_samples=tracked_samples,
            summary="Chỉ sẵn sàng đồng bộ 1 chiều (App -> YouTube)",
            detail=(
                f"Gửi tiến trình lên YouTube hoạt động tốt qua {auth.sapisid_source}, "
                f"nhưng không đọc được lịch sử xem YouTube{reason}."
            )
            + brand_account_note
            + privacy_note,
        )

    if inbound_ok:
        return SyncDiagnosticResult(
            mode="one_way_inbound",
            outbound_ok=False,
            inbound_ok=True,
            history_paused=False,
            tracked_samples=tracked_samples,
            summary=f"Chỉ sẵn sàng đồng bộ 1 chiều (YouTube -> App, {tracked_samples} video)",
            detail=(
                f"Cookie đăng nhập hợp lệ qua {auth.sapisid_source} và đọc được lịch sử YouTube "
                f"({tracked_samples} video), nhưng tạm thời không lấy được đường dẫn ghi nhận tiến trình "
                "(playbackTracking) từ YouTube."
            )
            + privacy_note,
        )

    return SyncDiagnosticResult(
        mode="auth_failed",
        outbound_ok=False,
        inbound_ok=inbound_ok,
        history_paused=history_paused,
        tracked_samples=tracked_samples,
        summary="Xác thực YouTube không đầy đủ",
        detail=(
            "Không thể lấy đường dẫn ghi nhận tiến trình từ YouTube. "
            "Vui lòng xuất lại file cookies.txt mới nhất."
        )
        + privacy_note,
    )


# --- Inbound History Cache (Bounded, Zero-Leak) ---

class _InboundHistoryCache:
    """Bounded TTL cache for recent YouTube FEhistory resume positions."""

    __slots__ = ("_entries", "_fetched_at", "_max_items", "_ttl_seconds")

    def __init__(
        self,
        max_items: int = YOUTUBE_SYNC_INBOUND_CACHE_MAX_ITEMS,
        ttl_seconds: float = YOUTUBE_SYNC_INBOUND_CACHE_TTL_SECONDS,
    ) -> None:
        self._entries: Dict[str, float] = {}
        self._fetched_at: float = 0.0
        self._max_items: int = max(1, int(max_items))
        self._ttl_seconds: float = max(1.0, float(ttl_seconds))

    def get(self, video_id: str) -> Tuple[bool, Optional[float]]:
        if self._fetched_at <= 0.0:
            return False, None
        if (time.monotonic() - self._fetched_at) >= self._ttl_seconds:
            self._entries.clear()
            self._fetched_at = 0.0
            return False, None
        return True, self._entries.get(video_id)

    def populate(self, entries: Dict[str, float]) -> None:
        self._entries.clear()
        for idx, (vid, pos) in enumerate(entries.items()):
            if idx >= self._max_items:
                break
            self._entries[vid] = float(pos)
        self._fetched_at = time.monotonic()

    def update_entry(self, video_id: str, pos_sec: Optional[float]) -> None:
        if pos_sec is None:
            self._entries.pop(video_id, None)
            return
        if video_id in self._entries:
            self._entries.pop(video_id, None)
        elif len(self._entries) >= self._max_items:
            oldest_key = next(iter(self._entries))
            self._entries.pop(oldest_key, None)
        self._entries[video_id] = float(pos_sec)

    def evict(self, video_id: str) -> None:
        self._entries.pop(video_id, None)

    def clear(self) -> None:
        self._entries.clear()
        self._fetched_at = 0.0


# --- Active Playback Session State ---

@dataclass(slots=True)
class _SyncSession:
    """Lightweight state for the currently active YouTube video."""

    video_id: str
    url: str
    cpn: str
    duration_sec: float = 0.0
    watched_sec: float = 0.0
    segment_start_sec: float = 0.0
    last_pos_sec: float = 0.0
    last_synced_pos_sec: float = -999.0
    last_checkpoint_pos_sec: float = -999.0
    playback_url: Optional[str] = None
    watchtime_url: Optional[str] = None
    playback_sent: bool = False
    is_live: bool = False


# --- Main Coordinator ---

class YouTubeWatchSyncManager:
    """
    Event-driven 2-way YouTube watch progress sync manager.

    Memory footprint: < 8 KB when enabled, ~0 KB working overhead when disabled.
    Thread safety:
    - `_lock` protects in-memory session, auth cache, inbound cache, and `_in_flight`.
    - `_io_lock` serializes atomic disk access to `yt_pending_sync.json`.
    """

    __slots__ = (
        "_settings_getter",
        "_persistence_policy",
        "_executor",
        "_pending_file",
        "_cookie_overlay",
        "_exit_flush_thread",
        "_lock",
        "_io_lock",
        "_in_flight",
        "_draining",
        "_session",
        "_inbound_cache",
        "_auth_cache",
    )

    def __init__(
        self,
        settings_getter: Callable[..., Any],
        persistence_policy: Any,
        executor: Any,
        config_dir: Path | str,
    ) -> None:
        self._settings_getter = settings_getter
        self._persistence_policy = persistence_policy
        self._executor = executor
        self._pending_file = Path(config_dir) / "yt_pending_sync.json"
        self._cookie_overlay = _CookieRotationOverlay(Path(config_dir) / "yt_cookie_overlay.json")
        self._exit_flush_thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._in_flight = False
        self._draining = False
        self._session: Optional[_SyncSession] = None
        self._inbound_cache = _InboundHistoryCache()
        self._auth_cache: Optional[YouTubeAuthContext] = None

    # --- Internal Helpers ---

    def _read_setting(self, section: str, key: str, default: Any) -> Any:
        """
        Safely query settings_getter regardless of whether it takes keyword-only
        `default=...` (SettingsManager.get) or positional `(section, key, default)`.
        """
        try:
            return self._settings_getter(section, key, default=default)
        except TypeError:
            try:
                return self._settings_getter(section, key, default)
            except TypeError:
                try:
                    val = self._settings_getter(section, key)
                    return default if val is None else val
                except Exception:
                    return default
        except Exception:
            return default

    def _submit(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        if self._executor is None:
            return
        try:
            self._executor.submit(fn, *args, **kwargs)
        except Exception:
            logger.debug("YouTube sync executor submit skipped", exc_info=True)

    def is_enabled(self) -> bool:
        """True only when user opted in AND privacy policy allows resume persistence."""
        try:
            opt_in = bool(self._read_setting("playback", "youtube_watch_sync", False))
            if not opt_in:
                return False
            if self._persistence_policy is not None and not self._persistence_policy.allow_resume_write():
                return False
            return True
        except Exception:
            return False

    def _get_auth_context(self) -> Optional[YouTubeAuthContext]:
        if self._persistence_policy is not None and not self._persistence_policy.allow_history_write():
            return YouTubeHistoryResult(
                status="privacy_blocked",
                summary="Phiên riêng tư (Privacy Session) đang bật",
                detail="Lịch sử YouTube đã tạm khóa để bảo vệ quyền riêng tư cho đến khi bạn tắt Privacy Session.",
            )

        cookie_file = str(self._read_setting("advanced", "cookie_file", "") or "").strip()
        if not cookie_file:
            with self._lock:
                self._auth_cache = None
            return None

        try:
            st = os.stat(cookie_file)
        except OSError:
            with self._lock:
                self._auth_cache = None
            return None

        with self._lock:
            cached = self._auth_cache
            if (
                cached is not None
                and cached.source_path == cookie_file
                and cached.mtime_ns == st.st_mtime_ns
                and cached.size_bytes == st.st_size
            ):
                return self._cookie_overlay.apply_to_auth(cached)

        loaded = load_youtube_auth_context(cookie_file)
        with self._lock:
            if (
                self._auth_cache is not None
                and (
                    loaded is None
                    or loaded.source_path != self._auth_cache.source_path
                    or loaded.sapisid != self._auth_cache.sapisid
                )
            ):
                self._inbound_cache.clear()
            self._auth_cache = loaded
        return self._cookie_overlay.apply_to_auth(loaded) if loaded is not None else None

    def _on_response_set_cookies(self, auth: YouTubeAuthContext, set_cookie_headers: Any) -> None:
        if not self.is_enabled():
            return
        self._cookie_overlay.capture_set_cookies(auth, set_cookie_headers, allow_persist=True)

    def _is_session_eligible(
        self,
        session: Optional[_SyncSession],
        pos_sec: float,
        duration_sec: float,
    ) -> bool:
        if session is None or session.is_live:
            return False
        effective_dur = duration_sec if duration_sec > 0.0 else session.duration_sec
        return (
            session.watched_sec >= YOUTUBE_SYNC_MIN_WATCH_SECONDS
            and effective_dur >= YOUTUBE_SYNC_MIN_DURATION_SECONDS
        )

    @staticmethod
    def _compute_effective_pos(
        pos_sec: float,
        duration_sec: float,
        natural_end: bool = False,
    ) -> Tuple[float, bool]:
        dur = max(0.0, float(duration_sec))
        pos = max(0.0, float(pos_sec))
        is_completed = bool(
            natural_end
            or (
                dur > 0.0
                and (
                    (pos / dur) >= YOUTUBE_SYNC_COMPLETION_RATIO
                    or (dur - pos) <= YOUTUBE_SYNC_COMPLETION_TAIL_SECONDS
                )
            )
        )
        if is_completed:
            snapped = max(0.0, dur - 1.0) if dur > 0.0 else pos
            return snapped, True
        return pos, False

    # --- Atomic Pending Queue Persistence ---

    def _load_pending_items_locked(self) -> Dict[str, Dict[str, Any]]:
        if not self._pending_file.is_file():
            return {}
        try:
            with open(self._pending_file, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError, TypeError):
            logger.debug("Corrupt or unreadable yt_pending_sync.json; auto-recovering.")
            return {}

        if not isinstance(raw, dict):
            return {}
        items_obj = raw.get("items")
        if not isinstance(items_obj, dict):
            return {}

        now = time.time()
        cleaned: Dict[str, Dict[str, Any]] = {}
        for vid, entry in items_obj.items():
            if not isinstance(vid, str) or not _YOUTUBE_ID_RE.match(vid):
                continue
            if not isinstance(entry, dict):
                continue
            try:
                updated_at = float(entry.get("updated_at", 0.0))
                pos_sec = float(entry.get("pos_sec", 0.0))
                dur_sec = float(entry.get("duration_sec", 0.0))
                st_sec = float(entry.get("st_sec", 0.0))
            except (ValueError, TypeError):
                continue
            if (now - updated_at) > YOUTUBE_SYNC_PENDING_TTL_SECONDS:
                continue
            cleaned[vid] = {
                "video_id": vid,
                "url": str(entry.get("url") or f"https://www.youtube.com/watch?v={vid}"),
                "pos_sec": max(0.0, pos_sec),
                "duration_sec": max(0.0, dur_sec),
                "st_sec": max(0.0, st_sec),
                "completed": bool(entry.get("completed", False)),
                "updated_at": updated_at,
            }
        return cleaned

    def _write_pending_items_locked(self, items: Dict[str, Dict[str, Any]]) -> None:
        now = time.time()
        fresh = {
            vid: entry
            for vid, entry in items.items()
            if (now - float(entry.get("updated_at", 0.0))) <= YOUTUBE_SYNC_PENDING_TTL_SECONDS
        }

        if len(fresh) > YOUTUBE_SYNC_MAX_PENDING_ITEMS:
            ordered = sorted(
                fresh.items(),
                key=lambda kv: float(kv[1].get("updated_at", 0.0)),
                reverse=True,
            )[:YOUTUBE_SYNC_MAX_PENDING_ITEMS]
            fresh = dict(ordered)

        if not fresh:
            try:
                if self._pending_file.exists():
                    self._pending_file.unlink()
            except OSError:
                pass
            return

        tmp_path = self._pending_file.with_name(f"{self._pending_file.name}.tmp")
        payload = {"version": 1, "items": fresh}
        try:
            self._pending_file.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, separators=(",", ":"), ensure_ascii=False)
                fh.flush()
            os.replace(tmp_path, self._pending_file)
        except OSError:
            logger.debug("Failed to write yt_pending_sync.json", exc_info=True)
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass

    def _upsert_pending_item(
        self,
        video_id: str,
        url: str,
        pos_sec: float,
        duration_sec: float,
        st_sec: float,
        completed: bool,
    ) -> None:
        safe_st, safe_et = _compute_safe_segment(st_sec, pos_sec)
        with self._io_lock:
            # Defense-in-depth (Edge Case #3): never persist after Privacy Mode or toggle-off
            if not self.is_enabled():
                return
            items = self._load_pending_items_locked()
            items[video_id] = {
                "video_id": video_id,
                "url": url,
                "pos_sec": safe_et,
                "duration_sec": max(0.0, float(duration_sec)),
                "st_sec": safe_st,
                "completed": bool(completed),
                "updated_at": time.time(),
            }
            self._write_pending_items_locked(items)

    def _remove_pending_item(
        self,
        video_id: str,
        expected_updated_at: Optional[float] = None,
    ) -> None:
        with self._io_lock:
            if not self._pending_file.is_file():
                return
            items = self._load_pending_items_locked()
            existing = items.get(video_id)
            if existing is not None:
                if (
                    expected_updated_at is not None
                    and float(existing.get("updated_at", 0.0)) > float(expected_updated_at)
                ):
                    return
                items.pop(video_id, None)
                self._write_pending_items_locked(items)

    # --- Outbound Sync Core ---

    def _execute_outbound_sync(
        self,
        video_id: str,
        url: str,
        cpn: str,
        st_sec: float,
        et_sec: float,
        duration_sec: float,
        state: str,
        final: bool,
        is_completed: bool,
        playback_url: Optional[str],
        watchtime_url: Optional[str],
        playback_sent: bool,
        timeout: float,
        persist_on_failure: bool = False,
        expected_updated_at: Optional[float] = None,
    ) -> bool:
        if not self.is_enabled():
            return False

        auth = self._get_auth_context()
        if auth is None:
            return False

        safe_st, safe_et = _compute_safe_segment(st_sec, et_sec)
        eff_dur = max(0.0, float(duration_sec))

        prev_sink = getattr(_SET_COOKIE_SINK, "callback", None)
        _SET_COOKIE_SINK.callback = lambda hdrs: self._on_response_set_cookies(auth, hdrs)
        try:
            if not playback_url or not watchtime_url:
                pb_url, wt_url, fetched_dur, _auth_ok = _fetch_player_tracking(
                    video_id,
                    auth,
                    timeout=timeout,
                )
                if not self.is_enabled():
                    return False
                if not pb_url or not wt_url:
                    if persist_on_failure:
                        self._upsert_pending_item(video_id, url, safe_et, eff_dur, safe_st, is_completed)
                    return False
                playback_url = pb_url
                watchtime_url = wt_url
                if eff_dur <= 0.0 and fetched_dur and fetched_dur > 0.0:
                    eff_dur = fetched_dur
                with self._lock:
                    if (
                        self._session is not None
                        and self._session.video_id == video_id
                        and self._session.cpn == cpn
                    ):
                        self._session.playback_url = playback_url
                        self._session.watchtime_url = watchtime_url
                        if self._session.duration_sec <= 0.0 and eff_dur > 0.0:
                            self._session.duration_sec = eff_dur

            if not playback_sent:
                if not self.is_enabled():
                    return False
                pb_ok = _send_playback_ping(
                    playback_url,
                    cpn,
                    video_id,
                    eff_dur,
                    auth,
                    timeout=timeout,
                )
                if pb_ok:
                    with self._lock:
                        if (
                            self._session is not None
                            and self._session.video_id == video_id
                            and self._session.cpn == cpn
                        ):
                            self._session.playback_sent = True

            if not self.is_enabled():
                return False
            wt_ok = _send_watchtime_ping(
                watchtime_url,
                cpn,
                video_id,
                safe_st,
                safe_et,
                safe_et,
                eff_dur,
                state,
                final,
                auth,
                timeout=timeout,
            )
            if wt_ok:
                with self._lock:
                    if not self.is_enabled():
                        return True
                    if (
                        self._session is not None
                        and self._session.video_id == video_id
                        and self._session.cpn == cpn
                    ):
                        self._session.last_synced_pos_sec = safe_et
                        self._session.segment_start_sec = safe_et
                        if final:
                            # final=1 closes this CPN on YouTube; mint a fresh CPN for subsequent events
                            self._session.cpn = _generate_cpn()
                            self._session.playback_sent = False
                    # Cache coherence (Edge Case #9)
                    self._inbound_cache.update_entry(
                        video_id,
                        None if is_completed else safe_et,
                    )
                self._remove_pending_item(video_id, expected_updated_at=expected_updated_at)
                mins, secs = divmod(int(safe_et), 60)
                hrs, mins = divmod(mins, 60)
                ts_label = f"{hrs}:{mins:02d}:{secs:02d}" if hrs else f"{mins}:{secs:02d}"
                logger.info(
                    "YouTube Sync: Đã đồng bộ mốc %s lên YouTube (video=%s, final=%s)",
                    ts_label,
                    video_id,
                    "1" if final else "0",
                )
                return True

        except Exception:
            logger.debug("YouTube outbound sync failed for %s", video_id, exc_info=True)
        finally:
            _SET_COOKIE_SINK.callback = prev_sink

        if persist_on_failure and self.is_enabled():
            self._upsert_pending_item(video_id, url, safe_et, eff_dur, safe_st, is_completed)
        return False

    # --- Public Lifecycle API ---

    def start_video(
        self,
        url: str,
        duration_sec: Optional[float] = None,
        is_live: bool = False,
        initial_pos_sec: float = 0.0,
    ) -> None:
        """Start or resume tracking a YouTube video session (preserves CPN on same-video reconnect)."""
        with self._lock:
            if not self.is_enabled() or is_live:
                self._session = None
                return

            video_id = extract_youtube_video_id(url)
            if not video_id:
                self._session = None
                return

            dur = float(duration_sec) if (duration_sec is not None and duration_sec > 0) else 0.0
            if dur > 0.0 and dur < YOUTUBE_SYNC_MIN_DURATION_SECONDS:
                self._session = None
                return

            init_pos = max(0.0, float(initial_pos_sec or 0.0))

            # Edge Case #4: Soft/hard reconnect on the same video preserves session continuity
            if self._session is not None and self._session.video_id == video_id:
                self._session.url = url
                if dur > 0.0:
                    self._session.duration_sec = dur
                self._session.last_pos_sec = init_pos
                self._session.segment_start_sec = init_pos
                self._session.is_live = False
                return

            self._session = _SyncSession(
                video_id=video_id,
                url=url,
                cpn=_generate_cpn(),
                duration_sec=dur,
                segment_start_sec=init_pos,
                last_pos_sec=init_pos,
                is_live=False,
            )

    def record_play_tick(
        self,
        pos_sec: float,
        duration_sec: Optional[float],
        dt_sec: float,
    ) -> None:
        """
        O(1) playback tick accumulator (0 network, 0 disk I/O).
        Detects seek/rewind jumps to maintain the 0 <= st <= et watchtime invariant.
        """
        with self._lock:
            if self._session is None or not self.is_enabled():
                return

            session = self._session
            if duration_sec is not None and duration_sec > 0.0:
                session.duration_sec = float(duration_sec)
                if session.duration_sec < YOUTUBE_SYNC_MIN_DURATION_SECONDS:
                    self._session = None
                    return

            clamped_dt = max(0.0, min(2.0, float(dt_sec)))
            pos = max(0.0, float(pos_sec))

            # Edge Case #2: Reset segment_start_sec on rewind or large forward seek
            if pos < (session.last_pos_sec - 2.0) or pos > (session.last_pos_sec + 5.0):
                session.segment_start_sec = pos

            session.watched_sec += clamped_dt
            session.last_pos_sec = pos

    def record_seek(self, pos_sec: float) -> None:
        """O(1) seek notification so paused seeks never produce phantom watch segments."""
        with self._lock:
            if self._session is None:
                return
            pos = max(0.0, float(pos_sec))
            self._session.segment_start_sec = pos
            self._session.last_pos_sec = pos

    def save_crash_checkpoint(self, pos_ms: int, duration_ms: int) -> None:
        """Persist atomic local crash checkpoint (0 network; intended for worker thread)."""
        with self._lock:
            if not self.is_enabled() or self._session is None:
                return
            session = self._session
            pos_sec = max(0.0, float(pos_ms) / 1000.0)
            dur_sec = (
                max(0.0, float(duration_ms) / 1000.0)
                if (duration_ms is not None and duration_ms > 0)
                else session.duration_sec
            )
            if not self._is_session_eligible(session, pos_sec, dur_sec):
                return
            if abs(pos_sec - session.last_checkpoint_pos_sec) < YOUTUBE_SYNC_CHECKPOINT_DELTA_SECONDS:
                return

            eff_pos, is_completed = self._compute_effective_pos(pos_sec, dur_sec, natural_end=False)
            st_sec, et_sec = _compute_safe_segment(session.segment_start_sec, eff_pos)
            video_id = session.video_id
            url = session.url
            session.last_checkpoint_pos_sec = pos_sec

        self._upsert_pending_item(video_id, url, et_sec, dur_sec, st_sec, is_completed)

    def _pause_sync_worker(
        self,
        video_id: str,
        url: str,
        cpn: str,
        st_sec: float,
        et_sec: float,
        dur_sec: float,
        is_completed: bool,
        playback_url: Optional[str],
        watchtime_url: Optional[str],
        playback_sent: bool,
    ) -> None:
        try:
            self._execute_outbound_sync(
                video_id=video_id,
                url=url,
                cpn=cpn,
                st_sec=st_sec,
                et_sec=et_sec,
                duration_sec=dur_sec,
                state="paused",
                final=True,
                is_completed=is_completed,
                playback_url=playback_url,
                watchtime_url=watchtime_url,
                playback_sent=playback_sent,
                timeout=YOUTUBE_SYNC_HTTP_TIMEOUT_SECONDS,
                persist_on_failure=True,
            )
        finally:
            with self._lock:
                self._in_flight = False

    def sync_on_pause(self, pos_ms: int, duration_ms: int) -> None:
        """Event-driven async outbound sync triggered when playback pauses."""
        with self._lock:
            if not self.is_enabled() or self._session is None or self._in_flight:
                return
            session = self._session
            pos_sec = max(0.0, float(pos_ms) / 1000.0)
            dur_sec = (
                max(0.0, float(duration_ms) / 1000.0)
                if (duration_ms is not None and duration_ms > 0)
                else session.duration_sec
            )
            if not self._is_session_eligible(session, pos_sec, dur_sec):
                return

            eff_pos, is_completed = self._compute_effective_pos(pos_sec, dur_sec, natural_end=False)
            if abs(eff_pos - session.last_synced_pos_sec) < YOUTUBE_SYNC_MIN_DELTA_SECONDS:
                return

            st_sec, et_sec = _compute_safe_segment(session.segment_start_sec, eff_pos)
            self._in_flight = True
            args = (
                session.video_id,
                session.url,
                session.cpn,
                st_sec,
                et_sec,
                dur_sec,
                is_completed,
                session.playback_url,
                session.watchtime_url,
                session.playback_sent,
            )

        if self._executor is None:
            with self._lock:
                self._in_flight = False
            return
        try:
            self._executor.submit(self._pause_sync_worker, *args)
        except Exception:
            with self._lock:
                self._in_flight = False

    def sync_on_error_or_freeze(
        self,
        pos_ms: int,
        duration_ms: int,
        is_network_error: bool = False,
    ) -> None:
        """Always save atomic checkpoint on error/freeze; attempt async sync if network is intact."""
        with self._lock:
            if not self.is_enabled() or self._session is None:
                return
            session = self._session
            pos_sec = max(0.0, float(pos_ms) / 1000.0)
            dur_sec = (
                max(0.0, float(duration_ms) / 1000.0)
                if (duration_ms is not None and duration_ms > 0)
                else session.duration_sec
            )
            if not self._is_session_eligible(session, pos_sec, dur_sec):
                return

            eff_pos, is_completed = self._compute_effective_pos(pos_sec, dur_sec, natural_end=False)
            st_sec, et_sec = _compute_safe_segment(session.segment_start_sec, eff_pos)
            video_id = session.video_id
            url = session.url
            cpn = session.cpn
            playback_url = session.playback_url
            watchtime_url = session.watchtime_url
            playback_sent = session.playback_sent
            session.last_checkpoint_pos_sec = pos_sec

        if self._executor is not None:
            self._submit(self._upsert_pending_item, video_id, url, et_sec, dur_sec, st_sec, is_completed)
        else:
            self._upsert_pending_item(video_id, url, et_sec, dur_sec, st_sec, is_completed)

        if not is_network_error:
            self._submit(
                self._execute_outbound_sync,
                video_id,
                url,
                cpn,
                st_sec,
                et_sec,
                dur_sec,
                "paused",
                True,
                is_completed,
                playback_url,
                watchtime_url,
                playback_sent,
                YOUTUBE_SYNC_HTTP_TIMEOUT_SECONDS,
                False,
            )

    def finish_video(
        self,
        pos_ms: int,
        duration_ms: int,
        natural_end: bool = False,
    ) -> None:
        """Finalize active video session and submit final outbound sync asynchronously."""
        with self._lock:
            session = self._session
            self._session = None
            if session is None or not self.is_enabled():
                return

            pos_sec = max(0.0, float(pos_ms) / 1000.0)
            dur_sec = (
                max(0.0, float(duration_ms) / 1000.0)
                if (duration_ms is not None and duration_ms > 0)
                else session.duration_sec
            )
            if not self._is_session_eligible(session, pos_sec, dur_sec):
                return

            eff_pos, is_completed = self._compute_effective_pos(
                pos_sec,
                dur_sec,
                natural_end=natural_end,
            )
            st_sec, et_sec = _compute_safe_segment(session.segment_start_sec, eff_pos)
            video_id = session.video_id
            url = session.url
            cpn = session.cpn
            playback_url = session.playback_url
            watchtime_url = session.watchtime_url
            playback_sent = session.playback_sent

        self._submit(
            self._execute_outbound_sync,
            video_id,
            url,
            cpn,
            st_sec,
            et_sec,
            dur_sec,
            "ended" if is_completed else "paused",
            True,
            is_completed,
            playback_url,
            watchtime_url,
            playback_sent,
            YOUTUBE_SYNC_HTTP_TIMEOUT_SECONDS,
            True,
        )

    def on_loop_restart(self, duration_ms: int) -> None:
        """
        Edge Case #5: Sync completion for the finished loop pass, then reset segment tracking
        on the active session for the restarted pass from 0:00.
        """
        snapshot: Optional[Tuple[Any, ...]] = None
        with self._lock:
            if not self.is_enabled() or self._session is None:
                return
            session = self._session
            dur_sec = (
                max(0.0, float(duration_ms) / 1000.0)
                if (duration_ms is not None and duration_ms > 0)
                else session.duration_sec
            )
            if self._is_session_eligible(session, dur_sec, dur_sec):
                eff_pos, is_completed = self._compute_effective_pos(
                    dur_sec,
                    dur_sec,
                    natural_end=True,
                )
                st_sec, et_sec = _compute_safe_segment(session.segment_start_sec, eff_pos)
                snapshot = (
                    session.video_id,
                    session.url,
                    session.cpn,
                    st_sec,
                    et_sec,
                    dur_sec,
                    "ended",
                    True,
                    is_completed,
                    session.playback_url,
                    session.watchtime_url,
                    session.playback_sent,
                    YOUTUBE_SYNC_HTTP_TIMEOUT_SECONDS,
                    True,
                )

            # Start the restarted loop pass with a fresh CPN so the async completion ping
            # for the finished pass cannot overwrite segment_start_sec of the new pass.
            session.cpn = _generate_cpn()
            session.playback_sent = False
            session.segment_start_sec = 0.0
            session.last_pos_sec = 0.0
            session.last_synced_pos_sec = -999.0
            session.last_checkpoint_pos_sec = -999.0

        if snapshot is not None:
            self._submit(self._execute_outbound_sync, *snapshot)

    def flush_on_exit(self, pos_ms: int, duration_ms: int) -> None:
        """
        Ultra-fast (< 2ms) exit flush: writes atomic checkpoint synchronously and spawns
        one non-blocking daemon thread for best-effort final sync without blocking UI exit.
        """
        with self._lock:
            session = self._session
            self._session = None
            if session is None or not self.is_enabled():
                return

            pos_sec = max(0.0, float(pos_ms) / 1000.0)
            dur_sec = (
                max(0.0, float(duration_ms) / 1000.0)
                if (duration_ms is not None and duration_ms > 0)
                else session.duration_sec
            )
            if not self._is_session_eligible(session, pos_sec, dur_sec):
                return

            eff_pos, is_completed = self._compute_effective_pos(pos_sec, dur_sec, natural_end=False)
            st_sec, et_sec = _compute_safe_segment(session.segment_start_sec, eff_pos)
            video_id = session.video_id
            url = session.url
            cpn = session.cpn
            playback_url = session.playback_url
            watchtime_url = session.watchtime_url
            playback_sent = session.playback_sent

        # Synchronous atomic checkpoint (< 1ms) guarantees crash/exit durability
        self._upsert_pending_item(video_id, url, et_sec, dur_sec, st_sec, is_completed)

        # Best-effort non-blocking daemon flush (removes pending entry if it completes in time)
        flush_thread = threading.Thread(
            target=self._execute_outbound_sync,
            args=(
                video_id,
                url,
                cpn,
                st_sec,
                et_sec,
                dur_sec,
                "ended" if is_completed else "paused",
                True,
                is_completed,
                playback_url,
                watchtime_url,
                playback_sent,
                YOUTUBE_SYNC_EXIT_TIMEOUT_SECONDS,
                False,
            ),
            name="yt-sync-exit-flush",
            daemon=True,
        )
        with self._lock:
            self._exit_flush_thread = flush_thread
        try:
            flush_thread.start()
        except RuntimeError:
            with self._lock:
                self._exit_flush_thread = None

    def wait_for_exit_flush(self, timeout: float = 2.5) -> None:
        """
        Wait briefly after the Tk window is already closed/destroyed so the exit
        watchtime ping can finish cleanly before Python terminates daemon threads.
        """
        with self._lock:
            t = self._exit_flush_thread
            self._exit_flush_thread = None
        if t is not None and t.is_alive():
            try:
                t.join(timeout=max(0.1, float(timeout)))
            except Exception:
                pass

    def _drain_pending_worker(self, exclude_active: bool = False) -> None:
        try:
            if not self.is_enabled():
                return

            with self._io_lock:
                pending = self._load_pending_items_locked()
            if not pending:
                return

            auth = self._get_auth_context()
            if auth is None:
                return

            deadline = time.monotonic() + _DRAIN_WALL_CLOCK_BUDGET_SECONDS
            consecutive_failures = 0

            for vid, item in list(pending.items()):
                if not self.is_enabled() or time.monotonic() >= deadline:
                    return
                if exclude_active:
                    with self._lock:
                        if self._session is not None and self._session.video_id == vid:
                            continue
                pos_sec = float(item.get("pos_sec", 0.0))
                dur_sec = float(item.get("duration_sec", 0.0))
                st_sec = float(item.get("st_sec", 0.0))
                completed = bool(item.get("completed", False))
                updated_at = float(item.get("updated_at", 0.0))
                url = str(item.get("url") or f"https://www.youtube.com/watch?v={vid}")
                ok = self._execute_outbound_sync(
                    video_id=vid,
                    url=url,
                    cpn=_generate_cpn(),
                    st_sec=st_sec,
                    et_sec=pos_sec,
                    duration_sec=dur_sec,
                    state="ended" if completed else "paused",
                    final=True,
                    is_completed=completed,
                    playback_url=None,
                    watchtime_url=None,
                    playback_sent=False,
                    timeout=YOUTUBE_SYNC_HTTP_TIMEOUT_SECONDS,
                    persist_on_failure=False,
                    expected_updated_at=updated_at,
                )
                if ok:
                    consecutive_failures = 0
                else:
                    consecutive_failures += 1
                    if consecutive_failures >= _DRAIN_MAX_CONSECUTIVE_FAILURES:
                        return
        finally:
            with self._lock:
                self._draining = False

    def drain_pending_async(self, exclude_active: bool = False) -> None:
        """Run bounded pending checkpoint drain without starving single-worker executor pools."""
        if not self.is_enabled():
            return
        with self._lock:
            if self._draining:
                return
            self._draining = True

        # In production (real ThreadPoolExecutor, possibly max_workers=1 on <=4-core CPUs),
        # use an isolated daemon thread so URL resolution is never starved.
        if isinstance(self._executor, concurrent.futures.ThreadPoolExecutor):
            t = threading.Thread(
                target=self._drain_pending_worker,
                args=(exclude_active,),
                name="yt-sync-drain",
                daemon=True,
            )
            try:
                t.start()
            except RuntimeError:
                with self._lock:
                    self._draining = False
            return

        if self._executor is not None:
            try:
                self._executor.submit(self._drain_pending_worker, exclude_active)
            except Exception:
                with self._lock:
                    self._draining = False
        else:
            with self._lock:
                self._draining = False

    def fetch_inbound_resume_ms(
        self,
        url: str,
        duration_sec: Optional[float] = None,
    ) -> Optional[int]:
        """
        Fail-soft inbound resume lookup from YouTube FEhistory (runs on worker thread).
        Returns resume offset in milliseconds, or None if unavailable / < 5s / already completed.
        """
        if not self.is_enabled():
            return None

        if duration_sec is not None and 0.0 < float(duration_sec) < YOUTUBE_SYNC_MIN_DURATION_SECONDS:
            return None

        video_id = extract_youtube_video_id(url)
        if not video_id:
            return None

        with self._lock:
            cache_valid, cached_pos = self._inbound_cache.get(video_id)

        if cache_valid:
            pos_sec = cached_pos
        else:
            auth = self._get_auth_context()
            if auth is None:
                return None
            prev_sink = getattr(_SET_COOKIE_SINK, "callback", None)
            _SET_COOKIE_SINK.callback = lambda hdrs: self._on_response_set_cookies(auth, hdrs)
            try:
                entries, history_paused, logged_in = _fetch_history_entries(
                    auth,
                    timeout=YOUTUBE_SYNC_INBOUND_TIMEOUT_SECONDS,
                )
            except Exception:
                logger.debug("YouTube inbound FEhistory lookup failed (fail-soft)", exc_info=True)
                return None
            finally:
                _SET_COOKIE_SINK.callback = prev_sink

            if not logged_in or history_paused:
                return None

            with self._lock:
                if not self.is_enabled():
                    return None
                self._inbound_cache.populate(entries)
            pos_sec = entries.get(video_id)

        if pos_sec is None or pos_sec < YOUTUBE_SYNC_INBOUND_MIN_SECONDS:
            return None

        # Edge Case #8: Already completed on YouTube -> let user rewatch from 0:00
        if duration_sec is not None and duration_sec > 0.0:
            dur = float(duration_sec)
            if (pos_sec / dur) >= YOUTUBE_SYNC_COMPLETION_RATIO or (
                dur - pos_sec
            ) <= YOUTUBE_SYNC_COMPLETION_TAIL_SECONDS:
                return None

        return int(pos_sec * 1000)

    def fetch_watch_history_items(
        self,
        max_items: int = YOUTUBE_HISTORY_BROWSER_MAX_ITEMS,
        timeout: float = YOUTUBE_HISTORY_BROWSER_TIMEOUT_SECONDS,
    ) -> YouTubeHistoryResult:
        """
        Fetch recent non-Shorts YouTube watch history items for interactive browsing.
        Works read-only whenever advanced.cookie_file is configured (does not require
        outbound 2-way sync opt-in), and warms _inbound_cache when sync is enabled.
        """
        if self._persistence_policy is not None and not self._persistence_policy.allow_history_write():
            return YouTubeHistoryResult(
                status="privacy_blocked",
                summary="Phiên riêng tư (Privacy Session) đang bật",
                detail="Lịch sử YouTube đã tạm khóa để bảo vệ quyền riêng tư cho đến khi bạn tắt Privacy Session.",
            )

        cookie_file = str(self._read_setting("advanced", "cookie_file", "") or "").strip()
        if not cookie_file:
            return YouTubeHistoryResult(
                status="no_cookie",
                summary="Chưa chọn file cookies.txt",
                detail=(
                    "Để xem trực tiếp danh sách video YouTube gần đây mà không cần mở trình duyệt, "
                    "hãy vào Cài đặt và chọn file cookies.txt đã xuất từ YouTube."
                ),
            )
        if not os.path.isfile(cookie_file):
            return YouTubeHistoryResult(
                status="no_cookie",
                summary="Không tìm thấy file cookies.txt",
                detail=f"Đường dẫn không tồn tại: {cookie_file}\nVui lòng chọn lại file cookies.txt trong Cài đặt.",
            )

        auth = self._get_auth_context()
        if auth is None:
            return YouTubeHistoryResult(
                status="auth_failed",
                summary="File cookies.txt thiếu khóa xác thực YouTube (SAPISID)",
                detail=(
                    "File cookies không chứa phiên đăng nhập YouTube hợp lệ hoặc đã hết hạn. "
                    "Hãy xuất lại cookies.txt theo hướng dẫn."
                ),
            )

        prev_sink = getattr(_SET_COOKIE_SINK, "callback", None)
        if self.is_enabled():
            _SET_COOKIE_SINK.callback = lambda hdrs: self._on_response_set_cookies(auth, hdrs)
        try:
            result = fetch_youtube_watch_history(
                auth,
                max_items=max_items,
                timeout=timeout,
            )
        finally:
            _SET_COOKIE_SINK.callback = prev_sink

        # Opportunistically warm inbound resume cache (zero extra HTTP requests!)
        if result.status == "ok" and result.items and self.is_enabled():
            warm_entries: Dict[str, float] = {}
            for it in result.items:
                if it.resume_sec is not None and not it.is_completed:
                    warm_entries[it.video_id] = it.resume_sec
            if warm_entries:
                with self._lock:
                    if self.is_enabled():
                        self._inbound_cache.populate(warm_entries)

        return result

    def purge_active_session_and_checkpoint(self) -> None:
        """
        Edge Case #3: Immediately clear active session, inbound cache, auth cache, and any
        pending checkpoint for the active video (e.g., when Privacy Mode is enabled mid-playback).
        """
        with self._lock:
            active_vid = self._session.video_id if self._session is not None else None
            self._session = None
            self._inbound_cache.clear()
            self._auth_cache = None
        if self._executor is not None:
            self._submit(self._cookie_overlay.purge, True)
        else:
            self._cookie_overlay.purge(True)
        if active_vid:
            if self._executor is not None:
                self._submit(self._remove_pending_item, active_vid)
            else:
                self._remove_pending_item(active_vid)

    def invalidate_cache(self) -> None:
        """Invalidate both inbound history cache and parsed auth context cache."""
        with self._lock:
            self._inbound_cache.clear()
            self._auth_cache = None

    def clear_session(self) -> None:
        """Clear the active playback session without modifying persisted pending items."""
        with self._lock:
            self._session = None
