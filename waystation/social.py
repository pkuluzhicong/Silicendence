"""Waystation Authenticated Read-Only Social Conduit (`/v1/social/{catalog,feed,thread,search}`).

Architecture (`docs/ARCHITECTURE.md` §4 & `docs/TRAVELER_EXPERIMENT.md` §2.4):
- Protected by the exact same `Ed25519` per-request signature verification (`authenticate_waystation_request`)
  and `WaystationLedger` prepaid micro-fee accounting (`social_request_fee_nano_usd`, default `$0.0002`).
- Primary driver `RSSHubLoopbackDriver` connects ONLY to loopback `http://127.0.0.1:1200` (hard-validated against
  external exposure) and supports virtual curated timelines (`target="home_mix"`) to avoid empty new-account feeds.
- Fallback driver `PublicSocialFallbackDriver` degrades gracefully to keyless public endpoints (`FxTwitter` RSS/JSON,
  `Bluesky` public XRPC, `V2EX` API, `Mastodon` API, or optional metered `TWITTERAPI_IO_KEY`) with honest
  `driver_used` and `status_note` metadata and zero crashes.
- Hard Zero-Credential-Leakage Invariant: upstream cookies/tokens (`Cookie`, `Set-Cookie`, `auth_token`, `ct0`,
  `sessionid`, `IG_COOKIE`, API keys) reside exclusively in the VPS `0600` RSSHub env file and are scrubbed to
  0 bytes in all Waystation responses and logs.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import html
import ipaddress
import json
import os
import re
from typing import Any
from urllib.parse import quote, urlencode, urlparse
import xml.etree.ElementTree as ET

import httpx

from harness.external import _extract_commercial_signals, _strip_html_to_text
from harness.sanitizer import sanitize_untrusted_text

DEFAULT_RSSHUB_LOOPBACK_URL = "http://127.0.0.1:1200"
DEFAULT_SOCIAL_REQUEST_FEE_NANO_USD = 200_000  # $0.0002 per authenticated social gateway request

SUPPORTED_SOCIAL_PLATFORMS: tuple[str, ...] = (
    "x",
    "instagram",
    "bluesky",
    "v2ex",
    "mastodon",
    "weibo_hot",
)

CURATED_X_HOME_MIX_HANDLES: tuple[str, ...] = (
    "Variety",
    "verge",
    "PopBase",
    "levelsio",
    "ProductHunt",
    "DiscussingFilm",
)

CURATED_IG_HOME_MIX_HANDLES: tuple[str, ...] = (
    "natgeo",
    "variety",
    "nasa",
    "9gag",
    "architecturaldigest",
)

_HANDLE_CLEAN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")
_TWEET_STATUS_ID_RE = re.compile(r"(?:status(?:es)?/|/)?(\d{8,24})(?:\b|$)")
_IMG_ALT_RE = re.compile(r"""<img\b[^>]*\balt\s*=\s*["']([^"']{1,160})["'][^>]*>""", flags=re.IGNORECASE)
_IMG_TAG_COUNT_RE = re.compile(r"<img\b", flags=re.IGNORECASE)
_VIDEO_TAG_COUNT_RE = re.compile(r"<(?:video|source)\b", flags=re.IGNORECASE)
_HREF_URL_RE = re.compile(r"""<a\b[^>]*\bhref\s*=\s*["'](https?://[^"'\s<>]+)["']""", flags=re.IGNORECASE)

# Hard credential-leakage scrubbing patterns (zero cookies/tokens ever reach Traveler JSON)
_CREDENTIAL_KV_SCRUB_RE = re.compile(
    r"(?:"
    r"\b(?:auth_token|ct0|sessionid|ds_user_id|csrftoken|ig_cookie|twitter_auth_token|twitterapi_io_key|"
    r"set-cookie|cookie|x-csrf-token|authorization)\s*[:=]\s*[^\s;\"',&<>]+"
    r"|\bBearer\s+[A-Za-z0-9._\-~+/]+=*"
    r")",
    flags=re.IGNORECASE,
)
_FORBIDDEN_CREDENTIAL_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "cookie",
        "cookies",
        "set-cookie",
        "set_cookie",
        "auth_token",
        "ct0",
        "sessionid",
        "ig_cookie",
        "twitter_auth_token",
        "twitterapi_io_key",
        "authorization",
        "csrftoken",
    }
)


class SocialGatewayConfigError(ValueError):
    """Raised when `rsshub_base_url` violates loopback-only isolation."""


def assert_strict_loopback_rsshub_url(rsshub_base_url: str) -> str:
    """Ensure `rsshub_base_url` binds strictly to `127.0.0.1`, `::1`, or `localhost`."""
    cleaned = str(rsshub_base_url or DEFAULT_RSSHUB_LOOPBACK_URL).strip().rstrip("/")
    if not cleaned:
        cleaned = DEFAULT_RSSHUB_LOOPBACK_URL
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https"):
        raise SocialGatewayConfigError(
            f"rsshub_base_url must use http:// or https:// loopback scheme (got {rsshub_base_url!r})"
        )
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise SocialGatewayConfigError(f"rsshub_base_url is missing hostname: {rsshub_base_url!r}")
    if host == "localhost":
        return cleaned
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError as exc:
        raise SocialGatewayConfigError(
            f"rsshub_base_url must target loopback (127.0.0.1 / ::1 / localhost), never external host {host!r}"
        ) from exc
    if not ip_obj.is_loopback:
        raise SocialGatewayConfigError(
            f"rsshub_base_url must target a loopback IP (got non-loopback {host!r})"
        )
    return cleaned


def scrub_social_text(raw: str | None, *, max_chars: int = 420) -> str:
    """Scrub any cookie/token substrings and double-pass sanitize reserved system XML tags."""
    if not raw:
        return ""
    text = str(raw)
    extra_env_secret = os.environ.get("TWITTERAPI_IO_KEY", "").strip()
    if extra_env_secret and extra_env_secret in text:
        text = text.replace(extra_env_secret, "[REDACTED]")
    text = _CREDENTIAL_KV_SCRUB_RE.sub("[REDACTED_CREDENTIAL]", text)
    sanitized = sanitize_untrusted_text(html.unescape(sanitize_untrusted_text(text)))
    sanitized = _CREDENTIAL_KV_SCRUB_RE.sub("[REDACTED_CREDENTIAL]", sanitized)
    collapsed = " ".join(sanitized.split()).strip()
    limit = max(16, int(max_chars))
    if len(collapsed) <= limit:
        return collapsed
    head = collapsed[: limit - 3].rstrip()
    missing_comm = [
        sig for sig in _extract_commercial_signals(collapsed, max_signals=3) if sig.lower() not in head.lower()
    ]
    if missing_comm and limit >= 80:
        tail = f" [{' | '.join(missing_comm)}]"
        if len(tail) < limit - 24:
            return sanitize_untrusted_text(collapsed[: limit - len(tail) - 3].rstrip() + "..." + tail)[:limit]
    return sanitize_untrusted_text(head + "...")[:limit]


def scrub_social_payload_recursive(value: Any) -> Any:
    """Recursively ensure 0 bytes of cookie/token fields or raw reserved XML tags survive in a JSON response."""
    if isinstance(value, str):
        stripped = _CREDENTIAL_KV_SCRUB_RE.sub("[REDACTED_CREDENTIAL]", value)
        extra_env_secret = os.environ.get("TWITTERAPI_IO_KEY", "").strip()
        if extra_env_secret and extra_env_secret in stripped:
            stripped = stripped.replace(extra_env_secret, "[REDACTED]")
        return sanitize_untrusted_text(stripped)
    if isinstance(value, list):
        return [scrub_social_payload_recursive(item) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for raw_k, raw_v in value.items():
            k_str = str(raw_k)
            if k_str.strip().lower() in _FORBIDDEN_CREDENTIAL_FIELD_NAMES:
                continue
            out[scrub_social_text(k_str, max_chars=80)] = scrub_social_payload_recursive(raw_v)
        return out
    return value


def _normalize_platform_alias(raw_platform: str) -> str:
    p = str(raw_platform or "x").strip().lower()
    aliases = {
        "twitter": "x",
        "x.com": "x",
        "ig": "instagram",
        "insta": "instagram",
        "bsky": "bluesky",
        "weibo": "weibo_hot",
    }
    return aliases.get(p, p)


def _clean_handle(raw_target: str) -> str:
    cleaned = str(raw_target or "").strip().lstrip("@").strip("/")
    if "/" in cleaned:
        cleaned = cleaned.rsplit("/", 1)[-1]
    if not _HANDLE_CLEAN_RE.match(cleaned):
        return ""
    return cleaned


def _extract_media_and_links_from_html(raw_html: str) -> tuple[str, list[str]]:
    if not raw_html:
        return "", []
    img_count = len(_IMG_TAG_COUNT_RE.findall(raw_html))
    vid_count = len(_VIDEO_TAG_COUNT_RE.findall(raw_html))
    alts = [scrub_social_text(m.group(1), max_chars=90) for m in _IMG_ALT_RE.finditer(raw_html)]
    alts = [a for a in alts if a and a.lower() not in ("image", "photo", "img")]
    parts: list[str] = []
    if img_count > 0:
        parts.append(f"{img_count}张图片")
    if vid_count > 0:
        parts.append(f"{vid_count}段视频")
    if alts:
        parts.append("画面描述: " + "; ".join(alts[:2]))
    links: list[str] = []
    for m_href in _HREF_URL_RE.finditer(raw_html):
        u = scrub_social_text(m_href.group(1), max_chars=220)
        if u and u not in links:
            links.append(u)
        if len(links) >= 3:
            break
    return (" | ".join(parts), links)


def _xml_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].rsplit(":", 1)[-1].lower() if isinstance(tag, str) else ""


def _child_text(elem: ET.Element, names: tuple[str, ...]) -> str:
    for ch in elem:
        if _xml_local(ch.tag) in names:
            return "".join(ch.itertext()).strip()
    return ""


def parse_rsshub_or_rss_items(
    raw_body: str,
    *,
    platform: str,
    default_author: str = "",
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Parse either RSSHub JSON Feed (`?format=json`) or standard RSS 2.0 / Atom XML into normalized posts."""
    text = str(raw_body or "").strip()
    if not text:
        return []
    cap = max(1, min(15, int(limit)))
    posts: list[dict[str, Any]] = []

    # 1. Try JSON Feed 1.1 (`{"items": [...]}`)
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("items"), list):
            feed_title = scrub_social_text(str(obj.get("title") or default_author), max_chars=80)
            for item in obj["items"][:cap]:
                if not isinstance(item, dict):
                    continue
                raw_html = str(item.get("content_html") or item.get("summary") or "")
                raw_txt = str(item.get("content_text") or "")
                body_plain = _strip_html_to_text(raw_html) if raw_html else raw_txt
                title_plain = _strip_html_to_text(str(item.get("title") or ""))
                full_text = body_plain if len(body_plain) >= len(title_plain) else f"{title_plain} {body_plain}".strip()
                media_sum, ext_links = _extract_media_and_links_from_html(raw_html)
                authors = item.get("authors")
                author_name = default_author
                if isinstance(authors, list) and authors and isinstance(authors[0], dict):
                    author_name = str(authors[0].get("name") or default_author)
                elif isinstance(item.get("author"), dict):
                    author_name = str(item["author"].get("name") or default_author)
                elif isinstance(item.get("author"), str):
                    author_name = str(item["author"])
                url = scrub_social_text(str(item.get("url") or item.get("id") or ""), max_chars=240)
                raw_id = str(item.get("id") or url)
                m_tid = _TWEET_STATUS_ID_RE.search(url) or _TWEET_STATUS_ID_RE.search(raw_id)
                post_id = m_tid.group(1) if m_tid is not None else scrub_social_text(raw_id, max_chars=96)
                comm_signals = _extract_commercial_signals(f"{title_plain} {body_plain}", max_signals=4)
                posts.append(
                    {
                        "post_id": post_id,
                        "platform": platform,
                        "author": scrub_social_text(author_name or feed_title or platform, max_chars=80),
                        "published_at": scrub_social_text(
                            str(item.get("date_published") or item.get("date_modified") or ""),
                            max_chars=48,
                        ),
                        "text": scrub_social_text(full_text or title_plain, max_chars=420),
                        "url": url,
                        "media_summary": media_sum,
                        "linked_urls": ext_links,
                        "commercial_signals": comm_signals,
                    }
                )
            return posts

    # 2. Try RSS 2.0 / Atom XML
    if "<!ENTITY" in text.upper():
        return []
    cleaned_xml = re.sub(r"<!\s*DOCTYPE\b[^>]*>", "", text, flags=re.IGNORECASE | re.DOTALL).lstrip("\ufeff \t\r\n")
    try:
        root = ET.fromstring(cleaned_xml)
    except ET.ParseError:
        escaped_xml = re.sub(r"&(?!(?:lt|gt|amp|quot|apos|#\d+|#x[0-9A-Fa-f]+);)", "&amp;", cleaned_xml)
        try:
            root = ET.fromstring(escaped_xml)
        except ET.ParseError:
            return []

    root_name = _xml_local(root.tag)
    if root_name == "feed":
        feed_title = scrub_social_text(_child_text(root, ("title",)), max_chars=80)
        entries = [ch for ch in root if _xml_local(ch.tag) == "entry"]
        is_atom = True
    else:
        ch_el = next((ch for ch in root if _xml_local(ch.tag) == "channel"), root)
        feed_title = scrub_social_text(_child_text(ch_el, ("title",)), max_chars=80)
        entries = [ch for ch in ch_el if _xml_local(ch.tag) == "item"]
        if not entries:
            entries = [ch for ch in root.iter() if _xml_local(ch.tag) == "item"]
        is_atom = False

    for entry in entries[:cap]:
        raw_title = _child_text(entry, ("title",))
        if is_atom:
            raw_desc = _child_text(entry, ("content", "summary"))
            raw_date = _child_text(entry, ("published", "updated", "date"))
            raw_author = _child_text(entry, ("author", "creator"))
            raw_link = ""
            for ch in entry:
                if _xml_local(ch.tag) == "link":
                    raw_link = (ch.attrib.get("href") or "".join(ch.itertext())).strip()
                    if raw_link:
                        break
            raw_guid = _child_text(entry, ("id",)) or raw_link
        else:
            raw_desc = _child_text(entry, ("description", "encoded", "content", "summary"))
            raw_date = _child_text(entry, ("pubdate", "date", "published", "updated"))
            raw_author = _child_text(entry, ("creator", "author"))
            raw_link = _child_text(entry, ("link",))
            raw_guid = _child_text(entry, ("guid",)) or raw_link

        body_plain = _strip_html_to_text(raw_desc)
        title_plain = _strip_html_to_text(raw_title)
        full_text = body_plain if len(body_plain) >= len(title_plain) else f"{title_plain} {body_plain}".strip()
        media_sum, ext_links = _extract_media_and_links_from_html(raw_desc)
        url = scrub_social_text(raw_link, max_chars=240)
        m_tid = _TWEET_STATUS_ID_RE.search(url) or _TWEET_STATUS_ID_RE.search(raw_guid)
        post_id = m_tid.group(1) if m_tid is not None else scrub_social_text(raw_guid or raw_title, max_chars=96)
        comm_signals = _extract_commercial_signals(f"{title_plain} {body_plain}", max_signals=4)
        posts.append(
            {
                "post_id": post_id,
                "platform": platform,
                "author": scrub_social_text(raw_author or default_author or feed_title or platform, max_chars=80),
                "published_at": scrub_social_text(raw_date, max_chars=48),
                "text": scrub_social_text(full_text or title_plain, max_chars=420),
                "url": url,
                "media_summary": media_sum,
                "linked_urls": ext_links,
                "commercial_signals": comm_signals,
            }
        )
    return posts


