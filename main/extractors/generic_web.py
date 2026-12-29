"""
Generic Web Video Extractor.
Mechanism-based heuristic engine for extracting playable video streams from
thousands of web video portals (anime, movies, cyberlockers, adult sites, etc.)
without requiring site-specific extractors or hardcoded domain logic.

Memory efficiency & resource cleanup:
- Zero persistent storage of raw HTML or DOM trees
- Memory cleanup via explicit del and gc.collect()
- Bounded network timeouts with fail-safe fallback to GenericExtractor (yt-dlp)
"""

import base64
import collections
import gc
import html
import http.client
import json
import logging
import os
from pathlib import Path
import re
import socket
import ssl
import tempfile
import time
from typing import Optional, Tuple, List, Dict, Any, Set
import urllib.parse
import urllib.request

from main.constants import FAKE_USER_AGENT
from main.extractors.base import (
    BaseExtractor,
    ResolvedVideo,
    ResolverError,
    VideoNotFoundError,
    _SSL_CTX,
)

logger = logging.getLogger("FBVideoWatcher.Extractors.GenericWeb")

# Dean Edwards Packer regex pattern
PACKER_PATTERN = re.compile(
    r"eval\(function\(p,a,c,k,e,[rd]\)\{.*?return\s+p\}?\s*\(\s*(['\"].*?['\"])\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(['\"].*?['\"])\.split\(['\"]\s*\|\s*['\"]\)",
    re.DOTALL,
)

# Base-62 alphabet for Packer decoder
_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"

def _read_cookies_from_file(cookie_file: Optional[str], target_domain: str = "") -> str:
    """Read Netscape cookie file and return a semicolon-delimited Cookie header string."""
    if not cookie_file or not os.path.isfile(cookie_file):
        return ""
    cookies = []
    try:
        with open(cookie_file, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) >= 7:
                    domain, _, _, _, _, name, val = parts[:7]
                    if not target_domain or domain in target_domain or target_domain in domain:
                        cookies.append(f"{name}={val}")
        return "; ".join(cookies)
    except Exception:
        return ""


def _clean_old_temp_hls_files(temp_dir: Path, max_age_seconds: int = 3600) -> None:
    """Safely sweep temporary HLS playlist files older than 1 hour without blocking."""
    try:
        now = time.time()
        for f in temp_dir.glob("fbw_*.m3u8"):
            try:
                if now - f.stat().st_mtime > max_age_seconds:
                    f.unlink(missing_ok=True)
            except Exception:
                pass
    except Exception:
        pass


def _request_ipv4(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 6.0,
    data: Optional[bytes] = None,
    method: Optional[str] = None,
) -> Tuple[int, bytes, Dict[str, str]]:
    """
    Execute an HTTP/HTTPS request strictly binding socket connection to IPv4 (socket.AF_INET).
    Prevents Dual-Stack IPv6 mismatch when authenticating with CDNs that validate client IP.
    """
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname
    if not host:
        return 0, b"", {}
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += f"?{parsed.query}"

    req_headers = {
        "User-Agent": FAKE_USER_AGENT,
        "Accept": "*/*",
    }
    if headers:
        req_headers.update(headers)

    req_method = method or ("POST" if data else "GET")

    addr_info = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    if not addr_info:
        raise OSError(f"Could not resolve IPv4 for {host}")

    # Deduplicate resolved IPv4 addresses and fail over up to 2 edge IPs on connect/TLS timeout
    candidate_ips = []
    for ai in addr_info:
        ip = ai[4][0]
        if ip not in candidate_ips:
            candidate_ips.append(ip)
        if len(candidate_ips) >= 2:
            break

    last_exc = None
    for target_ip in candidate_ips:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        conn = None
        try:
            sock.settimeout(timeout)
            sock.connect((target_ip, port))

            if parsed.scheme == "https":
                sock = _SSL_CTX.wrap_socket(sock, server_hostname=host)

            conn = http.client.HTTPSConnection(host, port=port) if parsed.scheme == "https" else http.client.HTTPConnection(host, port=port)
            conn.sock = sock

            conn.request(req_method, path, body=data, headers=req_headers)
            resp = conn.getresponse()
            resp_status = resp.status
            resp_body = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp_status, resp_body, resp_headers
        except (TimeoutError, socket.timeout, OSError) as exc:
            last_exc = exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            try:
                sock.close()
            except Exception:
                pass

    if last_exc is not None:
        raise last_exc
    raise OSError(f"Failed to connect to {host}")


def _request_os_default(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 6.0,
) -> Tuple[int, bytes, Dict[str, str]]:
    """
    Execute an HTTP/HTTPS GET using the OS default IP family precedence (IPv6/IPv4),
    matching the exact network stack libVLC uses when fetching remote segments.
    """
    req_headers = {
        "User-Agent": FAKE_USER_AGENT,
        "Accept": "*/*",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, context=_SSL_CTX, timeout=timeout) as resp:
        return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}


def _host_supports_ipv6(host: str) -> bool:
    """Return True if DNS advertises IPv6 (AAAA) records for host."""
    if not host:
        return False
    try:
        res = socket.getaddrinfo(host, 443, socket.AF_INET6, socket.SOCK_STREAM)
        return bool(res)
    except Exception:
        return False


def _decode_jwt_payload(token: Optional[str]) -> Dict[str, Any]:
    """Decode JWT payload JSON without verification for non-security metadata inspection (e.g. is_hot)."""
    if not token or not isinstance(token, str) or token.count(".") < 2:
        return {}
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part).decode("utf-8", errors="ignore"))
    except Exception:
        return {}


NON_MEDIA_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".bmp", ".tiff",
    ".pdf", ".css", ".js", ".xml", ".txt", ".woff", ".woff2", ".ttf", ".eot",
    ".json", ".map", ".wasm", ".zip", ".rar", ".7z", ".tar", ".gz",
)


def _is_valid_media_candidate(url: str) -> bool:
    """Validate that a URL candidate is a valid media stream and NOT an image or static document."""
    if not url or not isinstance(url, str):
        return False
    u = url.strip()
    if len(u) < 8 or u.startswith(("javascript:", "about:", "#", "data:image")):
        return False
    try:
        parsed = urllib.parse.urlparse(u)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return False
        path_lower = parsed.path.lower()
        if any(path_lower.endswith(ext) for ext in NON_MEDIA_EXTENSIONS):
            return False
        clean_path = path_lower.split("?")[0].split("#")[0]
        if any(clean_path.endswith(ext) for ext in NON_MEDIA_EXTENSIONS):
            return False
        return True
    except Exception:
        return False


def _base_encode(num: int, radix: int) -> str:
    """Encode an integer into the given base-N radix string."""
    if num == 0:
        return "0"
    digits = []
    while num > 0:
        digits.append(_ALPHABET[num % radix])
        num //= radix
    return "".join(reversed(digits))


def unpack_packer(script: str) -> Optional[str]:
    """
    Unpack Dean Edwards JavaScript packer: eval(function(p,a,c,k,e,d)...).
    Pure in-memory base-62 dictionary substitution.
    """
    if not script or "eval(function(p,a,c,k" not in script:
        return None

    match = PACKER_PATTERN.search(script)
    if not match:
        return None

    try:
        raw_payload = match.group(1)
        radix = int(match.group(2))
        words_raw = match.group(4)

        # Strip outer quotes and normalize
        if (raw_payload.startswith("'") and raw_payload.endswith("'")) or (
            raw_payload.startswith('"') and raw_payload.endswith('"')
        ):
            payload = raw_payload[1:-1]
        else:
            payload = raw_payload

        # Unescape quotes
        payload = payload.replace(r"\'", "'").replace(r'\"', '"').replace(r"\\", "\\")

        # Extract words dictionary
        if (words_raw.startswith("'") and words_raw.endswith("'")) or (
            words_raw.startswith('"') and words_raw.endswith('"')
        ):
            words_str = words_raw[1:-1]
        else:
            words_str = words_raw
        words = words_str.split("|")

        # Build substitution table
        lookup = {}
        for i, word in enumerate(words):
            if word:
                lookup[_base_encode(i, radix)] = word

        def _sub(m: re.Match) -> str:
            token = m.group(0)
            return lookup.get(token, token)

        unpacked = re.sub(r"\b\w+\b", _sub, payload)

        # "Xài xong dọn" - clean up dictionary and local memory
        del lookup
        del words
        return unpacked
    except Exception as exc:
        logger.debug("Failed to unpack packer script: %s", exc)
        return None


def unpack_hunter(h: str, u: int, n: str, t: int, e: int) -> str:
    """Unpack Hunter / Obfuscator script into cleartext JavaScript."""
    chars = []
    i = 0
    delimiter = n[e]
    while i < len(h):
        s = ""
        while i < len(h) and h[i] != delimiter:
            s += h[i]
            i += 1
        i += 1  # skip delimiter
        if not s:
            continue
        for j, ch in enumerate(n):
            s = s.replace(ch, str(j))
        try:
            val = int(s, e) - t
            chars.append(chr(val))
        except Exception:
            pass
    raw = "".join(chars)
    try:
        return urllib.parse.unquote(raw)
    except Exception:
        return raw


def deobfuscate_script_deep(script_content: str, max_layers: int = 4) -> List[str]:
    """
    Deep iterative deobfuscation for multi-layer packed / encoded scripts:
    Layer 1: Dean Edwards Packer ->
    Layer 2: Base64 concatenation (e.g. Cookie.Run('a' + 'b') or atob('...')) ->
    Layer 3: Nested Dean Edwards Packer ->
    Layer 4: Hunter Obfuscator -> JWPlayer / VideoJS configuration.

    Guaranteed bounded execution (max_layers <= 4) and zero memory leakage.
    """
    results: List[str] = []
    if not script_content:
        return results

    current = script_content
    layer = 0

    while layer < max_layers:
        layer += 1
        progress = False

        # 1. Dean Edwards Packer
        if "eval(function(p,a,c,k" in current:
            unpacked = unpack_packer(current)
            if unpacked:
                results.append(unpacked)
                current = unpacked
                progress = True

        # 2. Hunter / Obfuscator pattern: function(h,u,n,t,e,r){...}("...", 66, "...", 9, 8, 60)
        if "function(h,u,n,t,e,r)" in current:
            hm = re.search(r'\}\("([^"]+)",\s*(\d+),\s*"([^"]+)",\s*(\d+),\s*(\d+)', current)
            if hm:
                h_str, u_val, n_str, t_val, e_val = hm.groups()
                decoded_hunter = unpack_hunter(h_str, int(u_val), n_str, int(t_val), int(e_val))
                if decoded_hunter and len(decoded_hunter) > 20:
                    results.append(decoded_hunter)
                    current = decoded_hunter
                    progress = True

        # 3. Base64 concatenation in Cookie.Run(...) or atob(...)
        # e.g.: Cookie.Run("aGVsbG8=" + "d29ybGQ=") or atob("...")
        b64_matches = re.findall(
            r'(?:Cookie\.Run|atob)\s*\(\s*([\'"][A-Za-z0-9+/=\s\'"+]+[\'"])\s*\)',
            current,
        )
        for b64_payload in b64_matches:
            try:
                parts = re.findall(r'[\'"]([A-Za-z0-9+/=]+)[\'"]', b64_payload)
                if parts:
                    raw_b64 = "".join(parts).strip()
                    padded_b64 = raw_b64 + "=" * (-len(raw_b64) % 4)
                    decoded = base64.b64decode(padded_b64).decode("utf-8", errors="ignore")
                    if decoded and len(decoded) > 10:
                        results.append(decoded)
                        if any(marker in decoded for marker in ["eval(function(p,a,c,k", "function(h,u,n,t,e,r)"]):
                            current = decoded
                            progress = True
            except Exception as e:
                logger.debug("Error decoding Base64 payload in deobfuscate_script_deep: %s", e)

        # Also search for loose base64 concatenated strings if no progress yet
        if not progress:
            loose_concat = re.findall(
                r'(?:[\'"][A-Za-z0-9+/=]{16,}[\'"]\s*\+\s*)+[\'"][A-Za-z0-9+/=]{4,}[\'"]',
                current,
            )
            for chunk_seq in loose_concat:
                try:
                    parts = re.findall(r'[\'"]([A-Za-z0-9+/=]+)[\'"]', chunk_seq)
                    raw_b64 = "".join(parts).strip()
                    padded_b64 = raw_b64 + "=" * (-len(raw_b64) % 4)
                    decoded = base64.b64decode(padded_b64).decode("utf-8", errors="ignore")
                    if decoded and any(kw in decoded for kw in ["sources", "file", "m3u8", "mp4", "jwplayer"]):
                        results.append(decoded)
                        if any(marker in decoded for marker in ["eval(function(p,a,c,k", "function(h,u,n,t,e,r)"]):
                            current = decoded
                            progress = True
                except Exception:
                    pass

        if not progress:
            break

    return results


