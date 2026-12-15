"""Controlled read-only external text/web fetcher for WAKE mode exploration."""

from __future__ import annotations

import html
import ipaddress
import re
import socket
from typing import Any
from urllib.parse import urljoin, urlparse
import httpx

from harness.sanitizer import sanitize_untrusted_text


class ExternalFetchError(RuntimeError):
    """Raised when an external HTTP fetch violates scheme, host, timeout, or size rules."""


_SCRIPT_STYLE_RE = re.compile(r"<\s*(script|style)\b[^>]*>.*?<\s*/\s*\1\s*>", flags=re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_BLANK_RE = re.compile(r"\n{3,}")
_REDIRECT_STATUS_CODES = (301, 302, 303, 307, 308)


def _strip_html_to_text(raw: str) -> str:
    without_scripts = _SCRIPT_STYLE_RE.sub(" ", raw)
    # Important: sanitize untrusted reserved tags BEFORE stripping generic HTML tags
    sanitized_first = sanitize_untrusted_text(without_scripts)
    plain = _HTML_TAG_RE.sub(" ", sanitized_first)
    unescaped = html.unescape(plain)
    # Sanitize AGAIN after HTML entity unescaping (defeats `&lt;somatic_state&gt;` entity tricks!)
    sanitized_final = sanitize_untrusted_text(unescaped)
    lines = [" ".join(line.split()) for line in sanitized_final.splitlines()]
    compact = "\n".join(line for line in lines if line)
    return _MULTI_BLANK_RE.sub("\n\n", compact).strip()


def _is_forbidden_ip(ip_str: str) -> bool:
    clean_ip = ip_str.split("%", 1)[0].strip()
    addr = ipaddress.ip_address(clean_ip)
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None and _is_forbidden_ip(str(addr.ipv4_mapped)):
            return True
        if addr.sixtofour is not None and _is_forbidden_ip(str(addr.sixtofour)):
            return True
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


class ExternalTextFetcher:
    """Read-only HTTP GET text fetcher with timeout, byte limit, hop-by-hop SSRF guard, and tag sanitization."""

    def __init__(
        self,
        *,
        timeout_s: float = 10.0,
        max_bytes: int = 65536,
        max_redirects: int = 3,
        allow_private_hosts: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if max_redirects < 0:
            raise ValueError("max_redirects must be non-negative")
        self.timeout_s = timeout_s
        self.max_bytes = max_bytes
        self.max_redirects = int(max_redirects)
        self.allow_private_hosts = allow_private_hosts
        self.transport = transport

    def _validate_url(self, url: str) -> str:
        cleaned = url.strip()
        parsed = urlparse(cleaned)
        if parsed.scheme.lower() not in ("http", "https"):
            raise ExternalFetchError(f"Only http:// and https:// URLs are permitted (got '{parsed.scheme}')")
        host = parsed.hostname
        if not host:
            raise ExternalFetchError(f"URL is missing a valid hostname: {url}")

        if not self.allow_private_hosts:
            lowered = host.lower().rstrip(".")
            if lowered in ("localhost", "localhost.localdomain") or lowered.endswith(".local"):
                raise ExternalFetchError(f"Localhost/local-network access is forbidden: {host}")

            clean_ip_candidate = host.split("%", 1)[0].strip()
            is_literal_ip = False
            try:
                _ = ipaddress.ip_address(clean_ip_candidate)
                is_literal_ip = True
            except ValueError:
                is_literal_ip = False

            if is_literal_ip:
                if _is_forbidden_ip(clean_ip_candidate):
                    raise ExternalFetchError(f"Access to non-public IP '{clean_ip_candidate}' ({host}) is forbidden")
            elif self.transport is None:
                # Resolve non-IP domain names only when running against real network sockets
                try:
                    addr_infos = socket.getaddrinfo(
                        host,
                        parsed.port or (443 if parsed.scheme.lower() == "https" else 80),
                    )
                except socket.gaierror as exc:
                    raise ExternalFetchError(f"DNS resolution failed for '{host}': {exc}") from exc
                for info in addr_infos:
                    ip_str = info[4][0]
                    if _is_forbidden_ip(ip_str):
                        raise ExternalFetchError(f"Access to non-public IP '{ip_str}' ({host}) is forbidden")
        return cleaned

    async def fetch(self, url: str) -> dict[str, Any]:
        clean_url = self._validate_url(url)
        current_url = clean_url
        redirects_followed = 0
        headers = {
            "User-Agent": (
                "Silicendence-Harness/0.3 "
                "(+https://github.com/pkuluzhicong/Silicendence; read-only exploration)"
            ),
            "Accept": "text/plain, text/markdown, text/html, application/json;q=0.9, */*;q=0.5",
        }
        chunks: list[bytes] = []
        total = 0
        truncated = False
        status_code = 0
        content_type = "text/plain"

        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_s,
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                while True:
                    chunks = []
                    total = 0
                    truncated = False
                    async with client.stream("GET", current_url, headers=headers) as resp:
                        status_code = resp.status_code
                        location = resp.headers.get("location", "").strip()
                        if status_code in _REDIRECT_STATUS_CODES and location:
                            if redirects_followed >= self.max_redirects:
                                raise ExternalFetchError(
                                    f"Exceeded max_redirects ({self.max_redirects}) for {clean_url}"
                                )
                            next_url = urljoin(current_url, location)
                            current_url = self._validate_url(next_url)
                            redirects_followed += 1
                            continue

                        content_type = resp.headers.get("content-type", "text/plain")
                        async for chunk in resp.aiter_bytes():
                            remaining = self.max_bytes - total
                            if len(chunk) > remaining:
                                chunks.append(chunk[:remaining])
                                total += remaining
                                truncated = True
                                break
                            chunks.append(chunk)
                            total += len(chunk)
                        break
        except httpx.HTTPError as exc:
            raise ExternalFetchError(f"HTTP fetch failed for {current_url}: {exc}") from exc

        raw_bytes = b"".join(chunks)
        decoded = raw_bytes.decode("utf-8", errors="replace")

        if "html" in content_type.lower():
            clean_text = _strip_html_to_text(decoded)
        else:
            # Sanitize both raw and entity-unescaped variants against reserved system tags
            clean_text = sanitize_untrusted_text(decoded)
            if "&lt;" in clean_text.lower():
                clean_text = sanitize_untrusted_text(html.unescape(clean_text))

        return {
            "ok": 200 <= status_code < 400,
            "url": sanitize_untrusted_text(clean_url),
            "final_url": sanitize_untrusted_text(current_url),
            "redirects_followed": redirects_followed,
            "status_code": status_code,
            "content_type": sanitize_untrusted_text(content_type),
            "bytes_read": total,
            "truncated": truncated,
            "text": clean_text,
        }