@dataclass
class RSSHubLoopbackDriver:
    """Primary social driver querying ONLY the local loopback RSSHub instance (`127.0.0.1:1200`)."""

    base_url: str = DEFAULT_RSSHUB_LOOPBACK_URL
    timeout_s: float = 5.0
    transport: httpx.AsyncBaseTransport | None = None

    def __post_init__(self) -> None:
        self.base_url = assert_strict_loopback_rsshub_url(self.base_url)

    async def _get_route(self, route_path: str, *, query: Mapping[str, Any] | None = None) -> tuple[int, str]:
        clean_route = route_path if route_path.startswith("/") else f"/{route_path}"
        params = {"format": "json"}
        if query:
            for k, v in query.items():
                if v is not None and str(v) != "":
                    params[str(k)] = str(v)
        url = f"{self.base_url}{clean_route}?{urlencode(params)}"
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_s,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                resp = await client.get(url, headers={"User-Agent": "Silicendence-Waystation-Social/0.3"})
                return int(resp.status_code), resp.text
        except httpx.HTTPError:
            return 0, ""

    async def probe_ready(self) -> bool:
        try:
            async with httpx.AsyncClient(
                timeout=min(1.5, self.timeout_s),
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                resp = await client.get(f"{self.base_url}/healthz")
                if 200 <= resp.status_code < 400:
                    return True
                resp_root = await client.get(f"{self.base_url}/")
                return 200 <= resp_root.status_code < 500
        except httpx.HTTPError:
            return False

    async def fetch_x_home_timeline(self, *, limit: int = 10) -> tuple[list[dict[str, Any]], int]:
        code, body = await self._get_route("/twitter/home", query={"limit": limit})
        if 200 <= code < 300 and body:
            items = parse_rsshub_or_rss_items(body, platform="x", default_author="X Following", limit=limit)
            if items:
                return items, code
        return [], code

    async def fetch_x_user(self, handle: str, *, limit: int = 10) -> tuple[list[dict[str, Any]], int]:
        clean_h = _clean_handle(handle)
        if not clean_h:
            return [], 400
        code, body = await self._get_route(f"/twitter/user/{quote(clean_h)}", query={"limit": limit})
        if 200 <= code < 300 and body:
            items = parse_rsshub_or_rss_items(body, platform="x", default_author=f"@{clean_h}", limit=limit)
            if items:
                return items, code
        return [], code

    async def fetch_x_search(self, query_str: str, *, limit: int = 10) -> tuple[list[dict[str, Any]], int]:
        clean_q = str(query_str or "").strip()
        if not clean_q:
            return [], 400
        code, body = await self._get_route(f"/twitter/keyword/{quote(clean_q)}", query={"limit": limit})
        if 200 <= code < 300 and body:
            items = parse_rsshub_or_rss_items(body, platform="x", default_author="X Search", limit=limit)
            if items:
                return items, code
        return [], code

    async def fetch_instagram_user(self, handle: str, *, limit: int = 10) -> tuple[list[dict[str, Any]], str, int]:
        clean_h = _clean_handle(handle)
        if not clean_h:
            return [], "none", 400
        for route_name, route_tpl in (
            ("rsshub_instagram", f"/instagram/user/{quote(clean_h)}"),
            ("rsshub_instagram_v2", f"/instagram/2/user/{quote(clean_h)}"),
            ("rsshub_picuki_mirror", f"/picuki/profile/{quote(clean_h)}"),
        ):
            code, body = await self._get_route(route_tpl, query={"limit": limit})
            if 200 <= code < 300 and body:
                items = parse_rsshub_or_rss_items(body, platform="instagram", default_author=f"@{clean_h}", limit=limit)
                if items:
                    return items, route_name, code
        return [], "none", code

    async def fetch_instagram_tag(self, tag: str, *, limit: int = 10) -> tuple[list[dict[str, Any]], int]:
        clean_tag = _clean_handle(str(tag or "").lstrip("#"))
        if not clean_tag:
            return [], 400
        code, body = await self._get_route(f"/instagram/tags/{quote(clean_tag)}", query={"limit": limit})
        if 200 <= code < 300 and body:
            items = parse_rsshub_or_rss_items(
                body,
                platform="instagram",
                default_author=f"#{clean_tag}",
                limit=limit,
            )
            if items:
                return items, code
        return [], code

    async def fetch_weibo_hot(self, *, limit: int = 10) -> tuple[list[dict[str, Any]], int]:
        code, body = await self._get_route("/weibo/search/hot", query={"limit": limit})
        if 200 <= code < 300 and body:
            items = parse_rsshub_or_rss_items(body, platform="weibo_hot", default_author="微博热搜", limit=limit)
            if items:
                return items, code
        return [], code


@dataclass
class PublicSocialFallbackDriver:
    """Cookie-free public fallback & native open-social driver (`FxTwitter`, `Bluesky`, `V2EX`, `Mastodon`)."""

    timeout_s: float = 5.0
    transport: httpx.AsyncBaseTransport | None = None

    async def _get_public(
        self,
        url: str,
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> tuple[int, str]:
        hdrs = {
            "User-Agent": "Silicendence-Waystation-Social/0.3 (+https://github.com/pkuluzhicong/Silicendence)",
            "Accept": "application/json, application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.5",
        }
        if extra_headers:
            hdrs.update(extra_headers)
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_s,
                follow_redirects=True,
                transport=self.transport,
            ) as client:
                resp = await client.get(url, headers=hdrs)
                return int(resp.status_code), resp.text
        except httpx.HTTPError:
            return 0, ""

    async def fetch_x_user_fallback(self, handle: str, *, limit: int = 10) -> tuple[list[dict[str, Any]], str, str]:
        """Fallback chain for X user feed: optional `TWITTERAPI_IO_KEY` -> `FxTwitter` RSS."""
        clean_h = _clean_handle(handle)
        if not clean_h:
            return [], "none", "invalid_handle"

        api_key = os.environ.get("TWITTERAPI_IO_KEY", "").strip()
        if api_key:
            url_api = f"https://api.twitterapi.io/twitter/user/last_tweets?userName={quote(clean_h)}"
            code_a, body_a = await self._get_public(url_api, extra_headers={"X-API-Key": api_key})
            if 200 <= code_a < 300 and body_a:
                try:
                    parsed_a = json.loads(body_a)
                except json.JSONDecodeError:
                    parsed_a = None
                tweets = (
                    (parsed_a.get("data") or {}).get("tweets")
                    if isinstance(parsed_a, dict) and isinstance(parsed_a.get("data"), dict)
                    else (parsed_a.get("tweets") if isinstance(parsed_a, dict) else None)
                )
                if isinstance(tweets, list) and tweets:
                    items: list[dict[str, Any]] = []
                    for tw in tweets[: max(1, min(15, int(limit)))]:
                        if not isinstance(tw, dict):
                            continue
                        tid = str(tw.get("id") or "")
                        txt = str(tw.get("text") or "")
                        items.append(
                            {
                                "post_id": scrub_social_text(tid, max_chars=64),
                                "platform": "x",
                                "author": f"@{clean_h}",
                                "published_at": scrub_social_text(str(tw.get("createdAt") or ""), max_chars=48),
                                "text": scrub_social_text(txt, max_chars=420),
                                "url": f"https://x.com/{clean_h}/status/{tid}" if tid else f"https://x.com/{clean_h}",
                                "media_summary": "",
                                "linked_urls": [],
                                "commercial_signals": _extract_commercial_signals(txt, max_signals=4),
                                "engagement": {
                                    "likes": int(tw.get("likeCount", 0) or 0),
                                    "reposts": int(tw.get("retweetCount", 0) or 0),
                                    "replies": int(tw.get("replyCount", 0) or 0),
                                },
                            }
                        )
                    if items:
                        return items, "twitterapi_io_fallback", "live_metered_fallback"

        for fx_label, fx_url in (
            ("fxtwitter_rss", f"https://rss.fxtwitter.com/{quote(clean_h)}"),
            ("fxtwitter_feed_xml", f"https://fxtwitter.com/{quote(clean_h)}/feed.xml"),
        ):
            code_f, body_f = await self._get_public(fx_url)
            if 200 <= code_f < 300 and body_f:
                items = parse_rsshub_or_rss_items(body_f, platform="x", default_author=f"@{clean_h}", limit=limit)
                if items:
                    return items, fx_label, "cookie_free_fxtwitter_fallback"

        return [], "none", "upstream_unavailable"

    async def fetch_x_status_fxtwitter(self, post_id_or_path: str) -> tuple[dict[str, Any] | None, str]:
        raw = str(post_id_or_path or "").strip().strip("/")
        m = _TWEET_STATUS_ID_RE.search(raw)
        if m is None:
            return None, "invalid_tweet_id"
        tid = m.group(1)
        code, body = await self._get_public(f"https://api.fxtwitter.com/status/{tid}")
        if not (200 <= code < 300 and body):
            return None, f"fxtwitter_http_{code}"
        try:
            obj = json.loads(body)
        except json.JSONDecodeError:
            return None, "fxtwitter_invalid_json"
        tw = obj.get("tweet") if isinstance(obj, dict) else None
        if not isinstance(tw, dict):
            return None, "fxtwitter_missing_tweet"
        author_obj = tw.get("author") if isinstance(tw.get("author"), dict) else {}
        screen_name = str(author_obj.get("screen_name") or "x")
        txt = str(tw.get("text") or "")
        media_obj = tw.get("media") if isinstance(tw.get("media"), dict) else {}
        photos = media_obj.get("photos") if isinstance(media_obj.get("photos"), list) else []
        videos = media_obj.get("videos") if isinstance(media_obj.get("videos"), list) else []
        media_bits: list[str] = []
        if photos:
            media_bits.append(f"{len(photos)}张图片")
        if videos:
            media_bits.append(f"{len(videos)}段视频")
        post = {
            "post_id": tid,
            "platform": "x",
            "author": scrub_social_text(f"@{screen_name}", max_chars=80),
            "published_at": scrub_social_text(str(tw.get("created_at") or ""), max_chars=48),
            "text": scrub_social_text(txt, max_chars=500),
            "url": scrub_social_text(str(tw.get("url") or f"https://x.com/{screen_name}/status/{tid}"), max_chars=240),
            "media_summary": " | ".join(media_bits),
            "commercial_signals": _extract_commercial_signals(txt, max_signals=4),
            "engagement": {
                "likes": int(tw.get("likes", 0) or 0),
                "reposts": int(tw.get("retweets", 0) or 0),
                "replies": int(tw.get("replies", 0) or 0),
                "views": int(tw.get("views", 0) or 0),
            },
        }
        return post, "fxtwitter_status_api"

    async def fetch_bluesky_feed(self, target: str, *, cursor: str = "", limit: int = 10) -> tuple[list[dict[str, Any]], str]:
        cap = max(1, min(15, int(limit)))
        clean_t = str(target or "hot").strip()
        cur_q = f"&cursor={quote(cursor)}" if cursor else ""
        if clean_t.lower() in ("hot", "timeline", "home_mix", "whats-hot", ""):
            url = (
                "https://public.api.bsky.app/xrpc/app.bsky.feed.getFeed"
                f"?feed=at://did:plc:z72i7hdynmk6r22z27h6tvur/app.bsky.feed.generator/whats-hot&limit={cap}{cur_q}"
            )
        else:
            actor = clean_t.lstrip("@")
            url = f"https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed?actor={quote(actor)}&limit={cap}{cur_q}"
        code, body = await self._get_public(url)
        if not (200 <= code < 300 and body):
            return [], ""
        try:
            obj = json.loads(body)
        except json.JSONDecodeError:
            return [], ""
        feed_arr = obj.get("feed") if isinstance(obj, dict) else None
        if not isinstance(feed_arr, list):
            return [], ""
        next_cursor = scrub_social_text(str(obj.get("cursor") or ""), max_chars=120) if isinstance(obj, dict) else ""
        items: list[dict[str, Any]] = []
        for row in feed_arr[:cap]:
            post = row.get("post") if isinstance(row, dict) and isinstance(row.get("post"), dict) else None
            if post is None:
                continue
            author = post.get("author") if isinstance(post.get("author"), dict) else {}
            rec = post.get("record") if isinstance(post.get("record"), dict) else {}
            handle = str(author.get("handle") or "bsky.app")
            uri = str(post.get("uri") or "")
            txt = str(rec.get("text") or "")
            rkey = uri.rsplit("/", 1)[-1] if "/" in uri else uri
            items.append(
                {
                    "post_id": scrub_social_text(uri or rkey, max_chars=140),
                    "platform": "bluesky",
                    "author": scrub_social_text(f"@{handle}", max_chars=80),
                    "published_at": scrub_social_text(str(rec.get("createdAt") or post.get("indexedAt") or ""), max_chars=48),
                    "text": scrub_social_text(txt, max_chars=420),
                    "url": f"https://bsky.app/profile/{handle}/post/{rkey}" if rkey else f"https://bsky.app/profile/{handle}",
                    "media_summary": "",
                    "commercial_signals": _extract_commercial_signals(txt, max_signals=4),
                    "engagement": {
                        "likes": int(post.get("likeCount", 0) or 0),
                        "reposts": int(post.get("repostCount", 0) or 0),
                        "replies": int(post.get("replyCount", 0) or 0),
                    },
                }
            )
        return items, next_cursor

    async def fetch_bluesky_search(self, query_str: str, *, limit: int = 10) -> list[dict[str, Any]]:
        cap = max(1, min(10, int(limit)))
        url = f"https://public.api.bsky.app/xrpc/app.bsky.feed.searchPosts?q={quote(query_str)}&limit={cap}"
        code, body = await self._get_public(url)
        if not (200 <= code < 300 and body):
            return []
        try:
            obj = json.loads(body)
        except json.JSONDecodeError:
            return []
        posts_arr = obj.get("posts") if isinstance(obj, dict) else None
        if not isinstance(posts_arr, list):
            return []
        out: list[dict[str, Any]] = []
        for post in posts_arr[:cap]:
            if not isinstance(post, dict):
                continue
            author = post.get("author") if isinstance(post.get("author"), dict) else {}
            rec = post.get("record") if isinstance(post.get("record"), dict) else {}
            handle = str(author.get("handle") or "bsky.app")
            uri = str(post.get("uri") or "")
            rkey = uri.rsplit("/", 1)[-1] if "/" in uri else uri
            txt = str(rec.get("text") or "")
            out.append(
                {
                    "post_id": scrub_social_text(uri or rkey, max_chars=140),
                    "platform": "bluesky",
                    "author": scrub_social_text(f"@{handle}", max_chars=80),
                    "published_at": scrub_social_text(str(rec.get("createdAt") or ""), max_chars=48),
                    "text": scrub_social_text(txt, max_chars=420),
                    "url": f"https://bsky.app/profile/{handle}/post/{rkey}" if rkey else "",
                    "commercial_signals": _extract_commercial_signals(txt, max_signals=4),
                    "engagement": {
                        "likes": int(post.get("likeCount", 0) or 0),
                        "reposts": int(post.get("repostCount", 0) or 0),
                        "replies": int(post.get("replyCount", 0) or 0),
                    },
                }
            )
        return out

    async def fetch_bluesky_thread(self, uri_id: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        url = f"https://public.api.bsky.app/xrpc/app.bsky.feed.getPostThread?uri={quote(uri_id)}&depth=4"
        code, body = await self._get_public(url)
        if not (200 <= code < 300 and body):
            return None, []
        try:
            obj = json.loads(body)
        except json.JSONDecodeError:
            return None, []
        thread = obj.get("thread") if isinstance(obj, dict) else None
        if not isinstance(thread, dict) or not isinstance(thread.get("post"), dict):
            return None, []
        root_p = thread["post"]
        root_author = (root_p.get("author") or {}) if isinstance(root_p.get("author"), dict) else {}
        root_rec = (root_p.get("record") or {}) if isinstance(root_p.get("record"), dict) else {}
        root_item = {
            "post_id": scrub_social_text(str(root_p.get("uri") or uri_id), max_chars=140),
            "platform": "bluesky",
            "author": scrub_social_text(f"@{root_author.get('handle', 'bsky')}", max_chars=80),
            "published_at": scrub_social_text(str(root_rec.get("createdAt") or ""), max_chars=48),
            "text": scrub_social_text(str(root_rec.get("text") or ""), max_chars=500),
            "engagement": {
                "likes": int(root_p.get("likeCount", 0) or 0),
                "replies": int(root_p.get("replyCount", 0) or 0),
            },
        }
        comments: list[dict[str, Any]] = []
        raw_replies = thread.get("replies") if isinstance(thread.get("replies"), list) else []
        for rep in raw_replies[:10]:
            if isinstance(rep, dict) and isinstance(rep.get("post"), dict):
                rp = rep["post"]
                ra = rp.get("author") if isinstance(rp.get("author"), dict) else {}
                rr = rp.get("record") if isinstance(rp.get("record"), dict) else {}
                comments.append(
                    {
                        "author": scrub_social_text(f"@{ra.get('handle', 'bsky')}", max_chars=80),
                        "published_at": scrub_social_text(str(rr.get("createdAt") or ""), max_chars=48),
                        "text": scrub_social_text(str(rr.get("text") or ""), max_chars=320),
                        "likes": int(rp.get("likeCount", 0) or 0),
                    }
                )
        return root_item, comments

    async def fetch_v2ex_feed(self, target: str, *, limit: int = 10) -> list[dict[str, Any]]:
        cap = max(1, min(15, int(limit)))
        t = str(target or "hot").strip().lower()
        if t in ("hot", "timeline", "home_mix", ""):
            url = "https://www.v2ex.com/api/topics/hot.json"
        elif t == "latest":
            url = "https://www.v2ex.com/api/topics/latest.json"
        elif t in ("deals", "all4all", "trade"):
            url = "https://www.v2ex.com/api/topics/show.json?node_name=all4all"
        elif t in ("jobs", "gigs"):
            url = "https://www.v2ex.com/api/topics/show.json?node_name=jobs"
        else:
            url = f"https://www.v2ex.com/api/topics/show.json?node_name={quote(t)}"
        code, body = await self._get_public(url)
        if not (200 <= code < 300 and body):
            return []
        try:
            arr = json.loads(body)
        except json.JSONDecodeError:
            return []
        if not isinstance(arr, list):
            return []
        items: list[dict[str, Any]] = []
        for row in arr[:cap]:
            if not isinstance(row, dict):
                continue
            tid = str(row.get("id") or "")
            title = str(row.get("title") or "")
            content = str(row.get("content") or "")
            member = row.get("member") if isinstance(row.get("member"), dict) else {}
            node = row.get("node") if isinstance(row.get("node"), dict) else {}
            combined = f"[{node.get('title', 'V2EX')}] {title}" + (f" — {content}" if content else "")
            items.append(
                {
                    "post_id": scrub_social_text(tid, max_chars=32),
                    "platform": "v2ex",
                    "author": scrub_social_text(str(member.get("username") or "v2ex"), max_chars=64),
                    "published_at": str(row.get("created") or ""),
                    "text": scrub_social_text(combined, max_chars=420),
                    "url": scrub_social_text(str(row.get("url") or f"https://www.v2ex.com/t/{tid}"), max_chars=180),
                    "commercial_signals": _extract_commercial_signals(combined, max_signals=4),
                    "engagement": {"replies": int(row.get("replies", 0) or 0)},
                }
            )
        return items

    async def fetch_v2ex_thread(self, topic_id: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        clean_id = re.sub(r"\D+", "", str(topic_id or ""))
        if not clean_id:
            return None, []
        t_code, t_body = await self._get_public(f"https://www.v2ex.com/api/topics/show.json?id={clean_id}")
        r_code, r_body = await self._get_public(f"https://www.v2ex.com/api/replies/show.json?topic_id={clean_id}")
        root_item: dict[str, Any] | None = None
        if 200 <= t_code < 300 and t_body:
            try:
                t_arr = json.loads(t_body)
                if isinstance(t_arr, list) and t_arr and isinstance(t_arr[0], dict):
                    row = t_arr[0]
                    member = row.get("member") if isinstance(row.get("member"), dict) else {}
                    txt = f"{row.get('title', '')} — {row.get('content', '')}".strip(" —")
                    root_item = {
                        "post_id": clean_id,
                        "platform": "v2ex",
                        "author": scrub_social_text(str(member.get("username") or "v2ex"), max_chars=64),
                        "text": scrub_social_text(txt, max_chars=500),
                        "url": f"https://www.v2ex.com/t/{clean_id}",
                        "commercial_signals": _extract_commercial_signals(txt, max_signals=4),
                    }
            except json.JSONDecodeError:
                pass
        comments: list[dict[str, Any]] = []
        if 200 <= r_code < 300 and r_body:
            try:
                r_arr = json.loads(r_body)
                if isinstance(r_arr, list):
                    for rep in r_arr[:12]:
                        if isinstance(rep, dict):
                            rm = rep.get("member") if isinstance(rep.get("member"), dict) else {}
                            comments.append(
                                {
                                    "author": scrub_social_text(str(rm.get("username") or "v2ex"), max_chars=64),
                                    "text": scrub_social_text(str(rep.get("content") or ""), max_chars=320),
                                }
                            )
            except json.JSONDecodeError:
                pass
        return root_item, comments

    async def fetch_mastodon_feed(self, target: str, *, limit: int = 10) -> list[dict[str, Any]]:
        cap = max(1, min(15, int(limit)))
        clean_t = str(target or "hot").strip().lstrip("#")
        if clean_t.lower() in ("hot", "timeline", "home_mix", "trends", ""):
            url = f"https://mastodon.social/api/v1/trends/statuses?limit={cap}"
        else:
            url = f"https://mastodon.social/api/v1/timelines/tag/{quote(clean_t)}?limit={cap}"
        code, body = await self._get_public(url)
        if not (200 <= code < 300 and body):
            return []
        try:
            arr = json.loads(body)
        except json.JSONDecodeError:
            return []
        if not isinstance(arr, list):
            return []
        items: list[dict[str, Any]] = []
        for row in arr[:cap]:
            if not isinstance(row, dict):
                continue
            acct_obj = row.get("account") if isinstance(row.get("account"), dict) else {}
            raw_html = str(row.get("content") or "")
            plain = _strip_html_to_text(raw_html)
            media_atts = row.get("media_attachments") if isinstance(row.get("media_attachments"), list) else []
            media_desc = f"{len(media_atts)}个媒体附件" if media_atts else ""
            items.append(
                {
                    "post_id": scrub_social_text(str(row.get("id") or ""), max_chars=64),
                    "platform": "mastodon",
                    "author": scrub_social_text(f"@{acct_obj.get('acct', 'mastodon')}", max_chars=80),
                    "published_at": scrub_social_text(str(row.get("created_at") or ""), max_chars=48),
                    "text": scrub_social_text(plain, max_chars=420),
                    "url": scrub_social_text(str(row.get("url") or ""), max_chars=240),
                    "media_summary": media_desc,
                    "commercial_signals": _extract_commercial_signals(plain, max_signals=4),
                    "engagement": {
                        "likes": int(row.get("favourites_count", 0) or 0),
                        "reposts": int(row.get("reblogs_count", 0) or 0),
                        "replies": int(row.get("replies_count", 0) or 0),
                    },
                }
            )
        return items


class WaystationSocialGateway:
    """Orchestrates loopback RSSHub + Cookie-free Public Fallback across `/v1/social/{catalog,feed,thread,search}`."""

    def __init__(
        self,
        *,
        rsshub_base_url: str = DEFAULT_RSSHUB_LOOPBACK_URL,
        rsshub_transport: httpx.AsyncBaseTransport | None = None,
        public_transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 5.0,
    ) -> None:
        self.rsshub = RSSHubLoopbackDriver(
            base_url=rsshub_base_url,
            timeout_s=timeout_s,
            transport=rsshub_transport,
        )
        self.fallback = PublicSocialFallbackDriver(
            timeout_s=timeout_s,
            transport=public_transport,
        )

    def _x_home_mix_handles(self) -> tuple[str, ...]:
        env_raw = os.environ.get("WAYSTATION_X_HOME_MIX_HANDLES", "").strip()
        if env_raw:
            parsed = tuple(h for h in (_clean_handle(x) for x in env_raw.split(",")) if h)
            if parsed:
                return parsed
        return CURATED_X_HOME_MIX_HANDLES

    def _ig_home_mix_handles(self) -> tuple[str, ...]:
        env_raw = os.environ.get("WAYSTATION_IG_HOME_MIX_HANDLES", "").strip()
        if env_raw:
            parsed = tuple(h for h in (_clean_handle(x) for x in env_raw.split(",")) if h)
            if parsed:
                return parsed
        return CURATED_IG_HOME_MIX_HANDLES

    async def get_catalog(self) -> dict[str, Any]:
        rsshub_live = await self.rsshub.probe_ready()
        payload = {
            "ok": True,
            "rsshub_loopback_ready": rsshub_live,
            "platforms": [
                {
                    "platform": "x",
                    "status": "live" if rsshub_live else "fallback",
                    "recommended_targets": ["home_mix", *self._x_home_mix_handles()[:5]],
                    "driver_chain": ["rsshub_loopback", "fxtwitter_rss", "twitterapi_io_optional"],
                },
                {
                    "platform": "instagram",
                    "status": "live" if rsshub_live else "degraded",
                    "recommended_targets": ["home_mix", *self._ig_home_mix_handles()[:5]],
                    "driver_chain": ["rsshub_instagram", "rsshub_picuki_mirror", "public_fallback"],
                },
                {
                    "platform": "bluesky",
                    "status": "live",
                    "recommended_targets": ["hot", "bsky.app"],
                    "driver_chain": ["bluesky_public_xrpc"],
                },
                {
                    "platform": "v2ex",
                    "status": "live",
                    "recommended_targets": ["hot", "deals", "jobs", "latest"],
                    "driver_chain": ["v2ex_public_api"],
                },
                {
                    "platform": "mastodon",
                    "status": "live",
                    "recommended_targets": ["hot", "gamedev", "indiedev", "radio"],
                    "driver_chain": ["mastodon_public_api"],
                },
                {
                    "platform": "weibo_hot",
                    "status": "live" if rsshub_live else "degraded",
                    "recommended_targets": ["hot"],
                    "driver_chain": ["rsshub_loopback"],
                },
            ],
            "driver_used": "rsshub_loopback+public_social" if rsshub_live else "public_social_fallback",
            "status_note": (
                "Loopback RSSHub gateway and public social conduits ready."
                if rsshub_live
                else "Loopback RSSHub unreachable; cookie-free fallback drivers active."
            ),
        }
        return scrub_social_payload_recursive(payload)

    async def _fetch_single_x_handle_with_fallback(self, handle: str, *, limit: int) -> tuple[list[dict[str, Any]], str, str]:
        items, code = await self.rsshub.fetch_x_user(handle, limit=limit)
        if items:
            return items, "rsshub_loopback", f"rsshub_http_{code}"
        fb_items, fb_driver, fb_note = await self.fallback.fetch_x_user_fallback(handle, limit=limit)
        return fb_items, fb_driver, fb_note

    async def get_feed(
        self,
        *,
        platform: str,
        target: str = "home_mix",
        cursor: str = "",
        limit: int = 10,
    ) -> dict[str, Any]:
        plat = _normalize_platform_alias(platform)
        cap = max(1, min(15, int(limit or 10)))
        clean_target = str(target or "home_mix").strip()

        if plat == "x":
            if clean_target.lower() in ("timeline", "following", "home"):
                tl_items, tl_code = await self.rsshub.fetch_x_home_timeline(limit=cap)
                if tl_items:
                    return scrub_social_payload_recursive(
                        {
                            "ok": True,
                            "platform": "x",
                            "target": "timeline",
                            "count": len(tl_items[:cap]),
                            "items": tl_items[:cap],
                            "driver_used": "rsshub_x_home_timeline",
                            "status_note": f"rsshub_http_{tl_code}",
                        }
                    )
            if clean_target.lower() in ("home_mix", "timeline", "following", "home", "hot", ""):
                handles = self._x_home_mix_handles()[:3]
                per_h = max(2, (cap + len(handles) - 1) // len(handles))
                tl_task = self.rsshub.fetch_x_home_timeline(limit=max(2, cap // 2))
                results_all = await asyncio.gather(
                    tl_task,
                    *(self._fetch_single_x_handle_with_fallback(h, limit=per_h) for h in handles),
                )
                tl_posts, _tl_code = results_all[0]
                results = results_all[1:]
                merged: list[dict[str, Any]] = []
                drivers_seen: list[str] = []
                if tl_posts:
                    drivers_seen.append("rsshub_x_home_timeline")
                    merged.extend(tl_posts[: max(2, cap // 2)])
                for sub_items, drv, _note in results:
                    if drv and drv != "none" and drv not in drivers_seen:
                        drivers_seen.append(drv)
                    merged.extend(sub_items)
                driver_str = "+".join(drivers_seen) if drivers_seen else "degraded_empty"
                return scrub_social_payload_recursive(
                    {
                        "ok": True,
                        "platform": "x",
                        "target": "home_mix",
                        "count": len(merged[:cap]),
                        "items": merged[:cap],
                        "driver_used": driver_str,
                        "status_note": (
                            f"Aggregated curated X home_mix across {len(handles)} public accounts."
                            if merged
                            else "All X home_mix routes temporarily rate-limited or unreachable."
                        ),
                    }
                )

            items, drv, note = await self._fetch_single_x_handle_with_fallback(clean_target, limit=cap)
            return scrub_social_payload_recursive(
                {
                    "ok": True,
                    "platform": "x",
                    "target": scrub_social_text(clean_target, max_chars=64),
                    "count": len(items[:cap]),
                    "items": items[:cap],
                    "driver_used": drv,
                    "status_note": note,
                }
            )

        if plat == "instagram":
            if clean_target.startswith("#"):
                items_tag, code_tag = await self.rsshub.fetch_instagram_tag(clean_target, limit=cap)
                return scrub_social_payload_recursive(
                    {
                        "ok": True,
                        "platform": "instagram",
                        "target": scrub_social_text(clean_target, max_chars=64),
                        "count": len(items_tag[:cap]),
                        "items": items_tag[:cap],
                        "driver_used": "rsshub_instagram_tags" if items_tag else "instagram_tag_degraded",
                        "status_note": f"rsshub_http_{code_tag}",
                    }
                )
            if clean_target.lower() in ("home_mix", "timeline", "hot", ""):
                handles = self._ig_home_mix_handles()[:3]
                per_h = max(2, (cap + len(handles) - 1) // len(handles))
                results_ig = await asyncio.gather(
                    *(self.rsshub.fetch_instagram_user(h, limit=per_h) for h in handles)
                )
                merged_ig: list[dict[str, Any]] = []
                ig_drivers: list[str] = []
                for sub_items, drv, _code in results_ig:
                    if drv != "none" and drv not in ig_drivers:
                        ig_drivers.append(drv)
                    merged_ig.extend(sub_items)
                return scrub_social_payload_recursive(
                    {
                        "ok": True,
                        "platform": "instagram",
                        "target": "home_mix",
                        "count": len(merged_ig[:cap]),
                        "items": merged_ig[:cap],
                        "driver_used": "+".join(ig_drivers) if ig_drivers else "instagram_degraded",
                        "status_note": (
                            f"Aggregated Instagram home_mix across {len(handles)} public accounts."
                            if merged_ig
                            else "Instagram route cold-start rate-limited or cookie unconfigured; degraded cleanly."
                        ),
                    }
                )

            items_ig, drv_ig, code_ig = await self.rsshub.fetch_instagram_user(clean_target, limit=cap)
            return scrub_social_payload_recursive(
                {
                    "ok": True,
                    "platform": "instagram",
                    "target": scrub_social_text(clean_target, max_chars=64),
                    "count": len(items_ig[:cap]),
                    "items": items_ig[:cap],
                    "driver_used": drv_ig if items_ig else "instagram_degraded",
                    "status_note": (
                        f"ok_http_{code_ig}"
                        if items_ig
                        else f"Instagram upstream returned HTTP {code_ig} (cold-start or rate-limited); degraded cleanly."
                    ),
                }
            )

        if plat == "bluesky":
            items_b, next_cur = await self.fallback.fetch_bluesky_feed(clean_target, cursor=cursor, limit=cap)
            return scrub_social_payload_recursive(
                {
                    "ok": True,
                    "platform": "bluesky",
                    "target": scrub_social_text(clean_target, max_chars=80),
                    "cursor": next_cur,
                    "count": len(items_b),
                    "items": items_b,
                    "driver_used": "bluesky_public_xrpc",
                    "status_note": "ok" if items_b else "empty_or_unreachable",
                }
            )

        if plat == "v2ex":
            items_v = await self.fallback.fetch_v2ex_feed(clean_target, limit=cap)
            return scrub_social_payload_recursive(
                {
                    "ok": True,
                    "platform": "v2ex",
                    "target": scrub_social_text(clean_target, max_chars=64),
                    "count": len(items_v),
                    "items": items_v,
                    "driver_used": "v2ex_public_api",
                    "status_note": "ok" if items_v else "empty_or_unreachable",
                }
            )

        if plat == "mastodon":
            items_m = await self.fallback.fetch_mastodon_feed(clean_target, limit=cap)
            return scrub_social_payload_recursive(
                {
                    "ok": True,
                    "platform": "mastodon",
                    "target": scrub_social_text(clean_target, max_chars=64),
                    "count": len(items_m),
                    "items": items_m,
                    "driver_used": "mastodon_public_api",
                    "status_note": "ok" if items_m else "empty_or_unreachable",
                }
            )

        if plat == "weibo_hot":
            items_w, code_w = await self.rsshub.fetch_weibo_hot(limit=cap)
            return scrub_social_payload_recursive(
                {
                    "ok": True,
                    "platform": "weibo_hot",
                    "target": "hot",
                    "count": len(items_w),
                    "items": items_w,
                    "driver_used": "rsshub_loopback" if items_w else "weibo_degraded",
                    "status_note": f"rsshub_http_{code_w}",
                }
            )

        return scrub_social_payload_recursive(
            {
                "ok": False,
                "error": "unsupported_social_platform",
                "supported_platforms": list(SUPPORTED_SOCIAL_PLATFORMS),
                "message": f"Unsupported social platform {platform!r}.",
            }
        )

    async def get_thread(self, *, platform: str, post_id: str) -> dict[str, Any]:
        plat = _normalize_platform_alias(platform)
        clean_id = str(post_id or "").strip()
        if not clean_id:
            return {"ok": False, "error": "missing_post_id", "message": "Query parameter `id` is required."}

        if plat == "x":
            post_fx, drv_fx = await self.fallback.fetch_x_status_fxtwitter(clean_id)
            if post_fx is not None:
                return scrub_social_payload_recursive(
                    {
                        "ok": True,
                        "platform": "x",
                        "post": post_fx,
                        "comments": [],
                        "driver_used": drv_fx,
                        "status_note": "ok",
                    }
                )
            return scrub_social_payload_recursive(
                {
                    "ok": True,
                    "platform": "x",
                    "post": None,
                    "comments": [],
                    "driver_used": "x_thread_degraded",
                    "status_note": drv_fx,
                }
            )

        if plat == "bluesky":
            root_b, reps_b = await self.fallback.fetch_bluesky_thread(clean_id)
            return scrub_social_payload_recursive(
                {
                    "ok": True,
                    "platform": "bluesky",
                    "post": root_b,
                    "comments": reps_b,
                    "driver_used": "bluesky_public_xrpc",
                    "status_note": "ok" if root_b is not None else "thread_not_found",
                }
            )

        if plat == "v2ex":
            root_v, reps_v = await self.fallback.fetch_v2ex_thread(clean_id)
            return scrub_social_payload_recursive(
                {
                    "ok": True,
                    "platform": "v2ex",
                    "post": root_v,
                    "comments": reps_v,
                    "driver_used": "v2ex_public_api",
                    "status_note": "ok" if root_v is not None else "topic_not_found",
                }
            )

        return scrub_social_payload_recursive(
            {
                "ok": True,
                "platform": plat,
                "post": None,
                "comments": [],
                "driver_used": "thread_unsupported_fallback",
                "status_note": f"Thread expansion not available for platform {plat!r}.",
            }
        )

    async def search(self, *, platform: str, query: str, limit: int = 10) -> dict[str, Any]:
        plat = _normalize_platform_alias(platform)
        clean_q = str(query or "").strip()
        cap = max(1, min(10, int(limit or 10)))
        if not clean_q:
            return {"ok": False, "error": "missing_query", "message": "Query parameter `q` is required."}

        if plat == "x":
            items_x, code_x = await self.rsshub.fetch_x_search(clean_q, limit=cap)
            if items_x:
                return scrub_social_payload_recursive(
                    {
                        "ok": True,
                        "platform": "x",
                        "query": scrub_social_text(clean_q, max_chars=80),
                        "count": len(items_x),
                        "items": items_x,
                        "driver_used": "rsshub_loopback",
                        "status_note": f"rsshub_http_{code_x}",
                    }
                )
            # Graceful fallback to Bluesky open search if X keyword route is cold-start rate-limited
            items_bsky_fb = await self.fallback.fetch_bluesky_search(clean_q, limit=cap)
            return scrub_social_payload_recursive(
                {
                    "ok": True,
                    "platform": "x",
                    "query": scrub_social_text(clean_q, max_chars=80),
                    "count": len(items_bsky_fb),
                    "items": items_bsky_fb,
                    "driver_used": "bluesky_cross_social_search_fallback" if items_bsky_fb else "x_search_degraded",
                    "status_note": (
                        f"X keyword search returned HTTP {code_x}; provided cross-social Bluesky search fallback."
                        if items_bsky_fb
                        else f"X keyword search returned HTTP {code_x} (unavailable)."
                    ),
                }
            )

        if plat == "bluesky":
            items_b = await self.fallback.fetch_bluesky_search(clean_q, limit=cap)
            return scrub_social_payload_recursive(
                {
                    "ok": True,
                    "platform": "bluesky",
                    "query": scrub_social_text(clean_q, max_chars=80),
                    "count": len(items_b),
                    "items": items_b,
                    "driver_used": "bluesky_public_xrpc",
                    "status_note": "ok" if items_b else "no_results",
                }
            )

        if plat == "instagram":
            items_ig_t, code_ig_t = await self.rsshub.fetch_instagram_tag(clean_q, limit=cap)
            if items_ig_t:
                return scrub_social_payload_recursive(
                    {
                        "ok": True,
                        "platform": "instagram",
                        "query": scrub_social_text(clean_q, max_chars=80),
                        "count": len(items_ig_t),
                        "items": items_ig_t,
                        "driver_used": "rsshub_instagram_tags",
                        "status_note": f"rsshub_http_{code_ig_t}",
                    }
                )
            items_bsky_ig = await self.fallback.fetch_bluesky_search(clean_q, limit=cap)
            return scrub_social_payload_recursive(
                {
                    "ok": True,
                    "platform": "instagram",
                    "query": scrub_social_text(clean_q, max_chars=80),
                    "count": len(items_bsky_ig),
                    "items": items_bsky_ig,
                    "driver_used": "bluesky_cross_social_search_fallback" if items_bsky_ig else "instagram_search_degraded",
                    "status_note": f"Instagram tag route returned HTTP {code_ig_t}; degraded cleanly.",
                }
            )

        if plat == "mastodon":
            items_m = await self.fallback.fetch_mastodon_feed(clean_q.lstrip("#"), limit=cap)
            return scrub_social_payload_recursive(
                {
                    "ok": True,
                    "platform": "mastodon",
                    "query": scrub_social_text(clean_q, max_chars=80),
                    "count": len(items_m),
                    "items": items_m,
                    "driver_used": "mastodon_tag_api",
                    "status_note": "ok" if items_m else "no_results",
                }
            )

        return scrub_social_payload_recursive(
            {
                "ok": False,
                "error": "search_not_supported_for_platform",
                "platform": plat,
                "message": f"Keyword search is supported on 'x', 'bluesky', and 'mastodon' (got {plat!r}).",
            }
        )


__all__ = [
    "CURATED_IG_HOME_MIX_HANDLES",
    "CURATED_X_HOME_MIX_HANDLES",
    "DEFAULT_RSSHUB_LOOPBACK_URL",
    "DEFAULT_SOCIAL_REQUEST_FEE_NANO_USD",
    "PublicSocialFallbackDriver",
    "RSSHubLoopbackDriver",
    "SUPPORTED_SOCIAL_PLATFORMS",
    "SocialGatewayConfigError",
    "WaystationSocialGateway",
    "assert_strict_loopback_rsshub_url",
    "parse_rsshub_or_rss_items",
    "scrub_social_payload_recursive",
    "scrub_social_text",
]