class GenericWebExtractor(BaseExtractor):
    """
    Mechanism-based generic extractor capable of parsing video streams
    from any web page using common web video players, cyberlocker embeds,
    DOM data-attributes, and obfuscated JavaScript packers.
    """

    @classmethod
    def suitable(cls, url: str) -> bool:
        if not url or not isinstance(url, str):
            return False
        cleaned = url.strip()
        if not (cleaned.startswith("http://") or cleaned.startswith("https://")):
            return False

        # Layer 1: Local files handled by LocalFileExtractor
        try:
            from main.extractors.local import is_local_media_file
            if is_local_media_file(cleaned):
                return False
        except Exception:
            pass

        # Layer 2: Telegram handled by TelegramExtractor
        try:
            from main.extractors.telegram import TelegramExtractor
            if TelegramExtractor.suitable(cleaned):
                return False
        except Exception:
            pass

        # Layer 3: YouTube handled by YouTubeExtractor
        try:
            from main.extractors.youtube import YouTubeExtractor
            if YouTubeExtractor.suitable(cleaned):
                return False
        except Exception:
            pass

        try:
            parsed = urllib.parse.urlparse(cleaned.lower())
            host = parsed.netloc
            path = parsed.path
            query = parsed.query

            # Direct media playlists/manifests (e.g. .m3u8, .mpd) or plain media files
            # without web portal wrappers are handled directly by GenericExtractor
            if path.endswith((".m3u8", ".mpd", ".ts", ".mp4", ".webm", ".mkv", ".avi", ".mov")):
                return False

            # Bypass Layer 4 for major platforms natively handled by yt-dlp
            ytdlp_primary_domains = (
                "facebook.com", "fb.watch", "fb.gg", "fb.com",
                "tiktok.com", "douyin.com",
                "twitter.com", "x.com",
                "instagram.com", "threads.net",
                "bilibili.com", "b23.tv",
                "twitch.tv", "vimeo.com", "dailymotion.com", "rumble.com",
                "reddit.com", "v.redd.it",
                "pornhub.com", "xvideos.com", "xnxx.com", "spankbang.com",
                "redtube.com", "youporn.com", "beeg.com", "xhamster.com",
            )
            if any(host == d or host.endswith("." + d) for d in ytdlp_primary_domains):
                return False

            # Exclude known non-video developer/reference domains
            non_video_domains = (
                "github.com", "gitlab.com", "bitbucket.org", "wikipedia.org",
                "stackoverflow.com", "google.com", "microsoft.com", "apple.com",
            )
            if any(host == d or host.endswith("." + d) for d in non_video_domains):
                return False

            # 1. Video path keywords
            video_path_keywords = (
                "/video/", "/videos/", "/watch", "/reel/", "/reels/", "/shorts/",
                "/clip/", "/clips/", "/embed/", "/tv/", "/media/",
                "/play/", "/stream/", "/v/", "/hentai/", "/movie/",
                "/phim/", "/episode/", "/anime/", "/view/", "/vod/",
                "/film/", "/detail/", "/post/", "/archives/", "/bai-viet/",
                "/xem-phim/", "/xem/", "/xem-video/", "/series/", "/drama/",
                "/donghua/", "/hoat-hinh/", "/tap-",
            )
            if any(kw in path for kw in video_path_keywords):
                return True

            # 2. Video query keywords
            if any(k in query for k in ("v=", "video_id=", "vid=", "mid=")):
                return True

            # 3. Media, streaming, or video genre keywords in hostname
            host_video_keywords = (
                "video", "stream", "media", "vod", "player", "tv", "tube",
                "play", "movie", "film", "anime", "hentai", "sex",
                "69", "xxx", "porn", "jav", "phim", "clip", "adult", "vl",
                "chill", "show", "xhub", "videohub", "flix", "cinema",
            )
            if any(k in host for k in host_video_keywords):
                return True

            # Non-video websites (e.g. google.com, example.com homepage) without video paths
            return False
        except Exception:
            return False

    def extract(
        self,
        url: str,
        cookie_file: Optional[str] = None,
        max_height: int = 1080,
        timeout: int = 15,
        retries: int = 2,
        user_agent: Optional[str] = None,
    ) -> ResolvedVideo:
        stream_url, title, thumbnail = self.resolve_stream(
            url, cookie_file=cookie_file, user_agent=user_agent, max_height=max_height, timeout=timeout
        )
        if stream_url:
            return ResolvedVideo(
                stream_url=stream_url,
                title=title or "Web Video",
                duration=None,
                thumbnail=thumbnail,
                is_live=False,
            )

        # Let url_resolver handle fallback to GenericExtractor (Single Responsibility Principle)
        raise VideoNotFoundError("Không tìm thấy luồng phát video cho liên kết web này.")

    def resolve_stream(
        self,
        url: str,
        cookie_file: Optional[str] = None,
        user_agent: Optional[str] = None,
        max_height: int = 1080,
        timeout: int = 15,
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """
        Main heuristic resolution pipeline:
        1. Fetch webpage HTML
        2. Extract title & thumbnail
        3. Hunt player config variables (videoData, __SRC, SVN, config, jwplayer, etc.)
        4. Hunt cyberlocker / host embeds (vcast, streamforester, dood, streamtape, etc.)
        5. Hunt CMS Ajax players (ajax.php endpoints)
        6. Decode any Dean Edwards packed scripts
        7. Extract HTML5 video / direct media links
        8. Route through StreamProxyServer if Referer or header de-obfuscation needed
        """
        page_html = None
        final_url = url
        custom_title = None
        custom_thumb = None

        try:
            parsed_initial = urllib.parse.urlparse(url)
            cookie_header = _read_cookies_from_file(cookie_file, parsed_initial.netloc)
            effective_ua = user_agent.strip() if (user_agent and isinstance(user_agent, str) and user_agent.strip()) else FAKE_USER_AGENT
            req_headers = {
                "User-Agent": effective_ua,
                "Referer": url,
            }
            if cookie_header:
                req_headers["Cookie"] = cookie_header

            page_html, final_url = self._fetch_page_html(
                url,
                headers=req_headers,
                timeout=timeout,
            )
            if not page_html:
                return None, custom_title, custom_thumb

            parsed_final = urllib.parse.urlparse(final_url)
            page_origin = f"{parsed_final.scheme}://{parsed_final.netloc}"

            # --- Turnstile / WAF Protected SPA Fail-Fast Guard ---
            # If site is protected by Cloudflare Turnstile or Encrypted Boot WAF and no valid clearance cookie was passed
            is_turnstile_protected = (
                "challenges.cloudflare.com/turnstile" in page_html
                or "cf-turnstile" in page_html
                or ('id="boot"' in page_html and "<video" not in page_html and "<source" not in page_html)
            )
            if is_turnstile_protected and "cf_clearance" not in (cookie_header or ""):
                logger.warning("Trang web yêu cầu xác thực Cloudflare Turnstile trên trình duyệt: %s", final_url)
                raise ResolverError(
                    "Trang web này yêu cầu xác thực Cloudflare Turnstile trên trình duyệt.\n"
                    "Vui lòng mở trang trên trình duyệt và bấm vào biểu tượng tiện ích FB Video Watcher để phát!"
                )

            # --- Extract Title & Thumbnail ---
            custom_title, custom_thumb = self._extract_metadata(page_html)

            # --- Engine G: SPA REST API & Tokenized Manifest Hunter ---
            spa_stream, spa_ref, spa_title, spa_thumb = self._probe_spa_api_manifest(
                page_html, final_url, max_height=max_height, timeout=timeout
            )
            if spa_stream:
                return spa_stream, spa_title or custom_title, spa_thumb or custom_thumb

            # --- Engine G2: SSR Hydration Payload Hunter (__NEXT_DATA__, __next_f, __NUXT__, Inertia) ---
            ssr_stream, ssr_ref = self._extract_ssr_hydration_media(page_html, final_url)
            if ssr_stream:
                proxied = self._route_proxy_if_needed(ssr_stream, ssr_ref or page_origin)
                return proxied, custom_title, custom_thumb

            # --- Engine G3: Universal CSR SPA Bundle & REST API Discovery ---
            bundle_stream, bundle_ref, bundle_title, bundle_thumb = self._probe_spa_bundle_api(
                page_html,
                final_url,
                cookie_file=cookie_file,
                cookie_header=cookie_header,
                user_agent=effective_ua,
                max_height=max_height,
                timeout=timeout,
            )
            if bundle_stream:
                proxied = self._route_proxy_if_needed(bundle_stream, bundle_ref or page_origin)
                return proxied, bundle_title or custom_title, bundle_thumb or custom_thumb

            # --- Engine A: Player Config Hunter ---
            stream_candidate, candidate_referer = self._hunt_player_configs(page_html, final_url, timeout=timeout)
            if stream_candidate:
                proxied = self._route_proxy_if_needed(stream_candidate, candidate_referer or page_origin)
                return proxied, custom_title, custom_thumb

            # --- Engine B: Cyberlocker & Host Embeds Resolver ---
            stream_candidate, candidate_referer = self._resolve_host_embeds(page_html, final_url, timeout=timeout)
            if stream_candidate:
                proxied = self._route_proxy_if_needed(stream_candidate, candidate_referer or page_origin)
                return proxied, custom_title, custom_thumb

            # --- Engine C: CMS Ajax Player Prober ---
            stream_candidate, candidate_referer = self._probe_ajax_player(page_html, final_url, timeout=timeout)
            if stream_candidate:
                proxied = self._route_proxy_if_needed(stream_candidate, candidate_referer or page_origin)
                return proxied, custom_title, custom_thumb

            # --- Engine D: Dean Edwards Packer Unpacker ---
            stream_candidate, candidate_referer = self._unpack_and_hunt(page_html, final_url)
            if stream_candidate:
                proxied = self._route_proxy_if_needed(stream_candidate, candidate_referer or page_origin)
                return proxied, custom_title, custom_thumb

            # --- Engine E: HTML5 / Direct Media Links ---
            stream_candidate, candidate_referer = self._extract_direct_media(page_html, final_url)
            if stream_candidate:
                proxied = self._route_proxy_if_needed(stream_candidate, candidate_referer or page_origin)
                return proxied, custom_title, custom_thumb

            # --- Engine F: Iterative Deep BFS Crawler (3 to 5 levels of nested embeds) ---
            stream_candidate, candidate_referer = self._crawl_and_extract_bfs(final_url, page_html, timeout=timeout)
            if stream_candidate:
                proxied = self._route_proxy_if_needed(stream_candidate, candidate_referer or page_origin)
                return proxied, custom_title, custom_thumb

            return None, custom_title, custom_thumb
        except ResolverError:
            raise
        except Exception as exc:
            logger.debug("Error in GenericWebExtractor.resolve_stream: %s", exc)
            return None, custom_title, custom_thumb
        finally:
            # Release raw page HTML string immediately
            if page_html is not None:
                del page_html
            gc.collect()

    # -------------------------------------------------------------------------
    # Internal Heuristic Engines
    # -------------------------------------------------------------------------

    def _probe_spa_api_manifest(
        self, html_text: str, base_url: str, max_height: int = 1080, timeout: int = 15
    ) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
        """
        Engine G: Universal SPA REST API & Tokenized Manifest Hunter.
        Detects Single Page Applications (React/Vue/Vite/Next) where HTML contains
        only a mount container (<div id="root">, <div id="app">) and extracts stream
        via REST API patterns with dynamic IP-family matching (IPv6/IPv4) and HLS fMP4 rewriting.
        """
        try:
            parsed = urllib.parse.urlparse(base_url)
            path = parsed.path

            # 1. Video ID extraction from URL patterns:
            # e.g., /video/219346, /watch/slug/5, /v/12345, /detail/999
            vid_match = re.search(r"/(?:video|watch|v|detail)/.*?(\d+)(?:/|$|\?)", path)
            if not vid_match:
                vid_match = re.search(r"[?&](?:v|video_id|vid|id)=(\d+)", parsed.query)
            if not vid_match:
                return None, None, None, None

            video_id = vid_match.group(1)
            api_origin = f"{parsed.scheme}://{parsed.netloc}"
            step_timeout = min(6.0, max(3.0, float(timeout)))

            # 2. Check for SPA Video Metadata API
            metadata_candidates = [
                f"{api_origin}/api/v1/videos/{video_id}",
                f"{api_origin}/api/v1/video/{video_id}",
                f"{api_origin}/api/videos/{video_id}",
            ]
            meta_data = None
            for meta_url in metadata_candidates:
                try:
                    status, body, _ = _request_ipv4(meta_url, headers={"Referer": base_url}, timeout=step_timeout)
                    if status == 200 and body:
                        meta_data = json.loads(body.decode("utf-8", errors="ignore"))
                        break
                except Exception:
                    continue

            title = None
            thumb = None
            if isinstance(meta_data, dict):
                translations = meta_data.get("title_translations") or {}
                title = translations.get("vi") or translations.get("en") or meta_data.get("title") or meta_data.get("name")
                for key in ("cover", "thumbnail", "poster", "cover_url", "image_url"):
                    val = meta_data.get(key)
                    if isinstance(val, str) and val.startswith("http"):
                        thumb = val
                        break
                if not thumb:
                    storage = meta_data.get("storage_base")
                    if isinstance(storage, str) and storage.startswith("http"):
                        thumb = f"{storage.rstrip('/')}/covers/{video_id}/640.jpg"

            # 3. Fetch Master Manifest
            manifest_candidates = [
                f"{api_origin}/api/v1/videos/{video_id}/manifest/master.m3u8",
                f"{api_origin}/api/v1/video/{video_id}/manifest/master.m3u8",
            ]
            master_m3u8 = None
            active_manifest_url = None
            for m_url in manifest_candidates:
                try:
                    status, body, _ = _request_ipv4(m_url, headers={"Referer": base_url}, timeout=step_timeout)
                    if status == 200 and b"#EXTM3U" in body:
                        master_m3u8 = body.decode("utf-8", errors="ignore")
                        active_manifest_url = m_url
                        break
                except Exception:
                    continue

            if not master_m3u8:
                return None, None, title, thumb

            lines = [l.strip() for l in master_m3u8.splitlines() if l.strip()]
            variant_files = [l for l in lines if not l.startswith("#") and ".m3u8" in l]
            if not variant_files:
                return None, None, title, thumb

            def _pick_variant(variants: List[str], cap_height: int) -> str:
                if cap_height and cap_height <= 480:
                    prefs = ["sv1", "360", "480", "sv2", "720", "sv3", "1080"]
                elif cap_height and cap_height <= 720:
                    prefs = ["sv2", "720", "sv1", "360", "sv3", "1080"]
                else:
                    prefs = ["sv3", "1080", "sv2", "720", "sv1", "360"]
                for pref in prefs:
                    found = next((v for v in variants if pref in v.lower()), None)
                    if found:
                        return found
                return variants[-1]

            def _extract_cdn_origin(m3u8_text: str) -> Optional[str]:
                for raw_l in m3u8_text.splitlines():
                    s_l = raw_l.strip()
                    if s_l.startswith("#EXT-X-MAP:URI="):
                        mm = re.search(r'#EXT-X-MAP:URI="(https?://[^"/]+)', s_l)
                        if mm:
                            return mm.group(1)
                    elif s_l.startswith(("http://", "https://")):
                        p_seg = urllib.parse.urlparse(s_l)
                        if p_seg.scheme and p_seg.netloc:
                            return f"{p_seg.scheme}://{p_seg.netloc}"
                return None

            # 4. Probe sub-manifest from api_origin first to dynamically discover the real CDN host
            #    and determine whether that CDN is IPv6-capable (Dual-Stack) or IPv4-only.
            probe_variant = _pick_variant(variant_files, max_height or 1080)
            probe_sub_url = urllib.parse.urljoin(active_manifest_url, probe_variant)
            probed_sub_text = None
            cdn_origin = None
            try:
                p_status, p_body, _ = _request_ipv4(probe_sub_url, headers={"Referer": base_url}, timeout=step_timeout)
                if p_status == 200 and b"#EXTM3U" in p_body:
                    probed_sub_text = p_body.decode("utf-8", errors="ignore")
                    cdn_origin = _extract_cdn_origin(probed_sub_text)
            except Exception:
                pass

            if not cdn_origin and isinstance(meta_data, dict):
                storage_str = meta_data.get("storage_base") or ""
                if isinstance(storage_str, str) and storage_str.startswith("http"):
                    p_stor = urllib.parse.urlparse(storage_str)
                    cdn_origin = f"{p_stor.scheme}://customers.{'.'.join(p_stor.netloc.split('.')[-2:])}"

            cdn_hostname = urllib.parse.urlparse(cdn_origin).hostname if cdn_origin else ""
            cdn_has_ipv6 = _host_supports_ipv6(cdn_hostname) if cdn_hostname else False

            # 5. Obtain CDN Access Token using the EXACT IP family VLC will use to reach cdn_hostname
            #    - Dual-Stack CDN (has AAAA records): query geo over OS default (matches VLC's IPv6/IPv4)
            #    - IPv4-only CDN (no AAAA records): force IPv4 so JWT IP matches VLC's IPv4 connection
            access_token = None
            geo_url = "https://files.iw01.xyz/edge/geo.js?json"
            if cdn_hostname and "." in cdn_hostname:
                root_dom = ".".join(cdn_hostname.split(".")[-2:])
                geo_url = f"https://files.{root_dom}/edge/geo.js?json"

            for attempt in range(2):
                try:
                    geo_status, geo_body = 0, b""
                    if cdn_has_ipv6:
                        try:
                            geo_status, geo_body, _ = _request_os_default(geo_url, timeout=step_timeout)
                        except Exception:
                            geo_status, geo_body, _ = _request_ipv4(geo_url, timeout=step_timeout)
                    else:
                        geo_status, geo_body, _ = _request_ipv4(geo_url, timeout=step_timeout)

                    if geo_status == 200 and geo_body:
                        geo_json = json.loads(geo_body.decode("utf-8", errors="ignore"))
                        token_v2 = geo_json.get("token_v2")
                        expires = geo_json.get("expires")
                        client_ip = geo_json.get("ip")
                        if token_v2 and expires and client_ip:
                            cdn_acc_url = (
                                f"{api_origin}/api/v1/videos/{video_id}/cdn-access"
                                f"?token_v2={urllib.parse.quote(str(token_v2))}"
                                f"&expires={urllib.parse.quote(str(expires))}"
                                f"&ip={urllib.parse.quote(str(client_ip))}"
                            )
                            if cdn_has_ipv6:
                                try:
                                    cdn_status, cdn_body, _ = _request_os_default(
                                        cdn_acc_url, headers={"Referer": base_url}, timeout=step_timeout
                                    )
                                except Exception:
                                    cdn_status, cdn_body, _ = _request_ipv4(
                                        cdn_acc_url, headers={"Referer": base_url}, timeout=step_timeout
                                    )
                            else:
                                cdn_status, cdn_body, _ = _request_ipv4(
                                    cdn_acc_url, headers={"Referer": base_url}, timeout=step_timeout
                                )
                            if cdn_status == 200 and cdn_body:
                                cdn_info = json.loads(cdn_body.decode("utf-8", errors="ignore"))
                                access_token = cdn_info.get("access_token")
                                if access_token:
                                    break
                except Exception as geo_exc:
                    logger.debug("Geo CDN token probe attempt %d failed: %s", attempt + 1, geo_exc)

            # 6. Respect JWT is_hot cap (non-hot videos cap smoothly at 720p to prevent cold-storage 1080p stalls)
            effective_max_height = max_height if (max_height and max_height > 0) else 1080
            if access_token:
                jwt_claims = _decode_jwt_payload(access_token)
                if jwt_claims.get("is_hot") is False:
                    effective_max_height = min(effective_max_height, 720)

            chosen_variant = _pick_variant(variant_files, effective_max_height)

            # 7. Fetch final sub-manifest (reuse probed_sub_text if same variant, else fetch from api_origin or CDN fallback)
            sub_m3u8_text = None
            sub_url = urllib.parse.urljoin(active_manifest_url, chosen_variant)
            if chosen_variant == probe_variant and probed_sub_text:
                sub_m3u8_text = probed_sub_text
            else:
                try:
                    sub_status, sub_body_bytes, _ = _request_ipv4(
                        sub_url, headers={"Referer": base_url}, timeout=step_timeout
                    )
                    if sub_status == 200 and b"#EXTM3U" in sub_body_bytes:
                        sub_m3u8_text = sub_body_bytes.decode("utf-8", errors="ignore")
                except Exception:
                    pass

            # Fallback to direct CDN manifest (with segment_path=hls) if api_origin returned 5xx (e.g. Cloudflare 530)
            if not sub_m3u8_text and access_token:
                fallback_host = cdn_origin or api_origin
                clean_variant = chosen_variant.split("?")[0]
                cdn_sub_url = (
                    f"{fallback_host}/api/v1/videos/{video_id}/manifest/{clean_variant}"
                    f"?access_token={access_token}&segment_path=hls"
                )
                try:
                    sub_status, sub_body_bytes, _ = _request_ipv4(
                        cdn_sub_url, headers={"Referer": base_url}, timeout=step_timeout
                    )
                    if sub_status == 200 and b"#EXTM3U" in sub_body_bytes:
                        sub_m3u8_text = sub_body_bytes.decode("utf-8", errors="ignore")
                        sub_url = cdn_sub_url
                except Exception:
                    pass

            if not sub_m3u8_text:
                return None, None, title, thumb

            # 8. HLS fMP4 Segment Rewrite (ensure absolute URLs & attach access_token to #EXT-X-MAP and segments)
            rewritten_lines = []
            for line in sub_m3u8_text.splitlines():
                line_str = line.strip()
                if not line_str:
                    continue
                if line_str.startswith("#EXT-X-MAP:URI="):
                    map_m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', line_str)
                    if map_m:
                        init_uri = map_m.group(1)
                        if not init_uri.startswith("http"):
                            init_uri = urllib.parse.urljoin(sub_url, init_uri)
                        if access_token and "access_token=" not in init_uri:
                            sep = "&" if "?" in init_uri else "?"
                            init_uri = f"{init_uri}{sep}access_token={access_token}"
                        rewritten_lines.append(f'#EXT-X-MAP:URI="{init_uri}"')
                    else:
                        rewritten_lines.append(line_str)
                elif not line_str.startswith("#"):
                    seg_uri = line_str
                    if not seg_uri.startswith("http"):
                        seg_uri = urllib.parse.urljoin(sub_url, seg_uri)
                    if access_token and "access_token=" not in seg_uri:
                        sep = "&" if "?" in seg_uri else "?"
                        seg_uri = f"{seg_uri}{sep}access_token={access_token}"
                    rewritten_lines.append(seg_uri)
                else:
                    rewritten_lines.append(line_str)

            # 9. Write to temporary HLS playlist file in %TEMP%\fbw_hls\
            temp_dir = Path(tempfile.gettempdir()) / "fbw_hls"
            temp_dir.mkdir(parents=True, exist_ok=True)
            _clean_old_temp_hls_files(temp_dir)

            safe_vid = re.sub(r"[^\w-]", "_", str(video_id))
            target_file = temp_dir / f"fbw_spa_{safe_vid}_{int(time.time())}.m3u8"
            target_file.write_text("\n".join(rewritten_lines), encoding="utf-8")

            local_stream_url = target_file.as_uri()
            return local_stream_url, base_url, title, thumb

        except Exception as exc:
            logger.debug("SPA API manifest probe failed: %s", exc)
            return None, None, None, None

    # -------------------------------------------------------------------------
    # Browser TLS Fallback + Universal SSR Hydration & CSR SPA REST Discovery
    # -------------------------------------------------------------------------

    @staticmethod
    def _fetch_page_html(
        url: str,
        headers: Dict[str, str],
        timeout: int = 15,
        max_bytes: int = 4 * 1024 * 1024,
    ) -> Tuple[Optional[str], str]:
        """Fetch page HTML via urllib with fail-soft curl_cffi TLS impersonation fallback on 403/503/SSL."""
        final_url = url
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, context=_SSL_CTX, timeout=timeout) as resp:
                try:
                    raw_geturl = resp.geturl()
                    if isinstance(raw_geturl, str) and raw_geturl.startswith("http"):
                        final_url = raw_geturl
                except Exception:
                    final_url = url
                body = resp.read(max_bytes)
                return body.decode("utf-8", errors="ignore"), final_url
        except (urllib.error.HTTPError, urllib.error.URLError, ssl.SSLError, OSError) as exc:
            http_code = getattr(exc, "code", None)
            should_retry_cffi = (
                http_code in (403, 503, 520, 521, 522, 525)
                or isinstance(exc, ssl.SSLError)
            )
            if not should_retry_cffi:
                raise
            try:
                from curl_cffi import requests as cffi_requests
                r = cffi_requests.get(
                    url,
                    headers=headers,
                    impersonate="chrome",
                    timeout=min(12, max(4, timeout)),
                    allow_redirects=True,
                )
                if r.status_code == 200 and r.content:
                    r_url = str(getattr(r, "url", "") or "")
                    if r_url.startswith("http"):
                        final_url = r_url
                    return r.content[:max_bytes].decode("utf-8", errors="ignore"), final_url
            except Exception as cffi_exc:
                logger.debug("curl_cffi HTML fallback failed for %s: %s", url, cffi_exc)
            raise

    @staticmethod
    def _extract_root_domain(host: str) -> str:
        """Return registrable root domain for same-site API origin validation (SSRF guard)."""
        h = (host or "").strip().lower().split(":")[0].rstrip(".")
        parts = [p for p in h.split(".") if p]
        if len(parts) <= 2:
            return h
        # Handle common 2-level public suffixes (e.g. .com.vn, .co.uk, .com.au)
        if len(parts[-1]) == 2 and parts[-2] in ("com", "net", "org", "co", "gov", "edu", "ac"):
            return ".".join(parts[-3:])
        return ".".join(parts[-2:])

    @classmethod
    def _is_same_site_origin(cls, candidate_url: str, page_host: str) -> bool:
        """Strictly ensure discovered API endpoints stay on the same registrable site (no SSRF)."""
        try:
            p = urllib.parse.urlparse(candidate_url)
            if p.scheme not in ("http", "https") or not p.hostname:
                return False
            cand_host = p.hostname.lower().rstrip(".")
            if cand_host in ("localhost", "127.0.0.1", "::1") or cand_host.endswith(".local"):
                return False
            root = cls._extract_root_domain(page_host)
            if not root or "." not in root:
                return False
            return cand_host == root or cand_host.endswith("." + root)
        except Exception:
            return False

    @staticmethod
    def _extract_stream_from_json_obj(obj: Any) -> Tuple[Optional[str], Optional[str]]:
        """
        Recursively walk a parsed JSON structure (iterative stack, zero recursion) to find
        playable stream URLs (HLS/MP4/DASH) or YouTube video references.
        Returns (stream_or_youtube_url, kind) where kind is 'direct' | 'youtube' | None.
        """
        preferred_keys = frozenset({
            "playbackurl", "streamurl", "stream_url", "videourl", "video_url",
            "hlsurl", "hls_url", "manifesturl", "manifest_url", "m3u8",
            "m3u8url", "m3u8_url", "mp4url", "mp4_url", "file", "src", "source",
            "play_url", "playurl", "media_url", "mediaurl", "url",
        })
        fallback_direct: Optional[str] = None
        youtube_candidate: Optional[str] = None
        stack: List[Any] = [obj]
        visited = 0
        while stack and visited < 1500:
            visited += 1
            node = stack.pop()
            if isinstance(node, dict):
                node_type = str(node.get("type") or node.get("sourceType") or "").lower()
                for k, v in node.items():
                    kl = str(k).lower()
                    if isinstance(v, str):
                        val = v.strip()
                        if not val:
                            continue
                        vl = val.lower()
                        # Check YouTube backup/source explicitly
                        if ("youtube.com/watch" in vl or "youtu.be/" in vl) and not youtube_candidate:
                            youtube_candidate = val
                            continue
                        if (
                            (
                                node_type == "youtube"
                                and kl in ("videoid", "video_id", "youtubeid", "youtube_id", "youtubevideoid", "youtube_video_id", "ytid", "yt_id", "id")
                            )
                            or ("youtube" in kl and "id" in kl)
                        ) and re.match(r"^[A-Za-z0-9_-]{11}$", val):
                            youtube_candidate = f"https://www.youtube.com/watch?v={val}"
                            continue
                        if not _is_valid_media_candidate(val):
                            continue
                        has_media_ext = any(ext in vl for ext in (".m3u8", ".mp4", ".mpd", ".webm", ".vl", "/manifest", "/hls/"))
                        if kl in preferred_keys and (has_media_ext or node_type in ("hls", "mp4", "dash", "r2_hls", "video")):
                            if ".m3u8" in vl or node_type in ("hls", "r2_hls"):
                                return val, "direct"
                            if fallback_direct is None:
                                fallback_direct = val
                        elif has_media_ext and fallback_direct is None:
                            if not any(bad in vl for bad in ("thumbnail", "poster", "cover", "avatar", "sprite", "preview.jpg")):
                                fallback_direct = val
                    elif isinstance(v, (dict, list)):
                        stack.append(v)
            elif isinstance(node, list):
                for item in reversed(node[:60]):
                    if isinstance(item, (dict, list)):
                        stack.append(item)
        if fallback_direct:
            return fallback_direct, "direct"
        if youtube_candidate:
            return youtube_candidate, "youtube"
        return None, None

    @staticmethod
    def _extract_entity_metadata_from_json(
        obj: Any,
    ) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
        """
        Extract (entity_id, resource_hint, rich_title, thumbnail_url) from a SPA watch/video JSON payload.
        Works across common REST shapes: {data: {episode, season, series}}, {video: {...}}, {id, title, ...}.
        """
        root = obj.get("data") if isinstance(obj, dict) and isinstance(obj.get("data"), dict) else obj
        if not isinstance(root, dict):
            return None, None, None, None

        entity_id: Optional[str] = None
        resource_hint: Optional[str] = None
        thumb: Optional[str] = None

        ep = root.get("episode") if isinstance(root.get("episode"), dict) else None
        vid_obj = root.get("video") if isinstance(root.get("video"), dict) else None
        series = root.get("series") if isinstance(root.get("series"), dict) else None
        season = root.get("season") if isinstance(root.get("season"), dict) else None

        if ep and ep.get("id") is not None:
            entity_id = str(ep["id"]).strip()
            resource_hint = "episodes"
        elif vid_obj and vid_obj.get("id") is not None:
            entity_id = str(vid_obj["id"]).strip()
            resource_hint = "videos"
        elif root.get("id") is not None:
            entity_id = str(root["id"]).strip()
            resource_hint = "episodes" if "episode" in str(root.keys()).lower() else "videos"

        # Compose clean human-readable title
        series_title = None
        if series:
            series_title = series.get("title") or series.get("name")
        ep_title = None
        ep_num = None
        if ep:
            ep_title = ep.get("title") or ep.get("name")
            ep_num = ep.get("episodeNumber") or ep.get("number")
        season_num = season.get("seasonNumber") if season else None

        title_parts: List[str] = []
        if isinstance(series_title, str) and series_title.strip():
            title_parts.append(series_title.strip())
        if season_num is not None:
            title_parts.append(f"Phần {season_num}")
        if ep_num is not None:
            title_parts.append(f"Tập {ep_num}")
        if isinstance(ep_title, str) and ep_title.strip() and ep_title.strip() not in ("FULL", series_title):
            if not title_parts or ep_title.strip().lower() not in " ".join(title_parts).lower():
                title_parts.append(ep_title.strip())

        if title_parts:
            rich_title: Optional[str] = " - ".join(title_parts)
        else:
            raw_t = (
                (vid_obj.get("title") if vid_obj else None)
                or root.get("title")
                or root.get("name")
            )
            rich_title = str(raw_t).strip() if isinstance(raw_t, str) and raw_t.strip() else None

        for container in (ep, vid_obj, series, root):
            if not isinstance(container, dict):
                continue
            for tk in ("thumbnail", "cover", "poster", "image", "cover_url", "thumbnail_url"):
                val = container.get(tk)
                if isinstance(val, str) and val.startswith("http"):
                    thumb = val
                    break
            if thumb:
                break

        return entity_id, resource_hint, rich_title, thumb

    def _extract_ssr_hydration_media(
        self,
        html_text: str,
        base_url: str,
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Engine G2: Universal SSR Hydration Payload Hunter.
        Inspects __NEXT_DATA__, Next.js App Router self.__next_f, __NUXT_DATA__, and
        Inertia data-page payloads for embedded playable media streams without executing JS.
        """
        if not html_text:
            return None, None

        parsed = urllib.parse.urlparse(base_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"

        # 1. JSON script blocks (__NEXT_DATA__, __NUXT_DATA__)
        for script_id in ("__NEXT_DATA__", "__NUXT_DATA__"):
            m = re.search(
                rf'<script[^>]+id=["\']{script_id}["\'][^>]*>(.*?)</script>',
                html_text,
                re.IGNORECASE | re.DOTALL,
            )
            if m:
                raw_json = m.group(1).strip()
                if raw_json and len(raw_json) <= 2 * 1024 * 1024:
                    try:
                        data = json.loads(raw_json)
                        stream, kind = self._extract_stream_from_json_obj(data)
                        del data
                        if stream and kind == "direct":
                            return stream, origin
                    except Exception:
                        pass

        # 2. Inertia.js data-page="{...}" attribute
        inertia_m = re.search(r'data-page="([^"]{20,})"', html_text)
        if inertia_m and len(inertia_m.group(1)) <= 1024 * 1024:
            try:
                data = json.loads(html.unescape(inertia_m.group(1)))
                stream, kind = self._extract_stream_from_json_obj(data)
                del data
                if stream and kind == "direct":
                    return stream, origin
            except Exception:
                pass

        # 3. Next.js App Router self.__next_f.push(...) escaped stream URLs
        if "__next_f" in html_text:
            for m in re.finditer(r'self\.__next_f\.push\(\[\d+\s*,\s*"(.*?)"\]\)', html_text, re.DOTALL):
                chunk = m.group(1)
                if ".m3u8" not in chunk and ".mp4" not in chunk and "playbackUrl" not in chunk:
                    continue
                unescaped = chunk.replace('\\"', '"').replace("\\/", "/").replace("\\u0026", "&")
                for um in re.finditer(
                    r'https?://[^\s"\'<>\\]+\.(?:m3u8|mp4)(?:\?[^\s"\'<>\\]*)?',
                    unescaped,
                    re.IGNORECASE,
                ):
                    cand = um.group(0)
                    if _is_valid_media_candidate(cand):
                        return cand, origin

        return None, None

    def _probe_spa_bundle_api(
        self,
        html_text: str,
        base_url: str,
        cookie_file: Optional[str] = None,
        cookie_header: str = "",
        user_agent: str = FAKE_USER_AGENT,
        max_height: int = 1080,
        timeout: int = 15,
    ) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
        """
        Engine G3: Universal CSR SPA Bundle & REST API Discovery Engine.
        Zero hardcoded domains: detects client-rendered SPA shells (Vite/React/Vue/Angular),
        discovers same-site REST API base URLs and watch/episode/playback route templates from
        inline scripts + the primary app JS bundle (<= 2 MB, immediately freed), and executes
        bounded 1-2 hop REST metadata -> playback resolution.
        """
        if not html_text:
            return None, None, None, None

        lower_html = html_text.lower()
        is_spa_shell = (
            '<div id="root"' in lower_html
            or '<div id="app"' in lower_html
            or '<div id="__next"' in lower_html
            or '<div id="__nuxt"' in lower_html
            or ('type="module"' in lower_html and "<video" not in lower_html and "<iframe" not in lower_html)
        )
        if not is_spa_shell:
            return None, None, None, None

        parsed = urllib.parse.urlparse(base_url)
        page_host = parsed.netloc.lower()
        page_origin = f"{parsed.scheme}://{parsed.netloc}"
        root_domain = self._extract_root_domain(page_host)
        step_timeout = min(6.0, max(3.0, float(timeout)))

        # Step 1: Extract normalized path segments from the page URL
        raw_parts = [urllib.parse.unquote(seg) for seg in parsed.path.split("/") if seg]
        leading_verbs = frozenset({
            "xem", "watch", "play", "view", "video", "videos", "movie", "movies",
            "film", "films", "phim", "xem-phim", "xem-video", "series", "episode",
            "episodes", "anime", "donghua", "drama", "detail", "v", "vi", "en",
        })
        trimmed_parts = list(raw_parts)
        while trimmed_parts and trimmed_parts[0].lower() in leading_verbs and len(trimmed_parts) > 1:
            trimmed_parts.pop(0)
        if not trimmed_parts:
            return None, None, None, None

        seg_num_re = re.compile(r"^(?:phan|season|tap|ep|episode|chuong|part|s|p)-?(\d+)$", re.IGNORECASE)
        norm_parts = [
            seg_num_re.sub(r"\1", seg) if seg_num_re.match(seg) else seg
            for seg in trimmed_parts
        ]

        # Step 2: Discover same-site API base URLs and REST templates from inline scripts + primary entry bundle
        api_bases: List[str] = []
        exact_arity_prefixes: List[str] = []
        other_watch_prefixes: List[str] = []
        playback_templates: List[Tuple[str, str]] = []  # (resource, action) e.g. ("episodes", "playback")
        target_arity = len(norm_parts)

        def _add_api_base(cand: str) -> None:
            clean = cand.strip().rstrip("/")
            if clean and clean not in api_bases and self._is_same_site_origin(clean, page_host):
                api_bases.append(clean)

        escaped_root = re.escape(root_domain)
        api_url_re = re.compile(
            rf'["\'](https?://(?:api\.|[a-z0-9-]+\.)?{escaped_root}(?:/(?:api(?:/v\d+)?|v\d+))?)["\']',
            re.IGNORECASE,
        )

        # Inspect inline scripts first (0 network cost)
        for m in api_url_re.finditer(html_text):
            u = m.group(1)
            if "/api" in u.lower() or "://api." in u.lower() or re.search(r"/v\d+$", u.lower()):
                _add_api_base(u)

        # Fetch at most 1 primary SPA entry JS bundle (e.g. /assets/index-*.js, /static/js/main.*.js)
        script_srcs = re.findall(r'<script[^>]+src=["\']([^"\']+\.js(?:\?[^"\']*)?)["\']', html_text, re.IGNORECASE)
        entry_bundle_url: Optional[str] = None
        for src in script_srcs:
            abs_src = urllib.parse.urljoin(base_url, src)
            if not self._is_same_site_origin(abs_src, page_host):
                continue
            sl = abs_src.lower()
            if any(skip in sl for skip in ("analytics", "beacon", "gtag", "ads", "cloudflareinsights")):
                continue
            if any(hint in sl for hint in ("/assets/index", "/assets/main", "/assets/app", "main.", "app.", "index.")):
                entry_bundle_url = abs_src
                break
            if entry_bundle_url is None:
                entry_bundle_url = abs_src

        js_text: Optional[str] = None
        if entry_bundle_url:
            try:
                js_req = urllib.request.Request(
                    entry_bundle_url,
                    headers={"User-Agent": user_agent, "Referer": base_url},
                )
                with urllib.request.urlopen(js_req, context=_SSL_CTX, timeout=step_timeout) as resp:
                    raw_js = resp.read(2 * 1024 * 1024)  # Strict 2 MB cap
                js_text = raw_js.decode("utf-8", errors="ignore")
                del raw_js
            except Exception as exc:
                logger.debug("SPA entry JS fetch skipped (%s): %s", entry_bundle_url, exc)

        if js_text:
            try:
                for m in api_url_re.finditer(js_text):
                    u = m.group(1)
                    if "/api" in u.lower() or "://api." in u.lower() or re.search(r"/v\d+$", u.lower()):
                        _add_api_base(u)

                if not api_bases:
                    for rel_m in re.finditer(r'["\'](/api(?:/v\d+)?)["\']', js_text, re.IGNORECASE):
                        _add_api_base(f"{page_origin}{rel_m.group(1)}")

                # Discover watch/entity multi-segment templates and match placeholder arity:
                # e.g. `/watch/${e}/${n}/${s}` or "GET /watch/*/*/*" -> prefix="watch", arity=3
                for m in re.finditer(
                    r'(?:`|["\']GET\s+)/([a-z0-9_-]+)((?:/(?:\$\{[^}]+\}|\*)){1,4})(?=[`"\'?&\s])',
                    js_text,
                    re.IGNORECASE,
                ):
                    prefix = m.group(1).lower()
                    arity = m.group(2).count("/")
                    if prefix in ("watch", "episodes", "episode", "videos", "video", "movies", "movie", "films", "film", "series", "stream", "play"):
                        if arity == target_arity:
                            if prefix not in exact_arity_prefixes:
                                exact_arity_prefixes.append(prefix)
                        elif prefix not in other_watch_prefixes:
                            other_watch_prefixes.append(prefix)

                # Discover playback/stream sub-endpoint templates: e.g. `/episodes/${...}/playback`
                for m in re.finditer(
                    r'(?:`|["\']GET\s+)/([a-z0-9_-]+)/(?:\$\{[^}]+\}|\*)/(playback|stream|streams|sources|source|play|video|manifest)\b',
                    js_text,
                    re.IGNORECASE,
                ):
                    pair = (m.group(1).lower(), m.group(2).lower())
                    if pair not in playback_templates:
                        playback_templates.append(pair)
            finally:
                del js_text
                gc.collect()

        # Zero-spray discipline: ONLY probe endpoints explicitly discovered in the SPA bundle!
        # Never brute-force speculative paths (avoids triggering WAF/404 IP rate-limits).
        watch_prefixes: List[str] = list(exact_arity_prefixes)
        if not watch_prefixes and other_watch_prefixes:
            watch_prefixes.append(other_watch_prefixes[0])

        if not api_bases or not watch_prefixes:
            return None, None, None, None

        def _fetch_api_json(api_url: str) -> Tuple[Optional[Any], Optional[str]]:
            """Return (parsed_json, hard_block_error_msg). Stops immediately on 403/429."""
            if not self._is_same_site_origin(api_url, page_host):
                return None, None
            hdrs = {
                "User-Agent": user_agent,
                "Accept": "application/json, */*",
                "Origin": page_origin,
                "Referer": f"{page_origin}/",
            }
            if cookie_header:
                hdrs["Cookie"] = cookie_header
            req = urllib.request.Request(api_url, headers=hdrs)
            try:
                with urllib.request.urlopen(req, context=_SSL_CTX, timeout=step_timeout) as resp:
                    if resp.status != 200:
                        return None, None
                    raw = resp.read(1 * 1024 * 1024)  # Strict 1 MB JSON cap
                data = json.loads(raw.decode("utf-8", errors="ignore"))
                del raw
                return data, None
            except urllib.error.HTTPError as http_exc:
                code = getattr(http_exc, "code", 0)
                if code in (403, 429):
                    err_msg = ""
                    try:
                        err_raw = http_exc.read(4096).decode("utf-8", errors="ignore")
                        err_json = json.loads(err_raw)
                        if isinstance(err_json, dict):
                            err_obj = err_json.get("error")
                            if isinstance(err_obj, dict) and err_obj.get("message"):
                                err_msg = str(err_obj["message"]).strip()
                            elif isinstance(err_json.get("message"), str):
                                err_msg = err_json["message"].strip()
                    except Exception:
                        pass
                    if err_msg:
                        return None, f"Máy chủ nguồn video từ chối truy cập (HTTP {code}): {err_msg}"
                    return None, f"Máy chủ nguồn video đang giới hạn truy cập (HTTP {code})."
                return None, None
            except Exception:
                return None, None

        # Step 3: Hop 1 — Resolve page route segments -> entity JSON (strictly bounded, zero-404)
        segment_variants: List[List[str]] = [norm_parts]
        if trimmed_parts != norm_parts:
            segment_variants.append(trimmed_parts)

        hop1_data: Optional[Any] = None
        active_api_base: Optional[str] = None
        hop1_attempts = 0
        for api_base in api_bases[:2]:
            for prefix in watch_prefixes[:2]:
                for segs in segment_variants:
                    if hop1_attempts >= 3:
                        break
                    hop1_attempts += 1
                    encoded_path = "/".join(urllib.parse.quote(s, safe="") for s in segs)
                    candidate_url = f"{api_base}/{prefix}/{encoded_path}"
                    data, block_err = _fetch_api_json(candidate_url)
                    if block_err:
                        raise ResolverError(block_err)
                    if isinstance(data, dict) and data:
                        hop1_data = data
                        active_api_base = api_base
                        break
                if hop1_data is not None:
                    break
            if hop1_data is not None:
                break

        if hop1_data is None or active_api_base is None:
            return None, None, None, None

        title: Optional[str] = None
        thumb: Optional[str] = None
        try:
            entity_id, resource_hint, title, thumb = self._extract_entity_metadata_from_json(hop1_data)

            # Check if Hop 1 already contains a direct stream URL
            direct_url, kind = self._extract_stream_from_json_obj(hop1_data)
            if direct_url and kind == "direct":
                return direct_url, page_origin, title, thumb
        finally:
            del hop1_data

        # Step 4: Hop 2 — Resolve entity_id -> explicitly discovered playback/stream sub-endpoint
        if not entity_id:
            return None, None, title, thumb

        hop2_pairs: List[Tuple[str, str]] = list(playback_templates)
        if not hop2_pairs and resource_hint:
            hop2_pairs.append((resource_hint, "playback"))

        encoded_id = urllib.parse.quote(entity_id, safe="")
        last_yt_error: Optional[str] = None
        for res_name, action in hop2_pairs[:2]:
            pb_url = f"{active_api_base}/{res_name}/{encoded_id}/{action}"
            pb_data, block_err = _fetch_api_json(pb_url)
            if block_err:
                raise ResolverError(block_err)
            if not isinstance(pb_data, dict):
                continue
            has_backup = False
            try:
                inner_pb = pb_data.get("data") if isinstance(pb_data.get("data"), dict) else pb_data
                if isinstance(inner_pb, dict):
                    has_backup = bool(inner_pb.get("backup"))
                stream_url, kind = self._extract_stream_from_json_obj(pb_data)
            finally:
                del pb_data

            if stream_url and kind == "direct":
                logger.info("SPA Bundle API resolved direct stream via %s", pb_url)
                return stream_url, page_origin, title, thumb
            if stream_url and kind == "youtube":
                try:
                    from main.extractors.youtube import YouTubeExtractor
                    yt_res = YouTubeExtractor().extract(
                        stream_url,
                        cookie_file=cookie_file,
                        max_height=max_height,
                        timeout=timeout,
                    )
                    if yt_res and yt_res.stream_url:
                        return yt_res.stream_url, None, title or yt_res.title, thumb or yt_res.thumbnail
                except Exception as yt_exc:
                    last_yt_error = str(yt_exc).strip()
                    logger.debug("SPA YouTube-backed playback delegation failed: %s", yt_exc)
                    # If the site advertises a backup stream and user provided auth cookies, try once
                    if has_backup and cookie_header:
                        b_data, _b_err = _fetch_api_json(f"{pb_url}?source=r2")
                        if isinstance(b_data, dict):
                            try:
                                b_stream, b_kind = self._extract_stream_from_json_obj(b_data)
                            finally:
                                del b_data
                            if b_stream and b_kind == "direct":
                                logger.info("SPA Bundle API resolved backup stream via %s?source=r2", pb_url)
                                return b_stream, page_origin, title, thumb

        if last_yt_error:
            backup_hint = (
                " (nguồn dự phòng của trang yêu cầu tài khoản đăng nhập/VIP)."
                if has_backup
                else "."
            )
            raise ResolverError(
                f"Video gốc trên YouTube không khả dụng hoặc đã bị chặn bản quyền{backup_hint}\n"
                f"Chi tiết: {last_yt_error}"
            )

        gc.collect()
        return None, None, title, thumb


    def _extract_metadata(self, html_text: str) -> Tuple[Optional[str], Optional[str]]:
        """Extract clean video title and thumbnail URL from HTML."""
        title = None
        thumb = None

        if not html_text:
            return None, None

        # 1. Title
        vt_m = re.search(r"video_title:\s*['\"]([^'\"]+)['\"]", html_text)
        if vt_m:
            title = html.unescape(vt_m.group(1)).strip()
        else:
            title_m = re.search(r"<title>(.*?)</title>", html_text, re.IGNORECASE)
            if title_m:
                raw_title = html.unescape(title_m.group(1)).strip()
                # Clean standard web branding suffixes (e.g. " - Site.com", " | Brand Name", " - Watch Online")
                cleaned = re.sub(
                    r"\s*[-–|•]\s*([a-zA-Z0-9.-]+\.[a-zA-Z]{2,}|[a-zA-Z0-9\s\u00C0-\u1EF9]{2,25})$",
                    "",
                    raw_title,
                    flags=re.IGNORECASE,
                ).strip()
                title = cleaned or raw_title

        # 2. Thumbnail
        vp_m = re.search(r"preview_url:\s*['\"]([^'\"]+)['\"]", html_text)
        if vp_m:
            thumb = html.unescape(vp_m.group(1)).strip()
        else:
            thumb_m = re.search(
                r'property=["\']og:image["\']\s+content=["\']([^"\']+)["\']',
                html_text,
                re.IGNORECASE,
            )
            if not thumb_m:
                thumb_m = re.search(
                    r'content=["\']([^"\']+)["\']\s+property=["\']og:image["\']',
                    html_text,
                    re.IGNORECASE,
                )
            if not thumb_m:
                thumb_m = re.search(
                    r'name=["\']twitter:image["\']\s+content=["\']([^"\']+)["\']',
                    html_text,
                    re.IGNORECASE,
                )
            if thumb_m:
                thumb = html.unescape(thumb_m.group(1)).strip()

        return title, thumb

    def _hunt_player_configs(
        self, html_text: str, base_url: str, timeout: int = 8
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Hunt for player config objects in JavaScript (videoData, __SRC, SVN, KVS flashvars, JSON-LD).
        """
        if not html_text:
            return None, None

        parsed_base = urllib.parse.urlparse(base_url)
        origin = f"{parsed_base.scheme}://{parsed_base.netloc}"

        # 1. window.videoData = {...}
        vd_m = re.search(r'window\.videoData\s*=\s*(\{.*?\});', html_text, re.DOTALL)
        if vd_m:
            try:
                vd = json.loads(vd_m.group(1))
                if "sources" in vd and vd["sources"]:
                    f = vd["sources"][0].get("file") or vd["sources"][0].get("src")
                    if f:
                        return urllib.parse.urljoin(base_url, f), origin
                elif "id" in vd and "domain" in vd:
                    cfg_url = f"{origin}/videos/{vd['id']}/config?d={vd['domain']}"
                    cfg_req = urllib.request.Request(
                        cfg_url,
                        data=b"{}",
                        headers={
                            "User-Agent": FAKE_USER_AGENT,
                            "Referer": base_url,
                            "Origin": origin,
                            "Content-Type": "application/json",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(cfg_req, context=_SSL_CTX, timeout=timeout) as cfg_resp:
                        cfg_data = json.loads(cfg_resp.read().decode("utf-8"))
                        if "sources" in cfg_data and cfg_data["sources"]:
                            f = cfg_data["sources"][0].get("file") or cfg_data["sources"][0].get("src")
                            if f:
                                return urllib.parse.urljoin(base_url, f), origin
            except Exception:
                pass

        # 2. window.__SRC = [...]
        src_m = re.search(r'window\.__SRC\s*=\s*(\[.*?\]);', html_text, re.DOTALL)
        if src_m:
            try:
                src_list = json.loads(src_m.group(1))
                for item in src_list:
                    f = item.get("file") or item.get("src")
                    if f:
                        return urllib.parse.urljoin(base_url, f), origin
            except Exception:
                pass

        # 3. window.SVN_HLS_PLAYER_DATA = {...}
        svn_m = re.search(r'window\.SVN_HLS_PLAYER_DATA\s*=\s*(\{.*?\});', html_text, re.DOTALL)
        if svn_m:
            try:
                player_data = json.loads(svn_m.group(1))
                sources = player_data.get("sources", [])
                if sources and sources[0].get("src"):
                    return urllib.parse.urljoin(base_url, sources[0]["src"]), origin
            except Exception:
                pass

        # 4. Schema.org VideoObject / itemprop="contentUrl"
        cu_patterns = [
            r'itemprop=["\']contentUrl["\']\s+content=["\']([^"\']+)["\']',
            r'content=["\']([^"\']+)["\']\s+itemprop=["\']contentUrl["\']',
            r'"contentUrl"\s*:\s*"([^"]+)"',
        ]
        for pat in cu_patterns:
            for cu_m in re.finditer(pat, html_text, re.IGNORECASE):
                raw_cand = html.unescape(cu_m.group(1)).replace(r"\/", "/")
                media_url = urllib.parse.urljoin(base_url, raw_cand)
                if _is_valid_media_candidate(media_url):
                    cand_lower = media_url.lower()
                    if (
                        any(ext in cand_lower for ext in (".m3u8", ".mp4", ".mpd", ".webm", ".avi", ".mkv", ".ts", ".vl"))
                        or any(kw in cand_lower for kw in ("/master", "/playlist", "/quality", "/stream", "/video", "/hls/", "/manifest", "videoplayback"))
                    ):
                        return media_url, origin

        # 5. Flashvars / KVS player patterns (video_alt_url, video_url)
        for key in ["video_alt_url4", "video_alt_url3", "video_alt_url2", "video_alt_url", "video_url"]:
            m = re.search(rf"{key}:\s*['\"]([^'\"]+)['\"]", html_text)
            if m:
                val = m.group(1).replace(r"\/", "/")
                if (
                    val
                    and not any(bad in val.lower() for bad in ["login", "redirect", "signup"])
                    and any(good in val.lower() for good in ["/get_file/", ".mp4", ".m3u8", ".vl"])
                ):
                    cand_u = urllib.parse.urljoin(base_url, val)
                    if _is_valid_media_candidate(cand_u):
                        return cand_u, origin

        # 6. JWPlayer / VideoJS object.sources = [{ "file": "..." }] or sources: [{ file: "..." }]
        jw_sources = re.findall(
            r'(?:object\.sources|sources)\s*=\s*\[\s*\{[^}]*["\']file["\']\s*:\s*["\']([^"\']+)["\']',
            html_text,
            re.IGNORECASE,
        )
        for s in jw_sources:
            cand_u = urllib.parse.urljoin(base_url, s)
            if _is_valid_media_candidate(cand_u):
                return cand_u, origin

        return None, None

    def _resolve_host_embeds(
        self, html_text: str, base_url: str, timeout: int = 8
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Resolve cyberlocker and video player iframe / button embeds
        (vcast, streamforester, wogplayer, dood, streamtape, filemoon, etc.).
        """
        if not html_text:
            return None, None

        # 1. Check direct video ID / embed master manifest across any host
        vid_m = re.search(r'(https?://[^"\'\s<>]*/videos/[a-f0-9]{24})', html_text)
        if vid_m:
            base_vid_url = vid_m.group(1)
            parsed_v = urllib.parse.urlparse(base_vid_url)
            v_origin = f"{parsed_v.scheme}://{parsed_v.netloc}/"
            test_url = f"{base_vid_url}/master.m3u8"
            try:
                t_req = urllib.request.Request(
                    test_url,
                    headers={"User-Agent": FAKE_USER_AGENT, "Referer": v_origin},
                )
                with urllib.request.urlopen(t_req, context=_SSL_CTX, timeout=5) as t_resp:
                    if t_resp.status == 200:
                        return test_url, v_origin
            except Exception:
                pass

        # 2. Extract embed candidates from data-source, data-src, or iframe
        raw_candidates = re.findall(
            r'(?:data-source|data-src|data-video)=["\']([^"\']+)["\']|<iframe[^>]+src=["\']([^"\']+)["\']',
            html_text,
            re.IGNORECASE,
        )
        sources: List[str] = []
        for c1, c2 in raw_candidates:
            c = (c1 or c2).strip()
            if c and not c.startswith("javascript:") and not c.startswith("about:"):
                full_src = urllib.parse.urljoin(base_url, html.unescape(c).replace(r"\/", "/"))
                if full_src not in sources:
                    sources.append(full_src)

        for src in sources[:5]:  # Bound search to first 5 embeds to prevent runaway network queries
            found_url, found_ref = self._resolve_single_embed(src, referer=base_url, timeout=timeout)
            if found_url:
                return found_url, found_ref

        return None, None

    def _extract_google_cwiz_stream(
        self, blogger_url: str, referer: Optional[str] = None, timeout: int = 8
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Decode Google Blogger c-wiz RPC array (data-p="%.@....") to extract direct GoogleVideo MP4 stream.
        Handles unescaped streamingData JSON blocks, Google RPC format arrays, and direct videoplayback links.
        """
        if not blogger_url or "blogger.com" not in blogger_url:
            return None, None

        b_html = None
        try:
            req_headers = {"User-Agent": FAKE_USER_AGENT}
            if referer:
                req_headers["Referer"] = referer
            req = urllib.request.Request(blogger_url, headers=req_headers)
            with urllib.request.urlopen(req, context=_SSL_CTX, timeout=timeout) as resp:
                b_html = resp.read().decode("utf-8", errors="ignore")

            # 1. Look for unescaped streamingData JSON
            unescaped = html.unescape(b_html)
            sd_match = re.search(r'"streamingData"\s*:\s*(\{.*?\})\s*[,}]', unescaped)
            if sd_match:
                try:
                    sd = json.loads(sd_match.group(1))
                    formats = sd.get("formats", [])
                    if formats:
                        best = sorted(formats, key=lambda f: f.get("height", 0) or 0, reverse=True)[0]
                        stream_url = best.get("url")
                        if stream_url:
                            stream_url = stream_url.replace(r"\u003d", "=").replace(r"\u0026", "&")
                            return stream_url, referer
                except Exception:
                    pass

            # 2. Look for c-wiz data-p attribute
            cwiz_m = re.search(r'<c-wiz[^>]+data-p=["\']([^"\']+)["\']', b_html)
            if cwiz_m:
                raw_p = html.unescape(cwiz_m.group(1))
                if "streamingData" in raw_p and raw_p.startswith("%.@."):
                    try:
                        parsed = json.loads("[" + raw_p[4:])
                        for item in parsed:
                            if isinstance(item, str) and "streamingData" in item:
                                sd = json.loads(item)
                                formats = sd.get("streamingData", {}).get("formats", [])
                                if formats:
                                    best = sorted(formats, key=lambda f: f.get("height", 0) or 0, reverse=True)[0]
                                    stream_url = best.get("url")
                                    if stream_url:
                                        stream_url = stream_url.replace(r"\u003d", "=").replace(r"\u0026", "&")
                                        return stream_url, referer
                    except Exception:
                        pass

                if raw_p.startswith("%.@."):
                    try:
                        parsed = json.loads("[" + raw_p[4:])
                        for item in parsed:
                            if isinstance(item, list):
                                cands = [
                                    sub[0].replace(r"\u003d", "=").replace(r"\u0026", "&")
                                    for sub in item
                                    if isinstance(sub, list) and sub and isinstance(sub[0], str) and "googlevideo.com" in sub[0]
                                ]
                                if cands:
                                    return cands[-1], referer
                    except Exception:
                        pass

            # 3. Direct scan for googlevideo.com links
            gv_links = re.findall(r'https?://[a-zA-Z0-9.-]+\.googlevideo\.com/videoplayback[^\s"\'<>]*', unescaped)
            if gv_links:
                clean_gv = gv_links[0].replace(r"\u003d", "=").replace(r"\u0026", "&")
                return clean_gv, referer

            return None, None
        except Exception as exc:
            logger.debug("Failed to extract Google Blogger c-wiz stream: %s", exc)
            return None, None
        finally:
            if b_html is not None:
                del b_html
            gc.collect()

    def _resolve_single_embed(
        self,
        embed_url: str,
        referer: Optional[str] = None,
        timeout: int = 8,
        html_text: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Resolve a single video player embed URL (iframe or player page).
        Recursively checks player configs, deobfuscated scripts, direct media, and multi-tier embed APIs.
        """
        if not embed_url or not embed_url.startswith("http"):
            return None, None

        parsed = urllib.parse.urlparse(embed_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"

        # Fast check: direct cyberlocker master manifest across any host
        vm = re.search(r'(https?://[^"\'\s<>]*/videos/[a-f0-9]{24})', embed_url)
        if vm:
            base_vid_url = vm.group(1)
            test_url = f"{base_vid_url}/master.m3u8"
            try:
                t_req = urllib.request.Request(
                    test_url,
                    headers={"User-Agent": FAKE_USER_AGENT, "Referer": f"{origin}/"},
                )
                with urllib.request.urlopen(t_req, context=_SSL_CTX, timeout=3) as t_resp:
                    if t_resp.status == 200:
                        return test_url, f"{origin}/"
            except Exception:
                pass

        # If embed_url is direct Blogger URL
        if "blogger.com" in embed_url:
            return self._extract_google_cwiz_stream(embed_url, referer=referer or origin, timeout=timeout)

        em_html = None
        em_final_url = embed_url
        try:
            if html_text is not None:
                em_html = html_text
            else:
                em_req = urllib.request.Request(
                    embed_url,
                    headers={"User-Agent": FAKE_USER_AGENT, "Referer": referer or embed_url},
                )
                with urllib.request.urlopen(em_req, context=_SSL_CTX, timeout=timeout) as em_resp:
                    em_html = em_resp.read().decode("utf-8", errors="ignore")
                    em_final_url = em_resp.geturl() or embed_url

            # 1. Player configs inside embed page
            found_url, found_ref = self._hunt_player_configs(em_html, em_final_url, timeout=timeout)
            if found_url:
                if "blogger.com" in found_url:
                    cw_url, cw_ref = self._extract_google_cwiz_stream(found_url, referer=found_ref or origin, timeout=timeout)
                    if cw_url:
                        return cw_url, cw_ref
                return found_url, found_ref or origin

            # 2. Packed scripts
            found_url, found_ref = self._unpack_and_hunt(em_html, em_final_url)
            if found_url:
                return found_url, found_ref or origin

            # 3. Direct HTML5 media
            found_url, found_ref = self._extract_direct_media(em_html, em_final_url)
            if found_url:
                return found_url, found_ref or origin

            # 4. Multi-tier Embed API (e.g. window.videoId + /api/get-video, /api/player, etc.)
            em_vid_m = (
                re.search(r'(?:window\.)?videoId\s*=\s*["\']([^"\']+)["\']', em_html)
                or re.search(r'/(?:embed|player|v|f|video)/([a-zA-Z0-9_-]{10,})', embed_url)
            )
            em_vid = em_vid_m.group(1) if em_vid_m else None

            api_endpoints = []
            for m in re.finditer(r'["\'](/api/[a-zA-Z0-9_.-]+)["\']', em_html):
                api_endpoints.append(m.group(1))

            if not api_endpoints:
                for s_src in re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', em_html):
                    if any(k in s_src.lower() for k in ["main", "player", "app", "video"]):
                        js_url = urllib.parse.urljoin(embed_url, s_src)
                        try:
                            j_req = urllib.request.Request(js_url, headers={"User-Agent": FAKE_USER_AGENT, "Referer": embed_url})
                            with urllib.request.urlopen(j_req, context=_SSL_CTX, timeout=4) as j_r:
                                js_text = j_r.read().decode("utf-8", errors="ignore")
                            for m in re.finditer(r'["\'](/api/[a-zA-Z0-9_.-]+)["\']', js_text):
                                if m.group(1) not in api_endpoints:
                                    api_endpoints.append(m.group(1))
                        except Exception:
                            pass

            if not api_endpoints:
                api_endpoints = ["/api/get-video", "/api/player", "/api/source"]

            if em_vid:
                for api_path in api_endpoints:
                    api_url = urllib.parse.urljoin(embed_url, f"{api_path}?id={em_vid}")
                    try:
                        api_req = urllib.request.Request(api_url, headers={"User-Agent": FAKE_USER_AGENT, "Referer": embed_url})
                        with urllib.request.urlopen(api_req, context=_SSL_CTX, timeout=timeout) as r:
                            api_data = json.loads(r.read().decode("utf-8", errors="ignore"))
                        target = api_data.get("url") or api_data.get("src") or api_data.get("video")
                        if target:
                            if "blogger.com" in target:
                                cw_url, cw_ref = self._extract_google_cwiz_stream(target, referer=embed_url, timeout=timeout)
                                if cw_url:
                                    return cw_url, cw_ref
                            elif any(ext in target.lower() for ext in [".m3u8", ".mp4", ".vl"]):
                                return target, origin
                    except Exception:
                        continue

            return None, None
        except Exception as exc:
            logger.debug("Failed to resolve single embed %s: %s", embed_url, exc)
            return None, None
        finally:
            if em_html is not None and html_text is None:
                del em_html
            gc.collect()

    def _probe_ajax_player(
        self, html_text: str, base_url: str, timeout: int = 8
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Probe CMS dynamic ajax endpoints (e.g. /get.video.php, /ajax.php, /api/player)
        using placeholder attributes (data-movie, data-video, data-id) and script AST parameters.
        """
        if not html_text:
            return None, None

        parsed = urllib.parse.urlparse(base_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"

        # 1. Detect dynamic AJAX endpoint in inline script or external bundles
        endpoint_patterns = [
            r'(?:urlVideo|url_video|ajax_url|player_url|endpoint)\s*[:=]\s*["\']([^"\']*(?:/api/|\.php|player|video)[^"\']*)["\']',
            r'\$\.(?:ajax|post|get)\s*\(\s*(?:(?:window\.)?location\.origin\s*\+\s*)?["\']([^"\']*(?:/api/|\.php|player|video)[^"\']*)["\']',
            r'\$\.ajax\s*\(\s*\{[^}]*?url\s*:\s*(?:(?:window\.)?location\.origin\s*\+\s*)?["\']([^"\']*(?:/api/|\.php|player|video)[^"\']*)["\']',
        ]
        ajax_path = None
        for pat in endpoint_patterns:
            m = re.search(pat, html_text)
            if m:
                ajax_path = m.group(1)
                break

        # If not found in inline HTML, scan external linked scripts (main*.js, player*.js, app*.js, video*.js, media*.js)
        if not ajax_path:
            script_srcs = re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
            candidate_scripts = [
                s for s in script_srcs
                if any(kw in s.lower() for kw in ("main", "player", "app", "video", "media", "embed"))
            ]
            for s_src in candidate_scripts[:4]:
                full_js_url = urllib.parse.urljoin(base_url, s_src)
                try:
                    js_req = urllib.request.Request(full_js_url, headers={"User-Agent": FAKE_USER_AGENT, "Referer": base_url})
                    with urllib.request.urlopen(js_req, context=_SSL_CTX, timeout=3) as js_resp:
                        js_text = js_resp.read().decode("utf-8", errors="ignore")
                    for pat in endpoint_patterns:
                        m = re.search(pat, js_text)
                        if m:
                            ajax_path = m.group(1)
                            break
                    del js_text
                    gc.collect()
                    if ajax_path:
                        break
                except Exception:
                    pass

        ajax_url = urllib.parse.urljoin(base_url, ajax_path) if ajax_path else f"{origin}/ajax.php"

        # 2. Extract candidate video elements / buttons / CMS identifiers
        cand_elements = []
        for m in re.finditer(
            r'<[a-zA-Z0-9]+[^>]+(?:data-video-id|data-movie|data-video|data-post-id|data-pid|data-vid|data-id)=["\']([^"\']+)["\'][^>]*>',
            html_text,
        ):
            tag = m.group(0)
            vid_val = m.group(1).strip()
            type_m = re.search(r'data-type=["\']([^"\']+)["\']', tag)
            type_val = type_m.group(1).strip() if type_m else "1"
            if vid_val and (vid_val, type_val) not in cand_elements:
                cand_elements.append((vid_val, type_val))

        # Check for server-id buttons / attributes
        server_ids = []
        for m in re.finditer(r'data-server(?:-id)?=["\'](\d+)["\']', html_text):
            s_val = int(m.group(1))
            if s_val not in server_ids:
                server_ids.append(s_val)
        if not server_ids:
            server_ids = [1]

        # Fallback to single ID if no list found
        if not cand_elements:
            m_vid = (
                re.search(r'data-(?:video-)?id=["\'](\d+)["\']', html_text)
                or re.search(r'var\s+vid\s*=\s*(\d+)', html_text)
                or re.search(r"/(\d+)/?$", base_url)
            )
            if m_vid:
                cand_elements.append((m_vid.group(1), "1"))

        if not cand_elements:
            return None, None

        # Dynamically discover any custom CMS server flags from page scripts or host prefix
        cms_flags: Dict[str, Any] = {}
        for m_flag in re.finditer(r'["\']?([a-zA-Z0-9_]+_server)["\']?\s*:\s*1', html_text):
            cms_flags[m_flag.group(1)] = 1
        domain_prefix = parsed.netloc.split(".")[0].replace("-", "_")
        if domain_prefix:
            cms_flags[f"{domain_prefix}_server"] = 1

        # Check script for param names in data payload
        has_movie_id_param = bool(re.search(r'movie_id\s*=', html_text))

        # Probe candidates (bound to at most 4 candidates to keep latency < 3.5s)
        fallback_embed_candidate: Optional[Tuple[str, str]] = None
        for idx, (vid_val, type_val) in enumerate(cand_elements[:4], 1):
            payloads = []
            if has_movie_id_param or not vid_val.isdigit():
                payloads.append({
                    "movie_id": vid_val,
                    "type": type_val,
                    "index": idx,
                })
                payloads.append({
                    "movie": vid_val,
                    "type": type_val,
                })

            for s_id in server_ids[:3]:
                payloads.append({
                    "id": vid_val,
                    "server": s_id,
                    **cms_flags,
                })

            for payload in payloads:
                try:
                    post_data = urllib.parse.urlencode(payload).encode("utf-8")
                    ajax_req = urllib.request.Request(
                        ajax_url,
                        data=post_data,
                        headers={
                            "User-Agent": FAKE_USER_AGENT,
                            "Referer": base_url,
                            "X-Requested-With": "XMLHttpRequest",
                            "Origin": origin,
                            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                        },
                    )
                    with urllib.request.urlopen(ajax_req, context=_SSL_CTX, timeout=timeout) as ajax_resp:
                        raw_resp = ajax_resp.read().decode("utf-8", errors="ignore")

                    # If response is JSON, extract player field
                    resp_html = raw_resp
                    try:
                        j_data = json.loads(raw_resp)
                        if isinstance(j_data, dict):
                            # Unwrap nested "data" dict if present: {"status": "success", "data": {...}}
                            data_obj = j_data.get("data") if isinstance(j_data.get("data"), dict) else j_data
                            resp_html = data_obj.get("player", "") or data_obj.get("html", "") or raw_resp

                            # Check direct source / url / video / file
                            direct_u = (
                                data_obj.get("source") or data_obj.get("url")
                                or data_obj.get("src") or data_obj.get("video")
                                or data_obj.get("file")
                            )
                            if direct_u and isinstance(direct_u, str):
                                direct_u = html.unescape(direct_u).replace(r"\/", "/")
                                if data_obj.get("type") == "iframe" or "/player/" in direct_u or "/embed/" in direct_u:
                                    found_url, found_ref = self._resolve_single_embed(direct_u, referer=base_url, timeout=timeout)
                                    if found_url:
                                        return found_url, found_ref or origin
                                    if not fallback_embed_candidate:
                                        fallback_embed_candidate = (direct_u, origin)
                                elif "blogger.com" in direct_u:
                                    cw_url, cw_ref = self._extract_google_cwiz_stream(direct_u, referer=base_url, timeout=timeout)
                                    if cw_url:
                                        return cw_url, cw_ref
                                elif any(ext in direct_u.lower() for ext in [".m3u8", ".mp4", ".vl"]):
                                    return direct_u, origin
                    except Exception:
                        pass

                    # Extract iframe from response
                    iframe_m = re.search(r'<iframe[^>]+src=["\']([^"\']+)["\']', resp_html)
                    if iframe_m:
                        embed_url = urllib.parse.urljoin(base_url, iframe_m.group(1).replace(r"\/", "/"))
                        found_url, found_ref = self._resolve_single_embed(embed_url, referer=base_url, timeout=timeout)
                        if found_url:
                            return found_url, found_ref or origin
                        # If single embed didn't resolve stream immediately, save as fallback candidate and keep trying next
                        if not fallback_embed_candidate:
                            fallback_embed_candidate = (embed_url, origin)
                        continue

                    # If response contains direct script / player config
                    found_url, found_ref = self._hunt_player_configs(resp_html, base_url, timeout=timeout)
                    if found_url:
                        return found_url, found_ref or origin

                    found_url, found_ref = self._extract_direct_media(resp_html, base_url)
                    if found_url:
                        return found_url, found_ref or origin
                except Exception:
                    continue

        if fallback_embed_candidate:
            return fallback_embed_candidate

        return None, None

    def _extract_embed_candidates(self, html_text: str, base_url: str) -> List[str]:
        """
        Extract and prioritize candidate embed / player URLs from an HTML page.
        Handles iframe src, data-src, dynamic JS embed constructs, cover play buttons,
        and JSON server configurations.
        """
        if not html_text:
            return []

        candidates: List[str] = []
        parsed_base = urllib.parse.urlparse(base_url)
        base_origin = f"{parsed_base.scheme}://{parsed_base.netloc}"

        # 1. <iframe> src and data-src
        iframe_srcs = re.findall(
            r'<iframe[^>]+(?:src|data-src)=["\']([^"\']+)["\']',
            html_text,
            re.IGNORECASE,
        )
        candidates.extend(iframe_srcs)

        # 2. Common embed data attributes (data-source, data-video, data-embed)
        attr_srcs = re.findall(
            r'(?:data-source|data-video|data-embed|data-url)=["\']([^"\']+)["\']',
            html_text,
            re.IGNORECASE,
        )
        candidates.extend(attr_srcs)

        # 3. Universal Dynamic JS Embed & URL Construction Scanner
        # Pattern 3A: Function defining a dynamic URL construction from argument
        func_dyn_builders = re.findall(
            r'function\s+(\w+)\s*\([^)]*?\b([a-zA-Z0-9_$-]+)\b[^)]*?\)\s*\{[^}]*?["\'](/?[a-zA-Z0-9_/-]+/)["\']\s*\+\s*\2',
            html_text,
            re.DOTALL,
        )
        for func_name, var_name, path_prefix in func_dyn_builders:
            invocations = re.findall(
                rf'(?:window\.)?{re.escape(func_name)}\s*\([^)]*?["\']?([a-zA-Z0-9_-]{{2,}})["\']?\s*\)',
                html_text,
            )
            for arg in invocations:
                candidates.append(f"{base_origin}/{path_prefix.strip('/')}/{arg}/")

        # Pattern 3B: Generic string concatenation of path + variable in script
        concat_matches = re.findall(
            r'(?:var|let|const)?\s*\w*\s*=\s*(?:[a-zA-Z_]\w*\s*\+\s*)?["\'](/?[a-zA-Z0-9_/-]+/)["\']\s*\+\s*([a-zA-Z0-9_$-]+)',
            html_text,
        )
        for path_prefix, vid_id in concat_matches:
            actual_id = vid_id
            if not vid_id.isdigit():
                m_def = re.search(rf'(?:var|let|const)\s+{re.escape(vid_id)}\s*=\s*["\']?([a-zA-Z0-9_-]+)', html_text)
                if m_def:
                    actual_id = m_def.group(1)
            candidates.append(f"{base_origin}/{path_prefix.strip('/')}/{actual_id}/")

        # Pattern 3C: ES6 Template Literals with media path
        tpl_matches = re.findall(
            r'[`"](/?[a-zA-Z0-9_-]+/(?:embed|player|video|v|f|stream|watch|playback)[a-zA-Z0-9_/-]*)/?\$\{([a-zA-Z0-9_$-]+)\}',
            html_text,
        )
        for path_prefix, var_name in tpl_matches:
            actual_id = var_name
            if not var_name.isdigit():
                m_def = re.search(rf'(?:var|let|const)\s+{re.escape(var_name)}\s*=\s*["\']?([a-zA-Z0-9_-]+)', html_text)
                if m_def:
                    actual_id = m_def.group(1)
            candidates.append(f"{base_origin}/{path_prefix.strip('/')}/{actual_id}/")

        # 4. JSON configs (window.VIDEO_APP = { "source": { "url": "..." } }, window.videoData, boot servers)
        json_urls = re.findall(
            r'["\'](?:url|source|server|embed)["\']\s*:\s*["\'](https?://[^"\']+)["\']',
            html_text,
            re.IGNORECASE,
        )
        candidates.extend(json_urls)

        # 5. Play cover button links (<a id="play" href="...">, <a class="btn-play" href="...">)
        play_btn_links = re.findall(
            r'<a[^>]+(?:id|class)=["\'][^"\']*(?:play|watch|btn-player)[^"\']*["\'][^>]+href=["\']([^"\']+)["\']',
            html_text,
            re.IGNORECASE,
        )
        candidates.extend(play_btn_links)

        # 6. Fallback scan for common embed path URLs in scripts
        script_embed_urls = re.findall(
            r'["\'](https?://[^\s"\'<>]*(?:/embed/|/v/|/player/|/playback/|/f/)[^\s"\'<>]*)["\']',
            html_text,
            re.IGNORECASE,
        )
        candidates.extend(script_embed_urls)

        # Blacklist domain / path patterns & non-web file extensions
        BLACKLIST_KEYWORDS = (
            "google", "doubleclick", "googlesyndication", "facebook", "fbcdn",
            "twitter", "disqus", "recaptcha", "histats", "statcounter", "analytics",
            "clarity.ms", "mc.yandex", "cloudflare", "jquery", "bootstrap", "marimo.me",
            ".css", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".ico", ".woff", ".woff2",
            ".ttf", ".eot", ".json", ".xml", ".pdf", ".zip", ".wasm", ".txt", ".csv",
        )

        valid_candidates: List[str] = []
        seen = set()

        for c in candidates:
            c_clean = html.unescape(c).strip().replace(r"\/", "/")
            if not c_clean or c_clean.isdigit() or len(c_clean) < 3 or c_clean.startswith("javascript:") or c_clean.startswith("about:") or c_clean.startswith("#"):
                continue

            full_url = urllib.parse.urljoin(base_url, c_clean)
            parsed = urllib.parse.urlparse(full_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                continue

            url_lower = full_url.lower()
            if any(bad in url_lower for bad in BLACKLIST_KEYWORDS):
                continue

            norm = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/").lower()
            if norm in seen or norm == f"{parsed_base.scheme}://{parsed_base.netloc}{parsed_base.path}".rstrip("/").lower():
                continue
            seen.add(norm)
            valid_candidates.append(full_url)

        # Priority scoring: prioritize URLs likely to be real players
        def _score(u: str) -> int:
            score = 0
            u_low = u.lower()
            if any(bad in u_low for bad in ["ad", "banner", "tracking", "marimo", "click", "pop"]):
                score -= 50
            if "/playback/x/" in u_low or "backup" in u_low:
                score -= 10
            for kw in ["player", "embed", "playback", "stream", "/v/", "/f/", "source", "video", "media"]:
                if kw in u_low:
                    score += 20
            # Prioritize concrete IDs (numbers, hashes) over placeholder variable names
            if re.search(r'/\d{3,}/?', u_low) or re.search(r'/[a-f0-9]{8,}/?', u_low):
                score += 30
            if re.search(r'/[a-zA-Z]/?$', u_low):
                score -= 20
            return score

        valid_candidates.sort(key=_score, reverse=True)
        return valid_candidates

    def _crawl_and_extract_bfs(
        self, initial_url: str, initial_html: str, timeout: int = 15
    ) -> Tuple[Optional[str], Optional[str]]:
        """
        Iterative BFS Crawler (collections.deque) for multi-tier nested embeds
        (e.g. video portals hiding players across 3 to 5 levels of iframe / scripts).

        Key architectural properties:
        - Bounded execution: MAX_DEPTH = 5, MAX_IFRAMES_PER_PAGE = 3, MAX_TOTAL_PAGES = 8.
        - Absolute deadline: time.monotonic() + timeout (never hangs).
        - Zero RAM bloat: del html string + gc.collect() immediately each round.
        - Loop prevention: visited set with canonicalized URLs.
        """
        deadline = time.monotonic() + float(timeout)
        visited: Set[str] = set()

        def _normalize(u: str) -> str:
            p = urllib.parse.urlparse(u)
            return f"{p.scheme}://{p.netloc}{p.path}".rstrip("/").lower()

        visited.add(_normalize(initial_url))
        queue: collections.deque = collections.deque()

        # Extract candidates from initial page (already fetched)
        init_candidates = self._extract_embed_candidates(initial_html, initial_url)
        for cand in init_candidates[:3]:
            norm = _normalize(cand)
            if norm not in visited:
                visited.add(norm)
                queue.append((cand, 1, initial_url))

        total_pages_fetched = 0
        MAX_TOTAL_PAGES = 10
        MAX_DEPTH = 6

        while queue and total_pages_fetched < MAX_TOTAL_PAGES:
            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0.8:
                break

            cand_url, depth, cand_referer = queue.popleft()
            if depth > MAX_DEPTH:
                continue

            req_timeout = min(3.5, max(1.0, remaining_time))
            em_html = None
            em_final_url = cand_url
            try:
                cand_parsed = urllib.parse.urlparse(cand_url)
                cand_origin = f"{cand_parsed.scheme}://{cand_parsed.netloc}"

                # 1. Fast checks (Blogger or Cyberlocker /videos/[hex]{24}) without fetching HTML
                if "blogger.com" in cand_url or re.search(r'/videos/[a-f0-9]{24}', cand_url):
                    stream_candidate, candidate_ref = self._resolve_single_embed(
                        cand_url, referer=cand_referer or initial_url, timeout=req_timeout
                    )
                    if stream_candidate:
                        return stream_candidate, candidate_ref or cand_origin

                # 2. Fetch candidate embed page ONCE
                req = urllib.request.Request(
                    cand_url,
                    headers={"User-Agent": FAKE_USER_AGENT, "Referer": cand_referer or initial_url},
                )
                with urllib.request.urlopen(req, context=_SSL_CTX, timeout=req_timeout) as resp:
                    em_final_url = resp.geturl() or cand_url
                    em_html = resp.read().decode("utf-8", errors="ignore")
                total_pages_fetched += 1

                # 3. Resolve stream from fetched HTML using multi-tier resolver
                stream_candidate, candidate_ref = self._resolve_single_embed(
                    em_final_url, referer=cand_referer or initial_url, timeout=req_timeout, html_text=em_html
                )
                if stream_candidate:
                    return stream_candidate, candidate_ref or cand_origin

                # 4. If not found and depth < MAX_DEPTH, enqueue next level candidates from em_html
                if depth < MAX_DEPTH:
                    next_cands = self._extract_embed_candidates(em_html, em_final_url)
                    for nc in next_cands[:2]:
                        nc_norm = _normalize(nc)
                        if nc_norm not in visited:
                            visited.add(nc_norm)
                            queue.append((nc, depth + 1, em_final_url))

            except Exception as exc:
                logger.debug("BFS crawl step failed on %s: %s", cand_url, exc)
            finally:
                if em_html is not None:
                    del em_html
                gc.collect()

        return None, None

    def _unpack_and_hunt(self, html_text: str, base_url: str) -> Tuple[Optional[str], Optional[str]]:
        """Search and unpack obfuscated / multi-layer packed scripts to reveal stream URLs."""
        if not html_text:
            return None, None

        if not any(marker in html_text for marker in ["eval(function(p,a,c,k", "Cookie.Run", "atob("]):
            return None, None

        parsed = urllib.parse.urlparse(base_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"

        # 1. Search within <script>...</script> blocks to prevent ReDoS on large HTML
        script_blocks = re.findall(r'<script[^>]*>(.*?)</script>', html_text, re.DOTALL | re.IGNORECASE)
        if not script_blocks:
            script_blocks = [html_text]

        for block in script_blocks:
            if not any(marker in block for marker in ["eval(function(p,a,c,k", "Cookie.Run", "atob("]):
                continue

            deobfuscated_variants = deobfuscate_script_deep(block)
            for unpacked in deobfuscated_variants:
                # 1. Hunt player configs in unpacked string (jwplayer, sources, etc.)
                found_url, found_ref = self._hunt_player_configs(unpacked, base_url)
                if found_url:
                    return found_url, found_ref or origin

                # 2. Search direct m3u8 / mp4 in unpacked string
                direct_m = re.findall(r'https?://[^\s"\'<>]+\.(?:m3u8|mp4|vl)[^\s"\'<>]*', unpacked, re.IGNORECASE)
                for u in direct_m:
                    if not any(x in u.lower() for x in [".jpg", ".png", "preview", "timeline", "adv"]):
                        return u, origin

                # 3. Check relative video paths like file: "/file/.../index.m3u8"
                rel_m = re.findall(r'(?:file|url|source)\s*:\s*["\']([^"\']+\.(?:m3u8|mp4|vl)[^"\']*)["\']', unpacked, re.IGNORECASE)
                for rel_u in rel_m:
                    full_u = urllib.parse.urljoin(base_url, rel_u)
                    return full_u, origin

        # Fallback to PACKER_PATTERN if script was inline outside standard script tags
        for match in PACKER_PATTERN.finditer(html_text):
            unpacked = unpack_packer(match.group(0))
            if unpacked:
                found_url, found_ref = self._hunt_player_configs(unpacked, base_url)
                if found_url:
                    del unpacked
                    return found_url, found_ref or origin
                direct_m = re.findall(r'https?://[^\s"\'<>]+\.(?:m3u8|mp4|vl)[^\s"\'<>]*', unpacked, re.IGNORECASE)
                for u in direct_m:
                    if not any(x in u.lower() for x in [".jpg", ".png", "preview", "timeline", "adv"]):
                        del unpacked
                        return u, origin
                del unpacked

        return None, None

    def _extract_direct_media(self, html_text: str, base_url: str) -> Tuple[Optional[str], Optional[str]]:
        """Extract direct HTML5 <video> / <source> or direct media hyperlinks."""
        if not html_text:
            return None, None

        parsed = urllib.parse.urlparse(base_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"

        # 1. HTML5 video or source tags
        srcs = re.findall(r'<(?:video|source)[^>]+src=["\']([^"\']+)["\']', html_text, re.IGNORECASE)
        for s in srcs:
            clean = html.unescape(s).strip()
            if any(ext in clean.lower() for ext in [".m3u8", ".mp4", ".vl", "/get_file/"]):
                return urllib.parse.urljoin(base_url, clean), origin

        # 2. Direct regex scan for stream URLs
        direct_m = re.findall(r'https?://[^\s"\'<>]+\.(?:mp4|m3u8|vl)[^\s"\'<>]*', html_text, re.IGNORECASE)
        media_clean = [
            u for u in direct_m
            if not any(x in u.lower() for x in [".jpg", ".png", "preview", "timeline", "adv", "poster"])
        ]
        if media_clean:
            return media_clean[0], origin

        return None, None

    def _route_proxy_if_needed(self, stream_url: str, referer: Optional[str]) -> str:
        """
        Route stream through local StreamProxyServer if custom Referer,
        ByteDance image-chunk de-obfuscation, or multi-connection streaming is needed.
        """
        if not stream_url or stream_url.startswith("http://127.0.0.1:"):
            return stream_url

        url_lower = stream_url.lower()
        parsed_stream = urllib.parse.urlparse(stream_url)
        path_lower = parsed_stream.path.lower()
        host_lower = parsed_stream.netloc.lower()

        # Streams requiring HLS StreamProxy:
        # 1. .vl files (ByteDance / image CDN TS chunks needing PNG header strip)
        # 2. Any .m3u8 stream or manifest endpoint with a referer
        # 3. Any stream from a CDN where path indicates HLS playlist structure
        is_hls_stream = (
            path_lower.endswith(".vl")
            or ".vl?" in url_lower
            or ".m3u8" in path_lower
            or ".m3u8?" in url_lower
            or (referer and any(kw in path_lower for kw in ("/master", "/playlist", "/quality", "/hls/", "/manifest", "/file/")))
        )

        if is_hls_stream:
            try:
                from main.stream_proxy import StreamProxyServer
                proxy = StreamProxyServer.get_instance()
                return proxy.get_proxy_playlist_url(stream_url, referer=referer)
            except Exception as exc:
                logger.warning("Failed to route stream through StreamProxyServer: %s", exc)

        # Rate-limited or protected MP4 check
        if ".mp4" in url_lower or "/get_file/" in url_lower or "/download/" in url_lower:
            needs_mp4_proxy = (
                "rate=" in url_lower
                or (referer and urllib.parse.urlparse(referer).netloc.lower() != host_lower)
            )
            if needs_mp4_proxy:
                try:
                    from main.stream_proxy import StreamProxyServer
                    proxy = StreamProxyServer.get_instance()
                    return proxy.get_proxy_mp4_url(stream_url, referer=referer)
                except Exception as exc:
                    logger.warning("Failed to route MP4 through StreamProxyServer: %s", exc)
        return stream_url
