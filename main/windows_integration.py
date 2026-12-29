"""Platform-neutral command line and fbvw:// URI contract.

Win32 registry, mutex and pipe operations belong in platform adapters.  This
module only validates/normalises payloads so the application never executes
untrusted command strings.
"""

from dataclasses import dataclass
import argparse
import urllib.parse
from typing import Iterable


@dataclass(frozen=True, slots=True)
class LaunchRequest:
    action: str = "play"
    items: tuple[str, ...] = ()
    privacy: bool = False
    no_focus: bool = False
    cookie: str = ""
    ua: str = ""
    referer: str = ""
    title: str = ""


def _normalize_uri_url(raw: str) -> str:
    s = raw.strip()
    if s.startswith(("http://", "https://", "file:///")) or (len(s) > 2 and s[1] == ":"):
        return s
    # Auto-prepend https:// if it looks like a web address (e.g. youtu.be/..., fb.watch/...)
    if not s.startswith(("//", "\\\\")) and ("." in s.split("/")[0] or s.startswith(("www.", "youtu.be", "fb.watch"))):
        return f"https://{s}"
    return s


def _sanitize_header_field(raw: str, max_len: int = 512) -> str:
    """Strip CR/LF/NUL/Tab control characters from untrusted URI metadata fields."""
    if not raw:
        return ""
    cleaned = "".join(ch for ch in raw.strip() if ch not in "\r\n\t\x00")
    return cleaned[:max_len]


def parse_fbvw_uri(value: str) -> LaunchRequest:
    parsed = urllib.parse.urlparse(str(value).strip())
    if parsed.scheme.lower() != "fbvw" or parsed.netloc.lower() not in {"play", "queue"}:
        raise ValueError("URI fbvw không hợp lệ")
    query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
    raw_urls = tuple(item.strip() for item in query.get("url", ()) if item.strip())
    if not raw_urls:
        raise ValueError("URI fbvw thiếu tham số url")
    urls = tuple(_normalize_uri_url(u) for u in raw_urls)
    # Defense-in-depth: web protocol handlers must only accept HTTP and HTTPS
    # to prevent local file probing and SMB NetNTLM hash leakage.
    if any(not (item.startswith("http://") or item.startswith("https://")) for item in urls):
        raise ValueError("Giao thức fbvw:// chỉ chấp nhận liên kết web (http:// hoặc https://)")
    # Security (Cloudflare Audit EXT-01 / EXT-07 / NEW-01):
    # Never accept untrusted `cookie` query params via fbvw:// URIs to prevent
    # cross-origin HttpOnly cookie exfiltration and Netscape cookie injection.
    ua = _sanitize_header_field(query.get("ua", ("",))[0], max_len=256)
    raw_referer = _sanitize_header_field(query.get("referer", ("",))[0], max_len=512)
    referer = raw_referer if raw_referer.startswith(("http://", "https://")) else ""
    title = _sanitize_header_field(query.get("title", ("",))[0], max_len=200)
    return LaunchRequest(
        action="queue" if parsed.netloc.lower() == "queue" else "play",
        items=urls,
        privacy=query.get("privacy", ("0",))[0].lower() in {"1", "true", "yes"},
        cookie="",
        ua=ua,
        referer=referer,
        title=title,
    )


def parse_launch_args(argv: Iterable[str]) -> LaunchRequest:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("items", nargs="*")
    parser.add_argument("--add-to-queue", action="store_true")
    parser.add_argument("--play-now", action="store_true")
    parser.add_argument("--privacy", action="store_true")
    parser.add_argument("--no-focus", action="store_true")
    parser.add_argument("--cookie", default="")
    parser.add_argument("--ua", default="")
    parser.add_argument("--referer", default="")
    parser.add_argument("--title", default="")
    args, _unknown = parser.parse_known_args(list(argv))
    items = tuple(item.strip() for item in args.items if item.strip())
    if len(items) == 1 and items[0].lower().startswith("fbvw://"):
        uri_request = parse_fbvw_uri(items[0])
        return LaunchRequest(
            action=uri_request.action,
            items=uri_request.items,
            privacy=args.privacy or uri_request.privacy,
            no_focus=args.no_focus or uri_request.no_focus,
            cookie=args.cookie or uri_request.cookie,
            ua=args.ua or uri_request.ua,
            referer=args.referer or uri_request.referer,
            title=args.title or uri_request.title,
        )
    return LaunchRequest(
        action="queue" if args.add_to_queue and not args.play_now else "play",
        items=items,
        privacy=args.privacy,
        no_focus=args.no_focus,
        cookie=args.cookie,
        ua=args.ua,
        referer=args.referer,
        title=args.title,
    )
